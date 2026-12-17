#!/usr/bin/env python3
"""
Bolt-style setup paper-trading bot (no real money, no orders placed).

Runs during market hours, watches 5-minute bars, and logs every signal of three strategies:
  A        - rejection at a key level (premarket high/low or morning-move Fib 0%), both directions
  A+mkt    - same signal, but only shorts when QQQ is below its VWAP and longs when above
  Control  - dumb baseline: at 10:15 ET, trade in the direction of the move since the 9:30 open

Each trade gets a stop (just past the signal candle) and a target (next level, or 1.5R), like the
TradingView script. For live runs it also records an at-the-money option (nearest expiry):
its ASK at entry and BID at exit, so the option return is a realistic "what you'd have paid/received".

Modes:
  python bot.py live              -> run today's session (used by the scheduled GitHub Action)
  python bot.py replay            -> replay the most recent finished session (test, no options)
  python bot.py replay 2026-12-08 -> replay a specific date
"""
import csv
import os
import sys
import time
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
TICKERS = ["NVDA", "TSLA", "AMD", "META", "AMZN", "AAPL", "MU", "JPM"]
MARKET = "QQQ"
STRATEGIES = ["A", "A+mkt", "Control"]

# Strategy variants. The live bot runs LIVE_VARIANTS (+ Control); the backtest runs TEST_VARIANTS (+ Control).
#   mkt:   None = no market filter, "vwap" = QQQ above/below its VWAP on this bar,
#          "steady" = QQQ on the same side of its VWAP for the last 3 bars
#   start: earliest entry time      stop: "candle" (just past the signal candle) or "atr" (0.5 x avg 5-min range further)
#   vol:   rejection candle volume must be at least this many times the stock's average of its previous bars today
LIVE_VARIANTS = {"A": {}, "A+mkt": {"mkt": "vwap"}}
TEST_VARIANTS = {
    "A": {},
    "A+mkt": {"mkt": "vwap"},
    "V1 late": {"mkt": "vwap", "start": dtime(10, 30)},
    "V2 wide": {"mkt": "vwap", "stop": "atr"},
    "V3 steady": {"mkt": "steady"},
    "V4 volume": {"mkt": "vwap", "vol": 1.5},
    "V5 late+wide+steady": {"mkt": "steady", "start": dtime(10, 30), "stop": "atr"},
}
ATR_MULT = 0.5

DATA = "https://data.alpaca.markets"
TRADING = "https://paper-api.alpaca.markets"
HEADERS = {
    "APCA-API-KEY-ID": os.environ.get("APCA_API_KEY_ID", ""),
    "APCA-API-SECRET-KEY": os.environ.get("APCA_API_SECRET_KEY", ""),
}

# Settings (same defaults as the TradingView script)
FIB_START, FIB_END = dtime(9, 30), dtime(10, 0)
ENTRY_START, ENTRY_END = dtime(10, 0), dtime(12, 45)
CONTROL_BAR = dtime(10, 10)          # control enters at the close of the 10:10-10:15 bar
MAX_TRADES = 2                       # per strategy, per ticker, per day
STOP_BUF_PCT = 0.03                  # stop buffer past the signal candle, in %
MIN_RR = 1.0                         # target level must be at least this many R away
FALLBACK_R = 1.5                     # otherwise target = 1.5R
BAR = timedelta(minutes=5)

TRADES_CSV = "trades.csv"
FIELDS = ["date", "strategy", "ticker", "direction", "entry_time", "entry", "stop", "target",
          "exit_time", "exit", "exit_reason", "R", "option", "opt_entry_ask", "opt_exit_bid", "opt_return",
          "opt_late", "paper"]
LATE = timedelta(minutes=3)          # option price looked up more than this after entry = not reliable
PAPER_STRATEGY = "A+mkt"             # the one strategy that places real paper orders
RISK_PER_TRADE = float(os.environ.get("RISK_PER_TRADE", "20"))   # dollars risked per paper trade
PAPER_CSV = "paper_daily.csv"


# ───────────────────────── API helpers ─────────────────────────
def api_get(url, params=None):
    for attempt in range(5):
        r = requests.get(url, headers=HEADERS, params=params, timeout=30)
        if r.status_code == 429:                       # rate limited: back off
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"{r.status_code} from {url}: {r.text[:300]}")
        return r.json()
    raise RuntimeError(f"Rate limited too many times: {url}")


def get_bars(symbols, start, end, feed):
    """5-minute bars per symbol, as dicts with ET bar-start times."""
    out = {s: [] for s in symbols}
    token = None
    while True:
        p = {"symbols": ",".join(symbols), "timeframe": "5Min", "start": start.isoformat(),
             "end": end.isoformat(), "feed": feed, "limit": 10000, "adjustment": "raw", "sort": "asc"}
        if token:
            p["page_token"] = token
        j = api_get(f"{DATA}/v2/stocks/bars", p)
        for sym, rows in (j.get("bars") or {}).items():
            for b in rows:
                t = datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)
                out[sym].append({"t": t, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"]})
        token = j.get("next_page_token")
        if not token:
            return out


def get_premarket(day):
    """Premarket high/low per symbol from consolidated (SIP) data, 4:00-9:30 ET."""
    start = datetime.combine(day, dtime(4, 0), ET)
    end = datetime.combine(day, dtime(9, 30), ET)
    bars = get_bars(TICKERS + [MARKET], start, end, "sip")
    return {s: (max(b["h"] for b in bl), min(b["l"] for b in bl)) if bl else (None, None)
            for s, bl in bars.items()}


def get_calendar(start, end):
    return api_get(f"{TRADING}/v2/calendar", {"start": start.isoformat(), "end": end.isoformat()})


def pick_option(sym, price, is_call, today):
    """At-the-money option at the nearest expiration (0DTE if it exists)."""
    p = {"underlying_symbols": sym, "type": "call" if is_call else "put", "status": "active",
         "expiration_date_gte": today.isoformat(),
         "expiration_date_lte": (today + timedelta(days=10)).isoformat(),
         "strike_price_gte": f"{price * 0.95:.2f}", "strike_price_lte": f"{price * 1.05:.2f}",
         "limit": 1000}
    cs = api_get(f"{TRADING}/v2/options/contracts", p).get("option_contracts") or []
    if not cs:
        return None
    exp = min(c["expiration_date"] for c in cs)
    cs = [c for c in cs if c["expiration_date"] == exp]
    return min(cs, key=lambda c: abs(float(c["strike_price"]) - price))["symbol"]


def option_quote(symbol):
    j = api_get(f"{DATA}/v1beta1/options/quotes/latest", {"symbols": symbol, "feed": "indicative"})
    return (j.get("quotes") or {}).get(symbol)


# ───────────────────────── Strategy engine ─────────────────────────
class TickerState:
    def __init__(self, pm_high, pm_low):
        self.pmH, self.pmL = pm_high, pm_low
        self.aH = self.aL = None
        self.aHi = self.aLi = None
        self.n = 0                      # bar counter
        self.open930 = None
        self.pv = self.vol = 0.0        # for VWAP
        self.vwap = None
        self.open_trades = {}           # strategy -> trade dict
        self.count = {}
        self.ranges, self.vols, self.sides = [], [], []   # this session's bar ranges, volumes, side of VWAP

    def fib(self):
        if self.aH is None:
            return None
        down = self.aHi < self.aLi                       # high came first -> move was down
        f0, f100 = (self.aL, self.aH) if down else (self.aH, self.aL)
        return {"f0": f0, "f382": f0 + (f100 - f0) * 0.382, "f50": f0 + (f100 - f0) * 0.5,
                "f618": f0 + (f100 - f0) * 0.618, "f100": f100}


def rej_down(b, x):
    return x is not None and b["h"] >= x and b["c"] < x and b["c"] < b["o"]


def rej_up(b, x):
    return x is not None and b["l"] <= x and b["c"] > x and b["c"] > b["o"]


class Engine:
    def __init__(self, day, premarket, force_exit, on_open=None, on_close=None, variants=None):
        self.variants = variants or LIVE_VARIANTS
        self.day = day
        self.force_exit = force_exit          # bar START time at whose close everything is exited
        self.state = {s: TickerState(*premarket.get(s, (None, None))) for s in TICKERS + [MARKET]}
        self.on_open, self.on_close = on_open, on_close
        self.closed = []

    def process(self, sym, b):
        st = self.state[sym]
        t = b["t"].time()
        st.n += 1
        if st.open930 is None and t >= FIB_START:
            st.open930 = b["o"]
        if t >= FIB_START:                                   # regular-session VWAP
            tp = (b["h"] + b["l"] + b["c"]) / 3
            st.pv += tp * b["v"]
            st.vol += b["v"]
            st.vwap = st.pv / st.vol if st.vol else b["c"]
            st.prev_ranges, st.prev_vols = st.ranges[-14:], st.vols[-12:]   # previous bars only
            st.ranges.append(b["h"] - b["l"])
            st.vols.append(b["v"])
            st.sides.append(1 if b["c"] > st.vwap else -1 if b["c"] < st.vwap else 0)
        if FIB_START <= t < FIB_END:                         # build the morning-move range
            if st.aH is None or b["h"] > st.aH:
                st.aH, st.aHi = b["h"], st.n
            if st.aL is None or b["l"] < st.aL:
                st.aL, st.aLi = b["l"], st.n
            return
        if sym == MARKET:
            return

        # 1) exits for trades opened on earlier bars (stop checked first = conservative)
        for strat, tr in list(st.open_trades.items()):
            risk = abs(tr["entry"] - tr["stop"])
            px, reason = None, None
            if tr["dir"] == 1:
                if b["l"] <= tr["stop"]:
                    px, reason = tr["stop"], "stop"
                elif b["h"] >= tr["target"]:
                    px, reason = tr["target"], "target"
            else:
                if b["h"] >= tr["stop"]:
                    px, reason = tr["stop"], "stop"
                elif b["l"] <= tr["target"]:
                    px, reason = tr["target"], "target"
            if px is None and t >= self.force_exit:
                px, reason = b["c"], "end of day"
            if px is not None:
                self._close(sym, strat, tr, px, b["t"] + BAR, reason, risk)

        # 2) entries
        if t < ENTRY_START:
            return
        f = st.fib()
        a_long = rej_up(b, st.pmL) or (f is not None and rej_up(b, f["f0"]))
        a_short = rej_down(b, st.pmH) or (f is not None and rej_down(b, f["f0"]))
        mkt = self.state[MARKET]
        mkt_up = mkt.vwap is not None and mkt.last_close is not None and mkt.last_close > mkt.vwap
        mkt_dn = mkt.vwap is not None and mkt.last_close is not None and mkt.last_close < mkt.vwap
        steady_up = len(mkt.sides) >= 3 and all(x == 1 for x in mkt.sides[-3:])
        steady_dn = len(mkt.sides) >= 3 and all(x == -1 for x in mkt.sides[-3:])
        pv = getattr(st, "prev_vols", [])
        vol_ratio = b["v"] / (sum(pv) / len(pv)) if len(pv) >= 3 and sum(pv) > 0 else None

        wants = {}
        for name, v in self.variants.items():
            if not (v.get("start", ENTRY_START) <= t < ENTRY_END):
                continue
            if v.get("vol") and vol_ratio is not None and vol_ratio < v["vol"]:
                continue
            m = v.get("mkt")
            ok_long = m is None or (m == "vwap" and mkt_up) or (m == "steady" and steady_up)
            ok_short = m is None or (m == "vwap" and mkt_dn) or (m == "steady" and steady_dn)
            if a_long and ok_long:
                wants[name] = 1
            elif a_short and ok_short:
                wants[name] = -1
        if t == CONTROL_BAR and st.open930 is not None and b["c"] != st.open930:
            wants["Control"] = 1 if b["c"] > st.open930 else -1

        levels = [st.pmH, st.pmL] + (list(f.values()) if f else [])
        levels = [x for x in levels if x is not None]
        pr = getattr(st, "prev_ranges", [])
        atr = sum(pr) / len(pr) if pr else 0.0
        for strat, d in wants.items():
            if strat in st.open_trades or st.count.get(strat, 0) >= MAX_TRADES:
                continue
            entry = b["c"]
            buf = entry * STOP_BUF_PCT / 100
            if self.variants.get(strat, {}).get("stop") == "atr":
                buf = max(buf, ATR_MULT * atr)
            stop = b["l"] - buf if d == 1 else b["h"] + buf
            risk = abs(entry - stop)
            if risk <= 0:
                continue
            target = None
            if strat != "Control":
                cands = [x for x in levels if (x >= entry + risk * MIN_RR if d == 1 else x <= entry - risk * MIN_RR)]
                if cands:
                    target = min(cands) if d == 1 else max(cands)
            if target is None:
                target = entry + d * risk * FALLBACK_R
            tr = {"dir": d, "entry": entry, "stop": stop, "target": target,
                  "entry_time": b["t"] + BAR, "option": None, "opt_entry_ask": None}
            st.open_trades[strat] = tr
            st.count[strat] = st.count.get(strat, 0) + 1
            log(f"OPEN  {strat:7} {sym:5} {'LONG ' if d == 1 else 'SHORT'} @ {entry:.2f}  "
                f"stop {stop:.2f}  target {target:.2f}")
            if self.on_open:
                self.on_open(sym, strat, tr)

    def _close(self, sym, strat, tr, px, when, reason, risk):
        r = (px - tr["entry"]) / risk if tr["dir"] == 1 else (tr["entry"] - px) / risk
        tr.update({"exit": px, "exit_time": when, "exit_reason": reason, "R": r})
        del self.state[sym].open_trades[strat]
        if self.on_close:
            self.on_close(sym, strat, tr)
        log(f"CLOSE {strat:7} {sym:5} {reason:10} R = {r:+.2f}")
        self.closed.append((sym, strat, tr))

    def feed(self, sym, b):
        self.process(sym, b)
        self.state[sym].last_close = b["c"]

    def close_all(self, last_bars):
        for sym in TICKERS:
            st = self.state[sym]
            for strat, tr in list(st.open_trades.items()):
                lb = last_bars.get(sym)
                if lb:
                    self._close(sym, strat, tr, lb["c"], lb["t"] + BAR, "end of day",
                                abs(tr["entry"] - tr["stop"]))


TickerState.last_close = None


def feed_in_order(engine, bars_by_sym, done, now=None):
    """Feed completed, unseen bars in time order; QQQ first at each timestamp."""
    items = []
    for sym, bl in bars_by_sym.items():
        for b in bl:
            if (now is None or b["t"] + BAR <= now) and (sym, b["t"]) not in done:
                items.append((b["t"], 0 if sym == MARKET else 1, sym, b))
    for _, _, sym, b in sorted(items, key=lambda x: (x[0], x[1], x[2])):
        done.add((sym, b["t"]))
        engine.feed(sym, b)


# ───────────────────────── Logging ─────────────────────────
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")


def notify(title, msg):
    """Phone push via the free ntfy app (only if NTFY_TOPIC is set). Never breaks the bot."""
    if not NTFY_TOPIC:
        return
    try:
        requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=msg.encode("utf-8"),
                      headers={"Title": title.encode("utf-8")}, timeout=10)
    except Exception as e:
        print(f"notify failed: {e}", flush=True)


QUIET = False


def log(msg):
    if QUIET:
        return
    print(f"[{datetime.now(ET):%H:%M:%S}] {msg}", flush=True)


def migrate_csv():
    """If trades.csv was written by an older version (fewer columns), rewrite it with the new header."""
    if not os.path.exists(TRADES_CSV):
        return
    with open(TRADES_CSV) as fh:
        r = csv.DictReader(fh)
        if r.fieldnames == FIELDS:
            return
        rows = list(r)
    with open(TRADES_CSV, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        for row in rows:
            # Dec 10, 2026: the bot was started by hand ~10:20, so option prices for earlier entries were looked up late
            if row.get("date") == "2026-12-10" and row.get("entry_time", "99") <= "10:20":
                row["opt_late"] = "yes"
            w.writerow({k: row.get(k, "") for k in FIELDS})


def write_row(sym, strat, tr):
    migrate_csv()
    new = not os.path.exists(TRADES_CSV)
    with open(TRADES_CSV, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        if new:
            w.writeheader()
        ask, bid = tr.get("opt_entry_ask"), tr.get("opt_exit_bid")
        w.writerow({
            "date": tr["entry_time"].date().isoformat(), "strategy": strat, "ticker": sym,
            "direction": "Long" if tr["dir"] == 1 else "Short",
            "entry_time": f"{tr['entry_time']:%H:%M}", "entry": f"{tr['entry']:.2f}",
            "stop": f"{tr['stop']:.2f}", "target": f"{tr['target']:.2f}",
            "exit_time": f"{tr['exit_time']:%H:%M}", "exit": f"{tr['exit']:.2f}",
            "exit_reason": tr["exit_reason"], "R": f"{tr['R']:.2f}",
            "option": tr.get("option") or "",
            "opt_entry_ask": f"{ask:.2f}" if ask else "", "opt_exit_bid": f"{bid:.2f}" if bid is not None else "",
            "opt_return": f"{bid / ask - 1:.3f}" if ask and bid is not None else "",
            "opt_late": "yes" if tr.get("opt_late") else "",
            "paper": tr.get("paper", ""),
        })


def summary_table(rows):
    lines = ["| Strategy | Direction | Trades | Win % | Avg R | Avg option return |",
             "|---|---|---|---|---|---|"]
    for strat in STRATEGIES:
        for d in ["Long", "Short", "All"]:
            sel = [r for r in rows if r["strategy"] == strat and (d == "All" or r["direction"] == d)]
            if not sel:
                continue
            rs = [float(r["R"]) for r in sel]
            opts = [float(r["opt_return"]) for r in sel if r.get("opt_return") and r.get("opt_late") != "yes"]
            win = 100 * sum(1 for x in rs if x > 0) / len(rs)
            opt = f"{100 * sum(opts) / len(opts):+.0f}% ({len(opts)})" if opts else "-"
            lines.append(f"| {strat} | {d} | {len(rs)} | {win:.0f}% | {sum(rs) / len(rs):+.2f} | {opt} |")
    return "\n".join(lines)


def write_summary():
    if not os.path.exists(TRADES_CSV):
        return
    with open(TRADES_CSV) as fh:
        rows = list(csv.DictReader(fh))
    text = f"## All trades logged so far ({len(rows)})\n\n" + summary_table(rows) + "\n"
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as fh:
            fh.write(text)


# ───────────────────────── Paper orders (A+mkt only, shares) ─────────────────────────
def api_send(method, url, body=None):
    r = requests.request(method, url, headers=HEADERS, json=body, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
    return r.json() if r.text else {}


def paper_open(sym, tr):
    """Market order with a bracket (stop + target) so Alpaca exits the instant either is hit."""
    try:
        d = tr["dir"]
        risk = abs(tr["entry"] - tr["stop"])
        qty = int(RISK_PER_TRADE // risk)
        wanted = qty
        acct = api_get(f"{TRADING}/v2/account")
        bp = float(acct.get("buying_power", 0))
        price = tr["entry"]
        if qty * price > bp * 0.95:                       # not enough buying power: shrink to fit
            qty = int(bp * 0.95 // price)
        if qty < 1:
            tr["paper"] = "skipped: buying power" if wanted >= 1 else "skipped: stop too wide for $%d risk" % RISK_PER_TRADE
            log(f"      paper order skipped for {sym}: risk ${risk:.2f}/share or buying power ${bp:,.0f} too small")
            notify(f"PAPER SKIPPED {sym}", f"Not enough buying power (${bp:,.0f}) or risk too large")
            return
        order = {"symbol": sym, "qty": str(qty), "side": "buy" if d == 1 else "sell", "type": "market",
                 "time_in_force": "day", "order_class": "bracket",
                 "take_profit": {"limit_price": f"{tr['target']:.2f}"},
                 "stop_loss": {"stop_price": f"{tr['stop']:.2f}"}}
        o = api_send("POST", f"{TRADING}/v2/orders", order)
        tr["paper_qty"] = qty
        tr["paper"] = f"placed {qty} sh" if qty == wanted else f"shrunk {qty} sh (wanted {wanted})"
        log(f"      PAPER {'BUY' if d == 1 else 'SHORT'} {qty} {sym} (order {o.get('id', '')[:8]})")
        notify(f"PAPER {'BUY' if d == 1 else 'SHORT'} {qty} {sym}",
               f"Bracket: stop {tr['stop']:.2f} / target {tr['target']:.2f} | risk ~${qty * risk:.0f}")
    except Exception as e:
        if "not allowed to short" in str(e):
            tr["paper"] = "skipped: shorting not allowed (equity under $2,000)"
            log(f"      paper short skipped for {sym}: account can't short below $2,000 equity")
            return
        tr["paper"] = "failed: " + str(e)[:60].replace(",", ";")
        log(f"      paper order failed for {sym}: {e}")
        notify(f"PAPER ORDER FAILED {sym}", str(e)[:200])


def paper_close_all():
    """End of day: cancel open orders and flatten every position."""
    try:
        api_send("DELETE", f"{TRADING}/v2/positions?cancel_orders=true")
        log("Paper account: closed all positions and cancelled open orders.")
        time.sleep(20)                                    # give the closing orders time to fill
    except Exception as e:
        log(f"Paper close-all failed: {e}")


def paper_day_report(day):
    """Day P&L from the account (equity vs. yesterday's close) and per-ticker P&L from today's fills."""
    try:
        acct = api_get(f"{TRADING}/v2/account")
        eq, last_eq = float(acct["equity"]), float(acct["last_equity"])
        fills, token = [], None
        while True:
            p = {"date": day.isoformat(), "page_size": 100}
            if token:
                p["page_token"] = token
            page = api_get(f"{TRADING}/v2/account/activities/FILL", p)
            if not page:
                break
            fills += page
            if len(page) < 100:
                break
            token = page[-1]["id"]
        per = {}
        for f in fills:
            amt = float(f["price"]) * float(f["qty"])
            per[f["symbol"]] = per.get(f["symbol"], 0.0) + (amt if f["side"] in ("sell", "sell_short") else -amt)
        detail = "; ".join(f"{s} {v:+.2f}" for s, v in sorted(per.items()))
        new = not os.path.exists(PAPER_CSV)
        with open(PAPER_CSV, "a", newline="") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(["date", "start_equity", "end_equity", "day_pnl", "fills", "by_ticker"])
            w.writerow([day.isoformat(), f"{last_eq:.2f}", f"{eq:.2f}", f"{eq - last_eq:.2f}", len(fills), detail])
        msg = f"Paper account ({PAPER_STRATEGY}, shares): {eq - last_eq:+.2f} today, equity ${eq:,.2f}"
        log(msg + (f" | {detail}" if detail else ""))
        return msg
    except Exception as e:
        log(f"Paper report failed: {e}")
        return None


def account_check():
    a = api_get(f"{TRADING}/v2/account")
    pos = api_get(f"{TRADING}/v2/positions")
    print(f"Equity:            ${float(a['equity']):,.2f}")
    print(f"Buying power:      ${float(a['buying_power']):,.2f}  (multiplier {a.get('multiplier')})")
    print(f"Shorting enabled:  {a.get('shorting_enabled')}")
    print(f"Account status:    {a.get('status')}  | trading blocked: {a.get('trading_blocked')}")
    print(f"Open positions:    {len(pos)}")
    print(f"Risk per trade:    ${RISK_PER_TRADE:.0f}")


def backtest(start, end):
    """Replay every trading day from start to end (stock results only, no options, no account limits)."""
    global QUIET
    from collections import defaultdict
    cal = [c for c in get_calendar(start, end)]
    if not cal:
        print("No trading days in that range.")
        return
    print(f"Backtesting {len(cal)} trading days: {cal[0]['date']} to {cal[-1]['date']}", flush=True)
    by_month = defaultdict(list)
    for c in cal:
        by_month[c["date"][:7]].append(c)
    rows = []
    QUIET = True
    for month, days in sorted(by_month.items()):
        d0, d1 = date.fromisoformat(days[0]["date"]), date.fromisoformat(days[-1]["date"])
        try:
            bars = get_bars(TICKERS + [MARKET], datetime.combine(d0, dtime(4, 0), ET),
                            datetime.combine(d1, dtime(16, 0), ET), "sip")
        except Exception as e:
            print(f"{month}: data error, skipped ({e})", flush=True)
            continue
        per_day = defaultdict(lambda: defaultdict(list))
        for sym, bl in bars.items():
            for b in bl:
                per_day[b["t"].date()][sym].append(b)
        n_month = 0
        for c in days:
            d = date.fromisoformat(c["date"])
            close_t = dtime.fromisoformat(c["close"])
            day_bars = per_day.get(d, {})
            pm, reg = {}, {}
            for sym in TICKERS + [MARKET]:
                bl = day_bars.get(sym, [])
                pre = [b for b in bl if dtime(4, 0) <= b["t"].time() < dtime(9, 30)]
                pm[sym] = (max(b["h"] for b in pre), min(b["l"] for b in pre)) if pre else (None, None)
                reg[sym] = [b for b in bl if dtime(9, 30) <= b["t"].time() < close_t]
            q = reg.get(MARKET) or []
            mkt_day = "" if not q else ("Up" if q[-1]["c"] > q[0]["o"] else "Down")
            force = (datetime.combine(d, close_t) - timedelta(minutes=15)).time()
            eng = Engine(d, pm, force, variants=TEST_VARIANTS)
            feed_in_order(eng, reg, set())
            eng.close_all({s: bl[-1] for s, bl in reg.items() if bl})
            for sym, strat, tr in eng.closed:
                rows.append({"date": d.isoformat(), "strategy": strat, "ticker": sym,
                             "direction": "Long" if tr["dir"] == 1 else "Short",
                             "entry_time": f"{tr['entry_time']:%H:%M}", "entry": f"{tr['entry']:.2f}",
                             "stop": f"{tr['stop']:.2f}", "target": f"{tr['target']:.2f}",
                             "exit_time": f"{tr['exit_time']:%H:%M}", "exit": f"{tr['exit']:.2f}",
                             "exit_reason": tr["exit_reason"], "R": f"{tr['R']:.2f}", "market_day": mkt_day})
                n_month += 1
        print(f"{month}: {len(days)} days, {n_month} trades", flush=True)
    QUIET = False
    if not rows:
        print("No trades.")
        return
    name = f"backtest_{cal[0]['date']}_to_{cal[-1]['date']}.csv"
    with open(name, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    names = list(TEST_VARIANTS) + ["Control"]

    def avg(rs):
        return sum(rs) / len(rs) if rs else None

    def cell(rs, se=False):
        if not rs:
            return "-"
        m = avg(rs)
        if se and len(rs) > 1:
            sd = (sum((x - m) ** 2 for x in rs) / (len(rs) - 1)) ** 0.5
            return f"{m:+.3f}R ± {2 * sd / len(rs) ** 0.5:.3f} ({len(rs)})"
        return f"{m:+.3f}R ({len(rs)})"

    def pick(strat, cond=lambda r: True):
        return [float(r["R"]) for r in rows if r["strategy"] == strat and cond(r)]

    lines = ["| Strategy | Trades | Win % | Avg R | BUILD 2024-25 | CHECK 2026 (± = noise range) |", "|---|---|---|---|---|---|"]
    for n in names:
        rs = pick(n)
        if not rs:
            continue
        lines.append(f"| {n} | {len(rs)} | {100 * sum(x > 0 for x in rs) / len(rs):.0f}% | {avg(rs):+.3f}R | "
                     f"{cell(pick(n, lambda r: r['date'] < '2026'))} | {cell(pick(n, lambda r: r['date'] >= '2026'), se=True)} |")
    lines += ["", "| Strategy | Longs | Shorts | Market up days | Market down days |", "|---|---|---|---|---|"]
    for n in names:
        if pick(n):
            lines.append(f"| {n} | {cell(pick(n, lambda r: r['direction'] == 'Long'))} | {cell(pick(n, lambda r: r['direction'] == 'Short'))} | "
                         f"{cell(pick(n, lambda r: r['market_day'] == 'Up'))} | {cell(pick(n, lambda r: r['market_day'] == 'Down'))} |")
    years = sorted({r["date"][:4] for r in rows})
    lines += ["", "| Strategy | " + " | ".join(years) + " |", "|---|" + "---|" * len(years)]
    for n in names:
        if pick(n):
            lines.append(f"| {n} | " + " | ".join(cell(pick(n, lambda r, y=y: r["date"][:4] == y)) for y in years) + " |")
    text = (f"## Variant backtest {cal[0]['date']} to {cal[-1]['date']} ({len(cal)} days, {len(rows)} trades)\n\n"
            "Stock results in R per trade (number of trades in brackets). No options, no slippage, no buying-power limits.\n"
            "Judge a change on BUILD first; it only counts if CHECK 2026 agrees.\n\n" + "\n".join(lines) + "\n")
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as fh:
            fh.write(text)


# ───────────────────────── Modes ─────────────────────────
def live():
    now = datetime.now(ET)
    today = now.date()
    cal = get_calendar(today, today)
    if not cal or cal[0]["date"] != today.isoformat():
        log("Market closed today. Nothing to do.")
        return
    if not (dtime(9, 54) <= now.time() <= dtime(11, 0)):
        log(f"Started at {now:%H:%M} ET, outside the 9:54-11:00 start window. Exiting.")
        return
    close_t = dtime.fromisoformat(cal[0]["close"])
    force = (datetime.combine(today, close_t) - timedelta(minutes=15)).time()   # 15:45 bar -> exit 15:50
    stop_at = datetime.combine(today, force, ET) + timedelta(minutes=6, seconds=30)

    while datetime.now(ET) < datetime.combine(today, dtime(9, 55), ET):
        time.sleep(15)
    pm = get_premarket(today)
    log("Premarket levels: " + ", ".join(f"{s} {h:.2f}/{l:.2f}" for s, (h, l) in pm.items() if h))

    def on_open(sym, strat, tr):
        late = datetime.now(ET) - tr["entry_time"] > LATE
        tr["opt_late"] = late
        if strat == PAPER_STRATEGY and not late:
            paper_open(sym, tr)
        elif strat == PAPER_STRATEGY:
            tr["paper"] = "skipped: late"
            log("      paper order skipped: signal is from before the bot started")
        try:
            tr["option"] = pick_option(sym, tr["entry"], tr["dir"] == 1, today)
            q = option_quote(tr["option"]) if tr["option"] else None
            tr["opt_entry_ask"] = q.get("ap") if q and q.get("ap") else None
            log(f"      option {tr['option']} ask {tr['opt_entry_ask']}")
        except Exception as e:
            log(f"      option lookup failed: {e}")
        side = "LONG" if tr["dir"] == 1 else "SHORT"
        opt = f"\nOption {tr['option']} ask {tr['opt_entry_ask']}" if tr.get("option") else ""
        notify(f"OPEN {strat} {sym} {side}",
               f"Entry {tr['entry']:.2f} | stop {tr['stop']:.2f} | target {tr['target']:.2f}{opt}")

    def on_close(sym, strat, tr):
        try:
            if tr.get("option"):
                q = option_quote(tr["option"])
                tr["opt_exit_bid"] = q.get("bp") if q else None
        except Exception as e:
            log(f"      option quote failed: {e}")
        write_row(sym, strat, tr)
        ask, bid = tr.get("opt_entry_ask"), tr.get("opt_exit_bid")
        opt = f" | option {bid / ask - 1:+.0%}" if ask and bid is not None else ""
        mark = "WIN" if tr["R"] > 0 else "LOSS"
        notify(f"{mark} {strat} {sym} {tr['R']:+.2f}R", f"{tr['exit_reason']} at {tr['exit']:.2f}{opt}")

    eng = Engine(today, pm, force, on_open, on_close)
    done = set()
    session_start = datetime.combine(today, dtime(9, 30), ET)
    last = {}
    while datetime.now(ET) < stop_at:
        try:
            now = datetime.now(ET)
            bars = get_bars(TICKERS + [MARKET], session_start, now, "iex")
            for s, bl in bars.items():
                if bl:
                    last[s] = bl[-1]
            feed_in_order(eng, bars, done, now)
        except Exception as e:
            log(f"Data error (will retry next bar): {e}")
        nxt = datetime.now(ET)
        wait = (BAR.total_seconds() - (nxt.minute % 5) * 60 - nxt.second) + 20   # 20s after each bar closes
        left = (stop_at - nxt).total_seconds()
        time.sleep(max(1, min(max(10, wait), left)))
    paper_close_all()
    eng.close_all(last)
    log(f"Done for the day: {len(eng.closed)} trades closed.")
    lines = []
    for strat in STRATEGIES:
        rs = [tr["R"] for _, s_, tr in eng.closed if s_ == strat]
        if rs:
            lines.append(f"{strat}: {len(rs)} trades, {sum(1 for r in rs if r > 0)} wins, total {sum(rs):+.1f}R")
    paper = paper_day_report(today)
    if paper:
        lines.append(paper)
    notify(f"Day done: {len(eng.closed)} trades", "\n".join(lines) or "No trades today.")


def replay(day=None):
    if day is None:
        today = datetime.now(ET).date()
        cal = get_calendar(today - timedelta(days=10), today)
        sessions = [c for c in cal if date.fromisoformat(c["date"]) < today
                    or datetime.now(ET).time() > dtime(16, 30)]
        c = sessions[-1]
    else:
        cal = get_calendar(day, day)
        if not cal or cal[0]["date"] != day.isoformat():
            log(f"{day} was not a trading day.")
            return
        c = cal[0]
    d = date.fromisoformat(c["date"])
    close_t = dtime.fromisoformat(c["close"])
    force = (datetime.combine(d, close_t) - timedelta(minutes=15)).time()
    log(f"Replaying {d} (test only: nothing is written to trades.csv, no option prices)")
    pm = get_premarket(d)
    bars = get_bars(TICKERS + [MARKET], datetime.combine(d, dtime(9, 30), ET),
                    datetime.combine(d, close_t, ET), "sip")
    log(f"Got bars for {sum(1 for v in bars.values() if v)} of {len(bars)} symbols")
    eng = Engine(d, pm, force)
    feed_in_order(eng, bars, set())
    eng.close_all({s: bl[-1] for s, bl in bars.items() if bl})
    rows = [{"strategy": st, "direction": "Long" if tr["dir"] == 1 else "Short", "R": tr["R"], "opt_return": ""}
            for _, st, tr in eng.closed]
    print(f"\nReplay of {d}: {len(rows)} trades\n" + (summary_table(rows) if rows else "No trades."))


if __name__ == "__main__":
    if not HEADERS["APCA-API-KEY-ID"]:
        sys.exit("Missing APCA_API_KEY_ID / APCA_API_SECRET_KEY (set them as GitHub secrets).")
    mode = sys.argv[1] if len(sys.argv) > 1 else "live"
    if mode == "account":
        account_check()
    elif mode == "ping":
        if not NTFY_TOPIC:
            sys.exit("NTFY_TOPIC secret is not set.")
        notify("Paper bot test", "Notifications are working. First real alerts after 10:00 AM ET on a trading day.")
        print("Test notification sent.")
    elif mode == "backtest":
        arg = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else "2024-01-01:" + date.today().isoformat()
        a, b = arg.split(":")
        end = min(date.fromisoformat(b), datetime.now(ET).date() - timedelta(days=1))   # finished days only
        backtest(date.fromisoformat(a), end)
    elif mode == "replay":
        replay(date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] else None)
    else:
        live()
        write_summary()
