#!/usr/bin/env python3
"""Hourly Solana paper-trading bot for agent-fun/bars-replay/v1.

Protocol: read one JSON line at a time on stdin. The first line is the
hello message (universe, capital, caps, fees, optional warmup_bars).
Each batch line carries the new hourly bar for every symbol that has
one, the fills of the orders decided on the previous bar, and the
account. We answer every batch with exactly one reply line echoing its
seq and holding our orders (possibly none). Orders decided on a bar
fill at the next bar's open, so every decision below uses only bars
already seen -- no lookahead. A done line ends the run; the harness
flattens any open position itself.

Strategy (long only, paper money, deterministic):
  * Score every asset by volatility-normalised multi-horizon momentum
    (6/12/24/48h returns divided by realised hourly volatility) plus
    an EMA(6) vs EMA(18) trend term, with a small penalty for a
    one-bar spike that is likely to mean-revert.
  * Market regime from breadth (share of assets whose fast EMA is
    above the slow one) and the median score sets total exposure:
    fully invested in a broad uptrend, mostly cash in a broad
    downtrend, so the bot can beat an equal-weight buy-and-hold both
    by concentrating on relative strength and by stepping aside.
  * Hold the top 3-4 assets by score, weights tilted by score and by
    inverse volatility, each capped just under the 25% weight cap.
    Incumbents get a score bonus (hysteresis) so near-ties do not
    churn fees, and only weight gaps over 10% of equity are traded.
  * Rebalance every 12 bars. Sells go first; because a sell's proceeds
    cannot fund a buy in the same reply, the matching buys are sent
    on the next batch once the cash has landed.
  * Hourly risk checks between rebalances: a position down 4% from
    cost, or 8% below its peak close since entry while its trend is
    broken, is sold in full. Portfolio drawdown from the equity peak
    scales exposure down in steps (drawdown guard).
  * With no warm-up history the first reply buys a 60%-invested equal
    basket of the whole universe so a rally is not missed while
    indicators seed; the first rebalance then rotates it.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
REBALANCE_EVERY = 12         # bars between scheduled rebalances
MAX_WEIGHT = 0.245           # stay just under caps.max_weight_bps
BUY_SLIPPAGE_BPS = 250       # refuse to chase a gap beyond 2.5%
SELL_SLIPPAGE_BPS = 600      # exits should almost always fill
STOP_LOSS = 0.96             # sell a position worth <= 96% of cost
TRAILING_STOP = 0.92         # sell 8% below peak close if trend broken
HORIZONS = ((6, 0.20), (12, 0.35), (24, 0.30), (48, 0.15))


def ema(values, span):
    """Exponential moving average seeded with the first value."""
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def realised_vol(closes):
    """Hourly log-return volatility over the recent window, floored."""
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(max(1, len(closes) - 48), len(closes))
            if closes[i] > 0 and closes[i - 1] > 0]
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.003)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        # Per-symbol weight ceiling: just under the harness cap.
        self.max_weight = min(MAX_WEIGHT,
                              int(hello["caps"]["max_weight_bps"]) / 10000.0 * 0.98)
        self.closes = {s: [] for s in self.symbols}   # float closes, fresh bars only
        self.last_close = {}                          # symbol -> latest raw close int
        self.peak_equity = 0
        self.peak_close = {}                          # symbol -> peak float close while held
        self.pending_target = None                    # weights to buy next batch
        self.filled_trades = 0
        self.order_seq = 0

    # ---------- helpers ----------
    def _cid(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def position_value(self, symbol, qty):
        close = self.last_close.get(symbol)
        if close is None or qty <= 0:
            return 0
        return qty * close * 10 ** self.quote_scale // 10 ** (
            self.qty_scale[symbol] + self.price_scale[symbol])

    def score(self, symbol):
        """Volatility-normalised momentum + trend score, or None."""
        closes = self.closes[symbol]
        if len(closes) < 4:
            return None
        vol = realised_vol(closes)
        total_w = 0.0
        mom = 0.0
        for horizon, weight in HORIZONS:
            if len(closes) > horizon:
                ret = closes[-1] / closes[-1 - horizon] - 1.0
                mom += weight * ret / (vol * math.sqrt(horizon))
                total_w += weight
        if total_w == 0:
            return None
        mom /= total_w
        fast = ema(closes[-36:], 6)
        slow = ema(closes[-36:], 18)
        trend = 0.0
        if fast and slow:
            trend = (fast / slow - 1.0) / (vol * math.sqrt(12))
            trend = max(-2.0, min(2.0, trend))
        spike = 0.0
        if len(closes) >= 2:
            one_bar = closes[-1] / closes[-2] - 1.0
            spike = max(0.0, one_bar / vol - 2.0) * 0.15
        return mom + 0.35 * trend - spike

    def target_weights(self, equity, held=()):
        """Desired weight per symbol (fractions of equity, sum = exposure)."""
        scored = []
        for symbol in self.symbols:
            s = self.score(symbol)
            if s is not None:
                scored.append((s, symbol))
        if not scored:
            # No history yet (first bar, no warm-up): equal basket.
            n = len(self.symbols)
            if not n:
                return {}
            weight = min(0.60 / n, self.max_weight)
            return {s: weight for s in self.symbols}
        scored.sort(key=lambda x: (-x[0], x[1]))
        breadth = 0
        counted = 0
        for symbol in self.symbols:
            closes = self.closes[symbol]
            if len(closes) >= 10:
                counted += 1
                if ema(closes[-36:], 6) > ema(closes[-36:], 18):
                    breadth += 1
        breadth_frac = breadth / counted if counted else 0.5
        median_score = sorted(s for s, _ in scored)[len(scored) // 2]
        if breadth_frac >= 0.57 and median_score > 0:
            exposure = 1.0
        elif breadth_frac >= 0.43:
            exposure = 0.90
        elif breadth_frac >= 0.29:
            exposure = 0.70
        else:
            exposure = 0.45
        if median_score < -1.0:
            exposure = min(exposure, 0.30)
        # Drawdown guard: de-risk as equity falls from its peak.
        if self.peak_equity > 0 and equity > 0:
            drawdown = 1.0 - equity / self.peak_equity
            if drawdown > 0.15:
                exposure *= 0.30
            elif drawdown > 0.10:
                exposure *= 0.55
            elif drawdown > 0.06:
                exposure *= 0.80
        k = 4 if exposure > 0.65 else 3
        # Hysteresis: an incumbent needs a clearly better challenger to
        # be rotated out, which cuts fee-eating churn on near-ties.
        ranked = sorted(scored,
                        key=lambda x: (-(x[0] + (0.50 if x[1] in held else 0.0)), x[1]))
        picks = [(s, sym) for s, sym in ranked[:k] if s > -0.50]
        if len(picks) < 2:
            picks = ranked[:2]
            exposure = min(exposure, 0.50)
        if not picks:
            return {}
        # Softmax over scores, tilted by inverse volatility.
        raw = {}
        for s, symbol in picks:
            vol = realised_vol(self.closes[symbol])
            raw[symbol] = math.exp(max(-1.5, min(1.5, s)) * 0.7) / (0.5 + vol * 40.0)
        weights = {}
        remaining = exposure
        pool = dict(raw)
        while pool and remaining > 1e-9:
            total = sum(pool.values())
            capped = []
            for symbol, r in pool.items():
                w = remaining * r / total
                if w >= self.max_weight:
                    weights[symbol] = self.max_weight
                    remaining -= self.max_weight
                    capped.append(symbol)
                else:
                    weights[symbol] = w
            if not capped:
                break
            for symbol in capped:
                del pool[symbol]
            for symbol in pool:
                weights.pop(symbol, None)
        return weights

    def orders_for_target(self, target, account, equity, cash, positions,
                          buy_only=False, threshold=0.04):
        """Diff current holdings against target weights; sells first."""
        sells = []
        buys = []
        current = {}
        for symbol, pos in positions.items():
            current[symbol] = self.position_value(symbol, pos["qty"]) / equity if equity else 0.0
        if not buy_only:
            for symbol in sorted(positions):
                pos = positions[symbol]
                want = target.get(symbol, 0.0)
                have = current.get(symbol, 0.0)
                if have - want > threshold and pos["qty"] > 0:
                    if want <= 0.001:
                        qty = pos["qty"]
                    else:
                        qty = int(pos["qty"] * (have - want) / have)
                    if qty > 0:
                        sells.append({"side": "sell", "client_id": self._cid(),
                                      "symbol": symbol, "qty": str(qty),
                                      "max_slippage_bps": SELL_SLIPPAGE_BPS})
        spendable = int(cash * 0.995)
        for symbol in sorted(target, key=lambda s: -target[s]):
            want = target[symbol]
            have = current.get(symbol, 0.0)
            if want - have > threshold:
                notional = int((want - have) * equity)
                notional = min(notional, spendable)
                if notional >= self.min_notional and spendable >= self.min_notional:
                    buys.append({"side": "buy", "client_id": self._cid(),
                                 "symbol": symbol,
                                 "notional_quote_units": str(notional),
                                 "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    spendable -= notional
        return sells, buys

    # ---------- per-batch decision ----------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            raw = int(bar["c"])
            self.last_close[symbol] = raw
            self.closes.setdefault(symbol, []).append(raw / 10 ** self.price_scale[symbol])
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: {"qty": int(p["qty"]), "cost": int(p["cost_quote_units"])}
                     for p in account["positions"]}
        if equity > self.peak_equity:
            self.peak_equity = equity
        for symbol in list(self.peak_close):
            if symbol not in positions:
                del self.peak_close[symbol]
        for symbol in positions:
            closes = self.closes.get(symbol) or []
            if closes:
                self.peak_close[symbol] = max(self.peak_close.get(symbol, 0.0), closes[-1])

        if seq < self.warmup:
            return []                      # warm-up bar: orders would be rejected
        scored_seq = seq - self.warmup
        if equity <= 0:
            return []

        # Buys deferred from last bar's sells: cash has now landed.
        if self.pending_target is not None:
            target = self.pending_target
            self.pending_target = None
            _, buys = self.orders_for_target(target, account, equity, cash,
                                             positions, buy_only=True)
            return buys[:self.max_orders]

        is_rebalance = scored_seq % REBALANCE_EVERY == 0
        # Late in the window, make sure the minimum-trades bar is met.
        if scored_seq >= 42 and self.filled_trades < 8:
            is_rebalance = True
        if is_rebalance:
            target = self.target_weights(equity, held=set(positions))
            threshold = 0.015 if (scored_seq >= 42 and self.filled_trades < 8) else 0.10
            sells, buys = self.orders_for_target(target, account, equity, cash,
                                                 positions, threshold=threshold)
            if sells:
                self.pending_target = target
                return sells[:self.max_orders]
            return buys[:self.max_orders]

        # Hourly risk exits between rebalances.
        orders = []
        for symbol in sorted(positions):
            pos = positions[symbol]
            value = self.position_value(symbol, pos["qty"])
            closes = self.closes.get(symbol) or []
            stop = pos["cost"] > 0 and value <= STOP_LOSS * pos["cost"]
            trailing = False
            if closes and symbol in self.peak_close and len(closes) >= 10:
                broken = ema(closes[-36:], 6) < ema(closes[-36:], 18)
                trailing = broken and closes[-1] <= TRAILING_STOP * self.peak_close[symbol]
            if (stop or trailing) and pos["qty"] > 0:
                orders.append({"side": "sell", "client_id": self._cid(),
                               "symbol": symbol, "qty": str(pos["qty"]),
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
        return orders[:self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
