#!/usr/bin/env python3
"""hypeholo - self-hosted Hyperliquid copy-trading bot (fixed ratio) with safety rails + Telegram control.
Uses the official hyperliquid-python-sdk. MIT licensed, no warranty - see LICENSE and README.md.

SAFETY DESIGN
- Trades through an API (agent) wallet: it can place orders but can NEVER withdraw.
- Run it on a dedicated sub-account / wallet that holds only the copy funds.
- DRY_RUN = True by default: logs the orders it WOULD place. Switch to live with /live confirm (Telegram) or by editing.
- Only copies positions the target opens AFTER the bot starts; never touches positions it didn't open itself.
- Limit IOC orders capped at MAX_SLIPPAGE from mid (no market orders).
- Per-coin cap, optional total cap, kill switch, sanity pauses. Reads YOUR real positions every loop (restart-safe).
- Telegram: only answers YOUR chat id. The API wallet key never goes through Telegram (it stays in secret.json).

Setup:  python3 -m venv venv && venv/bin/pip install -r requirements.txt
        secret.json (chmod 600) - API wallet key + addresses (see secret.example.json)
        settings.json - {"TARGET": "0x..."}: the wallet to copy (see settings.example.json)
        venv/bin/python livecopy.py tgsetup   (paste BotFather token, then message your bot once; saves tg.json)
Run:    as a systemd service (livecopy.service), or: venv/bin/python -u livecopy.py
Status: venv/bin/python livecopy.py status        (or /status in Telegram)
Stop:   sudo systemctl stop livecopy        (positions stay open)
"""
import json, os, re, sys, time, csv, math, threading, urllib.request, urllib.parse
from datetime import datetime, timezone

# ================= settings (defaults; Telegram /set overrides are saved in settings.json) =================
TARGET = ""                 # wallet to copy - set it in settings.json ({"TARGET": "0x..."}) or here; the bot won't start without it
DRY_RUN = True              # True = simulate only
DEXES = ["", "xyz", "cash"] # main perps + xyz stocks + dreamcash (cash uses USDT0 margin)
POLL_SEC = 5
MAX_SLIPPAGE = 0.005        # orders never execute worse than 0.5% from mid
MIN_ORDER_USD = 11.0        # Hyperliquid minimum is $10
MAX_POS_FRAC = 0.40         # per-coin cap as share of your equity; None = no cap
MAX_GROSS = None            # total exposure cap (e.g. 2.0 = 2x equity); None = no cap
FOLLOW_LEVERAGE = True      # use his leverage and margin mode (cross/isolated) on each coin
LEVERAGE = 5                # fallback leverage if his can't be read
MIN_DAY_VOLUME = None       # skip coins below this daily volume; None = copy everything he trades
MAX_SPREAD = None           # skip if bid/ask spread above this; None = off (MAX_SLIPPAGE still protects fills)
KILL_DRAWDOWN = 0.10        # overall stop-loss: equity down 10% from start -> close everything and halt
DAILY_LOSS = None           # e.g. 0.10 = close all & pause for the day after -10% in one day; None = off
REBAL_FRAC = 0.05           # follow his adds/trims when they change your size by >5% (anti-churn)
UPSIZE_SMALL = True         # round his small-but-meaningful positions up to the minimum
UPSIZE_MIN_FRAC = 0.01      #   ...only when his position is >= 1% of his account
TARGET_JUMP = 0.5           # his equity jumps/drops >50% between checks -> skip that cycle
MAX_ENTRY_GAP = 0.015       # never open/add more than 1.5% worse than his price; waits (retries) if price is past that
MAX_OPEN_EDGE = 0.03        # he opened >3% better than the market (dislocation buy you can't get) -> ignore that position until he closes it
LIVE_FEED = True            # websocket: wake instantly when he trades (5s polling always runs as the fallback)
COOL_S = 20                  # after an order error with unknown result, leave that coin alone this long
EXPECT_S = 10                # after a fill, trust the expected position for up to 10 s if HL still shows the old one
NOTE_REPEAT_S = 3600        # same kind of note for the same coin: at most once per hour
MIN_WAKE_GAP = 1.0          # at most one feed-triggered check per second (his TWAPs send thousands of slices)
CLOSE_SLIPPAGE = 0.02       # every close (copied close/trim, /closeall, kill switch): max slippage from mid. /close_slippage 2%
CLOSE_MAX_SLIPPAGE = 0.05   # /closeall + kill switch: if still not flat, each retry widens by +50% of CLOSE_SLIPPAGE up to this (or CLOSE_SLIPPAGE if higher)
INCLUDE_HYPE = True         # count his staked + spot HYPE in his equity (1:1 with his whole account, not just his cash)
SKIP_RULES = {}             # never copy these, e.g. {"HYPE": "short"}; side = long / short / both. /set SKIP_RULES HYPE:short
# =========================================================================================================
EDITABLE = {  # name: (type, nullable)
    "MAX_SLIPPAGE": (float, False), "MAX_POS_FRAC": (float, True), "MAX_GROSS": (float, True),
    "FOLLOW_LEVERAGE": (bool, False), "LEVERAGE": (int, False), "MIN_DAY_VOLUME": (float, True),
    "MAX_SPREAD": (float, True), "KILL_DRAWDOWN": (float, False), "DAILY_LOSS": (float, True),
    "REBAL_FRAC": (float, False), "UPSIZE_SMALL": (bool, False), "UPSIZE_MIN_FRAC": (float, False),
    "MAX_ENTRY_GAP": (float, True), "MAX_OPEN_EDGE": (float, True), "LIVE_FEED": (bool, False),
    "INCLUDE_HYPE": (bool, False), "SKIP_RULES": (dict, True), "CLOSE_SLIPPAGE": (float, False),
}
RANGES = {"CLOSE_SLIPPAGE": (0.001, 0.2), "MAX_ENTRY_GAP": (0.001, 0.2), "MAX_OPEN_EDGE": (0.005, 0.5), "MAX_SLIPPAGE": (0.0005, 0.05), "MAX_POS_FRAC": (0.01, 5), "MAX_GROSS": (0.1, 20), "LEVERAGE": (1, 50),
          "KILL_DRAWDOWN": (0.01, 0.9), "DAILY_LOSS": (0.01, 0.9), "REBAL_FRAC": (0, 0.5), "UPSIZE_MIN_FRAC": (0, 1),
          "MAX_SPREAD": (0.0001, 0.1), "MIN_DAY_VOLUME": (0, 1e12)}
DIR = os.path.dirname(os.path.abspath(__file__))
SECRET = os.path.join(DIR, "secret.json")
TGCFG = os.path.join(DIR, "tg.json")
SETTINGS = os.path.join(DIR, "settings.json")
STATE = os.path.join(DIR, "live_state.json")
TRADES = os.path.join(DIR, "live_trades.csv")
HALT = os.path.join(DIR, "HALT")
STABLES = ("USDC", "USDT0", "USDE", "USDH")
LOCK = threading.RLock()
WAKE = threading.Event()        # set by the live feed when the target trades
WS_URL = "wss://api.hyperliquid.xyz/ws"


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ---------------- Telegram (stdlib only) ----------------
class TG:
    def __init__(self):
        self.ok = os.path.exists(TGCFG)
        if self.ok:
            c = json.load(open(TGCFG))
            self.token, self.chat = c["token"], int(c["chat_id"])
        self.err_seen = {}

    def api(self, method, params, timeout=40):
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        data = urllib.parse.urlencode(params).encode()
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=timeout) as r:
            return json.loads(r.read())

    def send(self, text):
        if not self.ok:
            return
        try:
            self.api("sendMessage", {"chat_id": self.chat, "text": text[:4000], "disable_web_page_preview": "true"}, 15)
        except Exception as e:
            print(f"{now()} telegram send failed: {e}", flush=True)


tg = TG()


def log(msg, notify=False):
    print(f"{now()} {msg}", flush=True)
    if notify:
        tg.send(msg)


def log_error(msg):
    print(f"{now()} error: {msg}", flush=True)
    key = msg[:80]
    if time.time() - tg.err_seen.get(key, 0) > 900:          # same error at most every 15 min
        tg.err_seen[key] = time.time()
        tg.send(f"⚠️ error: {msg[:500]}")


# ---------------- settings & state ----------------
def apply_overrides():
    global TARGET, DRY_RUN
    if not os.path.exists(SETTINGS):
        return
    o = json.load(open(SETTINGS))
    for k, v in o.items():
        if k in EDITABLE or k in ("TARGET", "DRY_RUN"):
            globals()[k] = v


def save_override(k, v):
    o = json.load(open(SETTINGS)) if os.path.exists(SETTINGS) else {}
    o[k] = v
    tmp = SETTINGS + ".tmp"; json.dump(o, open(tmp, "w"), indent=1); os.replace(tmp, SETTINGS)
    globals()[k] = v


def load_state():
    if os.path.exists(STATE):
        s = json.load(open(STATE))
    else:
        s = {}
    for k, v in {"skip": None, "managed": [], "start_equity": None, "day": None, "day_start_equity": None,
                 "last_target_eq": None, "paused_until_day": None, "paused": False, "orders_today": 0, "cmp": None, "closing": None}.items():
        s.setdefault(k, v)
    return s


def save_state(s):
    tmp = STATE + ".tmp"; json.dump(s, open(tmp, "w"), indent=1); os.replace(tmp, STATE)


# ---------------- exchange layer ----------------
class Bot:
    def __init__(self):
        from hyperliquid.exchange import Exchange
        from hyperliquid.utils import constants
        import eth_account
        cfg = json.load(open(SECRET))
        self.account = (cfg.get("vault_address") or cfg["account_address"]).lower()
        wallet = eth_account.Account.from_key(cfg["secret_key"])
        self.ex = Exchange(wallet, constants.MAINNET_API_URL, account_address=cfg["account_address"],
                           vault_address=cfg.get("vault_address") or None, perp_dexs=DEXES)
        self.info = self.ex.info
        self.szdec = {}
        for d in DEXES:
            for u in self.info.meta(dex=d)["universe"]:
                self.szdec[u["name"]] = u["szDecimals"]
        self.lev_set, self.notes, self.his_lev, self.last_lev, self.modes = {}, {}, {}, {}, {}
        self.his_entry, self.last_entry, self.ref = {}, {}, {}   # target's avg entry / latest fill price per coin
        self.my_last, self.expect = {}, {}                         # our last position read / {coin: (t, before, after)} after fills
        self.cool = {}                                             # coin -> time until which we don't trade it (unknown order result)
        self.hype_cache = {}

    def unified(self, addr):
        """True if the account is in unified/portfolio-margin mode (balances live in spot state). Cached 1h."""
        c = self.modes.get(addr)
        if not c or time.time() - c[1] > 3600:
            try:
                m = self.info.post("/info", {"type": "userAbstraction", "user": addr})
            except Exception:
                m = c[0] if c else "unknown"
            self.modes[addr] = (m, time.time())
        return self.modes[addr][0] in ("unifiedAccount", "portfolioMargin")

    def stables(self, addr):
        return sum(float(b["total"]) for b in self.info.spot_user_state(addr)["balances"] if b["coin"] in STABLES)

    def positions(self, addr):
        """Returns (equity, {coin: size}). Unified accounts: stablecoin balances (they already include unrealized PnL). Standard: perp account values."""
        eq, upnl, pos = 0.0, 0.0, {}
        self.last_lev, self.last_entry = {}, {}
        for d in DEXES:
            st = self.info.user_state(addr, dex=d)
            eq += float(st["marginSummary"]["accountValue"])
            for ap in st.get("assetPositions", []):
                p = ap["position"]
                z = float(p["szi"])
                if z:
                    pos[p["coin"]] = z
                    self.last_entry[p["coin"]] = float(p.get("entryPx") or 0)
                    upnl += float(p.get("unrealizedPnl") or 0)
                    lv = p.get("leverage") or {}
                    if lv.get("value"):
                        self.last_lev[p["coin"]] = (lv.get("type", "cross") == "cross", int(lv["value"]))
        if self.unified(addr):
            eq = self.stables(addr)          # unified: the USDC balance already includes unrealized PnL (checked vs HL's own account value)
        if addr == self.account:
            pos = self.fix_stale(pos)
            self.my_last = dict(pos)
        return eq, pos

    def details(self, addr):
        """Per-position display data for /status (read-only, not used for trading)."""
        out = {}
        for d in DEXES:
            for ap in self.info.user_state(addr, dex=d).get("assetPositions", []):
                p = ap["position"]
                if float(p["szi"]):
                    lv = p.get("leverage") or {}
                    out[p["coin"]] = {"sz": float(p["szi"]), "value": float(p.get("positionValue") or 0),
                                      "entry": float(p.get("entryPx") or 0), "liq": float(p["liquidationPx"]) if p.get("liquidationPx") else None,
                                      "margin": float(p.get("marginUsed") or 0), "pnl": float(p.get("unrealizedPnl") or 0),
                                      "roe": float(p.get("returnOnEquity") or 0), "lev": lv.get("value"), "mode": lv.get("type", "cross")}
        return out

    def fix_stale(self, pos):
        """HL's info servers can lag a fill by ~1 s. If a read right after our fill still shows the pre-fill size,
        use the size we know we have, so the same order is never sent twice."""
        now_t = time.time()
        for c, (t, before, after) in list(self.expect.items()):
            got = pos.get(c, 0.0)
            tol = 10 ** -(self.szdec.get(c, 2) + 1)
            if now_t - t > EXPECT_S or abs(got - after) <= tol:
                del self.expect[c]                                 # caught up (or too old to trust)
            elif abs(got - before) <= tol:
                if abs(after) > tol:
                    pos[c] = after
                else:
                    pos.pop(c, None)
        return pos

    def his_pnl(self, key="allTime"):
        """Target's cumulative PnL from Hyperliquid (whole account incl. spot/HYPE by default; excludes
        deposits/withdrawals). None on failure."""
        try:
            pf = self.info.post("/info", {"type": "portfolio", "user": TARGET})
            return float(next(w for k, w in pf if k == key)["pnlHistory"][-1][1])
        except Exception:
            return None

    def target_equity_extra(self):
        """Standard-mode target: add his idle spot stablecoins (unified mode already counts them).
        INCLUDE_HYPE: also add his staked + spot HYPE, so sizing is 1:1 with his whole account."""
        try:
            extra = 0.0 if self.unified(TARGET) else self.stables(TARGET)
        except Exception:
            extra = 0.0
        if INCLUDE_HYPE:
            extra += self.hype_value(TARGET)          # raises only if it never worked -> cycle skipped, nothing traded
        return extra

    def hype_value(self, addr):
        """USD value of staked (delegated + undelegated + pending withdrawal) + spot HYPE. Refreshed every 60 s;
        on an API error it keeps the last good value, so a glitch can't suddenly resize every position."""
        c = self.hype_cache.get(addr)
        if c and time.time() - c[1] < 60:
            return c[0]
        try:
            d = self.info.post("/info", {"type": "delegatorSummary", "user": addr}) or {}
            q = sum(float(d.get(k) or 0) for k in ("delegated", "undelegated", "totalPendingWithdrawal"))
            q += sum(float(b["total"]) for b in self.info.spot_user_state(addr)["balances"] if b["coin"] == "HYPE")
            v = q * float(self.info.all_mids()["HYPE"])
            self.hype_cache[addr] = (v, time.time(), q)
            return v
        except Exception:
            if c:
                return c[0]
            raise

    def mids(self):
        out = {}
        for d in DEXES:
            for k, v in self.info.all_mids(dex=d).items():
                if not k.startswith("@"):
                    out[k if (not d or ":" in k) else f"{d}:{k}"] = float(v)
        return out

    def liquid(self, coin):
        if MIN_DAY_VOLUME is None and MAX_SPREAD is None:
            return True
        try:
            d = coin.split(":")[0] if ":" in coin else ""
            body = {"type": "metaAndAssetCtxs"}
            if d:
                body["dex"] = d
            meta, ctxs = self.info.post("/info", body)
            vol = next(float(c.get("dayNtlVlm") or 0) for u, c in zip(meta["universe"], ctxs) if u["name"] == coin)
            book = self.info.l2_snapshot(coin)["levels"]
            bid, ask = float(book[0][0]["px"]), float(book[1][0]["px"])
            spread = (ask - bid) / ((ask + bid) / 2)
            ok = (MIN_DAY_VOLUME is None or vol >= MIN_DAY_VOLUME) and (MAX_SPREAD is None or spread <= MAX_SPREAD)
            if not ok:
                self.note(coin, f"skipped: day volume ${vol:,.0f}, spread {spread:.3%}")
            return ok
        except Exception as e:
            self.note(coin, f"skipped: liquidity check failed ({e})")
            return False

    def his_px(self, coin, since_ms, side=None):
        try:
            f = [x for x in self.info.user_fills_by_time(TARGET, int(since_ms), aggregate_by_time=True)
                 if x["coin"] == coin and (side is None or x["side"] == side)]
            q = sum(float(x["sz"]) for x in f)
            return sum(float(x["sz"]) * float(x["px"]) for x in f) / q if q else None
        except Exception:
            return None

    def rnd_sz(self, coin, sz):
        d = self.szdec.get(coin, 2)
        return math.floor(abs(sz) * 10 ** d) / 10 ** d

    def rnd_px(self, coin, px):
        return round(float(f"{px:.5g}"), max(0, 6 - self.szdec.get(coin, 2)))

    def note(self, coin, reason):
        """Log + notify why a copy was skipped/changed. Repeats of the same kind of note (same text with the
        numbers ignored) are sent at most once per NOTE_REPEAT_S per coin, so a retrying check can't spam."""
        kind = re.sub(r"[-+]?\$?[\d][\d,.]*%?", "#", reason)
        last = self.notes.get(coin)
        if not last or last[0] != kind or time.time() - last[1] > NOTE_REPEAT_S:
            self.notes[coin] = (kind, time.time())
            log(f"NOTE {coin}: {reason}", notify=True)

    def order(self, coin, delta, mid, reduce_only, his, s, slip=None, rebalance=False):
        slip = slip or MAX_SLIPPAGE
        sz = self.rnd_sz(coin, delta)
        if sz * mid < MIN_ORDER_USD:
            if abs(delta) * mid < MIN_ORDER_USD * 0.95 or reduce_only:
                self.note(coin, f"change of ${abs(delta) * mid:.2f} is below the ${MIN_ORDER_USD:.0f} minimum - skipped")
                return 0.0
            d = self.szdec.get(coin, 2)
            sz = math.ceil(MIN_ORDER_USD / mid * 10 ** d) / 10 ** d
        is_buy = delta > 0
        lim = mid * (1 + slip) if is_buy else mid * (1 - slip)
        if his and not reduce_only:
            self.ref[coin] = his                                   # remember his latest add price (trims never move it)
        ref = his or self.ref.get(coin) or self.his_entry.get(coin)
        if not reduce_only:
            his = his or ref                                       # opens/adds: show the gap vs the target's price even when entering later
        # closes: show a gap only when copying an actual target fill (never on /closeall or kill-switch closes)
        if not reduce_only and MAX_ENTRY_GAP and ref:
            worst = ref * (1 + MAX_ENTRY_GAP) if is_buy else ref * (1 - MAX_ENTRY_GAP)
            if (is_buy and mid > worst) or (not is_buy and mid < worst):
                log(f"{coin}: price {mid:.6g} is {abs(mid / ref - 1):.2%} past the target's {ref:.6g} - waiting")
                if rebalance:
                    self.note(coin, f"rebalance top-up skipped (your size fell behind the target's % of equity): price {mid:.6g} "
                                    f"is {abs(mid / ref - 1):.1%} past the target's entry {ref:.6g} - not chasing")
                else:
                    self.note(coin, f"price moved more than {MAX_ENTRY_GAP:.1%} past the target's price {ref:.6g} - not chasing; will enter if it comes back")
                return 0.0
            lim = min(lim, worst) if is_buy else max(lim, worst)
        px = self.rnd_px(coin, lim)
        filled, avg, result = 0.0, None, "DRY_RUN"
        if not DRY_RUN:
            if not reduce_only:
                want_lev = self.his_lev.get(coin, (True, LEVERAGE)) if FOLLOW_LEVERAGE else (True, LEVERAGE)
                if self.lev_set.get(coin) != want_lev:
                    try:
                        r = self.ex.update_leverage(want_lev[1], coin, is_cross=want_lev[0])
                        log(f"leverage {coin} -> {want_lev[1]}x {'cross' if want_lev[0] else 'isolated'}: {str(r)[:80]}")
                    except Exception as e:
                        log(f"leverage set failed for {coin}: {e}")
                    self.lev_set[coin] = want_lev
            try:
                r = self.ex.order(coin, is_buy, sz, px, {"limit": {"tif": "Ioc"}}, reduce_only=reduce_only)
            except Exception as e:                                 # timeout / 5xx: the order may or may not have gone through
                self.cool[coin] = time.time() + COOL_S
                log_error(f"{coin} order error ({e}); result unknown - not touching {coin} for {COOL_S}s, then re-checking")
                return 0.0
            try:
                res = r["response"]["data"]["statuses"][0]
                if "filled" in res:
                    filled, avg, result = float(res["filled"]["totalSz"]), float(res["filled"]["avgPx"]), "filled"
                else:
                    result = json.dumps(res)[:160]
            except Exception:
                result = json.dumps(r)[:160]
            if filled > 0:
                before = self.my_last.get(coin, 0.0)
                after = before + (filled if is_buy else -filled)
                self.expect[coin] = (time.time(), before, after)
                if abs(after) > 10 ** -(self.szdec.get(coin, 2) + 1):
                    self.my_last[coin] = after
                else:
                    self.my_last.pop(coin, None)
            if result == "filled" and filled < sz * 0.999:
                result = f"PARTIAL {filled}/{sz} (rest would have filled worse than {slip:.1%})"
            elif result != "filled":
                result = "FAILED " + result
        gap = "" if not (avg and his) else f"{(avg / his - 1) * (1 if is_buy else -1) * 1e4:.1f}"
        new = not os.path.exists(TRADES)
        with open(TRADES, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "coin", "side", "size", "filled_sz", "limit_px", "fill_px", "his_px", "gap_bps", "reduce_only", "result"])
            w.writerow([now(), coin, "BUY" if is_buy else "SELL", sz, filled if not DRY_RUN else "", px, avg or "",
                        f"{his:.6g}" if his else "", gap, reduce_only, result])
        s["orders_today"] = s.get("orders_today", 0) + 1
        icon = "🧪" if DRY_RUN else ("✅" if result == "filled" else "⚠️")
        kind = "close" if reduce_only else "open/add"
        msg = (f"{icon} {'[DRY] ' if DRY_RUN else ''}{'BUY' if is_buy else 'SELL'} {sz} {coin} ({kind}) "
               f"≈${sz * (avg or mid):,.2f} @ {avg or px}" + (f" | target {his:.6g}, gap {gap} bps" if gap else "") + f"\n{result}")
        log(msg.replace("\n", " -> "), notify=True)
        if DRY_RUN:
            dp = s.setdefault("dry_pos", {})
            dp[coin] = dp.get(coin, 0.0) + (sz if is_buy else -sz)
            if abs(dp[coin]) < 1e-12:
                dp.pop(coin)
        return filled if not DRY_RUN else sz

    def close_all(self, s, reason):
        """Starts closing every bot position. flatten() keeps retrying on every check (even halted/paused,
        and across restarts) with wider slippage until nothing is left."""
        log(f"🛑 CLOSING ALL bot positions: {reason}", notify=True)
        s["closing"] = {"reason": reason, "tries": 0}
        self.flatten(s)

    def flatten(self, s):
        c = s["closing"]
        mine = dict(s.get("dry_pos", {})) if DRY_RUN else self.positions(self.account)[1]
        px = self.mids()
        left, dust = {}, []
        for k, z in mine.items():
            if k in s["managed"] and k in px:
                if abs(z) * px[k] >= MIN_ORDER_USD:
                    left[k] = z
                else:
                    dust.append(k)
        if not left:
            log("✅ All bot positions closed." + (f" Dust under ${MIN_ORDER_USD:.0f} left in {', '.join(dust)} - close it in the app."
                                                 if dust else ""), notify=True)
            s["closing"] = None
            return
        c["tries"] += 1
        slip = min(CLOSE_SLIPPAGE * (1 + 0.5 * (c["tries"] - 1)), max(CLOSE_MAX_SLIPPAGE, CLOSE_SLIPPAGE))
        if c["tries"] in (2, 4) or c["tries"] % 12 == 0:
            log(f"🛑 still closing ({c['reason']}): {', '.join(left)} open after {c['tries'] - 1} tries - "
                f"retrying at up to {slip:.1%} from mid", notify=True)
        for k, z in left.items():
            if self.cool.get(k, 0) > time.time():
                continue
            self.order(k, -z, px[k], True, None, s, slip=slip)


# ---------------- Telegram commands ----------------
HELP = """Commands
📊 Info
/status – equity, PnL, you vs target, both position lists
/trades [n] – last n orders (default 5)
/settings – all current settings

▶️ Control
/pause – stop copying new trades (open positions stay)
/resume – start again; target positions you don't hold are ignored (⏸)
/unignore COIN … · /unignore all – copy ignored ⏸ positions now (late entry; waits if the price is more than MAX_ENTRY_GAP worse than the target's entry). /unignore alone lists them
/closeall confirm – close all bot positions and pause
/live confirm · /dry – real trading on / simulation only
/unhalt confirm – clear the kill switch, reset start equity, resume
/resetstart – start equity = current (use after a deposit/withdrawal)
/target 0xADDR confirm – copy another wallet (only when flat)

⚙️ Settings (/set NAME VALUE; 'none' turns off where allowed)
/set SKIP_RULES HYPE:short – never copy those (long/short/both; several: A:short,B:both; none to clear)
/set MAX_ENTRY_GAP 0.5% – never open/add worse than this vs the target's price
/set MAX_SLIPPAGE 0.5% – opens/adds: never fill worse than this vs the current market
/close_slippage 2% – every close (copied closes, /closeall, kill switch): never fill worse than this; /closeall and the kill switch widen it up to 5% on retries if still not flat
/set MAX_POS_FRAC 200% – per-coin cap as % of your equity
/set KILL_DRAWDOWN 31% – close everything and halt at this loss from start
Others: MAX_GROSS, FOLLOW_LEVERAGE, LEVERAGE, DAILY_LOSS, REBAL_FRAC, UPSIZE_SMALL, UPSIZE_MIN_FRAC, MAX_OPEN_EDGE, MIN_DAY_VOLUME, MAX_SPREAD, LIVE_FEED, INCLUDE_HYPE

Status icons: ⏸ ignored (opened before you copied / resumed) · ⛔ never copied (SKIP_RULES)"""


def rule_skips(c, z):
    """True if SKIP_RULES says never to copy his position z in coin c"""
    side = (SKIP_RULES or {}).get(c)
    return side == "both" or (side == "short" and z < 0) or (side == "long" and z > 0)


def fpx(x):
    return "none" if not x else f"{x:,.6g}" if x >= 1 else f"{x:.5g}"


def pos_lines(c, z, d, tag="", show_profit=True):
    """Two lines per position, like the HL app: market / side·leverage / size·mode, then value, entry, liq, margin, profit."""
    side = "Long" if z > 0 else "Short"
    if not d:
        return [f"• {c} {side} {abs(z):g}{tag}"]
    pnl = d["pnl"]
    tail = f"profit {'+' if pnl >= 0 else '-'}{money(abs(pnl))} ({d['roe']:+.1%})" if show_profit else f"ROI {d['roe']:+.1%}"
    return [f"• {c} {side} · {d['lev'] or '?'}x · {abs(d['sz']):g} {c.split(':')[-1]} · {d['mode']}{tag}",
            f"   value {money(d['value'])} · entry {fpx(d['entry'])} · liq {fpx(d['liq'])} · margin {money(d['margin'])} · {tail}"]


def money(v):
    a = abs(v)
    t = f"${a / 1e6:.2f}M" if a >= 1e6 else f"${a / 1e3:.1f}k" if a >= 1e4 else f"${a:,.0f}" if a >= 1000 else f"${a:,.2f}"
    return ("-" if v < 0 else "") + t


def track_copied(s, eligible, px, t_ms):
    """Target's PnL on the positions you copy (not ignored ⏸, not SKIP_RULES ⛔), marked to market between checks:
    each check adds (their size at the previous check) x (price change). Gaps over 60 s (bot paused/off) are not counted."""
    c = s.get("cmp")
    if not c or "trk" not in c:
        return
    tr = c["trk"]
    if tr["t"] and t_ms - tr["t"] <= 60000:
        for k, z in tr["z"].items():
            if k in px and k in tr["px"]:
                tr["pnl"] += z * (px[k] - tr["px"][k])
    tr["t"], tr["z"] = t_ms, dict(eligible)
    tr["px"] = {k: px[k] for k in eligible if k in px}


def cmp_line(bot, s, my_eq):
    c, st = s.get("cmp"), s.get("start_equity")
    if not c or not st:
        return None
    if not c.get("his_eq") or not c.get("v2"):
        return None
    day = datetime.fromtimestamp(c["t"] / 1000, timezone.utc).strftime("%b %d")
    mine = my_eq / (c.get("my_eq") or st) - 1
    copied = c["trk"]["pnl"] / c["his_eq"]
    out = f"📊 Since {day}, copied trades: you {mine:+.2%} · target {copied:+.2%} · copy cost {mine - copied:+.2%}"
    pnl = bot.his_pnl()
    if pnl is not None:
        out += f"\n🌐 Target whole account since {day}: {(pnl - c['his_pnl']) / c['his_eq']:+.2%}"
    return out


def fmt_status(bot, s):
    my_eq, mine = bot.positions(bot.account)
    my_entry = dict(bot.last_entry)
    if DRY_RUN:
        mine = dict(s.get("dry_pos", {}))
    t_eq, t_pos = bot.positions(TARGET)
    t_eq += bot.target_equity_extra()
    his_entry = dict(bot.last_entry)
    px = bot.mids()
    st = s.get("start_equity") or my_eq or 1
    skip = s.get("skip") or {}
    if s.get("closing"):
        head = f"🛑 CLOSING ALL ({s['closing']['reason'][:60]}) · retry {s['closing']['tries']}"
    elif os.path.exists(HALT):
        head = "🔴 HALTED · kill switch fired"
    elif s.get("paused"):
        head = "⏸ PAUSED"
    else:
        head = "🧪 DRY RUN" if DRY_RUN else "🟢 LIVE"
    pnl = my_eq - st
    lines = [head, "",
             f"💰 {money(my_eq)}   PnL {'+' if pnl >= 0 else ''}{money(pnl)} ({my_eq / st - 1:+.2%})",
             f"🛑 Kill switch {money(st * (1 - KILL_DRAWDOWN))} (−{KILL_DRAWDOWN:.0%})",
             cmp_line(bot, s, my_eq) or "📊 comparison starts after the next check",
             f"🎯 {TARGET[:6]}…{TARGET[-4:]} · equity {money(t_eq)}" + (
                 f" (incl. {bot.hype_cache[TARGET][2]:,.1f} HYPE ≈ {money(bot.hype_cache[TARGET][0])})"
                 if INCLUDE_HYPE and TARGET in getattr(bot, "hype_cache", {}) else ""),
             f"⚙️ cap {MAX_POS_FRAC:.0%} · gap {MAX_ENTRY_GAP:.1%} · slip {MAX_SLIPPAGE:.1%} · close slip {CLOSE_SLIPPAGE:.1%} · feed {'on' if LIVE_FEED else 'off'}"
             if MAX_POS_FRAC and MAX_ENTRY_GAP else f"⚙️ slip {MAX_SLIPPAGE:.1%} · close slip {CLOSE_SLIPPAGE:.1%}", "",
             "📈 Your positions"]
    if mine:
        try:
            md = {} if DRY_RUN else bot.details(bot.account)
        except Exception:
            md = {}
        for c, z in mine.items():
            if c in md:
                lines += pos_lines(c, z, md[c])
            else:
                p, e = px.get(c, 0), my_entry.get(c)
                chg = f"  {(p / e - 1) * (1 if z > 0 else -1):+.1%}" if e and p else ""
                lines.append(f"• {c} {'long' if z > 0 else 'short'} {money(abs(z) * p)}{chg}")
    else:
        lines.append("• none")
    n_ign = sum(1 for c, z in t_pos.items() if c in skip or rule_skips(c, z))
    lines += ["", f"👤 Target positions ({len(t_pos)}" + (f", {n_ign} ignored)" if n_ign else ")")]
    try:
        td = bot.details(TARGET)
    except Exception:
        td = {}
    for c, z in sorted(t_pos.items(), key=lambda kv: -abs(kv[1]) * px.get(kv[0], 0)):
        tag = "  ⛔" if rule_skips(c, z) else ("  ⏸" if c in skip else "")
        if c in td:
            lines += pos_lines(c, z, td[c], tag, show_profit=False)
        else:
            p, e = px.get(c, 0), his_entry.get(c)
            chg = f"  {(p / e - 1) * (1 if z > 0 else -1):+.1%}" if e and p else ""
            lines.append(f"• {c} {'long' if z > 0 else 'short'} {money(abs(z) * p)}{chg}{tag}")
    if not t_pos:
        lines.append("• none")
    if any(c in skip and not rule_skips(c, z) for c, z in t_pos.items()):
        lines.append("⏸ = ignored (opened before you started copying / resumed) - /unignore COIN to copy it")
    if any(rule_skips(c, z) for c, z in t_pos.items()):
        lines.append(f"⛔ = never copied (SKIP_RULES {SKIP_RULES}); not in 'copied trades', only in 'whole account'")
    return "\n".join(lines)


def handle(cmd, args, bot, s):
    confirm = "confirm" in args
    if cmd in ("/help", "/start"):
        return HELP
    if cmd == "/status":
        return fmt_status(bot, s)
    if cmd == "/trades":
        n = int(args[0]) if args and args[0].isdigit() else 5
        if not os.path.exists(TRADES):
            return "No orders yet."
        rows = list(csv.DictReader(open(TRADES)))[-n:]
        return "\n".join(f"{r['time'][5:16]} {r['side']} {r['size']} {r['coin']} @ {r['fill_px'] or r['limit_px']} – {r['result'][:40]}" for r in rows)
    if cmd == "/settings":
        return "\n".join([f"TARGET = {TARGET}", f"DRY_RUN = {DRY_RUN}"] + [f"{k} = {globals()[k]}" for k in EDITABLE])
    if cmd == "/set":
        if len(args) < 2 or args[0].upper() not in EDITABLE:
            return "Usage: /set NAME VALUE\nEditable: " + ", ".join(EDITABLE)
        k, raw = args[0].upper(), args[1].lower()
        typ, nullable = EDITABLE[k]
        if typ is dict:                                            # SKIP_RULES: "HYPE:short,FOO:both" or none
            if raw in ("none", "off", "{}"):
                save_override(k, {}); return f"{k} cleared - copying every coin again"
            rules = {}
            for part in " ".join(args[1:]).replace(" ", ",").split(","):
                if not part:
                    continue
                head, _, last = part.rpartition(":")
                if head and last.lower() in ("long", "short", "both"):
                    coin, side = head, last.lower()
                elif not head or head.lower() in [d for d in DEXES if d]:  # "HYPE" or "xyz:SNDK" without a side = both
                    coin, side = part, "both"
                else:
                    return f"Bad side '{last}'. Use long, short or both, e.g. /set SKIP_RULES HYPE:short"
                if ":" in coin:                                    # builder-dex coin, e.g. xyz:SNDK
                    dex, _, sym = coin.partition(":"); coin = dex.lower() + ":" + sym.upper()
                elif coin.islower():                               # typed all-lowercase -> ticker case (kPEPE etc. type as-is)
                    coin = coin.upper()
                if not coin:
                    return "Usage: /set SKIP_RULES HYPE:short  (sides: long, short, both; several: HYPE:short,FOO:both; none to clear)"
                rules[coin] = side
            save_override(k, rules)
            return f"{k} = {rules} (saved). Skipped positions show ⛔ in /status" + (
                "; if you hold a copied position that a rule now covers, it will be closed" if rules else "")
        try:
            if raw in ("none", "off") and nullable:
                v = None
            elif typ is bool:
                if raw not in ("true", "on", "yes", "false", "off", "no"):
                    return f"{k} takes on/off"
                v = raw in ("true", "on", "yes")
            else:
                v = float(raw.rstrip("%")) / (100 if raw.endswith("%") else 1)
                v = int(v) if typ is int else v
        except ValueError:
            return f"Bad value for {k}"
        lim = RANGES.get(k)
        if v is not None and lim and not (lim[0] <= v <= lim[1]):
            return f"{k} must be between {lim[0]} and {lim[1]} (tip: 15% or 0.15)"
        save_override(k, v)
        return f"{k} = {v} (saved)"
    if cmd == "/close_slippage":
        if not args:
            return (f"CLOSE_SLIPPAGE = {CLOSE_SLIPPAGE:.1%} - max slippage on every close (copied closes/trims, /closeall, "
                    f"kill switch). Change: /close_slippage 2%")
        return handle("/set", ["CLOSE_SLIPPAGE", args[0]], bot, s)
    if cmd == "/pause":
        s["paused"] = True; save_state(s); return "Paused. Positions stay open; nothing new is copied."
    if cmd == "/resume":
        if os.path.exists(HALT):
            return "Kill switch is active. Use /unhalt confirm."
        if s.get("closing"):
            return "Still closing positions. Wait for the ✅ message (or /unhalt confirm to stop closing and resume)."
        s["paused"] = False; s["skip"] = None; save_state(s)
        return ("Resumed. Target positions the bot doesn't hold are ignored (⏸ in /status); new ones are copied. "
                "To copy an ignored one anyway: /unignore COIN (or /unignore all).")
    if cmd in ("/follow", "/unignore"):
        skip = s.get("skip")
        if skip is None:
            return "The bot hasn't taken its snapshot yet (it does on the next check, within seconds). Try again shortly."
        if not args:
            return ("Ignored (⏸) right now: " + (", ".join(skip) if skip else "none") +
                    "\nUsage: /unignore COIN [COIN…]  or  /unignore all")
        if args[0].lower() == "all":
            picked = list(skip)
        else:
            lookup = {k.lower(): k for k in skip}
            picked, unknown = [], []
            for a in " ".join(args).replace(",", " ").split():
                (picked if a.lower() in lookup else unknown).append(lookup.get(a.lower(), a))
            if unknown:
                return f"Not in the ignored list: {', '.join(unknown)}. Ignored now: {', '.join(skip) or 'none'}"
        for c in picked:
            sign = skip.pop(c, None)
            if sign:
                s.setdefault("checked", {})[c] = sign              # deliberate late entry: skip the dislocation check
        save_state(s)
        if not picked:
            return "Nothing was ignored."
        msg = f"Now following {', '.join(picked)} at the target's current size (% of your equity)."
        if not MAX_ENTRY_GAP:
            return msg + " Entering at market now."
        return msg + (f" It enters only if the price is within {MAX_ENTRY_GAP:.1%} of the target's entry, otherwise it waits "
                      f"and tells you (raise MAX_ENTRY_GAP with /set to allow a worse entry).")
    if cmd == "/closeall":
        if not confirm:
            return "This closes all bot positions and pauses. Send: /closeall confirm"
        s["paused"] = True; bot.close_all(s, "requested via Telegram"); save_state(s)
        return "Bot paused. Closing all bot positions; it keeps retrying until flat and confirms with ✅."
    if cmd == "/live":
        if not confirm:
            return "Switch to REAL trading? Send: /live confirm"
        my_eq, real = bot.positions(bot.account)
        save_override("DRY_RUN", False); s["dry_pos"] = {}; s["start_equity"] = my_eq; s["day_start_equity"] = my_eq; s["cmp"] = None
        s["closing"] = None
        s["managed"] = [c for c in s["managed"] if c in real]; s["skip"] = None
        save_state(s); return f"LIVE trading on. Start equity ${my_eq:,.2f}, kill switch at ${my_eq * (1 - KILL_DRAWDOWN):,.2f}."
    if cmd == "/dry":
        save_override("DRY_RUN", True); s["dry_pos"] = {}; s["managed"] = []; s["skip"] = None; s["closing"] = None; save_state(s)
        return "Dry run on (no real orders). Real positions already open stay open and are no longer managed - close them in the HL app if needed."
    if cmd == "/unhalt":
        if not confirm:
            return "Clear the kill switch and resume with current equity as the new start? Send: /unhalt confirm"
        if os.path.exists(HALT):
            os.remove(HALT)
        my_eq, _ = bot.positions(bot.account)
        s["start_equity"] = my_eq; s["paused"] = False; s["skip"] = None; s["cmp"] = None; s["closing"] = None; save_state(s)
        return f"Kill switch cleared. The target's open positions are ignored (no late entries). New start ${my_eq:,.2f}. Running."
    if cmd == "/resetstart":
        my_eq, _ = bot.positions(bot.account)
        s["start_equity"] = my_eq; s["cmp"] = None; save_state(s)
        return f"Start equity reset to ${my_eq:,.2f}; kill switch at ${my_eq * (1 - KILL_DRAWDOWN):,.2f}."
    if cmd == "/target":
        if not args or not args[0].startswith("0x") or len(args[0]) != 42:
            return "Usage: /target 0xADDRESS confirm"
        _, mine = bot.positions(bot.account)
        if any(c in mine for c in s["managed"]):
            return "Bot still has open positions. /closeall confirm first."
        if not confirm:
            return f"Copy {args[0]} instead of {TARGET}? Send: /target {args[0]} confirm"
        save_override("TARGET", args[0].lower()); s.update(skip=None, managed=[], last_target_eq=None, dry_pos={}, cmp=None)
        save_state(s); return f"Now copying {TARGET}. Its current positions will be ignored."
    return "Unknown command. /help"


def tg_loop(bot, s):
    started, offset = time.time(), None
    try:                                                            # drop anything sent while the bot was off
        old = tg.api("getUpdates", {"timeout": 0}).get("result", [])
        if old:
            offset = old[-1]["update_id"] + 1
    except Exception:
        pass
    while True:
        try:
            params = {"timeout": 30}
            if offset:
                params["offset"] = offset
            for u in tg.api("getUpdates", params).get("result", []):
                offset = u["update_id"] + 1
                m = u.get("message") or {}
                if (m.get("chat") or {}).get("id") != tg.chat or not m.get("text", "").startswith("/") or m.get("date", 0) < started - 5:
                    continue                                        # ignore everyone except you
                parts = m["text"].split()
                cmd, args = parts[0].split("@")[0].lower(), parts[1:]
                with LOCK:
                    try:
                        reply = handle(cmd, args, bot, s)
                    except Exception as e:
                        reply = f"Command failed: {e}"
                tg.send(reply)
        except Exception as e:
            print(f"{now()} telegram poll error: {e}", flush=True)
            time.sleep(10)


# ---------------- live feed (websocket) ----------------
def feed_loop():
    """Subscribes to the target's fills and wakes the main loop. Never trades by itself; any failure = plain polling."""
    import websocket
    fails, was_down, sub = 0, False, None
    while True:
        if not LIVE_FEED:
            time.sleep(5); continue
        ws = None
        try:
            ws = websocket.create_connection(WS_URL, timeout=10)
            sub = TARGET
            ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "userFills", "user": sub}}))
            last_ping, got_ack = time.time(), False
            while LIVE_FEED and sub == TARGET:                    # reconnect with the new address after /target
                if time.time() - last_ping > 30:
                    ws.send(json.dumps({"method": "ping"})); last_ping = time.time()
                try:
                    msg = json.loads(ws.recv())
                except websocket.WebSocketTimeoutException:
                    continue
                ch = msg.get("channel")
                if ch == "subscriptionResponse" and not got_ack:
                    got_ack = True
                    if was_down:
                        log("📡 live feed back - instant copying restored", notify=True)
                    else:
                        log("📡 live feed connected")
                    fails, was_down = 0, False
                elif ch == "userFills":
                    d = msg.get("data") or {}
                    if not d.get("isSnapshot") and (d.get("user") or "").lower() == sub.lower() and d.get("fills"):
                        WAKE.set()
        except Exception as e:
            fails += 1
            print(f"{now()} live feed error ({fails}): {e}", flush=True)
            if fails == 3 and not was_down:
                was_down = True
                log("📡 live feed down - using 5s polling (copying continues normally)", notify=True)
            time.sleep(min(60, 5 * fails))
        finally:
            try:
                ws and ws.close()
            except Exception:
                pass


# ---------------- main loop ----------------
def step(bot, s, ctx):
    if s.get("closing"):                                           # kill switch / closeall in progress: only keep closing
        bot.flatten(s); return
    loop_ms = time.time() * 1000
    t_eq, t_pos = bot.positions(TARGET)
    bot.his_lev, bot.his_entry = dict(bot.last_lev), dict(bot.last_entry)
    t_eq += bot.target_equity_extra()
    my_eq, mine = bot.positions(bot.account)
    if DRY_RUN:
        mine = dict(s.get("dry_pos", {}))
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if s["start_equity"] is None:
        s["start_equity"] = my_eq
    if not s.get("eqfix_v1"):                                     # equity formula fixed (unified uPnL was counted twice):
        s["cmp"], s["eqfix_v1"] = None, True                       # restart the you-vs-target comparison on the right basis
    if s.get("cmp") and not s["cmp"].get("v2"):
        s["cmp"] = None                                            # older comparison format: restart on the new basis
    if s.get("cmp") is None and t_eq > 0:
        hp = bot.his_pnl()
        if hp is not None:
            s["cmp"] = {"t": int(time.time() * 1000), "his_eq": t_eq, "his_pnl": hp, "my_eq": my_eq, "v2": True,
                        "trk": {"pnl": 0.0, "t": None, "z": {}, "px": {}}}
    if s["day"] != day:
        if s["day"] is not None and s["day_start_equity"]:
            tg.send(f"📊 Daily summary {s['day']}: equity ${my_eq:,.2f} | day PnL ${my_eq - s['day_start_equity']:+,.2f} | "
                    f"total PnL ${my_eq - s['start_equity']:+,.2f} ({my_eq / s['start_equity'] - 1:+.2%}) | orders {s.get('orders_today', 0)}"
                    + ("\n" + (cmp_line(bot, s, my_eq) or "") if s.get("cmp") else ""))
        s["day"], s["day_start_equity"], s["orders_today"] = day, my_eq, 0
    if s["skip"] is None and not s.get("paused") and not os.path.exists(HALT):
        s["skip"] = {c: (1 if z > 0 else -1) for c, z in t_pos.items() if not (c in s["managed"] and c in mine)}
        log(f"ignoring the target's current positions (no late entries): {list(s['skip']) or 'none'}"
            + (" - /unignore COIN to copy one anyway" if s["skip"] else ""), notify=True)

    if my_eq <= 0 or t_eq <= 0:
        log("sanity: zero equity reading, skipping cycle"); return
    if not os.path.exists(HALT) and my_eq < s["start_equity"] * (1 - KILL_DRAWDOWN):
        open(HALT, "w").write(now()); s["paused"] = True; save_state(s)        # halt first, so a failed close can't skip it
        tg.send("🔴 Kill switch: bot halted. Closing all positions now (retries until flat). /unhalt confirm to restart.")
        bot.close_all(s, f"kill switch: equity ${my_eq:.2f} is below {1 - KILL_DRAWDOWN:.0%} of start ${s['start_equity']:.2f}")
        return
    if DAILY_LOSS and my_eq < s["day_start_equity"] * (1 - DAILY_LOSS) and s["paused_until_day"] != day:
        bot.close_all(s, "daily loss limit"); s["paused_until_day"] = day
    if s.get("paused") or os.path.exists(HALT) or s["paused_until_day"] == day or s["skip"] is None:
        return
    if s["last_target_eq"] and abs(t_eq / s["last_target_eq"] - 1) > TARGET_JUMP:
        log(f"sanity: target equity jumped {s['last_target_eq']:.0f} -> {t_eq:.0f}; skipping one cycle", notify=True)
        s["last_target_eq"] = t_eq; return
    s["last_target_eq"] = t_eq

    for c in list(bot.ref):
        if c not in t_pos:
            del bot.ref[c]                                         # target closed it: forget its fill price
    for c, sign in list(s["skip"].items()):
        z = t_pos.get(c, 0)
        if z == 0 or (1 if z > 0 else -1) != sign:
            del s["skip"][c]
    eligible = {c: z for c, z in t_pos.items() if c not in s["skip"] and not rule_skips(c, z)}
    px = bot.mids()
    chk = s.setdefault("checked", {})                              # new positions already checked for a dislocation open
    for c, sign in list(chk.items()):
        z = t_pos.get(c, 0)
        if z == 0 or (1 if z > 0 else -1) != sign:
            del chk[c]
    for c, z in list(eligible.items()):
        sign = 1 if z > 0 else -1
        if c in chk or c in mine or c not in px:
            continue
        chk[c] = sign
        e = bot.his_entry.get(c)
        if MAX_OPEN_EDGE and e and sign * (px[c] / e - 1) > MAX_OPEN_EDGE:
            s["skip"][c] = sign; del eligible[c]
            log(f"{c}: the target opened at {e:.6g}, {sign * (px[c] / e - 1):.1%} better than the market ({px[c]:.6g}) - "
                f"a price you can't get. Ignoring this position until the target closes it.", notify=True)
    track_copied(s, eligible, px, loop_ms)

    want = {}
    for c, z in eligible.items():
        if c not in px:
            continue
        w = z * my_eq / t_eq
        if UPSIZE_SMALL and 0 < abs(w) * px[c] < MIN_ORDER_USD and abs(z) * px[c] >= UPSIZE_MIN_FRAC * t_eq:
            w = (1 if z > 0 else -1) * MIN_ORDER_USD * 1.05 / px[c]
            bot.note(c, f"the target's position is small; rounded up to the ${MIN_ORDER_USD:.0f} minimum")
        elif 0 < abs(w) * px[c] < MIN_ORDER_USD:
            bot.note(c, f"the target's ${abs(z) * px[c]:,.0f} position scales to ${abs(w) * px[c]:.2f} for you - below minimum, skipped")
        if MAX_POS_FRAC:
            cap = MAX_POS_FRAC * my_eq / px[c]
            if abs(w) > cap:
                bot.note(c, f"capped at {MAX_POS_FRAC:.0%} of your equity (the target's size is {abs(z) * px[c] / t_eq:.0%} of its account)")
            w = max(-cap, min(cap, w))
        want[c] = w
    gross = sum(abs(v) * px[c] for c, v in want.items())
    if MAX_GROSS and gross > MAX_GROSS * my_eq:
        k = MAX_GROSS * my_eq / gross
        want = {c: v * k for c, v in want.items()}

    for c in set(want) | {c for c in mine if c in s["managed"]}:
        if c not in px or bot.cool.get(c, 0) > time.time():
            continue
        cur, tgt = mine.get(c, 0.0), want.get(c, 0.0)
        d = tgt - cur
        if abs(d) * px[c] < MIN_ORDER_USD:
            continue
        if not (tgt == 0 or cur == 0 or abs(d) > REBAL_FRAC * abs(tgt)):
            continue
        reducing = cur != 0 and abs(tgt) < abs(cur) and (tgt == 0 or (tgt > 0) == (cur > 0))
        if reducing and tgt != 0 and bot.rnd_sz(c, d) * px[c] < MIN_ORDER_USD:
            continue                                               # partial trim rounds below the minimum: wait for a bigger one
        if not reducing:
            if c in mine and c not in s["managed"]:
                bot.note(c, "you hold a manual position there; bot won't touch it"); continue
            if not bot.liquid(c):
                continue
        his = bot.his_px(c, (ctx.get("last_ms") or loop_ms) - 120000, "B" if d > 0 else "A")
        if reducing:
            bot.order(c, d, px[c], True, his, s, slip=CLOSE_SLIPPAGE)
        elif cur != 0 and (tgt > 0) != (cur > 0):
            bot.order(c, -cur, px[c], True, his, s, slip=CLOSE_SLIPPAGE)   # flip: close now, reopen next cycle
        else:
            bot.order(c, d, px[c], False, his, s, rebalance=(cur != 0 and his is None))
            if c not in s["managed"]:
                s["managed"].append(c)
    for c in list(s["managed"]):
        if c not in mine and c not in want:
            s["managed"].remove(c)
    ctx["last_ms"] = loop_ms


def require_target():
    """Refuse to start without a valid wallet to copy (set it in settings.json or at the top of this file)."""
    global TARGET
    t = (TARGET or "").strip().lower()
    if not (t.startswith("0x") and len(t) == 42 and all(ch in "0123456789abcdef" for ch in t[2:])):
        sys.exit('No wallet to copy. Put {"TARGET": "0x<42-character address>"} in settings.json '
                 '(see settings.example.json), then start again.')
    TARGET = t


def run():
    apply_overrides()
    require_target()
    bot, s = Bot(), load_state()
    if os.path.exists(HALT):
        s["paused"] = True
    log(f"🤖 started: copying {TARGET} | {'DRY RUN' if DRY_RUN else 'LIVE'} | account {bot.account}"
        + (" | HALTED (kill switch) - /unhalt confirm" if os.path.exists(HALT) else ""), notify=True)
    if tg.ok:
        threading.Thread(target=tg_loop, args=(bot, s), daemon=True).start()
    threading.Thread(target=feed_loop, daemon=True).start()
    ctx = {}
    while True:
        t = time.time()
        with LOCK:
            try:
                step(bot, s, ctx)
                save_state(s)
            except Exception as e:
                log_error(str(e))
        woke = WAKE.wait(POLL_SEC)                                 # 5s, or earlier if he trades
        WAKE.clear()
        if woke:
            time.sleep(max(0.0, MIN_WAKE_GAP - (time.time() - t)))


def status():
    apply_overrides()
    require_target()
    print(fmt_status(Bot(), load_state()))


def tgsetup():
    """Saves your chat id: run this, paste the BotFather token, then send any message to your bot."""
    import getpass
    token = getpass.getpass("Paste bot token (hidden): ").strip()
    t = TG(); t.token = token
    print("Bot:", t.api("getMe", {})["result"]["username"])
    print("Now send any message to your bot in Telegram (waiting up to 2 minutes)...")
    end = time.time() + 120
    while time.time() < end:
        for u in t.api("getUpdates", {"timeout": 30}).get("result", []):
            chat = (u.get("message") or {}).get("chat") or {}
            if chat.get("id"):
                json.dump({"token": token, "chat_id": chat["id"]}, open(TGCFG, "w"))
                os.chmod(TGCFG, 0o600)
                t.chat, t.ok = chat["id"], True
                t.send("✅ Linked. Only this chat can control the bot. Send /help")
                print(f"Saved chat id {chat['id']} ({chat.get('username') or chat.get('first_name')}) to tg.json"); return
    print("No message received. Run again and message the bot.")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "status":
        status()
    elif len(sys.argv) > 1 and sys.argv[1] == "tgsetup":
        tgsetup()
    else:
        run()
