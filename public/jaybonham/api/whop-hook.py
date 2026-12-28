import hashlib
import hmac
import http.client
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler

sys_path = os.path.dirname(__file__)

WHOP_SECRET  = os.environ.get("WHOP_WEBHOOK_SECRET", "")
GHL_API_KEY  = (os.environ.get("JB_GHL_API_KEY") or os.environ.get("GHL_API_KEY", ""))
GHL_LOCATION = os.environ.get("JB_GHL_LOCATION") or os.environ.get("GHL_LOCATION_ID") or os.environ.get("GHL_LOCATION") or "gjD9eQ5iWb8X6zNbltKP"  # set in Vercel to move GHL sub-accounts
# Jay's products (Sniper Academy etc., anything not "Tradevault") tag in Jay's own sub-account when these are set.
JB_GHL_API_KEY = os.environ.get("JB_GHL_API_KEY") or GHL_API_KEY
JB_GHL_LOCATION = os.environ.get("JB_GHL_LOCATION") or GHL_LOCATION
SLACK_WEBHOOK_PAYMENTS = os.environ.get("SLACK_WEBHOOK_PAYMENTS", "")
WHOP_API_KEY = os.environ.get("WHOP_API_KEY", "")
WHOP_COMPANY = "biz_R8QEgfRFt2KfLV"
# Store routes of the TradeVault products, for payments that arrive without a product title.
TV_ROUTES = {"sniper-tools": "Tradevault Tools", "sniper-community-3c": "Tradevault Community",
             "sniper-elite-3d": "Tradevault Elite",
             "tradevault-tools-partner-killshot": "Tradevault Tools Partner - Killshot",
             "tradevault-tools-partner-smartshot": "Tradevault Tools Partner - Smartshot",
             "tradevault-tools-partner-killshot-smartshot": "Tradevault Tools Partner - Killshot + Smartshot",
             "tradevault-tools-jay-live": "Tradevault Community Partner - Jay Live + Killshot"}


BOOTCAMP_TITLE = "Tradevault Elite (Bootcamp free trial)"  # its Whop product is named "Bootcamp free trial"


def is_bootcamp(data, plan):
    """The Gold Bootcamp free trial on Tradevault Elite (see _tv_bootcamp)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import _tv_bootcamp
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    return bool(meta.get("tv_bootcamp")) or _tv_bootcamp.is_plan(plan.get("id") or data.get("plan_id"))

# Signatures are checked and logged on every event; rejecting bad ones is switched on
# once a real Whop event has been seen to pass (GET /api/whop-hook?sig=1).
ENFORCE_SIG = True
SIG_TABLE = """CREATE TABLE IF NOT EXISTS whop_sig_log (
    id BIGSERIAL PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT now(),
    event TEXT, scheme TEXT, headers TEXT)"""
# Raw payment/membership events, kept so a handler bug can be fixed and the events replayed.
EVENT_TABLE = """CREATE TABLE IF NOT EXISTS whop_events (
    id BIGSERIAL PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT now(),
    event TEXT, body TEXT)"""

PLAN_PRICES = {
    "sniper-basic-ed":    999.0,
    "sniper-accelerator": 5999.0,
    "sniper-elite-72":    9999.0,
}

SLACK_EVENTS = {
    "payment.succeeded": ("\U0001F4B0", "Payment received"),
    "payment.failed":    ("\u26A0\uFE0F", "Payment FAILED"),
    "payment.refunded":  ("\U0001F501", "Refund issued"),
    "refund.created":    ("\U0001F501", "Refund issued"),
    "refund.updated":    ("\U0001F501", "Refund updated"),
    "dispute.created":   ("\U0001F6A8", "Dispute / chargeback opened"),
}

PLAN_TAGS = {
    "sniper-basic-ed":    ["purchased", "purchased-standard"],
    "sniper-accelerator": ["purchased", "purchased-accelerator"],
    "sniper-elite-72":    ["purchased", "purchased-elite"],
}


def money(v):
    """Whop amounts: a number, a numeric string, or (API 2026-10-27+) {"amount": "174.99", ...}."""
    if isinstance(v, dict):
        v = v.get("amount")
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def tv_title(p):
    """The TradeVault product title of a Whop payment (API 2026-10-27 shapes), or "" if it isn't one."""
    prod = p.get("product") if isinstance(p.get("product"), dict) else {}
    items = [li for li in (p.get("line_items") or []) if isinstance(li, dict)]
    title = (str(prod.get("title") or prod.get("name") or "") or
             next((str(li.get("product_title") or li.get("label") or "") for li in items
                   if li.get("product_title") or li.get("label")), "")).strip()
    if "tradevault" in title.lower().replace(" ", ""):
        return title
    plan = p.get("plan") if isinstance(p.get("plan"), dict) else {}
    if is_bootcamp(p, plan):
        return BOOTCAMP_TITLE
    return TV_ROUTES.get(str(prod.get("route") or ""), "")


def with_buyer(d, pay):
    """An event's data plus its payment's buyer and product, for the Slack line. Amounts stay the event's own."""
    if not pay:
        return d
    items = [li for li in (pay.get("line_items") or []) if isinstance(li, dict)]
    title = next((str(li.get("product_title") or li.get("label")).strip() for li in items if li.get("product_title") or li.get("label")), "")
    return dict(d, user=pay.get("user"), email=pay.get("customer_email") or "", billing_address=pay.get("billing_address"),
                product={"title": title} if title else pay.get("product"))


def find_email(obj, depth=0):
    if depth > 4:
        return ""
    if isinstance(obj, dict):
        e = obj.get("email")
        if isinstance(e, str) and "@" in e:
            return e
        for v in obj.values():
            e = find_email(v, depth + 1)
            if e:
                return e
    elif isinstance(obj, list):
        for v in obj:
            e = find_email(v, depth + 1)
            if e:
                return e
    return ""


def purchase_tags(slug, title):
    """Tags from the Whop product title, so new products tag themselves.
    e.g. "Sniper Elite - $999 Deposit" -> purchased, purchased-deposit, purchased-elite"""
    t = title.lower()
    if "tradevault" in t:
        tags = ["tradevault-purchased"]
        for key in ("tools", "community", "elite"):
            if key in t:
                tags.append("tradevault-" + key)
        if "partner" in t:
            # Partner packages: only the scanners (and educator) named in the title, set at purchase
            # so /setup has nothing to choose. e.g. "Tradevault Tools Partner - Killshot + Smartshot"
            tags.append("tradevault-partner")
            tags += ["tv-scanner-" + k for k in ("killshot", "smartshot", "spectrum") if k in t]
            if "jay" in t:
                tags.append("tv-educator-jay")
        return tags
    tags = list(PLAN_TAGS.get(slug, ["purchased"]))
    if "deposit" in t:
        tags.append("purchased-deposit")
    for key, tag in (("fast start", "purchased-fast-start"), ("accelerator", "purchased-accelerator"),
                     ("elite", "purchased-elite")):
        if key in t and tag not in tags:
            tags.append(tag)
    return tags


class handler(BaseHTTPRequestHandler):

    def log_message(self, *args):
        pass

    def do_OPTIONS(self):
        self._json(204, None)

    def do_GET(self):
        if "backfill=1" in self.path:
            self._backfill()
            return
        if "audit=1" in self.path:
            self._audit()
            return
        if "members=1" in self.path:
            self._members_sync()
            return
        if "sig=1" in self.path:
            # Recent signature results (no secrets) so the check can be confirmed before enforcing.
            rows = []
            try:
                sys.path.insert(0, sys_path)
                import _tv_aff
                c = _tv_aff.conn(); cur = c.cursor()
                cur.execute(SIG_TABLE)
                cur.execute("SELECT at, event, scheme, headers FROM whop_sig_log ORDER BY id DESC LIMIT 10")
                rows = [{"at": r[0].isoformat(), "event": r[1], "scheme": r[2], "headers": r[3]} for r in cur.fetchall()]
                c.commit(); c.close()
            except Exception as e:
                rows = [{"error": str(e)[:200]}]
            self._json(200, {"ok": True, "secret_set": bool(WHOP_SECRET), "enforced": ENFORCE_SIG, "recent": rows})
            return
        self._json(200, {"ok": True, "service": "whop-webhook", "v": "sync-14", "whop_key": bool(WHOP_API_KEY)})

    def _whop_get(self, path):
        conn = http.client.HTTPSConnection("api.whop.com", timeout=15)
        conn.request("GET", path, headers={"Authorization": "Bearer " + WHOP_API_KEY, "Accept": "application/json"})
        res = conn.getresponse()
        body = res.read()
        if res.status >= 300:
            raise RuntimeError("Whop API %s: %s" % (res.status, body[:300].decode("utf-8", "replace")))
        return json.loads(body or b"{}")

    def _linked_payment(self, event_type, d):
        """Refund and dispute events name only their payment: (is it TradeVault?, the payment or {}).
        If Whop can't answer, it counts as not TradeVault, so a Sniper refund still reaches Slack."""
        pay = d.get("payment") if isinstance(d.get("payment"), dict) else {}
        pay_id = d.get("payment_id") or pay.get("id")
        if not pay_id or event_type not in ("refund.created", "refund.updated", "dispute.created"):
            return False, {}
        try:
            sys.path.insert(0, sys_path)
            import _tv_aff
            c = _tv_aff.conn(); cur = c.cursor()
            cur.execute("SELECT 1 FROM tv_payments WHERE whop_id = %s", (str(pay_id),))
            known = cur.fetchone()
            c.close()
            if known:
                return True, {}
        except Exception as e:
            print("SLACK_TV_LOOKUP_ERR:", e, file=sys.stderr)
        try:
            full = self._whop_get("/api/v1/payments/" + str(pay_id))
            return bool(tv_title(full)), full
        except Exception as e:
            print("SLACK_PAYMENT_LOOKUP_ERR:", e, file=sys.stderr)
            return False, {}

    def _email_for(self, p, cache, errs):
        """Payments from API 2026-10-27 carry only member_id / user id: fetch the email."""
        user = p.get("user") if isinstance(p.get("user"), dict) else {}
        tries = []
        if p.get("member_id"):
            tries.append("/api/v1/members/" + str(p["member_id"]))
        if user.get("id"):
            tries.append("/api/v1/users/" + str(user["id"]))
        if p.get("membership_id"):
            tries.append("/api/v1/memberships/" + str(p["membership_id"]))
        for path in tries:
            if path in cache:
                if cache[path]:
                    return cache[path]
                continue
            try:
                got = self._whop_get(path)
                cache[path] = find_email(got)
                if not cache[path]:
                    errs.append(path.split("/")[3] + " no email: " + json.dumps(got)[:300])
            except Exception as e:
                cache[path] = ""
                errs.append(path.split("/")[3] + ": " + str(e)[:160])
            if cache[path]:
                return cache[path]
        return ""

    def _backfill(self):
        """Admin only: re-run every paid TradeVault payment from the Whop API through _purchase.
        Safe to repeat: GHL tags are added, members upsert, payments are keyed on the Whop payment id."""
        sys.path.insert(0, sys_path)
        from _auth import verify_token
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not verify_token(auth[7:]):
            self._json(401, {"ok": False, "error": "Unauthorized"})
            return
        if not WHOP_API_KEY:
            self._json(500, {"ok": False, "error": "WHOP_API_KEY is not set in Vercel"})
            return
        started = time.time()
        try:
            pays, after, scope, cache, errs = [], "", None, {}, []
            for _ in range(30):
                q = "first=100" + ("&after=" + after if after else "")
                if scope is None:
                    # A company key may only list its own company's payments: try with and without the filter.
                    for scope in ("account_id=" + WHOP_COMPANY + "&", ""):
                        page = self._whop_get("/api/v1/payments?" + scope + q)
                        if page.get("data"):
                            break
                else:
                    page = self._whop_get("/api/v1/payments?" + scope + q)
                for p in page.get("data") or []:
                    title = tv_title(p)
                    if not title:
                        continue
                    prod = p.get("product") if isinstance(p.get("product"), dict) else {}
                    p["product"] = dict(prod, title=title)
                    paid = p.get("status") == "paid" or (not p.get("status") and
                                                         (p.get("paid_at") or str(p.get("substatus") or "") == "succeeded"))
                    if paid and p.get("id") and not p.get("refunded_at") and \
                            str(p.get("substatus") or "") not in ("refunded", "auto_refunded"):
                        if not p.get("usd_total"):
                            p["usd_total"] = money(p.get("total")) or money(p.get("subtotal"))
                        pays.append(p)
                info = page.get("page_info") or {}
                after = info.get("end_cursor") or ""
                if not (info.get("has_next_page") and after):
                    break
        except Exception as e:
            self._json(502, {"ok": False, "error": str(e)[:300]})
            return

        # Payments already in tv_payments were handled when they happened; oldest first so the latest tier wins.
        import _tv_aff
        c = _tv_aff.conn(); cur = c.cursor()
        cur.execute("SELECT whop_id FROM tv_payments WHERE whop_id = ANY(%s)", ([str(p["id"]) for p in pays],))
        have = {r[0] for r in cur.fetchall()}
        c.close()
        todo = sorted((p for p in pays if str(p["id"]) not in have), key=lambda p: str(p.get("paid_at") or p.get("created_at") or ""))

        done, failed, no_email = [], [], 0
        for p in todo:
            if time.time() - started > 45:
                break
            try:
                if not find_email(p.get("user")):
                    email = self._email_for(p, cache, errs)
                    if email:
                        p["user"] = dict(p.get("user") if isinstance(p.get("user"), dict) else {}, email=email)
                _, out = self._purchase("payment.succeeded", p)
                if not out.get("email"):
                    no_email += 1
                    continue
                done.append({"email": out["email"], "product": (p.get("product") or {}).get("title"),
                             "paid_at": p.get("paid_at"), "ghl": bool((out.get("ghl") or {}).get("contact"))})
            except Exception as e:
                failed.append({"id": p.get("id"), "error": str(e)[:200]})
        left = len(todo) - len(done) - len(failed) - no_email
        self._json(200, {"ok": True, "found": len(pays), "already": len(have), "synced": done,
                         "failed": failed, "no_email": no_email, "remaining": left, "lookup_errors": errs[:3]})

    def _audit(self):
        """Admin only: check every affiliate credit against Whop. Fixes what is unambiguous
        (refunds Whop has but we missed, tagged checkouts and later payments not yet credited)
        and reports the rest (amount mismatches, payments Whop doesn't know, possible self-referrals)."""
        sys.path.insert(0, sys_path)
        from _auth import verify_token
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not verify_token(auth[7:]):
            self._json(401, {"ok": False, "error": "Unauthorized"})
            return
        if not WHOP_API_KEY:
            self._json(500, {"ok": False, "error": "WHOP_API_KEY is not set in Vercel"})
            return
        whop, after = {}, ""
        try:
            for _ in range(30):
                page = self._whop_get("/api/v1/payments?account_id=" + WHOP_COMPANY + "&first=100" + ("&after=" + after if after else ""))
                for p in page.get("data") or []:
                    if not (p.get("id") and tv_title(p)):
                        continue
                    sub = str(p.get("substatus") or "")
                    refunded = bool(p.get("refunded_at")) or p.get("status") == "refunded" or sub in ("refunded", "auto_refunded")
                    user = p.get("user") if isinstance(p.get("user"), dict) else {}
                    meta = p.get("metadata") if isinstance(p.get("metadata"), dict) else {}
                    whop[str(p["id"])] = {
                        "paid": p.get("status") == "paid" and not refunded, "refunded": refunded,
                        "status": sub or p.get("status") or "?", "amount": money(p.get("usd_total")) or money(p.get("total")) or money(p.get("subtotal")),
                        "part_refund": money(p.get("refunded_amount")) or 0, "ref": str(meta.get("tv_ref") or "").lower(),
                        "name": str(user.get("name") or user.get("username") or ""), "title": tv_title(p)}
                info = page.get("page_info") or {}
                after = info.get("end_cursor") or ""
                if not (info.get("has_next_page") and after):
                    break
        except Exception as e:
            self._json(502, {"ok": False, "error": str(e)[:300]})
            return

        import _tv_aff
        fixes, issues = [], []
        c = _tv_aff.conn(); cur = c.cursor()
        cur.execute("SELECT id, code, name, email, status FROM tv_affiliates")
        affs = {r[0]: {"code": r[1], "name": r[2], "email": r[3].lower(), "status": r[4]} for r in cur.fetchall()}
        by_code = {a["code"]: i for i, a in affs.items()}
        aff_emails = {a["email"]: a for a in affs.values()}
        cur.execute("SELECT whop_id, email, amount_usd, refunded, paid_at, tier, name FROM tv_payments")
        pays = {r[0]: {"email": r[1], "amount": float(r[2]), "refunded": r[3], "paid_at": r[4], "tier": r[5], "name": r[6]} for r in cur.fetchall()}

        # 0. Buyer names for the admin (payments recorded before names were kept).
        named = [(w["name"][:120], wid) for wid, w in whop.items() if w["name"] and wid in pays and not pays[wid]["name"]]
        if named:
            cur.executemany("UPDATE tv_payments SET name = %s WHERE whop_id = %s", named)
            c.commit()

        # 1. Refunds Whop has that we never heard about: mark the payment refunded, void its commission.
        for wid, p in pays.items():
            w = whop.get(wid)
            if w and w["refunded"] and not p["refunded"]:
                _tv_aff.refund(wid)
                p["refunded"] = True
                fixes.append("Refund found in Whop: %s %s, commission voided" % (p["email"], "$%.2f" % p["amount"]))
            if w and w["amount"] and abs(w["amount"] - p["amount"]) > 0.01:
                issues.append("Amount differs for %s: we have $%.2f, Whop says $%.2f" % (p["email"], p["amount"], w["amount"]))
            if w and w["part_refund"] and not w["refunded"]:
                issues.append("Part refund of $%.2f in Whop for %s: check its commission" % (w["part_refund"], p["email"]))

        # 2. Checkouts tagged with an affiliate code whose sale isn't credited yet.
        cur.execute("SELECT email, affiliate_id, created_at FROM tv_aff_referrals")
        refs = {r[0]: {"aff": r[1], "at": r[2]} for r in cur.fetchall()}
        unsynced = sum(1 for wid, w in whop.items() if w["paid"] and wid not in pays)
        for wid, w in whop.items():
            if not (w["paid"] and w["ref"]):
                continue
            if wid not in pays:
                continue  # counted in unsynced: Sync Whop on the members board records it, and the hook credits it
            email, aid = pays[wid]["email"], by_code.get(w["ref"])
            if aid is None:
                issues.append("%s checked out with unknown code '%s'" % (email, w["ref"]))
            elif email in refs and refs[email]["aff"] != aid:
                issues.append("%s checked out with %s's link but is credited to %s" % (email, affs[aid]["name"], affs[refs[email]["aff"]]["name"]))
            elif email not in refs:
                if _tv_aff.claim(email, w["ref"], pays[wid]["tier"]):
                    fixes.append("%s credited to %s (their checkout carried the code)" % (email, affs[aid]["name"]))
                    refs[email] = {"aff": aid, "at": None}
                else:
                    issues.append("%s checked out with %s's link but couldn't be credited (affiliate paused, their own email, or the buyer is an affiliate)" % (email, affs[aid]["name"]))

        # 2b. Affiliates are never credited under another affiliate (Jay's rule): take them off.
        cur.execute("""SELECT r.email, a.name, b.name FROM tv_aff_referrals r JOIN tv_affiliates a ON a.id = r.affiliate_id
                         JOIN tv_affiliates b ON lower(b.email) = r.email AND b.status <> 'rejected'""")
        for email, under, who in cur.fetchall():
            n = _tv_aff.unlink(cur, email)
            fixes.append("%s (affiliate %s) taken off %s: affiliates can't be under another affiliate (%d commission removed)" % (email, who, under, n))
            refs.pop(email, None)
        c.commit()

        # 3. Referred members' payments that never earned commission (from 14 days before the referral on).
        cur.execute(f"""SELECT p.whop_id, p.email, p.amount_usd, p.product, p.paid_at, r.affiliate_id FROM tv_payments p
                         JOIN tv_aff_referrals r ON r.email = p.email JOIN tv_affiliates a ON a.id = r.affiliate_id
                        WHERE NOT p.refunded AND a.status = 'active' AND p.paid_at > r.created_at - INTERVAL '{_tv_aff.CLAIM_WINDOW_DAYS} days'
                          AND NOT EXISTS (SELECT 1 FROM tv_aff_commissions m WHERE m.whop_id = p.whop_id)""")
        for wid, email, amount, product, paid_at, aid in cur.fetchall():
            if _tv_aff._credit(cur, aid, (wid, email, amount, product, paid_at)):
                fixes.append("Missing commission added: %s $%.2f for %s" % (email, float(amount), affs[aid]["name"]))
        c.commit()
        cur.execute("SELECT whop_id, affiliate_id, email, amount_usd, commission_usd, status, pct FROM tv_aff_commissions WHERE kind = 'commission'")
        coms = {r[0]: {"aff": r[1], "email": r[2], "amount": float(r[3]), "commission": float(r[4]), "status": r[5], "pct": r[6]} for r in cur.fetchall()}
        c.close()

        # 4. Every credited payment, checked against Whop, grouped by affiliate.
        out = {}
        for wid, m in coms.items():
            w, p = whop.get(wid), pays.get(wid, {})
            a = affs.get(m["aff"], {"name": "?", "code": "?", "email": ""})
            if m["status"] != "void":
                if not w:
                    issues.append("%s: payment %s ($%.2f, %s) isn't in Whop's TradeVault payments" % (a["name"], wid, m["amount"], m["email"]))
                elif not w["paid"]:
                    issues.append("%s: payment for %s is '%s' in Whop, not paid" % (a["name"], m["email"], w["status"]))
            row = out.setdefault(m["aff"], {"name": a["name"], "code": a["code"], "sales": 0.0, "commission": 0.0, "buyers": {}})
            b = row["buyers"].setdefault(m["email"], {"email": m["email"], "name": (w or {}).get("name", ""), "flags": [], "payments": []})
            b["payments"].append({"date": p["paid_at"].isoformat() if p.get("paid_at") else "", "product": (w or {}).get("title", ""),
                                  "amount": m["amount"], "commission": m["commission"], "pct": m["pct"],
                                  "status": m["status"], "whop": (w or {}).get("status", "not found")})
            if m["status"] != "void":
                row["sales"] += m["amount"]
                row["commission"] += m["commission"]
        # Possible self-referrals: buyer is an affiliate, or their name/email looks like the affiliate's.
        def squash(x):
            return "".join(ch for ch in (x or "").lower() if ch.isalnum())
        for aid, row in out.items():
            a = affs.get(aid, {})
            marks = {squash(a.get("code")), squash(a.get("name")), squash((a.get("email") or "").split("@")[0])}
            marks |= {squash(t) for t in (a.get("name") or "").split() if len(t) >= 4}
            marks = {mk for mk in marks if len(mk) >= 4}
            for b in row["buyers"].values():
                local, nm = squash(b["email"].split("@")[0]), squash(b["name"])
                if b["email"] in aff_emails:
                    b["flags"].append("is an affiliate too (" + aff_emails[b["email"]]["name"] + ")")
                if any(mk and (mk in local or mk in nm or (len(nm) >= 4 and nm in mk)) for mk in marks):
                    b["flags"].append("name/email looks like the affiliate's own: check it isn't them")
            row["buyers"] = sorted(row["buyers"].values(), key=lambda b: b["email"])
            row["sales"], row["commission"] = round(row["sales"], 2), round(row["commission"], 2)
        self._json(200, {"ok": True, "whop_payments": len(whop), "whop_paid": sum(1 for w in whop.values() if w["paid"]),
                         "tagged_checkouts": sum(1 for w in whop.values() if w["paid"] and w["ref"]), "unsynced": unsynced,
                         "fixes": fixes, "issues": issues,
                         "affiliates": sorted(out.values(), key=lambda r: -r["commission"])})

    def _membership_change(self, data, valid):
        """A TradeVault membership ended (or is valid again). Ended counts only when none of the
        member's other TradeVault memberships is still valid, so an upgrade doesn't flag anyone."""
        try:
            sys.path.insert(0, sys_path)
            import _tv_aff
            import _tv_db
            import _tv_whop
            mid = str(data.get("id") or "")
            c = _tv_aff.conn(); cur = c.cursor()
            cur.execute("SELECT email FROM tv_payments WHERE membership_id = %s LIMIT 1", (mid,))
            row = cur.fetchone()
            email = row[0] if row else ""
            if not email and tv_title(data):
                memb = data.get("member") if isinstance(data.get("member"), dict) else {}
                email = (find_email(data) or self._email_for(
                    {"member_id": memb.get("id") or data.get("member_id"), "user": data.get("user")}, {}, [])).lower()
            cur.execute("SELECT contact_id FROM tv_members WHERE lower(email) = %s", (email,))
            row = cur.fetchone()
            others = [m for m in _tv_whop.membership_ids(cur, email) if m != mid] if row and not valid else []
            c.commit()
            c.close()  # before _tv_db writes tv_members on its own connection
            if not (email and row):
                return
            if valid:
                _tv_db.set_ended(row[0], False)
            else:
                still = any(str(_tv_whop.whop("GET", "/api/v1/memberships/" + m).get("status") or "") in _tv_whop.VALID
                            for m in others)
                if not still:
                    _tv_db.set_ended(row[0], True)
            print("TV_MEMBERSHIP", "valid" if valid else "ended", email[:3] + "***", file=sys.stderr)
        except Exception as e:
            print("TV_MEMBERSHIP_ERR:", e, file=sys.stderr)

    def _members_sync(self):
        """Admin only (Sync Whop on the members board): write every member's setup answers onto their
        Whop memberships and mark members whose memberships have all ended. ?from=N continues a run."""
        sys.path.insert(0, sys_path)
        from _auth import verify_token
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not verify_token(auth[7:]):
            self._json(401, {"ok": False, "error": "Unauthorized"})
            return
        if not WHOP_API_KEY:
            self._json(500, {"ok": False, "error": "WHOP_API_KEY is not set in Vercel"})
            return
        import re
        import _tv_aff
        import _tv_db
        import _tv_whop
        m = re.search(r"from=(\d+)", self.path)
        start, started = int(m.group(1)) if m else 0, time.time()
        rows = sorted(_tv_db.all_members().items())
        out = {"ok": True, "total": len(rows), "written": 0, "ended": 0, "errors": 0, "no_whop": []}
        c = _tv_aff.conn(); cur = c.cursor()
        i = start
        while i < len(rows) and time.time() - started < 40:
            cid, row = rows[i]
            r = _tv_whop.sync(cur, row)
            c.commit()
            out["written"] += r["written"]
            out["errors"] += r["errors"]
            if not r["memberships"]:
                out["no_whop"].append(row.get("email"))
            elif r["valid"] is False and not r["errors"]:
                if not row.get("ended_at"):
                    _tv_db.set_ended(cid, True)
                    out["ended"] += 1
            elif r["valid"] and row.get("ended_at"):
                _tv_db.set_ended(cid, False)
            i += 1
        c.close()
        out["next"] = i if i < len(rows) else None
        self._json(200, out)

    def _keep(self, event_type, raw_body):
        try:
            sys.path.insert(0, sys_path)
            import _tv_aff
            c = _tv_aff.conn(); cur = c.cursor()
            cur.execute(EVENT_TABLE)
            cur.execute("INSERT INTO whop_events (event, body) VALUES (%s, %s)", (event_type[:60], raw_body.decode("utf-8", "replace")))
            c.commit(); c.close()
        except Exception as e:
            print("event keep failed:", e, file=sys.stderr)

    def _log_sig(self, event_type, scheme):
        try:
            sys.path.insert(0, sys_path)
            import _tv_aff
            c = _tv_aff.conn(); cur = c.cursor()
            cur.execute(SIG_TABLE)
            names = ",".join(sorted(k.lower() for k in self.headers.keys() if "sig" in k.lower() or k.lower().startswith("webhook")))
            cur.execute("INSERT INTO whop_sig_log (event, scheme, headers) VALUES (%s, %s, %s)",
                        (event_type[:60], scheme or "none", names[:300]))
            cur.execute("DELETE FROM whop_sig_log WHERE id < (SELECT MAX(id) - 50 FROM whop_sig_log)")
            c.commit(); c.close()
        except Exception as e:
            print("sig log failed:", e, file=sys.stderr)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(length)

            sys.path.insert(0, sys_path)
            import _whop_sig
            scheme = _whop_sig.check(dict(self.headers.items()), raw_body, WHOP_SECRET)
            try:
                peek = json.loads(raw_body).get("event", "") or json.loads(raw_body).get("type", "")
            except Exception:
                peek = ""
            self._log_sig(str(peek), scheme)
            if ENFORCE_SIG and not scheme:
                self._json(401, {"error": "invalid signature"})
                return

            event = json.loads(raw_body)
            # Whop v1 webhooks name the event in "type"; older ones used "event".
            event_type = event.get("type") or event.get("event") or ""
            if event_type.startswith(("payment.", "membership.", "member.", "refund.")):
                self._keep(event_type, raw_body)

            print("WHOP EVENT:", event_type, str((event.get("data") or {}).get("id") or "")[:40], file=sys.stderr)

            # #payment-confirmations-us30 is for Sniper sales only: TradeVault payments stay out of it.
            if event_type in SLACK_EVENTS:
                d = event.get("data", {}) or {}
                pay = d.get("payment") if isinstance(d.get("payment"), dict) else {}
                if not (tv_title(d) or tv_title(pay)):
                    is_tv, full = self._linked_payment(event_type, d)
                    if not is_tv:
                        self._notify_slack(event_type, with_buyer(d, full))

            # A refunded TradeVault payment earns its affiliate nothing.
            if event_type in ("payment.refunded", "refund.created", "refund.updated"):
                d = event.get("data", {}) or {}
                pay = d.get("payment") if isinstance(d.get("payment"), dict) else {}
                pay_id = d.get("payment_id") or pay.get("id") or (d.get("id") if event_type == "payment.refunded" else None)
                if pay_id:
                    sys.path.insert(0, sys_path)
                    import _tv_aff
                    _tv_aff.refund(str(pay_id))

            # Membership ended / came back: drives "Remove access" on the members board.
            if event_type in ("membership.deactivated", "membership.went_invalid",
                              "membership.activated", "membership.went_valid"):
                self._membership_change(event.get("data", {}) or {},
                                        event_type in ("membership.activated", "membership.went_valid"))
                # An upgrade the member paid nothing for today (e.g. a promo code covered the
                # difference) may never send payment.succeeded: the new membership going live cancels the old.
                d = event.get("data", {}) or {}
                if event_type in ("membership.activated", "membership.went_valid") and \
                        isinstance(d.get("metadata"), dict) and d["metadata"].get("tv_upgrade_from"):
                    sys.path.insert(0, sys_path)
                    import _tv_aff, _tv_upgrade
                    try:
                        u = d.get("user") if isinstance(d.get("user"), dict) else {}
                        c = _tv_aff.conn()
                        _tv_upgrade.finish(c.cursor(), d, (u.get("email") or "").strip().lower())
                        c.commit()
                        c.close()
                    except Exception as e:
                        print("TV_UPGRADE_FINISH_ERR:", e, file=sys.stderr)

            if event_type not in ("payment.succeeded", "membership.went_valid",
                                   "membership.activated", "member.created"):
                self._json(200, {"ok": True, "skipped": event_type})
                return

            status, out = self._purchase(event_type, event.get("data", {}) or {})
            self._json(status, out)

        except Exception as e:
            self._json(500, {"error": str(e)})

    def _purchase(self, event_type, data):
        """Tag the buyer in GHL and record the purchase (members board + affiliate commission)."""
        # membership.activated nests user under data.user; member.created may use data directly
        user  = data.get("user") or data.get("customer") or {}
        plan  = data.get("plan") or {}
        prod  = data.get("product") or {}
        bill  = data.get("billing_address") or {}
        memb  = data.get("member") or {}
        user, plan, prod, bill, memb = [x if isinstance(x, dict) else {} for x in (user, plan, prod, bill, memb)]

        email = (user.get("email") or memb.get("email") or data.get("email") or data.get("user_email") or "").strip().lower()
        name  = (user.get("name") or bill.get("name") or user.get("username") or
                 user.get("display_name") or "").strip()
        phone = (user.get("phone_number") or memb.get("phone") or data.get("phone") or "").strip()
        slug  = str(plan.get("slug") or plan.get("id") or
                    data.get("plan_id") or data.get("product_slug") or "").strip()
        title = str(prod.get("title") or prod.get("name") or
                    plan.get("title") or plan.get("name") or "").strip()
        bootcamp = is_bootcamp(data, plan)
        if bootcamp and "tradevault" not in title.lower().replace(" ", ""):
            title = BOOTCAMP_TITLE  # so it's tagged and recorded as an Elite trial, not a Sniper purchase

        if not email:
            # v1 membership events can omit the email; payment.succeeded carries it. 200 so Whop doesn't retry.
            return 200, {"ok": True, "skipped": "no email", "event": event_type}

        parts = name.split(" ", 1)
        first = parts[0] if parts else ""
        last  = parts[1] if len(parts) > 1 else ""
        tags  = purchase_tags(slug, title)
        paid_at = data.get("paid_at") or data.get("created_at") or None
        if isinstance(paid_at, (int, float)):
            import datetime
            paid_at = datetime.datetime.fromtimestamp(paid_at, datetime.timezone.utc).isoformat()

        if "tradevault-purchased" in tags:
            # Before GHL: if their email changed, the contact moves first rather than a second one appearing.
            sys.path.insert(0, sys_path)
            import _tv_aff
            mem = data.get("membership")
            mem_id = data.get("membership_id") or (mem.get("id") if isinstance(mem, dict) else mem)
            # A Whop transfer arrives as a $0 "purchase" on the new account: keep it on the member's original card.
            meta0 = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            tid = str(mem_id or (data.get("id") if event_type.startswith("membership.") else "") or "")
            if tid and not (meta0.get("tv_tier") or meta0.get("tv_upgrade_from")) and \
                    (event_type != "payment.succeeded" or not money(data.get("total"))):
                try:
                    import _tv_transfer
                    tc = _tv_aff.conn()
                    card = _tv_transfer.handle(tc.cursor(), tid, email)
                    tc.commit()
                    tc.close()
                    if card:
                        email = card
                except Exception as e:
                    print("TV_TRANSFER_ERR:", e, file=sys.stderr)
            email = _tv_aff.current_email(email, str(mem_id) if mem_id and event_type == "payment.succeeded" else None)

        # Free-trial signups get tv-trial; checkouts opened from an ad get tv-src-meta-ads + tv-ad-<ad>.
        meta_src = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        is_trial = converted = False
        if "tradevault-purchased" in tags:
            try:
                sys.path.insert(0, sys_path)
                import _tv_meta
                paid_now = event_type == "payment.succeeded" and bool(money(data.get("total")) or money(data.get("usd_total")))
                is_trial = not paid_now and (
                    str(data.get("status") or "").lower() == "trialing" or "trial" in title.lower()
                    or bool(meta_src.get("tv_trial")) or bool(plan.get("trial_period_days"))
                    or str(prod.get("route") or "") == "tradevault-elite-copy-e7"
                    or _tv_meta.is_trial_plan(plan.get("id") or data.get("plan_id")))
                tags = tags + (["tv-trial"] if is_trial else []) + _tv_meta.source_tags(meta_src)
                # Day 8: the first real charge on the trial plan. Unlocks the full Elite setup flow (see _trial_converted).
                converted = paid_now and (bool(meta_src.get("tv_trial")) or "trial" in title.lower()
                                          or _tv_meta.is_trial_plan(plan.get("id") or data.get("plan_id")))
                if converted:
                    tags = tags + ["tv-trial-converted"]
            except Exception as e:
                print("TV_SRC_TAGS_ERR:", e, file=sys.stderr)
            if bootcamp and "tv-bootcamp-jan27" not in tags:
                tags = tags + ["tv-bootcamp-jan27"]
            if bootcamp and is_trial:
                # Whop counts trial days from each signup: move this one's first charge to 11 Jan.
                import _tv_bootcamp
                mem = data.get("membership")
                mid = str((mem.get("id") if isinstance(mem, dict) else mem) or data.get("membership_id")
                          or (data.get("id") if event_type.startswith("membership.") else "") or "")
                if mid.startswith("mem_"):
                    _tv_bootcamp.align(mid, data if event_type.startswith("membership.") else None)

        ghl_result = self._ghl_upsert(email, first, last, phone, tags, jay="tradevault-purchased" not in tags)
        if converted and ghl_result.get("contact"):
            self._trial_converted(ghl_result["contact"], email)
        try:
            sys.path.insert(0, sys_path)
            import _jb_academy
            if _jb_academy.is_course_product(title):
                # Their Sniper Academy sign-in link, for the onboarding email's "Watch the course" button.
                import _tv_aff
                _tv_aff.ghl_tag(email, "", [], fields={"sniper_academy_link": _jb_academy.link(email, _jb_academy.WELCOME_TTL)}, jay=True)
        except Exception as e:
            print("JB_ACADEMY_LINK_ERR:", e, file=sys.stderr)
        if "tradevault-purchased" in tags and ghl_result.get("contact"):
            sys.path.insert(0, sys_path)
            import _tv_db
            tier = next((t.split("-", 1)[1] for t in tags if t in ("tradevault-tools", "tradevault-community", "tradevault-elite")), "")
            _tv_db.record_purchase(ghl_result["contact"], email, tier, title, paid_at)
        if "tradevault-purchased" in tags:
            # Every TradeVault payment is logged for the TradeVault affiliate programme.
            amount = None
            for k in ("usd_total", "total", "final_amount", "subtotal", "amount"):
                amount = money(data.get(k))
                if amount:
                    break
            if event_type == "payment.succeeded" and data.get("id") and amount:
                sys.path.insert(0, sys_path)
                import _tv_aff
                tier = next((t.split("-", 1)[1] for t in tags if t in ("tradevault-tools", "tradevault-community", "tradevault-elite")), "")
                mem = data.get("membership")
                mem_id = data.get("membership_id") or (mem.get("id") if isinstance(mem, dict) else mem)
                _tv_aff.record_payment(str(data["id"]), email, amount, title, tier, paid_at,
                                       str(mem_id) if mem_id else None, name)
                # Checkout opened through /api/tv-checkout carries the affiliate code: credit it now,
                # whatever browser the buyer paid in and whether or not they reach /setup.
                meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
                if meta.get("tv_ref"):
                    _tv_aff.claim(email, str(meta["tv_ref"]), tier)
                else:
                    # No code on the checkout: did they sign up for the webinar through an affiliate's link?
                    _tv_aff.webinar_claim(email, tier)
                if meta.get("tv_upgrade_from"):
                    # An upgrade from /upgrade: the old membership goes now, so it never renews.
                    import _tv_upgrade
                    try:
                        c = _tv_aff.conn()
                        _tv_upgrade.finish(c.cursor(), data, email)
                        c.commit()
                        c.close()
                    except Exception as e:
                        print("TV_UPGRADE_FINISH_ERR:", e, file=sys.stderr)
            if is_trial and meta_src.get("tv_ref"):
                # A free trial through an affiliate's link: no payment yet, so the block above never credits it.
                try:
                    sys.path.insert(0, sys_path)
                    import _tv_aff
                    mem = data.get("membership") if isinstance(data.get("membership"), dict) else {}
                    _tv_aff.trial_claim(email, str(meta_src["tv_ref"]), name,
                                        data.get("renewal_period_end") or data.get("current_period_end") or mem.get("renewal_period_end") or "")
                except Exception as e:
                    print("TV_AFF_TRIAL_ERR:", e, file=sys.stderr)
            self._meta_event(event_type, data, email, phone, name, is_trial, meta_src)
        else:
            self._record_affiliate_purchase(email, slug, None)
        return 200, {"ok": True, "email": email, "tags": tags, "ghl": ghl_result}

    def _trial_converted(self, cid, email):
        """Trial member who'd done the trial setup (tv-setup-trial) just paid: TV Package -> Elite, then
        tv-setup-complete, which fires the normal Elite "setup complete" automation (all groups, signals, Copy Trader).
        Never raises; someone who hadn't done setup yet just does the normal Elite setup later."""
        try:
            c = http.client.HTTPSConnection("services.leadconnectorhq.com", timeout=8)
            c.request("GET", "/contacts/" + cid, headers={"Authorization": "Bearer " + GHL_API_KEY, "Version": "2021-07-28", "Accept": "application/json"})
            r = c.getresponse()
            ct = (json.loads(r.read() or b"{}").get("contact") or {}) if r.status < 300 else {}
            tags = {t.lower() for t in ct.get("tags") or []}
            if "tv-setup-trial" in tags and "tv-setup-complete" not in tags:
                sys.path.insert(0, sys_path)
                import _tv_aff
                _tv_aff.ghl_tag(email, "", ["tv-setup-complete"], fields={"tv_package": "Elite"})
                print("TV_TRIAL_CONVERTED: setup unlocked", email, file=sys.stderr)
            else:
                print("TV_TRIAL_CONVERTED:", email, "setup_trial" if "tv-setup-trial" in tags else "no trial setup", file=sys.stderr)
        except Exception as e:
            print("TV_TRIAL_CONVERTED_ERR:", e, file=sys.stderr)

    def _meta_event(self, event_type, data, email, phone, name, is_trial, meta):
        """Remember where the signup came from, and send StartTrial / Purchase to Meta (CAPI). Never raises."""
        try:
            sys.path.insert(0, sys_path)
            import _tv_aff, _tv_meta
            mem = data.get("membership")
            mem_id = data.get("membership_id") or (mem.get("id") if isinstance(mem, dict) else mem) or \
                (data.get("id") if event_type.startswith("membership.") else None)
            amount = 0
            if event_type == "payment.succeeded":
                for k in ("usd_total", "total", "final_amount", "subtotal", "amount"):
                    amount = money(data.get(k)) or 0
                    if amount:
                        break
            c = _tv_aff.conn()
            cur = c.cursor()
            clk = _tv_meta.click(cur, meta.get("tv_click"))
            _tv_meta.remember_signup(cur, email, str(mem_id or ""), "trial" if is_trial else "paid", meta, clk)
            c.commit()
            src, ad = meta.get("tv_src") or "", meta.get("tv_ad") or ""
            if amount and data.get("id"):
                r = _tv_meta.send(cur, "Purchase", "pay-" + str(data["id"]), email, phone, name, amount, clk=clk, src=src, ad=ad)
            elif is_trial and mem_id:
                r = _tv_meta.send(cur, "StartTrial", "trial-" + str(mem_id), email, phone, name, 0, clk=clk, src=src, ad=ad)
            else:
                r = "none"
            c.commit()
            c.close()
            print("TV_META_EVENT:", event_type, email, src, ad, r, file=sys.stderr)
        except Exception as e:
            print("TV_META_EVENT_ERR:", e, file=sys.stderr)

    def _notify_slack(self, event_type, data):
        """Post a payment line to #payment-confirmations-us30. Never breaks the webhook."""
        if not SLACK_WEBHOOK_PAYMENTS:
            return
        try:
            icon, label = SLACK_EVENTS[event_type]
            user = data.get("user") or data.get("customer") or data.get("member") or {}
            if not isinstance(user, dict):
                user = {}
            plan = data.get("plan") or {}
            prod = data.get("product") or {}
            if not isinstance(plan, dict):
                plan = {}
            if not isinstance(prod, dict):
                prod = {}
            bill  = data.get("billing_address") or {}
            if not isinstance(bill, dict):
                bill = {}
            name  = (user.get("name") or bill.get("name") or user.get("username") or data.get("name") or "").strip()
            email = (user.get("email") or data.get("email") or data.get("user_email") or "").strip()
            slug  = str(plan.get("slug") or plan.get("id") or data.get("plan_id") or "").strip()
            product = (prod.get("title") or prod.get("name") or plan.get("title") or plan.get("name") or slug or "Unknown product")
            if "tradevault" in product.lower().replace(" ", ""):
                return

            amount = None
            for k in ("total", "final_amount", "usd_total", "subtotal", "amount", "amount_after_fees"):
                amount = money(data.get(k))
                if amount is not None:
                    break
            if amount is None:
                amount = PLAN_PRICES.get(slug)
            currency = (data.get("currency") or "usd").upper()
            amt = f"${amount:,.2f} {currency}" if amount is not None else "amount n/a"

            lines = [f"{icon} *{label}: {amt}*",
                     f"*Name:* {name or 'n/a'}",
                     f"*Email:* {email or 'n/a'}",
                     f"*Product:* {product}"]
            pid = data.get("id")
            if pid:
                lines.append(f"*Whop ID:* `{pid}`")
            if event_type == "payment.failed":
                reason = data.get("failure_message") or data.get("failure_reason") or ""
                if reason:
                    lines.append(f"*Reason:* {reason}")

            payload = json.dumps({"text": "\n".join(lines)}).encode()
            conn = http.client.HTTPSConnection("hooks.slack.com", timeout=5)
            conn.request("POST", SLACK_WEBHOOK_PAYMENTS.replace("https://hooks.slack.com", ""),
                         payload, {"Content-Type": "application/json"})
            r = conn.getresponse()
            print("SLACK_PAYMENT:", r.status, file=sys.stderr)
        except Exception as e:
            print("SLACK_PAYMENT_ERR:", e, file=sys.stderr)

    def _ghl_upsert(self, email, first, last, phone, tags, jay=False):
        """Upsert the contact, then ADD tags (never removes existing ones like pdf-optin). jay: Jay's sub-account."""
        key, loc = (JB_GHL_API_KEY, JB_GHL_LOCATION) if jay else (GHL_API_KEY, GHL_LOCATION)
        if not key:
            print("GHL_UPSERT: no GHL_API_KEY set", file=sys.stderr)
            return {"error": "no api key"}

        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
            "Version": "2021-07-28",
        }
        host = "services.leadconnectorhq.com"

        try:
            payload = {"locationId": loc, "email": email, "source": "Whop purchase"}
            if first:
                payload["firstName"] = first
            if last:
                payload["lastName"] = last
            if phone:
                payload["phone"] = phone

            conn = http.client.HTTPSConnection(host, timeout=10)
            conn.request("POST", "/contacts/upsert", json.dumps(payload), headers)
            res  = conn.getresponse()
            body = res.read()
            print("GHL_UPSERT:", res.status, body[:300], file=sys.stderr)
            cid = ((json.loads(body or b"{}").get("contact") or {}).get("id")) if res.status < 300 else None
            if not cid:
                return {"status": res.status, "body": body.decode()[:300]}

            conn2 = http.client.HTTPSConnection(host, timeout=10)
            conn2.request("POST", "/contacts/" + cid + "/tags", json.dumps({"tags": tags}), headers)
            res2  = conn2.getresponse()
            body2 = res2.read()
            print("GHL_TAGS:", res2.status, body2[:300], file=sys.stderr)
            return {"status": res2.status, "contact": cid}
        except Exception as e:
            print("GHL_UPSERT_ERR:", e, file=sys.stderr)
            return {"error": str(e)}

    def _record_affiliate_purchase(self, email, slug, amount_usd_override):
        """Attribute a Whop purchase to an affiliate if we have prior tracking events."""
        if not email:
            return
        try:
            import psycopg2
            db_url = os.environ.get("DATABASE_URL", "")
            if not db_url:
                return
            PLAN_AMOUNTS = {
                "sniper-basic-ed":    999.0,
                "sniper-accelerator": 5999.0,
                "sniper-elite-72":    9999.0,
            }
            amount_usd = amount_usd_override or PLAN_AMOUNTS.get(slug, 0)

            conn = psycopg2.connect(db_url)
            cur  = conn.cursor()

            # Idempotency: skip if purchased event already exists for this email
            cur.execute(
                "SELECT id FROM jb_aff_events WHERE visitor_email = %s AND event_type = 'purchased' LIMIT 1",
                (email,)
            )
            if cur.fetchone():
                cur.close(); conn.close()
                return

            # Find affiliate from most recent optin or call_booked event
            cur.execute("""
                SELECT e.affiliate_id, a.commission_pct
                FROM jb_aff_events e
                JOIN jb_affiliates a ON a.id = e.affiliate_id
                WHERE e.visitor_email = %s
                  AND e.event_type IN ('optin', 'call_booked')
                  AND a.status = 'active'
                ORDER BY e.created_at DESC LIMIT 1
            """, (email,))
            row = cur.fetchone()
            if not row:
                cur.close(); conn.close()
                return

            aff_id, commission_pct = row
            commission = round(float(amount_usd) * commission_pct / 100, 2)

            cur.execute("""
                INSERT INTO jb_aff_events
                  (affiliate_id, event_type, visitor_email, plan, amount_usd, commission_usd, commission_status)
                VALUES (%s, 'purchased', %s, %s, %s, %s, 'pending')
            """, (aff_id, email, slug, amount_usd, commission))
            conn.commit()
            cur.close()
            conn.close()
        except Exception as e:
            print("AFF_PURCHASE_ERR:", e, file=sys.stderr)

    def _json(self, status, body):
        payload = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(payload)
