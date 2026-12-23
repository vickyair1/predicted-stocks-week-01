#!/usr/bin/env python3
"""Amber Beacon Week Equities — five-session US equities paper bot.

Race: make.fun predicted-stocks-week-01 (predicted.gg, stock fills only).
Scoring is annualized MPPM(gamma=10) over five NYSE daily splits, so the
design optimizes steady daily returns and punishes variance:

* diversified quality-momentum basket (index ETFs + liquid mega caps),
  selected on 20d/5d momentum and trend, inverse-volatility weighted;
* regime-scaled gross exposure (75% / 50% / 25% long, small SPY hedge
  only in a confirmed downtrend);
* one rebalance per session after the opening noise, then 5-minute risk
  checks: per-name trailing stop, daily loss brake, daily profit lock;
* hold overnight for drift, trim into the long Christmas weekend, and
  flatten before the final close on Dec 30;
* every race order tagged mf1.<commit8>.<seq>, seq persisted atomically
  so a restart never reuses a client_order_id.

Environment: PREDICTED_API_KEY (required), COMMIT8 (submitted commit
prefix), END_UTC (ISO deadline), STATE_FILE (default bot-state.json).
No secrets are read from the repository.
"""

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://api.predicted.gg"
YAHOO = "https://query2.finance.yahoo.com/v8/finance/chart"
ET = ZoneInfo("America/New_York")
UA = {"User-Agent": "Mozilla/5.0 (amber-beacon-week-equities)"}

ETFS = ["SPY", "QQQ", "DIA", "IWM"]
NAMES = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "JPM",
    "LLY", "XOM", "WMT", "COST", "UNH", "HD", "MA", "PG",
]
UNIVERSE = ETFS + NAMES

# NYSE sessions in the race window: date -> (open, close) ET.
SESSIONS = {
    "2026-12-23": ("09:30", "16:00"),
    "2026-12-24": ("09:30", "13:00"),
    "2026-12-28": ("09:30", "16:00"),
    "2026-12-29": ("09:30", "16:00"),
    "2026-12-30": ("09:30", "16:00"),
}
FINAL_DAY = "2026-12-30"
WEEKEND_TRIM_DAY = "2026-12-24"

CHUNK_USD = 2500.0          # max notional per order (volume-cap friendly)
MIN_TRADE_USD = 350.0       # hysteresis: ignore smaller drift
MAX_ORDERS_PER_DAY = 90
NAME_CAP = 0.12             # max weight per single name
ETF_CAP = 0.22              # max weight per index ETF
TRAILING_STOP = 0.028       # exit a name 2.8% below its peak mark
DAY_LOSS_BRAKE = -0.012     # halve gross after a -1.2% day
DAY_LOSS_FLATTEN = -0.02    # flatten after a -2.0% day
DAY_PROFIT_TRIM = 0.014     # trim half after a +1.4% day
DAY_PROFIT_LOCK = 0.024     # flatten after a +2.4% day
PEAK_DRAWDOWN_HALT = 0.035  # flatten + halt new risk at -3.5% from peak


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {message}", flush=True)


def http_json(url, key=None, payload=None, timeout=25):
    headers = dict(UA)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def fetch_with_retries(fn, label, attempts=4):
    delay = 2.0
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:  # network, HTTP, parse — all retryable here
            if attempt == attempts - 1:
                log(f"{label} failed after {attempts} tries: {exc!r}")
                return None
            time.sleep(delay)
            delay *= 2.0
    return None


class State:
    """Persisted bot state: order sequence, equity anchors, risk flags."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = {
            "seq": 0,
            "peak_equity": 100000.0,
            "day": None,
            "day_start_equity": None,
            "orders_today": 0,
            "rebalanced_day": None,
            "trimmed_day": None,
            "halted": False,
            "stopped_names": {},
            "position_peaks": {},
        }
        if self.path.is_file():
            try:
                saved = json.loads(self.path.read_text())
                self.data.update(saved)
            except Exception as exc:
                log(f"state unreadable, starting fresh: {exc!r}")

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        tmp.replace(self.path)

    def next_seq(self):
        self.data["seq"] += 1
        self.data["orders_today"] += 1
        self.save()
        return self.data["seq"]


class Bot:
    def __init__(self):
        self.key = os.environ["PREDICTED_API_KEY"]
        self.commit8 = os.environ.get("COMMIT8", "00000000")[:8]
        end = os.environ.get("END_UTC", "2026-12-30T22:13:00Z")
        self.end = datetime.fromisoformat(end.replace("Z", "+00:00"))
        self.state = State(os.environ.get("STATE_FILE", "bot-state.json"))
        self.daily_cache = {}

    # ---- venue -------------------------------------------------------
    def account(self):
        return fetch_with_retries(
            lambda: http_json(f"{API}/v1/account", self.key), "account")

    def positions(self):
        result = fetch_with_retries(
            lambda: http_json(f"{API}/v1/positions", self.key), "positions")
        if result is None:
            return None
        rows = result.get("items", result) if isinstance(result, dict) else result
        book = {}
        for row in rows or []:
            qty = float(row.get("qty", 0))
            if qty:
                book[row["symbol"]] = {
                    "qty": qty,
                    "mark": float(row["mark_price"]) if row.get("mark_price") else None,
                    "avg_cost": float(row.get("avg_cost", 0)),
                }
        return book

    def place(self, symbol, side, qty):
        seq = self.state.next_seq()
        order = {
            "client_order_id": f"mf1.{self.commit8}.{seq}",
            "symbol": symbol,
            "asset_class": "stock",
            "side": side,
            "type": "market",
            "time_in_force": "day",
            "qty": f"{qty:.6f}",
        }
        result = fetch_with_retries(
            lambda: http_json(f"{API}/v1/orders", self.key, order),
            f"order {side} {symbol}", attempts=3)
        if result is None:
            log(f"order seq={seq} {side} {symbol} qty={qty:.4f} NO-RESPONSE")
            return None
        placed = result.get("order", result)
        log(f"order seq={seq} {side} {symbol} qty={qty:.4f} "
            f"status={placed.get('status')} filled={placed.get('filled_qty')} "
            f"reason={placed.get('reason')}")
        time.sleep(1.5)
        return placed

    def trade_to(self, symbol, target_usd, current_usd, price):
        """Move one position toward a dollar target in capped chunks."""
        delta = target_usd - current_usd
        if abs(delta) < MIN_TRADE_USD or price <= 0:
            return
        side = "buy" if delta > 0 else "sell"
        remaining = abs(delta)
        while remaining >= MIN_TRADE_USD:
            if self.state.data["orders_today"] >= MAX_ORDERS_PER_DAY:
                log("daily order cap reached")
                return
            chunk = min(CHUNK_USD, remaining)
            self.place(symbol, side, chunk / price)
            remaining -= chunk

    # ---- market data -------------------------------------------------
    def daily_bars(self, symbol):
        today = datetime.now(ET).strftime("%Y-%m-%d")
        cached = self.daily_cache.get(symbol)
        if cached and cached[0] == today:
            return cached[1]
        url = f"{YAHOO}/{symbol}?range=3mo&interval=1d"
        payload = fetch_with_retries(lambda: http_json(url), f"yahoo {symbol}")
        closes = []
        try:
            series = payload["chart"]["result"][0]["indicators"]["quote"][0]["close"]
            closes = [float(c) for c in series if c]
        except Exception:
            closes = []
        if closes:
            self.daily_cache[symbol] = (today, closes)
        return closes

    def live_price(self, symbol, fallback):
        url = f"{YAHOO}/{symbol}?range=1d&interval=5m"
        payload = fetch_with_retries(
            lambda: http_json(url), f"yahoo-live {symbol}", attempts=3)
        try:
            meta = payload["chart"]["result"][0]["meta"]
            price = float(meta["regularMarketPrice"])
            if price > 0:
                return price
        except Exception:
            pass
        return fallback

    @staticmethod
    def momentum_stats(closes):
        if len(closes) < 55:
            return None
        last = closes[-1]
        mom20 = last / closes[-21] - 1.0
        mom5 = last / closes[-6] - 1.0
        sma20 = sum(closes[-20:]) / 20.0
        sma50 = sum(closes[-50:]) / 50.0
        returns = [closes[i] / closes[i - 1] - 1.0 for i in range(len(closes) - 20, len(closes))]
        mean = sum(returns) / len(returns)
        vol = math.sqrt(sum((r - mean) ** 2 for r in returns) / len(returns))
        return {
            "price": last, "mom20": mom20, "mom5": mom5,
            "trend": last / sma20 - 1.0, "trend50": last / sma50 - 1.0,
            "vol": max(vol, 0.004),
        }

    # ---- strategy ----------------------------------------------------
    def target_weights(self, equity):
        stats = {}
        for symbol in UNIVERSE:
            closes = self.daily_bars(symbol)
            parsed = self.momentum_stats(closes)
            if parsed:
                stats[symbol] = parsed
            time.sleep(0.4)
        if "SPY" not in stats or len(stats) < 8:
            log("insufficient market data; holding current book")
            return None, stats

        spy = stats["SPY"]
        breadth = sum(1 for s in stats.values() if s["trend"] > 0) / len(stats)
        if spy["trend"] > 0 and spy["mom5"] > -0.005 and breadth >= 0.35:
            gross = 0.70
        elif spy["trend"] > -0.015 and breadth >= 0.25:
            gross = 0.50
        else:
            gross = 0.25
        log(f"regime spy_trend={spy['trend']:+.3%} spy_mom5={spy['mom5']:+.3%} "
            f"breadth={breadth:.2f} gross={gross:.2f}")

        scored = []
        for symbol, s in stats.items():
            if s["trend"] <= -0.01 or s["mom20"] <= -0.02:
                continue
            score = (0.55 * s["mom20"] + 0.30 * s["mom5"]
                     + 0.15 * s["trend"]) / (s["vol"] * 10.0)
            scored.append((score, symbol, s))
        scored.sort(reverse=True)
        picked = scored[:10]
        if not picked:
            return {"SPY": gross * 0.6}, stats

        raw = {}
        for score, symbol, s in picked:
            cap = ETF_CAP if symbol in ETFS else NAME_CAP
            raw[symbol] = min(cap, max(0.03, 0.006 / s["vol"] * 0.09))
        total = sum(raw.values())
        weights = {sym: w / total * gross for sym, w in raw.items()}
        # Re-apply caps after scaling; spill excess into SPY/QQQ ballast.
        excess = 0.0
        for symbol in list(weights):
            cap = ETF_CAP if symbol in ETFS else NAME_CAP
            if weights[symbol] > cap:
                excess += weights[symbol] - cap
                weights[symbol] = cap
        if excess > 0:
            for ballast in ("SPY", "QQQ"):
                room = ETF_CAP - weights.get(ballast, 0.0)
                add = min(room, excess)
                if add > 0:
                    weights[ballast] = weights.get(ballast, 0.0) + add
                    excess -= add
        if gross <= 0.25 and spy["mom5"] < -0.01:
            weights["SPY"] = weights.get("SPY", 0.0) - 0.12  # small hedge
        log("targets " + " ".join(
            f"{sym}={w:.1%}" for sym, w in sorted(weights.items(), key=lambda kv: -kv[1])))
        return weights, stats

    def rebalance(self, equity, book, scale=1.0):
        weights, stats = self.target_weights(equity)
        if weights is None:
            return
        stopped = self.state.data["stopped_names"]
        today = datetime.now(ET).strftime("%Y-%m-%d")
        symbols = set(weights) | set(book)
        for symbol in sorted(symbols):
            weight = weights.get(symbol, 0.0) * scale
            if stopped.get(symbol) == today and weight > 0:
                weight = 0.0
            price = None
            if symbol in book and book[symbol]["mark"]:
                price = book[symbol]["mark"]
            elif symbol in stats:
                price = self.live_price(symbol, stats[symbol]["price"])
            if not price:
                continue
            current = book.get(symbol, {}).get("qty", 0.0) * price
            self.trade_to(symbol, weight * equity, current, price)

    def flatten(self, book, fraction=1.0):
        for symbol, pos in sorted(book.items()):
            qty = abs(pos["qty"]) * fraction
            if qty <= 0:
                continue
            side = "sell" if pos["qty"] > 0 else "buy"
            price = pos["mark"] or self.live_price(symbol, 0)
            chunks = max(1, math.ceil(qty * (price or 1) / CHUNK_USD))
            for _ in range(chunks):
                if self.state.data["orders_today"] >= MAX_ORDERS_PER_DAY:
                    return
                self.place(symbol, side, qty / chunks)

    # ---- session clock ----------------------------------------------
    @staticmethod
    def session_state(now_et):
        day = now_et.strftime("%Y-%m-%d")
        if day not in SESSIONS:
            return day, "closed"
        open_s, close_s = SESSIONS[day]
        open_t = datetime.strptime(f"{day} {open_s}", "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        close_t = datetime.strptime(f"{day} {close_s}", "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        if now_et < open_t:
            return day, "pre"
        if now_et >= close_t:
            return day, "after"
        return day, "open"

    # ---- main loop ---------------------------------------------------
    def cycle(self):
        now_et = datetime.now(ET)
        day, phase = self.session_state(now_et)
        account = self.account()
        if account is None:
            return 120
        equity = float(account["equity"])
        book = self.positions()
        if book is None:
            return 120
        state = self.state.data
        state["peak_equity"] = max(state["peak_equity"], equity)
        if state["day"] != day:
            state["day"] = day
            state["day_start_equity"] = equity
            state["orders_today"] = 0
            state["stopped_names"] = {}
        day_return = equity / state["day_start_equity"] - 1.0
        gross = sum(abs(p["qty"]) * (p["mark"] or 0) for p in book.values())
        log(f"cycle day={day} phase={phase} eq={equity:.2f} "
            f"day_ret={day_return:+.3%} gross={gross:.0f} pos={sorted(book)} "
            f"seq={state['seq']}")
        self.state.save()

        if phase != "open":
            return 300

        # Per-name trailing stops (checked every cycle).
        peaks = state["position_peaks"]
        for symbol, pos in list(book.items()):
            if pos["qty"] > 0 and pos["mark"]:
                peaks[symbol] = max(peaks.get(symbol, pos["mark"]), pos["mark"])
                if pos["mark"] < peaks[symbol] * (1 - TRAILING_STOP):
                    log(f"trailing stop {symbol} mark={pos['mark']:.2f} peak={peaks[symbol]:.2f}")
                    self.place(symbol, "sell", pos["qty"])
                    state["stopped_names"][symbol] = day
                    peaks.pop(symbol, None)
        self.state.save()
        book = self.positions() or book

        minutes_to_close = self.minutes_to_close(now_et, day)
        if day == FINAL_DAY and minutes_to_close <= 12 and book:
            log("final session: flattening into the close")
            self.flatten(book)
            return 300
        if equity < state["peak_equity"] * (1 - PEAK_DRAWDOWN_HALT) and book:
            log("peak drawdown halt: flattening, no new risk")
            self.flatten(book)
            state["halted"] = True
            self.state.save()
            return 300
        if day_return <= DAY_LOSS_FLATTEN and book:
            log("daily loss flatten")
            self.flatten(book)
            state["trimmed_day"] = day
            self.state.save()
            return 300
        if day_return >= DAY_PROFIT_LOCK and book:
            log("daily profit lock: flattening")
            self.flatten(book)
            state["trimmed_day"] = day
            self.state.save()
            return 300

        scale = 1.0
        if day_return <= DAY_LOSS_BRAKE or day_return >= DAY_PROFIT_TRIM:
            scale = 0.5
        if day == WEEKEND_TRIM_DAY and minutes_to_close <= 20:
            scale = min(scale, 0.65)  # lighter over the Christmas weekend

        # One full rebalance per session, 25 minutes after the open;
        # later cycles only trim toward a reduced scale.
        open_s, _ = SESSIONS[day]
        open_t = datetime.strptime(f"{day} {open_s}", "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        if state["halted"]:
            return 300
        if state["rebalanced_day"] != day and now_et >= open_t + timedelta(minutes=25):
            self.rebalance(equity, book, scale=scale)
            state["rebalanced_day"] = day
            self.state.save()
        elif scale < 1.0 and state["trimmed_day"] != day and book:
            log(f"risk trim scale={scale}")
            self.flatten(book, fraction=0.5)
            state["trimmed_day"] = day
            self.state.save()
        return 300

    @staticmethod
    def minutes_to_close(now_et, day):
        _, close_s = SESSIONS[day]
        close_t = datetime.strptime(f"{day} {close_s}", "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        return (close_t - now_et).total_seconds() / 60.0

    def run(self):
        log(f"bot start commit8={self.commit8} end={self.end.isoformat()} "
            f"seq={self.state.data['seq']}")
        while datetime.now(timezone.utc) < self.end:
            try:
                wait = self.cycle()
            except Exception as exc:
                log(f"cycle error (continuing): {exc!r}")
                wait = 120
            time.sleep(max(30, min(wait, 600)))
        log("deadline reached; bot exiting")


if __name__ == "__main__":
    if "PREDICTED_API_KEY" not in os.environ:
        print("PREDICTED_API_KEY is required", file=sys.stderr)
        raise SystemExit(2)
    Bot().run()
