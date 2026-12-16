"""TradeVault project board + Alex's pay tracker for the admin (thetradevault.co/admin/projects).

Locked twice, like analytics: an admin token (Authorization: Bearer) and the analytics password
(X-Analytics-Pass). Route: /api/tv-pm?action=<action>

  all           GET     -> {tasks, payments, settings}
  task          POST    {id?, title, notes, kind: todo|idea, importance: 1..4, who: jay|alex|both, due?, done}
  task_delete   POST    {id}
  pay           POST    {id?, paid_on: YYYY-MM-DD, amount, credited, note}
  pay_delete    POST    {id}
  settings      POST    {amount, days: [1, 15] (days of the month), next_due: YYYY-MM-DD, caught_up_on: YYYY-MM-DD}
  payday_preview POST   {date?: YYYY-MM-DD} -> {subject, html, to, sends}: the payday email as it would go
  payday_test   POST    {to}  sends that email (or the next payday's, if nothing is due today) to one address
  payday        GET     Vercel cron at 15:30 + 16:30 UTC: on a payday, emails Jay (_tv_pay.TO) once at 8:30am Jay's time
                        (Los Angeles; whichever run is 8:30 there, so DST doesn't move it). No follow-ups.
"""
import datetime
import hashlib
import hmac
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(__file__))
from _auth import verify_token
import _tv_pay

DATABASE_URL = os.environ.get("DATABASE_URL", "")
# Same second lock as analytics (salted hash only; env TV_ANALYTICS_PASSWORD replaces it when set).
PASS_SALT = "1cd0c4abafd232acb8a6124e4e3ba085"
PASS_HASH = "a784bb07a38b075cb9d8d316dcf961c49448e6d3c3bc4686703477a07d31f129"

# $5k a month: half on the 1st, half on the 15th
DEFAULTS = {"amount": 2500, "days": [1, 15], "next_due": "2026-12-01", "caught_up_on": "2026-11-16"}
# Binance USDT deposits from Jay, received net of a few dollars of fees. credited = what it counts as.
SEED = [("2026-03-31", 5000, 5000), ("2026-05-28", 2500, 2500), ("2026-06-22", 2498.5, 2500),
        ("2026-08-05", 2498.01, 2500), ("2026-08-10", 2498.01, 2500),
        ("2026-09-12", 2498.01, 2500), ("2026-09-24", 2498.01, 2500),
        ("2026-10-19", 2498.01, 2500), ("2026-10-31", 2498.01, 2500), ("2026-11-16", 4998.01, 5000)]
# Months with no Binance record of Alex's pay: $5k/month, so they're filled in (dates approximate).
BACKFILL = [("2026-04-15", 2500), ("2026-04-29", 2500), ("2026-05-14", 2500), ("2026-06-08", 2500),
            ("2026-07-06", 2500), ("2026-07-20", 2500)]
NOT_PAY = [("2026-09-08", 4421.43), ("2026-09-30", 1253.15)]  # other money, not Alex's pay

_ready = False


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def pass_ok(given):
    given = (given or "").strip()
    env = os.environ.get("TV_ANALYTICS_PASSWORD", "")
    if env:
        return hmac.compare_digest(given.encode(), env.encode())
    h = hashlib.pbkdf2_hmac("sha256", given.encode(), bytes.fromhex(PASS_SALT), 300000).hex()
    return hmac.compare_digest(h, PASS_HASH)


def conn():
    global _ready
    import psycopg2
    c = psycopg2.connect(DATABASE_URL, connect_timeout=5)
    if not _ready:
        cur = c.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tv_pm_tasks (
                id          BIGSERIAL PRIMARY KEY,
                title       TEXT NOT NULL,
                notes       TEXT NOT NULL DEFAULT '',
                kind        TEXT NOT NULL DEFAULT 'todo',
                importance  SMALLINT NOT NULL DEFAULT 2,
                who         TEXT NOT NULL DEFAULT 'alex',
                due         DATE,
                done_at     TIMESTAMPTZ,
                created_by  TEXT NOT NULL DEFAULT '',
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS tv_pay_payments (
                id          BIGSERIAL PRIMARY KEY,
                paid_on     DATE NOT NULL,
                amount      NUMERIC(12,2) NOT NULL,
                credited    NUMERIC(12,2) NOT NULL,
                note        TEXT NOT NULL DEFAULT '',
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS tv_pay_settings (
                k TEXT PRIMARY KEY,
                v JSONB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tv_pay_nudges (
                sent_on     DATE PRIMARY KEY,
                to_email    TEXT NOT NULL,
                owed        NUMERIC(12,2) NOT NULL,
                sent_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        cur.execute("SELECT 1 FROM tv_pay_settings WHERE k = 'schedule'")
        if not cur.fetchone():
            cur.execute("INSERT INTO tv_pay_settings (k, v) VALUES ('schedule', %s) ON CONFLICT DO NOTHING", (json.dumps(DEFAULTS),))
            cur.execute("SELECT COUNT(*) FROM tv_pay_payments")
            if not cur.fetchone()[0]:
                for d, a, cr in SEED:
                    cur.execute("INSERT INTO tv_pay_payments (paid_on, amount, credited, note) VALUES (%s, %s, %s, 'Binance USDT')", (d, a, cr))
        # one-off: take out deposits that weren't pay and fill the gaps so every month is $5k
        cur.execute("SELECT 1 FROM tv_pay_settings WHERE k = 'ledger_v2'")
        if not cur.fetchone():
            for d, amt in NOT_PAY:
                cur.execute("DELETE FROM tv_pay_payments WHERE paid_on = %s AND amount = %s", (d, amt))
            for d, amt in BACKFILL:
                cur.execute("SELECT 1 FROM tv_pay_payments WHERE paid_on = %s", (d,))
                if not cur.fetchone():
                    cur.execute("INSERT INTO tv_pay_payments (paid_on, amount, credited, note) VALUES (%s, %s, %s, 'Backfilled · date approx.')", (d, amt, amt))
            cur.execute("INSERT INTO tv_pay_settings (k, v) VALUES ('ledger_v2', 'true') ON CONFLICT DO NOTHING")
        # one-off: every 14 days -> the 1st and 15th. The first due date moves to the next 1st/15th (29 Nov -> 1 Dec),
        # so each old due date maps to one new one and payments already logged still cover the same number of paydays.
        cur.execute("SELECT v FROM tv_pay_settings WHERE k = 'schedule' FOR UPDATE")
        st = cur.fetchone()[0]
        if not st.get("days"):
            nd = datetime.date.fromisoformat(st["next_due"])
            if nd.day not in (1, 15):
                nd = _tv_pay.next_payday(nd, [1, 15])
            new = {"amount": 2500, "days": [1, 15], "next_due": nd.isoformat(), "caught_up_on": st["caught_up_on"]}
            cur.execute("UPDATE tv_pay_settings SET v = %s WHERE k = 'schedule'", (json.dumps(new),))
        c.commit()
        _ready = True
    return c


def _date(v, required=False):
    v = (v or "").strip() if isinstance(v, str) else ""
    if not v:
        if required:
            raise ValueError("date required")
        return None
    return datetime.date.fromisoformat(v[:10]).isoformat()


def _email(v):
    v = str(v or "").strip()[:200]
    if v and not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$", v):
        raise ValueError("bad email")
    return v


def _la_now():
    """Jay's local time (US Pacific): UTC-7 from the 2nd Sunday of March to the 1st Sunday of November, else UTC-8."""
    u = datetime.datetime.utcnow()
    y = u.year
    mar = datetime.datetime(y, 3, 8) + datetime.timedelta(days=(6 - datetime.date(y, 3, 8).weekday()) % 7)
    nov = datetime.datetime(y, 11, 1) + datetime.timedelta(days=(6 - datetime.date(y, 11, 1).weekday()) % 7)
    dst = mar + datetime.timedelta(hours=10) <= u < nov + datetime.timedelta(hours=9)  # 2am local, in UTC
    return u - datetime.timedelta(hours=7 if dst else 8)


def _today():
    return _la_now().date().isoformat()


def _days(v):
    out = sorted({int(x) for x in v}) if isinstance(v, list) else []
    if not out or out[0] < 1 or out[-1] > 28:
        raise ValueError("pay days must be between 1 and 28")
    return out


def _money(v):
    x = round(float(v), 2)
    if not (0 <= x <= 1_000_000):
        raise ValueError("bad amount")
    return x


class handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_OPTIONS(self):
        self._json(204, None)

    def _ok(self):
        auth = self.headers.get("Authorization", "")
        user = verify_token(auth[7:]) if auth.startswith("Bearer ") else None
        if not user:
            self._json(401, {"ok": False, "error": "Unauthorized"})
            return None
        if not pass_ok(self.headers.get("X-Analytics-Pass")):
            self._json(403, {"ok": False, "locked": True, "error": "Wrong password"})
            return None
        if not DATABASE_URL:
            self._json(500, {"ok": False, "error": "DATABASE_URL is not set"})
            return None
        return user

    def _action(self):
        return (parse_qs(urlparse(self.path).query).get("action") or [""])[0]

    def do_GET(self):
        if self._action() == "payday":
            return self._payday()
        if not self._ok():
            return
        if self._action() == "check":
            return self._json(200, {"ok": True})
        try:
            c = conn()
            body = self._all(c.cursor())
            c.close()
            self._json(200, body)
        except Exception as e:
            log("TV_PM_ERR:", e)
            self._json(500, {"ok": False, "error": "Could not load the board."})

    def _all(self, cur):
        cur.execute("""SELECT id, title, notes, kind, importance, who, due, done_at, created_by, created_at
                         FROM tv_pm_tasks ORDER BY created_at""")
        tasks = [{"id": r[0], "title": r[1], "notes": r[2], "kind": r[3], "importance": r[4], "who": r[5],
                  "due": r[6].isoformat() if r[6] else None, "done_at": r[7].isoformat() if r[7] else None,
                  "by": r[8], "at": r[9].isoformat()} for r in cur.fetchall()]
        cur.execute("SELECT id, paid_on, amount, credited, note FROM tv_pay_payments ORDER BY paid_on DESC, id DESC")
        pays = [{"id": r[0], "paid_on": r[1].isoformat(), "amount": float(r[2]), "credited": float(r[3]), "note": r[4]}
                for r in cur.fetchall()]
        cur.execute("SELECT v FROM tv_pay_settings WHERE k = 'schedule'")
        row = cur.fetchone()
        st = dict(DEFAULTS, **(row[0] if row else {}))
        return {"ok": True, "tasks": tasks, "payments": pays, "settings": st}

    def do_POST(self):
        user = self._ok()
        if not user:
            return
        a = self._action()
        try:
            b = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)) or b"{}")
        except Exception:
            return self._json(400, {"ok": False, "error": "Invalid JSON"})
        try:
            c = conn()
            cur = c.cursor()
            if a in ("payday_preview", "payday_test"):
                body = self._pay_email(cur, a, b)
                c.close()
                return self._json(200 if body.get("ok") else 400, body)
            if a == "task":
                title = str(b.get("title") or "").strip()[:300]
                if not title:
                    return self._json(400, {"ok": False, "error": "Give it a title."})
                kind = "idea" if b.get("kind") == "idea" else "todo"
                imp = max(1, min(4, int(b.get("importance") or 2)))
                who = b.get("who") if b.get("who") in ("jay", "alex", "both") else "alex"
                notes = str(b.get("notes") or "")[:4000]
                due = _date(b.get("due"))
                done = bool(b.get("done"))
                if b.get("id"):
                    cur.execute("""UPDATE tv_pm_tasks SET title=%s, notes=%s, kind=%s, importance=%s, who=%s, due=%s,
                                   done_at = CASE WHEN %s THEN COALESCE(done_at, NOW()) ELSE NULL END, updated_at=NOW()
                                   WHERE id=%s""", (title, notes, kind, imp, who, due, done, int(b["id"])))
                else:
                    cur.execute("""INSERT INTO tv_pm_tasks (title, notes, kind, importance, who, due, done_at, created_by)
                                   VALUES (%s,%s,%s,%s,%s,%s, CASE WHEN %s THEN NOW() END, %s)""",
                                (title, notes, kind, imp, who, due, done, str(user)[:60]))
            elif a == "task_delete":
                cur.execute("DELETE FROM tv_pm_tasks WHERE id=%s", (int(b.get("id") or 0),))
            elif a == "pay":
                paid_on = _date(b.get("paid_on"), True)
                amount = _money(b.get("amount"))
                credited = _money(b.get("credited") if b.get("credited") not in (None, "") else amount)
                note = str(b.get("note") or "")[:300]
                if b.get("id"):
                    cur.execute("UPDATE tv_pay_payments SET paid_on=%s, amount=%s, credited=%s, note=%s WHERE id=%s",
                                (paid_on, amount, credited, note, int(b["id"])))
                else:
                    cur.execute("INSERT INTO tv_pay_payments (paid_on, amount, credited, note) VALUES (%s,%s,%s,%s)",
                                (paid_on, amount, credited, note))
            elif a == "pay_delete":
                cur.execute("DELETE FROM tv_pay_payments WHERE id=%s", (int(b.get("id") or 0),))
            elif a == "settings":
                st = {"amount": _money(b.get("amount")), "days": _days(b.get("days")),
                      "next_due": _date(b.get("next_due"), True), "caught_up_on": _date(b.get("caught_up_on"), True)}
                cur.execute("""INSERT INTO tv_pay_settings (k, v) VALUES ('schedule', %s)
                               ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v""", (json.dumps(st),))
            else:
                c.close()
                return self._json(404, {"ok": False, "error": "unknown action"})
            c.commit()
            body = self._all(cur)
            c.close()
            self._json(200, body)
        except (ValueError, TypeError) as e:
            self._json(400, {"ok": False, "error": "Check the dates and amounts (" + str(e)[:80] + ")."})
        except Exception as e:
            log("TV_PM_ERR:", a, e)
            self._json(500, {"ok": False, "error": "Couldn't save that. Try again."})

    def _pay_email(self, cur, a, b):
        st = self._all(cur)
        S = st["settings"]
        day = datetime.date.fromisoformat(_date(b.get("date")) or _today())
        r = _tv_pay.build(S, st["payments"], day)
        sends = r is not None
        if not r:  # nothing due that day: show the next payday's email instead
            nxt = next((x["date"] for x in _tv_pay.schedule(S, st["payments"], day) if x["status"] not in ("paid", "late")), None)
            r = nxt and _tv_pay.build(S, st["payments"], nxt)
            day = nxt or day
        if not r:
            return {"ok": False, "error": "No payday coming up on the schedule."}
        out = {"ok": True, "subject": r["subject"], "html": r["html"], "date": day.isoformat(), "sends": sends,
               "to": _tv_pay.TO}
        if a == "payday_test":
            to = _email(b.get("to"))
            if not to:
                return {"ok": False, "error": "Enter an email to send the test to."}
            ok, why = _tv_pay.send(to, "[Test] " + r["subject"], r["html"])
            log("TV_PAYDAY_TEST", to, why)
            if not ok:
                return {"ok": False, "error": "Couldn't send: " + why}
            out["sent_to"] = to
            out["result"] = why
        return out

    def _payday(self):
        """Cron: once on each payday morning, nothing on any other day."""
        auth = self.headers.get("Authorization", "")
        bearer = auth[7:] if auth.startswith("Bearer ") else ""
        secret = os.environ.get("CRON_SECRET", "")
        if not ((secret and bearer == secret) or (bearer and verify_token(bearer))
                or (not secret and "vercel-cron" in (self.headers.get("User-Agent") or ""))):
            return self._json(401, {"ok": False, "error": "unauthorized"})
        dry = (parse_qs(urlparse(self.path).query).get("dry") or [""])[0] == "1"
        try:
            c = conn()
            cur = c.cursor()
            st = self._all(cur)
            S, today = st["settings"], datetime.date.fromisoformat(_today())
            to = _tv_pay.TO
            r = _tv_pay.build(S, st["payments"], today)
            res = {"ok": True, "date": today.isoformat(), "due": bool(r), "to": bool(to), "dry": dry}
            if _la_now().hour != 8 and not dry:  # the other of the two daily runs: not 8:30 in LA right now
                c.close()
                return self._json(200, dict(res, sent=False, skipped="not 8am hour in Los Angeles"))
            cur.execute("SELECT 1 FROM tv_pay_nudges WHERE sent_on = %s", (today,))
            already = cur.fetchone() is not None
            if r and to and not already and not dry:
                ok, why = _tv_pay.send(to, r["subject"], r["html"])
                log("TV_PAYDAY", today, why)
                if ok:
                    cur.execute("INSERT INTO tv_pay_nudges (sent_on, to_email, owed) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                                (today, to, r["owed"]))
                    c.commit()
                res.update(sent=ok, result=why)
            else:
                res.update(sent=False, already=already, subject=r and r["subject"])
            c.close()
            self._json(200, res)
        except Exception as e:
            log("TV_PAYDAY_ERR:", e)
            self._json(500, {"ok": False, "error": str(e)[:200]})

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
