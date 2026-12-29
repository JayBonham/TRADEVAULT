"""Reminder emails for the Jay & Ty training (thetradevault.co/30day), from Jay via Brevo.

GET (Vercel cron every 10 min; or an admin token)   ?dry=1 lists who would get what without sending.
For each session in _tv_accel_invite.SESSIONS, everyone registered for it (jb_webinar_regs, program "accelerator")
gets, once each (jb_accel_reminders):
  1 "today"  from 8h before the start until 1h before      Today at 2PM ET
  2 "hour"   from 1h before until 5 min before               We go live in 1 hour / starting soon
  3 "live"   from 5 min before until 30 min after the start  We're live now
Someone who registered in the last 20 minutes skips 1 and 2 (they've just had the invite).
Every email links to thetradevault.co/30day/live, which forwards to the live room.
"""
import http.client
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(__file__))
from _auth import verify_token  # noqa: E402
import _tv_accel_invite as accel  # noqa: E402

DATABASE_URL = os.environ.get("DATABASE_URL", "")
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")
FROM_EMAIL = os.environ.get("ADMIN_FROM_EMAIL", "info@jaybonham.com")
FROM_NAME = "Jay Bonham"
LIVE = "https://thetradevault.co/30day/live"
ET, UK = ZoneInfo("America/New_York"), ZoneInfo("Europe/London")
M = 60
# (stage, opens before start, closes before start) in seconds; negative = after the start
STAGES = ((1, 8 * 3600, 60 * M), (2, 60 * M, 5 * M), (3, 5 * M, -30 * M))
FRESH = 20 * M
PER_RUN = 150

TABLE = """CREATE TABLE IF NOT EXISTS jb_accel_reminders (
    email TEXT NOT NULL, session_day DATE NOT NULL, stage INT NOT NULL, sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (email, session_day, stage))"""


def log(*a):
    print(*a, file=sys.stderr)


def _times(start):
    et = start.astimezone(ET)
    uk = start.astimezone(UK)
    t = lambda d: d.strftime("%-I:%M %p").replace(":00", "")
    return t(et) + " ET", t(uk) + " UK", et.strftime("%A ") + str(et.day) + et.strftime(" %b")


def content(stage, first, start):
    et, uk, day = _times(start)
    hi = ("Hey " + first + ",") if first else "Hey,"
    if stage == 1:
        subject = "Today, " + et + ": Jay & Ty go live"
        head = "It’s today."
        body = (hi + " quick reminder: our free training, One Strategy for 2027, is today at <b>" + et + "</b> (" + uk +
                "). Ty and I are going to show you why most traders stay stuck at break-even, and the one-strategy plan "
                "to fix it, on real charts. Bring a question for the Q&amp;A at the end.")
        button = "Save the live link"
    elif stage == 2:
        subject = "We go live in 1 hour"
        head = "Starting soon."
        body = (hi + " we go live at <b>" + et + "</b> (" + uk + "), so grab a notepad and open the link a few "
                "minutes early. It takes you straight into the live room when we start.")
        button = "Open the live link"
    else:
        subject = "🔴 We’re live now"
        head = "We’re live."
        body = hi + " Ty and I are live right now. Tap below to jump in. We’ll take questions at the end."
        button = "Join live now"
    font = "font-family:Inter,Helvetica,Arial,sans-serif;"
    html = f'''<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#060B16;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#060B16;"><tr><td align="center" style="padding:28px 12px;">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;">
<tr><td align="center" style="padding:6px 0 22px;"><img src="https://thetradevault.co/assets/tv-logo.png" width="190" alt="The Trade Vault" style="display:block;width:190px;height:auto;border:0;"></td></tr>
<tr><td style="background:#0C1424;border:1px solid #1C2940;border-radius:16px;padding:30px 30px 26px;{font}">
  <div style="color:#4B9EFF;font-size:12px;font-weight:700;letter-spacing:1.5px;text-transform:uppercase;">Free live training · {day} · {et}</div>
  <h1 style="margin:10px 0 0;color:#EAF0FA;font-size:26px;line-height:1.25;font-weight:700;">{head}</h1>
  <p style="margin:16px 0 0;color:#B3C0D4;font-size:16px;line-height:1.6;">{body}</p>
  <div style="margin-top:24px;"><a href="{LIVE}" style="display:inline-block;padding:14px 26px;{font}font-size:16px;font-weight:700;color:#06101F;background:#4B9EFF;text-decoration:none;border-radius:10px;">{button} &rarr;</a></div>
  <p style="margin:14px 0 0;color:#7F8DA3;font-size:13px;line-height:1.6;">Your link: <a href="{LIVE}" style="color:#8CC4FF;">thetradevault.co/30day/live</a></p>
  <p style="margin:22px 0 0;color:#EAF0FA;font-size:16px;">See you there,<br><b>Jay &amp; Ty</b></p>
</td></tr>
<tr><td style="padding:22px 20px 8px;{font}color:#5D6B82;font-size:11px;line-height:1.6;text-align:center;">You’re getting this because you registered for this free training. Trading carries a substantial risk of loss. Educational content only, not financial advice.<br>&copy; 2026 The Trade Vault &middot; <a href="https://thetradevault.co" style="color:#7F8DA3;">thetradevault.co</a></td></tr>
</table></td></tr></table></body></html>'''
    return subject, html


def _send(email, name, subject, html):
    payload = {"sender": {"name": FROM_NAME, "email": FROM_EMAIL}, "to": [{"email": email, "name": (name or email)[:80]}],
               "subject": subject, "htmlContent": html, "tags": ["accel-webinar-reminder"]}
    c = http.client.HTTPSConnection("api.brevo.com", timeout=10)
    c.request("POST", "/v3/smtp/email", json.dumps(payload),
              {"accept": "application/json", "content-type": "application/json", "api-key": BREVO_API_KEY})
    r = c.getresponse()
    body = r.read().decode()[:200]
    return r.status < 300, "sent" if r.status < 300 else "brevo %s %s" % (r.status, body)


def due(now):
    """[(day, start, stage)] for every session with a reminder window open right now."""
    out = []
    for day in accel.SESSIONS:
        start = accel.inv.session_start(day)
        for stage, opens, closes in STAGES:
            if start - timedelta(seconds=opens) <= now < start - timedelta(seconds=closes):
                out.append((day, start, stage))
    return out


def run(dry, now=None):
    import psycopg2
    now = now or datetime.now(timezone.utc)
    windows = due(now)
    if not windows:
        return []
    conn = psycopg2.connect(DATABASE_URL, connect_timeout=5)
    cur = conn.cursor()
    cur.execute(TABLE)
    conn.commit()
    # registrations for upcoming accelerator sessions; a moved session (MOVED) counts for its new day
    cur.execute("""SELECT DISTINCT ON (lower(email)) lower(email), name, session_at, created_at FROM jb_webinar_regs
                   WHERE utm->>'program' = 'accelerator' AND session_at > NOW() - INTERVAL '3 days'
                   ORDER BY lower(email), created_at DESC""")
    regs = cur.fetchall()
    out, sent = [], 0
    for day, start, stage in windows:
        cur.execute("SELECT email FROM jb_accel_reminders WHERE session_day = %s AND stage = %s", (day, stage))
        done = {r[0] for r in cur.fetchall()}
        for email, name, session_at, created in regs:
            reg_day = session_at.astimezone(ET).strftime("%Y-%m-%d")
            if accel.inv.MOVED.get(reg_day, reg_day) != day or email in done:
                continue
            if stage < 3 and created and (now - created).total_seconds() < FRESH:
                continue
            first = (name or "").strip().split(" ")[0][:40]
            subject, html = content(stage, first, start)
            item = {"day": day, "stage": stage, "email": email[:2] + "***" + email[email.find("@"):]}
            if dry:
                out.append(item)
                continue
            if sent >= PER_RUN:
                break
            ok, info = _send(email, name, subject, html)
            sent += 1
            item["result"] = info
            out.append(item)
            if ok:
                cur.execute("INSERT INTO jb_accel_reminders (email, session_day, stage) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                            (email, day, stage))
                conn.commit()
            else:
                log("ACCEL_REMIND_FAIL:", item["email"], info)
    conn.close()
    log("ACCEL_REMIND", "dry" if dry else "sent", len(out))
    return out


class handler(BaseHTTPRequestHandler):

    def log_message(self, *a):
        pass

    def do_GET(self):
        auth = self.headers.get("Authorization", "")
        bearer = auth[7:] if auth.startswith("Bearer ") else ""
        secret = os.environ.get("CRON_SECRET", "")
        ok = (secret and bearer == secret) or (bearer and verify_token(bearer)) \
            or (not secret and "vercel-cron" in (self.headers.get("User-Agent") or ""))
        if not ok:
            return self._json(401, {"ok": False, "error": "unauthorized"})
        if not (BREVO_API_KEY and DATABASE_URL):
            return self._json(500, {"ok": False, "error": "BREVO_API_KEY / DATABASE_URL missing"})
        dry = parse_qs(urlparse(self.path).query).get("dry", [""])[0] == "1"
        try:
            res = run(dry)
            self._json(200, {"ok": True, "dry": dry, "count": len(res), "items": res})
        except Exception as e:
            log("ACCEL_REMIND_ERR:", e)
            self._json(500, {"ok": False, "error": str(e)[:200]})

    def _json(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())
