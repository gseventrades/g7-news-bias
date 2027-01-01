"""G7 Overnight Bias: a news read for NQ's overnight session, posted at 2:45pm Pacific
(5:45pm ET, just before NQ futures reopen at 6pm ET / 3pm PT) Sunday to Thursday,
to its own Discord channel. It reuses the morning bot's data and AI parts.

The call: NQ's direction from the post to 4:00am ET (end of the overnight session).
The next evening's post grades it ("Last night: ...") and keeps overnight_scorecard.csv.
"""
import csv
import datetime as dt
import json
import os

import bias_bot as b

POST_TIME = os.environ.get("ON_POST_TIME", "14:45")     # Pacific
LATEST_POST = os.environ.get("ON_LATEST_POST", "15:10")  # never post after this
WORK_LEAD_MIN = 15
MAX_EARLY_MIN = 75      # recap: wake-ups for the other daylight-saving season exit
POST_MAX_EARLY_MIN = 125  # 2:45pm post: wake-ups from ~12:47pm PT count (GitHub can start runs an hour+ late)
END_ET = "04:00"        # the call covers the post -> 4:00am ET
HERE = os.path.dirname(os.path.abspath(__file__))
MARKER = os.path.join(HERE, "last_overnight.txt")
RECAP_MARKER = os.path.join(HERE, "last_overnight_recap.txt")
RECAP_TIME = os.environ.get("ON_RECAP_TIME", "01:10")   # Pacific: 4:10am ET, just after the 4am ET close
RECAP_LATEST = "03:30"
SCORE_FILE = os.path.join(HERE, "overnight_scorecard.csv")
FIELDS = ["date", "post_ts", "bias", "conf", "lean", "start", "end", "move_pct", "result", "lean_result",
          "calls", "call_results"]

# Overnight level calls: rules that held 70%+ in BOTH halves of a 2-year test
# (581 nights, Jul 2024 - Nov 2026, hourly NQ: price at the 5pm ET close -> 6pm-4am ET night).
# "After-hours" = the 4-5pm ET hour after the cash close (1-2pm PT).
# Sharper calls (Nov 30 2026), scaled to how much NQ has been moving at night:
# avg = average one-way night move (max of high-P, P-low, as % of the 5pm ET price P)
# over the last 10 weekday nights (Sunday gaps left out).
CALL_RULES = {
    "move": 85,          # reaches P + 0.5*avg OR P - 0.5*avg before 4am ET (82/89, 575 nights)
    "inside": 77,        # stays inside P +/- 1.5*avg all night (78/77)
    "ah_high": 90,       # (older, near-price calls; kept for grading old rows)
    "ah_low": 88,
    "touch": 77,
}
MOVE_K, INSIDE_K = 0.5, 1.5
# Dropped when the post moved to 2:45pm PT (below 70% from the 5pm ET price):
# no_touch 67%, hold_above 65%, after-hours middle third "won't break both" 43%.

PROMPT = """You are a futures analyst writing a short evening note for NQ (Nasdaq-100 futures) traders who trade the OVERNIGHT session.
It is {date}, {post_time_et} ET, just before NQ futures reopen at 6:00pm ET. Write every time in ET (Eastern), never Pacific. Nasdaq's overnight stock session runs 9:00pm-4:00am ET; NQ futures trade all night.

Decide the bias for NQ from the 6pm ET reopen until 4:00am ET: BULLISH, BEARISH or NEUTRAL.

How to weigh it:
- What moved after today's close: after-hours earnings (megacaps and semis matter most), late headlines, after-hours megacap moves.
- What comes overnight: Asia (China, Japan) and Europe opens, foreign data and central banks, US data due before tomorrow's open (lower confidence if a big US release is due before 9:30am ET; it often lands after this call ends anyway).
- Where NQ trades now vs today's session high/low/close and VWAP, and how it traded in the after-hours hour after the cash close (4-5pm ET).
- Overnight moves are usually small and thin. A clear, fresh catalyst that is not priced in yet is the only reason for Medium. With no such catalyst say NEUTRAL or keep confidence Low. High only for exceptional news. A wrong call costs more than no call.
Be honest. Never invent numbers or events that are not in the data{search_note}.

Writing rules: this goes to traders. Don't mention backtests or how numbers were worked out. Keep it short.

Reply in EXACTLY this format, plain text with Discord markdown, max 1400 characters, no preamble:
BIAS: <BULLISH|BEARISH|NEUTRAL>
CONFIDENCE: <Low|Medium|High>
**Top stories moving markets**
<3 to 5 lines, most important first: what moved after today's close and what comes overnight (Asia/Europe opens, foreign data, central banks; use the exact open times given in the data, never guess times), each like: 🟢 <story in under 15 words>: <why it matters for NQ, a few words>  (🟢 helps NQ, 🔴 hurts NQ, ⚪ mixed or watch)>
**Earnings & IPOs**
• <who reported after the close / reports before tomorrow's open that matters and how they reacted, or "Nothing major">
**Why the bias**
• <reason 1, short>
• <reason 2, short>
**What would flip it**
• <one line>
**Game plan**
• <one or two practical lines that use the real levels AND tonight's calls, e.g. "expect a ~170 pt move either way (reaches 27,260 or 26,910); bullish while above today's VWAP 27,118">

DATA
NQ now and the last regular session (ET; session_day names its day, so say "Friday's high" etc., not "today's", when it is not today): {session}
Tonight's high-probability level calls (each hit 70%+ in a 2-year test; the game plan must be consistent with them, don't repeat them as a list): {calls}
Markets (last vs prior close): {markets}
Megacaps after-hours % change vs today's close: {movers}
Earnings: {earnings}
Overseas cash-market opens tonight (exact, use these times): {opens}
US economic calendar before tomorrow's open (Eastern time): {calendar}
Headlines since late morning, newest first ([topic] title (source, sentiment)): {headlines}
"""


# ── when to run ─────────────────────────────────────────────────────────────
def next_session(day):
    """The trading day the overnight leads into (Sunday evening -> Monday)."""
    d = day + dt.timedelta(days=1)
    while d.weekday() >= 5 or b.futures_closed(d):
        d += dt.timedelta(days=1)
    return d


def plan():
    now = dt.datetime.now(b.POST_TZ)
    if os.environ.get("FORCE") == "1":
        return now, now + dt.timedelta(minutes=30)
    if now.weekday() in (4, 5):                       # Friday / Saturday evening: no overnight
        return None
    if b.futures_closed(now.date() + dt.timedelta(days=1)):
        log("Futures closed tomorrow, no overnight post.")
        return None
    if b.posted_today(now.date(), MARKER):
        log("Overnight bias already posted today.")
        return None
    at, deadline = b._at(now, POST_TIME), b._at(now, LATEST_POST)
    if at - now > dt.timedelta(minutes=POST_MAX_EARLY_MIN):
        log("Too early (this wake-up is for the other daylight-saving season), exiting.")
        return None
    if now > deadline:
        log("Too late for tonight's post, skipping.")
        return None
    return at, deadline


def log(*a):
    b.log("[overnight]", *a)


# ── data ────────────────────────────────────────────────────────────────────
def nq_bars(rng="5d", interval="5m"):
    """NQ bars from Yahoo. Around holidays its 5-minute history can be empty (Jan 1 2027): then 30-minute bars."""
    bars = _nq_bars(rng, interval)
    if not bars and interval == "5m":
        log("no 5-minute bars, using 30-minute bars")
        bars = _nq_bars("10d", "30m")
    return bars


def _nq_bars(rng, interval):
    d = json.loads(b.get("https://query1.finance.yahoo.com/v8/finance/chart/NQ%3DF"
                         f"?interval={interval}&range={rng}&includePrePost=true"))["chart"]["result"][0]
    q = d["indicators"]["quote"][0]
    cols = [q.get(k) or [] for k in ("open", "high", "low", "close", "volume")]
    out = []
    for t, o, h, l, c, v in zip(d.get("timestamp") or [], *cols):
        if None not in (o, h, l, c):
            out.append((dt.datetime.fromtimestamp(t, b.ET_TZ), o, h, l, c, v or 0))
    return out


def session_stats(bars, now_et):
    """Latest regular session (9:30am-4pm ET) high/low/close/VWAP, plus the evening so far."""
    days = sorted({t.date() for t, *_ in bars if "0930" <= t.strftime("%H%M") < "1600" and t.date() <= now_et.date()})
    if not days:
        return {}
    day = days[-1]
    rth = [x for x in bars if x[0].date() == day and "0930" <= x[0].strftime("%H%M") < "1600"]
    pv = sum((h + l + c) / 3 * v for _, _, h, l, c, v in rth)
    vol = sum(v for *_, v in rth)
    out = {"session_day": day.strftime("%A"), "high": max(x[2] for x in rth), "low": min(x[3] for x in rth),
           "close": rth[-1][4], "vwap": round(pv / vol, 2) if vol else None}
    if day == now_et.date():                          # the 4-5pm ET hour after today's cash close
        ah = [x for x in bars if x[0].date() == day and "1600" <= x[0].strftime("%H%M") < "1700"]
        if ah:
            out.update({"ah_high": max(x[2] for x in ah), "ah_low": min(x[3] for x in ah)})
    reopen = dt.datetime.combine(now_et.date(), dt.time(18, 0), b.ET_TZ)
    eve = [x for x in bars if reopen <= x[0] <= now_et]
    if eve:
        out.update({"since_6pm_high": max(x[2] for x in eve), "since_6pm_low": min(x[3] for x in eve)})
    last = [x for x in bars if x[0] <= now_et]
    if last:
        out["now"] = last[-1][4]
        out["now_age_min"] = round((now_et - last[-1][0]).total_seconds() / 60)
    return out


def ah_movers():
    """After-hours % change vs today's regular close for the megacaps."""
    out = {}
    for sym in b.MEGACAPS:
        try:
            d = json.loads(b.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
                                 "?interval=5m&range=1d&includePrePost=true"))["chart"]["result"][0]
            closes = [c for c in d["indicators"]["quote"][0]["close"] if c is not None]
            reg = d["meta"].get("regularMarketPrice")
            if closes and reg:
                out[sym] = round((closes[-1] - reg) / reg * 100, 2)
        except Exception as e:
            log("after-hours quote failed", sym, e)
    return out


def earnings_tonight(today_et, nxt):
    if not b.FINNHUB:
        return "unavailable"
    try:
        rows = b.fh("calendar/earnings", **{"from": str(today_et), "to": str(nxt)}).get("earningsCalendar") or []
    except Exception as e:
        log("earnings failed", e)
        return "unavailable"
    out = {"after_close_today": [], "before_open_tomorrow": []}
    for r in rows:
        if (r.get("revenueEstimate") or 0) < 3e9:
            continue
        item = f"{r.get('symbol')} (rev est ${r['revenueEstimate'] / 1e9:.1f}B)"
        if r.get("date") == str(today_et) and r.get("hour") == "amc":
            out["after_close_today"].append(item)
        elif r.get("date") == str(nxt) and r.get("hour") == "bmo":
            out["before_open_tomorrow"].append(item)
    return out


OPENS = [("Tokyo", "Asia/Tokyo", 9, 0), ("Shanghai", "Asia/Shanghai", 9, 30), ("Hong Kong", "Asia/Hong_Kong", 9, 30),
         ("Frankfurt", "Europe/Berlin", 9, 0), ("London", "Europe/London", 8, 0)]


def market_opens(now_et):
    """Tonight's overseas cash-market opens, in ET (worked out, so the AI never guesses them)."""
    from zoneinfo import ZoneInfo
    out = []
    start = dt.datetime.combine(now_et.date(), dt.time(18, 0), b.ET_TZ)   # tonight's 6pm ET reopen
    for name, tz, h, m in OPENS:
        z = ZoneInfo(tz)
        t = dt.datetime.combine(start.astimezone(z).date(), dt.time(h, m), z)
        while t < start or t.weekday() >= 5:
            t = dt.datetime.combine(t.date() + dt.timedelta(days=1), dt.time(h, m), z)
        hm = f"{t.astimezone(b.ET_TZ):%-I:%M%p}".lower()
        out.append(f"{name} {'opened' if t <= now_et else 'opens'} {hm} ET")
    return out


def night_avg():
    """Average one-way night move (fraction of price) over the last 10 weekday nights,
    measured like the backtest: hourly bars, price at the 5pm ET close -> 6pm-4am ET."""
    d = json.loads(b.get("https://query1.finance.yahoo.com/v8/finance/chart/NQ%3DF"
                         "?interval=60m&range=1mo"))["chart"]["result"][0]
    q = d["indicators"]["quote"][0]
    bars = [(dt.datetime.fromtimestamp(t, b.ET_TZ), h, l, c)
            for t, h, l, c in zip(d["timestamp"], q["high"], q["low"], q["close"]) if None not in (h, l, c)]
    days = sorted({t.date() for t, *_ in bars})
    exs = []
    for i, day in enumerate(days[:-1]):
        if day.weekday() == 6:                     # Sunday: price is Friday's, the gap would inflate it
            continue
        pre = [x for x in bars if x[0] < dt.datetime.combine(day, dt.time(18, 0), b.ET_TZ)]
        night = [x for x in bars if (x[0].date() == day and x[0].hour >= 18)
                 or (x[0].date() == days[i + 1] and x[0].hour <= 3)]
        if not pre or len(night) < 8 or pre[-1][0].date() != day:
            continue
        p = pre[-1][3]
        exs.append(max(max(x[1] for x in night) - p, p - min(x[2] for x in night)) / p)
    exs = exs[-10:]
    return sum(exs) / len(exs) if len(exs) >= 5 else None


def on_calls(sess, price, avg=None):
    """Tonight's calls from the measured rules (no AI involved)."""
    if not price or not avg:
        return []
    f = lambda v: f"{v:,.2f}"
    d, w = price * avg * MOVE_K, price * avg * INSIDE_K
    return [
        {"kind": "move", "level": round(price + d, 2), "level2": round(price - d, 2), "pct": CALL_RULES["move"],
         "text": f"Reaches {f(price + d)} or {f(price - d)} (±{d:,.0f} pts from {f(price)})"},
        {"kind": "inside", "level": round(price + w, 2), "level2": round(price - w, 2), "pct": CALL_RULES["inside"],
         "text": f"Stays between {f(price - w)} and {f(price + w)} all night (±{w:,.0f} pts)"},
    ]


def grade_on_call(c, hi, lo, end):
    k, lv = c["kind"], c["level"]
    if k == "touch":
        return lo <= lv <= hi
    if k == "no_touch":
        return not (lo <= lv <= hi)
    if k == "move":
        return hi >= lv or lo <= c["level2"]
    if k == "inside":
        return hi < lv and lo > c["level2"]
    if k == "ah_high":
        return hi > lv
    if k == "ah_low":
        return lo < lv
    if k == "eve_high":
        return hi > lv
    if k == "eve_low":
        return lo < lv
    if k == "eve_not_both":
        return not (hi > lv and lo < c["level2"])
    if k == "hold_above":
        return end > lv
    return False


def calls_block(calls, results=None):
    if not calls:
        return ""
    out = []
    for i, c in enumerate(calls):
        mark = ""
        if results and i < len(results):
            mark = "✅ " if results[i] == "1" else "❌ "
        out.append(f"• {mark}{c['text']}" + ("" if results else f": **{c['pct']}%**"))
    return "\n".join(out)


# ── scorecard ───────────────────────────────────────────────────────────────
def load():
    try:
        with open(SCORE_FILE, newline="") as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def save(rows):
    with open(SCORE_FILE, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})


def grade_open_rows(rows, bars):
    """Fill in the result of past calls whose 4am ET end has passed."""
    now = dt.datetime.now(b.ET_TZ)
    recent, older = bars, None
    for r in rows:
        bars = recent
        if r.get("result") or not r.get("post_ts"):
            continue
        start_t = dt.datetime.fromtimestamp(int(r["post_ts"]), b.ET_TZ)
        end_t = dt.datetime.combine(start_t.date() + dt.timedelta(days=1), dt.time(4, 0), b.ET_TZ)
        if now < end_t:
            continue
        at_end = [x for x in bars if end_t - dt.timedelta(minutes=30) <= x[0] < end_t]
        if not at_end:                                # a night missed earlier: use the longer history
            if older is None:
                try:
                    older = nq_bars("1mo", "30m")
                except Exception as e:
                    log("longer history failed", e)
                    older = []
            bars = older
            at_end = [x for x in bars if end_t - dt.timedelta(minutes=30) <= x[0] < end_t]
        at_start = [x for x in bars if start_t - dt.timedelta(minutes=30) <= x[0] <= start_t]
        start = at_start[-1][4] if at_start else (float(r["start"]) if r.get("start") else None)
        if not at_end or not start:
            if now - end_t > dt.timedelta(days=3):
                r["result"] = "nodata"
            continue
        end = at_end[-1][4]
        r["start"] = f"{start:.2f}"
        move = (end - start) / start * 100
        r["end"], r["move_pct"] = f"{end:.2f}", f"{move:.2f}"
        up = end > start
        r["result"] = "skip" if r["bias"] == "NEUTRAL" else ("win" if (r["bias"] == "BULLISH") == up else "loss")
        if r.get("lean"):
            r["lean_result"] = "win" if (r["lean"] == "BULLISH") == up else "loss"
        calls = json.loads(r["calls"]) if r.get("calls") else []
        night = [x for x in bars if start_t <= x[0] < end_t]
        if calls and night:
            hi, lo = max(x[2] for x in night), min(x[3] for x in night)
            r["call_results"] = "".join("1" if grade_on_call(c, hi, lo, end) else "0" for c in calls)
    return rows


def record(rows):
    called = [r for r in rows if r.get("result") in ("win", "loss")]
    leans = [r for r in rows if r.get("lean_result") in ("win", "loss")]
    if not called and not leans and not any(r.get("call_results") for r in rows):
        return "building"
    w = sum(r["result"] == "win" for r in called)
    lw = sum(r["lean_result"] == "win" for r in leans)
    cr = "".join(r.get("call_results") or "" for r in rows)
    parts = [f"🎯 calls {cr.count('1')}/{len(cr)} ({cr.count('1') / len(cr):.0%})"] if cr else []
    if called:
        parts.append(f"bias {w}/{len(called)} ({w / len(called):.0%})")
    if leans:
        parts.append(f"lean {lw}/{len(leans)} ({lw / len(leans):.0%})")
    return " · ".join(parts)


def last_night_line(rows):
    done = [r for r in rows if r.get("result") in ("win", "loss", "skip")]
    if not done:
        return ""
    r = done[-1]
    mv = float(r["move_pct"]) if r.get("move_pct") else None
    mv_txt = f"NQ {mv:+.2f}% by 4am ET" if mv is not None else "NQ move unavailable"
    if r["result"] == "skip":
        lean = f" (lean {r['lean'].lower()} {'✅' if r.get('lean_result') == 'win' else '❌'})" if r.get("lean") else ""
        verdict = f"⚪ no call{lean}"
    else:
        verdict = f"{b.ICONS[r['bias']]} {r['bias'].lower()} {'✅' if r['result'] == 'win' else '❌'}"
    cr = r.get("call_results") or ""
    calls_txt = f" · 🎯 {cr.count('1')}/{len(cr)} calls" if cr else ""
    return f"**Last overnight:** {verdict}{calls_txt} · {mv_txt}"


# ── post ────────────────────────────────────────────────────────────────────
def build(note, now_pt, sess, calendar, rows, calls=None, numbers_line=""):
    """Same layout as the morning News Bias post."""
    bias, conf = b.parse_bias(note)
    lean = b.parse_lean(note)
    body = "\n".join(l for l in note.splitlines() if not b.re.search(r"\b(BIAS|CONFIDENCE|LEAN):", l, b.re.I)).strip()
    if bias != "NEUTRAL":
        head = f"**News bias: {b.ICONS[bias]} {b.LABELS[bias]}**  ·  Confidence: {conf}"
    elif lean:
        head = f"**News bias: {b.ICONS['NEUTRAL']} NO CALL**  ·  leaning {b.ICONS[lean]} {lean.lower()}"
    else:
        head = f"**News bias: {b.ICONS['NEUTRAL']} NO CALL**"
    f = lambda v: f"{v:,.2f}"
    lv = []
    if sess.get("high"):
        d = "Today" if sess["session_day"] == now_pt.strftime("%A") else sess["session_day"][:3]
        lv += [f"{d}-{name} {f(sess[k])}" for k, name in (("high", "High"), ("low", "Low"), ("close", "Close"),
                                                            ("vwap", "VWAP")) if sess.get(k)]
    if sess.get("ah_high"):
        lv += [f"AH-High {f(sess['ah_high'])}", f"AH-Low {f(sess['ah_low'])}"]
    if sess.get("avg_night_move_pts"):
        lv.append(f"Avg night move ±{sess['avg_night_move_pts']:,} pts")
    levels = "**Levels:** " + " · ".join(lv) if lv else ""
    if calendar is None:
        cal_txt = "Calendar unavailable tonight, check before trading."
    else:
        hm = lambda t, tz: t.astimezone(tz).strftime("%-I:%M%p").lower()
        rows_c = [f"{'🔴' if r['impact'] == 'High' else '🟠'} {hm(r['time'], b.ET_TZ)} ET  {r['title']}"
                  + (f" (fcst {r['forecast']})" if r.get("forecast") else "")
                  for r in calendar if r["impact"] in ("High", "Medium")]
        cal_txt = "\n".join(rows_c[:10]) or "No major US data before tomorrow's open."
    top = "\n".join(x for x in (head, "*Covers the 6:00pm ET reopen → 4:00am ET*", numbers_line, levels) if x)
    cl = f"🎯 **Tonight's calls** (by 4:00am ET)\n{calls_block(calls)}\n\n" if calls else ""
    return {
        "title": f"NQ After-Hours News Bias: {now_pt:%a %b %-d}",
        "description": b.fit(f"{cl}{top}\n\n", b.tidy(body), f"\n\n**Tonight's events**\n{cal_txt}"),
        "color": b.COLORS[bias],
        "footer": {"text": f"G7 After-Hours News Bias · {record(rows)} · not financial advice"},
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
    }


def main():
    hook = os.environ.get("DISCORD_OVERNIGHT_WEBHOOK_URL")
    if os.environ.get("DRY_RUN") != "1":
        if not hook:
            log("DISCORD_OVERNIGHT_WEBHOOK_URL is not set, not posting (it must never go to the morning channel).")
            return
        os.environ["DISCORD_WEBHOOK_URL"] = hook
    p = plan()
    if not p:
        return
    post_at, deadline = p
    b._DEADLINE, b._POST_AT = deadline, post_at
    b.sleep_until(post_at - dt.timedelta(minutes=WORK_LEAD_MIN))
    now_pt = dt.datetime.now(b.POST_TZ)
    now_et = dt.datetime.now(b.ET_TZ)
    today_et, nxt = now_et.date(), next_session(now_et.date())

    try:
        bars = nq_bars()
    except Exception as e:
        log("NQ bars failed", e)
        bars = []
    rows = grade_open_rows(load(), bars)
    sess = session_stats(bars, now_et)
    markets, _, numbers_line = b.fetch_markets()
    if not sess.get("now") or sess.get("now_age_min", 999) > 30:
        nq = (markets.get("NQ") or {}).get("last")      # live price when Yahoo's bars are stale
        if nq:
            sess["now"] = nq
    if sess.get("session_day"):
        sess["day_label"] = "today's" if sess["session_day"] == now_et.strftime("%A") else f"{sess['session_day']}'s"
    try:
        avg = night_avg()
    except Exception as e:
        log("night average failed", e)
        avg = None
    sess["avg_night_move_pts"] = round(sess["now"] * avg) if avg and sess.get("now") else None
    calls = on_calls(sess, sess.get("now"), avg)
    movers = ah_movers()
    calendar = b.fetch_calendar(nxt)
    calendar = [r for r in calendar or [] if r["time"].astimezone(b.ET_TZ).strftime("%H%M") < "0930"]
    headlines = b.merge_news(b.finnhub_news(hours=10), b.fetch_headlines(hours=10))
    earnings = earnings_tonight(today_et, nxt)
    log(f"news items: {len(headlines)}, session: {sess}, movers: {movers}, calls: {[c['text'] for c in calls]}")

    payload = PROMPT.format(
        date=now_pt.strftime("%A %B %-d, %Y"), post_time=POST_TIME,
        post_time_et=b._at(now_pt, POST_TIME).astimezone(b.ET_TZ).strftime("%-I:%M%p").lower(),
        search_note=b.SEARCH_NOTE,
        session=json.dumps(sess, default=str), markets=json.dumps(markets), movers=json.dumps(movers),
        earnings=json.dumps(earnings), opens=json.dumps(market_opens(now_et)),
        calls=json.dumps([c["text"] + f" ({c['pct']}%)" for c in calls] or "none tonight"),
        calendar=json.dumps([{"time_et": r["time"].astimezone(b.ET_TZ).strftime("%H:%M"), "event": r["title"],
                              "impact": r["impact"], "forecast": r["forecast"]} for r in calendar] or "none"),
        headlines=json.dumps([f"[{h['topic']}] {h['title']}"
                              + (f" ({h.get('src', '')}{', ' + h['sentiment'] if h.get('sentiment') else ''})"
                                 if h.get('src') or h.get('sentiment') else "")
                              + (f": {h['summary']}" if h['summary'] else "") for h in headlines]),
    )
    if b.session_note(nxt):
        payload += "\n\nNOTE FOR TOMORROW: " + b.session_note(nxt).replace("*", "")
    try:
        note = b.hold_low_conviction(b.consensus(payload, deadline))
        note = note.replace("No call today", "No call tonight").replace("Trade the levels and odds.", "Trade the levels.")
    except Exception as e:
        log("AI failed, posting the calls, levels and headlines without a bias:", e)
        note = b.backup_note(headlines, earnings, "tonight")
    if dt.datetime.now(b.POST_TZ) > deadline:
        log(f"Finished after {LATEST_POST}, not posting.")
        return
    b.sleep_until(post_at)
    b.post_discord(build(note, now_pt, sess, calendar, rows, calls, numbers_line), ping=False)
    if os.environ.get("DRY_RUN") == "1":
        log("Test run: nothing saved.")
        return
    # A real post (scheduled or started by hand) counts as tonight's: saved and marked,
    # so a late scheduled wake-up can't post a second time.
    bias, conf = b.parse_bias(note)
    lean = b.parse_lean(note) if bias == "NEUTRAL" else bias
    rows.append({"date": str(today_et), "post_ts": str(int(dt.datetime.now(dt.timezone.utc).timestamp())),
                 "bias": bias, "conf": conf, "lean": lean,
                 "start": f"{sess['now']:.2f}" if sess.get("now") else "",
                 "calls": json.dumps(calls) if calls else ""})
    save(rows)
    b.mark_posted(now_pt.date(), MARKER)


# ── recap (after the 4am ET close) ─────────────────────────────────────────
def plan_recap():
    now = dt.datetime.now(b.POST_TZ)
    if os.environ.get("FORCE") == "1":
        return now
    if now.weekday() >= 5:                            # Sat/Sun early morning: no overnight to grade
        return None
    if b.posted_today(now.date(), RECAP_MARKER):
        log("Overnight recap already posted today.")
        return None
    at = b._at(now, RECAP_TIME)
    if at - now > dt.timedelta(minutes=MAX_EARLY_MIN):
        log("Too early (this wake-up is for the other daylight-saving season), exiting.")
        return None
    if now > b._at(now, RECAP_LATEST):
        log("Too late for the overnight recap, skipping.")
        return None
    return at


def recap_embed(r, rows, bars):
    f = lambda v: f"{v:,.2f}"
    start_t = dt.datetime.fromtimestamp(int(r["post_ts"]), b.ET_TZ)
    end_t = dt.datetime.combine(start_t.date() + dt.timedelta(days=1), dt.time(4, 0), b.ET_TZ)
    night = [x for x in bars if start_t <= x[0] < end_t]
    if r["bias"] != "NEUTRAL":
        call = f"{b.ICONS[r['bias']]} {r['bias']} ({r.get('conf') or '?'})"
        verdict = "✅ Right" if r["result"] == "win" else "❌ Wrong"
    elif r.get("lean"):
        call = f"⚪ No call · leaning {b.ICONS[r['lean']]} {r['lean'].lower()}"
        verdict = f"Lean {'✅ right' if r.get('lean_result') == 'win' else '❌ wrong'}"
    else:
        call, verdict = "⚪ No call", "Nothing to grade"
    lines = [f"**Call:** {call}",
             f"**NQ:** {f(float(r['start']))} at the post → {f(float(r['end']))} at 4:00am ET (**{float(r['move_pct']):+.2f}%**)"]
    if night:
        lines.append(f"**Overnight range:** High {f(max(x[2] for x in night))} · Low {f(min(x[3] for x in night))}")
    lines.append(f"**Bias result:** {verdict}")
    calls = json.loads(r["calls"]) if r.get("calls") else []
    cr = r.get("call_results") or ""
    if calls and cr:
        lines += ["", f"🎯 **Calls: {cr.count('1')}/{len(cr)} hit**", calls_block(calls, list(cr))]
    lines += ["", f"**Record:** {record(rows)}"]
    color = b.COLORS["BULLISH"] if r["result"] == "win" or r.get("lean_result") == "win" else (
        b.COLORS["BEARISH"] if r["result"] == "loss" or r.get("lean_result") == "loss" else b.COLORS["NEUTRAL"])
    return {
        "title": f"📊 After-Hours Results: {start_t:%a %b %-d}",
        "description": "\n".join(lines),
        "color": color,
        "footer": {"text": "G7 After-Hours News Bias · graded 6:00pm ET reopen → 4:00am ET · not financial advice"},
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
    }


def recap_main():
    at = plan_recap()
    if not at:
        return
    b._DEADLINE = b._POST_AT = None
    b.sleep_until(at)
    try:
        bars = nq_bars()
    except Exception as e:
        log("NQ bars failed", e)
        bars = []
    rows = grade_open_rows(load(), bars)
    now = dt.datetime.now(b.ET_TZ)
    recent = [r for r in rows if r.get("post_ts")
              and now - dt.datetime.fromtimestamp(int(r["post_ts"]), b.ET_TZ) < dt.timedelta(hours=14)]
    posted = False
    if not recent:
        log("No overnight call from last night to grade.")
    elif recent[-1].get("result") not in ("win", "loss", "skip"):
        log("Last night's call could not be graded yet (no 4am ET price data); a later wake-up will retry.")
    else:
        b.post_discord(recap_embed(recent[-1], rows, bars), ping=False)
        posted = True
    if os.environ.get("DRY_RUN") == "1":
        log("Test run: nothing saved.")
        return
    save(rows)
    if posted or not recent:
        b.mark_posted(dt.datetime.now(b.POST_TZ).date(), RECAP_MARKER)


def run():
    hook = os.environ.get("DISCORD_OVERNIGHT_WEBHOOK_URL")
    if os.environ.get("DRY_RUN") != "1":
        if not hook:
            log("DISCORD_OVERNIGHT_WEBHOOK_URL is not set, not posting (it must never go to the morning channel).")
            return
        os.environ["DISCORD_WEBHOOK_URL"] = hook
    if os.environ.get("MODE", "").startswith("overnight-recap"):
        recap_main()
    else:
        main()


if __name__ == "__main__":
    run()
