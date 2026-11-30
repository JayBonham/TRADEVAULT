"""Free month for affiliates: 5 paying members this month and their own Trade Vault membership isn't billed.

How it works (run by the tv-aff free_months cron every 4 hours, and by "Give free month" in /admin/affiliates):
  - "Paying" = a Community or Elite member of theirs with a non-refunded payment in the last 35 days
    (_tv_aff.paying_emails). No 30-day wait: a member counts the moment they pay.
  - Within 3 days of the affiliate's own renewal, with 5+ paying: their billing period is added as free days
    on Whop (POST /memberships/{id}/extend), so the renewal moves a full period and isn't charged. The
    membership's price is then taken off their commission: a negative 'free_month' row that skips the hold,
    so it comes off the very next payout (or the payouts after, if that one is smaller).
  - Short of 5 within 24 hours of renewal, but members still in their free trial pay within 5 days of it
    (enough to reach 5): the renewal is held up to 5 days (free days, nothing deducted) so their payments
    land first. One hold per renewal. At the new date: 5 paying = free month (the held days count towards
    it, so the billing date ends up where it was), otherwise they're billed as normal.
  - Once per renewal: tv_aff_free_months records every grant (ok), hold (grace) and Whop refusal (error).
"""
import datetime
import math
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import _tv_aff as A
import _tv_upgrade as U
import _tv_whop as W

LOOKAHEAD_DAYS = 3   # act this close to the affiliate's renewal
HOLD_WITHIN_H = 24   # only hold a renewal in its last 24 hours (trials paying before then need no hold)
GRACE_MAX = 5        # longest hold, in days
CYCLE_DAYS = 20      # a grant or hold this recent belongs to the renewal being checked
NAMES = {"tools": "Tools", "community": "Community", "elite": "Elite"}


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def trials_due(cur, aff_id, paying, until):
    """When this affiliate's members in their free trial pay (not cancelling, not already paying), up to `until`."""
    import _tv_trial
    tr = _tv_trial.trials_by_email()
    if not tr:
        return []
    cur.execute("SELECT email FROM tv_aff_referrals WHERE affiliate_id = %s", (aff_id,))
    now, out = _now(), []
    for (em,) in cur.fetchall():
        t = tr.get(em)
        if not t or t.get("cancelling") or em in paying:
            continue
        ends = U._ts(t.get("ends"))
        if ends and now < ends <= until:
            out.append(ends)
    return sorted(out)


def extend(mid, days, key):
    """Add free days on Whop (pushes the next charge back). Idempotency-Key: a retry never adds them twice."""
    return W.whop("POST", "/api/v1/memberships/%s/extend" % mid, {"days": int(days)}, {"Idempotency-Key": key})


def _moved(mid, res, before):
    """The renewal date after an extend, or None if Whop says it didn't move."""
    after = U.renews_at(res or {})
    if not after or after <= before:
        after = U.renews_at(W.whop("GET", "/api/v1/memberships/" + mid) or {})
    return after if after and after > before else None


def check(cur, aff_id, force=False, dry=False, ctx=None):
    """One affiliate. -> {result: free|grace|skip|error, why?, ...}. force (admin): give the free month now,
    whatever the count or renewal date. dry: say what it would do, change nothing. ctx: a dict reused
    across calls to cache Whop's plan list."""
    ctx = ctx if ctx is not None else {}
    now = _now()
    cur.execute(A.FREE_TABLE)
    cur.execute("SELECT id, name, email, status FROM tv_affiliates WHERE id = %s", (aff_id,))
    row = cur.fetchone()
    if not row:
        return {"result": "skip", "why": "No such affiliate."}
    aid, name, email, status = row
    email = (email or "").strip().lower()
    paying = A.paying_emails(cur, aid)
    n = len(paying)
    out = {"id": aid, "name": name, "paying": n, "needed": A.FREE_COUNT}
    if not force:
        if status != "active":
            return dict(out, result="skip", why="not active")
        if n < A.FREE_COUNT:  # cheap check before asking Whop: could trials get them there at all?
            soon = trials_due(cur, aid, paying, now + datetime.timedelta(days=LOOKAHEAD_DAYS + GRACE_MAX))
            if n + len(soon) < A.FREE_COUNT:
                return dict(out, result="skip", why="%d/%d paying" % (n, A.FREE_COUNT))
    if "plans" not in ctx:
        ctx["plans"] = U.tier_plans(cur)
    plans = ctx["plans"]
    best = U.current(cur, email, plans)
    if not best:
        return dict(out, result="skip", why="No active Trade Vault membership on " + email + ".")
    m, tier = best
    mid = m["id"]
    if m.get("cancel_at_period_end"):
        return dict(out, result="skip", why="Their membership is set to cancel at the end of this period.")
    end = U.renews_at(m)
    if not end:
        return dict(out, result="skip", why="Whop has no renewal date on their membership.")
    out.update(membership=mid, tier=tier, renews=end.isoformat())
    if not force and not now < end <= now + datetime.timedelta(days=LOOKAHEAD_DAYS):
        return dict(out, result="skip", why="renews " + end.isoformat()[:10])

    cur.execute(f"""SELECT status, days, created_at FROM tv_aff_free_months WHERE affiliate_id = %s
                      AND status IN ('ok', 'grace') AND created_at > NOW() - INTERVAL '{CYCLE_DAYS} days' ORDER BY created_at""",
                (aid,))
    hist = cur.fetchall()
    given = [h for h in hist if h[0] == "ok"]
    if given:
        return dict(out, result="skip", why="Free month already given on " + given[-1][2].strftime("%-d %b") + ".")
    held = sum(int(h[1] or 0) for h in hist if h[0] == "grace")
    period = int(m.get("billing_period_days") or (plans.get(tier) or {}).get("period") or 30)
    period = period if 1 <= period <= 366 else 30
    price = U._num(m.get("renewal_price"))
    if price is None:
        price = (plans.get(tier) or {}).get("price")
    price = round(float(price or 0), 2)

    if n >= A.FREE_COUNT or force:
        days = max(1, period - held)
        out.update(result="free", days=days, deduct=price, held=held)
        if dry:
            return out
        try:
            after = _moved(mid, extend(mid, days, "tv-free-%s-%s-%d" % (mid, end.date(), days)), end)
            if not after:
                raise RuntimeError("Whop accepted the free days but the renewal date didn't move")
        except Exception as e:
            return _error(cur, out, aid, mid, tier, days, end, n, e)
        cur.execute("""INSERT INTO tv_aff_free_months (affiliate_id, membership_id, tier, days, renews_before, renews_after,
                                                       confirmed, status, deduct, by_admin)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, 'ok', %s, %s)""", (aid, mid, tier, days, end, after, n, price, bool(force)))
        if price > 0:
            cur.execute("""INSERT INTO tv_aff_commissions (affiliate_id, whop_id, email, product, amount_usd, commission_usd, paid_at, kind)
                           VALUES (%s, %s, %s, %s, 0, %s, NOW(), 'free_month') ON CONFLICT (whop_id) DO NOTHING""",
                        (aid, "free-%s-%s" % (mid, end.date()), email,
                         "Your %s membership, %s to %s" % (NAMES.get(tier, tier), end.strftime("%-d %b"), after.strftime("%-d %b")),
                         -price))
        cur.connection.commit()
        A.ghl_tag(email, name, ["tv-affiliate-free-month"], again=True)
        A.log("TV_AFF_FREE_MONTH", aid, mid, days, n, price, "admin" if force else "")
        return dict(out, renews_after=after.isoformat())

    # Short of 5: hold the renewal (once) if members in their trial pay soon enough to get them there.
    if held:
        return dict(out, result="skip", why="%d/%d paying; renewal already held once" % (n, A.FREE_COUNT))
    if end > now + datetime.timedelta(hours=HOLD_WITHIN_H):
        return dict(out, result="skip", why="%d/%d paying; waiting for trials before holding" % (n, A.FREE_COUNT))
    need = A.FREE_COUNT - n
    due = trials_due(cur, aid, paying, end + datetime.timedelta(days=GRACE_MAX))
    if len(due) < need:
        return dict(out, result="skip", why="%d/%d paying, %d trial(s) paying in time" % (n, A.FREE_COUNT, len(due)))
    gd = min(GRACE_MAX, max(2, math.ceil((due[need - 1] - end).total_seconds() / 86400) + 1))
    out.update(result="grace", days=gd, waiting=need)
    if dry:
        return out
    try:
        after = _moved(mid, extend(mid, gd, "tv-grace-%s-%s" % (mid, end.date())), end)
        if not after:
            raise RuntimeError("Whop accepted the hold but the renewal date didn't move")
    except Exception as e:
        return _error(cur, out, aid, mid, tier, gd, end, n, e)
    cur.execute("""INSERT INTO tv_aff_free_months (affiliate_id, membership_id, tier, days, renews_before, renews_after, confirmed, status)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, 'grace')""", (aid, mid, tier, gd, end, after, n))
    cur.connection.commit()
    A.log("TV_AFF_FREE_GRACE", aid, mid, gd, n, need)
    return dict(out, renews_after=after.isoformat())


def _error(cur, out, aid, mid, tier, days, end, n, e):
    cur.connection.rollback()
    cur.execute(A.FREE_TABLE)
    cur.execute("""INSERT INTO tv_aff_free_months (affiliate_id, membership_id, tier, days, renews_before, confirmed, status, error)
                   VALUES (%s, %s, %s, %s, %s, %s, 'error', %s)""", (aid, mid, tier, days, end, n, str(e)[:400]))
    cur.connection.commit()
    A.log("TV_AFF_FREE_MONTH_ERR", aid, mid, e)
    return dict(out, result="error", why=str(e)[:300])
