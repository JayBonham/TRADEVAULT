"""Gold Bootcamp (thetradevault.co/bootcamp): a free trial on Tradevault Elite, card up front.

Whop counts a trial's days from when each person joins, so on its own everyone's first charge lands on a
different day. Jay wants them all on the same day: the last day of the bootcamp, Mon 11 Jan 2027.
align() adds free days (POST /memberships/{id}/extend, the same call as the affiliate free month) so the
first charge falls on 11 Jan (US Eastern). Extend can only push a date back, never forward, so anyone
whose trial already runs past the 11th keeps their later date.

Called by whop-hook when a bootcamp trial starts, and by the tv-aff cron (align_all) to catch any it missed.
Everything else about these members is the normal trial: tv-trial, trial setup, Elite once they pay.
"""
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

PLAN = os.environ.get("TV_PLAN_BOOTCAMP", "").strip() or "plan_HKkUWJXuBJMqd"
TAG = "tv-bootcamp-jan27"
# First charge on Mon 11 Jan (ET): a renewal before midnight ET at the start of the 11th is pushed onto the 11th.
# Jay's Whop AI also runs a nightly task that sets these to 11 Jan midnight; anything already on/after that is
# left alone, so the two never fight.
TARGET = datetime.datetime(2027, 1, 11, 5, 0, tzinfo=datetime.timezone.utc)
DAY = 86400


def log(*a):
    print(*a, file=sys.stderr)


def is_plan(pid):
    return bool(pid) and str(pid).strip() == PLAN


def days_needed(renews):
    """Whole free days that move this renewal onto 11 Jan (ET), or 0 if it's already there or later."""
    if not renews or renews >= TARGET:
        return 0
    return -int(-(TARGET - renews).total_seconds() // DAY)  # rounded up: lands on the 11th, never the 10th


def align(mid, m=None):
    """Move one bootcamp trial's first charge to 11 Jan. -> 'moved N' | 'ok' | 'skip: why'. Never raises."""
    try:
        import _tv_whop as W
        import _tv_upgrade as U
        m = m if isinstance(m, dict) and m.get("status") else W.whop("GET", "/api/v1/memberships/" + mid) or {}
        plan = m.get("plan") if isinstance(m.get("plan"), dict) else {}
        if not is_plan(plan.get("id") or m.get("plan_id")):
            return "skip: not the bootcamp plan"
        if str(m.get("status") or "") != "trialing":
            return "skip: " + str(m.get("status") or "no status")
        n = days_needed(U.renews_at(m))
        if not n:
            return "ok"
        # the key names the target day, so a retry (hook + cron) never adds the days twice
        W.whop("POST", "/api/v1/memberships/%s/extend" % mid, {"days": n}, {"Idempotency-Key": "bootcamp-%s-%d" % (mid, n)})
        log("TV_BOOTCAMP_ALIGN", mid, "+%d days" % n)
        return "moved %d" % n
    except Exception as e:
        log("TV_BOOTCAMP_ALIGN_ERR", mid, e)
        return "skip: error"


def align_all():
    """Every bootcamp membership still in its trial. -> {"checked": n, "moved": n}."""
    import _tv_whop as W
    out, after = {"checked": 0, "moved": 0}, ""
    if datetime.datetime.now(datetime.timezone.utc) >= TARGET + datetime.timedelta(days=1):
        return out
    for _ in range(10):
        page = W.whop("GET", "/api/v1/memberships?account_id=%s&plan_ids=%s&statuses=trialing&first=100%s"
                      % (W.WHOP_COMPANY, PLAN, "&after=" + after if after else ""))
        for m in page.get("data") or []:
            plan = m.get("plan") if isinstance(m.get("plan"), dict) else {}
            if not is_plan(plan.get("id") or m.get("plan_id")) or not m.get("id"):
                continue  # the filter is checked here too, in case Whop ignores it
            out["checked"] += 1
            if align(m["id"], m).startswith("moved"):
                out["moved"] += 1
        info = page.get("page_info") or {}
        after = info.get("end_cursor") or ""
        if not (info.get("has_next_page") and after):
            break
    return out
