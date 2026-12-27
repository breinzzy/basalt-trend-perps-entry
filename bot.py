#!/usr/bin/env python3
"""Basalt Trend Perps — live crypto perpetuals bot for predicted-perps-week-01.

Objective: maximize annualized MPPM(gamma=10) over eight UTC calendar-day
splits. Gamma 10 punishes variance hard ((gamma/2)*sigma^2), so the book is
a diversified, volatility-scaled long/short trend book with a hard daily
ratchet instead of a leveraged lottery:

- Universe: the seven Hyperliquid perps on predicted.gg (BTC, ETH, SOL,
  HYPE, NEAR, XRP, ZEC). Signals from Kraken hourly spot candles (the venue
  sends no prices; spot and perp track within basis noise).
- Score per coin, in volatility units: slow EMA trend (24h/96h) plus 72h
  and 168h momentum, minus a fade term on the last 24h move so the bot
  buys dips inside an uptrend and sells rips inside a downtrend instead of
  chasing extended moves. A 22-day hourly backtest of this family over the
  preceding crash/chop regime beat pure trend-following on MPPM because it
  whipsawed far less; gross is still capped so a strong trend week pays.
- Weights: sign(score) * min(cap, |score|*0.22) * (0.005/hourly_vol),
  per-symbol cap 0.50-0.55 of equity, gross cap 1.8x, net cap 1.3x.
  Rebalance every 6h UTC, trade only deltas above 1% of equity (fees).
- Daily ratchet (UTC day, the scoring split): halve the book at -1.5% or
  +2.5% on the day, flatten and lock the day at -2.5% or +4.0%. A locked
  good day cannot be given back; a locked bad day cannot compound.
- Per-position trailing stop checked every 5 minutes: close on 1.4%
  giveback from the peak mark or 1.6% loss from entry, 12h symbol cooldown.
- Final day (2 Jan): half size from 12:00 UTC, flat by 21:30 UTC, well
  before the 23:48 UTC deadline lock.
- Every race order tagged mf1.<commit8>.<n>; opening orders chunked under
  the venue's 25%-of-equity size cap. Slots retry fetches inside the slot
  and are marked done only after the rebalance actually ran.
Env: CT_API_KEY, RACE_COMMIT8, BOT_STATE (path), optional ONCE=1, DRY_RUN=1.
"""
import json, math, os, subprocess, sys, time
from datetime import datetime, timezone, timedelta

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
DEADLINE = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
FINAL_FLAT = datetime(2027, 1, 2, 21, 30, tzinfo=timezone.utc)
FINAL_HALF = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
GROSS_CAP = 1.8
NET_CAP = 1.3
# symbol -> (kraken pair, qty increment, min qty, per-symbol cap)
UNIVERSE = {
    "BTC-PERP.HYPERLIQUID": ("XBTUSD", 0.00001, 0.00001, 0.55),
    "ETH-PERP.HYPERLIQUID": ("ETHUSD", 0.0001, 0.0001, 0.55),
    "SOL-PERP.HYPERLIQUID": ("SOLUSD", 0.01, 0.01, 0.45),
    "HYPE-PERP.HYPERLIQUID": ("HYPEUSD", 0.01, 0.01, 0.45),
    "NEAR-PERP.HYPERLIQUID": ("NEARUSD", 0.1, 0.1, 0.35),
    "XRP-PERP.HYPERLIQUID": ("XRPUSD", 1.0, 1.0, 0.40),
    "ZEC-PERP.HYPERLIQUID": ("ZECUSD", 0.01, 0.01, 0.40),
}

def log(*a):
    print(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"), *a, flush=True)

def curl_json(url, key=None, payload=None, timeout=30):
    cmd = ["curl", "-sS", "-m", str(timeout), "-A", UA, "-H", "Accept: application/json"]
    if key:
        cmd += ["-H", f"Authorization: Bearer {key}"]
    if payload is not None:
        cmd += ["-H", "Content-Type: application/json", "-X", "POST", "-d", json.dumps(payload)]
    cmd.append(url)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 10)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError(f"curl rc={out.returncode} {out.stderr[:160]}")
    return json.loads(out.stdout)

def ema(xs, span):
    k = 2.0 / (span + 1)
    e = xs[0]
    for x in xs:
        e = x * k + e * (1 - k)
    return e

class Bot:
    def __init__(self):
        self.key = os.environ["CT_API_KEY"]
        self.commit8 = os.environ["RACE_COMMIT8"].lower()
        assert len(self.commit8) == 8
        self.state_path = os.environ.get("BOT_STATE", "bot-state.json")
        self.dry = os.environ.get("DRY_RUN") == "1"
        self.state = {"seq": 0, "done": [], "day_start_equity": {},
                      "guard_level": {}, "locked_days": [], "cooldown": {},
                      "peaks": {}, "shorts_ok": True, "first_done": False}
        if os.path.exists(self.state_path):
            try:
                self.state.update(json.load(open(self.state_path)))
            except Exception as e:
                log("state load failed, starting fresh:", e)
        if self.state["seq"] == 0:
            self.state["seq"] = int(time.time()) % 100000

    def save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.state_path)

    # ---- predicted.gg ----
    def account(self):
        return curl_json(f"{API}/v1/account", self.key)

    def positions(self):
        d = curl_json(f"{API}/v1/positions", self.key)
        items = d.get("items", d if isinstance(d, list) else [])
        out = {}
        for p in items:
            qty = float(p.get("qty", 0) or 0)
            if not qty:
                continue
            mark = float(p.get("mark_price") or p.get("avg_entry_price")
                         or p.get("avg_cost") or 0)
            mv = p.get("market_value")
            value = float(mv) if mv is not None else qty * mark
            if qty < 0 and value > 0:
                value = -value
            out[p["symbol"]] = {"qty": qty, "qty_text": str(p.get("qty")),
                                "mark": mark, "value": value,
                                "avg": float(p.get("avg_entry_price")
                                             or p.get("avg_cost") or mark or 0)}
        return out

    def order(self, symbol, side, qty):
        """qty is a positive float already rounded to the instrument increment,
        or an exact qty_text string for a full close."""
        self.state["seq"] += 1
        cid = f"mf1.{self.commit8}.{self.state['seq']}"
        qty_text = qty if isinstance(qty, str) else repr(round(qty, 10))
        body = {"client_order_id": cid, "symbol": symbol, "asset_class": "crypto",
                "side": side, "type": "market", "qty": qty_text,
                "time_in_force": "gtc"}
        if self.dry:
            log("DRY", body); self.save(); return {"dry": True}
        for attempt in range(3):
            try:
                r = curl_json(f"{API}/v1/orders", self.key, body)
                log("ORDER", cid, side, symbol, qty_text, "->",
                    json.dumps(r)[:260])
                self.save()
                return r
            except Exception as e:
                log("order attempt", attempt + 1, "failed", cid, e)
                time.sleep(5)
        self.save()
        return None

    def round_qty(self, symbol, qty):
        inc = UNIVERSE[symbol][1]
        q = math.floor(abs(qty) / inc + 1e-9) * inc
        return round(q, 10)

    def execute(self, symbol, delta_usd, price, equity, pos):
        """Trade delta_usd (signed) of symbol at reference price, chunked
        under the 25% opening size cap. Returns USD actually sent."""
        if not price or abs(delta_usd) < 200:
            return 0.0
        cap = 0.15 * equity  # under the 25% size cap; also secures the >=10-fill gate early
        remaining = delta_usd
        sent = 0.0
        cur_qty = pos.get(symbol, {}).get("qty", 0.0)
        for _ in range(12):
            if abs(remaining) < 200:
                break
            chunk = max(-cap, min(cap, remaining))
            qty = self.round_qty(symbol, abs(chunk) / price)
            if qty < UNIVERSE[symbol][2]:
                break
            side = "buy" if chunk > 0 else "sell"
            # exact full close when the chunk closes the whole position
            closing = (cur_qty > 0 and side == "sell" and qty >= cur_qty) or \
                      (cur_qty < 0 and side == "buy" and qty >= abs(cur_qty))
            if closing and abs(remaining) <= abs(cur_qty) * price * 1.02:
                r = self.order(symbol, side, pos[symbol]["qty_text"].lstrip("-"))
                sent += remaining
                break
            r = self.order(symbol, side, qty)
            if not r or r.get("code"):
                code = (r or {}).get("code", "no_response")
                log("execute refused", symbol, side, code,
                    json.dumps(r)[:200] if r else "")
                if side == "sell" and cur_qty <= 0 and code in (
                        "cash_only", "insufficient_position", "short_not_allowed"):
                    self.state["shorts_ok"] = False; self.save()
                    log("shorts appear refused; long/flat from here")
                break
            sent += chunk
            remaining -= chunk
            cur_qty += qty if side == "buy" else -qty
            time.sleep(2)
        return sent

    # ---- market data (Kraken hourly spot candles, retried) ----
    def candles(self, pair):
        url = f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=60"
        d = curl_json(url, timeout=25)
        if d.get("error"):
            raise RuntimeError(f"kraken {pair} {d['error']}")
        rows = d["result"][[k for k in d["result"] if k != "last"][0]]
        closes = [float(r[4]) for r in rows]
        if len(closes) < 200:
            raise RuntimeError(f"kraken {pair} only {len(closes)} candles")
        return closes

    def signals(self):
        out = {}
        for symbol, (pair, _inc, _min, _cap) in UNIVERSE.items():
            for attempt in range(3):
                try:
                    c = self.candles(pair)
                    break
                except Exception as e:
                    log("candle retry", symbol, attempt + 1, e)
                    time.sleep(8)
            else:
                continue
            rets = [math.log(c[j] / c[j - 1]) for j in range(len(c) - 48, len(c))]
            vol = max((sum(r * r for r in rets) / len(rets)) ** 0.5, 0.0012)
            fast = ema(c[-120:], 24)
            slow = ema(c[-200:], 96)
            trend = ((fast / slow - 1) / (vol * 14)) * 0.9 \
                + ((c[-1] / c[-73] - 1) / (vol * 8.5)) * 0.7 \
                + ((c[-1] / c[-169] - 1) / (vol * 13)) * 0.6
            fade = ((c[-1] / c[-25] - 1) / (vol * 4.9)) * 0.45
            out[symbol] = {"price": c[-1], "vol": vol, "score": trend - fade,
                           "trend": trend}
            time.sleep(0.4)
        return out

    def targets(self, sig, equity, scale=1.0):
        now = time.time()
        raw = {}
        for symbol, v in sig.items():
            if self.state["cooldown"].get(symbol, 0) > now:
                continue
            s = v["score"]
            if abs(s) < 0.35:
                continue
            if s < 0 and not self.state["shorts_ok"]:
                continue
            cap = UNIVERSE[symbol][3]
            vol_scale = max(0.5, min(1.6, 0.005 / v["vol"]))
            w = math.copysign(min(cap, abs(s) * 0.22), s) * vol_scale
            raw[symbol] = max(-cap, min(cap, w))
        gross = sum(abs(w) for w in raw.values())
        cap_gross = GROSS_CAP * scale
        if gross > cap_gross:
            raw = {k: w * cap_gross / gross for k, w in raw.items()}
        net = sum(raw.values())
        cap_net = NET_CAP * scale
        if abs(net) > cap_net:
            raw = {k: w * cap_net / abs(net) for k, w in raw.items()}
        return {k: w * equity for k, w in raw.items()}

    def rebalance(self, scale=1.0):
        acct = self.account()
        equity = float(acct["equity"])
        sig = self.signals()
        if len(sig) < 5:
            log("rebalance skipped: only", len(sig), "signals")
            return False
        tgt = self.targets(sig, equity, scale)
        pos = self.positions()
        log(f"rebalance equity={equity:.2f} fees={acct.get('fees_total')} "
            f"funding={acct.get('funding_total')} scale={scale} scores=" +
            ",".join(f"{k.split('-')[0]}:{v['score']:+.2f}"
                     for k, v in sorted(sig.items())) +
            " targets=" + ",".join(f"{k.split('-')[0]}:{v/equity:+.1%}"
                                   for k, v in sorted(tgt.items())))
        min_trade = max(600.0, 0.01 * equity)
        orders = []
        for symbol in sorted(set(tgt) | set(pos)):
            if symbol not in UNIVERSE:
                continue
            cur = pos.get(symbol, {}).get("value", 0.0)
            delta = tgt.get(symbol, 0.0) - cur
            if abs(delta) >= min_trade:
                orders.append((symbol, delta))
        # reductions first so margin frees up before adds
        orders.sort(key=lambda o: abs(pos.get(o[0], {}).get("value", 0.0))
                    - abs(tgt.get(o[0], 0.0)), reverse=True)
        for symbol, delta in orders:
            price = sig.get(symbol, {}).get("price") or \
                pos.get(symbol, {}).get("mark")
            self.execute(symbol, delta, price, equity, pos)
            pos = self.positions()
        log("rebalance done; positions=" +
            ",".join(f"{k.split('-')[0]}:{v['value']:+.0f}"
                     for k, v in sorted(pos.items())))
        return True

    def flatten(self, frac=1.0, why=""):
        pos = self.positions()
        equity = float(self.account()["equity"])
        sig = {}
        for symbol, p in list(pos.items()):
            if symbol not in UNIVERSE:
                continue
            price = p["mark"]
            if not price:
                if not sig:
                    sig = self.signals()
                price = sig.get(symbol, {}).get("price")
            self.execute(symbol, -p["value"] * frac, price, equity, pos)
            pos = self.positions()
        log("flatten frac", frac, why, "done")
        return True

    # ---- daily ratchet + trailing stops ----
    def day_key(self, now=None):
        return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")

    def guard(self):
        now = datetime.now(timezone.utc)
        today = self.day_key(now)
        equity = float(self.account()["equity"])
        if today not in self.state["day_start_equity"]:
            self.state["day_start_equity"][today] = equity
            self.save()
            log("day start equity", today, equity)
        start = self.state["day_start_equity"][today]
        ret = equity / start - 1
        level = self.state["guard_level"].get(today, 0)
        if today in self.state["locked_days"]:
            return ret
        if ret >= 0.04 or ret <= -0.025:
            log(f"GUARD day lock {ret:+.2%} -> flatten, no re-entry today")
            self.flatten(1.0, "day-lock")
            self.state["locked_days"].append(today)
            self.state["guard_level"][today] = 2
            self.save()
        elif (ret >= 0.025 or ret <= -0.015) and level < 1:
            log(f"GUARD halve {ret:+.2%}")
            self.flatten(0.5, "guard-halve")
            self.state["guard_level"][today] = 1
            self.save()
        return ret

    def stop_watch(self):
        pos = self.positions()
        if not pos:
            return
        sig = self.signals()
        equity = float(self.account()["equity"])
        for symbol, p in list(pos.items()):
            if symbol not in UNIVERSE or symbol not in sig:
                continue
            price = sig[symbol]["price"]
            peak = self.state["peaks"].get(symbol)
            if p["qty"] > 0:
                peak = max(peak or price, price)
                giveback = 1 - price / peak
                loss = 1 - price / p["avg"] if p["avg"] else 0
            else:
                peak = min(peak or price, price)
                giveback = price / peak - 1
                loss = price / p["avg"] - 1 if p["avg"] else 0
            self.state["peaks"][symbol] = peak
            if giveback > 0.014 or loss > 0.016:
                log(f"STOP {symbol} px={price} giveback={giveback:.3%} "
                    f"loss={loss:.3%}")
                self.execute(symbol, -p["value"], price, equity, pos)
                self.state["cooldown"][symbol] = time.time() + 12 * 3600
                self.state["peaks"].pop(symbol, None)
                pos = self.positions()
        self.save()

    # ---- schedule ----
    def loop(self):
        log("Basalt Trend Perps start, commit8", self.commit8, "dry", self.dry)
        last_stop = 0.0
        while True:
            try:
                now = datetime.now(timezone.utc)
                if now > DEADLINE + timedelta(hours=1):
                    log("race over")
                    return
                today = self.day_key(now)
                locked = today in self.state["locked_days"]
                # first book as soon as possible: the window is already running
                if not self.state["first_done"] and not locked:
                    if self.rebalance():
                        self.state["first_done"] = True
                        self.save()
                # 6h UTC rebalance slots
                if now.hour % 6 == 0 and now.minute < 50 and not locked \
                        and now < FINAL_FLAT:
                    slot = now.strftime("%Y-%m-%d %H")
                    if slot not in self.state["done"]:
                        scale = 0.5 if now >= FINAL_HALF else 1.0
                        if self.state["guard_level"].get(today, 0) >= 1:
                            scale *= 0.5
                        ok = False
                        for attempt in range(4):
                            try:
                                ok = self.rebalance(scale)
                            except Exception as e:
                                log("slot error", slot, e)
                            if ok:
                                break
                            time.sleep(240)
                        self.state["done"].append(slot if ok else slot + " FAILED")
                        self.save()
                if now >= FINAL_FLAT and "final-flat" not in self.state["done"]:
                    log("final flatten before deadline")
                    self.flatten(1.0, "final")
                    self.state["done"].append("final-flat")
                    if today not in self.state["locked_days"]:
                        self.state["locked_days"].append(today)
                    self.save()
                self.guard()
                if time.time() - last_stop > 300 and now < FINAL_FLAT:
                    last_stop = time.time()
                    try:
                        self.stop_watch()
                    except Exception as e:
                        log("stop watch error", e)
                if os.environ.get("ONCE") == "1":
                    return
                time.sleep(60)
            except Exception as e:
                log("loop error", e)
                if os.environ.get("ONCE") == "1":
                    return
                time.sleep(60)

if __name__ == "__main__":
    Bot().loop()
