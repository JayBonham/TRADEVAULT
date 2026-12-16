"""Alex's payday reminder: works out from the pay tracker (tv_pay_*) whether a payment is due today, and builds the morning email to Jay. Used by tv-pm.py (cron action=payday, preview, test). One email on the morning
of each payday, nothing else..

Always goes to Jay (TO). It's base64 here only so scrapers reading this public repo don't harvest it.
"""
import datetime
import html
import http.client
import json
import os
import base64

BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")
GHL_API_KEY = (os.environ.get("JB_GHL_API_KEY") or os.environ.get("GHL_API_KEY", ""))
GHL_LOCATION = os.environ.get("JB_GHL_LOCATION") or os.environ.get("GHL_LOCATION_ID") or os.environ.get("GHL_LOCATION") or "gjD9eQ5iWb8X6zNbltKP"  # set in Vercel to move GHL sub-accounts
FROM_EMAIL = "jay@jaybonham.com"  # Brevo fallback: the one verified sender there (an unverified one gets refused)
FROM_NAME = "Alex's Payday Bot"
TO = os.environ.get("TV_PAYDAY_TO") or base64.b64decode("Ym9uaGFtLmpheUBnbWFpbC5jb20=").decode()
LINK = "https://thetradevault.co/admin/projects#paid"  # opens the "log payment" form
FIRST = datetime.date(2026, 11, 29)  # the first payday it sends on gets PAYDAY[0]


def _d(s):
    return datetime.date.fromisoformat(str(s)[:10])


def pay_days(settings):
    """Days of the month Alex is paid on, e.g. [1, 15]."""
    return sorted({int(x) for x in settings.get("days") or [1, 15]})


def next_payday(d, days):
    """The first payday after d."""
    for x in days:
        if x > d.day:
            return d.replace(day=x)
    return (d.replace(day=28) + datetime.timedelta(days=4)).replace(day=days[0])


def schedule(settings, payments, today):
    """Same walk as the Alex pay page: payments after caught_up_on pay off dues from next_due onward."""
    amt, days = float(settings["amount"]), pay_days(settings)
    caught = str(settings["caught_up_on"])[:10]
    q = sorted(((str(p["paid_on"])[:10], float(p["credited"])) for p in payments if str(p["paid_on"])[:10] > caught))
    qi, carry, d, dues, upc = 0, 0.0, _d(settings["next_due"]), [], 0
    for _ in range(400):
        if upc >= 6:
            break
        need = amt
        while need > 0.009 and (carry > 0.009 or qi < len(q)):
            if carry <= 0.009:
                carry = q[qi][1]
                qi += 1
            take = min(need, carry)
            need -= take
            carry -= take
        if need <= 0.009:
            st = "paid"
        elif d < today:
            st = "late"
        elif d == today:
            st = "due"
        else:
            st = "up"
            upc += 1
        dues.append({"date": d, "need": round(need, 2), "status": st})
        d = next_payday(d, days)
    return dues


def money(v):
    return "${:,.0f}".format(v) if abs(v - round(v)) < 0.005 else "${:,.2f}".format(v)


# ── copy ─────────────────────────────────────────────────────────────────────

PAYDAY = [  # (subject, headline, intro, P.S.). Add more to rotate them each payday; the first payday gets [0].
    ("Your best hire gets paid today",
     "Your best hire gets paid today.",
     "Dev, designer, ads guy and 11pm bug fixer, all in one. Works near 7 days a week, turns things round "
     "lightning fast, and never complains. Honestly, a steal.",
     "Unlike Elite, this one doesn't come with a 7-day free trial."),
]
POLITE = ("He'd really appreciate it if you sent it over this morning and dropped him a quick "
          "<b>\u201cpaid \u2705\u201d</b>, so he doesn't have to ask. He's far too polite to chase you. "
          "That's why he built me. \U0001F916")


def build(settings, payments, today):
    """-> None unless a payment is due today, else {subject, html, owed}. Payday only: no follow-ups."""
    dues = schedule(settings, payments, today)
    due = [x for x in dues if x["status"] == "due"]
    if not due:
        return None
    owed = sum(x["need"] for x in dues if x["status"] in ("late", "due"))
    subject, head, intro, ps = PAYDAY[((today - FIRST).days // 14) % len(PAYDAY)]
    line = "Well, today's his payday: <b>%s</b>, %s." % (money(owed), today.strftime("%A %-d %B"))
    return {"subject": subject, "owed": owed, "html": _html(head, intro, line, ps, money(owed))}


def _html(head, intro, line, ps, amt):
    accent, tag = "#4B9EFF", "PAYDAY"
    p = 'style="margin:0 0 16px;font:16px/1.55 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#C9D3E3"'
    return """<!doctype html><html><body style="margin:0;background:#050A14">
<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="background:#050A14"><tr><td align="center" style="padding:32px 16px">
<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="max-width:540px;background:#0B1528;border:1px solid #1E2C45;border-radius:20px">
<tr><td style="padding:32px 32px 8px">
<span style="display:inline-block;padding:6px 12px;border-radius:999px;border:1px solid %(a)s;color:%(a)s;font:700 12px/1 Menlo,Consolas,monospace;letter-spacing:.18em">%(tag)s</span>
<h1 style="margin:20px 0 16px;font:700 32px/1.1 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;letter-spacing:-.02em;color:#EAF0FA">%(head)s</h1>
<p %(p)s>Morning Jay,</p>
<p %(p)s>%(intro)s</p>
<p %(p)s>%(line)s</p>
<p %(p)s>%(polite)s</p>
</td></tr>
<tr><td style="padding:8px 32px 8px"><a href="%(link)s" style="display:block;text-align:center;background:%(a)s;color:#050A14;text-decoration:none;font:700 17px/1 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;padding:18px 20px;border-radius:999px">Mark %(amt)s as paid &rarr;</a></td></tr>
<tr><td style="padding:16px 32px 28px"><p style="margin:0;font:italic 15px/1.5 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#8C9AB0">P.S. %(ps)s</p></td></tr>
<tr><td style="padding:16px 32px 24px;border-top:1px solid #1E2C45"><p style="margin:0;font:12px/1.5 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#5D6B82">Sent by Alex's Payday Bot at 8:30am on payday. See you next payday.</p></td></tr>
</table></td></tr></table></body></html>""" % {
        "a": accent, "tag": tag, "head": html.escape(head), "intro": html.escape(intro), "line": line, "polite": POLITE,
        "link": LINK, "amt": amt, "ps": html.escape(ps), "p": p}


def _ghl(method, path, body, version="2021-07-28"):
    c = http.client.HTTPSConnection("services.leadconnectorhq.com", timeout=10)
    c.request(method, path, json.dumps(body), {"Authorization": "Bearer " + GHL_API_KEY, "Version": version,
                                               "Content-Type": "application/json", "Accept": "application/json"})
    r = c.getresponse()
    raw = r.read().decode(errors="replace")
    try:
        return r.status, json.loads(raw or "{}"), raw
    except ValueError:
        return r.status, {}, raw


def send_ghl(to, subject, body):
    """GHL Conversations API: email the contact straight from GHL (its own sending domain)."""
    if not GHL_API_KEY:
        return False, "GHL_API_KEY not set"
    st, d, raw = _ghl("POST", "/contacts/upsert", {"locationId": GHL_LOCATION, "email": to})
    cid = (d.get("contact") or {}).get("id")
    if not cid:
        return False, "GHL contact %s: %s" % (st, raw[:200])
    st, d, raw = _ghl("POST", "/conversations/messages",
                      {"type": "Email", "contactId": cid, "subject": subject, "html": body}, "2021-04-15")
    if st < 300:
        return True, "sent via GHL, id " + str(d.get("messageId") or d.get("emailMessageId") or "?")
    return False, "GHL said %s: %s" % (st, raw[:200])


def send_brevo(to, subject, body):
    if not BREVO_API_KEY:
        return False, "BREVO_API_KEY not set"
    c = http.client.HTTPSConnection("api.brevo.com", timeout=10)
    c.request("POST", "/v3/smtp/email", json.dumps({
        "sender": {"name": FROM_NAME, "email": FROM_EMAIL}, "to": [{"email": to}],
        "subject": subject, "htmlContent": body, "tags": ["tv-payday"]}),
        {"accept": "application/json", "content-type": "application/json", "api-key": BREVO_API_KEY})
    r = c.getresponse()
    raw = r.read().decode(errors="replace")[:300]
    if r.status < 300:
        try:
            return True, "sent via Brevo, id " + str(json.loads(raw).get("messageId", "?"))
        except ValueError:
            return True, "sent via Brevo"
    return False, "Brevo said %s: %s" % (r.status, raw)


def send(to, subject, body):
    """GHL first; if GHL refuses, Brevo, so the email still goes. -> (ok, what happened)"""
    try:
        ok, why = send_ghl(to, subject, body)
    except Exception as e:
        ok, why = False, "GHL error %s" % e
    if ok:
        return ok, why
    try:
        ok2, why2 = send_brevo(to, subject, body)
    except Exception as e:
        ok2, why2 = False, "Brevo error %s" % e
    return ok2, why + " | fallback: " + why2
