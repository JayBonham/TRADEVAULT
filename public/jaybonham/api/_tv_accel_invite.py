"""Calendar invite for the 30-Day Trading Accelerator webinar (thetradevault.co/30day).

The same invite as the Tuesday Trade Vault webinar (_tv_invite.py: Google Calendar guest, else an emailed .ics
through Brevo, once per email + night), loaded as its own copy with the Accelerator's title, time, Zoom, calendar
event and sent-log, so the two never mix.

Keep SESSIONS, HOUR/MINUTE and the Zoom in step with public/tradevault/30day/schedule.js.
"""
import importlib.util
import os
import sys

_spec = importlib.util.spec_from_file_location("_tv_accel_invite_impl",
                                               os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tv_invite.py"))
inv = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = inv  # _tv_invite.send passes its own module to _tv_gcal
_spec.loader.exec_module(inv)

SESSIONS = ["2026-12-30"]  # ET dates, 7:00 PM ET

inv.TITLE = "One Strategy for 2027: Free Live Training with Jay Bonham & Tyler Collins"
inv.HOUR, inv.MINUTE, inv.DURATION_MIN, inv.LIVE_WINDOW_MIN = 19, 0, 90, 105
# Jay's Trade Vault Zoom room until he gives this webinar its own meeting
inv.ZOOM = "https://us06web.zoom.us/j/83016010465?pwd=9l0chVUgsggvdn4V4ubowAlUrNLHJ5.1"
inv.ZOOM_ID, inv.ZOOM_PASS = "830 1601 0465", "577782"
inv.ZOOM_FOR = {}
inv.MOVED = {}
inv.BLURB = ("Jay Bonham and Tyler Collins show why most traders stay stuck at break-even, and the one-strategy "
             "plan for 2027, live on real charts. Live Q&A at the end.")
inv.SIGN = "Jay &amp; Ty"
inv.UID_PREFIX = "tv-accel-webinar-"
inv.EVENT_PREFIX = "accelsession"
inv.INVITE_TABLE = "jb_accel_webinar_invites"
inv.BREVO_TAG = "accel-webinar-invite"


def next_session(now=None):
    """The first session in SESSIONS that hasn't finished yet, else the last one."""
    from datetime import datetime, timedelta, timezone
    now = now or datetime.now(timezone.utc)
    for d in SESSIONS:
        if inv.session_start(d) + timedelta(minutes=inv.LIVE_WINDOW_MIN) > now:
            return d
    return SESSIONS[-1]


inv.next_session = next_session


def send(email, name="", day=None, force=False):
    return inv.send(email, name, day or next_session(), force)
