"""
Binance Square Signal Bot  v2  --  "fewer, better, clearer"

What changed vs v1
  * Researches each coin on 3 timeframes (1H entry, 4H + Daily trend), plus Bitcoin's
    trend, funding rate and open interest, instead of 1H indicators only.
  * Scores every setup out of 100 and gives a grade (A+ / A / B). Weak setups are not posted.
  * Stop-loss sits beyond the last swing high/low; targets are 1R / 2R / 3R and are
    shortened if a support/resistance wall is in the way.
  * Frequency control: minimum gap between signals, max per day, max open signals and
    max in the same direction (all adjustable with env vars below).
  * Only real USDT perpetual coins (what the trade bot can actually trade); stablecoins,
    wrapped / tokenised assets and leveraged tokens are skipped.
  * Posts are written in plain English with a position-size example.
  * Tracker bug fixed: one bad symbol no longer blocks tracking of all other trades.
  * Built-in back-test:  python square_signal_bot.py --backtest BTCUSDT,ETHUSDT,SOLUSDT --days 90

Env (all optional)
  SQUARE_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, BRAND_NAME, DRY_RUN=true|false, RUN_ONCE=true
  MIN_SCORE=70        minimum score out of 100 (A+ >= 85, A >= 78, B >= 70)
  QUIET_HOURS=10 QUIET_MIN_SCORE=62   after 10h without a signal, accept B- setups (62+)
  MIN_GAP_HOURS=4     minimum hours between two signals
  MAX_PER_DAY=4       maximum signals in 24h
  MAX_OPEN=3          maximum signals still running at the same time
  MAX_SAME_SIDE=2     maximum open signals in the same direction (coins move together)
  MIN_ROOM_R=0.6      block the signal if support/resistance is closer than this (in R) to the entry
  MAX_SL_PCT=3.5      skip setups whose stop is further than this (%)
  MIN_QVOL_USD=8000000    minimum 24h spot volume
  TOP_N=40 DEEP_N=12  coins screened / coins researched in depth
  FORCE_SYMBOL=SOL    manual run for one coin (skips the frequency rules and min score)
  FORCE=true          skip the frequency rules only
"""
import os, sys, time, json, copy, random, logging, bisect, requests
from concurrent.futures import ThreadPoolExecutor

API_KEY = os.getenv("SQUARE_API_KEY", "")
DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"

def _num(name, default): return float(os.getenv(name, default))
MIN_SCORE     = int(_num("MIN_SCORE", 70))
MIN_GAP_HOURS = _num("MIN_GAP_HOURS", 4)
MAX_PER_DAY   = int(_num("MAX_PER_DAY", 4))
MAX_OPEN      = int(_num("MAX_OPEN", 3))
MAX_SAME_SIDE = int(_num("MAX_SAME_SIDE", 2))
MIN_ROOM      = _num("MIN_ROOM_R", 0.6)      # a wall closer than this (in R) to the entry blocks the signal
MAX_SL_PCT    = _num("MAX_SL_PCT", 3.5)
MIN_QVOL      = _num("MIN_QVOL_USD", 8_000_000)
TOP_N         = int(_num("TOP_N", 40))
DEEP_N        = int(_num("DEEP_N", 12))
QUIET_HOURS   = _num("QUIET_HOURS", 10)        # no signal for this long -> accept a slightly lower score
QUIET_MIN     = int(_num("QUIET_MIN_SCORE", 62))
SCAN_EVERY    = int(_num("SCAN_EVERY_MIN", 60)) * 60      # only used in loop mode (VPS)
H_MS = 3_600_000

FAPI = "https://data-api.binance.vision"        # public spot data, works from GitHub servers
FAPI_FUT = "https://fapi.binance.com"           # futures data (may be blocked from some servers)
STABLES = ("USDC", "FDUSD", "TUSD", "BUSD", "USDP", "USDE", "USD1", "RLUSD", "RWUSD", "BFUSD",
           "XUSD", "AEUR", "EUR", "EURI", "U", "PAXG", "XAUT", "WBTC", "WBETH", "BETH")
EXTRA_EXCLUDE = tuple(x.strip().upper() for x in os.getenv("EXCLUDE", "").split(",") if x.strip())

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
STATE_FILE = "recent.json"        # remembers last coins so it does not repeat
try:
    recent = json.load(open(STATE_FILE))
except Exception:
    recent = []


# ---------- indicators ----------
def ema_series(vals, n):
    k, out = 2 / (n + 1), [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out

def ema(vals, n):
    return ema_series(vals, n)[-1]

def rsi(closes, n=14):
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0); losses += max(-d, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    return 100 if al == 0 else 100 - 100 / (1 + ag / al)

def atr(h, l, c, n=14):
    trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]
    a = sum(trs[:n]) / n
    for t in trs[n:]:
        a = (a * (n - 1) + t) / n
    return a

def adx(h, l, c, n=14):
    """(ADX, +DI, -DI). ADX above ~22 means the market is really trending, below ~15 = choppy."""
    if len(c) < 2 * n + 2: return 0.0, 0.0, 0.0
    tr, pdm, mdm = [], [], []
    for i in range(1, len(c)):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    a_s, p_s, m_s = sum(tr[:n]), sum(pdm[:n]), sum(mdm[:n])
    dxs, pdi, mdi = [], 0.0, 0.0
    for i in range(n, len(tr) + 1):
        if i > n:
            a_s += tr[i - 1] - a_s / n; p_s += pdm[i - 1] - p_s / n; m_s += mdm[i - 1] - m_s / n
        pdi = 100 * p_s / a_s if a_s else 0.0
        mdi = 100 * m_s / a_s if a_s else 0.0
        dxs.append(100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0)
    ax = sum(dxs[:n]) / min(n, len(dxs))
    for x in dxs[n:]:
        ax = (ax * (n - 1) + x) / n
    return ax, pdi, mdi

def macd_hist(c):
    """(histogram now, histogram one candle ago). Positive and rising = buying momentum."""
    e12, e26 = ema_series(c, 12), ema_series(c, 26)
    m = [a - b for a, b in zip(e12, e26)]
    sig = ema_series(m, 9)
    return m[-1] - sig[-1], m[-2] - sig[-2]

def swings(h, l, w=5):
    """Swing highs / lows = a candle higher (lower) than the w candles on each side."""
    hi, lo = [], []
    for i in range(w, len(h) - w):
        if h[i] == max(h[i - w:i + w + 1]): hi.append(h[i])
        if l[i] == min(l[i - w:i + w + 1]): lo.append(l[i])
    return hi, lo

def cols(k):
    return ([float(x[1]) for x in k], [float(x[2]) for x in k], [float(x[3]) for x in k],
            [float(x[4]) for x in k], [float(x[5]) for x in k])

def trend_dir(k):
    """+1 = uptrend (price > EMA50 > EMA200), -1 = downtrend, 0 = mixed / not enough data."""
    c = [float(x[4]) for x in k]
    if len(c) < 60: return 0
    e50, e200 = ema(c, 50), ema(c, min(200, len(c)))
    if c[-1] > e50 > e200: return 1
    if c[-1] < e50 < e200: return -1
    return 0

def fmt(p):
    if p >= 100: return f"{p:.2f}"
    if p >= 1: return f"{p:.3f}"
    if p >= 0.01: return f"{p:.5f}"
    return f"{p:.8f}"

def grade(score):
    return "A+" if score >= 85 else "A" if score >= 78 else "B" if score >= 70 else "C"


# ---------- market data ----------
SESSION = requests.Session()

def get_klines(sym, interval, limit, start=None, end=None):
    """Spot data first, then futures (for futures-only symbols). One retry on errors / rate limits."""
    params = {"symbol": sym, "interval": interval, "limit": limit}
    if start: params["startTime"] = start
    if end: params["endTime"] = end
    last = None
    for url in (f"{FAPI}/api/v3/klines", f"{FAPI_FUT}/fapi/v1/klines"):
        for _ in range(2):
            try:
                r = SESSION.get(url, params=params, timeout=15)
                d = r.json()
                if isinstance(d, list) and d: return d
                last = d
                if r.status_code != 429 and r.status_code < 500: break
            except Exception as e:
                last = e
            time.sleep(1.5)
    raise RuntimeError(f"no candle data for {sym}: {last}")

def futures_universe():
    """Real crypto coins that have a USDT perpetual. Binance futures first; GitHub servers are often
    geo-blocked there, so fall back to OKX's public list (real, liquid coins only); None if both fail."""
    try:
        d = SESSION.get(f"{FAPI_FUT}/fapi/v1/exchangeInfo", timeout=15).json()
        u = {x["symbol"] for x in d["symbols"]
             if x.get("status") == "TRADING" and x.get("contractType") == "PERPETUAL"
             and x.get("quoteAsset") == "USDT" and x.get("underlyingType", "COIN") == "COIN"}
        if u: logging.info("coin list: Binance futures (%s perpetuals)", len(u)); return u
    except Exception as e:
        logging.warning("Binance futures list unavailable (%s)", type(e).__name__)
    try:
        d = SESSION.get("https://www.okx.com/api/v5/public/instruments", params={"instType": "SWAP"}, timeout=15).json()
        u = {x["instId"].split("-")[0] + "USDT" for x in d["data"]
             if x["instId"].endswith("-USDT-SWAP") and x.get("state") == "live"}
        if u: logging.info("coin list: OKX perpetuals as backup (%s coins)", len(u)); return u
    except Exception as e:
        logging.warning("OKX list unavailable (%s)", type(e).__name__)
    return None

def get_candidates():
    data = requests.get(f"{FAPI}/api/v3/ticker/24hr", timeout=15).json()
    uni = futures_universe()
    out = []
    for d in data:
        s = d["symbol"]
        if not s.endswith("USDT"): continue
        base = s[:-4]
        if base in STABLES or base in EXTRA_EXCLUDE: continue
        if base.endswith(("UP", "DOWN", "BULL", "BEAR")) and len(base) > 4: continue
        if uni is not None and s not in uni: continue
        if uni is None and base.endswith("B") and len(base) >= 4: continue     # tokenised stocks (NVDAB...)
        last = float(d["lastPrice"] or 0)
        if last <= 0 or (float(d["highPrice"]) - float(d["lowPrice"])) / last < 0.005: continue  # stable-like
        out.append(d)
    out.sort(key=lambda d: float(d["quoteVolume"]), reverse=True)
    return out[:TOP_N]

def futures_extras(sym):
    """Funding rate and 6h open-interest change. None when the futures API is not reachable."""
    out = {"funding": None, "oi_chg": None}
    try:
        r = requests.get(f"{FAPI_FUT}/fapi/v1/premiumIndex", params={"symbol": sym}, timeout=10)
        out["funding"] = float(r.json()["lastFundingRate"])
    except Exception: pass
    try:
        r = requests.get(f"{FAPI_FUT}/futures/data/openInterestHist",
                         params={"symbol": sym, "period": "1h", "limit": 7}, timeout=10)
        rows = r.json()
        a0, a1 = float(rows[0]["sumOpenInterest"]), float(rows[-1]["sumOpenInterest"])
        out["oi_chg"] = (a1 - a0) / a0 * 100
    except Exception: pass
    return out


# ---------- levels ----------
def build_levels(side, price, a, sw_hi, sw_lo):
    """Entry zone = pullback of half an ATR. Stop = beyond the last swing point (1-2.5 ATR).
    Targets = 1R / 2R / 3R; TP1 is shortened if a swing high/low (wall) sits before it."""
    d = 1 if side == "LONG" else -1
    z1, z2 = price, price - d * 0.5 * a
    mid = (z1 + z2) / 2
    if d == 1:
        c = [x for x in sw_lo if x < z2]; swing = max(c) if c else None
    else:
        c = [x for x in sw_hi if x > z2]; swing = min(c) if c else None
    risk = 1.6 * a
    if swing is not None:
        risk = min(max(abs(mid - swing) + 0.3 * a, 1.0 * a), 2.5 * a)
    sl = mid - d * risk
    walls = [x for x in (sw_hi if d == 1 else sw_lo) if d * (x - mid) > 0]
    wall = min(walls, key=lambda x: abs(x - mid)) if walls else None
    tps = [mid + d * m * risk for m in (1, 2, 3)]
    if wall is not None:
        lim = wall - d * 0.15 * a
        if d * (tps[0] - lim) > 0: tps[0] = lim          # only TP1 is shortened; TP2/TP3 stay as stretch targets
    room = abs(wall - mid) / risk if wall is not None else 99.0
    return dict(zone=(z1, z2), tps=tps, sl=sl, risk=risk, room=room, wall=wall)


# ---------- the research engine ----------
def research(sym, k1, k4, k1d, btc_dir, extra=None, qvol=None, relax=False):
    """Pure function (closed candles in, verdict out), so it can be back-tested.
    Score /100 = Trend 30 + Momentum 25 + Participation 15 + Market context 20 + Structure 10."""
    extra = extra or {}
    if len(k1) < 210:
        return dict(sym=sym, reject="not enough history")
    o, h, l, c, v = cols(k1)
    price = c[-1]
    e20, e50, e200 = ema(c, 20), ema(c, 50), ema(c, 200)
    r, a = rsi(c), atr(h, l, c)
    adx_v, pdi, mdi = adx(h, l, c)
    mh, mh_prev = macd_hist(c)
    avg_v = sum(v[-21:-1]) / 20
    vol = v[-1] / avg_v if avg_v else 1.0
    hi20, lo20 = max(h[-21:-1]), min(l[-21:-1])
    atr_pct = a / price * 100
    t4, t1d = trend_dir(k4), trend_dir(k1d)
    if sym == "BTCUSDT": btc_dir = t4
    base = dict(sym=sym, price=price, atr=a, rsi=r, vol=vol, adx=adx_v, t4=t4, t1d=t1d,
                btc_dir=btc_dir, funding=extra.get("funding"), oi=extra.get("oi_chg"))
    if atr_pct < 0.25: return dict(base, reject="too quiet (stablecoin-like)")
    if atr_pct > 6: return dict(base, reject=f"too wild (ATR {atr_pct:.1f}%)")
    if qvol is not None and qvol < MIN_QVOL: return dict(base, reject="24h volume too low")
    sw_hi, sw_lo = swings(h[-150:], l[-150:])
    green = c[-1] > o[-1]

    cands = []
    for side, d in (("LONG", 1), ("SHORT", -1)):
        word = "up" if d == 1 else "down"
        items, warns, veto = [], [], None
        # --- Trend (30)
        if t4 == d: items.append((12, f"4H trend is {word} (price vs EMA50/EMA200)"))
        elif t4 == 0: items.append((4, None))
        else: veto = "the 4H trend is against it"
        if t1d == d: items.append((8, f"Daily trend is {word} too"))
        elif t1d == 0: items.append((3, None))
        if (price - e50) * d > 0 and (e50 - e200) * d > 0: items.append((6, f"1H trend is {word} (price vs EMA50/EMA200)"))
        if (e20 - e50) * d > 0: items.append((4, f"EMA20 is {'above' if d == 1 else 'below'} EMA50 (short-term agrees)"))
        # --- Momentum (25)
        if adx_v >= 22 and (pdi - mdi) * d > 0: items.append((10, f"ADX {adx_v:.0f}: the move has real strength"))
        elif adx_v >= 18 and (pdi - mdi) * d > 0: items.append((5, f"ADX {adx_v:.0f}: trend is building"))
        elif adx_v < 15: warns.append(f"market is choppy (ADX {adx_v:.0f}), moves may fade")
        if (d == 1 and 45 <= r <= 65) or (d == -1 and 35 <= r <= 55):
            items.append((7, f"RSI {r:.0f}: room left to run"))
        if (d == 1 and r > 75) or (d == -1 and r < 25):
            veto = veto or f"RSI {r:.0f} is already extreme"
        elif (d == 1 and r > 68) or (d == -1 and r < 32):
            warns.append(f"RSI {r:.0f} is getting stretched")
        if mh * d > 0 and (mh - mh_prev) * d > 0: items.append((8, "MACD momentum is rising"))
        elif mh * d > 0: items.append((4, "MACD momentum is positive"))
        # --- Participation (15)
        cd = green if d == 1 else not green
        if vol >= 1.5 and cd: items.append((8, f"Volume {vol:.1f}x normal on a {'green' if d == 1 else 'red'} candle"))
        elif vol >= 1.2 and cd: items.append((4, f"Volume {vol:.1f}x normal"))
        if (d == 1 and price > hi20) or (d == -1 and price < lo20):
            items.append((7, f"Breakout of the last 20 candles' {'high' if d == 1 else 'low'}"))
        # --- Market context (20)
        if btc_dir == d: items.append((10, f"Bitcoin's 4H trend is {word} as well"))
        elif btc_dir == 0: items.append((5, None))
        elif sym != "BTCUSDT": veto = veto or "Bitcoin's 4H trend is against it"
        maxp = 100
        f = extra.get("funding")
        if f is None: maxp -= 5                      # data unavailable: score out of what we could measure
        elif f * d > 0.0005:
            warns.append(f"funding {f * 100:.3f}%: crowded {'longs' if d == 1 else 'shorts'}, squeeze risk")
        else: items.append((5, f"Funding rate {f * 100:.3f}%: not crowded"))
        oi = extra.get("oi_chg")
        if oi is None: maxp -= 5
        elif oi > 2 and (c[-1] - c[-7]) * d > 0: items.append((5, f"Open interest +{oi:.1f}% while price moves our way (new money)"))
        elif oi < -3: warns.append(f"open interest {oi:.1f}%: traders are closing positions")
        else: items.append((1, None))
        # --- Safety checks
        if (price - e20) * d > 2.5 * a: veto = veto or "price is already stretched far from its average (chasing)"
        lv = build_levels(side, price, a, sw_hi, sw_lo)
        mid = sum(lv["zone"]) / 2
        sl_pct = lv["risk"] / mid * 100
        rr = abs(lv["tps"][1] - mid) / lv["risk"]
        if sl_pct > MAX_SL_PCT: veto = veto or f"stop would be {sl_pct:.1f}% away (too wide)"
        if lv["room"] < MIN_ROOM: veto = veto or f"a {'resistance' if d == 1 else 'support'} level is right on top of the entry ({lv['room']:.1f}R away)"
        # --- Structure (10)
        if lv["room"] >= 3: items.append((10, "Clear path: no major wall before TP2"))
        elif lv["room"] >= 2.2: items.append((6, "Fairly clear path to TP2"))
        else: items.append((2, None))
        if lv["room"] < 2: warns.append(f"{'resistance' if d == 1 else 'support'} only {lv['room']:.1f}R away, TP2/TP3 may stall there")
        score = int(round(sum(p for p, _ in items) / maxp * 100))
        why = [t for p, t in sorted(items, key=lambda x: -x[0]) if t and p > 0]
        cands.append(dict(base, side=side, score=score, why=why, warns=warns, lv=lv,
                          sl_pct=sl_pct, rr=rr, veto=veto))
    ok = cands if relax else [x for x in cands if not x["veto"]]
    if not ok:
        top = max(cands, key=lambda x: x["score"])
        return dict(base, reject=f"{top['side']} {top['score']}/100 blocked: {top['veto']}")
    best = max(ok, key=lambda x: x["score"])
    if best["veto"]: best["warns"].insert(0, f"normal rules would block this ({best['veto']})")
    best["grade"] = grade(best["score"])
    return best


# ---------- post writer ----------
BRAND = os.getenv("BRAND_NAME", "Crypto Signals")
INTROS = ["Hey traders 💖", "Hi everyone ✨", "Gm gm 🌸", "Hello crypto fam 💕"]
OUTROS = ["Trade smart and manage your risk 💗", "Patience pays, no need to chase ✨",
          "Small risk, steady growth 🌷", "Always use your stop loss 💖"]
QUESTIONS = ["🗳 Taking this trade? Comment 🔥 for yes, 🧊 for waiting!",
             "💬 Long or short, what's YOUR view? Tell me below 👇",
             "👀 Which target hits first, TP1, TP2 or TP3? Drop your guess!"]
MOODS = {1: "up 🟢", -1: "down 🔴", 0: "sideways ⚪"}

def simple_summary(s, coin):
    up = s["side"] == "LONG"; d = 1 if up else -1; w = "up" if up else "down"
    parts = []
    if s["t4"] == d and s["t1d"] == d: parts.append(f"the bigger charts (4H and daily) both point {w}")
    elif s["t4"] == d: parts.append(f"the 4H chart points {w}")
    if s["adx"] >= 22: parts.append("the move has real strength")
    if s["vol"] >= 1.5: parts.append(f"volume is {s['vol']:.1f}x normal")
    if not parts: parts.append("several indicators lean the same way")
    return (f"{coin} could keep {'rising' if up else 'falling'}: " + ", ".join(parts) +
            f". The plan is to {'buy a small dip' if up else 'sell a small bounce'} inside the zone, not to chase.")

def build_post(s, lv=None):
    lv = lv or s["lv"]
    coin = s["sym"].replace("USDT", ""); tag = "$" + coin
    side = s["side"]; d = 1 if side == "LONG" else -1
    z1, z2 = lv["zone"]; mid = (z1 + z2) / 2; tps = lv["tps"]; sl = lv["sl"]
    rr = abs(tps[1] - mid) / abs(mid - sl)
    sl_pct = abs(mid - sl) / mid * 100
    pc = lambda x: f"{(x - mid) / mid * 100 * d:+.2f}%"
    dot = "🟢 BUY / LONG" if side == "LONG" else "🔴 SELL / SHORT"
    why = "\n".join(f"✅ {w}" for w in s["why"][:5])
    warn = "".join(f"\n⚠️ Heads-up: {w}" for w in s["warns"][:2])
    size = 10 / (sl_pct / 100)                      # $10 risk (1% of a $1,000 account)
    if s["vol"] >= 2: head = f"🔥 {tag} volume just jumped {s['vol']:.1f}x!"
    else: head = f"{random.choice(INTROS)} New setup on {tag}"
    return f"""{head}

{dot} {tag} | Grade {s['grade']} ({s['score']}/100) | Chart: 1H

📍 Entry zone: {fmt(z1)} - {fmt(z2)} (wait for price to come here)
🎯 TP1: {fmt(tps[0])} ({pc(tps[0])})
🎯 TP2: {fmt(tps[1])} ({pc(tps[1])})
🎯 TP3: {fmt(tps[2])} ({pc(tps[2])})
🛑 Stop loss: {fmt(sl)} ({pc(sl)}), exit here if wrong
⚖️ Win about ${rr:.1f} for every $1 you risk

📝 In simple words: {simple_summary(s, coin)}

🔍 What the research found:
{why}
🌍 Bitcoin 4H trend: {MOODS[s['btc_dir']]}{warn}

🧮 Example: $1,000 account, risk 1% = $10. Stop is {sl_pct:.1f}% away, so position size is about ${size:,.0f}.
▶️ Skip it if price never reaches the zone within 12h. After TP1, move your stop to entry.

{random.choice(QUESTIONS)}
{random.choice(OUTROS)}
⚠️ Not financial advice. DYOR.
#BinanceSquare #{coin} #TradingSignals #Futures #{'Long' if side == 'LONG' else 'Short'}"""

def make_chart(t, path, allk=None):
    """Dark 1:1 chart built to be read in 3 seconds: big BUY/SELL badge, gold entry zone, green profit
    zone, red risk zone, labelled TP/STOP prices, a 5-box price strip and trend chips."""
    import matplotlib; matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    from datetime import datetime, timezone
    BG, PANEL, GRID = "#0b0e11", "#12161c", "#1e2329"
    TXT, MUTED = "#eaecef", "#848e9c"
    GREEN, RED, GOLD, BLUE = "#0ecb81", "#f6465d", "#f0b90b", "#5aa9ff"
    SHOW = 50
    if allk is None: allk = get_klines(t["sym"], "1h", 200)
    closes_all = [float(c[4]) for c in allk]
    e20, e50 = ema_series(closes_all, 20)[-SHOW:], ema_series(closes_all, 50)[-SHOW:]
    k = allk[-SHOW:]; n = len(k)
    o = [float(c[1]) for c in k]; h = [float(c[2]) for c in k]; l = [float(c[3]) for c in k]
    cl = [float(c[4]) for c in k]; v = [float(c[5]) for c in k]
    side = t["side"]; d = 1 if side == "LONG" else -1
    top, bot = max(t["zone"]), min(t["zone"]); mid = (top + bot) / 2
    tps, sl, hits = t["tps"], t["sl"], t["hits"]
    rr = abs(tps[1] - mid) / abs(mid - sl)
    coin = t["sym"].replace("USDT", ""); word = "BUY" if d == 1 else "SELL"
    pc = lambda x: f"{(x - mid) / mid * 100 * d:+.1f}%"

    fig = plt.figure(figsize=(7.2, 7.2), dpi=150, facecolor=BG)
    gs = fig.add_gridspec(2, 1, height_ratios=[5, 1], hspace=0.03, left=0.03, right=0.97, top=0.845, bottom=0.255)
    ax = fig.add_subplot(gs[0]); axv = fig.add_subplot(gs[1], sharex=ax)
    for a in (ax, axv):
        a.set_facecolor(PANEL); a.grid(color=GRID, lw=0.6); a.set_axisbelow(True)
        for sp in a.spines.values(): sp.set_visible(False)
        a.tick_params(colors=MUTED, labelsize=7, length=0); a.yaxis.tick_right()
    xend, xl = n + 36, n + 16                       # xl = where the price labels start
    ax.set_xlim(-1, xend)

    def idx_of(ts):
        best = 0
        for i, c in enumerate(k):
            if c[0] / 1000 <= ts: best = i
        return best
    x0 = idx_of(t["ts"])

    ax.add_patch(Rectangle((x0, mid), xend - x0, tps[2] - mid, color=GREEN, alpha=0.07, lw=0))
    ax.add_patch(Rectangle((x0, mid), xend - x0, sl - mid, color=RED, alpha=0.10, lw=0))
    ax.add_patch(Rectangle((x0, bot), xend - x0, top - bot, color=GOLD, alpha=0.30, lw=0))
    for i in range(n):
        col = GREEN if cl[i] >= o[i] else RED
        ax.vlines(i, l[i], h[i], color=col, lw=0.9, zorder=3)
        ax.add_patch(Rectangle((i - 0.32, min(o[i], cl[i])), 0.64, max(abs(cl[i] - o[i]), (h[i] - l[i]) * 0.02),
                               color=col, zorder=3))
        axv.bar(i, v[i], color=col, alpha=0.75, width=0.7)
    ax.plot(range(n), e20[-n:], color=GOLD, lw=1.0, alpha=0.9, zorder=4, label="EMA 20")
    ax.plot(range(n), e50[-n:], color=BLUE, lw=1.0, alpha=0.9, zorder=4, label="EMA 50")
    ax.legend(loc="upper left", fontsize=7, frameon=False, labelcolor=MUTED, handlelength=1.4)

    labels = []
    def level(y, text, fc, tc, ec="none", ls="--", lc=None):
        ax.hlines(y, x0, xl - 1, color=lc or fc, ls=ls, lw=1.0, zorder=2)
        labels.append([y, text, fc, tc, ec])
    level(mid, f"{word} ZONE {fmt(mid)}", GOLD, BG, ls="-")
    for i, tp in enumerate(tps):
        done = i < len(hits)
        level(tp, f"TP{i+1}  {fmt(tp)}  {pc(tp)}" + (" ✓" if done else ""),
              GREEN if done else BG, BG if done else GREEN, ec=GREEN, lc=GREEN, ls="-" if done else "--")
    level(sl, f"STOP LOSS  {fmt(sl)}  {pc(sl)}", RED, "white", ls="-")
    ax.hlines(cl[-1], 0, xl - 1, color=MUTED, ls=":", lw=0.8, zorder=2)
    labels.append([cl[-1], f"NOW  {fmt(cl[-1])}", "#2b3139", TXT, "none"])
    ax.axvline(x0, color=MUTED, ls=":", lw=0.9, zorder=2)
    for i, hts in enumerate(hits):
        ax.scatter(idx_of(hts), tps[i], marker="*", s=230, color=GOLD, edgecolor="white", linewidth=0.6, zorder=7)

    levels = list(tps) + [sl, top, bot]
    lo, hi = min(l[-36:] + levels), max(h[-36:] + levels); pad = (hi - lo) * 0.12
    ax.set_ylim(lo - pad, hi + pad)
    ax.text(n + 2.5, (mid + tps[1]) / 2, "PROFIT\nZONE", color=GREEN, fontsize=8, weight="bold", alpha=0.8,
            va="center", ha="left", zorder=5, linespacing=1.0)
    ax.text(n + 2.5, (mid + sl) / 2, "RISK\nZONE", color=RED, fontsize=8, weight="bold", alpha=0.8,
            va="center", ha="left", zorder=5, linespacing=1.0)
    gap = (hi - lo + 2 * pad) * 0.055                      # keep price pills from overlapping
    labels.sort(key=lambda x: x[0])
    ys = [x[0] for x in labels]
    for i in range(1, len(ys)):
        if ys[i] - ys[i - 1] < gap: ys[i] = ys[i - 1] + gap
    shift = (sum(ys) - sum(x[0] for x in labels)) / len(ys)
    for (y0, text, fc, tc, ec), y in zip(labels, ys):
        ax.text(xl, y - shift, text, color=tc, fontsize=7, weight="bold", va="center", ha="left", zorder=6,
                bbox=dict(boxstyle="round,pad=0.28", fc=fc, ec=ec, lw=0.8))
    ax.text(x0, hi + pad * 0.55, " SIGNAL", color=MUTED, fontsize=7, va="center", ha="left", zorder=6)
    ax.text(0.5, 0.5, BRAND, transform=ax.transAxes, fontsize=34, color="white", alpha=0.035,
            ha="center", va="center", rotation=18, weight="bold")
    plt.setp(ax.get_xticklabels(), visible=False)
    ticks = list(range(0, n, 12))
    axv.set_xticks(ticks)
    axv.set_xticklabels([datetime.fromtimestamp(k[i][0] / 1000, timezone.utc).strftime("%d %b\n%H:%M") for i in ticks])
    axv.set_yticks([])

    # ---- header
    fig.text(0.04, 0.945, f"{coin}/USDT", fontsize=21, weight="bold", color=TXT, va="center")
    sub = f"1H chart  ·  Reward:Risk 1:{rr:.1f}" + (f"  ·  Grade {t['grade']} ({t['score']}/100)" if t.get("grade") else "")
    fig.text(0.04, 0.903, sub, fontsize=9.5, color=MUTED, va="center")
    fig.text(0.96, 0.945, "▲ BUY / LONG" if d == 1 else "▼ SELL / SHORT", fontsize=13, weight="bold", color=BG,
             ha="right", va="center", bbox=dict(boxstyle="round,pad=0.45", fc=GREEN if d == 1 else RED, ec="none"))
    if hits: tip, tc = f"TP{len(hits)} reached ✓  ·  move your stop to entry to protect profit", GOLD
    else: tip, tc = f"Wait for price to reach the gold {word} ZONE  ·  exit at the red STOP LOSS if wrong", TXT
    fig.text(0.04, 0.867, tip, fontsize=8, color=tc, va="center")

    # ---- price strip (5 boxes)
    def box(x, w, y, hgt):
        fig.add_artist(Rectangle((x, y), w, hgt, transform=fig.transFigure, fc=PANEL, ec=GRID, lw=1))
    bw, gx = 0.18, 0.01
    zone_txt = f"{fmt(top)} - {fmt(bot)}"
    cells = [("ENTRY ZONE", zone_txt, "wait for price", GOLD),
             ("STOP LOSS", fmt(sl), pc(sl), RED)] + \
            [(f"TP{i+1}" + (" ✓" if i < len(hits) else ""), fmt(tp), pc(tp), GREEN) for i, tp in enumerate(tps)]
    for i, (title, val, sub2, col) in enumerate(cells):
        x = 0.03 + i * (bw + gx)
        box(x, bw, 0.115, 0.078)
        fig.text(x + bw / 2, 0.181, title, fontsize=6.5, color=MUTED, ha="center", va="center", weight="bold")
        fig.text(x + bw / 2, 0.155, val, fontsize=8 if len(val) <= 14 else 6.3, color=col, ha="center", va="center", weight="bold")
        fig.text(x + bw / 2, 0.129, sub2, fontsize=7, color=col, ha="center", va="center")

    # ---- trend chips (green = agrees with the trade, red = against it)
    if t.get("t4") is not None:
        def arrow(x): return "▲" if x == 1 else "▼" if x == -1 else "▬"
        def colr(x): return GREEN if x == d else RED if x == -d else MUTED
        chips = [(f"4H {arrow(t['t4'])}", colr(t["t4"])), (f"DAILY {arrow(t['t1d'])}", colr(t["t1d"])),
                 (f"BTC {arrow(t['btc'])}", colr(t["btc"])), (f"RSI {t['rsi']:.0f}", TXT),
                 (f"VOL {t['vol']:.1f}x", GREEN if t["vol"] >= 1.5 else MUTED)]
        for i, (txt, col) in enumerate(chips):
            fig.text(0.03 + i * (bw + gx) + bw / 2, 0.078, txt, fontsize=8, weight="bold", color=col, ha="center",
                     va="center", bbox=dict(boxstyle="round,pad=0.3", fc=PANEL, ec=GRID, lw=1))
    fig.text(0.04, 0.032, BRAND, fontsize=10, weight="bold", color=GOLD, va="center")
    fig.text(0.96, 0.032, "Not financial advice  ·  DYOR", fontsize=8, color=MUTED, ha="right", va="center")
    fig.savefig(path, facecolor=BG); plt.close(fig)
    return path

def safe_chart(t, path, allk=None):
    try: return make_chart(t, path, allk)
    except Exception as e:
        logging.warning("chart failed: %s", e); return None


# ---------- posting ----------
SQ_V1 = "https://www.binance.com/bapi/composite/v1/public/pgc/openApi"
SQ_V2 = "https://www.binance.com/bapi/composite/v2/public/pgc/openApi"

def sq_api(endpoint, body, base=SQ_V2):
    r = requests.post(base + endpoint, timeout=30, json=body,
                      headers={"X-Square-OpenAPI-Key": API_KEY, "Content-Type": "application/json",
                               "clienttype": "binanceSkill"})
    if endpoint == "/content/add" and r.status_code == 504:     # posted, but no id returned
        return {"publishStatus": "success_without_post_id"}
    j = r.json()
    if j.get("code") != "000000":
        raise RuntimeError(f"API error [{j.get('code')}]: {j.get('message')}")
    return j["data"]

def upload_image(path):
    """presigned URL -> PUT file -> poll until Binance returns the public image URL."""
    d = sq_api("/image/presignedUrl", {"imageName": os.path.basename(path)})
    with open(path, "rb") as f:
        requests.put(d["presignedUrl"], data=f.read(), headers={"Content-Type": "image/png"},
                     timeout=60).raise_for_status()
    for _ in range(10):
        st = sq_api("/image/imageStatus", {"fileTicket": d["fileTicket"]})
        if st["status"] == 1: return st["imageUrl"]
        if st["status"] == 2: raise RuntimeError("image processing failed: %s" % st.get("failedReason"))
        time.sleep(3)
    raise TimeoutError("image processing timed out")

TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")      # @channelusername or -100xxxxxxxxxx

def post_to_telegram(text, image=None):
    """Posts photo + text to the Telegram channel. Returns True on success."""
    if not (TG_TOKEN and TG_CHAT): return False
    base = f"https://api.telegram.org/bot{TG_TOKEN}"
    try:
        caption = text if len(text) <= 1024 else None      # photo captions max 1024 chars
        if image and os.path.exists(image):
            data = {"chat_id": TG_CHAT}
            if caption: data["caption"] = caption
            with open(image, "rb") as f:
                r = requests.post(base + "/sendPhoto", data=data, files={"photo": f}, timeout=60)
            if not r.ok:
                logging.error("Telegram photo failed: %s %s", r.status_code, r.text); return False
            if caption: return True
        r = requests.post(base + "/sendMessage", timeout=30,
                          data={"chat_id": TG_CHAT, "text": text, "disable_web_page_preview": True})
        if not r.ok:
            logging.error("Telegram message failed: %s %s", r.status_code, r.text); return False
        return True
    except Exception as e:
        logging.error("Telegram error: %s", type(e).__name__)   # no URL in logs (it holds the token)
        return False

def post_to_square(text, image=None):
    """Posts to Binance Square (text + image) and Telegram. True if at least one succeeded."""
    if DRY_RUN:
        logging.info("DRY RUN, post below (image: %s, telegram: %s):\n%s",
                     image, bool(TG_TOKEN and TG_CHAT), text); return True
    tg_ok = post_to_telegram(text, image)
    sq_ok = False
    if API_KEY:
        body = {"contentType": 1, "bodyTextOnly": text}
        if image and os.path.exists(image):
            try:
                body["imageList"] = [upload_image(image)]
            except Exception as e:
                logging.warning("Image upload failed, posting text only: %s", e)
        try:
            res = sq_api("/content/add", body, SQ_V1)
            logging.info("Posted to Square: %s", res); sq_ok = True
        except Exception as e:
            logging.error("Square post failed: %s", e)
    return sq_ok or tg_ok



# ---------- target tracker ----------
TRADES_FILE = "open_trades.json"
ENTRY_TIMEOUT = 12 * 3600         # entry never touched -> cancel silently
TRADE_EXPIRY = 72 * 3600          # stop tracking after 72h

def load_trades():
    try: return json.load(open(TRADES_FILE))
    except Exception: return []

def save_trades(trades):
    active = [t for t in trades if not t["closed"]]
    done = [t for t in trades if t["closed"]][-50:]
    json.dump(active + done, open(TRADES_FILE, "w"), indent=1)

def fmt_dur(sec):
    h, m = int(sec // 3600), int(sec % 3600 // 60)
    return f"{h}h {m}m" if h else f"{m}m"

def pct(entry, price, side):
    return (price - entry) / entry * 100 * (1 if side == "LONG" else -1)

def track_record(trades):
    done = [t for t in trades if t["closed"] and not t.get("dry") and t.get("outcome") in ("TP", "SL")][-20:]
    if len(done) < 3: return ""
    wins = sum(1 for t in done if t["hits"])
    return f"\n📊 Last {len(done)} finished signals: {wins} reached TP1 or better, {len(done) - wins} hit the stop first"

def build_update(t, trades, new_tps, sl_hit):
    coin = t["sym"].replace("USDT", ""); tag = "$" + coin
    entry = sum(t["zone"]) / 2; side = t["side"]; hits = t["hits"]
    if len(hits) == 3: head = "🏆 All 3 targets reached!"
    elif sl_hit and hits: head = f"TP{len(hits)} was reached first, then price turned back to the stop"
    elif sl_hit: head = "🛑 Stop loss hit. A small, planned loss is part of trading."
    else: head = f"🎉 TP{len(hits)} reached!"
    lines = []
    for i, tp in enumerate(t["tps"]):
        if i < len(hits):
            lines.append(f"🎯 TP{i+1}: {fmt(tp)} ✅ {pct(entry, tp, side):+.2f}% after {fmt_dur(hits[i] - t['entry_ts'])}")
        else:
            lines.append(f"🎯 TP{i+1}: {fmt(tp)} " + ("➖" if sl_hit else "⏳ still running"))
    sl_line = f"🛑 Stop loss: {fmt(t['sl'])} " + (f"❌ {pct(entry, t['sl'], side):+.2f}%" if sl_hit else "")
    tip = "\n💡 Tip: move your stop to your entry price now so this trade can't turn into a loss." \
        if len(hits) == 1 and not sl_hit else ""
    return f"""{random.choice(INTROS)}

{head}

{tag} {side.title()} update
📍 Entry zone: {fmt(t['zone'][0])} - {fmt(t['zone'][1])}
{chr(10).join(lines)}
{sl_line}
⏱ Time since signal: {fmt_dur(time.time() - t['ts'])}{tip}{track_record(trades)}

⚠️ Not financial advice. DYOR.
#{coin} #TargetHit #TradingSignals #BinanceSquare"""

def check_trades():
    trades = load_trades()
    now = time.time()
    for idx, t in enumerate(trades):
        if t["closed"]: continue
        if t.get("dry") and not DRY_RUN:          # test trade, never posted live
            t["closed"], t["outcome"] = True, "dry"; continue
        if now - t["ts"] > TRADE_EXPIRY + 6 * 3600:   # ancient or stuck: close quietly, never post old news
            t["closed"], t["outcome"] = True, "expired"; continue
        try:                                      # one bad symbol must not block the others
            n = copy.deepcopy(t)
            d = 1 if n["side"] == "LONG" else -1
            top, bot = max(n["zone"]), min(n["zone"])
            k = get_klines(n["sym"], "5m", 1000, int(n["ts"] * 1000))
            before, sl_hit = len(n["hits"]), False
            for c in k:
                ct, hi, lo = c[0] / 1000, float(c[2]), float(c[3])
                if not n["entered"]:
                    if lo <= top and hi >= bot: n["entered"], n["entry_ts"] = True, ct
                    else: continue
                if (lo <= n["sl"]) if d == 1 else (hi >= n["sl"]):   # SL checked first = conservative
                    sl_hit = True; break
                while len(n["hits"]) < 3:
                    tp = n["tps"][len(n["hits"])]
                    if (hi >= tp) if d == 1 else (lo <= tp): n["hits"].append(ct)
                    else: break
                if len(n["hits"]) == 3: break
            new_tps = len(n["hits"]) - before
            if sl_hit or len(n["hits"]) == 3:
                n["closed"], n["outcome"] = True, ("SL" if sl_hit else "TP")
            elif not n["entered"] and now - n["ts"] > ENTRY_TIMEOUT:
                n["closed"], n["outcome"] = True, "cancelled"
            elif now - n["ts"] > TRADE_EXPIRY:
                n["closed"], n["outcome"] = True, "expired"
            if new_tps or sl_hit:
                snapshot = trades[:idx] + [n] + trades[idx + 1:]
                if post_to_square(build_update(n, snapshot, new_tps, sl_hit),
                                  safe_chart(n, f"chart_update_{n['sym']}.png")):
                    trades[idx] = n
            else:
                trades[idx] = n                      # silent changes (entered/cancelled/expired)
        except Exception as e:
            logging.warning("tracker skipped %s: %s", t["sym"], e)
    save_trades(trades)


# ---------- frequency control ----------
def gate(trades):
    """Decides whether a new signal is allowed right now."""
    now = time.time()
    mine = [t for t in trades if bool(t.get("dry")) == DRY_RUN]
    if mine:
        gap = (now - max(t["ts"] for t in mine)) / 3600
        if gap < MIN_GAP_HOURS: return False, f"cooldown: last signal {gap:.1f}h ago (min {MIN_GAP_HOURS:g}h)"
    if sum(1 for t in mine if now - t["ts"] < 86400) >= MAX_PER_DAY:
        return False, f"daily limit reached ({MAX_PER_DAY} signals in 24h)"
    if sum(1 for t in mine if not t["closed"]) >= MAX_OPEN:
        return False, f"{MAX_OPEN} signals are still running"
    return True, ""


# ---------- main run ----------
def deep_research(t, btc_dir, k1, relax=False):
    sym = t["symbol"]
    with ThreadPoolExecutor(2) as ex:                         # 4H and daily candles at the same time
        f4, fd = ex.submit(get_klines, sym, "4h", 250), ex.submit(get_klines, sym, "1d", 250)
        k4, k1d = f4.result()[:-1], fd.result()[:-1]
    res = research(sym, k1, k4, k1d, btc_dir, futures_extras(sym), float(t["quoteVolume"]), relax)
    res["chg"] = float(t["priceChangePercent"]); res["qvol"] = float(t["quoteVolume"]); res["k1"] = k1
    return res

def scan(skip):
    """Stage 1: quick screen of the busiest coins (parallel). Stage 2: deep research on the best few."""
    btc_dir = trend_dir(get_klines("BTCUSDT", "4h", 250)[:-1])
    def quick(t):
        try:
            k1 = get_klines(t["symbol"], "1h", 250)[:-1]
            _, h, l, c, v = cols(k1)
            avg = sum(v[-21:-1]) / 20
            return adx(h, l, c)[0] + 5 * min(v[-1] / avg if avg else 1, 3), t, k1
        except Exception as e:
            logging.warning("skip %s: %s", t["symbol"], e); return None
    cands = [t for t in get_candidates() if t["symbol"] not in skip]
    with ThreadPoolExecutor(8) as ex:
        pool = [x for x in ex.map(quick, cands) if x]
    pool.sort(key=lambda x: -x[0])
    def deep(x):
        try: return deep_research(x[1], btc_dir, x[2])
        except Exception as e:
            logging.warning("research failed %s: %s", x[1]["symbol"], e); return None
    with ThreadPoolExecutor(4) as ex:
        results = [r for r in ex.map(deep, pool[:DEEP_N]) if r]
    return btc_dir, len(cands), results

def run_once():
    try:
        check_trades()
    except Exception as e:
        logging.error("Tracker failed: %s", e)
    trades = load_trades()
    now = time.time()
    mine = [t for t in trades if bool(t.get("dry")) == DRY_RUN]
    forced = os.getenv("FORCE_SYMBOL", "").strip().upper()
    if not forced and os.getenv("FORCE", "false").lower() != "true":
        ok, why_not = gate(trades)
        if not ok:
            logging.info("No new signal: %s", why_not); return
    active = {t["sym"] for t in trades if not t["closed"]}
    sides = [t["side"] for t in mine if not t["closed"]]
    need = MIN_SCORE
    if not mine or (now - max(t["ts"] for t in mine)) / 3600 > QUIET_HOURS:
        need = min(MIN_SCORE, QUIET_MIN)              # quiet for a long time: accept slightly lower score

    if forced:                                        # manual run for one chosen symbol
        sym = forced if forced.endswith("USDT") else forced + "USDT"
        btc_dir = trend_dir(get_klines("BTCUSDT", "4h", 250)[:-1])
        tk = next(x for x in SESSION.get(f"{FAPI}/api/v3/ticker/24hr", timeout=15).json() if x["symbol"] == sym)
        best = deep_research(tk, btc_dir, get_klines(sym, "1h", 250)[:-1], relax=True)
        if "reject" in best:
            logging.info("Forced symbol %s: %s", sym, best["reject"]); return
    else:
        btc_dir, n_scanned, results = scan(recent + list(active))
        logging.info("Bitcoin 4H trend: %s | scanned %s coins, researched %s", MOODS[btc_dir], n_scanned, len(results))
        for r in sorted(results, key=lambda r: -r.get("score", 0)):
            logging.info("  %-10s %s", r["sym"], r.get("reject") or f"{r['side']} {r['score']}/100 ({r['grade']})")
        good = [r for r in results if "reject" not in r and r["score"] >= need and sides.count(r["side"]) < MAX_SAME_SIDE]
        if not good:
            logging.info("No setup good enough this round (need %s+/100), nothing posted.", need); return
        best = max(good, key=lambda r: (r["score"], r["vol"]))
    lv = best["lv"]
    ctx = dict(t4=best["t4"], t1d=best["t1d"], btc=best["btc_dir"], rsi=best["rsi"], vol=best["vol"])
    sig = dict(sym=best["sym"], side=best["side"], zone=list(lv["zone"]), tps=lv["tps"],
               sl=lv["sl"], ts=now, hits=[], score=best["score"], grade=best["grade"], **ctx)
    if post_to_square(build_post(best, lv), safe_chart(sig, "chart_signal.png", best["k1"])):
        recent.append(best["sym"]); del recent[:-8]
        json.dump(recent, open(STATE_FILE, "w"))
        trades.append(dict(sig, zone=list(lv["zone"]), entered=False, entry_ts=None, closed=False,
                           outcome=None, dry=DRY_RUN))
        save_trades(trades)
        logging.info("Signal posted: %s %s %s/100", best["sym"], best["side"], best["score"])
    else:
        raise RuntimeError("POST FAILED on both Binance Square and Telegram, see the errors above")


# ---------- connection check ----------
def diagnose():
    """python square_signal_bot.py --diagnose [--send-test] [--square-too]  -> shows exactly what is broken."""
    mark = lambda b: "OK     " if b else "MISSING"
    print("\n== Settings ==")
    print(f"{mark(API_KEY)} SQUARE_API_KEY | {mark(TG_TOKEN)} TELEGRAM_BOT_TOKEN | {mark(TG_CHAT)} TELEGRAM_CHAT_ID")
    print(f"DRY_RUN = {DRY_RUN}  <- must be false (or unset in the yml) for real posts")
    print("\n== Binance data ==")
    try: get_klines("BTCUSDT", "1h", 5); print("OK      spot candles")
    except Exception as e: print("FAILED ", e)
    try: print("OK     " if SESSION.get(f"{FAPI_FUT}/fapi/v1/ping", timeout=10).ok else "BLOCKED", "futures API (funding / open interest; optional)")
    except Exception as e: print("BLOCKED futures API (optional):", type(e).__name__)
    if TG_TOKEN and TG_CHAT:
        print("\n== Telegram ==")
        base = f"https://api.telegram.org/bot{TG_TOKEN}"
        try:
            me = requests.get(base + "/getMe", timeout=15).json()
            print("OK      bot:" if me.get("ok") else "FAILED  token:", me.get("result", {}).get("username") or me.get("description"))
            ch = requests.get(base + "/getChat", params={"chat_id": TG_CHAT}, timeout=15).json()
            print("OK      chat found:" if ch.get("ok") else "FAILED  chat (wrong ID, or bot not added):",
                  ch.get("result", {}).get("title") or ch.get("description"))
            if me.get("ok") and ch.get("ok"):
                m = requests.get(base + "/getChatMember", params={"chat_id": TG_CHAT, "user_id": me["result"]["id"]}, timeout=15).json()
                st = m.get("result", {}).get("status", "?")
                print(("OK      " if st in ("administrator", "creator") else "WARNING ") + f"bot status in chat: {st} (channels need 'administrator' with post rights)")
        except Exception as e: print("FAILED ", type(e).__name__)
    if "--send-test" in sys.argv:
        msg = f"✅ {BRAND}: connection test, please ignore."
        print("\nTelegram test message:", "sent" if post_to_telegram(msg) else "FAILED (see error above)")
        if "--square-too" in sys.argv and API_KEY:
            try: print("Square test post:", sq_api("/content/add", {"contentType": 1, "bodyTextOnly": msg}, SQ_V1))
            except Exception as e: print("Square test post FAILED:", e)
    print("\n== Dry scan: what would the bot do right now? ==")
    try: btc_dir, n, results = scan(set())
    except Exception as e:
        print("Scan FAILED:", e); return
    print(f"Bitcoin 4H trend: {MOODS[btc_dir]} | scanned {n} coins | researched {len(results)} (need {MIN_SCORE}+)")
    for r in sorted(results, key=lambda r: -r.get("score", 0)):
        print(f"  {r['sym']:<12}", r.get("reject") or f"{r['side']} {r['score']}/100 ({r['grade']})")
    if not any("reject" not in r and r["score"] >= MIN_SCORE for r in results):
        print("-> Nothing reaches the minimum score right now. That is normal in choppy markets; lower MIN_SCORE to post more often.")


# ---------- back-test ----------
def fetch_history(sym, interval, n):
    out, end = [], None
    while len(out) < n:
        batch = get_klines(sym, interval, 1000, end=end)
        out = batch + out
        end = batch[0][0] - 1
        if len(batch) < 1000: break
    return out[-n:]

def simulate(k1, i, res):
    """Walk forward from candle i like the live tracker. Result in R (1R = distance to stop),
    exiting a third at each target; unfinished thirds are closed at the final price."""
    lv = res["lv"]; d = 1 if res["side"] == "LONG" else -1
    top, bot = max(lv["zone"]), min(lv["zone"]); mid = (top + bot) / 2; risk = lv["risk"]
    rs = [(tp - mid) * d / risk for tp in lv["tps"]]
    entered, hits, end = False, 0, min(i + 73, len(k1))
    for j in range(i + 1, end):
        hi, lo = float(k1[j][2]), float(k1[j][3])
        if not entered:
            if j - i > 12: return None
            if lo <= top and hi >= bot: entered = True
            else: continue
        if (lo <= lv["sl"]) if d == 1 else (hi >= lv["sl"]):
            return (sum(rs[:hits]) - (3 - hits)) / 3, hits, True
        while hits < 3 and ((hi >= lv["tps"][hits]) if d == 1 else (lo <= lv["tps"][hits])): hits += 1
        if hits == 3: return sum(rs) / 3, 3, False
    if not entered: return None
    last = (float(k1[end - 1][4]) - mid) * d / risk
    return (sum(rs[:hits]) + (3 - hits) * last) / 3, hits, False

def backtest(symbols, days):
    H4, D1 = 4 * H_MS, 24 * H_MS
    btc = [x[:] for x in fetch_history("BTCUSDT", "4h", 1000)[:-1]]
    btc_close = [x[0] + H4 for x in btc]
    rows = []
    for sym in symbols:
        k1 = fetch_history(sym, "1h", days * 24 + 300)[:-1]
        k4 = fetch_history(sym, "4h", 1000)[:-1]; kd = fetch_history(sym, "1d", 500)[:-1]
        c4 = [x[0] + H4 for x in k4]; cd = [x[0] + D1 for x in kd]
        i = 250
        while i < len(k1):
            t_end = k1[i][0] + H_MS
            n4, nd, nb = bisect.bisect_right(c4, t_end), bisect.bisect_right(cd, t_end), bisect.bisect_right(btc_close, t_end)
            res = research(sym, k1[max(0, i - 299):i + 1], k4[max(0, n4 - 300):n4], kd[max(0, nd - 300):nd],
                           trend_dir(btc[max(0, nb - 300):nb]))
            if "reject" not in res and res["score"] >= MIN_SCORE:
                sim = simulate(k1, i, res)
                if sim: rows.append((res["grade"],) + sim)
                i += 8; continue
            i += 1
    if not rows:
        print("No signals in this period (try more days, more symbols or a lower MIN_SCORE)."); return
    def line(name, r):
        n = len(r)
        print(f"{name:>6}: {n:3d} signals | reached TP1+: {sum(1 for x in r if x[2]) / n * 100:4.0f}% | "
              f"stopped out: {sum(1 for x in r if x[3]) / n * 100:4.0f}% | avg {sum(x[1] for x in r) / n:+.2f}R per trade")
    print(f"\nBACK-TEST  {len(symbols)} coins, ~{days} days, min score {MIN_SCORE} (fees ignored, funding/OI neutral)")
    line("ALL", rows)
    for g in ("A+", "A", "B"):
        sub = [x for x in rows if x[0] == g]
        if sub: line(g, sub)
    print("Past results do not guarantee future results. Use this to compare settings, not to predict profit.")


if __name__ == "__main__":
    if "--diagnose" in sys.argv:
        diagnose(); raise SystemExit
    if "--backtest" in sys.argv:
        a = sys.argv
        syms = a[a.index("--backtest") + 1].upper().split(",")
        days = int(a[a.index("--days") + 1]) if "--days" in a else 90
        backtest([s if s.endswith("USDT") else s + "USDT" for s in syms], days)
        raise SystemExit
    if os.getenv("RUN_ONCE", "false").lower() == "true":   # GitHub Actions mode
        try: run_once()
        except Exception as e:
            logging.error("%s", e); raise SystemExit(1)       # red run in GitHub Actions = you notice
        raise SystemExit
    while True:
        try:
            run_once()
        except Exception as e:
            logging.error("Run failed: %s", e)
        time.sleep(SCAN_EVERY)
