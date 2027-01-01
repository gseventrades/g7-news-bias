"""G7 News Bias: posts a pre-market NQ bias to Discord every weekday morning.

Pulls overnight prices, today's US economic calendar and the latest market
headlines, asks Claude to weigh them, and posts the result to a Discord webhook.

Environment variables:
  DISCORD_WEBHOOK_URL  (required) Discord channel webhook
  GEMINI_API_KEY       (free) Google Gemini key: the main brain, with Google Search
  GROQ_API_KEY         (free, optional) backup brain if Gemini is down
  ANTHROPIC_API_KEY    (optional, paid) Claude: used first if you add it
  GEMINI_MODEL         (optional) default: gemini-flash-latest
  GROQ_MODEL           (optional) default: openai/gpt-oss-120b
  FINNHUB_API_KEY      (recommended, free) news, earnings + IPO calendars
  ALPHAVANTAGE_API_KEY (recommended, free) news with sentiment scores
  MODE                 morning (default) or score (end-of-day scorecard)
  CLAUDE_MODEL         (optional) default: claude-sonnet-5-5
  POST_TIME            (optional) local post time, default 06:00
  POST_TZ              (optional) default America/Los_Angeles
  FORCE=1              post right now (manual runs / testing)
  DRY_RUN=1            print the message instead of posting it
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

UA = {"User-Agent": "Mozilla/5.0 (G7NewsBias/1.0)"}
ET_TZ = ZoneInfo("America/New_York")
POST_TZ = ZoneInfo(os.environ.get("POST_TZ", "America/Los_Angeles"))
POST_TIME = os.environ.get("POST_TIME", "06:15")
LATEST_POST = os.environ.get("LATEST_POST", "06:30")   # never post after this
SCORE_TIME = os.environ.get("SCORE_TIME", "14:15")     # results post (after the 1pm PT close)
WORK_LEAD_MIN = 15                                       # start gathering 15 min before the post time
MAX_EARLY_MIN = 135    # wake-ups from ~4:00am Pacific count (GitHub can start runs over an hour late); earlier ones exit
SCORE_MAX_EARLY_MIN = 100
MARKER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_post.txt")
SCORE_MARKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_score.txt")
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
# Tried in order: if Google retires a name, the next one is used.
GEMINI_MODELS = [m for m in [os.environ.get("GEMINI_MODEL"), "gemini-flash-latest",
                             "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"] if m]
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
NO_SEARCH = os.environ.get("NO_SEARCH") == "1"   # backtests: no web search (it would leak later news)

MARKETS = [  # (symbol, label, kind)
    ("NQ=F", "NQ", "pct"),
    ("ES=F", "ES", "pct"),
    ("^VIX", "VIX", "lvl"),
    ("^TNX", "10Y yield", "yield"),
    ("DX-Y.NYB", "Dollar (DXY)", "pct"),
    ("CL=F", "Oil", "pct"),
    ("GC=F", "Gold", "pct"),
]
MEGACAPS = ["NVDA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "AVGO", "TSLA"]
CNBC = "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id="
GNEWS = "https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q="
FEEDS = [  # (topic, url)
    ("markets", CNBC + "100003114"),          # top news
    ("markets", CNBC + "20910258"),           # economy
    ("markets", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("markets", "https://feeds.content.dowjones.io/public/rss/mw_marketpulse"),
    ("markets", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=%5EIXIC,NVDA,AAPL,MSFT,AMZN,META,GOOGL,AVGO,TSLA&region=US&lang=en-US"),
    ("earnings", CNBC + "15839135"),
    ("tech", CNBC + "19854910"),
    ("politics", CNBC + "10000113"),
    ("world", CNBC + "100727362"),
    ("politics", GNEWS + "stock+market+tariffs+OR+White+House+OR+Congress+OR+Trump+when:1d"),
    ("world", GNEWS + "markets+war+OR+China+OR+Russia+OR+Middle+East+OR+sanctions+when:1d"),
    ("fed", GNEWS + "Federal+Reserve+OR+Powell+OR+rate+cut+when:1d"),
    ("earnings", GNEWS + "earnings+stock+premarket+when:1d"),
    ("ipo", GNEWS + "IPO+debut+OR+prices+IPO+when:2d"),
]
NASDAQ_HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
              "Accept": "application/json, text/plain, */*", "Origin": "https://www.nasdaq.com",
              "Referer": "https://www.nasdaq.com/"}
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FINNHUB = os.environ.get("FINNHUB_API_KEY", "")
ALPHAV = os.environ.get("ALPHAVANTAGE_API_KEY", "")
SCORE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scorecard.csv")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get(url, timeout=20, headers=None, tries=2):
    if ai_seconds_left() < 60:   # data gathering must never push the post past 6:20
        raise RuntimeError("out of time before the 6:20 cutoff")
    for i in range(tries):
        try:
            u = url.replace("//query1.finance.yahoo", "//query2.finance.yahoo") if i else url   # retry on Yahoo's other server
            req = urllib.request.Request(u, headers=headers or UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(3)


# ── timing ──────────────────────────────────────────────────────────────────
# US stock market holidays, worked out for every year (no yearly update needed).
def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e, f = b // 4, b % 4, (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    p = h + m - 7 * n + 114
    return dt.date(y, p // 31, p % 31 + 1)


def _nth(y, month, weekday, n):
    """n-th weekday of a month (n = -1: the last one)."""
    if n > 0:
        d = dt.date(y, month, 1)
        return d + dt.timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))
    d = dt.date(y, month + 1, 1) - dt.timedelta(days=1)
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d):
    return d + dt.timedelta(days={5: -1, 6: 1}.get(d.weekday(), 0))


def market_days_off(y):
    """(stock market closed, NQ futures closed, stock market half days) for a year."""
    ny = dt.date(y, 1, 1)
    ny = None if ny.weekday() == 5 else _observed(ny)      # a Saturday New Year's Day gets no day off
    good_friday = _easter(y) - dt.timedelta(days=2)
    xmas, thanks = _observed(dt.date(y, 12, 25)), _nth(y, 11, 3, 4)
    closed = {ny, good_friday, xmas} - {None}
    stocks = closed | {_nth(y, 1, 0, 3), _nth(y, 2, 0, 3), _nth(y, 5, 0, -1), _observed(dt.date(y, 6, 19)),
                       _observed(dt.date(y, 7, 4)), _nth(y, 9, 0, 1), thanks}
    half = {thanks + dt.timedelta(days=1)} | {d for d in (dt.date(y, 7, 3), dt.date(y, 12, 24)) if d.weekday() < 4}
    return stocks, closed, half


_OFF = [market_days_off(y) for y in range(2024, 2071)]
MARKET_HOLIDAYS = {str(d) for off in _OFF for d in off[0]}
# Days NQ futures do NOT trade during the US day (CME equity day session closed).
# On every other stock holiday (Thanksgiving, MLK, Memorial Day...) NQ still trades a
# short session until about 1:00pm ET, so the bias still goes out.
FUTURES_CLOSED = {str(d) for off in _OFF for d in off[1]}
# Stock-market half days (close 1:00pm ET).
EARLY_CLOSE = {str(d) for off in _OFF for d in off[2]}


def is_holiday(day, calendar=None):
    # Only the official stock-market list: the economic calendar also flags bank
    # holidays like Veterans Day, when stocks still trade.
    return str(day) in MARKET_HOLIDAYS


def futures_closed(day):
    return str(day) in FUTURES_CLOSED


def session_note(day):
    """A line for the post on holiday and half-day sessions ('' on normal days)."""
    if is_holiday(day):
        return ("⚠️ **US stock market closed today.** NQ futures trade a short session until about "
                "1:00pm ET / 10:00am PT. Expect thin volume.")
    if str(day) in EARLY_CLOSE:
        return "⚠️ **Half day:** the market closes early at 1:00pm ET / 10:00am PT."
    return ""


def _at(now, hhmm):
    hh, mm = map(int, hhmm.split(":"))
    return now.replace(hour=hh, minute=mm, second=0, microsecond=0)


def posted_today(day, path=None):
    try:
        return open(path or MARKER_FILE).read().strip() == str(day)
    except OSError:
        return False


def mark_posted(day, path=None):
    with open(path or MARKER_FILE, "w") as f:
        f.write(str(day) + "\n")


def plan_run():
    """Returns (post_at, deadline) for today's run, or None to skip.
    GitHub wakes the bot several times each morning (from ~4:07am Pacific) because
    scheduled runs can start over an hour late (Dec 1 2026: 5:30 started at 6:37).
    The first one waits and posts at 6:15; later ones see the 'posted today' marker
    and exit. Wake-ups over 135 min early or after 6:30 exit too."""
    now = dt.datetime.now(POST_TZ)
    if os.environ.get("FORCE") == "1":
        return now, now + dt.timedelta(minutes=20)
    if now.weekday() >= 5:
        log("Weekend, nothing to post.")
        return None
    post_at, deadline = _at(now, POST_TIME), _at(now, LATEST_POST)
    if posted_today(now.date()):
        log("Already posted today, nothing to do.")
        return None
    if post_at - now > dt.timedelta(minutes=MAX_EARLY_MIN):
        log("Too early (this wake-up is for the other daylight-saving season), exiting.")
        return None
    if now > deadline:
        log(f"Started too late ({now:%H:%M}), past {LATEST_POST}. Skipping.")
        return None
    return post_at, deadline


def sleep_until(t):
    wait = (t - dt.datetime.now(t.tzinfo)).total_seconds()
    if wait > 0:
        log(f"Waiting {wait / 60:.1f} min until {t:%H:%M}.")
        time.sleep(wait)


# ── data ────────────────────────────────────────────────────────────────────
def quote(symbol):
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
           "?interval=5m&range=1d&includePrePost=true")
    d = json.loads(get(url))["chart"]["result"][0]
    meta = d["meta"]
    bars = close_bars(d)
    last = bars[-1][1] if bars else meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    note = ""
    if not bars and symbol.endswith("=F"):
        # Yahoo sometimes sends no bars for futures (Dec 31 2026): use its longer history instead.
        live_t = meta.get("regularMarketTime") or 0
        last, prev, live_t = futures_fallback(symbol, last, live_t, prev)
        if live_t and time.time() - live_t > STALE_SEC:
            note = dt.datetime.fromtimestamp(live_t, ET_TZ).strftime("%a")      # closed since then: say which day
    if not last or not prev:
        raise RuntimeError("no price")
    live, live_t = meta.get("regularMarketPrice"), meta.get("regularMarketTime") or 0
    if bars:
        now = time.time()
        last_bar_t = bars[-1][0]
        day = dt.datetime.fromtimestamp(last_bar_t, ET_TZ).strftime("%a")
        # Around holidays Yahoo's bars can stop updating while the live price keeps going.
        if live and live_t > last_bar_t + 1800:
            last, prev = live, bars[-1][1]           # live price, change since the last bar
            if now - last_bar_t > STALE_SEC:
                note = f"since {day}"
        elif now - last_bar_t > STALE_SEC:
            note = day                                 # nothing newer: this is that day's move
    return last, prev, note


def close_bars(d):
    """[(time, close)] from a Yahoo chart reply, [] when it has no bars."""
    closes = ((d.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    return [(t, c) for t, c in zip(d.get("timestamp") or [], closes) if c is not None]


def session_open(now):
    """Start of NQ's current (or latest) trading day: the last 6pm ET open."""
    t = now.replace(hour=18, minute=0, second=0, microsecond=0)
    if t > now:
        t -= dt.timedelta(days=1)
    while t.weekday() in (4, 5):          # no Friday or Saturday evening open
        t -= dt.timedelta(days=1)
    return t


def futures_fallback(symbol, live, live_t, prev):
    """(last, prev, time of last) for a future from the 5-day history; the live price wins when it is newer."""
    try:
        bars = []
        for span in ("interval=5m&range=5d", "interval=30m&range=10d"):   # the short bars can be missing for days
            d = json.loads(get(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
                               f"?{span}&includePrePost=true"))["chart"]["result"][0]
            bars = close_bars(d)
            if bars:
                break
        newest = max(live_t, bars[-1][0] if bars else 0) or time.time()   # the last day it traded, not a holiday
        start = session_open(dt.datetime.fromtimestamp(newest, ET_TZ)).timestamp()
        before = [c for t, c in bars if t < start]
        if before:
            prev = before[-1]
        if bars and (not live or bars[-1][0] > live_t):
            live_t, live = bars[-1]
    except Exception as e:
        log("longer history failed", symbol, e)
    return live, prev, live_t


TV_SYMBOLS = {"NQ=F": "CME_MINI:NQ1!", "ES=F": "CME_MINI:ES1!", "CL=F": "NYMEX:CL1!", "GC=F": "COMEX:GC1!"}


def tv_quote(symbol):
    """(last, prev) from TradingView's public scanner: the backup when Yahoo has no price."""
    body = json.dumps({"symbols": {"tickers": [TV_SYMBOLS[symbol]]}, "columns": ["close", "change"]}).encode()
    req = urllib.request.Request("https://scanner.tradingview.com/futures/scan", data=body,
                                 headers={"content-type": "application/json", **UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        last, chg = json.loads(r.read())["data"][0]["d"]
    return float(last), float(last) / (1 + float(chg) / 100)


STALE_SEC = 20 * 3600   # a normal morning's newest data is under ~17 hours old


def fetch_markets():
    out, lines = {}, []
    for sym, label, kind in MARKETS:
        try:
            try:
                last, prev, note = quote(sym)
            except Exception as e:
                if sym not in TV_SYMBOLS:
                    raise
                log("Yahoo quote failed, using TradingView:", sym, e)
                (last, prev), note = tv_quote(sym), ""
            chg = (last - prev) / prev * 100
            out[label] = {"last": round(last, 2), "prev": round(prev, 2), "chg_pct": round(chg, 2)}
            tag = f" {note}" if note else ""
            if note:
                out[label]["as_of"] = note
            if kind == "yield":
                lines.append(f"{label} {last:.2f}% ({(last - prev) * 100:+.0f}bp{tag})")
            elif kind == "lvl":
                lines.append(f"{label} {last:.1f} ({chg:+.1f}%{tag})")
            else:
                lines.append(f"{label} {chg:+.2f}%" + (f" ({note})" if note else ""))
        except Exception as e:
            log("quote failed", sym, e)
    movers = {}
    for sym in MEGACAPS:
        try:
            last, prev, note = quote(sym)
            movers[sym + (f" ({note})" if note else "")] = round((last - prev) / prev * 100, 2)
        except Exception as e:
            log("quote failed", sym, e)
    return out, movers, " · ".join(lines[:4])


def nq_levels():
    try:
        return _nq_levels()
    except Exception as e:
        log("levels failed", e)
        return {}


def _nq_levels():
    """Yesterday's RTH high/low/close, the overnight high/low and the average
    RTH range of the last 5 sessions (the best range predictor in the backtest)."""
    try:
        d = json.loads(get("https://query1.finance.yahoo.com/v8/finance/chart/NQ%3DF"
                           "?interval=30m&range=10d&includePrePost=true"))["chart"]["result"][0]
    except Exception as e:
        log("levels failed", e)
        return {}
    q = d["indicators"]["quote"][0]
    days, today = {}, dt.datetime.now(ET_TZ).date()
    on_hi = on_lo = None
    on_start = dt.datetime.combine(today - dt.timedelta(days=1), dt.time(18, 0), ET_TZ)
    if today.weekday() == 0:
        on_start = dt.datetime.combine(today - dt.timedelta(days=3), dt.time(18, 0), ET_TZ)
    for t, h, l, c in zip(d["timestamp"], q["high"], q["low"], q["close"]):
        if None in (h, l, c):
            continue
        ts = dt.datetime.fromtimestamp(t, ET_TZ)
        if dt.time(9, 30) <= ts.time() < dt.time(16, 0) and ts.date() < today:
            r = days.setdefault(ts.date(), {"hi": h, "lo": l, "cl": c})
            r["hi"], r["lo"], r["cl"] = max(r["hi"], h), min(r["lo"], l), c
        if ts >= on_start:
            on_hi = h if on_hi is None else max(on_hi, h)
            on_lo = l if on_lo is None else min(on_lo, l)
    keys = sorted(days)
    if not keys:
        return {}
    y = days[keys[-1]]
    last5 = [(days[k]["hi"] - days[k]["lo"]) / days[k]["cl"] * 100 for k in keys[-5:]]
    tv_start = None
    if on_hi is None:
        # Yahoo sometimes drops the overnight bars (e.g. after Thanksgiving): use TradingView's
        # current-session high/low instead. Its session starts at the last 6pm ET open.
        tv = tv_session()
        if tv:
            on_hi, on_lo, tv_start = tv
            log(f"overnight from TradingView: {on_hi} / {on_lo} (session since {tv_start:%a %H:%M} ET)")
    out = {"pdh": y["hi"], "pdl": y["lo"], "pdc": y["cl"], "onh": on_hi, "onl": on_lo,
           "avg5_range_pct": round(sum(last5) / len(last5), 2), "sessions_used": len(last5)}
    if on_hi is not None and tv_start and tv_start < on_start - dt.timedelta(hours=1):
        # The session began before last night (holiday merged in): show it, but name its start.
        out["on_since"] = tv_start.strftime("%a %-I%p").replace("PM", "pm").replace("AM", "am")
    # After a holiday the data can be missing the last session: then "yesterday" is really
    # an older day, so say which one instead of calling it yesterday.
    if keys[-1] != prev_session(today):
        out["y_day"] = keys[-1].strftime("%A")
    return out


def tv_session():
    """(high, low, session start) of NQ's current CME session from TradingView's public
    scanner, or None. Backup for when Yahoo is missing the overnight bars."""
    try:
        body = json.dumps({"symbols": {"tickers": ["CME_MINI:NQ1!"]},
                           "columns": ["high", "low", "time"]}).encode()
        req = urllib.request.Request("https://scanner.tradingview.com/futures/scan", data=body,
                                     headers={"content-type": "application/json", **UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            hi, lo, t = json.loads(r.read())["data"][0]["d"]
        if hi and lo and t and hi >= lo:
            return float(hi), float(lo), dt.datetime.fromtimestamp(t, ET_TZ)
    except Exception as e:
        log("TradingView session failed", e)
    return None


def prev_session(day):
    """The previous day NQ traded a day session (skips weekends and full futures closures)."""
    d = day - dt.timedelta(days=1)
    while d.weekday() >= 5 or futures_closed(d):
        d -= dt.timedelta(days=1)
    return d


def fetch_calendar(today_et):
    try:
        events = json.loads(get(CALENDAR_URL))
    except Exception as e:
        log("calendar failed", e)
        return None
    rows = []
    for ev in events:
        if ev.get("country") != "USD" or ev.get("impact") not in ("High", "Medium", "Holiday"):
            continue
        try:
            t = dt.datetime.fromisoformat(ev["date"])
        except Exception:
            continue
        if t.astimezone(ET_TZ).date() != today_et:
            continue
        rows.append({
            "time": t,
            "title": ev.get("title", ""),
            "impact": ev.get("impact", ""),
            "forecast": ev.get("forecast", ""),
            "previous": ev.get("previous", ""),
        })
    rows.sort(key=lambda r: r["time"])
    return rows


def fetch_headlines(hours=20, per_topic=12):
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    seen, items = set(), []
    for topic, url in FEEDS:
        try:
            root = ET.fromstring(get(url))
        except Exception as e:
            log("feed failed", url, e)
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            key = re.sub(r"\W+", "", title.lower())[:60]
            if not title or key in seen:
                continue
            pub = it.findtext("pubDate")
            try:
                when = parsedate_to_datetime(pub) if pub else None
            except Exception:
                when = None
            if when and when.tzinfo and when < cutoff:
                continue
            seen.add(key)
            desc = re.sub(r"<[^>]+>", "", it.findtext("description") or "").strip()
            if "news.google.com" in url:
                desc = ""  # Google News descriptions just repeat the title
            items.append({"topic": topic, "title": title, "summary": desc[:200],
                          "when": when.isoformat() if when else ""})
    items.sort(key=lambda x: x["when"], reverse=True)
    out, count = [], {}
    for h in items:  # keep a balanced mix of topics
        if count.get(h["topic"], 0) < per_topic:
            out.append(h)
            count[h["topic"]] = count.get(h["topic"], 0) + 1
    return out


def _cap(v):
    try:
        return float(re.sub(r"[^0-9.]", "", v or "") or 0)
    except ValueError:
        return 0.0


def fetch_earnings(today_et, min_cap=20e9):
    """Big companies reporting after yesterday's close or before today's open,
    plus big ones reporting after today's close."""
    prev = today_et - dt.timedelta(days=3 if today_et.weekday() == 0 else 1)
    out = {"reported_last_night": [], "before_open_today": [], "after_close_today": []}
    for day in (prev, today_et):
        try:
            d = json.loads(get(f"https://api.nasdaq.com/api/calendar/earnings?date={day}",
                               headers=NASDAQ_HDR))
            rows = (d.get("data") or {}).get("rows") or []
        except Exception as e:
            log("earnings failed", day, e)
            return None
        for r in rows:
            if _cap(r.get("marketCap")) < min_cap:
                continue
            item = f"{r.get('symbol')} ({r.get('name', '')[:30]}, cap {r.get('marketCap')})"
            t = r.get("time", "")
            if day == prev and "after" in t:
                out["reported_last_night"].append(item)
            elif day == today_et and "pre" in t:
                out["before_open_today"].append(item)
            elif day == today_et and "after" in t:
                out["after_close_today"].append(item)
    return out


def fetch_ipos(today_et):
    try:
        d = json.loads(get(f"https://api.nasdaq.com/api/ipo/calendar?date={today_et:%Y-%m}",
                           headers=NASDAQ_HDR))["data"]
    except Exception as e:
        log("ipo failed", e)
        return None
    out = []
    window = {today_et - dt.timedelta(days=i) for i in range(0, 4)} | {today_et + dt.timedelta(days=i) for i in range(1, 3)}
    def keep(rows, date_key, status):
        for r in rows or []:
            try:
                day = dt.datetime.strptime(r.get(date_key, ""), "%m/%d/%Y").date()
            except ValueError:
                continue
            if day in window:
                out.append(f"{status} {day:%b %-d}: {r.get('proposedTickerSymbol')} "
                           f"{r.get('companyName', '')[:35]} ({r.get('dollarValueOfSharesOffered', '')})")
    keep(((d.get("priced") or {}).get("rows")), "pricedDate", "priced")
    keep(((d.get("upcoming") or {}).get("upcomingTable") or {}).get("rows"), "expectedPriceDate", "expected")
    return out[:10]


# ── free news APIs (official, built for bots) ───────────────────────────────
def fh(path, **params):
    params["token"] = FINNHUB
    return json.loads(get("https://finnhub.io/api/v1/" + path + "?" + urllib.parse.urlencode(params)))


def finnhub_news(hours=20):
    if not FINNHUB:
        return []
    cutoff = time.time() - hours * 3600
    out = []
    for cat in ("general", "merger"):
        try:
            for n in fh("news", category=cat):
                if n.get("datetime", 0) >= cutoff and n.get("headline"):
                    out.append({"topic": "markets" if cat == "general" else "deals",
                                "title": n["headline"].strip(), "summary": (n.get("summary") or "")[:200],
                                "when": dt.datetime.fromtimestamp(n["datetime"], dt.timezone.utc).isoformat(),
                                "src": n.get("source", "")})
        except Exception as e:
            log("finnhub news failed", cat, e)
    return out


AV_TOPICS = {"financial_markets": "markets", "economy_monetary": "fed",
             "economy_macro": "economy", "technology": "tech", "earnings": "earnings"}


def alphavantage_news(hours=20):
    if not ALPHAV:
        return []
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y%m%dT%H%M")
    out = []
    simple = False   # free keys may refuse the extra options; then ask the plain way
    for i, (topic, label) in enumerate(AV_TOPICS.items()):
        if i:
            time.sleep(1.5)   # free keys allow about 1 request per second
        try:
            def ask(plain):
                q = {"function": "NEWS_SENTIMENT", "topics": topic, "apikey": ALPHAV}
                if not plain:
                    q.update({"time_from": since, "sort": "RELEVANCE", "limit": 50})
                return json.loads(get("https://www.alphavantage.co/query?" + urllib.parse.urlencode(q)))
            d = ask(simple)
            if not simple and "premium" in str(d.get("Information", "")).lower():
                simple = True
                time.sleep(1.5)
                d = ask(True)
            if "premium" in str(d.get("Information", "")).lower():
                log("alphavantage news not available on this free key, skipping it (Finnhub covers news).")
                break
            for n in (d.get("feed") or [])[:15]:
                if n.get("time_published", "") < since:
                    continue
                when = dt.datetime.strptime(n["time_published"], "%Y%m%dT%H%M%S").replace(tzinfo=dt.timezone.utc)
                out.append({"topic": label, "title": n["title"].strip(), "summary": (n.get("summary") or "")[:200],
                            "when": when.isoformat(), "src": n.get("source", ""),
                            "sentiment": n.get("overall_sentiment_label", "")})
            if "Information" in d or "Note" in d:
                log("alphavantage limit:", d.get("Information") or d.get("Note"))
        except Exception as e:
            log("alphavantage failed", topic, e)
    return out


def finnhub_earnings(today_et, min_rev=3e9):
    """Big reporters (quarterly revenue estimate >= $3B) around today's session."""
    if not FINNHUB:
        return None
    prev = today_et - dt.timedelta(days=3 if today_et.weekday() == 0 else 1)
    try:
        rows = fh("calendar/earnings", **{"from": str(prev), "to": str(today_et)}).get("earningsCalendar") or []
    except Exception as e:
        log("finnhub earnings failed", e)
        return None
    out = {"reported_last_night": [], "before_open_today": [], "after_close_today": []}
    for r in rows:
        if (r.get("revenueEstimate") or 0) < min_rev:
            continue
        item = f"{r.get('symbol')} (rev est ${r['revenueEstimate'] / 1e9:.1f}B)"
        day, hour = r.get("date"), r.get("hour")
        if day == str(prev) and hour == "amc":
            out["reported_last_night"].append(item)
        elif day == str(today_et) and hour == "bmo":
            out["before_open_today"].append(item)
        elif day == str(today_et) and hour == "amc":
            out["after_close_today"].append(item)
    return out


def finnhub_ipos(today_et):
    if not FINNHUB:
        return None
    try:
        rows = fh("calendar/ipo", **{"from": str(today_et - dt.timedelta(days=3)),
                                       "to": str(today_et + dt.timedelta(days=2))}).get("ipoCalendar") or []
    except Exception as e:
        log("finnhub ipo failed", e)
        return None
    rows.sort(key=lambda r: -(r.get("totalSharesValue") or 0))
    return [f"{r.get('status')} {r.get('date')}: {r.get('symbol')} {r.get('name', '')[:35]} "
            f"(${(r.get('totalSharesValue') or 0) / 1e6:.0f}M)" for r in rows[:8]]


def merge_news(*lists, per_topic=12):
    seen, items = set(), []
    for lst in lists:
        for h in lst:
            key = re.sub(r"\W+", "", h["title"].lower())[:60]
            if key and key not in seen:
                seen.add(key)
                items.append(h)
    items.sort(key=lambda x: x.get("when", ""), reverse=True)
    out, count = [], {}
    for h in items:
        if count.get(h["topic"], 0) < per_topic:
            out.append(h)
            count[h["topic"]] = count.get(h["topic"], 0) + 1
    return out


# ── odds from history ───────────────────────────────────────────────────────
# Measured on 221 NQ sessions (Jan 5 - Nov 18, 2026) from the price at 9:00am ET
# (6:00am PT). Each one held up in both halves of the year (Jan-Jun vs Jul-Nov).
GAP_FILL = [(0.25, 81), (0.5, 78), (1.0, 38), (1.5, 20), (999, 10)]   # |gap| % -> fill %
ON_BREAK = {"top": (74, 32), "middle": (62, 67), "bottom": (32, 77)}   # (ON-High %, ON-Low %)


def odds(levels, price):
    """Probabilities for today's session from where NQ sits at post time."""
    if not levels or not price:
        return {}
    out = {}
    pc, onh, onl = levels.get("pdc"), levels.get("onh"), levels.get("onl")
    ph, pl = levels.get("pdh"), levels.get("pdl")
    if pc:
        gap = (price - pc) / pc * 100
        out["gap_pct"] = round(gap, 2)
        out["gap_fill_pct"] = next(p for lim, p in GAP_FILL if abs(gap) < lim)
    # The overnight odds/calls only apply to a normal overnight (not one with a holiday merged in).
    if onh and onl and onh > onl and not levels.get("on_since"):
        pos = (price - onl) / (onh - onl)
        if 0 <= pos <= 1:   # the stats only cover prices inside the overnight range
            zone = "top" if pos > 0.67 else ("bottom" if pos < 0.33 else "middle")
            out["on_zone"] = zone
            out["on_high_break_pct"], out["on_low_break_pct"] = ON_BREAK[zone]
    if ph and pl:
        if price > ph:
            out["vs_yesterday"] = "above Y-High: closes above it 76%"
        elif price < pl:
            out["vs_yesterday"] = "below Y-Low: closes below it 70%"
        else:
            out["vs_yesterday"] = "inside yesterday's range: breaks Y-High 53%, Y-Low 40%"
    return out


def odds_not_in_calls(o, calls):
    """The odds the level calls don't already cover, so no number is shown twice
    (and the gap-fill odds never sit next to the gap call with a different number)."""
    kinds = {c["kind"] for c in calls or []}
    o = dict(o or {})
    if kinds & {"touch", "no_touch"}:
        o.pop("gap_fill_pct", None)
    if "above" in kinds:
        o.pop("on_high_break_pct", None)
    if "below" in kinds:
        o.pop("on_low_break_pct", None)
    if kinds & {"close_above", "close_below", "not_both"}:
        o.pop("vs_yesterday", None)
    return o


def odds_line(o, calls=None):
    o = odds_not_in_calls(o, calls)
    bits = []
    if "gap_fill_pct" in o:
        bits.append(f"Gap fill {o['gap_fill_pct']}% (gap {o['gap_pct']:+.2f}%)")
    if "on_high_break_pct" in o:
        bits.append(f"Break ON-High {o['on_high_break_pct']}%")
    if "on_low_break_pct" in o:
        bits.append(f"Break ON-Low {o['on_low_break_pct']}%")
    if "vs_yesterday" in o:
        v = o["vs_yesterday"]
        bits.append(v[0].upper() + v[1:])
    return "**More odds:** " + " · ".join(bits) if bits else ""


# ── high-probability level calls ────────────────────────────────────────────
# Each rule held 70%+ in BOTH halves of 2026 (Jan-Jun and Jul-Nov, 221 sessions).
# Graded on the regular session (9:30am-4:00pm ET) high, low and close.
def level_calls(levels, price):
    if not levels or not price:
        return []
    pc, ph, pl = levels.get("pdc"), levels.get("pdh"), levels.get("pdl")
    onh, onl = levels.get("onh"), levels.get("onl")
    f = lambda v: f"{v:,.2f}"
    yd = f"{levels['y_day']}'s" if levels.get("y_day") else "yesterday's"
    calls = []
    if pc:
        gap = abs(price - pc) / pc * 100
        if gap < 0.5:
            calls.append({"kind": "touch", "level": pc, "pct": 80,
                          "text": f"Comes back to {yd} close {f(pc)}"})
        elif gap >= 1:
            calls.append({"kind": "no_touch", "level": pc, "pct": 84,
                          "text": f"Does NOT come back to {yd} close {f(pc)}"})
    if onh and onl and onh > onl and not levels.get("on_since"):
        pos = (price - onl) / (onh - onl)
        if 0.67 < pos <= 1:
            calls.append({"kind": "above", "level": onh, "pct": 74,
                          "text": f"Breaks the overnight high {f(onh)}"})
        elif 0 <= pos < 0.33:
            calls.append({"kind": "below", "level": onl, "pct": 77,
                          "text": f"Breaks the overnight low {f(onl)}"})
    if ph and pl:
        if price > ph:
            calls.append({"kind": "close_above", "level": ph, "pct": 76,
                          "text": f"Closes above {yd} high {f(ph)}"})
        elif price < pl:
            calls.append({"kind": "close_below", "level": pl, "pct": 70,
                          "text": f"Closes below {yd} low {f(pl)}"})
        else:
            calls.append({"kind": "not_both", "level": ph, "level2": pl, "pct": 93,
                          "text": f"Won't break BOTH {yd} high {f(ph)} and low {f(pl)}"})
    return calls


def grade_call(c, op, hi, lo, cl):
    k, L = c["kind"], c["level"]
    return {"touch": lo <= L <= hi, "no_touch": not (lo <= L <= hi), "above": hi > L, "below": lo < L,
            "close_above": cl > L, "close_below": cl < L,
            "not_both": not (hi > L and lo < c.get("level2", L))}[k]


def calls_section(calls):
    if not calls:
        return ""
    return "🎯 **Today's calls**\n" + "\n".join(f"• {c['text']}: **{c['pct']}%**" for c in calls)


# ── day type ────────────────────────────────────────────────────────────────
# Backtest (222 days): the last 5 sessions' average range predicted today's range
# best (days after the calmest third averaged 1.15%, the busiest third 1.82%).
# The VIX was weaker, so it is only a fallback.
BIG_EVENT = r"CPI|Non-Farm|NFP|FOMC|Federal Funds|PCE|PPI|Retail Sales|GDP|Powell|Chair"


def day_type(markets, calendar, levels, day=None):
    why = []
    # Short sessions (holiday / half day: 9:30am-1pm ET) are ~3.5 of the normal 6.5 hours.
    short = day is not None and (is_holiday(day) or str(day) in EARLY_CLOSE)
    rng = levels.get("avg5_range_pct")
    if rng:
        why.append(f"last 5 days avg {rng:.1f}%")
    else:
        vix = (markets.get("VIX") or {}).get("last")
        if not vix:
            return ""   # no data to judge the day's size, so don't guess
        rng = 1.25 * (1.3 if vix > 20 else (0.9 if vix < 16 else 1.0))
        why.append(f"VIX {vix:.1f}")
    big = [r["title"] for r in (calendar or []) if r["impact"] == "High" and re.search(BIG_EVENT, r["title"], re.I)]
    if big:
        rng *= 1.1
        why.append(big[0])
    if short:
        rng *= (3.5 / 6.5) ** 0.5   # price range grows with roughly the square root of time
        why.append("short session")
    rng = round(rng, 1)
    px = (markets.get("NQ") or {}).get("last") or levels.get("pdc")
    pts = f" (~{rng / 100 * px:,.0f} pts)" if px else ""
    label = "🌪️ Wild day likely" if rng >= 1.6 else ("😴 Quieter day likely" if rng <= 1.25 else "Normal day")
    return f"**{label}**: expected range ~{rng:.1f}%{pts}" + (f"  ·  {', '.join(why)}" if why else "")


def levels_line(lv):
    if not lv:
        return ""
    f = lambda v: f"{v:,.2f}"
    y = f"{lv['y_day'][:3]}-" if lv.get("y_day") else "Y-"
    parts = [f"{y}{name} {f(lv[k])}" for k, name in (("pdh", "High"), ("pdl", "Low"), ("pdc", "Close")) if lv.get(k)]
    on = [f"ON-{name} {f(lv[k])}" for k, name in (("onh", "High"), ("onl", "Low")) if lv.get(k)]
    if on and lv.get("on_since"):
        on[-1] += f" (since {lv['on_since']} ET)"
    parts += on
    return "**Levels:** " + " · ".join(parts) if parts else ""


# ── Claude ──────────────────────────────────────────────────────────────────
PROMPT = """You are a pre-market analyst writing a short morning note for two NQ (Nasdaq-100 futures) day traders.
Today is {date}. The note posts at {post_time} Pacific, before the 9:30am ET open.

Weigh the data below and decide today's directional bias for NQ (from the 9:30 ET open to the close): BULLISH, BEARISH or NEUTRAL.

What a backtest of 219 trading days (Jan-Nov 2026) showed, use it:
- The overnight NQ move, the VIX change and the 10Y yield change, alone or all together, predicted the open-to-close direction only ~50% of the time. Do NOT call a direction just because NQ is up or down overnight.
- Overnight moves of 0.25%-0.5% reversed during the day 67% of the time (gap fade). Moves over 1% continued only 56% of the time.
- So the edge has to come from the NEWS: a clear catalyst that has not been fully priced in yet (a megacap earnings shock, a policy surprise, a major event still ahead). With no such catalyst, say NEUTRAL or keep confidence Low. Use High only when the news gives a strong, clear reason.
- 93 replayed mornings (Jul 7 - Nov 18, 2026) went 29/53 (55%) on called days: no proven edge overall. Medium-confidence calls went 19/31 (61%); Low-confidence calls went 10/22 (45%), worse than a coin flip, so a Low call is shown to the traders as "no call". Days where the news looked clear still often reversed after the open (war/peace headlines, AI sell-offs, single hot data prints). Treat the bias as a lean, not a forecast.
- The measured odds below were accurate on those same days (e.g. said 38% gap fill -> happened 38%; said 77% ON-Low break -> 75%). They are the most reliable part of the note, so build the game plan around them.
- One stock or one data print that already moved futures a lot = lower confidence or NEUTRAL. Several independent catalysts pointing the same way is the only case for Medium. Reserve High for truly exceptional, not-yet-priced news.
- Being NEUTRAL is fine. A wrong call costs more than no call.

How to weigh it:
- Overnight NQ/ES move and where megacaps (NVDA, AAPL, MSFT, AMZN, META, GOOGL, AVGO, TSLA) trade pre-market. Big megacap earnings or news matter most for NQ.
- Rates: 10Y yield rising is a headwind for tech, falling is a tailwind. A strong dollar is a mild headwind.
- VIX up sharply = risk-off; falling = risk-on.
- Scheduled data (CPI, PPI, jobs, FOMC, Fed speakers): if a high-impact release is still ahead, lower your confidence and say to wait for it.
- Earnings: big reports after last night's close or before today's open (especially megacaps/semis) can move all of NQ. Note big reports due after today's close too.
- The news of the world right now: politics (White House, tariffs, trade deals, Congress, shutdowns, elections), geopolitics (wars, China, Russia, Middle East, sanctions), Fed speakers, AI/semis, big IPOs, scandals or drama around major companies or leaders. Decide which stories actually matter to markets today and which are noise.
Be honest. If the signals conflict, say NEUTRAL. Never invent numbers or events that are not in the data{search_note}.

Writing rules: this note goes to traders. NEVER mention backtests, testing, replays, track records, "historical", "measured", "221 sessions/days", "in 2026", hit rates or how any number was worked out. State odds plainly, e.g. "breaks the overnight low 77%". Do not repeat the level calls list; it is shown above your note.

Reply in EXACTLY this format, plain text with Discord markdown, max 1400 characters, no preamble:
BIAS: <BULLISH|BEARISH|NEUTRAL>
CONFIDENCE: <Low|Medium|High>
**Top stories moving markets**
<3 to 5 lines, most important first, each like: 🟢 <story in under 15 words>: <why it matters for NQ, a few words>  (🟢 helps NQ, 🔴 hurts NQ, ⚪ mixed or watch)>
**Earnings & IPOs**
• <who reported / reports today that matters and how they reacted, or "Nothing major">
**Why the bias**
• <reason 1, short>
• <reason 2, short>
**What would flip it**
• <one line>
**Game plan**
• <one or two practical lines that use the real levels AND the odds below, e.g. "small gap, fills 78%: expect a test of Y-Close 27,190 early; bullish while above ON-Low 27,169">

DATA
Markets (last vs prior close): {markets}
Megacaps pre-market % change: {movers}
NQ levels (Y = yesterday's regular session, ON = overnight): {levels}
Measured odds for today from 221 past sessions (facts, not guesses; use them in the game plan): {odds}
Today's high-probability level calls (each hit 70%+ in 2026; the game plan must be consistent with them): {calls}
US economic calendar today (Eastern time): {calendar}
Earnings (market cap over $20B): {earnings}
IPOs (recent / upcoming): {ipos}
Headlines by topic, newest first ([topic] title (source, news-API sentiment if given)): {headlines}
"""


def ask_claude(payload, use_search=True):
    use_search = use_search and not NO_SEARCH
    key = os.environ["ANTHROPIC_API_KEY"]
    body = {
        "model": MODEL,
        "max_tokens": 2500,
        "messages": [{"role": "user", "content": payload}],
    }
    if use_search:
        body["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 6}]
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(body).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
    )
    try:
        left = ai_seconds_left()
        if left < 15:
            raise RuntimeError("out of time before the 6:20 cutoff")
        with urllib.request.urlopen(req, timeout=min(180, max(15, left))) as r:
            res = json.loads(r.read())
    except urllib.error.HTTPError as e:
        err = e.read().decode(errors="ignore")
        if use_search:
            log("Claude call with web search failed, retrying without:", e.code, err[:300])
            return ask_claude(payload.replace(SEARCH_NOTE, ""), use_search=False)
        raise RuntimeError(f"Claude API error {e.code}: {err[:500]}")
    text = "".join(b.get("text", "") for b in res.get("content", []) if b.get("type") == "text")
    # the final note is the part that starts at "BIAS:"
    i = text.find("BIAS:")
    return text[i:].strip() if i >= 0 else text.strip()


_DEADLINE = None   # set by main(): the AI must give up in time for a 6:30 post
_POST_AT = None    # set by main(): a second AI read is skipped if it would delay the 6:15 post


def ai_seconds_left():
    """Seconds the AI may still use (keeps 2 minutes to post the backup by 6:20)."""
    if _DEADLINE is None:
        return 10 ** 6
    return (_DEADLINE - dt.datetime.now(_DEADLINE.tzinfo)).total_seconds() - 120


def post_json(url, body, headers, timeout=180):
    left = ai_seconds_left()
    if left < 15:
        raise RuntimeError("out of time before the 6:20 cutoff")
    timeout = min(timeout, max(15, left))
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", **UA, **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


_SEARCH_REFUSED = False


def ask_gemini(payload, use_search=True):
    """Tries each Gemini model in turn. Google Search grounding is dropped if the
    free tier refuses it (429); busy errors (429/500/503) are retried with a pause
    before moving to the next model."""
    global _SEARCH_REFUSED
    search = use_search and not NO_SEARCH and not _SEARCH_REFUSED
    last = None
    busy = 0
    for model in GEMINI_MODELS:
        if busy >= 2 and os.environ.get("GROQ_API_KEY"):
            # Google is overloaded: hand over to the backup now instead of waiting minutes.
            log("Gemini overloaded, handing over to the backup AI.")
            break
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(3):
            text = payload if search else payload.replace(SEARCH_NOTE, "")
            body = {"contents": [{"role": "user", "parts": [{"text": text}]}],
                    "generationConfig": {"maxOutputTokens": 3000, "temperature": 0.7}}
            if search:
                body["tools"] = [{"google_search": {}}]
            try:
                res = post_json(url, body, {"x-goog-api-key": os.environ["GEMINI_API_KEY"]},
                                timeout=90 if os.environ.get("GROQ_API_KEY") else 180)
                parts = ((res.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                out = "".join(p.get("text", "") for p in parts)
                if out.strip():
                    log(f"Gemini answered ({model}{', with Google Search' if search else ''}).")
                    return out
                last = f"{model}: empty reply"
            except urllib.error.HTTPError as e:
                err = e.read().decode(errors="ignore")
                last = f"{model} {e.code}: {err[:200]}"
                if e.code == 404:
                    log(f"Gemini model {model} not found, trying the next one.")
                    break
                if e.code == 429 and search:
                    log(f"Google Search not allowed on this key/model ({model}), continuing without it.")
                    search = False
                    _SEARCH_REFUSED = True
                    continue
                if e.code in (500, 503) and os.environ.get("GROQ_API_KEY"):
                    busy += 1
                    log(f"Gemini {model} busy ({e.code}), trying the next model.")
                    break
                if e.code in (429, 500, 503):
                    if attempt < 2 and ai_seconds_left() > 15 * (attempt + 1) + 30:
                        log(f"Gemini {model} busy ({e.code}), retrying in {15 * (attempt + 1)}s.")
                        time.sleep(15 * (attempt + 1))
                        continue
                    log(f"Gemini {model} still busy, trying the next model.")
                    break
                if search:
                    search = False
                    continue
                break
            except Exception as e:
                last = f"{model}: {e}"
                busy += 1          # timeouts count as busy too
                break
    raise RuntimeError(f"Gemini error {last}")


def ask_groq(payload):
    try:
        return _ask_groq(payload)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Groq HTTP {e.code}: {e.read().decode(errors='ignore')[:200]}")


def _ask_groq(payload):
    res = post_json("https://api.groq.com/openai/v1/chat/completions",
                    {"model": GROQ_MODEL, "temperature": 0.7, "max_tokens": 3000,
                     "messages": [{"role": "user", "content": payload.replace(SEARCH_NOTE, "")}]},
                    {"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"})
    return res["choices"][0]["message"]["content"]


def minutes_to_post():
    return (_POST_AT - dt.datetime.now(_POST_AT.tzinfo)).total_seconds() / 60 if _POST_AT else 0


def ask_gemini_first(payload):
    """Gemini is often busy for a minute or two around 6am. While the post is still more than
    7 minutes away, try it again before settling for the backup AI."""
    for rnd in range(4):
        try:
            return ask_gemini(payload)
        except Exception as e:
            if rnd == 3 or not os.environ.get("GROQ_API_KEY") or minutes_to_post() < 7:
                raise
            log(f"Gemini busy, trying it again in 60s ({minutes_to_post():.0f} min to the post):", str(e)[:120])
            time.sleep(60)


def ask_ai(payload, patient=False):
    """Try each brain that is set up, in order: Claude (paid), Gemini (free), Groq (free)."""
    brains = []
    if os.environ.get("ANTHROPIC_API_KEY"):
        brains.append(("Claude", ask_claude))
    if os.environ.get("GEMINI_API_KEY"):
        brains.append(("Gemini", ask_gemini_first if patient else ask_gemini))
    if os.environ.get("GROQ_API_KEY"):
        brains.append(("Groq", ask_groq))
    if not brains:
        raise RuntimeError("No AI key set (add GEMINI_API_KEY)")
    last = None
    for name, fn in brains:
        try:
            text = fn(payload)
            i = text.find("BIAS:")
            if i < 0:
                raise RuntimeError("reply had no BIAS line")
            log(f"Bias written by {name}.")
            return text[i:].strip()
        except Exception as e:
            log(f"{name} failed:", e)
            last = e
    raise RuntimeError(f"all AI options failed: {last}")


def parse_bias(note):
    m = re.search(r"BIAS:\s*(BULLISH|BEARISH|NEUTRAL)", note, re.I)
    c = re.search(r"CONFIDENCE:\s*(Low|Medium|High)", note, re.I)
    return (m.group(1).upper() if m else "NEUTRAL"), (c.group(1).capitalize() if c else "Low")


CONF_RANK = {"Low": 0, "Medium": 1, "High": 2}


def ask_ai_patiently(payload):
    """Free AI is sometimes overloaded for a few minutes. Keep trying (every 45s)
    until there are only ~2 minutes left before the latest post time."""
    rnd = 0
    while True:
        try:
            return ask_ai(payload, patient=rnd == 0)
        except Exception as e:
            rnd += 1
            left = ai_seconds_left()
            if left < 75:
                raise
            wait = min(45, left - 60)
            log(f"All AI busy (round {rnd}), trying again in {wait:.0f}s. {left / 60:.1f} min left.")
            time.sleep(wait)


def consensus(payload, deadline):
    """Two independent reads. A direction is only called when both agree;
    the lower of the two confidence levels is used."""
    first = ask_ai_patiently(payload)
    now = dt.datetime.now(deadline.tzinfo)
    if now > deadline - dt.timedelta(minutes=4) or (_POST_AT and now > _POST_AT - dt.timedelta(minutes=2)):
        log("Short on time, using a single read.")
        return first
    try:
        second = ask_ai(payload)
    except Exception as e:
        log("second read failed, using the first:", e)
        return first
    (b1, c1), (b2, c2) = parse_bias(first), parse_bias(second)
    log(f"read 1: {b1} {c1} | read 2: {b2} {c2}")
    body = re.sub(r"^CONFIDENCE:.*$", "", re.sub(r"^BIAS:.*$", "", first, flags=re.M | re.I), flags=re.M | re.I).strip()
    if b1 == b2:
        conf = c1 if CONF_RANK[c1] <= CONF_RANK[c2] else c2
        return f"BIAS: {b1}\nCONFIDENCE: {conf}\n{body}"
    return (f"BIAS: NEUTRAL\nCONFIDENCE: Low\n⚖️ *Two independent reads disagreed ({b1.title()} vs "
            f"{b2.title()}), so no call today. The news below is mixed.*\n{body}")


SEARCH_NOTE = (". Before writing, run quick web searches for anything big the headlines below may miss "
               "or that needs checking: e.g. 'stock futures this morning', 'stocks moving premarket today', "
               "and any breaking political or world story in the headlines. Only use what you find, "
               "and prefer news from the last 24 hours")


# ── Discord ─────────────────────────────────────────────────────────────────
COLORS = {"BULLISH": 0x00C878, "BEARISH": 0xF23645, "NEUTRAL": 0x9598A1}
ICONS = {"BULLISH": "🟢", "BEARISH": "🔴", "NEUTRAL": "⚪"}
LABELS = {"BULLISH": "BULLISH", "BEARISH": "BEARISH", "NEUTRAL": "NO CALL"}


def track_record():
    rows = load_scores()
    if len("".join(r.get("call_results", "") for r in rows)) < 5:
        return "Track record: building"
    return f"Calls {call_rate(rows)} · lean {lean_rate(rows)}"


def hold_low_conviction(note):
    """Backtest: Low-confidence calls were right only 45% of the time, so they are
    shown (and scored) as no call, with the lean kept as information."""
    bias, conf = parse_bias(note)
    if bias == "NEUTRAL" or conf != "Low":
        return note
    body = "\n".join(l for l in note.splitlines() if not re.search(r"\b(BIAS|CONFIDENCE):", l, re.I)).strip()
    return (f"BIAS: NEUTRAL\nCONFIDENCE: Low\nLEAN: {bias}\n*No call today, but the lean is {bias.lower()} "
            f"(low conviction). Trade the levels and odds.*\n{body}")


def parse_lean(note):
    """The direction the bot leans: the call itself on Medium+ days, the
    low-conviction lean on no-call days, or '' when it has no lean at all."""
    bias, _ = parse_bias(note)
    if bias != "NEUTRAL":
        return bias
    m = re.search(r"LEAN:\s*(BULLISH|BEARISH)", note, re.I)
    return m.group(1).upper() if m else ""


DOTS = "🟢🔴⚪"


def tidy(body):
    """One dot per story line. The backup AI sometimes writes "🟢 Nvidia falls: 🔴 drags tech":
    the later dot is the one it means, so that one is kept."""
    out = []
    for line in body.splitlines():
        s = line.strip()
        if s[:1] in DOTS and s and any(ch in DOTS for ch in s[1:]):
            dot = [ch for ch in s if ch in DOTS][-1]
            line = f"{dot} " + re.sub(r"\s{2,}", " ", re.sub(f"[{DOTS}]\ufe0f?", "", s)).strip()
        out.append(line)
    return "\n".join(out)


def fit(head, body, tail, limit=4000):
    """Discord cuts long posts: shorten the story part so the events at the end always show."""
    room = limit - len(head) - len(tail)
    if len(body) > room:
        body = body[:max(0, room - 2)].rsplit("\n", 1)[0].rstrip() + "\n…"
    return (head + body + tail)[:limit]


def build_embed(note, numbers_line, calendar, now_pt, daytype="", levels="", oddsl="", callsl=""):
    m = re.search(r"BIAS:\s*(BULLISH|BEARISH|NEUTRAL)", note, re.I)
    bias = m.group(1).upper() if m else "NEUTRAL"
    c = re.search(r"CONFIDENCE:\s*(\w+)", note, re.I)
    conf = c.group(1).capitalize() if c else "?"
    body = "\n".join(l for l in note.splitlines()
                     if not re.search(r"\b(BIAS|CONFIDENCE|LEAN):", l, re.I)).strip()
    lean = parse_lean(note)

    if calendar is None:
        cal_txt = "Calendar unavailable today, check before trading."
    elif not calendar:
        cal_txt = "No major US data today."
    else:
        rows = []
        for r in calendar:
            pt = r["time"].astimezone(POST_TZ).strftime("%-I:%M%p").lower()
            et = r["time"].astimezone(ET_TZ).strftime("%-I:%M%p").lower()
            dot = "🔴" if r["impact"] == "High" else ("🟠" if r["impact"] == "Medium" else "🏦")
            extra = f" (fcst {r['forecast']})" if r["forecast"] else ""
            rows.append(f"{dot} {pt} PT / {et} ET  {r['title']}{extra}")
        cal_txt = "\n".join(rows[:10])

    # "News bias" = the overall direction from the news read; the level calls above stand on their own.
    if bias != "NEUTRAL":
        head = f"**News bias: {ICONS[bias]} {LABELS[bias]}**  ·  Confidence: {conf}"
    elif lean:
        head = f"**News bias: {ICONS['NEUTRAL']} NO CALL**  ·  leaning {ICONS[lean]} {lean.lower()}"
    else:
        head = f"**News bias: {ICONS['NEUTRAL']} NO CALL**"
    top = "\n".join(x for x in (head, daytype, numbers_line, levels, oddsl) if x)
    desc = fit((f"{callsl}\n\n" if callsl else "") + f"{top}\n\n", tidy(body), f"\n\n**Today's events**\n{cal_txt}")
    return {
        "title": f"NQ News Bias: {now_pt.strftime('%a %b %-d')}",
        "description": desc,
        "color": COLORS[bias],
        "footer": {"text": f"G7 News Bias · {track_record()} · not financial advice"},
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
    }


def post_discord(embed, ping=False):
    """ping=True adds @everyone (used for the 6am morning post only)."""
    payload = {"username": "G7 News Bias", "avatar_url": "https://gseventrades.com/icon-512.png", "embeds": [embed]}
    if ping:
        payload["content"] = "@everyone"
        payload["allowed_mentions"] = {"parse": ["everyone"]}
    else:
        payload["allowed_mentions"] = {"parse": []}
    if os.environ.get("DRY_RUN") == "1":
        print(("@everyone\n" if ping else "") + json.dumps(embed, indent=2, ensure_ascii=False))
        print("\n----- as it would read -----\n" + embed["title"] + "\n" + embed["description"])
        return
    req = urllib.request.Request(
        os.environ["DISCORD_WEBHOOK_URL"],
        data=json.dumps(payload).encode(),
        headers={"content-type": "application/json", **UA},
    )
    for i in range(4):
        try:
            urllib.request.urlopen(req, timeout=30).read()
            break
        except urllib.error.HTTPError as e:      # Discord refused it, so nothing was posted: safe to retry
            if i == 3 or e.code not in (429, 500, 502, 503, 504):
                raise
            log(f"Discord busy ({e.code}), trying again.")
            time.sleep(5 * (i + 1))
    log("Posted to Discord.")


# ── scorecard ───────────────────────────────────────────────────────────────
SCORE_FIELDS = ["date", "bias", "conf", "open", "close", "result", "calls", "call_results",
                "lean", "lean_result"]


def load_scores():
    if not os.path.exists(SCORE_FILE):
        return []
    import csv
    with open(SCORE_FILE, newline="") as f:
        return [{k: (r.get(k) or "") for k in SCORE_FIELDS} for r in csv.DictReader(f)]


def write_scores(rows):
    import csv
    with open(SCORE_FILE, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=SCORE_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in SCORE_FIELDS})


def save_call(today_et, note, calls=None):
    bias, conf = parse_bias(note)
    rows = [r for r in load_scores() if r["date"] != str(today_et)]
    rows.append({"date": str(today_et), "bias": bias, "conf": conf, "open": "", "close": "", "result": "",
                 "calls": json.dumps(calls or []), "call_results": "", "lean": parse_lean(note), "lean_result": ""})
    write_scores(rows)


def session_ohlc(day=None):
    """NQ's regular-session open, high, low, close (9:30am-4:00pm ET) on a day, from Yahoo.
    Asks for several days: after 6pm ET Yahoo's "1 day" is already the next session
    (that is why Dec 30 and 31 2026 were never graded). The longer history is the backup."""
    day = day or dt.datetime.now(ET_TZ).date()
    for interval, rng in (("5m", "5d"), ("30m", "1mo")):
        try:
            d = json.loads(get("https://query1.finance.yahoo.com/v8/finance/chart/NQ%3DF"
                               f"?interval={interval}&range={rng}&includePrePost=true"))["chart"]["result"][0]
            q = d["indicators"]["quote"][0]
            op = hi = lo = cl = None
            for t, o, h, l, c in zip(d.get("timestamp") or [], q.get("open") or [], q.get("high") or [],
                                     q.get("low") or [], q.get("close") or []):
                ts = dt.datetime.fromtimestamp(t, ET_TZ)
                if ts.date() != day or not ("0930" <= ts.strftime("%H%M") < "1600") or None in (o, h, l, c):
                    continue
                if op is None:
                    op = o
                hi = h if hi is None else max(hi, h)
                lo = l if lo is None else min(lo, l)
                cl = c
            if op:
                return op, hi, lo, cl
        except Exception as e:
            log("yahoo session failed", interval, e)
    return None, None, None, None


def grade_row(row, op, hi, lo, cl):
    """Fill in one day's results; returns its calls."""
    up = cl > op
    row["open"], row["close"] = f"{op:.2f}", f"{cl:.2f}"
    row["result"] = "skip" if row["bias"] == "NEUTRAL" else ("win" if up == (row["bias"] == "BULLISH") else "loss")
    if row.get("lean"):
        row["lean_result"] = "win" if up == (row["lean"] == "BULLISH") else "loss"
    calls = json.loads(row["calls"] or "[]")
    row["call_results"] = "".join("1" if grade_call(c, op, hi, lo, cl) else "0" for c in calls)
    return calls


def catch_up(rows, today):
    """Grade earlier days whose results run never happened, so the record stays complete."""
    done = []
    for r in rows:
        day = dt.date.fromisoformat(r["date"])
        if r.get("result") or not dt.timedelta(0) < today - day <= dt.timedelta(days=21) or futures_closed(day):
            continue
        op, hi, lo, cl = session_ohlc(day)
        if op:
            grade_row(r, op, hi, lo, cl)
            done.append(r)
            log(f"Caught up on {day}: calls {r['call_results'] or '-'}, lean {r.get('lean_result') or '-'}")
    return done


def score_today():
    """Returns True when today is finished (posted, or nothing to post), False to try again later."""
    day = dt.datetime.now(ET_TZ).date()
    if day.weekday() >= 5:
        return True
    today = str(day)
    if futures_closed(today):
        log("NQ futures closed today, nothing to score.")
        return True
    rows = load_scores()
    late = catch_up(rows, day)
    row = next((r for r in rows if r["date"] == today), None)
    if late:
        write_scores(rows)
    if not row:
        log("No call saved today.")
        return True
    op, hi, lo, cl = session_ohlc(day)
    if not op:
        log("Could not get today's session prices. A later wake-up tries again.")
        return False
    calls = grade_row(row, op, hi, lo, cl)
    write_scores(rows)
    log(f"Scored {today}: lean {row.get('lean') or 'none'} -> {row.get('lean_result') or '-'}; "
        f"level calls {row['call_results'].count('1')}/{len(calls)}")
    post_results(row, calls, op, hi, lo, cl, rows, late)
    return True


def call_rate(rows):
    res = "".join(r.get("call_results", "") for r in rows)
    if not res:
        return "no calls yet"
    return f"{res.count('1')}/{len(res)} ({res.count('1') / len(res) * 100:.0f}%)"


def lean_rate(rows):
    done = [r for r in rows if r.get("lean_result") in ("win", "loss")]
    if not done:
        return "no leans yet"
    w = sum(r["lean_result"] == "win" for r in done)
    return f"{w}/{len(done)} ({w / len(done) * 100:.0f}%)"


def post_results(row, calls, op, hi, lo, cl, rows, late=()):
    """After the close: how today's calls and lean did, plus running totals.
    On Fridays it also shows the week."""
    f = lambda v: f"{v:,.2f}"
    move = (cl - op) / op * 100
    res = row["call_results"]
    lines = [f"NQ today: open {f(op)} → close {f(cl)} (**{move:+.2f}%**) · high {f(hi)} · low {f(lo)}", ""]
    if calls:
        lines.append(f"🎯 **Calls: {res.count('1')}/{len(res)} hit**")
        lines += [f"{'✅' if ok == '1' else '❌'} {c['text']}" for c, ok in zip(calls, res)]
        lines.append("")
    lean = row.get("lean")
    if lean:
        tag = (f"{ICONS[row['bias']]} {row['bias'].title()} ({row['conf']})" if row["bias"] != "NEUTRAL"
               else f"{ICONS['NEUTRAL']} No call, leaning {ICONS[lean]} {lean.lower()}")
        verdict = "✅ right" if row["lean_result"] == "win" else "❌ wrong"
        lines.append(f"**News lean:** {tag} → {verdict}")
    else:
        lines.append(f"**News lean:** {ICONS['NEUTRAL']} No call, no lean")
    now = dt.datetime.now(ET_TZ).date()
    week = [r for r in rows if r["date"] >= str(now - dt.timedelta(days=now.weekday()))]
    lines += ["", f"**This week:** 🎯 calls {call_rate(week)} · lean {lean_rate(week)}",
              f"**All time:** 🎯 calls {call_rate(rows)} · lean {lean_rate(rows)}"]
    if late:
        lines += ["", "*Also graded now (missed earlier):* " + " · ".join(
            f"{dt.date.fromisoformat(r['date']):%a %b %-d} {r['call_results'].count('1')}/{len(r['call_results'])}"
            + (f" lean {'✅' if r['lean_result'] == 'win' else '❌'}" if r.get("lean_result") else "") for r in late)]
    if now.weekday() == 4:
        lines += ["", "**Week recap**"]
        for r in week:
            cr = r.get("call_results", "")
            lr = {"win": "✅", "loss": "❌"}.get(r.get("lean_result", ""), "—")
            lines.append(f"{dt.date.fromisoformat(r['date']):%a %b %-d}: 🎯 {cr.count('1')}/{len(cr)} · lean {lr}")
    good = (res.count("1") * 2 >= len(res)) if res else True
    post_discord({"title": f"📊 Results: {now:%a %b %-d}", "description": "\n".join(lines)[:4000],
                  "color": 0x00C878 if good else 0xF23645,
                  "footer": {"text": "G7 News Bias · graded on the 9:30am-4:00pm ET session · not financial advice"}})


def post_scorecard(rows):
    """Kept for manual use: totals only."""
    post_discord({"title": "📊 G7 News Bias: scorecard",
                  "description": f"🎯 Calls: {call_rate(rows)}\nNews lean: {lean_rate(rows)}",
                  "color": 0x2962FF, "footer": {"text": "G7 News Bias"}})


def backup_note(headlines, earnings, when="this morning"):
    """Used only when every AI is down: no lean, but the top headlines and earnings still go out."""
    top = [h for h in headlines if h.get("topic") in ("markets", "economy", "fed", "tech", "politics", "world")][:6] \
        or headlines[:6]
    lines = ["BIAS: NEUTRAL", "CONFIDENCE: Low", f"*No call {'today' if when == 'this morning' else 'tonight'}: the news "
             f"read was unavailable {when}. Trade the levels.*", "", "**Top headlines**"]
    lines += [f"• {h['title'][:140]}" for h in top] or ["• Headlines unavailable."]
    if isinstance(earnings, dict):
        bits = [f"{k.replace('_', ' ')}: {', '.join(v[:6])}" for k, v in earnings.items() if v]
        if bits:
            lines += ["", "**Earnings**"] + [f"• {b}" for b in bits]
    return "\n".join(lines)


def plan_score():
    """Wake-ups come early (GitHub runs late in the afternoon); wait until 2:15pm PT."""
    now = dt.datetime.now(POST_TZ)
    if os.environ.get("FORCE") == "1":
        return now
    if now.weekday() >= 5:
        return None
    if posted_today(now.date(), SCORE_MARKER):
        log("Results already posted today, nothing to do.")
        return None
    at = _at(now, SCORE_TIME)
    if at - now > dt.timedelta(minutes=SCORE_MAX_EARLY_MIN):
        log("Too early (this wake-up is for the other daylight-saving season), exiting.")
        return None
    if now > _at(now, "17:00"):
        log("Too late for today's results, skipping.")
        return None
    return at


def main():
    if os.environ.get("MODE") == "score":
        at = plan_score()
        if not at:
            return
        sleep_until(at)
        if score_today() and os.environ.get("FORCE") != "1":
            mark_posted(dt.datetime.now(POST_TZ).date(), SCORE_MARKER)
        return
    plan = plan_run()
    if not plan:
        return
    post_at, deadline = plan
    global _DEADLINE, _POST_AT
    _DEADLINE, _POST_AT = deadline, post_at
    sleep_until(post_at - dt.timedelta(minutes=WORK_LEAD_MIN))
    now_pt = dt.datetime.now(POST_TZ)
    today_et = dt.datetime.now(ET_TZ).date()
    markets, movers, numbers_line = fetch_markets()
    calendar = fetch_calendar(today_et)
    if futures_closed(today_et):
        log("NQ futures closed today, posting a short note.")
        sleep_until(post_at)
        post_discord({"title": f"NQ News Bias: {now_pt.strftime('%a %b %-d')}",
                      "description": "🏖️ **Market closed today.** No bias. NQ futures are closed for the holiday. "
                                     "See you next session.",
                      "color": COLORS["NEUTRAL"], "footer": {"text": "G7 News Bias"}})
        if os.environ.get("FORCE") != "1":
            mark_posted(now_pt.date())
        return
    headlines = merge_news(alphavantage_news(), finnhub_news(), fetch_headlines())
    earnings = finnhub_earnings(today_et)
    if earnings is None:
        earnings = fetch_earnings(today_et)
    ipos = finnhub_ipos(today_et)
    if ipos is None:
        ipos = fetch_ipos(today_et)
    levels = nq_levels()
    today_odds = odds(levels, (markets.get("NQ") or {}).get("last"))
    today_calls = level_calls(levels, (markets.get("NQ") or {}).get("last"))
    log(f"news items: {len(headlines)}, levels: {levels}, odds: {today_odds}")
    cal_for_ai = ("unavailable" if calendar is None else
                  [{"time_et": r["time"].astimezone(ET_TZ).strftime("%H:%M"), "event": r["title"],
                    "impact": r["impact"], "forecast": r["forecast"], "previous": r["previous"]}
                   for r in calendar] or "no major US releases")
    payload = PROMPT.format(
        date=now_pt.strftime("%A %B %-d, %Y"), post_time=POST_TIME,
        search_note=SEARCH_NOTE,
        markets=json.dumps(markets), movers=json.dumps(movers),
        levels=json.dumps({k: (round(v, 2) if isinstance(v, float) else v) for k, v in levels.items()} or "unavailable"),
        odds=json.dumps(odds_not_in_calls(today_odds, today_calls) or "none beyond the calls"),
        calls=json.dumps([c["text"] + f" ({c['pct']}%)" for c in today_calls] or "none today"),
        calendar=json.dumps(cal_for_ai),
        earnings=json.dumps(earnings if earnings is not None else "unavailable"),
        ipos=json.dumps(ipos if ipos is not None else "unavailable"),
        headlines=json.dumps([f"[{h['topic']}] {h['title']}"
                              + (f" ({h.get('src', '')}{', ' + h['sentiment'] if h.get('sentiment') else ''})"
                                 if h.get('src') or h.get('sentiment') else "")
                              + (f": {h['summary']}" if h['summary'] else "") for h in headlines]),
    )
    dtype, lvl, oddsl = day_type(markets, calendar, levels, today_et), levels_line(levels), odds_line(today_odds, today_calls)
    snote = session_note(today_et)
    if snote:
        dtype = snote + "\n" + dtype
        payload += "\n\nSESSION NOTE: " + snote.replace("*", "")
    if any("as_of" in v for v in markets.values()) or any("(" in k for k in movers):
        payload += ("\n\nDATA NOTE: numbers marked with a day (e.g. 'Wed') are that day's move because there "
                    "has been no trading since; 'since Wed' means the change since then. Don't treat them as today's moves.")
    if levels.get("y_day"):
        payload += (f"\n\nDATA NOTE: the last full session in the data is {levels['y_day']}, so pdh/pdl/pdc are "
                    f"{levels['y_day']}'s high/low/close. Call them {levels['y_day']}'s, not yesterday's.")
    callsl = calls_section(today_calls)
    try:
        note = consensus(payload, deadline)
    except Exception as e:
        log("AI failed:", e)
        note = backup_note(headlines, earnings)
        if dt.datetime.now(POST_TZ) > deadline:
            log(f"Past {LATEST_POST}, not posting.")
            raise
        sleep_until(post_at)
        post_discord(build_embed(note, numbers_line, calendar, now_pt, dtype, lvl, oddsl, callsl), ping=True)
        if os.environ.get("FORCE") != "1":
            save_call(today_et, note, today_calls)   # so the afternoon results still grade the calls
            mark_posted(now_pt.date())
        return
    note = hold_low_conviction(note)
    if dt.datetime.now(POST_TZ) > deadline:
        log(f"Finished after {LATEST_POST}, not posting.")
        return
    sleep_until(post_at)
    post_discord(build_embed(note, numbers_line, calendar, now_pt, dtype, lvl, oddsl, callsl), ping=True)
    if os.environ.get("FORCE") == "1":
        log("Manual test run: not saved to the scorecard.")
    else:
        save_call(today_et, note, today_calls)
        mark_posted(now_pt.date())


if __name__ == "__main__":
    main()
