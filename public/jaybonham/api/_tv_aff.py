"""TradeVault affiliate programme: storage, auth tokens and commission logic.

How a sale is credited (there's no opt-in before checkout, so the buyer's email is
learned at Whop and joined to the ref afterwards):
  1. thetradevault.co/?ref=CODE stores the code in the visitor's browser (60 days).
  2. The Whop webhook logs every TradeVault payment (email, amount, Whop payment id).
  3. Whop sends the buyer back to thetradevault.co/setup in that same browser, and the
     page passes the stored code with the buyer's email -> claim(). The buyer becomes the
     affiliate's referral and earns commission on payments from the last 14 days.
  4. Every later payment from that member earns commission too (recurring), and a
     refund voids the commission on that payment.
Commission is held 30 days before it can be paid out. Every call here is best-effort.

Programme rules (numbers live in tv_aff_settings, editable from /admin/affiliates):
  - Joining is an application: new affiliates are 'pending' until approved; their link
    does nothing until then.
  - A "personal" is a referred member with at least one non-refunded payment.
  - Commission builds from the first personal but can't be paid out until UNLOCK personals,
    and the first payout request opens unlock_wait_days after the day they unlocked.
  - From TIER personals on, new payments earn TIER_PCT instead of BASE_PCT
    (a custom rate set by admin overrides both).
  - An affiliate's own purchases are never credited to another affiliate (no one sits under
    another affiliate); _credit and claim enforce it.
  - Bonuses (e.g. the quarterly profit share) are added by admin and skip the hold.
  - Payouts go by PayPal or crypto; each request reserves the commission it covers.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
from _aff_db import hash_password, check_password  # same PBKDF2 scheme as Jay's programme

DATABASE_URL = os.environ.get("DATABASE_URL", "")
SECRET = os.environ.get("AFF_SESSION_SECRET", "changeme-aff-secret") + ":tv"
DEFAULT_PCT = 20
SETTINGS = {"base_pct": 20, "tier_pct": 30, "tier_count": 25, "unlock_count": 5, "unlock_wait_days": 30,
            "webinar_link": 0}  # webinar_link 1: affiliates see their /webinar link in the portal
WEBINAR_DAYS = 60  # a webinar signup through an affiliate link credits a purchase within this many days
CLAIM_WINDOW_DAYS = 14
HOLD_DAYS = 30
FREE_COUNT = 5     # paying members this month that make the affiliate's own membership free that month
FREE_WINDOW = 35   # "this month": members with a non-refunded payment in the last 35 days
FREE_TABLE = """CREATE TABLE IF NOT EXISTS tv_aff_free_months (
    id BIGSERIAL PRIMARY KEY, affiliate_id BIGINT NOT NULL, membership_id TEXT, tier TEXT, days INTEGER,
    renews_before TIMESTAMPTZ, renews_after TIMESTAMPTZ, confirmed INTEGER, status TEXT NOT NULL,
    error TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
    ALTER TABLE tv_aff_free_months ADD COLUMN IF NOT EXISTS deduct NUMERIC(10,2);
    ALTER TABLE tv_aff_free_months ADD COLUMN IF NOT EXISTS by_admin BOOLEAN NOT NULL DEFAULT FALSE"""
# The free month is free: nothing comes off commission (free_table's UPDATE/DELETE undo the 30 Nov version that deducted it).
# status: ok = free month given, grace = renewal
# held a few days for trials about to pay, error = Whop refused (retried on the next run)
TOKEN_TTL = 60 * 60 * 24 * 30
CODE_RE = re.compile(r"^[a-z0-9_]{3,20}$")


def log(*a):
    print(*a, file=sys.stderr)


_ready = False


def conn():
    global _ready
    import psycopg2
    c = psycopg2.connect(DATABASE_URL, connect_timeout=5)
    if not _ready:
        cur = c.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tv_affiliates (
                id             BIGSERIAL PRIMARY KEY,
                name           TEXT NOT NULL,
                email          TEXT UNIQUE NOT NULL,
                phone          TEXT,
                code           TEXT UNIQUE NOT NULL,
                password_hash  TEXT NOT NULL,
                password_salt  TEXT NOT NULL,
                commission_pct INTEGER NOT NULL DEFAULT 20,
                status         TEXT NOT NULL DEFAULT 'active',
                payout_info    TEXT,
                clicks         INTEGER NOT NULL DEFAULT 0,
                payout_status  TEXT NOT NULL DEFAULT 'none',
                payout_requested_at  TIMESTAMPTZ,
                payout_requested_amt NUMERIC(10,2),
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS tv_payments (
                whop_id    TEXT PRIMARY KEY,
                email      TEXT NOT NULL,
                amount_usd NUMERIC(10,2) NOT NULL,
                product    TEXT,
                tier       TEXT,
                refunded   BOOLEAN NOT NULL DEFAULT FALSE,
                paid_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS tv_payments_email ON tv_payments (email);
            CREATE TABLE IF NOT EXISTS tv_aff_referrals (
                email        TEXT PRIMARY KEY,
                affiliate_id BIGINT NOT NULL REFERENCES tv_affiliates(id),
                tier         TEXT,
                created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS tv_aff_claims (
                email      TEXT PRIMARY KEY,
                code       TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS tv_aff_commissions (
                id             BIGSERIAL PRIMARY KEY,
                affiliate_id   BIGINT NOT NULL REFERENCES tv_affiliates(id),
                whop_id        TEXT UNIQUE NOT NULL,
                email          TEXT NOT NULL,
                product        TEXT,
                amount_usd     NUMERIC(10,2) NOT NULL,
                commission_usd NUMERIC(10,2) NOT NULL,
                status         TEXT NOT NULL DEFAULT 'pending',
                paid_at        TIMESTAMPTZ NOT NULL,
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            ALTER TABLE tv_affiliates ADD COLUMN IF NOT EXISTS application   TEXT;
            ALTER TABLE tv_affiliates ADD COLUMN IF NOT EXISTS payout_method TEXT;
            ALTER TABLE tv_affiliates ADD COLUMN IF NOT EXISTS custom_pct    INTEGER;
            ALTER TABLE tv_affiliates ADD COLUMN IF NOT EXISTS reviewed_at   TIMESTAMPTZ;
            ALTER TABLE tv_aff_commissions ADD COLUMN IF NOT EXISTS kind      TEXT NOT NULL DEFAULT 'commission';
            ALTER TABLE tv_aff_commissions ADD COLUMN IF NOT EXISTS pct       INTEGER;
            ALTER TABLE tv_aff_commissions ADD COLUMN IF NOT EXISTS payout_id BIGINT;
            ALTER TABLE tv_payments ADD COLUMN IF NOT EXISTS membership_id TEXT;
            ALTER TABLE tv_payments ADD COLUMN IF NOT EXISTS name TEXT;
            CREATE TABLE IF NOT EXISTS tv_aff_payouts (
                id           BIGSERIAL PRIMARY KEY,
                affiliate_id BIGINT NOT NULL REFERENCES tv_affiliates(id),
                amount_usd   NUMERIC(10,2) NOT NULL,
                method       TEXT,
                details      TEXT,
                status       TEXT NOT NULL DEFAULT 'requested',
                reference    TEXT,
                requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                decided_at   TIMESTAMPTZ
            );
            CREATE TABLE IF NOT EXISTS tv_aff_settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tv_aff_requests (
                id           BIGSERIAL PRIMARY KEY,
                affiliate_id BIGINT NOT NULL REFERENCES tv_affiliates(id),
                email        TEXT NOT NULL,
                name         TEXT,
                note         TEXT,
                status       TEXT NOT NULL DEFAULT 'pending',
                reason       TEXT,
                created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                decided_at   TIMESTAMPTZ
            );
            CREATE INDEX IF NOT EXISTS tv_aff_requests_status ON tv_aff_requests (status, created_at);
            CREATE TABLE IF NOT EXISTS tv_email_moves (
                old_email TEXT PRIMARY KEY,
                new_email TEXT NOT NULL,
                moved_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        c.commit()
        _ready = True
    return c


# ---------- tokens (Bearer, stored by the portal page) ----------

VIEW_TTL = 60 * 60 * 2


def sign(aff_id: int, view=False) -> str:
    """view=True: admin "Login as" token, read-only and short-lived (signed with its own key)."""
    key = SECRET + (":view" if view else "")
    payload = base64.urlsafe_b64encode(json.dumps({"a": aff_id, "e": int(time.time()) + (VIEW_TTL if view else TOKEN_TTL)}).encode()).decode().rstrip("=")
    sig = hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify(token: str, view=False):
    try:
        key = SECRET + (":view" if view else "")
        payload, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(sig, hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return int(data["a"]) if data.get("e", 0) > time.time() else None
    except Exception:
        return None


RESET_TTL = 60 * 60  # a password reset link works for an hour


def reset_token(aff_id: int, pw_hash: str) -> str:
    """Signed with the current password hash, so the link stops working once it's been used."""
    payload = base64.urlsafe_b64encode(json.dumps({"a": aff_id, "e": int(time.time()) + RESET_TTL}).encode()).decode().rstrip("=")
    sig = hmac.new((SECRET + ":reset:" + pw_hash).encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def reset_aff(token: str):
    """The affiliate id a reset token names (unchecked: check_reset confirms it)."""
    try:
        payload = token.rsplit(".", 1)[0]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return int(data["a"]) if data.get("e", 0) > time.time() else None
    except Exception:
        return None


def check_reset(token: str, pw_hash: str) -> bool:
    try:
        payload, sig = token.rsplit(".", 1)
        return hmac.compare_digest(sig, hmac.new((SECRET + ":reset:" + pw_hash).encode(), payload.encode(), hashlib.sha256).hexdigest())
    except Exception:
        return False


def send_reset_email(email, name, link):
    """GHL sends it: the link goes on the contact as {{contact.tv_reset_link}}, then the
    tv-affiliate-reset tag (re-added each time) fires the "Affiliate password reset" workflow."""
    if not GHL_API_KEY:
        log("TV_AFF_RESET_NO_GHL")
        return False
    ghl_tag(email, name, ["tv-affiliate-reset"], again=True, fields={"tv_reset_link": link})
    return True


def new_code() -> str:
    return "tv" + secrets.token_hex(3)


# ---------- commission ----------

# Commission that has cleared the hold (bonuses never wait).
def ready_sql(hold_days=None):
    return f"(kind = 'bonus' OR paid_at < NOW() - INTERVAL '{int(hold_days or HOLD_DAYS)} days')"


def settings(cur):
    out = dict(SETTINGS)
    cur.execute("SELECT key, value FROM tv_aff_settings")
    for k, v in cur.fetchall():
        if k in out:
            try:
                out[k] = int(v)
            except ValueError:
                pass
    return out


def personals(cur, aff_id):
    cur.execute("""SELECT COUNT(*) FROM tv_aff_referrals r WHERE r.affiliate_id = %s
                     AND EXISTS (SELECT 1 FROM tv_payments p WHERE p.email = r.email AND NOT p.refunded)""", (aff_id,))
    return int(cur.fetchone()[0])


def unlocked_at(cur, aff_id, cfg):
    """When the affiliate reached unlock_count personals (a member counts from their first
    non-refunded payment, or from when they became the referral if that was later); None if not yet."""
    n = cfg["unlock_count"]
    if n <= 0:
        cur.execute("SELECT created_at FROM tv_affiliates WHERE id = %s", (aff_id,))
        row = cur.fetchone()
        return row[0] if row else None
    cur.execute("""SELECT at FROM (
                       SELECT GREATEST(MIN(p.paid_at), MIN(r.created_at)) AS at FROM tv_aff_referrals r
                         JOIN tv_payments p ON p.email = r.email AND NOT p.refunded
                        WHERE r.affiliate_id = %s GROUP BY r.email) x
                    ORDER BY at OFFSET %s LIMIT 1""", (aff_id, n - 1))
    row = cur.fetchone()
    return row[0] if row else None


def payout_from(cur, aff_id, cfg):
    """First moment a payout can be requested (unlock + wait), or None if not unlocked."""
    import datetime
    at = unlocked_at(cur, aff_id, cfg)
    return at + datetime.timedelta(days=cfg["unlock_wait_days"]) if at else None


def rate(cur, aff_id, cfg=None, count=None):
    """The % a new payment earns this affiliate right now."""
    cfg = cfg or settings(cur)
    cur.execute("SELECT custom_pct FROM tv_affiliates WHERE id = %s", (aff_id,))
    row = cur.fetchone()
    if row and row[0] is not None:
        return int(row[0])
    count = personals(cur, aff_id) if count is None else count
    return cfg["tier_pct"] if count >= cfg["tier_count"] else cfg["base_pct"]


def is_affiliate(cur, email):
    """True if this email belongs to an affiliate (anyone not rejected)."""
    cur.execute("SELECT 1 FROM tv_affiliates WHERE lower(email) = %s AND status <> 'rejected'", ((email or "").lower(),))
    return cur.fetchone() is not None


def unlink(cur, email):
    """Take a buyer off their affiliate: the referral goes, and so does commission not yet paid or
    requested. Returns the number of commission rows removed."""
    cur.execute("DELETE FROM tv_aff_referrals WHERE email = %s", (email,))
    cur.execute("""DELETE FROM tv_aff_commissions WHERE email = %s AND kind = 'commission'
                   AND status = 'pending' AND payout_id IS NULL""", (email,))
    return cur.rowcount


def _credit(cur, aff_id, row):
    """row: (whop_id, email, amount_usd, product, paid_at). Idempotent per payment."""
    whop_id, email, amount, product, paid_at = row
    if is_affiliate(cur, email):
        return False
    pct = rate(cur, aff_id)
    commission = round(float(amount) * pct / 100, 2)
    if commission <= 0:
        return
    cur.execute("""
        INSERT INTO tv_aff_commissions (affiliate_id, whop_id, email, product, amount_usd, commission_usd, paid_at, pct)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (whop_id) DO NOTHING
    """, (aff_id, whop_id, email, product, amount, commission, paid_at, pct))
    return cur.rowcount == 1


def _tell_sale(cur, aff_id, buyer):
    """GHL email trigger: the affiliate just earned commission. The sale's details go on the
    affiliate's contact first, for the email to show: {{contact.tv_sale_member}},
    {{contact.tv_sale_plan}}, {{contact.tv_sale_amount}}, {{contact.tv_sale_commission}}."""
    cur.execute("SELECT email, name FROM tv_affiliates WHERE id = %s", (aff_id,))
    row = cur.fetchone()
    if row:
        ghl_tag(row[0], row[1], ["tv-affiliate-sale"], again=True, fields=sale_fields(cur, aff_id, buyer))


def sale_fields(cur, aff_id=None, buyer=None):
    """The email fields for an affiliate's latest commission from this buyer (or, with no
    affiliate given, the latest commission of all, for a test email)."""
    where, args = ("c.affiliate_id = %s AND c.email = %s AND ", (aff_id, buyer)) if aff_id else ("", ())
    cur.execute(f"""SELECT c.product, c.amount_usd, c.commission_usd, c.email,
                           (SELECT name FROM tv_payments p WHERE p.email = c.email AND name IS NOT NULL ORDER BY paid_at DESC LIMIT 1)
                      FROM tv_aff_commissions c
                     WHERE {where}c.kind = 'commission'
                     ORDER BY c.created_at DESC LIMIT 1""", args)
    sale = cur.fetchone()
    if not sale:
        return {}
    product, amount, commission, email, name = sale
    return {"tv_sale_member": " ".join((name or "").split()) or mask(email),
            "tv_sale_plan": re.sub(r"(?i)^trade\s?vault\s+", "", product or "").strip() or "TradeVault",
            "tv_sale_amount": "$%.2f" % float(amount), "tv_sale_commission": "$%.2f" % float(commission)}


def record_payment(whop_id, email, amount_usd, product, tier, paid_at=None, membership_id=None, name=None):
    """Log a TradeVault payment; credit its affiliate if the buyer is already a referral."""
    if not (DATABASE_URL and whop_id and email) or not amount_usd or amount_usd <= 0:
        return False
    try:
        c = conn()
        cur = c.cursor()
        cur.execute("""
            INSERT INTO tv_payments (whop_id, email, amount_usd, product, tier, paid_at, membership_id, name)
            VALUES (%s, %s, %s, %s, %s, COALESCE(%s::timestamptz, NOW()), %s, %s)
            ON CONFLICT (whop_id) DO UPDATE SET membership_id = COALESCE(tv_payments.membership_id, EXCLUDED.membership_id),
                                                name = COALESCE(EXCLUDED.name, tv_payments.name)
        """, (whop_id, email, amount_usd, product, tier, paid_at, membership_id, (name or "").strip()[:120] or None))
        c.commit()
        # Arrived at setup with a ref before this payment reached us: turn that into a referral now.
        cur.execute("DELETE FROM tv_aff_claims WHERE email = %s AND created_at > NOW() - INTERVAL '2 days' RETURNING code", (email,))
        pend = cur.fetchone()
        c.commit()
        if pend:
            claim(email, pend[0], tier)
        cur.execute("""
            SELECT a.id FROM tv_aff_referrals r JOIN tv_affiliates a ON a.id = r.affiliate_id
             WHERE r.email = %s AND a.status = 'active'
        """, (email,))
        ref = cur.fetchone()
        if ref:
            cur.execute("SELECT whop_id, email, amount_usd, product, paid_at FROM tv_payments WHERE whop_id = %s", (whop_id,))
            sold = _credit(cur, ref[0], cur.fetchone())
        c.commit()
        if ref and sold:
            _tell_sale(cur, ref[0], email)
        c.close()
        return True
    except Exception as e:
        log("TV_AFF_PAYMENT_ERR:", e)
        return False


def _ghl(method, path, body=None, jay=False):
    """One GHL call: (status, parsed JSON). jay: Jay's sub-account."""
    import http.client
    c = http.client.HTTPSConnection("services.leadconnectorhq.com", timeout=6)
    c.request(method, path, json.dumps(body) if body is not None else None,
              {"Authorization": "Bearer " + ghl_creds(jay)[0], "Version": "2021-07-28",
               "Content-Type": "application/json", "Accept": "application/json"})
    r = c.getresponse()
    data = json.loads(r.read() or b"{}")
    c.close()
    return r.status, data


def _ghl_contact(email, jay=False):
    """The GHL contact id for an email, or None. Raises if GHL can't answer."""
    from urllib.parse import quote
    status, data = _ghl("GET", f"/contacts/search/duplicate?locationId={ghl_creds(jay)[1]}&email={quote(email)}", jay=jay)
    if status >= 300:
        raise RuntimeError("GHL search %s" % status)
    return (data.get("contact") or {}).get("id")


def change_email(old, new, dry=False):
    """Move a buyer to another email: payments, commissions, their referral, the members board and
    their GHL contact. Whop's own record is the buyer's to change; a move is remembered so a later
    webhook still carrying the old email lands on the new one. dry=True reports what would happen.
    ghl: update(d) / merge (both emails have a contact: GHL's merge is by hand) / already / none / failed."""
    old, new = (old or "").strip().lower(), (new or "").strip().lower()
    if old == new:
        return {"ok": False, "error": "That's the same email."}
    c = conn()
    cur = c.cursor()
    try:
        if is_affiliate(cur, old) or is_affiliate(cur, new):
            return {"ok": False, "error": "One of those emails belongs to an affiliate. Change it from Admin > Affiliates instead."}
        cur.execute("SELECT COUNT(*) FROM tv_payments WHERE email = %s", (old,))
        payments = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM tv_aff_commissions WHERE email = %s", (old,))
        commissions = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM tv_members WHERE lower(email) = %s", (old,))
        members = cur.fetchone()[0]
        refs = {}
        cur.execute("""SELECT r.email, a.id, a.name FROM tv_aff_referrals r JOIN tv_affiliates a ON a.id = r.affiliate_id
                        WHERE r.email = ANY(%s)""", ([old, new],))
        for email, aff, name in cur.fetchall():
            refs[email] = (aff, name)
        if old in refs and new in refs and refs[old][0] != refs[new][0]:
            return {"ok": False, "error": "These emails are credited to different affiliates: %s and %s. Unlink one first." % (refs[old][1], refs[new][1])}
        ghl, old_id = "none", None
        if GHL_API_KEY:
            try:
                old_id, new_id = _ghl_contact(old), _ghl_contact(new)
                ghl = "merge" if old_id and new_id and old_id != new_id else "update" if old_id else "already" if new_id else "none"
            except Exception as e:
                log("TV_EMAIL_GHL_ERR:", e)
                ghl = "failed"
        if not (payments or members or old in refs or old_id):
            return {"ok": False, "error": "Nobody found under " + old + "."}
        out = {"ok": True, "old": old, "new": new, "payments": payments, "commissions": commissions,
               "affiliate": (refs.get(old) or refs.get(new) or (None, None))[1], "ghl": ghl}
        if dry:
            return out

        cur.execute("UPDATE tv_payments SET email = %s WHERE email = %s", (new, old))
        cur.execute("UPDATE tv_aff_commissions SET email = %s WHERE email = %s", (new, old))
        if new in refs:
            cur.execute("DELETE FROM tv_aff_referrals WHERE email = %s", (old,))
        else:
            cur.execute("UPDATE tv_aff_referrals SET email = %s WHERE email = %s", (new, old))
        cur.execute("SELECT 1 FROM tv_aff_claims WHERE email = %s", (new,))
        if cur.fetchone():
            cur.execute("DELETE FROM tv_aff_claims WHERE email = %s", (old,))
        else:
            cur.execute("UPDATE tv_aff_claims SET email = %s WHERE email = %s", (new, old))
        cur.execute("""UPDATE tv_members SET email = %s WHERE lower(email) = %s
                         AND NOT EXISTS (SELECT 1 FROM tv_members WHERE lower(email) = %s)""", (new, old, new))
        # One hop only: earlier moves now point at the new email, and moving back cancels the old move.
        cur.execute("UPDATE tv_email_moves SET new_email = %s WHERE new_email = %s", (new, old))
        cur.execute("DELETE FROM tv_email_moves WHERE old_email = %s", (new,))
        cur.execute("""INSERT INTO tv_email_moves (old_email, new_email) VALUES (%s, %s)
                       ON CONFLICT (old_email) DO UPDATE SET new_email = EXCLUDED.new_email, moved_at = NOW()""", (old, new))
        c.commit()
        if ghl == "update":
            try:
                status, data = _ghl("PUT", "/contacts/" + old_id, {"email": new})
                out["ghl"] = "updated" if status < 300 else "failed"
                if status >= 300:
                    log("TV_EMAIL_GHL_PUT:", status, str(data)[:300])
            except Exception as e:
                log("TV_EMAIL_GHL_ERR:", e)
                out["ghl"] = "failed"
        log("TV_EMAIL_MOVED", mask(old), mask(new), out["ghl"])
        return out
    finally:
        c.close()


def current_email(email, membership_id=None):
    """The email we know this buyer by. An old email that was moved lands on its new one, and a payment
    on a membership we hold under a different email means they changed it in Whop: follow them."""
    if not DATABASE_URL:
        return email
    try:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT new_email FROM tv_email_moves WHERE old_email = %s", (email,))
        row = cur.fetchone()
        was = None
        if not row and membership_id:
            cur.execute("SELECT email FROM tv_payments WHERE membership_id = %s ORDER BY paid_at DESC LIMIT 1", (membership_id,))
            was = (cur.fetchone() or [None])[0]
        c.close()
        if row:
            return row[0]
        if was and was != email:
            out = change_email(was, email)
            if not out["ok"]:
                log("TV_EMAIL_FOLLOW:", mask(was), mask(email), out["error"])
    except Exception as e:
        log("TV_EMAIL_CURRENT_ERR:", e)
    return email


def refund(whop_id):
    """A refunded payment earns nothing: void its commission (unless already paid out)."""
    if not (DATABASE_URL and whop_id):
        return
    try:
        c = conn()
        cur = c.cursor()
        cur.execute("UPDATE tv_payments SET refunded = TRUE WHERE whop_id = %s", (whop_id,))
        cur.execute("UPDATE tv_aff_commissions SET status = 'void', payout_id = NULL WHERE whop_id = %s AND status = 'pending'", (whop_id,))
        c.commit()
        c.close()
    except Exception as e:
        log("TV_AFF_REFUND_ERR:", e)


def claim(email, code, tier=None, all_payments=False):
    """The buyer arrived at setup carrying an affiliate code: make them that affiliate's referral
    (first claim wins) and credit their recent payments. all_payments (admin assign): credit every
    non-refunded payment, not just the last CLAIM_WINDOW_DAYS."""
    email = (email or "").strip().lower()
    code = (code or "").strip().lower()
    if not (DATABASE_URL and email and CODE_RE.match(code)):
        return False
    try:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT id, email FROM tv_affiliates WHERE code = %s AND status = 'active'", (code,))
        aff = cur.fetchone()
        if not aff or aff[1] == email or is_affiliate(cur, email):  # unknown code, self, or another affiliate
            c.close()
            return False
        cur.execute("""
            INSERT INTO tv_aff_referrals (email, affiliate_id, tier) VALUES (%s, %s, %s)
            ON CONFLICT (email) DO NOTHING RETURNING affiliate_id
        """, (email, aff[0], tier))
        sold = False
        if cur.fetchone():
            window = "" if all_payments else f"AND paid_at > NOW() - INTERVAL '{CLAIM_WINDOW_DAYS} days'"
            cur.execute(f"""
                SELECT whop_id, email, amount_usd, product, paid_at FROM tv_payments
                 WHERE email = %s AND NOT refunded {window}
            """, (email,))
            for row in cur.fetchall():
                sold = _credit(cur, aff[0], row) or sold
            log("TV_AFF_CLAIM", code, "->", email[:3] + "***")
        c.commit()
        if sold:
            _tell_sale(cur, aff[0], email)
        c.close()
        return True
    except Exception as e:
        log("TV_AFF_CLAIM_ERR:", e)
        return False


def trial_claim(email, code, name="", ends=""):
    """A free-trial signup through an affiliate's link (Whop checkout tv_ref, or /setup?ref=): make them that
    affiliate's referral now, so day 8's payment is credited as normal, and tell the affiliate once.
    The email is GHL's "Affiliate trial signup" workflow on the tv-affiliate-trial tag (re-added each time), reading
    {{contact.tv_sale_member}} and {{contact.tv_sale_plan}} (the sale email's fields, written just before)."""
    email = (email or "").strip().lower()
    code = (code or "").strip().lower()
    if not (DATABASE_URL and email and CODE_RE.match(code)):
        return False
    try:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT id, email, name FROM tv_affiliates WHERE code = %s AND status = 'active'", (code,))
        aff = cur.fetchone()
        if not aff or aff[1] == email or is_affiliate(cur, email):  # unknown code, self, or another affiliate
            c.close()
            return False
        # first claim wins; RETURNING only on the insert that made it, so the affiliate is told exactly once
        cur.execute("""INSERT INTO tv_aff_referrals (email, affiliate_id, tier) VALUES (%s, %s, 'elite')
                       ON CONFLICT (email) DO NOTHING RETURNING affiliate_id""", (email, aff[0]))
        new = cur.fetchone()
        c.commit()
        c.close()
        if not new:
            return False
        aff = (aff[1], aff[2])
        when = ""
        if ends:
            try:
                import datetime
                d = datetime.datetime.fromisoformat(str(ends).replace("Z", "+00:00")) if not str(ends).isdigit() \
                    else datetime.datetime.fromtimestamp(int(ends), datetime.timezone.utc)
                when = " · first payment " + d.strftime("%b ") + str(d.day)
            except Exception:
                pass
        member = " ".join((name or "").split()) or mask(email)
        ghl_tag(aff[0], aff[1], ["tv-affiliate-trial"], again=True,
                fields={"tv_sale_member": member, "tv_sale_plan": "Elite 7-day free trial" + when})
        log("TV_AFF_TRIAL_SIGNUP", code, "->", email[:3] + "***")
        return True
    except Exception as e:
        log("TV_AFF_TRIAL_CLAIM_ERR:", e)
        return False


def webinar_claim(email, tier=None):
    """A payment arrived with no affiliate on it. If this email signed up for the webinar through an affiliate's
    link (thetradevault.co/webinar?ref=CODE) in the last WEBINAR_DAYS days, credit that affiliate. This covers
    the buyer who registered on their phone and bought later from the email on another device."""
    email = (email or "").strip().lower()
    if not (DATABASE_URL and email):
        return False
    try:
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT 1 FROM tv_aff_referrals WHERE email = %s", (email,))
        if cur.fetchone():
            c.close()
            return False
        # only buyers who first paid after signing up: an existing member watching the webinar isn't a new referral
        # Same for the chart game (thetradevault.co/spot?ref=CODE): claiming the pass leaves their email with the code.
        hits = []
        for table, col in (("jb_webinar_regs", "w.email"), ("tv_pass_claims", "w.email")):
            try:
                cur.execute(f"""SELECT w.aff, w.created_at FROM {table} w WHERE lower({col}) = %s AND w.aff IS NOT NULL
                                  AND w.created_at > NOW() - INTERVAL '{WEBINAR_DAYS} days'
                                  AND NOT EXISTS (SELECT 1 FROM tv_payments p WHERE p.email = %s AND p.paid_at < w.created_at)
                                ORDER BY w.created_at DESC LIMIT 1""", (email, email))
                r = cur.fetchone()
                if r:
                    hits.append(r)
            except Exception as e:  # table/column not there yet
                c.rollback()
                log("TV_AFF_EMAIL_LOOKUP:", table, e)
        c.close()
    except Exception as e:
        log("TV_AFF_WEBINAR_LOOKUP:", e)
        return False
    if not hits:
        return False
    row = max(hits, key=lambda r: r[1])  # the most recent affiliate link wins, same as clicks
    log("TV_AFF_WEBINAR_CLAIM", row[0], "->", mask(email))
    return claim(email, row[0], tier)


def game_stats(code, aff_id=None):
    """The chart game through this affiliate's link (thetradevault.co/spot?ref=CODE): how many people opened it,
    played it and finished all 5 charts, and who claimed the 7-day pass (first name, masked email, when, whether
    they've since become this affiliate's member). Shown in their portal under Your links."""
    out = {"visits": 0, "played": 0, "finished": 0, "claims": []}
    try:
        c = conn()
        cur = c.cursor()
        try:
            cur.execute("""SELECT COUNT(DISTINCT vid) FILTER (WHERE ev = 'view'),
                                  COUNT(DISTINCT vid) FILTER (WHERE ev = 'start'),
                                  COUNT(DISTINCT vid) FILTER (WHERE ev = 'finish')
                             FROM tv_game_events WHERE src = 'affiliate' AND ad = %s""", (code,))
            v = cur.fetchone()
            out.update(visits=v[0] or 0, played=v[1] or 0, finished=v[2] or 0)
        except Exception:
            c.rollback()
        for hide in ("AND NOT g.hidden", ""):  # 'hidden' (test claims removed in admin) may not exist yet
            try:
                cur.execute(f"""
                    SELECT DISTINCT ON (lower(g.email)) lower(g.email), g.name, g.created_at,
                           EXISTS (SELECT 1 FROM tv_aff_referrals r WHERE r.email = lower(g.email) AND r.affiliate_id = %s)
                      FROM tv_pass_claims g WHERE g.aff = %s {hide}
                     ORDER BY lower(g.email), g.created_at DESC
                """, (aff_id, code))
                rows = sorted(cur.fetchall(), key=lambda r: r[2], reverse=True)[:300]
                out["claims"] = [{"name": (r[1] or "").split(" ")[0][:30], "email": mask(r[0]), "at": r[2].isoformat(), "member": bool(r[3])}
                                 for r in rows]
                break
            except Exception:
                c.rollback()
        c.close()
    except Exception as e:
        log("TV_AFF_GAME_STATS:", e)
    # a claim always means they played, even if the event beacon was blocked
    out["played"] = max(out["played"], out["finished"], len(out["claims"]))
    out["visits"] = max(out["visits"], out["played"])
    return out


def webinar_signups(code, aff_id=None):
    """Webinar opt-ins through this affiliate's link, newest first: first name, masked email, when, and
    whether they've since become this affiliate's member. Shown in their portal under Opt-ins."""
    try:
        c = conn()
        cur = c.cursor()
        cur.execute("""
            SELECT DISTINCT ON (lower(w.email)) lower(w.email), w.name, w.created_at,
                   EXISTS (SELECT 1 FROM tv_aff_referrals r WHERE r.email = lower(w.email) AND r.affiliate_id = %s)
              FROM jb_webinar_regs w WHERE w.aff = %s
             ORDER BY lower(w.email), w.created_at DESC
        """, (aff_id, code))
        rows = sorted(cur.fetchall(), key=lambda r: r[2], reverse=True)[:300]
        c.close()
        return [{"name": (r[1] or "").split(" ")[0][:30], "email": mask(r[0]), "at": r[2].isoformat(), "member": bool(r[3])}
                for r in rows]
    except Exception:
        return []


def pending_claim(email, code):
    """The buyer reached setup before Whop told us about their payment: hold the ref for 48 hours."""
    email = (email or "").strip().lower()
    code = (code or "").strip().lower()
    if not (DATABASE_URL and email and CODE_RE.match(code)):
        return
    try:
        c = conn()
        cur = c.cursor()
        cur.execute("""INSERT INTO tv_aff_claims (email, code) VALUES (%s, %s)
                       ON CONFLICT (email) DO UPDATE SET code = EXCLUDED.code, created_at = NOW()""", (email, code))
        c.commit()
        c.close()
    except Exception as e:
        log("TV_AFF_PENDING_ERR:", e)


def mask(email):
    """jo***@gmail.com — shown to affiliates when we have no name for the buyer."""
    if not email or "@" not in email:
        return "member"
    user, dom = email.split("@", 1)
    return (user[:2] + "***@" + dom) if len(user) > 2 else ("***@" + dom)


# ---------- payout details (PayPal or crypto only) ----------

COINS = ("USDT", "USDC")
NETWORKS = {"TRC20": "Tron (TRC20)", "ERC20": "Ethereum (ERC20)", "BEP20": "BNB Smart Chain (BEP20)",
            "SOL": "Solana", "BINANCE": "Binance Pay ID"}
ADDR_RE = re.compile(r"^[A-Za-z0-9]{20,100}$")
PAYID_RE = re.compile(r"^[0-9]{6,12}$")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")


def clean_payout(method, d):
    """Returns (method, details_json) or raises ValueError with a message for the user."""
    d = d if isinstance(d, dict) else {}
    if method == "paypal":
        email = str(d.get("email") or "").strip().lower()[:160]
        if not EMAIL_RE.match(email):
            raise ValueError("Enter the email address on your PayPal account.")
        return "paypal", json.dumps({"email": email})
    if method == "crypto":
        coin = str(d.get("coin") or "USDT").upper()
        net = str(d.get("network") or "").upper()
        addr = str(d.get("address") or "").strip()[:100]
        if coin not in COINS or net not in NETWORKS:
            raise ValueError("Pick a coin and network.")
        if net == "BINANCE" and not PAYID_RE.match(addr):
            raise ValueError("Your Binance Pay ID is the 6 to 12 digit number in Binance under Pay.")
        if net != "BINANCE" and not ADDR_RE.match(addr):
            raise ValueError("That wallet address doesn't look right. Copy it straight from your wallet.")
        return "crypto", json.dumps({"coin": coin, "network": net, "address": addr})
    raise ValueError("Choose PayPal or crypto.")


def payout_label(method, details):
    """One line for admin: where to send the money."""
    try:
        d = json.loads(details or "{}")
    except ValueError:
        return details or ""
    if method == "paypal":
        return "PayPal · " + d.get("email", "")
    if method == "crypto":
        return f"{d.get('coin', '')} · {NETWORKS.get(d.get('network'), d.get('network', ''))} · {d.get('address', '')}"
    return details or ""


# ---------- GoHighLevel tags (for the application / approval emails) ----------

GHL_API_KEY = (os.environ.get("JB_GHL_API_KEY") or os.environ.get("GHL_API_KEY", ""))
GHL_LOCATION = os.environ.get("JB_GHL_LOCATION") or os.environ.get("GHL_LOCATION_ID") or os.environ.get("GHL_LOCATION") or "gjD9eQ5iWb8X6zNbltKP"  # set in Vercel to move GHL sub-accounts
# Jay's side (Sniper Academy, workshop, academy buyers) can live in its own GHL sub-account: JB_GHL_API_KEY +
# JB_GHL_LOCATION in Vercel. Unset, it shares the Trade Vault one above.
JB_GHL_API_KEY = os.environ.get("JB_GHL_API_KEY") or GHL_API_KEY
JB_GHL_LOCATION = os.environ.get("JB_GHL_LOCATION") or GHL_LOCATION


def ghl_creds(jay=False):
    """(api key, location id) for Jay's GHL sub-account or the Trade Vault one."""
    return (JB_GHL_API_KEY, JB_GHL_LOCATION) if jay else (GHL_API_KEY, GHL_LOCATION)


def ghl_tag(email, name, tags, again=False, fields=None, jay=False):
    """Best-effort: upsert the contact and add tags so GHL automations can send emails.
    again=True removes the tags first, so a "tag added" trigger fires every time (each sale, each payout).
    fields: {custom field key: value} written on the contact before the tag, for the email to use.
    tags=[] just writes the fields."""
    key, loc = ghl_creds(jay)
    if not (key and email):
        return
    import http.client
    headers = {"Authorization": "Bearer " + key, "Version": "2021-07-28",
               "Content-Type": "application/json", "Accept": "application/json"}
    try:
        first, _, last = (name or "").strip().partition(" ")
        c = http.client.HTTPSConnection("services.leadconnectorhq.com", timeout=6)
        body = {"locationId": loc, "email": email}
        if first:  # never blank a name GHL already has
            body.update(firstName=first, lastName=last)
        if fields:  # by key: the fields exist in GHL (Settings > Custom Fields, "TV Sale …")
            body["customFields"] = [{"key": k, "field_value": v} for k, v in fields.items()]
        c.request("POST", "/contacts/upsert", json.dumps(body), headers)
        r = c.getresponse()
        data = json.loads(r.read() or b"{}")
        cid = (data.get("contact") or {}).get("id")
        if cid and tags:
            if again:
                c.request("DELETE", f"/contacts/{cid}/tags", json.dumps({"tags": tags}), headers)
                c.getresponse().read()
            c.request("POST", f"/contacts/{cid}/tags", json.dumps({"tags": tags}), headers)
            c.getresponse().read()
        else:
            log("TV_AFF_GHL:", r.status, str(data)[:200])
        if r.status >= 300:
            log("TV_AFF_GHL_UPSERT:", r.status, str(data)[:300])
        c.close()
    except Exception as e:
        log("TV_AFF_GHL_ERR:", e)


def paying_emails(cur, aff_id):
    """Members on Community or Elite (never Tools) with a non-refunded payment in the last FREE_WINDOW days:
    the "5 paying this month" that make the affiliate's own membership free. No hold: a refund later
    voids that payment's commission, and the free month's price still comes off the affiliate's commission."""
    cur.execute(f"""SELECT DISTINCT email FROM tv_aff_commissions
                     WHERE affiliate_id = %s AND kind = 'commission' AND status <> 'void'
                       AND (lower(product) LIKE '%%community%%' OR lower(product) LIKE '%%elite%%')
                       AND paid_at > NOW() - INTERVAL '{FREE_WINDOW} days'""", (aff_id,))
    return {r[0] for r in cur.fetchall()}


def confirmed_members(cur, aff_id):
    return len(paying_emails(cur, aff_id))


_free_ready = False


def free_table(cur):
    """Set up tv_aff_free_months once per instance. ALTER TABLE locks the whole table even when the column is
    already there, so it only runs if a column is missing: run on every call (once per affiliate on the admin
    list, and inside the cron's open transaction) it queued every page that reads the table behind the
    cron's Whop calls, and the admin page and portals hung (1 Dec 2026)."""
    global _free_ready
    if _free_ready:
        return
    try:  # end any session of ours left stuck mid-transaction (a killed request), so it can't hold locks
        cur.execute("""SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                        WHERE usename = current_user AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'
                          AND state_change < NOW() - INTERVAL '10 minutes'""")
        cur.connection.commit()
    except Exception as e:
        cur.connection.rollback()
        log("TV_AFF_STUCK_SESSIONS:", e)
    cur.execute("""SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'tv_aff_free_months' AND column_name = 'by_admin'""")
    if not cur.fetchone():
        cur.execute(FREE_TABLE)
    cur.execute("UPDATE tv_aff_free_months SET deduct = NULL WHERE deduct IS NOT NULL")
    cur.execute("DELETE FROM tv_aff_commissions WHERE kind = 'free_month' AND status = 'pending' AND payout_id IS NULL")
    cur.connection.commit()
    _free_ready = True


def last_free_month(cur, aff_id):
    free_table(cur)
    cur.execute("""SELECT created_at, renews_after, days, status, deduct, renews_before FROM tv_aff_free_months
                    WHERE affiliate_id = %s AND status IN ('ok', 'grace') ORDER BY created_at DESC LIMIT 1""", (aff_id,))
    r = cur.fetchone()
    return {"at": r[0].isoformat(), "until": r[1].isoformat() if r[1] else None, "days": r[2], "status": r[3],
            "deduct": float(r[4]) if r[4] is not None else None, "was": r[5].isoformat() if r[5] else None} if r else None
