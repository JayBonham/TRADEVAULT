/* =================================================================
   30-DAY TRADING ACCELERATOR WEBINAR SCHEDULE: source of truth for /30day pages.
   One-off sessions (not weekly). Shows the next session that hasn't finished;
   after the last one it keeps showing the last one.
   Keep in step with public/jaybonham/api/_tv_accel_invite.py (SESSIONS, time).
   It's live inside The Trade Vault. Every invite and page links to /30day/live, which sends people on to joinUrl
   (empty until Jay gives the link; the page then says the link appears there before it starts).
   ================================================================= */
var WEBINAR = {
  sessions: ['2026-12-30'],         // ET dates (YYYY-MM-DD)
  hour: 14, minute: 0,              // 2:00 PM ET (7:00 PM UK)
  tz: 'America/New_York', tzLabel: 'ET',
  zoom: 'https://thetradevault.co/30day/live',   // the link in invites and buttons (stable)
  joinUrl: '',                                  // where /30day/live sends people: the TradeVault live room link from Jay
  zoomId: '', zoomPass: '',
  durationMin: 90,
  liveWindowMin: 105,
  title: 'One Strategy for 2027: Free Live Training with Jay Bonham & Tyler Collins',
  zoomFor: {}
};

window.JBW = (function () {
  function tzOffset(date, tz) {
    var p = {};
    new Intl.DateTimeFormat('en-US', { timeZone: tz, hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' })
      .formatToParts(date).forEach(function (x) { p[x.type] = x.value; });
    return Date.UTC(+p.year, p.month - 1, +p.day, +p.hour, +p.minute, +p.second) - date.getTime();
  }
  function zoned(y, mo, d, h, mi, tz) {
    var guess = Date.UTC(y, mo, d, h, mi);
    var t = guess - tzOffset(new Date(guess), tz);
    return new Date(guess - tzOffset(new Date(t), tz));
  }
  function ymd(d) { return d.getUTCFullYear() + '-' + ('0' + (d.getUTCMonth() + 1)).slice(-2) + '-' + ('0' + d.getUTCDate()).slice(-2); }
  function at(day) { var p = day.split('-').map(Number); return zoned(p[0], p[1] - 1, p[2], WEBINAR.hour, WEBINAR.minute, WEBINAR.tz); }
  function nextSession(now) {
    var list = WEBINAR.sessions.map(at);
    for (var i = 0; i < list.length; i++) if (list[i].getTime() + WEBINAR.liveWindowMin * 60000 > now) return list[i];
    return list[list.length - 1];
  }

  // a registered session can be pinned with ?s=<ISO> (used by the confirmation page)
  var start = null;
  try {
    var q = new URLSearchParams(location.search).get('s');
    if (q && !isNaN(Date.parse(q))) start = new Date(q);
  } catch (e) {}
  if (!start) start = nextSession(Date.now());

  // per-date Zoom override (ET date of the session)
  var etDay = new Intl.DateTimeFormat('en-CA', { timeZone: WEBINAR.tz, year: 'numeric', month: '2-digit', day: '2-digit' }).format(start);
  var zo = (WEBINAR.zoomFor || {})[etDay];
  if (zo) { WEBINAR.zoom = zo.zoom; WEBINAR.zoomId = zo.zoomId; WEBINAR.zoomPass = zo.zoomPass; }

  var end = new Date(start.getTime() + WEBINAR.durationMin * 60000);
  var fmt = function (o, tz) { return new Intl.DateTimeFormat('en-US', Object.assign({ timeZone: tz }, o)).format(start); };
  var userTz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  var local = '';
  if (userTz && tzOffset(start, userTz) !== tzOffset(start, WEBINAR.tz)) {
    local = 'That\'s ' + new Intl.DateTimeFormat('en-US', { weekday: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short' }).format(start) + ' your time';
  }

  var z = function (dt) { return dt.toISOString().replace(/[-:]/g, '').replace(/\.\d{3}/, ''); };
  var details = 'Free live training with Jay Bonham and Tyler Collins: why most traders stay stuck at break-even, and the one-strategy plan for 2027.\n\nIt\'s live inside The Trade Vault. Join here: ' + WEBINAR.zoom + '\n\nJoin a few minutes early.';
  var gcal = 'https://calendar.google.com/calendar/render?action=TEMPLATE&text=' + encodeURIComponent(WEBINAR.title) +
             '&dates=' + z(start) + '/' + z(end) + '&details=' + encodeURIComponent(details) + '&location=' + encodeURIComponent(WEBINAR.zoom);

  function ics() {
    var body = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//The Trade Vault//Accelerator Webinar//EN', 'BEGIN:VEVENT',
      'UID:accel-' + z(start) + '@thetradevault.co', 'DTSTAMP:' + z(new Date()), 'DTSTART:' + z(start), 'DTEND:' + z(end),
      'SUMMARY:' + WEBINAR.title, 'DESCRIPTION:' + details.replace(/\n/g, '\\n'), 'LOCATION:' + WEBINAR.zoom,
      'BEGIN:VALARM', 'TRIGGER:-PT15M', 'ACTION:DISPLAY', 'DESCRIPTION:Jay & Ty go live in 15 minutes', 'END:VALARM',
      'END:VEVENT', 'END:VCALENDAR'].join('\r\n');
    var a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([body], { type: 'text/calendar' }));
    a.download = 'one-strategy-2027-live.ics';
    document.body.appendChild(a); a.click(); a.remove();
  }

  function set(sel, txt) { document.querySelectorAll(sel).forEach(function (e) { e.textContent = txt; }); }

  var pad = function (n) { return (n < 10 ? '0' : '') + n; };
  function countdown() {
    if (window.__jbwCd) return; window.__jbwCd = 1;  // /30day/live reloads this file every minute
    function tick() {
      var ms = start.getTime() - Date.now();
      if (ms <= 0) {
        set('[data-cd-mini]', '● Live now');
        document.querySelectorAll('[data-cd] b').forEach(function (b) { b.textContent = '00'; });
        return;
      }
      var s = Math.floor(ms / 1000), d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
      document.querySelectorAll('[data-cd]').forEach(function (c) {
        c.querySelector('[data-d]').textContent = pad(d);
        c.querySelector('[data-h]').textContent = pad(h);
        c.querySelector('[data-m]').textContent = pad(m);
        c.querySelector('[data-s]').textContent = pad(sec);
      });
      set('[data-cd-mini]', 'Starts in ' + (d ? d + 'd ' : '') + pad(h) + 'h ' + pad(m) + 'm ' + pad(sec) + 's');
    }
    tick(); setInterval(tick, 1000);
  }

  var J = {
    config: WEBINAR, start: start, end: end,
    day: fmt({ weekday: 'long' }, WEBINAR.tz),
    date: fmt({ month: 'short', day: 'numeric' }, WEBINAR.tz),
    dateL: fmt({ weekday: 'long', month: 'long', day: 'numeric' }, WEBINAR.tz),
    time: fmt({ hour: 'numeric', minute: '2-digit' }, WEBINAR.tz) + ' ' + WEBINAR.tzLabel,
    local: local, gcal: gcal, ics: ics, set: set, countdown: countdown
  };

  // fill the standard placeholders on whichever page loaded this
  function fill() {
    set('[data-when-short],[data-when-short2],[data-when-short3]', J.day + ', ' + J.date + ' · ' + J.time);
    set('[data-when-date]', J.day + ' ' + J.date);
    set('[data-when-day]', J.day);
    set('[data-when-time]', J.time);
    set('[data-when-local]', J.local || 'Live with Jay & Ty');
    set('[data-when-ribbon]', 'Live · ' + J.day + ' ' + J.date + ' · ' + J.time);
    set('[data-when-full],[data-when-full2]', J.dateL + ' at ' + J.time);
    set('[data-yr]', new Date().getFullYear());
    document.querySelectorAll('[data-zoom]').forEach(function (a) { a.href = WEBINAR.zoom; });
    set('[data-zoom-info]', 'THETRADEVAULT.CO/30DAY/LIVE');
    document.querySelectorAll('[data-gcal]').forEach(function (a) { a.href = gcal; });
    document.querySelectorAll('[data-ics]').forEach(function (b) { b.addEventListener('click', ics); });
    if (document.querySelector('[data-cd]')) countdown();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', fill); else fill();
  return J;
})();
