# Frost Ledger: a conservative trend bot for the make.fun BTC Ledger replay.
#
# Protocol (agent-fun/btc-ledger/v1): one JSON candle per stdin line, prices in
# pBTC per whole unit; answer each line with exactly one JSON decision line,
# flushed at once: {"action":"hold"} | {"action":"buy","pct":20} |
# {"action":"sell","pct":100}. Read until EOF, then exit. Deterministic: no
# randomness, no wall clock; the same candles always give the same answers.
#
# The bot mirrors the ledger's own arithmetic in integers (balances, fills at
# the next candle's open, 0.3% fee) so its view of equity, entries and stops
# matches the replay. A pending order is applied when that asset's next line
# arrives, and only when it is the very next step (t + 15 min); a later line
# means the order was rejected (no_candle) and nothing changed.
#
# Strategy in one paragraph: stay in BTC almost always. Buy 20% of equity only
# on a confirmed, broad, efficient uptrend in the asset/BTC ratio (close and
# fast EMA above the slow EMA, 8h momentum >= +1.5% with efficiency ratio
# >= 0.25, 2h momentum not negative, price not more than 4% above the slow
# EMA, and at least 2 of the 3 assets in an uptrend). At most two positions
# (40% exposure). Exit fast: -3% stop, 2% trailing stop once up 2%, close
# below the fast EMA, a 3h "scratch" exit for trades that made no progress,
# or a 18h time stop. Cooldowns after exits, a 2% equity-drawdown kill
# switch that flattens and halts, and no new entries in the last 8 steps.
# One bounded "eligibility" trade is taken late if nothing has traded yet,
# so the entry always has a filled trade of its own. See STRATEGY.md.

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
QTY = 10 ** 12
START = PBTC

# Entry (trend) parameters.
EMA_FAST = 32
EMA_SLOW = 64
MOM_N = 32
MOM_MIN = 0.015
MOM8_MIN = 0.0
EXT_MAX = 0.04
ER_MIN = 0.25
BREADTH_MIN = 2
BUY_PCT = 20
MAX_POS = 2

# Exit / risk parameters.
STOP = 0.03
TRAIL_ARM = 0.02
TRAIL = 0.02
SCRATCH_N = 12
SCRATCH_RET = 0.003
MAX_HOLD = 72
EXIT_COOL = 8
LOSS_COOL = 24
GLOBAL_COOL = 32
KILL_DD = 0.02
TAIL = 8
TOTAL_STEPS = 288

# Eligibility trade parameters.
ELIG_STEP = 176
ELIG_HARD_STEP = 260
ELIG_STOP = 0.02
ELIG_TP = 0.02
ELIG_MAX_HOLD = 32

HOLD = {"action": "hold"}
BUY = {"action": "buy", "pct": BUY_PCT}
SELL = {"action": "sell", "pct": 100}


def value(qty, price):
    return qty * price // QTY


def after_fee(x):
    return x * 9970 // 10000


class Asset:
    __slots__ = ("hist", "ema_f", "ema_s", "pos", "pending", "cool_until", "qty", "latest")

    def __init__(self):
        self.hist = []
        self.ema_f = None
        self.ema_s = None
        self.pos = None       # {"entry": int, "step": int, "peak": int, "elig": bool}
        self.pending = None   # (side, t, amount, elig); buy amount=spend, sell amount=qty
        self.cool_until = -1
        self.qty = 0
        self.latest = 0


class Bot:
    def __init__(self):
        self.assets = {}
        self.order = []
        self.btc = START
        self.t0 = None
        self.cur_t = None
        self.peak_eq = START
        self.halted = False
        self.filled = 0
        self.consec_loss = 0
        self.global_cool_until = -1

    def asset(self, name):
        a = self.assets.get(name)
        if a is None:
            a = Asset()
            self.assets[name] = a
            self.order.append(name)
        return a

    def equity(self):
        e = self.btc
        for a in self.assets.values():
            if a.qty > 0:
                e += value(a.qty, a.latest)
        return e

    @staticmethod
    def mom(a, n):
        h = a.hist
        if len(h) <= n:
            return None
        return h[-1] / h[-1 - n] - 1.0

    def apply_pending(self, a, t, open_, step):
        pend = a.pending
        if pend is None:
            return
        a.pending = None
        side, pt, amount, elig = pend
        if t != pt + STEP_MS:
            return  # no candle at the next step: the order was rejected
        if side == "buy":
            q = after_fee(amount) * QTY // open_
            if q == 0:
                return
            self.btc -= amount
            a.qty += q
            self.filled += 1
            a.pos = {"entry": open_, "step": step, "peak": open_, "elig": elig}
        else:
            entry = a.pos["entry"] if a.pos is not None else open_
            self.btc += after_fee(value(amount, open_))
            a.qty -= amount
            a.pos = None
            self.filled += 1
            a.cool_until = step + EXIT_COOL
            if open_ < entry:
                a.cool_until = step + LOSS_COOL
                self.consec_loss += 1
                if self.consec_loss >= 2:
                    self.global_cool_until = step + GLOBAL_COOL
                    self.consec_loss = 0
            else:
                self.consec_loss = 0

    def try_buy(self, a, t, elig):
        spend = self.equity() * BUY_PCT // 100
        waiting = 0
        for x in self.assets.values():
            if x.pending is not None and x.pending[0] == "buy":
                waiting += x.pending[2]
        if spend > self.btc - waiting or spend <= 0:
            return HOLD
        a.pending = ("buy", t, spend, elig)
        return BUY

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        name, t = c.get("asset"), c.get("t")
        open_s, close_s = c.get("open"), c.get("close")
        if not isinstance(name, str) or type(t) is not int:
            return HOLD
        if not (isinstance(open_s, str) and open_s.isascii() and open_s.isdigit()
                and isinstance(close_s, str) and close_s.isascii() and close_s.isdigit()):
            return HOLD
        if len(open_s) > 20 or len(close_s) > 20:
            return HOLD
        open_ = int(open_s)
        close = int(close_s)
        if open_ <= 0 or close <= 0:
            return HOLD

        a = self.asset(name)
        if self.t0 is None:
            self.t0 = t
        step = (t - self.t0) // STEP_MS
        if step < 0:
            step = 0
        if self.cur_t != t:
            self.cur_t = t
            eq = self.equity()
            if eq > self.peak_eq:
                self.peak_eq = eq
            if self.peak_eq > 0 and (self.peak_eq - eq) / self.peak_eq >= KILL_DD:
                self.halted = True

        self.apply_pending(a, t, open_, step)
        a.latest = close
        a.hist.append(close)
        kf = 2.0 / (EMA_FAST + 1)
        ks = 2.0 / (EMA_SLOW + 1)
        a.ema_f = close if a.ema_f is None else a.ema_f + kf * (close - a.ema_f)
        a.ema_s = close if a.ema_s is None else a.ema_s + ks * (close - a.ema_s)
        n = len(a.hist)

        # Exits first: a held position is closed in full on any trigger.
        if a.pos is not None:
            pr = a.pos
            if close > pr["peak"]:
                pr["peak"] = close
            ret = close / pr["entry"] - 1.0
            exit_now = False
            stop = ELIG_STOP if pr["elig"] else STOP
            if ret <= -stop:
                exit_now = True
            if pr["peak"] / pr["entry"] - 1.0 >= TRAIL_ARM and close <= pr["peak"] * (1.0 - TRAIL):
                exit_now = True
            if pr["elig"] and ret >= ELIG_TP:
                exit_now = True
            if not pr["elig"] and n >= EMA_FAST and close < a.ema_f:
                exit_now = True
            if step - pr["step"] >= SCRATCH_N and ret < SCRATCH_RET:
                exit_now = True
            max_hold = ELIG_MAX_HOLD if pr["elig"] else MAX_HOLD
            if step - pr["step"] >= max_hold:
                exit_now = True
            if self.halted:
                exit_now = True
            if exit_now:
                want = self.equity()
                q = want * QTY // close
                amount = a.qty if q >= a.qty else q
                if amount <= 0:
                    return HOLD
                a.pending = ("sell", t, amount, pr["elig"])
                return SELL
            return HOLD

        # Entries.
        if self.halted:
            return HOLD
        if step <= a.cool_until or step <= self.global_cool_until:
            return HOLD
        npos = 0
        for x in self.assets.values():
            if x.pos is not None or (x.pending is not None and x.pending[0] == "buy"):
                npos += 1
        if npos >= MAX_POS:
            return HOLD

        # Hard eligibility fallback: with nothing filled by step 260, take the
        # bounded eligibility trade on this line's asset. A buy decided by
        # step 286 still fills at the next open; only the last step (287)
        # cannot fill, so this guarantees a filled trade in any window where
        # the ranked eligibility entry above was somehow blocked.
        if self.filled == 0 and ELIG_HARD_STEP <= step <= TOTAL_STEPS - 2:
            return self.try_buy(a, t, True)

        if step >= TOTAL_STEPS - TAIL:
            return HOLD

        # Eligibility trade: one bounded late trade if nothing filled yet.
        if self.filled == 0 and step >= ELIG_STEP and n > MOM_N:
            best_name = None
            best_mom = None
            for nm in self.order:
                m = self.mom(self.assets[nm], MOM_N)
                if m is None:
                    m = -9.0
                if best_mom is None or m > best_mom:
                    best_mom = m
                    best_name = nm
            if name == best_name:
                return self.try_buy(a, t, True)
            return HOLD

        if n < EMA_SLOW:
            return HOLD
        mom = self.mom(a, MOM_N)
        mom8 = self.mom(a, 8)
        if mom is None or mom8 is None:
            return HOLD
        if not (close > a.ema_s and a.ema_f > a.ema_s
                and mom >= MOM_MIN and mom8 >= MOM8_MIN
                and close <= a.ema_s * (1.0 + EXT_MAX)):
            return HOLD
        h = a.hist
        path = 0
        for i in range(n - MOM_N, n):
            d = h[i] - h[i - 1]
            path += d if d >= 0 else -d
        net = h[-1] - h[-1 - MOM_N]
        if net < 0:
            net = -net
        if path <= 0 or net / path < ER_MIN:
            return HOLD
        breadth = 0
        for nm in self.order:
            x = self.assets[nm]
            mx = self.mom(x, MOM_N)
            if mx is not None and x.ema_s is not None and x.hist[-1] > x.ema_s and mx > 0:
                breadth += 1
        if breadth < BREADTH_MIN:
            return HOLD
        return self.try_buy(a, t, False)


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
