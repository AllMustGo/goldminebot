"""
GOLDMINEBOT: stocks day trading bot
Alpaca (broker + market data) + GitHub Actions (runs every 5 min) + Google Sheet (log + kill switch)

Strategies (pick in the Sheet's Settings tab, cell "Strategy"):
  orb       = Opening Range Breakout (watchlist, 9:45-11:30 ET)
  vwap      = VWAP Pullback in an uptrend (watchlist, 10:00-15:00 ET)
  momentum  = Momentum on today's top gainers (9:45-11:30 ET)
  all       = run all three (or a comma list like "orb,vwap")

Every entry is a BRACKET order: the stop-loss and take-profit sit at Alpaca,
so they fire instantly even if a GitHub run is late.

The bot only manages its OWN trades (orders tagged orb-, vwap-, momentum-).
Stocks you buy yourself in the app are never touched, and the bot skips
any symbol you already hold.

REAL MONEY (PAPER=false, the "trade-live" job):
  - Uses its own keys (GitHub secrets ALPACA_LIVE_KEY / ALPACA_LIVE_SECRET).
  - Reads its own settings from the app's "Real money" page (on/off switch, limits, penny model).
  - HARD CEILINGS from GitHub variables that the app can never go above:
      LIVE_CAP_PER_TRADE (default $25), LIVE_CAP_DAILY_LOSS (default $20),
      LIVE_CAP_TRADES (default 3 a day), LIVE_CAP_OPEN (default 2 at once).
  - Cash only: never borrows (no margin), even if Alpaca would allow it.
  - Normal style only. Skips stocks whose bid/ask spread is too wide.
"""
import os
import sys
import time
import traceback
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")


def env(name, default=None):
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


# ---------------- Settings (GitHub Secrets / Variables) ----------------
PAPER = (env("PAPER", "true") or "true").lower() != "false"  # only the exact word "false" = LIVE
ALPACA_KEY = env("ALPACA_KEY")
ALPACA_SECRET = env("ALPACA_SECRET")
SHEET_URL = env("SHEET_WEBHOOK_URL")
SHEET_TOKEN = env("SHEET_TOKEN", "")

# Real-money hard ceilings (GitHub variables). The app's settings can only be lower.
def _cap(name, default):
    try:
        return float(env(name, str(default)))
    except ValueError:
        return float(default)


LIVE_CAP_PER_TRADE = _cap("LIVE_CAP_PER_TRADE", 25)
LIVE_CAP_DAILY_LOSS = _cap("LIVE_CAP_DAILY_LOSS", 20)
LIVE_CAP_TRADES = int(_cap("LIVE_CAP_TRADES", 3))
LIVE_CAP_OPEN = int(_cap("LIVE_CAP_OPEN", 2))
LIVE_MAX_SPREAD_PCT = 0.015   # real money: skip if the bid/ask gap is more than 1.5% of the price

DEFAULT_STRATEGY = env("STRATEGY", "all").lower()
WATCHLIST = [s.strip().upper() for s in env(
    "WATCHLIST", "SPY,QQQ,AAPL,NVDA,TSLA,AMD,MSFT,META,AMZN,GOOGL").split(",") if s.strip()]

MAX_DOLLARS_PER_TRADE = float(env("MAX_DOLLARS_PER_TRADE", "500"))
MAX_DAILY_LOSS = float(env("MAX_DAILY_LOSS", "100"))
MAX_TRADES_PER_DAY = int(env("MAX_TRADES_PER_DAY", "5"))
MAX_OPEN_POSITIONS = int(env("MAX_OPEN_POSITIONS", "3"))
REWARD_RISK = float(env("REWARD_RISK", "2"))          # target = 2x the risk
MAX_STOP_PCT = float(env("MAX_STOP_PCT", "0.03"))     # skip trades whose stop is >3% away
MOMENTUM_MIN_GAIN_PCT = float(env("MOMENTUM_MIN_GAIN_PCT", "5"))

MIN_STOP_PCT = 0.002          # stops tighter than 0.2% get widened (avoid noise stop-outs)
MIN_PRICE, MAX_PRICE = 5.0, 500.0
STALE_ENTRY_MINUTES = 10      # unfilled entry orders get canceled after this
EOD_MINUTES_BEFORE_CLOSE = 25 # close bot trades this close to the bell (handles half-days; extra room for late GitHub runs)
ENTRY_BUFFER_PCT = 0.001      # limit price this far above the last price
ORB_MINUTES = 15              # opening range length
ORB_END = dtime(11, 30)
VWAP_START, VWAP_END = dtime(10, 0), dtime(15, 0)
VWAP_TREND_SHARE = 0.7        # share of bars that must close above VWAP
MOMENTUM_START, MOMENTUM_END = dtime(9, 45), dtime(11, 30)
TRADING_STYLE = "normal"      # "aggressive" = more setups, more stocks, more trades (paper money only)
TRADE_GOLD = "yes"            # also day-trade gold: GLD, SLV, GDX, NEM
GOLD_SYMBOLS = ["GLD", "SLV", "GDX", "NEM"]

# Settings from the app (Settings tab in the Sheet) override the defaults above.
# key in Sheet -> (variable, kind)
SETTING_MAP = {
    "max_dollars_per_trade": ("MAX_DOLLARS_PER_TRADE", "float"),
    "max_daily_loss": ("MAX_DAILY_LOSS", "float"),
    "max_trades_per_day": ("MAX_TRADES_PER_DAY", "int"),
    "max_open_positions": ("MAX_OPEN_POSITIONS", "int"),
    "reward_risk": ("REWARD_RISK", "float"),
    "max_stop_pct": ("MAX_STOP_PCT", "pct"),
    "min_stop_pct": ("MIN_STOP_PCT", "pct"),
    "entry_buffer_pct": ("ENTRY_BUFFER_PCT", "pct"),
    "stale_entry_minutes": ("STALE_ENTRY_MINUTES", "int"),
    "eod_minutes_before_close": ("EOD_MINUTES_BEFORE_CLOSE", "int"),
    "orb_minutes": ("ORB_MINUTES", "int"),
    "orb_end": ("ORB_END", "time"),
    "vwap_start": ("VWAP_START", "time"),
    "vwap_end": ("VWAP_END", "time"),
    "vwap_trend_pct": ("VWAP_TREND_SHARE", "pct"),
    "momentum_start": ("MOMENTUM_START", "time"),
    "momentum_end": ("MOMENTUM_END", "time"),
    "momentum_min_gain_pct": ("MOMENTUM_MIN_GAIN_PCT", "float"),
    "min_price": ("MIN_PRICE", "float"),
    "max_price": ("MAX_PRICE", "float"),
    "bot_watchlist": ("WATCHLIST", "list"),
    "trading_style": ("TRADING_STYLE", "word"),
    "trade_gold": ("TRADE_GOLD", "word"),
}


def aggressive():
    """Aggressive style only ever runs on paper money."""
    return PAPER and TRADING_STYLE == "aggressive"


def apply_settings(settings):
    """Copies app settings onto the bot's variables. Bad values are skipped (defaults stay)."""
    applied = []
    for key, (name, kind) in SETTING_MAP.items():
        raw = settings.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        text = str(raw).strip().replace("$", "").replace(",", "" if kind != "list" else ",").replace("%", "")
        try:
            if kind == "float":
                value = float(text)
            elif kind == "int":
                value = int(float(text))
            elif kind == "pct":
                value = float(text) / 100
            elif kind == "time":
                hh, mm = text.split(":")[:2]
                value = dtime(int(hh), int(mm))
            elif kind == "word":
                value = text.lower()
            else:
                value = [x.strip().upper() for x in text.split(",") if x.strip()]
                if not value:
                    continue
        except (ValueError, TypeError):
            print(f"Setting {key} = {raw!r} isn't valid, keeping the default.")
            continue
        globals()[name] = value
        applied.append(key)
    return applied


def enforce_live_caps():
    """Real money: the app's limits can never go above the GitHub ceilings. Style is always normal."""
    global MAX_DOLLARS_PER_TRADE, MAX_DAILY_LOSS, MAX_TRADES_PER_DAY, MAX_OPEN_POSITIONS, TRADING_STYLE, TRADE_GOLD
    if PAPER:
        return
    MAX_DOLLARS_PER_TRADE = min(MAX_DOLLARS_PER_TRADE, LIVE_CAP_PER_TRADE)
    MAX_DAILY_LOSS = min(MAX_DAILY_LOSS, LIVE_CAP_DAILY_LOSS)
    MAX_TRADES_PER_DAY = min(MAX_TRADES_PER_DAY, LIVE_CAP_TRADES)
    MAX_OPEN_POSITIONS = min(MAX_OPEN_POSITIONS, LIVE_CAP_OPEN)
    TRADING_STYLE = "normal"
    TRADE_GOLD = "no"


def settings_summary():
    style = "AGGRESSIVE" if aggressive() else "normal"
    return (f"style {style}, max ${MAX_DOLLARS_PER_TRADE:g}/trade, daily loss limit ${MAX_DAILY_LOSS:g}, "
            f"{MAX_TRADES_PER_DAY} trades/day, {MAX_OPEN_POSITIONS} open, target {REWARD_RISK:g}x, "
            f"stops {MIN_STOP_PCT*100:g}-{MAX_STOP_PCT*100:g}%, prices ${MIN_PRICE:g}-${MAX_PRICE:g}, "
            f"watchlist {len(WATCHLIST)} stocks{' + gold' if TRADE_GOLD == 'yes' else ''}")

TRADE_URL = "https://paper-api.alpaca.markets" if PAPER else "https://api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"
MODE = "PAPER" if PAPER else "LIVE"


# ---------------- Helpers ----------------
def alpaca(method, path, base=None, **kwargs):
    headers = {"APCA-API-KEY-ID": ALPACA_KEY, "APCA-API-SECRET-KEY": ALPACA_SECRET}
    r = requests.request(method, (base or TRADE_URL) + path, headers=headers, timeout=20, **kwargs)
    if r.status_code >= 400:
        raise RuntimeError(f"Alpaca {method} {path} failed ({r.status_code}): {r.text[:300]}")
    try:
        return r.json()
    except ValueError:
        return {}


def parse_time(s):
    s = s.replace("Z", "+00:00")
    if "." in s:
        head, rest = s.split(".", 1)
        frac = ""
        for ch in rest:
            if ch.isdigit():
                frac += ch
            else:
                break
        tz = rest[len(frac):]
        s = f"{head}.{frac[:6].ljust(6, '0')}{tz}"
    return datetime.fromisoformat(s).astimezone(ET)


def sheet_log(kind, **data):
    print(f"[{MODE}] {kind}: {data}")
    if not SHEET_URL:
        return
    try:
        payload = {"token": SHEET_TOKEN, "kind": kind, "mode": MODE,
                   "time": datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S"), **data}
        requests.post(SHEET_URL, json=payload, timeout=20)
    except Exception as e:
        print("Sheet log failed:", e)


def sheet_settings():
    """Returns {"enabled", "strategy"} or None if the Sheet can't be read (then no new trades)."""
    if not SHEET_URL:
        return {"enabled": True, "strategy": DEFAULT_STRATEGY}
    try:
        # Real money asks for its own settings (the "Real money" page), paper money for the Settings tab
        r = requests.get(SHEET_URL, params={"token": SHEET_TOKEN, "mode": MODE}, timeout=20)
        try:
            data = r.json()
        except ValueError:
            host = r.url.split("/")[2] if "://" in r.url else r.url
            print(f"Sheet settings: got a web page instead of settings (HTTP {r.status_code}, from {host}).")
            print("First part of the page:", " ".join(r.text[:200].split()))
            u = SHEET_URL
            print("URL check:", {
                "length": len(u),
                "starts_ok": u.startswith("https://script.google.com/macros/s/"),
                "ends_with_exec": u.endswith("/exec"),
                "has_account_part_/u/": "/u/" in u,
                "has_workspace_part_/a/": "/a/" in u,
                "has_dev": u.endswith("/dev"),
                "has_question_mark": "?" in u,
                "has_space": " " in os.environ.get("SHEET_WEBHOOK_URL", ""),
            })
            print("Redirects:", [f"{h.status_code} {h.url.split('/')[2]}" for h in r.history])
            print("Check: SHEET_WEBHOOK_URL ends in /exec, and the web app access is 'Anyone'.")
            return None
        if "error" in data:
            print("Sheet settings error:", data["error"])
            return None
        data["enabled"] = str(data.get("enabled", "")).strip().upper() in ("TRUE", "ON", "YES", "1")
        data["strategy"] = str(data.get("strategy") or DEFAULT_STRATEGY).strip().lower()
        return data
    except Exception as e:
        print("Could not read Sheet settings:", e)
        return None


def parse_strategies(value):
    value = (value or "all").lower()
    if "all" in value:
        return ["orb", "vwap", "momentum"]
    picked = [s.strip() for s in value.replace(";", ",").split(",")]
    return [s for s in ["orb", "vwap", "momentum"] if s in picked]


# ---------------- Market data ----------------
def get_today_bars(symbols, now):
    """Closed 5-minute bars since today's open, per symbol (free IEX feed)."""
    if not symbols:
        return {}
    start = now.replace(hour=9, minute=30, second=0, microsecond=0)
    params = {"symbols": ",".join(sorted(symbols)), "timeframe": "5Min",
              "start": start.isoformat(), "feed": "iex", "limit": 10000, "adjustment": "raw"}
    result = {}
    while True:
        data = alpaca("GET", "/v2/stocks/bars", base=DATA_URL, params=params)
        for sym, bars in (data.get("bars") or {}).items():
            for b in bars:
                b["et"] = parse_time(b["t"])
                if b["et"] + timedelta(minutes=5) <= now:  # only fully closed bars
                    result.setdefault(sym, []).append(b)
        token = data.get("next_page_token")
        if not token:
            break
        params["page_token"] = token
    return result


def get_top_gainers():
    try:
        # cheap-stock models look further down the list, since most top gainers are over or under their price range
        data = alpaca("GET", "/v1beta1/screener/stocks/movers", base=DATA_URL,
                      params={"top": 50 if (aggressive() or MAX_PRICE <= 20) else 20})
    except Exception as e:
        print("Top gainers lookup failed:", e)
        return []
    out = []
    for g in data.get("gainers", []):
        sym = str(g.get("symbol", ""))
        price = float(g.get("price") or 0)
        pct = float(g.get("percent_change") or 0)
        if sym.isalpha() and MIN_PRICE <= price <= MAX_PRICE and pct >= MOMENTUM_MIN_GAIN_PCT:
            out.append(sym)
    return out[:20 if aggressive() else 10]


def vwap_series(bars):
    pv = vol = 0.0
    out = []
    for b in bars:
        typical = (b["h"] + b["l"] + b["c"]) / 3
        pv += typical * b["v"]
        vol += b["v"]
        out.append(pv / vol if vol else b["c"])
    return out


def spread_ok(sym):
    """Real money: is the gap between buyers (bid) and sellers (ask) small enough? Returns (ok, why)."""
    try:
        q = alpaca("GET", f"/v2/stocks/{sym}/quotes/latest", base=DATA_URL, params={"feed": "iex"}).get("quote") or {}
        bid, ask = float(q.get("bp") or 0), float(q.get("ap") or 0)
    except Exception as e:
        return False, f"no price quote ({str(e)[:40]})"
    if bid <= 0 or ask <= 0 or ask < bid:
        return False, "no clean bid/ask quote right now"
    spread = (ask - bid) / ((ask + bid) / 2)
    if spread > LIVE_MAX_SPREAD_PCT:
        return False, f"bid/ask gap {spread * 100:.1f}% is too wide (max {LIVE_MAX_SPREAD_PCT * 100:g}%)"
    return True, ""


# ---------------- Strategies (return {"entry","stop","why"} or None) ----------------
def strat_orb(bars, now):
    range_end = (datetime.combine(now.date(), dtime(9, 30)) + timedelta(minutes=ORB_MINUTES)).time()
    if not (range_end <= now.time() <= ORB_END):
        return None
    opening = [b for b in bars if b["et"].time() < range_end]
    after = [b for b in bars if b["et"].time() >= range_end]
    if len(opening) < max(1, ORB_MINUTES // 5) or not after:
        return None
    hi = max(b["h"] for b in opening)
    lo = min(b["l"] for b in opening)
    last = after[-1]
    if any(b["c"] > hi for b in after[:-1]):
        return None  # only the FIRST breakout counts
    avg_vol = sum(b["v"] for b in bars[:-1]) / max(1, len(bars) - 1)
    if last["c"] > hi and last["v"] >= avg_vol:
        return {"entry": last["c"], "stop": (hi + lo) / 2,
                "why": f"Broke opening range high {hi:.2f} on above-avg volume"}
    return None


def strat_vwap(bars, now):
    if not (VWAP_START <= now.time() <= VWAP_END) or len(bars) < 6:
        return None
    vw = vwap_series(bars)
    last, v = bars[-1], vw[-1]
    share_above = sum(1 for b, x in zip(bars, vw) if b["c"] > x) / len(bars)
    if aggressive():
        # Extra setup: price was below VWAP and just took it back with volume (a "VWAP reclaim").
        prev = bars[-2]
        avg_vol = sum(b["v"] for b in bars[:-1]) / max(1, len(bars) - 1)
        if prev["c"] < vw[-2] and last["c"] > v and last["c"] > last["o"] and last["v"] >= avg_vol:
            return {"entry": last["c"], "stop": min(b["l"] for b in bars[-3:]),
                    "why": f"Reclaimed VWAP {v:.2f} on above-avg volume"}
    if share_above < VWAP_TREND_SHARE:
        return None  # not a clean uptrend
    if last["l"] <= v * 1.002 and last["c"] > v and last["c"] > last["o"]:
        return {"entry": last["c"], "stop": min(last["l"], v * 0.996),
                "why": f"Pulled back to VWAP {v:.2f} and bounced (uptrend {share_above:.0%} above VWAP)"}
    return None


def strat_momentum(bars, now):
    if not (MOMENTUM_START <= now.time() <= MOMENTUM_END) or len(bars) < 4:
        return None
    vw = vwap_series(bars)
    last = bars[-1]
    prior_high = max(b["h"] for b in bars[:-1])
    if last["c"] > prior_high and last["c"] > vw[-1] and last["c"] > last["o"]:
        return {"entry": last["c"], "stop": last["l"],
                "why": f"Making a new high of day above {prior_high:.2f}"}
    return None


STRATEGIES = {"orb": strat_orb, "vwap": strat_vwap, "momentum": strat_momentum}

# Signal memory: if a run starts late, a breakout may already be 1-2 bars old.
# The bot still takes it, but only if the price hasn't run away (no chasing).
LOOKBACK_BARS = 3          # newest bar + the 2 before it (covers a 15-minute late run)
MAX_CHASE_PCT = 0.003      # skip if the price is now more than 0.3% above the signal price


def find_signal(name, bars, now):
    fn = STRATEGIES[name]
    for k in range(LOOKBACK_BARS):
        sub = bars[:len(bars) - k] if k else bars
        if len(sub) < 2:
            break
        sig = fn(sub, now if k == 0 else sub[-1]["et"] + timedelta(minutes=5))
        if not sig:
            continue
        if k == 0:
            return sig
        last = bars[-1]["c"]
        entry = float(sig["entry"])
        if last <= float(sig["stop"]) or last > entry * (1 + MAX_CHASE_PCT) or last < entry * (1 - MAX_CHASE_PCT):
            return {"missed": True, "why": f"{sig['why']} {k * 5} min ago, but the price moved away "
                                           f"(${entry:.2f} then, ${last:.2f} now)"}
        return dict(sig, entry=last, why=f"{sig['why']} ({k * 5} min ago, price still close)")
    return None


# ---------------- Orders & risk ----------------
BOT_PREFIXES = ("orb-", "vwap-", "momentum-")


def is_bot_order(o):
    return str(o.get("client_order_id") or "").startswith(BOT_PREFIXES)


def bot_buys(now, days=0):
    """Bot buy orders since midnight `days` days ago, newest first (its own trades only)."""
    start = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    orders = alpaca("GET", "/v2/orders", params={"status": "all", "after": start.isoformat(),
                                                  "limit": 500, "nested": "false", "direction": "desc"})
    return [o for o in orders if o.get("side") == "buy" and is_bot_order(o)]


def bot_symbols_today(now):
    """Symbols the bot bought today."""
    return {o["symbol"] for o in bot_buys(now, 0)}


def bot_symbols_recent(now, days=14):
    """Symbols the bot bought in the last two weeks, so positions it forgot to close are still recognized."""
    return {o["symbol"] for o in bot_buys(now, days)}


def close_leftovers(now):
    """A day-trading bot holds nothing overnight. Sells any bot position bought on an earlier day."""
    today_syms = bot_symbols_today(now)
    recent = bot_symbols_recent(now)
    held = {p["symbol"] for p in alpaca("GET", "/v2/positions")}
    leftover = (recent - today_syms) & held
    if leftover:
        close_bot_positions("Leftover from a previous day (" + ", ".join(sorted(leftover)) + ")", now, only=leftover)


def close_bot_positions(reason, now, only=None):
    """Closes only the bot's own trades (from the last two weeks). Your own investments are never sold here."""
    syms = only if only is not None else bot_symbols_recent(now)
    if not syms:
        print(f"{reason}: no bot trades open.")
        return
    open_orders = alpaca("GET", "/v2/orders", params={"status": "open", "nested": "false", "limit": 500})
    canceled = 0
    for o in open_orders:
        if o["symbol"] in syms:
            try:
                alpaca("DELETE", f"/v2/orders/{o['id']}")
                canceled += 1
            except Exception as e:
                print("Cancel failed:", e)
    if canceled:
        time.sleep(2)  # let Alpaca release the shares held by stop/target orders
    positions = [p for p in alpaca("GET", "/v2/positions") if p["symbol"] in syms]
    closed = []
    for p in positions:
        for attempt in range(3):
            try:
                alpaca("DELETE", f"/v2/positions/{p['symbol']}")
                closed.append(p["symbol"])
                break
            except Exception as e:
                if attempt == 2:
                    sheet_log("ERROR", message=f"Could not close {p['symbol']}: {e}")
                time.sleep(2)
    if closed or canceled:
        sheet_log("CLOSE_BOT", message=f"{reason}: closed {', '.join(closed) or 'no positions'}; canceled {canceled} order(s)")
    else:
        print(f"{reason}: nothing open.")


def cancel_stale_entries(orders, now):
    for o in orders:
        if o.get("side") == "buy" and is_bot_order(o) and o.get("order_class") == "bracket" and float(o.get("filled_qty") or 0) == 0:
            stamp = o.get("submitted_at") or o.get("created_at")
            if stamp and parse_time(stamp) < now - timedelta(minutes=STALE_ENTRY_MINUTES):
                alpaca("DELETE", f"/v2/orders/{o['id']}")
                sheet_log("CANCEL_STALE", message=f"{o['symbol']} entry not filled in {STALE_ENTRY_MINUTES} min, canceled")


def bot_day_pnl(now):
    """Today's profit/loss from the bot's own trades only. Your own stocks don't count toward the bot's limit."""
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today = alpaca("GET", "/v2/orders", params={"status": "all", "after": start.isoformat(), "limit": 500, "nested": "false"})
    bot_today = {o["symbol"] for o in today if o.get("side") == "buy" and is_bot_order(o)}
    recent = bot_symbols_recent(now)
    positions = {p["symbol"]: p for p in alpaca("GET", "/v2/positions")}
    filled = lambda o: float(o.get("filled_qty") or 0) * float(o.get("filled_avg_price") or 0)
    pnl = 0.0
    for sym in bot_today:
        pnl -= sum(filled(o) for o in today if o["symbol"] == sym and o.get("side") == "buy" and is_bot_order(o))
        pnl += sum(filled(o) for o in today if o["symbol"] == sym and o.get("side") == "sell")
        if sym in positions:
            pnl += float(positions[sym].get("market_value") or 0)
    for sym in (recent - bot_today):  # bot positions carried from an earlier day
        if sym in positions:
            pnl += float(positions[sym].get("unrealized_intraday_pl") or 0)
    return pnl


def entries_today(now):
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    orders = alpaca("GET", "/v2/orders", params={"status": "all", "after": start.isoformat(),
                                                  "limit": 500, "nested": "false"})
    count = 0
    for o in orders:
        if o.get("side") != "buy" or not is_bot_order(o):
            continue
        if float(o.get("filled_qty") or 0) > 0 or o.get("status") in ("new", "accepted", "pending_new", "partially_filled"):
            count += 1
    return count


def build_order(sym, strategy, sig, buying_power, now):
    """Returns (order, None) or (None, why it was skipped)."""
    entry, stop = float(sig["entry"]), float(sig["stop"])
    if not (MIN_PRICE <= entry <= MAX_PRICE):
        return None, f"price ${entry:.2f} is outside ${MIN_PRICE:g}-${MAX_PRICE:g}"
    risk = entry - stop
    if risk <= 0:
        return None, "no room for a stop-loss"
    if risk / entry > MAX_STOP_PCT:
        return None, f"stop-loss would be {risk / entry * 100:.1f}% away (max {MAX_STOP_PCT * 100:g}%)"
    if risk / entry < MIN_STOP_PCT:
        stop = entry * (1 - MIN_STOP_PCT)
        risk = entry - stop
    limit = round(entry * (1 + ENTRY_BUFFER_PCT), 2)
    stop = round(stop, 2)
    target = round(limit + risk * REWARD_RISK, 2)
    qty = int(min(MAX_DOLLARS_PER_TRADE, buying_power * 0.95) // limit)
    if qty < 1:
        return None, f"${min(MAX_DOLLARS_PER_TRADE, buying_power * 0.95):,.0f} buys less than 1 share at ${limit:.2f}"
    return {
        "symbol": sym, "qty": str(qty), "side": "buy", "type": "limit",
        "limit_price": f"{limit:.2f}", "time_in_force": "gtc", "order_class": "bracket",
        "take_profit": {"limit_price": f"{target:.2f}"},
        "stop_loss": {"stop_price": f"{stop:.2f}"},
        "client_order_id": f"{strategy}-{sym}-{now:%Y%m%d%H%M%S}",
    }, None


# ---------------- Live pipeline report (what the bot saw on this run) ----------------
SCAN = {"ran": False, "status": "", "scanned": 0, "gainers": 0, "strategies": [], "near": [],
        "skips": [], "placed": [], "slots": None, "open": 0, "max_open": 0, "used": 0, "max_trades": 0, "bot_pnl": 0.0}
NEAR_PCT = 0.006  # "almost a signal" = within 0.6% of triggering


def near_miss(name, bars, now):
    """How close a stock is to triggering a setup: (distance 0-1, plain-language text) or None."""
    if len(bars) < 4:
        return None
    last = bars[-1]
    vw = vwap_series(bars)
    t = now.time()
    if name == "orb":
        range_end = (datetime.combine(now.date(), dtime(9, 30)) + timedelta(minutes=ORB_MINUTES)).time()
        if not (range_end <= t <= ORB_END):
            return None
        opening = [b for b in bars if b["et"].time() < range_end]
        after = [b for b in bars if b["et"].time() >= range_end]
        if not opening or not after or any(b["c"] > max(x["h"] for x in opening) for b in after):
            return None
        hi = max(b["h"] for b in opening)
        d = (hi - last["c"]) / hi
        if 0 <= d <= NEAR_PCT:
            return d, f"{d * 100:.1f}% below its opening-range high ${hi:.2f}"
    elif name == "momentum":
        if not (MOMENTUM_START <= t <= MOMENTUM_END):
            return None
        hi = max(b["h"] for b in bars[:-1])
        d = (hi - last["c"]) / hi
        if 0 <= d <= NEAR_PCT and last["c"] > vw[-1]:
            return d, f"{d * 100:.1f}% below today's high ${hi:.2f}, above VWAP"
    elif name == "vwap":
        if not (VWAP_START <= t <= VWAP_END) or len(bars) < 6:
            return None
        share = sum(1 for b, x in zip(bars, vw) if b["c"] > x) / len(bars)
        d = (last["c"] - vw[-1]) / vw[-1]
        if share >= VWAP_TREND_SHARE and 0 < d <= NEAR_PCT:
            return d, f"in an uptrend, {d * 100:.1f}% above VWAP ${vw[-1]:.2f}: waiting for a dip and bounce"
    return None


def send_scan():
    if not SCAN["ran"]:
        return
    data = dict(SCAN)
    data.pop("ran")
    data["near"] = sorted(data["near"], key=lambda x: x["pct"])[:8]
    data["skips"] = data["skips"][:12]
    sheet_log("SCAN", **data)


def health_check():
    """Manual runs while the market is closed: test every connection without trading."""
    print("Health check (manual run, market closed):")
    acct = alpaca("GET", "/v2/account")
    print(f"  Alpaca: OK ({MODE}, equity {float(acct['equity']):.2f}, cash {float(acct.get('cash') or 0):.2f})")
    settings = sheet_settings()
    if settings is None:
        print("  Google Sheet: FAILED (see lines above)")
    else:
        apply_settings(settings)
        enforce_live_caps()
        print(f"  Google Sheet: OK (trading {'on' if settings['enabled'] else 'off'}, strategy '{settings['strategy']}')")
        print(f"  Settings in use: {settings_summary()}")
        sheet_log("HEALTH_CHECK", message="Manual health check passed. " + settings_summary())


# ---------------- Main ----------------
def main():
    if not ALPACA_KEY or not ALPACA_SECRET:
        if not PAPER:
            print("[LIVE] Real-money keys aren't set (GitHub secrets ALPACA_LIVE_KEY / ALPACA_LIVE_SECRET). Nothing to do.")
            return
        sys.exit("Missing ALPACA_KEY or ALPACA_SECRET secret.")

    clock = alpaca("GET", "/v2/clock")
    if not clock.get("is_open"):
        print(f"[{MODE}] Market closed. Nothing to do.")
        if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and os.environ.get("BOT_SOURCE", "manual") != "timer":
            health_check()
        return

    now = datetime.now(ET)
    SCAN["ran"] = True
    account = alpaca("GET", "/v2/account")
    if account.get("trading_blocked") or account.get("account_blocked"):
        sheet_log("ERROR", message="Alpaca account is blocked from trading")
        return
    equity = float(account["equity"])
    last_equity = float(account.get("last_equity") or 0)
    if last_equity <= 0:
        last_equity = equity  # brand-new account has no previous close yet
    day_pnl = equity - last_equity
    print(f"[{MODE}] {now:%H:%M} ET | equity {equity:.2f} | day P&L {day_pnl:+.2f}")

    # 1) End of day: flatten everything (works on half-days too)
    settings = sheet_settings()
    if settings is not None:
        apply_settings(settings)
    enforce_live_caps()

    minutes_to_close = (parse_time(clock["next_close"]) - now).total_seconds() / 60
    if minutes_to_close <= EOD_MINUTES_BEFORE_CLOSE:
        SCAN["status"] = "End of day: the bot sold its stock trades and stops until tomorrow"
        close_bot_positions("End of day", now)
        sheet_log("DAY_SUMMARY", start_equity=round(last_equity, 2),
                  end_equity=round(equity, 2), day_pnl=round(day_pnl, 2))
        return

    # 1b) Nothing is held overnight: sell bot positions left over from an earlier day
    close_leftovers(now)

    # 2) Daily loss limit
    bot_pnl = bot_day_pnl(now)
    SCAN["bot_pnl"] = round(bot_pnl, 2)
    print(f"Bot's own P&L today: {bot_pnl:+.2f} (limit -{MAX_DAILY_LOSS:g})")
    if bot_pnl <= -MAX_DAILY_LOSS:
        SCAN["status"] = f"Daily loss limit hit ({bot_pnl:+.2f}): no new stock trades today"
        close_bot_positions(f"Daily loss limit hit (bot trades {bot_pnl:+.2f})", now)
        return

    # 3) Kill switch / strategy from the Sheet
    if settings is None:
        print("Settings tab unreachable: not opening new trades this run.")
        SCAN["status"] = "Couldn't read the Sheet: no new trades this run"
        return
    if not settings["enabled"]:
        SCAN["status"] = "Bot trading is off"
        close_bot_positions("Kill switch OFF", now)
        return
    if not PAPER and TRADING_STYLE == "aggressive":
        sheet_log("ERROR", message="Aggressive style is for paper money only. Switch Settings > Trading style to Normal before trading live.")
        return
    print("Settings in use:", settings_summary())

    # 4) Housekeeping and capacity
    orders = alpaca("GET", "/v2/orders", params={"status": "open", "nested": "true", "limit": 500})
    cancel_stale_entries(orders, now)
    positions = alpaca("GET", "/v2/positions")
    busy = {p["symbol"] for p in positions} | {o["symbol"] for o in orders}  # never trade a symbol you hold
    bot_recent = bot_symbols_recent(now)
    bot_open = {p["symbol"] for p in positions if p["symbol"] in bot_recent} | \
               {o["symbol"] for o in orders if is_bot_order(o)}
    used = entries_today(now)
    slots = min(MAX_OPEN_POSITIONS - len(bot_open), MAX_TRADES_PER_DAY - used)
    SCAN.update(slots=max(0, slots), open=len(bot_open), max_open=MAX_OPEN_POSITIONS, used=used, max_trades=MAX_TRADES_PER_DAY)
    if slots <= 0:
        print("No free slots (max positions or max trades per day reached). Watching only.")

    # 5) Scan
    active = parse_strategies(settings["strategy"])
    if not active:
        sheet_log("ERROR", message=f"Unknown strategy setting '{settings['strategy']}'. Use orb, vwap, momentum or all.")
        return
    watch = set(WATCHLIST) | (set(GOLD_SYMBOLS) if TRADE_GOLD == "yes" else set())
    if not ("orb" in active or "vwap" in active or aggressive()):
        watch = set()
    gainers = get_top_gainers() if "momentum" in active else []
    bars = get_today_bars(watch | set(gainers), now)
    SCAN.update(scanned=len(watch | set(gainers)), gainers=len(gainers), strategies=active)

    candidates, seen, near = [], set(), {}
    for name in active:
        if name == "momentum":
            # Aggressive: momentum also scans your bot watchlist, not just today's top gainers.
            symbols = list(dict.fromkeys(gainers + (sorted(watch) if aggressive() else [])))
        else:
            symbols = sorted(watch)
        for sym in symbols:
            if sym in seen or not bars.get(sym):
                continue
            sig = find_signal(name, bars[sym], now)
            if sig and sig.get("missed"):
                SCAN["skips"].append({"symbol": sym, "strategy": name, "why": sig["why"]})
                seen.add(sym)
                continue
            if sig and sym in busy:
                SCAN["skips"].append({"symbol": sym, "strategy": name, "why": "already held (by you or the bot)"})
                seen.add(sym)
            elif sig:
                candidates.append((name, sym, sig))
                seen.add(sym)
            elif sym not in busy:
                nm = near_miss(name, bars[sym], now)
                if nm and (sym not in near or nm[0] < near[sym]["pct"]):
                    near[sym] = {"symbol": sym, "strategy": name, "pct": round(nm[0], 5), "text": nm[1]}
    SCAN["near"] = [v for k, v in near.items() if k not in seen]

    if not candidates:
        print(f"No signals ({', '.join(active)}).")
        SCAN["status"] = "All slots in use: watching only" if slots <= 0 else "Scanning: no setups right now"
        return

    # 6) Place bracket orders
    buying_power = float(account["buying_power"])
    if not PAPER:
        # Real money is cash only: never spend borrowed money, even if Alpaca offers it
        cash = float(account.get("cash") or 0)
        nmbp = float(account.get("non_marginable_buying_power") or cash)
        buying_power = max(0.0, min(buying_power, cash, nmbp))
    placed = 0
    for name, sym, sig in candidates:
        if placed >= slots:
            SCAN["skips"].append({"symbol": sym, "strategy": name,
                                  "why": f"signal, but no free slot ({len(bot_open) + placed}/{MAX_OPEN_POSITIONS} open, {used + placed}/{MAX_TRADES_PER_DAY} trades used)"})
            continue
        order, why = build_order(sym, name, sig, buying_power, now)
        if not order:
            SCAN["skips"].append({"symbol": sym, "strategy": name, "why": why})
            continue
        if not PAPER:
            ok, why = spread_ok(sym)
            if not ok:
                SCAN["skips"].append({"symbol": sym, "strategy": name, "why": why})
                continue
        try:
            res = alpaca("POST", "/v2/orders", json=order)
        except Exception as e:
            sheet_log("ERROR", message=f"Order failed for {sym}: {e}")
            SCAN["skips"].append({"symbol": sym, "strategy": name, "why": f"Alpaca refused the order: {str(e)[:80]}"})
            continue
        placed += 1
        SCAN["placed"].append({"symbol": sym, "strategy": name, "why": sig["why"]})
        buying_power -= float(order["qty"]) * float(order["limit_price"])
        sheet_log("ENTRY", strategy=name, symbol=sym, qty=int(order["qty"]),
                  entry=float(order["limit_price"]), stop=float(order["stop_loss"]["stop_price"]),
                  target=float(order["take_profit"]["limit_price"]), reason=sig["why"],
                  order_id=res.get("id", ""))
    SCAN["status"] = (f"Placed {placed} order{'s' if placed != 1 else ''}" if placed
                      else "Signals found, but all were skipped (see why)")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        traceback.print_exc()
        sheet_log("ERROR", message=str(e)[:500])
        SCAN["status"] = "Error: " + str(e)[:120]
        send_scan()
        sys.exit(1)
    send_scan()
