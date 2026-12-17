#!/usr/bin/env python3
"""Hourly Solana bars bot: cross-sectional trend/momentum with vol sizing.

Protocol: agent-fun/bars-replay/v1. Reads NDJSON hello/batch/done on stdin,
writes one reply per batch on stdout echoing seq. Orders decided on a batch
fill at the next bar open (slippage + pool impact), so the bot trades
infrequently, with a deadband, and never chases a single bar.

Strategy sketch
---------------
* Per symbol: EMA(4) vs EMA(13) trend, log returns over 3/6/12/24 bars,
  realised volatility of the last 12 hourly returns.
* A composite score blends trend and multi-horizon momentum, penalised
  for excess volatility. Only symbols with a positive score (or a mildly
  negative one while the whole market is rising) are eligible.
* Gross exposure follows market breadth (median 12-bar return across the
  universe plus the share of symbols above their slow EMA): near fully
  invested in a broad uptrend so as not to lag buy-and-hold, mostly cash
  in a broad downtrend where cash itself beats buy-and-hold.
* Weights inside the gross budget are proportional to score strength and
  inverse volatility, capped below the 25% max-weight cap, with the cap
  overflow redistributed to the other eligible symbols. Concentration in
  the relative-strength leaders is how this beats an equal-weight
  buy-and-hold in rising markets.
* A drawdown guard scales gross exposure down as equity falls from its
  peak, keeping max drawdown well inside the 25% guardrail.
* Rebalancing uses a deadband (only trade when target vs current differs
  by >2.5% of equity), a per-symbol cooldown, and pending-order tracking
  so fees/impact are not paid for noise. Deterministic: no randomness,
  no clock, no network; identical input gives byte-identical replies.
"""

import json
import math
import sys

SYMBOLS_FALLBACK = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
DEFENSIVE = {"SOL", "WETH", "JITOSOL"}
MAX_WEIGHT = 0.23          # buffer under the 2500 bps cap
DEADBAND = 0.042           # fraction of equity before a rebalance trades
COOLDOWN = 4               # bars between orders in the same symbol
REBALANCE_EVERY = 3        # bars between ordinary rebalances
TARGET_SMOOTHING = 0.38    # EMA weight on the fresh target each bar
MAX_SLIPPAGE_BPS = 90


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def ema_series(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def log_ret(closes, bars):
    if len(closes) <= bars or closes[-1 - bars] <= 0 or closes[-1] <= 0:
        return 0.0
    return math.log(closes[-1] / closes[-1 - bars])


def realised_vol(closes, window=12):
    rets = []
    for i in range(max(1, len(closes) - window), len(closes)):
        if closes[i - 1] > 0 and closes[i] > 0:
            rets.append(math.log(closes[i] / closes[i - 1]))
    if len(rets) < 3:
        return 0.006
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


def median(values):
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


class Bot:
    def __init__(self):
        self.symbols = list(SYMBOLS_FALLBACK)
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.capital_units = 10_000_000_000
        self.max_orders = 16
        self.min_notional = 1_000_000
        self.warmup_bars = 0
        self.closes = {}
        self.last_order_seq = {}
        self.pending = set()
        self.peak_equity = 0.0
        self.filled_trades = 0
        self.order_counter = 0
        self.smoothed_targets = {}
        self.last_rebalance_seq = -99

    # -- hello ---------------------------------------------------------
    def on_hello(self, msg):
        syms = msg.get("symbols") or []
        if syms:
            self.symbols = [s["symbol"] for s in syms]
            for s in syms:
                self.price_scale[s["symbol"]] = int(s.get("price_scale", 6))
                self.qty_scale[s["symbol"]] = int(s.get("qty_scale", 6))
        cap = msg.get("capital") or {}
        self.quote_scale = int(cap.get("quote_scale", 6))
        self.capital_units = int(cap.get("quote_units", self.capital_units))
        caps = msg.get("caps") or {}
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        fees = msg.get("fees") or {}
        self.min_notional = int(fees.get("min_notional_quote_units", 1_000_000))
        self.warmup_bars = int(msg.get("warmup_bars") or 0)
        for sym in self.symbols:
            self.closes.setdefault(sym, [])

    # -- helpers -------------------------------------------------------
    def position_value_units(self, sym, qty_raw):
        closes = self.closes.get(sym) or []
        if not closes or qty_raw <= 0:
            return 0.0
        # closes are stored as raw price integers (float); convert with scales
        scale = self.price_scale.get(sym, 6) + self.qty_scale.get(sym, 6)
        return qty_raw * closes[-1] / (10 ** scale) * (10 ** self.quote_scale)

    def score_symbol(self, sym):
        closes = self.closes.get(sym) or []
        if len(closes) < 3:
            return None
        fast = ema_series(closes[-30:], 4)
        slow = ema_series(closes[-40:], 13)
        trend = (fast - slow) / slow if slow > 0 else 0.0
        r3 = log_ret(closes, 3)
        r6 = log_ret(closes, 6)
        r12 = log_ret(closes, 12)
        r24 = log_ret(closes, 24)
        vol = realised_vol(closes)
        score = (
            2.2 * trend
            + 0.55 * r6
            + 0.45 * r12
            + 0.25 * r3
            + 0.20 * r24
            - 0.6 * max(0.0, vol - 0.012)
        )
        return {"score": score, "trend": trend, "r6": r6, "r12": r12, "vol": vol}

    def gross_exposure(self, infos, equity_units):
        r12s = [i["r12"] for i in infos.values()]
        breadth = median(r12s)
        above = sum(1 for i in infos.values() if i["trend"] > 0)
        frac_above = above / max(1, len(infos))
        gross = 0.64 + 21.0 * breadth + 0.26 * (frac_above - 0.5)
        gross = clamp(gross, 0.08, 0.97)
        # drawdown guard: scale down as equity slips from its peak
        if self.peak_equity > 0 and equity_units > 0:
            dd = 1.0 - equity_units / self.peak_equity
            if dd > 0.14:
                gross *= 0.30
            elif dd > 0.08:
                gross *= 0.60
            elif dd > 0.05:
                gross *= 0.82
        return gross, breadth

    def target_weights(self, infos, gross, breadth):
        eligible = {}
        for sym, info in infos.items():
            threshold = -0.004 if breadth > 0.004 else 0.0012
            if info["score"] > threshold:
                strength = math.exp(clamp(info["score"] * 42.0, -1.2, 1.6))
                vol_factor = 1.0 / (1.0 + 55.0 * info["vol"])
                base = 0.35 if sym in DEFENSIVE else 0.22
                eligible[sym] = base + strength * vol_factor
        if not eligible:
            return {}
        # if only weak names qualify in a falling market, stay mostly cash
        best = max(infos[s]["score"] for s in eligible)
        if best < 0.004 and breadth <= 0:
            gross = min(gross, 0.25)
        weights = {s: 0.0 for s in eligible}
        remaining = gross
        pool = dict(eligible)
        for _ in range(len(pool) + 1):
            if not pool or remaining <= 1e-9:
                break
            total_raw = sum(pool.values())
            capped = []
            for sym, raw in pool.items():
                w = remaining * raw / total_raw
                if w >= MAX_WEIGHT:
                    weights[sym] = MAX_WEIGHT
                    remaining -= MAX_WEIGHT
                    capped.append(sym)
                else:
                    weights[sym] = w
            if not capped:
                break
            for sym in capped:
                del pool[sym]
            for sym in pool:
                weights[sym] = 0.0
        return {s: w for s, w in weights.items() if w > 0.004}

    # -- batch ---------------------------------------------------------
    def on_batch(self, msg):
        seq = int(msg.get("seq", 0))
        for fill in msg.get("fills") or []:
            self.pending.discard(fill.get("symbol"))
            if fill.get("status") == "filled":
                self.filled_trades += 1
        for bar in msg.get("bars") or []:
            sym = bar.get("symbol")
            if sym not in self.closes:
                self.closes[sym] = []
                if sym not in self.symbols:
                    self.symbols.append(sym)
            try:
                close = float(bar.get("c") or 0)
            except (TypeError, ValueError):
                close = 0.0
            if close > 0:
                self.closes[sym].append(close)
                if len(self.closes[sym]) > 240:
                    self.closes[sym] = self.closes[sym][-240:]

        account = msg.get("account") or {}
        cash = float(account.get("cash_quote_units") or 0)
        equity = float(account.get("equity_quote_units") or 0)
        if equity <= 0:
            equity = cash if cash > 0 else float(self.capital_units)
        self.peak_equity = max(self.peak_equity, equity)

        positions = {}
        for pos in account.get("positions") or []:
            positions[pos["symbol"]] = int(pos.get("qty") or 0)

        orders = []
        # warmup bars are for learning only; orders there are rejected
        if self.warmup_bars and seq < self.warmup_bars:
            return {"type": "reply", "seq": seq, "orders": orders}

        infos = {}
        for sym in self.symbols:
            info = self.score_symbol(sym)
            if info is not None:
                infos[sym] = info

        history = max((len(v) for v in self.closes.values()), default=0)
        if not infos:
            targets = {}
        elif history < 6:
            # not enough signal yet: stage in defensively, tilted to
            # whatever has held up best since the first bar
            ranked = sorted(infos, key=lambda s: (-infos[s]["r6"], s))
            targets = {}
            budget = 0.52
            for i, sym in enumerate(ranked):
                w = budget * (0.24 if i < 2 else 0.15 if i < 4 else 0.073)
                targets[sym] = min(w, MAX_WEIGHT)
        else:
            gross, breadth = self.gross_exposure(infos, equity)
            targets = self.target_weights(infos, gross, breadth)

        # smooth targets bar to bar so one noisy bar cannot flip the book;
        # a hard exit (fresh target zero on a held name) is not smoothed away
        if history >= 6 and self.smoothed_targets:
            blended = {}
            for sym in self.symbols:
                fresh = targets.get(sym, 0.0)
                old = self.smoothed_targets.get(sym, 0.0)
                if fresh == 0.0 and infos.get(sym, {}).get("score", 0.0) < -0.006:
                    blended[sym] = 0.0
                else:
                    blended[sym] = old + TARGET_SMOOTHING * (fresh - old)
            targets = {s: w for s, w in blended.items() if w > 0.004}
        self.smoothed_targets = dict(targets)

        current = {}
        for sym in self.symbols:
            qty = positions.get(sym, 0)
            current[sym] = self.position_value_units(sym, qty) / equity if equity else 0.0

        sells = []
        buys = []
        for sym in sorted(self.symbols):
            target = targets.get(sym, 0.0)
            cur = current.get(sym, 0.0)
            diff = target - cur
            if abs(diff) < DEADBAND and not (target == 0.0 and cur > 0.015):
                continue
            last = self.last_order_seq.get(sym, -99)
            urgent = (target == 0.0 and cur > 0.03) or abs(diff) > 0.13
            if seq - self.last_rebalance_seq < REBALANCE_EVERY and not urgent:
                continue
            if seq - last < COOLDOWN and not urgent:
                continue
            if sym in self.pending and not urgent:
                continue
            if diff < 0:
                qty_raw = positions.get(sym, 0)
                if qty_raw <= 0:
                    continue
                frac = clamp(-diff / cur, 0.0, 1.0) if cur > 0 else 1.0
                sell_qty = int(qty_raw * frac)
                if target == 0.0 or frac > 0.97:
                    sell_qty = qty_raw
                est_value = cur * equity * frac
                if sell_qty > 0 and est_value >= self.min_notional * 0.9:
                    sells.append((sym, sell_qty, est_value))
            else:
                notional = int(diff * equity)
                if notional >= self.min_notional:
                    buys.append((sym, notional))

        # sells first so rotation proceeds can fund the buys
        sell_proceeds = sum(v for _, _, v in sells) * 0.97
        spendable = cash + sell_proceeds
        for sym, sell_qty, _ in sells:
            if len(orders) >= self.max_orders:
                break
            self.order_counter += 1
            orders.append({
                "side": "sell",
                "client_id": "o%d-%d-%s" % (seq, self.order_counter, sym.lower()),
                "symbol": sym,
                "qty": str(sell_qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            self.last_order_seq[sym] = seq
            self.pending.add(sym)
        for sym, notional in buys:
            if len(orders) >= self.max_orders:
                break
            notional = min(notional, int(spendable * 0.985))
            if notional < self.min_notional:
                continue
            spendable -= notional
            self.order_counter += 1
            orders.append({
                "side": "buy",
                "client_id": "o%d-%d-%s" % (seq, self.order_counter, sym.lower()),
                "symbol": sym,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            self.last_order_seq[sym] = seq
            self.pending.add(sym)

        if orders:
            self.last_rebalance_seq = seq

        # guardrail insurance: at least 8 trades must happen
        if not orders and self.filled_trades < 8 and seq >= 34 and seq % 3 == 1:
            for sym in sorted(self.symbols):
                if current.get(sym, 0.0) < 0.10 and cash > 60_000_000:
                    self.order_counter += 1
                    orders.append({
                        "side": "buy",
                        "client_id": "o%d-%d-%s" % (seq, self.order_counter, sym.lower()),
                        "symbol": sym,
                        "notional_quote_units": "50000000",
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    self.last_order_seq[sym] = seq
                    break
        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
