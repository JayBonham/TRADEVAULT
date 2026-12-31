"""Access audit: who has TradeVault access vs who is actually paying in Whop (page: thetradevault.co/admin/access).

GET  (admin token) -> {ok, whop:{...counts}, groups:{paying, cancelling, trial, past_due, ended, no_whop}, whop_only:[...]}
     Everyone on the members board (GHL tradevault-purchased, not hidden) is matched by email to every Whop
     membership on a TradeVault product and put in one group:
       paying      Whop active, renewing
       cancelling  Whop active but cancelled: access until the period ends
       trial       Whop trialing (free trial / bootcamp, first payment not taken yet)
       past_due    Whop past_due: a payment failed, Whop is retrying
       ended       has Whop memberships but none is active/trialing/past_due: stopped paying, remove access
       no_whop     no TradeVault membership in Whop under their email (partner, comped, or bought with another email)
     whop_only: active/trialing Whop memberships nobody on the board has (bought, but not on the board).
GET ?cron=1 (Vercel cron, daily 07:00 UTC) does the same flagging automatically.
POST {action:"flag_ended"} -> marks every "ended" member as ended in tv_members (creating the row if needed),
     so they show under "Remove access" on the members board. Returns {ok, flagged}.
"""
import datetime
import importlib.util
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(__file__))
from _auth import verify_token  # noqa: E402
import _tv_db  # noqa: E402
import _tv_whop as W  # noqa: E402
import _jb_admin as A  # noqa: E402

_spec = importlib.util.spec_from_file_location("tv_members_mod", os.path.join(os.path.dirname(__file__), "tv-members.py"))
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

# GHL rate-limits contact searches (429). The members board and this audit share the limit, so wait and retry.
_ghl_raw = M._ghl


def _ghl_retry(method, path, body=None):
    for wait in (0, 2, 4, 8, 12):
        if wait:
            time.sleep(wait)
        status, data, raw = _ghl_raw(method, path, body)
        if status != 429:
            break
    return status, data, raw


M._ghl = _ghl_retry

LIVE = ("active", "trialing", "past_due")
_cache = {"at": 0, "data": None}


def log(*a):
    print(*a, file=sys.stderr)


def _iso(v):
    if not v:
        return ""
    if isinstance(v, (int, float)):
        return datetime.datetime.fromtimestamp(v if v < 1e12 else v / 1000, datetime.timezone.utc).isoformat()
    return str(v)


def whop_memberships():
    """Every membership on a TradeVault product: [{email, name, status, cancelling, product, ends, created}]."""
    raw, after = [], ""
    for _ in range(40):
        page = W.whop("GET", "/api/v1/memberships?account_id=%s&first=100%s" % (W.WHOP_COMPANY, "&after=" + after if after else ""))
        for m in page.get("data") or []:
            if "tradevault" in A._ptitle(A._pid(m)):
                raw.append(m)
        info = page.get("page_info") or {}
        after = info.get("end_cursor") or ""
        if not (info.get("has_next_page") and after):
            break
    with ThreadPoolExecutor(8) as ex:
        who = list(ex.map(A._who, raw))
    out = []
    for m, (email, name, _u) in zip(raw, who):
        out.append({"email": email, "name": name, "status": str(m.get("status") or "?"),
                    "cancelling": bool(m.get("cancel_at_period_end")),
                    "product": A._nice(A._ptitle(A._pid(m))).replace("Tradevault", "TradeVault"),
                    "ends": _iso(m.get("renewal_period_end") or m.get("expires_at") or m.get("canceled_at")),
                    "created": _iso(m.get("created_at"))})
    return out


def _group(ms):
    if not ms:
        return "no_whop"
    st = {m["status"] for m in ms}
    if "active" in st:
        return "cancelling" if all(m["cancelling"] for m in ms if m["status"] == "active") else "paying"
    if "trialing" in st:
        return "trial"
    if "past_due" in st:
        return "past_due"
    return "ended"


def audit():
    contacts, err = M._search()
    if contacts is None:
        raise RuntimeError(err or "GHL search failed")
    contacts = [c for c in contacts if M.HIDDEN_TAG not in [t.lower() for t in c.get("tags") or []]]
    db = _tv_db.all_members()
    ms = whop_memberships()
    by_email = {}
    for m in ms:
        if m["email"]:
            by_email.setdefault(m["email"], []).append(m)

    counts = {}
    for m in ms:
        k = m["status"] + (" (cancelling)" if m["status"] == "active" and m["cancelling"] else "")
        counts[k] = counts.get(k, 0) + 1
    whop_people = {s: len({m["email"] for m in ms if m["status"] == s and m["email"]}) for s in LIVE}

    groups = {k: [] for k in ("paying", "cancelling", "trial", "past_due", "ended", "no_whop")}
    seen = set()
    for c in contacts:
        tags = [t.lower() for t in c.get("tags") or []]
        row = db.get(c.get("id")) or {}
        emails = {e for e in ((c.get("email") or "").lower().strip(), (row.get("email") or "").lower().strip()) if e}
        seen |= emails
        mine = [m for e in emails for m in by_email.get(e, [])]
        g = _group(mine)
        name = (c.get("contactName") or " ".join(filter(None, [c.get("firstName"), c.get("lastName")])) or "").strip()
        last = max(mine, key=lambda m: m["ends"] or m["created"] or "") if mine else None
        groups[g].append({
            "id": c.get("id"), "name": name.title() if name.islower() else name, "email": c.get("email") or row.get("email") or "",
            "tier": next((t for tag, t in M.TIERS if tag in tags), ""), "partner": M.PARTNER_TAG in tags,
            "assigned": M.ASSIGNED_TAG in tags, "tradingview": row.get("tradingview") or "",
            "flagged": bool(row.get("ended_at")), "removed": bool(row.get("removed_at")),
            "joined": row.get("purchased_at") or c.get("dateAdded") or "",
            "whop": [{"product": m["product"], "status": m["status"], "cancelling": m["cancelling"], "ends": m["ends"]} for m in mine],
            "ends": (last or {}).get("ends", ""),
        })
    whop_only = {}
    for m in ms:
        if m["status"] in LIVE and m["email"] and m["email"] not in seen:
            w = whop_only.setdefault(m["email"], {"email": m["email"], "name": m["name"], "whop": []})
            w["whop"].append({"product": m["product"], "status": m["status"], "cancelling": m["cancelling"], "ends": m["ends"]})
    for v in groups.values():
        v.sort(key=lambda r: (not r["assigned"], r["name"].lower()))
    return {"ok": True, "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "whop": {"memberships": len(ms), "by_status": counts, "people": whop_people},
            "board": len(contacts), "assigned": sum(1 for v in groups.values() for r in v if r["assigned"]),
            "groups": groups, "whop_only": sorted(whop_only.values(), key=lambda r: r["email"])}


def flag_ended(data):
    rows = [r for r in data["groups"]["ended"] if not r["flagged"] and not r["removed"]]
    if not rows or not _tv_db.DATABASE_URL:
        return 0
    conn, cur = _tv_db._conn()
    n = 0
    for r in rows:
        cur.execute("""INSERT INTO tv_members (contact_id, email, tier, ended_at) VALUES (%s, %s, %s, NOW())
                       ON CONFLICT (contact_id) DO UPDATE SET ended_at = COALESCE(tv_members.ended_at, NOW()), removed_at = NULL
                       WHERE tv_members.removed_at IS NULL""", (r["id"], r["email"].lower(), r["tier"] or None))
        n += cur.rowcount
    conn.commit()
    conn.close()
    return n


class handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _authed(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and verify_token(auth[7:]):
            return True
        self._json(401, {"ok": False, "error": "Unauthorized"})
        return False

    def _data(self, fresh):
        if fresh or _cache["data"] is None or time.time() - _cache["at"] > 120:
            _cache.update(at=time.time(), data=audit())
        return _cache["data"]

    def do_GET(self):
        if "cron=1" in self.path:  # Vercel cron, daily: anyone who stopped paying goes to "Remove access" by itself
            bearer = self.headers.get("Authorization", "")[7:]
            secret = os.environ.get("CRON_SECRET", "")
            if not ((secret and bearer == secret) or (bearer and verify_token(bearer))
                    or (not secret and "vercel-cron" in (self.headers.get("User-Agent") or ""))):
                return self._json(401, {"ok": False, "error": "Unauthorized"})
            try:
                d = self._data(True)
                n = flag_ended(d)
                _cache["data"] = None
                log("TV_ACCESS_CRON flagged", n)
                return self._json(200, {"ok": True, "flagged": n, "ended": len(d["groups"]["ended"])})
            except Exception as e:
                log("TV_ACCESS_ERR:", e)
                return self._json(502, {"ok": False, "error": str(e)[:300]})
        if not self._authed():
            return
        try:
            self._json(200, self._data("fresh=1" in self.path))
        except Exception as e:
            log("TV_ACCESS_ERR:", e)
            self._json(502, {"ok": False, "error": str(e)[:300]})

    def do_POST(self):
        if not self._authed():
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)) or b"{}")
            if body.get("action") != "flag_ended":
                return self._json(400, {"ok": False, "error": "unknown action"})
            n = flag_ended(self._data(True))
            _cache["data"] = None
            self._json(200, {"ok": True, "flagged": n})
        except Exception as e:
            log("TV_ACCESS_ERR:", e)
            self._json(502, {"ok": False, "error": str(e)[:300]})

    def _json(self, status, body):
        raw = json.dumps(body, default=str).encode()
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
