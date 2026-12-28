"""Whop memberships still in their 7-day free trial.

During the trial a member gets scanners, live sessions, Academies and the community Telegram group;
signals, Copy Trader and the private educator groups unlock after the first payment (Whop status trialing -> active).
Used by tv-members (board) and tv-setup (setup page).
"""
import os
import sys


def log(*a):
    print(*a, file=sys.stderr)


_trials = {"at": 0, "data": {}, "ok": False}


def trials_by_email():
    """{email: {"ends": iso, "cancelling": bool}} for every Whop membership still in its free trial.
    One list call (cached for 2 minutes); emails come from the membership, else its member record."""
    import time
    if time.time() - _trials["at"] < 120:
        return _trials["data"]
    out = {}
    try:
        import _tv_whop as W
        import _jb_admin
        after = ""
        for _ in range(5):
            page = W.whop("GET", "/api/v1/memberships?account_id=%s&statuses=trialing&first=100%s"
                          % (W.WHOP_COMPANY, "&after=" + after if after else ""))
            for m in page.get("data") or []:
                if str(m.get("status") or "") != "trialing":
                    continue
                email = _jb_admin._who(m)[0]
                if email:
                    out[email] = {"ends": m.get("renewal_period_end") or m.get("current_period_end") or "",
                                  "cancelling": bool(m.get("cancel_at_period_end"))}
            info = page.get("page_info") or {}
            after = info.get("end_cursor") or ""
            if not (info.get("has_next_page") and after):
                break
        try:  # never lets the bootcamp lookup break the trial check
            out.update(_bootcamp(W, _jb_admin, out))
        except Exception as e:
            log("TV_BOOTCAMP_TRIALS_ERR:", e)
        _trials.update(at=time.time(), data=out, ok=True)
    except Exception as e:
        log("TV_MEMBERS_TRIALS_ERR:", e)
        _trials["ok"] = False
        return _trials["data"]
    return out



BOOTCAMP_PLAN = os.environ.get("TV_PLAN_BOOTCAMP", "").strip() or "plan_f0FXZRi7ZtM7T"


def _bootcamp(W, _jb_admin, seen):
    """The $1 Gold Bootcamp (one-time, Whop ends it after 14 days) counts as a trial: same setup, no signals.
    Skips anyone who has paid for a TradeVault plan in the last 45 days, so a member who joins it keeps everything."""
    out = {}
    after = ""
    for _ in range(5):
        page = W.whop("GET", "/api/v1/memberships?account_id=%s&plan_ids=%s&statuses=active&first=100%s"
                      % (W.WHOP_COMPANY, BOOTCAMP_PLAN, "&after=" + after if after else ""))
        for m in page.get("data") or []:
            plan = m.get("plan") if isinstance(m.get("plan"), dict) else {}
            # the filter is checked here too, so an ignored query parameter can never mark real members
            if str(plan.get("id") or m.get("plan_id") or "") != BOOTCAMP_PLAN or str(m.get("status") or "") != "active":
                continue
            email = _jb_admin._who(m)[0]
            if email and email not in seen:
                out[email] = {"ends": m.get("expires_at") or m.get("renewal_period_end") or "", "cancelling": True, "bootcamp": True}  # never renews
        info = page.get("page_info") or {}
        after = info.get("end_cursor") or ""
        if not (info.get("has_next_page") and after):
            break
    if out:
        import _tv_aff
        c = _tv_aff.conn()
        cur = c.cursor()
        cur.execute("SELECT DISTINCT lower(email) FROM tv_payments WHERE NOT refunded AND amount_usd > 1"
                    " AND tier IN ('tools', 'community', 'elite') AND paid_at > now() - interval '45 days'")
        for (em,) in cur.fetchall():
            out.pop(em, None)
        c.close()
    return out


def trial_for(email):
    """{"ends", "cancelling"} if this email has a membership in its free trial, else None."""
    return trials_by_email().get((email or "").strip().lower())


def trial_strict(email):
    """Like trial_for, but raises if Whop couldn't be checked, so paid-only features fail closed."""
    data = trials_by_email()
    if not _trials["ok"]:
        raise RuntimeError("whop trial check failed")
    return data.get((email or "").strip().lower())
