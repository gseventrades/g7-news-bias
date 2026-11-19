"""G7 News Bias backtest: replays past mornings through the exact bot and scores them.

For each trading day it gives the brain only what was known before the open:
  - the overnight numbers and levels from backtest/nq_days.csv (from TradingView)
  - that morning's RTTNews pre-open note (published ~8:55am ET = 5:55am PT)
Web search is OFF, so no later news can leak in. The result is scored on NQ
from the 9:30 open to the 4:00 close (ET), the same way the live scorecard is.

Run it from GitHub: Actions > G7 News Bias > Run workflow > mode: backtest.
Environment: the same AI keys as the bot. Optional:
  BT_START / BT_END   dates (default 2026-07-01 .. last day in nq_days.csv)
  BT_SPLIT            first day of the "test" period (default 2026-10-01).
                      Change the bot's instructions only based on the TUNE period;
                      the TEST period tells you if a change really helps.
  BT_READS            1 or 2 (2 = the live double-check, default)
"""
import csv
import datetime as dt
import html
import json
import os
import re
import sys
import time

os.environ["NO_SEARCH"] = "1"
import bias_bot as bot  # noqa: E402

bot.NO_SEARCH = True   # make sure, even if bias_bot was imported earlier

HERE = os.path.dirname(os.path.abspath(__file__))
DAYS = os.path.join(HERE, "backtest", "nq_days.csv")
NOTES = os.path.join(HERE, "backtest", "notes.json")
RTT = "https://www.rttnews.com/Content/MarketAnalysis.aspx?Id={}"
RTT_LATEST_ID = int(os.environ.get("RTT_LATEST_ID", "4607"))   # 4607 = Nov 18, 2026
MONTHS = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July",
                                       "August", "September", "October", "November", "December"], 1)}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ── RTTNews pre-open notes ──────────────────────────────────────────────────
def parse_note(raw):
    m = re.search(r'<span class="spn-artdate">\s*([A-Za-z]+) (\d{1,2}), (\d{4}) (\d{1,2}:\d{2}) ET\s*</span>\s*</span>\s*<p[^>]*>(.*?)</p>',
                  raw, re.S)
    if not m:
        return None
    mon, day, year, hhmm, body = m.groups()
    head = re.search(r'lblHeadLine">(.*?)</span>', raw, re.S)
    text = re.sub(r"<br\s*/?>", "\n", body)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return {"date": f"{year}-{MONTHS[mon]:02d}-{int(day):02d}", "time_et": hhmm,
            "headline": html.unescape(head.group(1)).strip() if head else "", "text": text}


def load_notes(first_day):
    notes = json.load(open(NOTES)) if os.path.exists(NOTES) else {}
    have_ids = {n["id"] for n in notes.values()}
    nid, misses = RTT_LATEST_ID, 0
    while misses < 8:
        if nid in have_ids:
            if min(notes) <= first_day:
                break
            nid -= 1
            continue
        try:
            n = parse_note(bot.get(RTT.format(nid), timeout=30).decode("utf-8", "ignore"))
        except Exception as e:
            log("note", nid, "failed:", e)
            n = None
        if not n:
            misses += 1
        else:
            misses = 0
            n["id"] = nid
            notes.setdefault(n["date"], n)
            log(f"note {nid}: {n['date']} {n['headline'][:60]}")
            if n["date"] < first_day:
                break
        nid -= 1
        time.sleep(1.0)
    json.dump(notes, open(NOTES, "w"), indent=1, ensure_ascii=False)
    return notes


# ── one morning ─────────────────────────────────────────────────────────────
def morning_payload(r, note):
    f = lambda k: float(r[k]) if r[k] else None
    pc, p9 = f("prev_close"), f("price_9am")
    markets = {"NQ": {"last": p9, "prev": pc, "chg_pct": round((p9 - pc) / pc * 100, 2)}}
    if r["vix_9am"] and r["vix_prev"]:
        markets["VIX"] = {"last": f("vix_9am"), "prev": f("vix_prev"),
                          "chg_pct": round((f("vix_9am") - f("vix_prev")) / f("vix_prev") * 100, 2)}
    if r["tnx_9am"] and r["tnx_prev"]:
        markets["10Y yield"] = {"last": f("tnx_9am"), "prev": f("tnx_prev"),
                                "chg_bp": round((f("tnx_9am") - f("tnx_prev")) * 100, 1)}
    levels = {"pdh": f("prev_high"), "pdl": f("prev_low"), "pdc": pc, "onh": f("on_high"), "onl": f("on_low")}
    o = bot.odds(levels, p9)
    calls = bot.level_calls(levels, p9)
    day = dt.date.fromisoformat(r["date"])
    payload = bot.PROMPT.format(
        date=day.strftime("%A %B %-d, %Y"), post_time=bot.POST_TIME, search_note="",
        markets=json.dumps(markets), movers="not available",
        levels=json.dumps(levels), odds=json.dumps(o or "unavailable"),
        calls=json.dumps([c["text"] + f" ({c['pct']}%)" for c in calls] or "none today"),
        calendar="see the pre-open note below", earnings="see the pre-open note below",
        ipos="see the pre-open note below",
        headlines=json.dumps([f"[pre-open note {note['time_et']} ET] {note['headline']}: {note['text'][:6000]}"]),
    )
    return payload, o, calls


def run():
    rows = list(csv.DictReader(open(DAYS)))
    start = os.environ.get("BT_START", "2026-07-01")
    end = os.environ.get("BT_END", rows[-1]["date"])
    split = os.environ.get("BT_SPLIT", "2026-10-01")
    reads = int(os.environ.get("BT_READS", "2"))
    rows = [r for r in rows if start <= r["date"] <= end]
    notes = load_notes(rows[0]["date"])
    far = dt.datetime.now(bot.POST_TZ) + dt.timedelta(days=1)
    results = []
    for r in rows:
        note = notes.get(r["date"])
        if not note:
            log(r["date"], "no pre-open note, skipped")
            continue
        payload, o, calls = morning_payload(r, note)
        try:
            text = bot.consensus(payload, far) if reads == 2 else bot.ask_ai(payload)
        except Exception as e:
            log(r["date"], "AI failed:", e)
            continue
        bias, conf = bot.parse_bias(bot.hold_low_conviction(text))
        op, cl = float(r["open"]), float(r["close"])
        hi, lo, pc = float(r["high"]), float(r["low"]), float(r["prev_close"])
        move = (cl - op) / op * 100
        res = "skip" if bias == "NEUTRAL" else ("win" if (move > 0) == (bias == "BULLISH") else "loss")
        results.append({"date": r["date"], "period": "test" if r["date"] >= split else "tune",
                        "bias": bias, "conf": conf, "move_pct": round(move, 2), "result": res,
                        "points": round((cl - op) * (1 if bias == "BULLISH" else -1), 2) if res != "skip" else 0,
                        "gap_fill_pred": o.get("gap_fill_pct"), "gap_filled": int(lo <= pc <= hi),
                        "level_calls": "".join("1" if bot.grade_call(c, op, hi, lo, cl) else "0" for c in calls)})
        log(f"{r['date']}  {bias:8} {conf:6} move {move:+.2f}%  {res}")
        time.sleep(float(os.environ.get("BT_SLEEP", "4")))   # stay inside free-tier rate limits
    return results, start, end, split


def summarize(results, split):
    def rate(rs):
        c = [x for x in rs if x["result"] != "skip"]
        if not c:
            return "no calls"
        w = sum(x["result"] == "win" for x in c)
        return f"{w}/{len(c)} right ({w / len(c) * 100:.0f}%), {sum(x['points'] for x in c):+,.0f} pts"
    lines = []
    for name in ("tune", "test"):
        rs = [x for x in results if x["period"] == name]
        lines.append(f"**{name.upper()} period** ({len(rs)} days, {sum(x['bias'] == 'NEUTRAL' for x in rs)} neutral): {rate(rs)}")
    for c in ("High", "Medium", "Low"):
        rs = [x for x in results if x["conf"] == c]
        if rs:
            lines.append(f"{c} confidence: {rate(rs)}")
    lc = "".join(x["level_calls"] for x in results)
    if lc:
        lines.insert(0, f"🎯 **Level calls:** {lc.count('1')}/{len(lc)} right ({lc.count('1') / len(lc) * 100:.0f}%)")
    g = [x for x in results if x["gap_fill_pred"] is not None]
    if g:
        hit = sum((x["gap_fill_pred"] >= 50) == bool(x["gap_filled"]) for x in g)
        lines.append(f"Gap-fill odds (>=50% = 'will fill'): right {hit}/{len(g)} ({hit / len(g) * 100:.0f}%)")
    lines.append(f"Test period starts {split}. Judge changes on the TEST line only.")
    return "\n".join(lines)


if __name__ == "__main__":
    results, start, end, split = run()
    if not results:
        sys.exit("No results.")
    out = os.path.join(HERE, "backtest", f"results_{start}_{end}.csv")
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0]))
        w.writeheader()
        w.writerows(results)
    summary = summarize(results, split)
    print("\n" + summary)
    if os.environ.get("DISCORD_WEBHOOK_URL") and os.environ.get("BT_POST", "1") == "1":
        bot.post_discord({"title": f"🧪 G7 News Bias backtest: {start} to {end}", "description": summary,
                          "color": 0x9C27B0, "footer": {"text": "Replayed with pre-open news only, no web search"}})
