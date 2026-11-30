"""G7 Overnight Bias: a news read for NQ's overnight session, posted at 5:45pm Pacific
(8:45pm ET, before Nasdaq's 9pm-4am ET overnight stock session) Sunday to Thursday,
to its own Discord channel. It reuses the morning bot's data and AI parts.

The call: NQ's direction from the post to 4:00am ET (end of the overnight session).
The next evening's post grades it ("Last night: ...") and keeps overnight_scorecard.csv.
"""
import csv
import datetime as dt
import json
import os

import bias_bot as b

POST_TIME = os.environ.get("ON_POST_TIME", "17:45")     # Pacific
LATEST_POST = os.environ.get("ON_LATEST_POST", "18:15")  # never post after this
WORK_LEAD_MIN = 15
MAX_EARLY_MIN = 75      # wake-ups for the other daylight-saving season exit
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
# (475 nights, Dec 2024 - Nov 2026, hourly NQ: price at ~9pm ET -> 4:00am ET).
CALL_RULES = {
    "eve_high": 85,      # price in the top third of the 6pm-9pm range -> breaks the evening high (87/83)
    "eve_low": 85,       # bottom third -> breaks the evening low (84/87)
    "eve_not_both": 76,  # middle third -> won't break BOTH evening high and low (73/80)
    "touch": 74,         # within 0.25% of the 4pm close -> comes back to it (72/77)
    "no_touch": 84,      # 0.5%+ away from the 4pm close -> does NOT come back (91/78)
    "hold_above": 78,    # above the day's high -> still above it at 4am (81/74)
}

PROMPT = """You are a futures analyst writing a short evening note for NQ (Nasdaq-100 futures) traders who trade the OVERNIGHT session.
It is {date}, {post_time} Pacific ({post_time_et} ET). Nasdaq's overnight stock session runs 9:00pm-4:00am ET; NQ futures trade all night.

Decide the bias for NQ from now until 4:00am ET: BULLISH, BEARISH or NEUTRAL.

How to weigh it:
- What moved after today's close: after-hours earnings (megacaps and semis matter most), late headlines, after-hours megacap moves.
- What comes overnight: Asia (China, Japan) and Europe opens, foreign data and central banks, US data due before tomorrow's open (lower confidence if a big US release is due before 9:30am ET; it often lands after this call ends anyway).
- Where NQ trades now vs today's session high/low/close and VWAP, and how it has traded since the 6pm ET reopen.
- Overnight moves are usually small and thin. A clear, fresh catalyst that is not priced in yet is the only reason for Medium. With no such catalyst say NEUTRAL or keep confidence Low. High only for exceptional news. A wrong call costs more than no call.
Be honest. Never invent numbers or events that are not in the data{search_note}.

Writing rules: this goes to traders. Don't mention backtests or how numbers were worked out. Keep it short.

Reply in EXACTLY this format, plain text with Discord markdown, max 1200 characters, no preamble:
BIAS: <BULLISH|BEARISH|NEUTRAL>
CONFIDENCE: <Low|Medium|High>
**Since the close**
<2 to 4 lines, most important first, each like: 🟢 <story in under 15 words>: <why it matters for NQ>  (🟢 helps NQ, 🔴 hurts NQ, ⚪ mixed or watch)>
**After-hours earnings**
• <who reported and how they reacted, or "Nothing major">
**Overnight watch**
• <Asia/Europe/data/events that could move NQ tonight; use the exact open times given in the data, never guess times>
**Why the bias**
• <reason, short>
**Overnight game plan**
• <one or two practical lines using the real levels, e.g. "holding above VWAP 26,480 keeps it bid; below today's low 26,210 opens downside">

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
    if at - now > dt.timedelta(minutes=MAX_EARLY_MIN):
        log("Too early (this wake-up is for the other daylight-saving season), exiting.")
        return None
    if now > deadline:
        log("Too late for tonight's post, skipping.")
        return None
    return at, deadline


def log(*a):
    b.log("[overnight]", *a)


# ── data ────────────────────────────────────────────────────────────────────
def nq_bars(rng="5d"):
    d = json.loads(b.get("https://query1.finance.yahoo.com/v8/finance/chart/NQ%3DF"
                         f"?interval=5m&range={rng}&includePrePost=true"))["chart"]["result"][0]
    q = d["indicators"]["quote"][0]
    out = []
    for t, o, h, l, c, v in zip(d["timestamp"], q["open"], q["high"], q["low"], q["close"], q["volume"]):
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


def on_calls(sess, price):
    """Tonight's level calls from the measured rules (no AI involved)."""
    if not price or not sess.get("close"):
        return []
    f = lambda v: f"{v:,.2f}"
    day = sess.get("day_label") or "today's"
    calls = []
    pc = sess["close"]
    dist = abs(price - pc) / pc * 100
    if dist < 0.25:
        calls.append({"kind": "touch", "level": pc, "pct": CALL_RULES["touch"],
                      "text": f"Comes back to {day} close {f(pc)}"})
    elif dist >= 0.5:
        calls.append({"kind": "no_touch", "level": pc, "pct": CALL_RULES["no_touch"],
                      "text": f"Does NOT come back to {day} close {f(pc)}"})
    eh, el = sess.get("since_6pm_high"), sess.get("since_6pm_low")
    if eh and el and eh > el:
        pos = (price - el) / (eh - el)
        if pos > 0.67:
            calls.append({"kind": "eve_high", "level": eh, "pct": CALL_RULES["eve_high"],
                          "text": f"Breaks the evening high {f(eh)}"})
        elif pos < 0.33:
            calls.append({"kind": "eve_low", "level": el, "pct": CALL_RULES["eve_low"],
                          "text": f"Breaks the evening low {f(el)}"})
        else:
            calls.append({"kind": "eve_not_both", "level": eh, "level2": el, "pct": CALL_RULES["eve_not_both"],
                          "text": f"Won't break BOTH the evening high {f(eh)} and low {f(el)}"})
    if sess.get("high") and price > sess["high"]:
        calls.append({"kind": "hold_above", "level": sess["high"], "pct": CALL_RULES["hold_above"],
                      "text": f"Still above {day} high {f(sess['high'])} at 4am ET"})
    return calls


def grade_on_call(c, hi, lo, end):
    k, lv = c["kind"], c["level"]
    if k == "touch":
        return lo <= lv <= hi
    if k == "no_touch":
        return not (lo <= lv <= hi)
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
    for r in rows:
        if r.get("result") or not r.get("post_ts"):
            continue
        start_t = dt.datetime.fromtimestamp(int(r["post_ts"]), b.ET_TZ)
        end_t = dt.datetime.combine(start_t.date() + dt.timedelta(days=1), dt.time(4, 0), b.ET_TZ)
        if now < end_t:
            continue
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
def build(note, now_pt, sess, calendar, rows, calls=None):
    bias, conf = b.parse_bias(note)
    lean = b.parse_lean(note)
    body = "\n".join(l for l in note.splitlines() if not b.re.search(r"\b(BIAS|CONFIDENCE|LEAN):", l, b.re.I)).strip()
    if bias != "NEUTRAL":
        head = f"**Overnight bias: {b.ICONS[bias]} {bias}**  ·  Confidence: {conf}"
    elif lean:
        head = f"**Overnight bias: ⚪ NO CALL**  ·  leaning {b.ICONS[lean]} {lean.lower()}"
    else:
        head = "**Overnight bias: ⚪ NO CALL**"
    f = lambda v: f"{v:,.2f}"
    lv = []
    if sess.get("now"):
        lv.append(f"NQ now {f(sess['now'])}")
    if sess.get("high"):
        day = "Today" if sess["session_day"] == now_pt.strftime("%A") else sess["session_day"]
        lv.append(f"{day}: High {f(sess['high'])} · Low {f(sess['low'])} · Close {f(sess['close'])}"
                  + (f" · VWAP {f(sess['vwap'])}" if sess.get("vwap") else ""))
    if sess.get("since_6pm_high"):
        lv.append(f"Since 6pm ET: High {f(sess['since_6pm_high'])} · Low {f(sess['since_6pm_low'])}")
    cal = ""
    if calendar:
        hm = lambda t, tz: t.astimezone(tz).strftime("%-I:%M%p").lower()
        cal = "\n\n**US data before the open**\n" + "\n".join(
            f"{'🔴' if r['impact'] == 'High' else '🟠'} {hm(r['time'], b.POST_TZ)} PT / {hm(r['time'], b.ET_TZ)} ET  {r['title']}"
            for r in calendar if r["impact"] in ("High", "Medium"))[:900]
    top = "\n".join(x for x in (head, "*Covers now → 4:00am ET*",
                                "**Levels:** " + "\n".join(lv) if lv else "") if x)
    lastn = last_night_line(rows)
    cl = f"🎯 **Tonight's calls** (by 4:00am ET)\n{calls_block(calls)}\n\n" if calls else ""
    return {
        "title": f"🌙 NQ Overnight Bias: {now_pt:%a %b %-d}",
        "description": ((f"{lastn}\n\n" if lastn else "") + f"{cl}{top}\n\n{body}{cal}")[:4000],
        "color": b.COLORS[bias],
        "footer": {"text": f"G7 Overnight Bias · {record(rows)} · not financial advice"},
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
    markets, _, _ = b.fetch_markets()
    if not sess.get("now") or sess.get("now_age_min", 999) > 30:
        nq = (markets.get("NQ") or {}).get("last")      # live price when Yahoo's bars are stale
        if nq:
            sess["now"] = nq
    if sess.get("session_day"):
        sess["day_label"] = "today's" if sess["session_day"] == now_et.strftime("%A") else f"{sess['session_day']}'s"
    calls = on_calls(sess, sess.get("now"))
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
        log("AI failed, no overnight post tonight:", e)
        return
    if dt.datetime.now(b.POST_TZ) > deadline:
        log(f"Finished after {LATEST_POST}, not posting.")
        return
    b.sleep_until(post_at)
    b.post_discord(build(note, now_pt, sess, calendar, rows, calls), ping=False)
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
        "title": f"🌙 Overnight Recap: {start_t:%a %b %-d} night",
        "description": "\n".join(lines),
        "color": color,
        "footer": {"text": "G7 Overnight Bias · graded from the post to the 4:00am ET close · not financial advice"},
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
