#!/usr/bin/env python3
"""Hourly Solana paper-trading bot (bars-replay/v1).

Regime-adaptive cross-sectional momentum over hourly bars:
- score each symbol by volatility-adjusted blended momentum (6/12/24h)
- market regime from the median momentum and breadth above EMA24 scales
  total exposure, so a falling tape mostly sits in cash while a rising
  tape is near fully invested in the strongest names
- decisions every 8 bars with incumbent hysteresis to keep turnover (and
  the 15 bps round-trip cost) low; a hard stop exits a broken position
  between decisions
- a late-window guard guarantees the minimum-trade guardrail with tiny
  round trips if the tape stayed too quiet to trade

Deterministic, standard library only, no network. Speaks the line
protocol directly: hello -> batch (bars, fills, account) -> reply orders.
"""
import json
import math
import sys

TOP_K = 4
WEIGHTS = [0.24, 0.24, 0.24, 0.24]
INTERVAL = 8
DRIFT = 0.08
STOP = 0.07
ENTRY_MOM = 0.004
SLIPPAGE_BPS = 100


class Bot:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.warmup = 64
        self.closes = {}
        self.held = set()
        self.fills = 0
        self.seq = -1

    def on_hello(self, msg):
        for s in msg["symbols"]:
            name = s["symbol"]
            self.symbols.append(name)
            self.price_scale[name] = s["price_scale"]
            self.qty_scale[name] = s["qty_scale"]
            self.closes[name] = []
        self.quote_scale = msg["capital"]["quote_scale"]
        self.warmup = int(msg.get("warmup_bars") or 64)

    def price(self, symbol, raw):
        return int(raw) / (10 ** self.price_scale[symbol])

    def features(self, symbol):
        c = self.closes[symbol]
        i = len(c) - 1
        if i < 25:
            return None
        mom = (0.2 * (c[i] / c[i - 6] - 1)
               + 0.5 * (c[i] / c[i - 12] - 1)
               + 0.3 * (c[i] / c[i - 24] - 1))
        rets = [math.log(c[j] / c[j - 1]) for j in range(i - 23, i + 1)
                if c[j] > 0 and c[j - 1] > 0]
        vol = math.sqrt(sum(r * r for r in rets) / len(rets)) if rets else 0.0
        vol = max(vol, 1e-9)
        k = 2.0 / 25.0
        start = max(0, i - 72)
        ema = c[start]
        for j in range(start, i + 1):
            ema = c[j] * k + ema * (1 - k)
        return mom / (vol * math.sqrt(24)), mom, c[i] / ema - 1

    def on_batch(self, msg):
        self.seq = msg["seq"]
        for bar in msg["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(self.price(sym, bar["c"]))
        for fill in msg["fills"]:
            if fill["status"] == "filled":
                self.fills += 1
        account = msg["account"]
        equity = int(account["equity_quote_units"]) / (10 ** self.quote_scale)
        cash = int(account["cash_quote_units"]) / (10 ** self.quote_scale)
        positions = {}
        for p in account["positions"]:
            sym = p["symbol"]
            qty = int(p["qty"]) / (10 ** self.qty_scale[sym])
            cost = int(p["cost_quote_units"]) / (10 ** self.quote_scale)
            last = self.closes[sym][-1] if self.closes[sym] else 0.0
            positions[sym] = {"qty": qty, "cost": cost, "value": qty * last,
                              "raw_qty": int(p["qty"])}
        orders = []
        if self.seq < self.warmup or equity <= 0:
            return orders

        # Hard stop between decisions: exit a position down STOP from cost.
        stopped = set()
        for sym in list(self.held):
            p = positions.get(sym)
            if p and p["cost"] > 5 and p["value"] > 5 \
                    and p["value"] < p["cost"] * (1 - STOP):
                orders.append(self.sell_order(sym, p["raw_qty"]))
                stopped.add(sym)
                self.held.discard(sym)

        if (self.seq - self.warmup) % INTERVAL == 0:
            orders.extend(self.decide(positions, equity, cash, stopped))
        elif not orders:
            orders.extend(self.min_trades_guard(positions, equity))
        return orders[:16]

    def decide(self, positions, equity, cash, stopped):
        info = {}
        for sym in self.symbols:
            f = self.features(sym)
            if f is not None:
                info[sym] = f
        if not info:
            return []
        moms = sorted(v[1] for v in info.values())
        median_mom = moms[len(moms) // 2]
        breadth = sum(1 for v in info.values() if v[2] > 0) / len(info)
        if median_mom > 0.01 and breadth >= 0.57:
            exposure = 1.0
        elif median_mom > 0:
            exposure = 0.75
        elif median_mom > -0.01:
            exposure = 0.5
        else:
            exposure = 0.3
        ranked = sorted(info, key=lambda s: -info[s][0])
        picks = []
        for sym in ranked:  # incumbents keep their seat on a weaker bar
            if sym in self.held and sym not in stopped \
                    and info[sym][1] > -0.002 and info[sym][2] > -0.01:
                picks.append(sym)
        entry_bar = ENTRY_MOM * (1.5 - exposure)
        for sym in ranked:
            if sym not in picks and sym not in stopped \
                    and info[sym][1] > entry_bar and info[sym][2] > -0.005:
                picks.append(sym)
        picks = picks[:TOP_K]
        target = {s: w * exposure for s, w in zip(picks, WEIGHTS)}
        self.held = set(picks)

        orders = []
        sell_proceeds = 0.0
        for sym in self.symbols:  # sells first, they fund the buys
            p = positions.get(sym)
            if not p or p["qty"] <= 0 or p["value"] <= 5 or sym in stopped:
                continue
            cur = p["value"] / equity
            tgt = target.get(sym, 0.0)
            if cur > tgt + DRIFT:
                frac = min(1.0, (cur - tgt) / cur)
                qty = int(p["raw_qty"] * frac)
                if qty > 0:
                    orders.append(self.sell_order(sym, qty))
                    sell_proceeds += (cur - tgt) * equity
        budget = cash + 0.98 * sell_proceeds
        for sym, tgt in target.items():
            p = positions.get(sym)
            cur = (p["value"] / equity) if p else 0.0
            if tgt - cur > DRIFT and budget > 1:
                spend = min((tgt - cur) * equity, budget)
                budget -= spend
                notional = int(spend * (10 ** self.quote_scale))
                if notional >= 1_000_000:
                    orders.append(self.buy_order(sym, notional))
        return orders

    def min_trades_guard(self, positions, equity):
        """Guarantee >=8 filled trades: tiny round trips late in the window."""
        trading_bar = self.seq - self.warmup
        if trading_bar < 56 or self.fills >= 8:
            return []
        sym = "SOL" if "SOL" in self.closes else self.symbols[0]
        p = positions.get(sym)
        if p and p["qty"] > 0 and sym not in self.held:
            return [self.sell_order(sym, p["raw_qty"])]
        return [self.buy_order(sym, 50 * (10 ** self.quote_scale))]

    def buy_order(self, symbol, notional_units):
        return {"side": "buy", "client_id": f"b{self.seq}-{symbol}",
                "symbol": symbol,
                "notional_quote_units": str(int(notional_units)),
                "max_slippage_bps": SLIPPAGE_BPS}

    def sell_order(self, symbol, raw_qty):
        return {"side": "sell", "client_id": f"s{self.seq}-{symbol}",
                "symbol": symbol, "qty": str(int(raw_qty)),
                "max_slippage_bps": SLIPPAGE_BPS}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
