"""Promo rollout sheets for the TradeVault admin (thetradevault.co/admin/promos).

Jay (or whoever runs a promo) fills one in, and Alex builds the pages, checkouts, emails and ads from it.
Two ways in:
  - admin: an admin token (Authorization: Bearer) and the analytics password (X-Analytics-Pass), like Projects.
  - a promo's own fill-in link (?k=<token>), for someone without an admin login (e.g. Ty). It opens that one
    promo only: read it and save answers. It can't list, create or delete promos.

Route: /api/tv-promo?action=<action>
  list    GET   admin            -> {promos: [{id, name, status, filled, updated_at, updated_by, token}]}
  get     GET   admin ?id= | ?k= -> {promo: {id, name, status, data, token?, updated_at, updated_by}}
  new     POST  admin {name}     -> {promo}
  save    POST  admin {id} | ?k= {changes: {field: text}, status?, by?} -> {promo}
                Only the fields sent are changed, so two people filling in different parts don't overwrite each other.
  delete  POST  admin {id}
"""
import json
import os
import re
import secrets
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(__file__))
from _auth import verify_token
import hashlib
import hmac

# The same second lock as Analytics and Projects (tv-pm.py): salted hash only, env TV_ANALYTICS_PASSWORD replaces it.
PASS_SALT = "1cd0c4abafd232acb8a6124e4e3ba085"
PASS_HASH = "a784bb07a38b075cb9d8d316dcf961c49448e6d3c3bc4686703477a07d31f129"


def pass_ok(given):
    given = (given or "").strip()
    env = os.environ.get("TV_ANALYTICS_PASSWORD", "")
    if env:
        return hmac.compare_digest(given.encode(), env.encode())
    h = hashlib.pbkdf2_hmac("sha256", given.encode(), bytes.fromhex(PASS_SALT), 300000).hex()
    return hmac.compare_digest(h, PASS_HASH)


DATABASE_URL = os.environ.get("DATABASE_URL", "")
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
STATUSES = ("draft", "ready", "live", "done")

# The first sheet, filled in with what Jay and Ty have already sent (21 Dec 2026). Blank = still needed.
SEED = ("New Year: Slingshot Gold Bootcamp + 30-Day Accelerator", {
    "owner": "Bootcamp: Jay. Accelerator: Ty and Jay.",
    "kind": "free_to_paid",
    "goal": "10 to 30 people in the Accelerator for this first round. We run it again in March and summer.",
    "ads_start": "2026-12-21",
    "free_start": "2027-01-04",
    "free_end": "2027-01-11",
    "paid_start": "2027-01-11",
    "doors_close": "2027-01-10",
    "dates_other": "Free access to the rest of the Vault starts the day they sign up and runs until 11 Jan, "
                   "so signing up earlier gets more free days.\nTy is away 5 to 8 Jan.",
    "free_name": "Free Slingshot Gold Bootcamp",
    "free_what": "Slingshot scanner access.\n5 live sessions with Jay: structure, pullbacks and profit.\n"
                 "BONUS: free access to all the other educators, scanners and the basic Academy until 11 Jan, "
                 "the same as the free trial.",
    "free_access": "Everything in the free trial from sign-up until 11 Jan.\nSlingshot only from 4 Jan (it's ready, but access opens on the 4th).",
    "paid_name": "30-Day Trading Accelerator (Ty + Jay)",
    "paid_promise": "A year of learning in 30 days. Most traders have indicators but don't know the strategy behind them. We close that gap.",
    "paid_what": "Live group call with Ty and Jay every second day (3 to 4 a week).\n"
                 "Homework days in between, inside TradeVault in its own program folder, with Hiffy as homework coach.\n"
                 "Weeks 1 to 3: market structure, liquidity and the patterns behind every good trade.\n"
                 "Week 4: Smart Shot and Killshot, the bridge into TradeVault.",
    "paid_for": "Traders stuck at break-even who want to get consistently profitable, on their own accounts and prop firms.",
    "paid_not_for": "Brand-new traders. Basics are covered for 3 days max, then it goes straight into the real stuff.",
    "price_full": "$997",
    "price_regular": "$1,500",
    "price_member": "About 20% off for TradeVault members (exact price?)",
    "price_plan": "Deposit, then 2 payments (not 3: people could stop at the end).\n"
                  "Alex's suggestion: $297 deposit, $375 on 11 Jan, $375 on 25 Jan. All paid by week 2.",
    "webinars": "Mon 28 Dec, 7PM ET\nWed 30 Dec, 7PM ET",
    "closers": "Jay, Ty or Jake",
    "after_webinar": "Buy now, or book a call with Jay, Ty or Jake.\nSeparate pay page for the Skool group and TradeVault members.",
    "ads_videos": "Jay is recording the ad videos on 22 Dec.",
    "ads_avoid": "No profit or income promises in the ads (Meta rejects them). Keep the ads about learning and the free bootcamp.",
})


def log(*a):
    print(*a, file=sys.stderr, flush=True)


_ready = False


def conn():
    global _ready
    import psycopg2
    c = psycopg2.connect(DATABASE_URL, connect_timeout=5)
    if not _ready:
        cur = c.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tv_promos (
                id          BIGSERIAL PRIMARY KEY,
                name        TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'draft',
                token       TEXT NOT NULL UNIQUE,
                data        JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_by  TEXT NOT NULL DEFAULT '',
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_by  TEXT NOT NULL DEFAULT '',
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS tv_promo_flags (k TEXT PRIMARY KEY);
        """)
        cur.execute("INSERT INTO tv_promo_flags (k) VALUES ('seed_ny27') ON CONFLICT DO NOTHING RETURNING k")
        if cur.fetchone():
            cur.execute("INSERT INTO tv_promos (name, token, data, created_by, updated_by) VALUES (%s, %s, %s, 'Alex', 'Alex')",
                        (SEED[0], secrets.token_urlsafe(18), json.dumps(SEED[1])))
        cur.execute("INSERT INTO tv_promo_flags (k) VALUES ('split_ny27') ON CONFLICT DO NOTHING RETURNING k")
        if cur.fetchone():
            _split_ny27(cur)
        c.commit()
        _ready = True
    return c


# Jay, 21 Dec: the Gold Bootcamp and the Accelerator are different offers, so the first sheet becomes two.
# Whatever's been typed into the shared sheet moves with it; nothing is lost.
ACCEL_KEYS = ("goal", "ads_start", "doors_close", "paid_start", "paid_end", "paid_name", "paid_promise", "paid_what",
              "paid_for", "paid_not_for", "paid_bonus", "paid_spots", "paid_where", "price_full", "price_regular",
              "price_member", "price_skool", "price_plan", "price_codes", "refunds", "webinars", "paid_calls",
              "closers", "calendar", "call_length", "after_webinar")
BOTH_KEYS = ("site", "brand_from", "ads_budget", "ads_where", "ads_videos", "ads_angles", "ads_avoid", "approver", "notes")


def _split_ny27(cur):
    cur.execute("SELECT id, data FROM tv_promos WHERE name = %s ORDER BY id LIMIT 1", (SEED[0],))
    r = cur.fetchone()
    if not r:
        return
    pid, d = r[0], dict(r[1] or {})
    acc = {k: d.pop(k) for k in ACCEL_KEYS if k in d}
    acc.update({k: d[k] for k in BOTH_KEYS if k in d})
    if d.get("owner") == SEED[1]["owner"]:
        d["owner"], acc["owner"] = "Jay", "Ty and Jay"
    else:
        acc["owner"] = d.get("owner", "")
    if d.get("kind") == "free_to_paid":
        d["kind"] = "free"
    acc["kind"] = "free_to_paid"
    acc.setdefault("free_name", "Free live webinars")
    acc.setdefault("free_start", "2026-12-28")
    acc.setdefault("free_end", "2026-12-30")
    if d.get("dates_other") == SEED[1]["dates_other"]:
        d["dates_other"] = SEED[1]["dates_other"].split("\n")[0]
        acc["dates_other"] = "Ty is away 5 to 8 Jan."
    cur.execute("UPDATE tv_promos SET name = %s, data = %s, updated_at = NOW() WHERE id = %s",
                ("Free Slingshot Gold Bootcamp (4 to 11 Jan)", json.dumps(d), pid))
    cur.execute("INSERT INTO tv_promos (name, token, data, created_by, updated_by) VALUES (%s, %s, %s, 'Alex', 'Alex')",
                ("30-Day Trading Accelerator (Ty + Jay), starts 11 Jan", secrets.token_urlsafe(18), json.dumps(acc)))


def _filled(data):
    return sum(1 for k, v in (data or {}).items() if isinstance(v, str) and v.strip())


def _row(r, admin):
    p = {"id": r[0], "name": r[1], "status": r[2], "data": r[4] or {}, "updated_by": r[5],
         "updated_at": r[6].isoformat() if r[6] else None}
    if admin:
        p["token"] = r[3]
    return p


COLS = "id, name, status, token, data, updated_by, updated_at"


class handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_OPTIONS(self):
        self._json(204, None)

    def _q(self, k):
        return (parse_qs(urlparse(self.path).query).get(k) or [""])[0]

    def _who(self):
        """('admin', user) | ('link', token) | None after sending the error."""
        if not DATABASE_URL:
            self._json(500, {"ok": False, "error": "DATABASE_URL is not set"})
            return None
        k = self._q("k")
        if k:
            if not TOKEN_RE.match(k):
                self._json(404, {"ok": False, "error": "This link doesn't work. Ask Alex for a new one."})
                return None
            return ("link", k)
        auth = self.headers.get("Authorization", "")
        user = verify_token(auth[7:]) if auth.startswith("Bearer ") else None
        if not user:
            self._json(401, {"ok": False, "error": "Unauthorized"})
            return None
        if not pass_ok(self.headers.get("X-Analytics-Pass")):
            self._json(403, {"ok": False, "locked": True, "error": "Wrong password"})
            return None
        return ("admin", str(user)[:60])

    def _one(self, cur, who, pid=None):
        if who[0] == "link":
            cur.execute("SELECT " + COLS + " FROM tv_promos WHERE token = %s", (who[1],))
        else:
            cur.execute("SELECT " + COLS + " FROM tv_promos WHERE id = %s", (int(pid or 0),))
        r = cur.fetchone()
        return _row(r, who[0] == "admin") if r else None

    def do_GET(self):
        who = self._who()
        if not who:
            return
        a = self._q("action")
        try:
            c = conn()
            cur = c.cursor()
            if a == "list" and who[0] == "admin":
                cur.execute("SELECT " + COLS + " FROM tv_promos ORDER BY updated_at DESC")
                out = []
                for r in cur.fetchall():
                    p = _row(r, True)
                    p["filled"] = _filled(p.pop("data"))
                    out.append(p)
                c.close()
                return self._json(200, {"ok": True, "promos": out})
            if a == "get":
                p = self._one(cur, who, self._q("id"))
                c.close()
                if not p:
                    return self._json(404, {"ok": False, "error": "That promo sheet isn't there any more. Ask Alex for a new link."})
                return self._json(200, {"ok": True, "promo": p})
            c.close()
            self._json(404, {"ok": False, "error": "unknown action"})
        except Exception as e:
            log("TV_PROMO_ERR:", a, e)
            self._json(500, {"ok": False, "error": "Couldn't load that. Try again."})

    def do_POST(self):
        who = self._who()
        if not who:
            return
        a = self._q("action")
        try:
            b = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)) or b"{}")
            if not isinstance(b, dict):
                raise ValueError
        except Exception:
            return self._json(400, {"ok": False, "error": "Invalid JSON"})
        admin = who[0] == "admin"
        try:
            c = conn()
            cur = c.cursor()
            if a == "new" and admin:
                name = str(b.get("name") or "").strip()[:160] or "New promo"
                cur.execute("INSERT INTO tv_promos (name, token, created_by, updated_by) VALUES (%s, %s, %s, %s) RETURNING id",
                            (name, secrets.token_urlsafe(18), who[1], who[1]))
                pid = cur.fetchone()[0]
            elif a == "delete" and admin:
                cur.execute("DELETE FROM tv_promos WHERE id = %s", (int(b.get("id") or 0),))
                c.commit()
                c.close()
                return self._json(200, {"ok": True})
            elif a == "save":
                p = self._one(cur, who, b.get("id"))
                if not p:
                    c.close()
                    return self._json(404, {"ok": False, "error": "That promo sheet isn't there any more."})
                pid = p["id"]
                ch = b.get("changes") if isinstance(b.get("changes"), dict) else {}
                clean = {}
                for k, v in list(ch.items())[:80]:
                    if KEY_RE.match(str(k)) and isinstance(v, (str, int, float)):
                        clean[str(k)] = str(v)[:8000]
                by = who[1] if admin else (str(b.get("by") or "").strip()[:60] or "Fill-in link")
                name = str(b.get("name") or "").strip()[:160]
                status = b.get("status") if b.get("status") in STATUSES else None
                cur.execute("""UPDATE tv_promos SET data = data || %s::jsonb,
                                   name = CASE WHEN %s <> '' THEN %s ELSE name END,
                                   status = COALESCE(%s, status), updated_by = %s, updated_at = NOW()
                               WHERE id = %s""",
                            (json.dumps(clean), name, name, status, by, pid))
            else:
                c.close()
                return self._json(404, {"ok": False, "error": "unknown action"})
            c.commit()
            cur.execute("SELECT " + COLS + " FROM tv_promos WHERE id = %s", (pid,))
            out = _row(cur.fetchone(), admin)
            c.close()
            self._json(200, {"ok": True, "promo": out})
        except (ValueError, TypeError):
            self._json(400, {"ok": False, "error": "Couldn't read that."})
        except Exception as e:
            log("TV_PROMO_ERR:", a, e)
            self._json(500, {"ok": False, "error": "Couldn't save that. Try again."})

    def _json(self, status, body):
        raw = json.dumps(body, separators=(",", ":")).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Analytics-Pass")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if raw:
            self.wfile.write(raw)
