"""
Binance Stock Signal Bot  --  swing signals for Binance's tokenised US stocks (bStocks)

How it works
  * Price data: bStocks spot pairs on Binance (NVDAB/USDT, TSLAB/USDT ...). They track the US stock
    1:1 and trade 24/7, but the real stock only trades Mon-Fri 9:30-16:00 New York time.
  * So the bot only posts new signals while the US market is open (no thin weekend / night signals).
  * Research: 4H entry chart + Daily trend + Nasdaq-100 (QQQ) backdrop + strength vs the market.
    Score /100 with a star rating.
  * LONG  = buy the bStock on spot (or the stock perpetual on Binance Futures).
    SHORT = only for stocks that have a Binance Futures equity perpetual (bStocks can't be shorted on spot).
  * Different look from the crypto bot: navy "terminal" chart with area line, conviction meters, plan table.

Shares the indicator / posting code with square_signal_bot.py (keep both files in the repo).

Env (all optional)
  SQUARE_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, BRAND_NAME, DRY_RUN=true|false, RUN_ONCE=true
  MIN_SCORE=68  MIN_GAP_HOURS=3  MAX_PER_DAY=3  MAX_OPEN=4  MAX_SAME_SIDE=3
  QUIET_HOURS=24 QUIET_MIN_SCORE=60   after 24h without a signal accept 60+
  MAX_SL_PCT=6  MIN_ROOM_R=0.6  MIN_QVOL_USD=500000  TOP_N=60
  EXTRA_TICKERS=AAPL,XYZ   add US tickers whose bStock exists (pair = TICKER + B + USDT)
  EXTRA_PERPS=NVDA,AAPL    stocks that have a Binance equity perpetual (so SHORT signals are allowed)
  SESSION_ANYTIME=true     also signal outside US market hours (not recommended)
  FORCE_SYMBOL=NVDA        manual run for one stock (skips gate, session and min score)
"""
import os, sys, time, json, copy, random, logging
from datetime import datetime
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor
import requests
from square_signal_bot import (ema, ema_series, rsi, atr, adx, macd_hist, swings, cols, trend_dir, fmt,
                               build_levels, get_klines, post_to_square, SESSION, FAPI, FAPI_FUT, BRAND, DRY_RUN)

def num(name, default): return float(os.getenv(name, default))
MIN_SCORE     = int(num("MIN_SCORE", 68))
QUIET_HOURS   = num("QUIET_HOURS", 24)
QUIET_MIN     = int(num("QUIET_MIN_SCORE", 60))
MIN_GAP_HOURS = num("MIN_GAP_HOURS", 3)
MAX_PER_DAY   = int(num("MAX_PER_DAY", 3))
MAX_OPEN      = int(num("MAX_OPEN", 4))
MAX_SAME_SIDE = int(num("MAX_SAME_SIDE", 3))
MAX_SL_PCT    = num("MAX_SL_PCT", 6)
MIN_ROOM      = num("MIN_ROOM_R", 0.6)
MIN_QVOL      = num("MIN_QVOL_USD", 500_000)
TOP_N         = int(num("TOP_N", 60))
SESSION_ANYTIME = os.getenv("SESSION_ANYTIME", "false").lower() == "true"
SCAN_EVERY    = int(num("SCAN_EVERY_MIN", 30)) * 60
TRADES_FILE, STATE_FILE = "stock_trades.json", "stock_recent.json"
ENTRY_TIMEOUT, TRADE_EXPIRY = 24 * 3600, 5 * 24 * 3600      # swing trades live up to 5 days

try: recent = json.load(open(STATE_FILE))
except Exception: recent = []

# ---------- the stocks ----------
NAMES = dict(AAPL="Apple", MSFT="Microsoft", NVDA="NVIDIA", GOOGL="Alphabet", GOOG="Alphabet", AMZN="Amazon",
    META="Meta Platforms", TSLA="Tesla", AVGO="Broadcom", NFLX="Netflix", AMD="AMD", INTC="Intel", MU="Micron",
    SNDK="Sandisk", CRCL="Circle", COIN="Coinbase", MSTR="Strategy", HOOD="Robinhood", PLTR="Palantir",
    ORCL="Oracle", DIS="Disney", UBER="Uber", BA="Boeing", JPM="JPMorgan", V="Visa", MA="Mastercard",
    BAC="Bank of America", WMT="Walmart", COST="Costco", KO="Coca-Cola", PEP="PepsiCo", MCD="McDonald's",
    NKE="Nike", XOM="Exxon Mobil", CVX="Chevron", PFE="Pfizer", JNJ="Johnson & Johnson", UNH="UnitedHealth",
    LLY="Eli Lilly", ABBV="AbbVie", MRK="Merck", CRM="Salesforce", ADBE="Adobe", NOW="ServiceNow",
    SHOP="Shopify", PYPL="PayPal", SNOW="Snowflake", CRWD="CrowdStrike", PANW="Palo Alto Networks",
    NET="Cloudflare", DDOG="Datadog", ABNB="Airbnb", RBLX="Roblox", SOFI="SoFi", RIVN="Rivian",
    QCOM="Qualcomm", TXN="Texas Instruments", AMAT="Applied Materials", LRCX="Lam Research", TSM="TSMC",
    ASML="ASML", ARM="Arm Holdings", SMCI="Super Micro", DELL="Dell", MARA="MARA Holdings", RIOT="Riot Platforms",
    CLSK="CleanSpark", HUT="Hut 8", CAT="Caterpillar", GE="GE Aerospace", LMT="Lockheed Martin", RTX="RTX",
    DE="Deere", MRNA="Moderna", DJT="Trump Media", AMC="AMC Entertainment", PATH="UiPath", ANET="Arista Networks",
    SPY="S&P 500 ETF", QQQ="Nasdaq-100 ETF", IWM="Russell 2000 ETF", DIA="Dow Jones ETF", VOO="Vanguard S&P 500",
    SMH="Semiconductor ETF", SOXL="Semis 3x Bull", SOXS="Semis 3x Bear", TQQQ="Nasdaq 3x Bull", SQQQ="Nasdaq 3x Bear",
    GLD="Gold ETF", SLV="Silver ETF", TLT="Treasury 20Y ETF", ARKK="ARK Innovation", IBIT="iShares Bitcoin Trust",
    XLK="Tech Sector ETF", XLF="Financials ETF", XLE="Energy ETF", SPCX="SPCX")
TICKERS = list(NAMES) + [x.strip().upper() for x in os.getenv("EXTRA_TICKERS", "").split(",") if x.strip()]
# Stocks with a Binance equity perpetual that I could confirm from Binance announcements; add more with EXTRA_PERPS
KNOWN_PERPS = set("TSLA MSTR AMZN COIN ORCL DIS UBER HUT AMC PATH ANET DJT MRNA CAT".split()) | \
              {x.strip().upper() for x in os.getenv("EXTRA_PERPS", "").split(",") if x.strip()}

def get_universe():
    """bStocks that exist as USDT pairs on Binance spot (pair = TICKER + 'B' + 'USDT'), busiest first."""
    wanted = {t + "BUSDT": t for t in TICKERS}
    out = []
    for d in SESSION.get(f"{FAPI}/api/v3/ticker/24hr", timeout=15).json():
        t = wanted.get(d["symbol"])
        if t and float(d["quoteVolume"]) >= MIN_QVOL and float(d["lastPrice"]) > 0:
            out.append(dict(d, ticker=t))
    out.sort(key=lambda d: -float(d["quoteVolume"]))
    return out[:TOP_N]

def stock_perps():
    """Tickers that really have an equity perpetual on Binance Futures; None if the API is blocked (GitHub)."""
    try:
        d = SESSION.get(f"{FAPI_FUT}/fapi/v1/exchangeInfo", timeout=15).json()
        s = {x["symbol"][:-4] for x in d["symbols"] if x.get("status") == "TRADING" and
             x.get("contractType") == "PERPETUAL" and x.get("quoteAsset") == "USDT" and
             x.get("underlyingType", "COIN") != "COIN"}
        return s or None
    except Exception:
        return None


# ---------- US market hours ----------
NY = ZoneInfo("America/New_York")
HOLIDAYS = {"2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
            "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24"}       # NYSE full closures (update yearly)
EARLY_CLOSE = {"2026-12-24", "2027-11-26"}                                  # close at 13:00

def market_state(ts=None):
    t = datetime.fromtimestamp(ts or time.time(), NY)
    day = t.date().isoformat(); m = t.hour * 60 + t.minute
    if t.weekday() >= 5 or day in HOLIDAYS: return "CLOSED", t
    close = 780 if day in EARLY_CLOSE else 960
    if 570 <= m < close: return "OPEN", t
    if 240 <= m < 570: return "PRE-MARKET", t
    if close <= m < 1200: return "AFTER-HOURS", t
    return "CLOSED", t

def can_signal(ts=None):
    """New signals only in the calm part of the session: 09:45 - 15:30 New York (13:00 close days: 12:00)."""
    st, t = market_state(ts); m = t.hour * 60 + t.minute
    last = 720 if t.date().isoformat() in EARLY_CLOSE else 930
    return st == "OPEN" and 585 <= m <= last


# ---------- research ----------
def market_context():
    """Nasdaq-100 (QQQ) backdrop, falling back to SPY: daily trend, 4H trend and 5-day return."""
    for tk in ("QQQ", "SPY"):
        try:
            k4 = get_klines(f"{tk}BUSDT", "4h", 250)[:-1]; kd = get_klines(f"{tk}BUSDT", "1d", 250)[:-1]
            c = [float(x[4]) for x in k4]
            return dict(name=tk, d1=trend_dir(kd), h4=trend_dir(k4), ret=(c[-1] / c[-31] - 1) * 100)
        except Exception: continue
    return None

def research_stock(tk, k4, kd, mkt, perps, relax=False):
    """Pure function: closed candles in, verdict out. Score /100 = Trend 30 + Momentum 25 +
    Setup & volume 20 + Market 15 + Room to run 10."""
    if len(k4) < 120 or len(kd) < 25: return dict(ticker=tk, reject="not enough history yet")
    o, h, l, c, v = cols(k4)
    price = c[-1]
    e20, e50 = ema(c, 20), ema(c, 50)
    r, a = rsi(c), atr(h, l, c)
    adx_v, pdi, mdi = adx(h, l, c)
    mh, mh_prev = macd_hist(c)
    avg_v = sum(v[-21:-1]) / 20
    vol = v[-1] / avg_v if avg_v else 1.0
    hi20, lo20 = max(h[-21:-1]), min(l[-21:-1])
    atr_pct = a / price * 100
    dc = [float(x[4]) for x in kd]; de20 = ema(dc, 20)
    t_d, t_4 = trend_dir(kd), trend_dir(k4)
    green = c[-1] > o[-1]
    base = dict(ticker=tk, name=NAMES.get(tk, tk), price=price, atr=a, rsi=r, vol=vol, adx=adx_v,
                t_d=t_d, t_4=t_4, mkt=mkt, ret=(c[-1] / c[-31] - 1) * 100 if len(c) > 31 else 0.0)
    if atr_pct < 0.25: return dict(base, reject="too quiet")
    if atr_pct > 6: return dict(base, reject=f"too wild (ATR {atr_pct:.1f}%)")
    sw_hi, sw_lo = swings(h[-150:], l[-150:])
    cands = []
    for side, d in (("LONG", 1), ("SHORT", -1)):
        word = "up" if d == 1 else "down"
        items, warns, veto, setup = [], [], None, "Trend continuation"
        # --- Trend (30)
        if t_d == d: items.append(("trend", 12, f"Daily trend is {word}"))
        elif t_d == 0: items.append(("trend", 4, None))
        else: veto = "the daily trend is against it"
        if t_4 == d: items.append(("trend", 10, f"4H trend is {word}"))
        elif t_4 == 0: items.append(("trend", 3, None))
        if (e20 - e50) * d > 0: items.append(("trend", 4, "4H averages are lined up in the trade direction"))
        if (price - de20) * d > 0: items.append(("trend", 4, f"Price is {'above' if d == 1 else 'below'} its daily 20-day average"))
        # --- Momentum (25)
        if adx_v >= 20 and (pdi - mdi) * d > 0: items.append(("mom", 9, f"ADX {adx_v:.0f}: the trend has real strength"))
        elif adx_v >= 16 and (pdi - mdi) * d > 0: items.append(("mom", 4, f"ADX {adx_v:.0f}: trend is building"))
        elif adx_v < 14: warns.append(f"sideways market (ADX {adx_v:.0f}), moves may fade")
        if (d == 1 and 40 <= r <= 62) or (d == -1 and 38 <= r <= 60): items.append(("mom", 8, f"RSI {r:.0f}: not overheated, room to run"))
        if (d == 1 and r > 78) or (d == -1 and r < 22): veto = veto or f"RSI {r:.0f} is already extreme"
        elif (d == 1 and r > 70) or (d == -1 and r < 30): warns.append(f"RSI {r:.0f} is stretched")
        if mh * d > 0 and (mh - mh_prev) * d > 0: items.append(("mom", 8, "MACD momentum is rising"))
        elif mh * d > 0: items.append(("mom", 4, "MACD momentum is positive"))
        # --- Setup & volume (20)
        cd = green if d == 1 else not green
        if (d == 1 and price > hi20 or d == -1 and price < lo20) and vol >= 1.3:
            items.append(("setup", 12, f"Breakout of the last 20 four-hour {'highs' if d == 1 else 'lows'} on {vol:.1f}x volume")); setup = "Breakout"
        elif t_d == d and abs(price - e20) <= 1.0 * a and (price - e50) * d > 0:
            items.append(("setup", 12, "Pulled back to its 20-period average inside the trend")); setup = "Trend pullback"
        elif d == 1 and r < 38 and t_d == 1:
            items.append(("setup", 8, f"Oversold dip (RSI {r:.0f}) inside a daily uptrend")); setup = "Oversold bounce"
        else: items.append(("setup", 3, None))
        if vol >= 1.5 and cd: items.append(("setup", 8, f"Volume {vol:.1f}x normal in the trade direction"))
        elif vol >= 1.2 and cd: items.append(("setup", 4, None))
        if (price - e20) * d > 3 * a: veto = veto or "price is already stretched far from its average (chasing)"
        # --- Market (15)
        cmax = dict(trend=30, mom=25, setup=20, market=15, room=10)
        if mkt:
            if mkt["d1"] == d: items.append(("market", 8, f"{mkt['name']} (the market) daily trend is {word} too"))
            elif mkt["d1"] == 0: items.append(("market", 4, None))
            else:
                warns.append(f"{mkt['name']} daily trend is against this trade")
                if mkt["h4"] == -d: veto = veto or f"the whole market ({mkt['name']}) is moving against it"
            rs = base["ret"] - mkt["ret"]
            if rs * d > 1: items.append(("market", 7, f"{'Outperforming' if d == 1 else 'Underperforming'} the market by {abs(rs):.1f}% over 5 days"))
            elif rs * d > 0: items.append(("market", 3, None))
        else: cmax["market"] = 0
        # --- Room (10) + safety
        lv = build_levels(side, price, a, sw_hi, sw_lo)
        mid = sum(lv["zone"]) / 2; sl_pct = lv["risk"] / mid * 100
        if sl_pct > MAX_SL_PCT: veto = veto or f"stop would be {sl_pct:.1f}% away (too wide)"
        if lv["room"] < MIN_ROOM: veto = veto or f"a {'resistance' if d == 1 else 'support'} level is right on top of the entry"
        if lv["room"] >= 3: items.append(("room", 10, "Clear path: no major wall before target 2"))
        elif lv["room"] >= 2.2: items.append(("room", 6, "Fairly clear path to target 2"))
        else: items.append(("room", 2, None))
        if lv["room"] < 2: warns.append(f"{'resistance' if d == 1 else 'support'} only {lv['room']:.1f}R away, later targets may stall")
        if side == "SHORT" and not (tk in perps if perps is not None else tk in KNOWN_PERPS):
            veto = veto or "no Binance Futures perpetual to short this stock"
        total = sum(cmax.values())
        score = int(round(sum(p for _, p, _ in items) / total * 100))
        cats = {k: sum(p for c_, p, _ in items if c_ == k) for k in cmax}
        why = [t for _, p, t in sorted(items, key=lambda x: -x[1]) if t and p > 0]
        cands.append(dict(base, side=side, score=score, why=why, warns=warns, lv=lv, sl_pct=sl_pct, veto=veto,
                          setup=setup, cats=cats, cmax=cmax))
    ok = cands if relax else [x for x in cands if not x["veto"]]
    if not ok:
        top = max(cands, key=lambda x: x["score"])
        return dict(base, reject=f"{top['side']} {top['score']}/100 blocked: {top['veto']}")
    best = max(ok, key=lambda x: x["score"])
    if best["veto"]: best["warns"].insert(0, f"normal rules would block this ({best['veto']})")
    return best

def stars(score): return max(2, min(5, round(score / 20)))


# ---------- post writer (different style from the crypto bot) ----------
HOOKS = ["📊 Stock setup", "🏛 Wall Street meets Binance", "📈 Swing idea", "🔎 Stock watch"]
def build_post(s):
    lv = s["lv"]; tk = s["ticker"]; name = s["name"]; side = s["side"]; d = 1 if side == "LONG" else -1
    z1, z2 = lv["zone"]; mid = (z1 + z2) / 2; tps, sl = lv["tps"], lv["sl"]
    rr = abs(tps[1] - mid) / abs(mid - sl); sl_pct = abs(mid - sl) / mid * 100
    pc = lambda x: f"{(x - mid) / mid * 100 * d:+.1f}%"
    st, t = market_state()
    why = "\n".join(f"• {w}" for w in s["why"][:5])
    warn = "".join(f"\n⚠️ Watch: {w}" for w in s["warns"][:2])
    mk = s["mkt"]; mood = {1: "up 🟢", -1: "down 🔴", 0: "sideways ⚪"}[mk["d1"]] if mk else "n/a"
    size = 10 / (sl_pct / 100)
    perp_ok = tk in KNOWN_PERPS
    if side == "LONG":
        how = f"• Spot: buy {tk}B/USDT (no leverage needed)" + (f"\n• Futures: {tk}USDT perpetual (keep leverage low, 3x or less)" if perp_ok else "")
    else:
        how = f"• Futures only: short {tk}USDT perpetual (bStocks can't be shorted on spot), keep leverage 3x or less"
    return f"""{random.choice(HOOKS)}: {name} (${tk}B)

{'🟢 LONG (buy)' if side == 'LONG' else '🔴 SHORT (sell)'} · {'★' * stars(s['score'])}{'☆' * (5 - stars(s['score']))} conviction {s['score']}/100
🧩 Setup: {s['setup']} · Swing trade, about 2-5 days

💵 Trade plan (prices in USDT)
Entry zone: {fmt(z1)} - {fmt(z2)}
Stop loss: {fmt(sl)} ({pc(sl)})
Target 1: {fmt(tps[0])} ({pc(tps[0])})
Target 2: {fmt(tps[1])} ({pc(tps[1])})
Target 3: {fmt(tps[2])} ({pc(tps[2])})
Reward vs risk: 1 : {rr:.1f}

🧠 Why this stock, why now
{why}
🏛 Market backdrop: {mk['name'] if mk else 'index'} daily trend {mood} · US session {st.lower()} ({t:%H:%M} ET){warn}

🛠 How to trade it
{how}
🧮 Sizing example: $1,000 account, risk 1% = $10 → position about ${size:,.0f} (stop is {sl_pct:.1f}% away)

📅 Check the earnings date first; stocks can gap at the US open. After target 1, move your stop to entry.
{BRAND} · Not financial advice. bStocks are tokenised certificates, not shares, and are not offered to US persons.
#bStocks #{tk} #Stocks #BinanceSquare #{'Long' if side == 'LONG' else 'Short'}"""


# ---------- chart (navy terminal look: area line, plan table, conviction meters) ----------
def make_stock_chart(t, path, k4):
    import matplotlib; matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    from datetime import timezone
    BG, PANEL, GRID = "#0a1424", "#101d33", "#1b2b45"
    TXT, MUTED = "#e8eef9", "#7f93b3"
    CYAN, AMBER, UP, DOWN = "#35d0ff", "#ffb020", "#2ee59d", "#ff5a6e"
    SHOW = 70
    allc = [float(c[4]) for c in k4]
    e20, e50 = ema_series(allc, 20)[-SHOW:], ema_series(allc, 50)[-SHOW:]
    k = k4[-SHOW:]; n = len(k); cl = allc[-n:]
    hi_ = [float(c[2]) for c in k]; lo_ = [float(c[3]) for c in k]
    side = t["side"]; d = 1 if side == "LONG" else -1
    top, bot = max(t["zone"]), min(t["zone"]); mid = (top + bot) / 2
    tps, sl, hits = t["tps"], t["sl"], t["hits"]
    rr = abs(tps[1] - mid) / abs(mid - sl)
    tk = t["ticker"]; name = NAMES.get(tk, tk); pc = lambda x: f"{(x - mid) / mid * 100 * d:+.1f}%"
    gcol = UP if d == 1 else DOWN

    fig = plt.figure(figsize=(7.2, 9.0), dpi=150, facecolor=BG)
    ax = fig.add_axes([0.03, 0.46, 0.94, 0.37], facecolor=PANEL)
    for sp in ax.spines.values(): sp.set_visible(False)
    ax.grid(axis="y", color=GRID, lw=0.6); ax.set_axisbelow(True)
    ax.tick_params(colors=MUTED, labelsize=7, length=0); ax.yaxis.tick_right()
    xend, xl = n + 32, n + 12
    ax.set_xlim(-1, xend)
    levels = list(tps) + [sl, top, bot]
    lo, hi = min(lo_[-45:] + levels), max(hi_[-45:] + levels); pad = (hi - lo) * 0.12
    ax.set_ylim(lo - pad, hi + pad)

    def idx_of(ts):
        best = 0
        for i, c in enumerate(k):
            if c[0] / 1000 <= ts: best = i
        return best
    x0 = idx_of(t["ts"])
    xs = list(range(n))
    ax.fill_between(xs, cl, lo - pad, color=CYAN, alpha=0.10, lw=0)
    ax.plot(xs, cl, color=CYAN, lw=1.9, zorder=4)
    ax.plot(xs, e20[-n:], color=AMBER, lw=1.0, ls="--", zorder=3, label="20-period average")
    ax.plot(xs, e50[-n:], color=MUTED, lw=1.0, ls=":", zorder=3, label="50-period average")
    ax.legend(loc="upper left", fontsize=7, frameon=False, labelcolor=MUTED, handlelength=1.6)
    ax.add_patch(Rectangle((x0, mid), xend - x0, tps[2] - mid, color=UP, alpha=0.07, lw=0))
    ax.add_patch(Rectangle((x0, mid), xend - x0, sl - mid, color=DOWN, alpha=0.10, lw=0))
    ax.add_patch(Rectangle((x0, bot), xend - x0, top - bot, color=CYAN, alpha=0.28, lw=0))
    ax.scatter([n - 1], [cl[-1]], s=46, color=TXT, edgecolor=CYAN, linewidth=1.5, zorder=7)
    labels = []
    def level(y, text, fc, tc, ec="none", ls="--", lc=None):
        ax.hlines(y, x0, xl - 1, color=lc or fc, ls=ls, lw=1.0, zorder=2); labels.append([y, text, fc, tc, ec])
    level(mid, f"ENTRY  {fmt(mid)}", CYAN, BG, ls="-")
    for i, tp in enumerate(tps):
        done = i < len(hits)
        level(tp, f"T{i+1}  {fmt(tp)}  {pc(tp)}" + (" ✓" if done else ""), UP if done else BG, BG if done else UP, ec=UP, lc=UP,
              ls="-" if done else "--")
    level(sl, f"STOP  {fmt(sl)}  {pc(sl)}", DOWN, "white", ls="-")
    labels.append([cl[-1], f"NOW  {fmt(cl[-1])}", "#22344f", TXT, "none"])
    for i, hts in enumerate(hits):
        ax.scatter(idx_of(hts), tps[i], marker="*", s=230, color=AMBER, edgecolor="white", linewidth=0.6, zorder=8)
    ax.text(n + 1.5, (mid + tps[1]) / 2, "PROFIT\nZONE", color=UP, fontsize=7.5, weight="bold", alpha=0.8, va="center", linespacing=1.0)
    ax.text(n + 1.5, (mid + sl) / 2, "RISK\nZONE", color=DOWN, fontsize=7.5, weight="bold", alpha=0.8, va="center", linespacing=1.0)
    gap = (hi - lo + 2 * pad) * 0.058
    labels.sort(key=lambda x: x[0]); ys = [x[0] for x in labels]
    for i in range(1, len(ys)):
        if ys[i] - ys[i - 1] < gap: ys[i] = ys[i - 1] + gap
    shift = (sum(ys) - sum(x[0] for x in labels)) / len(ys)
    for (y0, text, fc, tc, ec), y in zip(labels, ys):
        ax.text(xl, y - shift, text, color=tc, fontsize=7, weight="bold", va="center", ha="left", zorder=6,
                bbox=dict(boxstyle="round,pad=0.3", fc=fc, ec=ec, lw=0.8))
    ticks = list(range(0, n, 12)); ax.set_xticks(ticks)
    ax.set_xticklabels([datetime.fromtimestamp(k[i][0] / 1000, timezone.utc).strftime("%d %b") for i in ticks])
    ax.text(0.5, 0.5, BRAND, transform=ax.transAxes, fontsize=34, color="white", alpha=0.03, ha="center", va="center", rotation=18, weight="bold")

    # ---- header
    st, tm = market_state()
    fig.text(0.04, 0.943, name, fontsize=23, weight="bold", color=TXT, va="center")
    fig.text(0.04, 0.905, f"{tk}B/USDT  ·  4H chart  ·  US market {st.lower()}", fontsize=9.5, color=MUTED, va="center")
    fig.text(0.96, 0.945, "▲ LONG" if d == 1 else "▼ SHORT", fontsize=14, weight="bold", color=BG, ha="right", va="center",
             bbox=dict(boxstyle="round,pad=0.45", fc=gcol, ec="none"))
    sc = t.get("score")
    if sc is not None:
        fig.text(0.96, 0.903, "★" * stars(sc) + "☆" * (5 - stars(sc)) + f"  {sc}/100", fontsize=10, color=AMBER, ha="right", va="center", weight="bold")
    fig.add_artist(Rectangle((0.03, 0.853), 0.94, 0.03, transform=fig.transFigure, fc=PANEL, ec=GRID, lw=1))
    if hits: info, ic = f"TARGET {len(hits)} REACHED ✓  ·  move your stop to entry to protect profit", AMBER
    else: info, ic = f"SETUP  {t.get('setup', 'Swing trade')}   ·   wait for price inside the cyan zone   ·   swing 2-5 days", CYAN
    fig.text(0.045, 0.868, info, fontsize=8.2, color=ic, va="center", weight="bold")

    # ---- plan table
    fig.add_artist(Rectangle((0.03, 0.285), 0.94, 0.135, transform=fig.transFigure, fc=PANEL, ec=GRID, lw=1))
    cells = [("ENTRY ZONE", f"{fmt(top)} - {fmt(bot)}", "wait for price", CYAN), ("STOP LOSS", fmt(sl), pc(sl), DOWN),
             ("REWARD : RISK", f"1 : {rr:.1f}", "to target 2", TXT)] + \
            [(f"TARGET {i+1}" + (" ✓" if i < len(hits) else ""), fmt(tp), pc(tp), UP) for i, tp in enumerate(tps)]
    for i, (title, val, sub, col) in enumerate(cells):
        cx = 0.19 + (i % 3) * 0.31; ry = 0.405 if i < 3 else 0.345
        fig.text(cx, ry, title, fontsize=7, color=MUTED, ha="center", va="center", weight="bold")
        fig.text(cx, ry - 0.02, val, fontsize=11 if len(val) <= 13 else 8, color=col, ha="center", va="center", weight="bold")
        fig.text(cx, ry - 0.039, sub, fontsize=7.5, color=col, ha="center", va="center")

    # ---- conviction meters
    if t.get("cats"):
        fig.text(0.04, 0.258, "CONVICTION BREAKDOWN", fontsize=8.5, color=MUTED, weight="bold", va="center")
        rows = [("TREND", "trend"), ("MOMENTUM", "mom"), ("SETUP + VOLUME", "setup"), ("MARKET BACKDROP", "market"), ("ROOM TO RUN", "room")]
        for i, (lab, key) in enumerate(rows):
            y = 0.222 - i * 0.037; mx = t["cmax"][key]
            fig.text(0.04, y, lab, fontsize=8, color=TXT, va="center", weight="bold")
            fig.add_artist(Rectangle((0.27, y - 0.007), 0.53, 0.014, transform=fig.transFigure, fc=GRID, ec="none"))
            if mx:
                fr = min(1, t["cats"][key] / mx)
                fig.add_artist(Rectangle((0.27, y - 0.007), 0.53 * fr, 0.014, transform=fig.transFigure,
                                         fc=UP if fr >= 0.7 else CYAN if fr >= 0.4 else AMBER, ec="none"))
                fig.text(0.83, y, f"{t['cats'][key]:.0f}/{mx}", fontsize=8, color=MUTED, va="center")
            else: fig.text(0.83, y, "n/a", fontsize=8, color=MUTED, va="center")
    fig.text(0.04, 0.032, BRAND, fontsize=10, weight="bold", color=CYAN, va="center")
    fig.text(0.96, 0.032, "bStocks are tokenised certificates  ·  Not financial advice", fontsize=7.5, color=MUTED, ha="right", va="center")
    fig.savefig(path, facecolor=BG); plt.close(fig)
    return path

def safe_chart(t, path, k4):
    try: return make_stock_chart(t, path, k4)
    except Exception as e:
        logging.warning("chart failed: %s", e); return None


# ---------- tracker ----------
def load_trades():
    try: return json.load(open(TRADES_FILE))
    except Exception: return []

def save_trades(trades):
    json.dump([t for t in trades if not t["closed"]] + [t for t in trades if t["closed"]][-50:], open(TRADES_FILE, "w"), indent=1)

def fmt_dur(sec):
    h = int(sec // 3600)
    return f"{h // 24}d {h % 24}h" if h >= 24 else f"{h}h {int(sec % 3600 // 60)}m"

def pct(entry, price, side): return (price - entry) / entry * 100 * (1 if side == "LONG" else -1)

def track_record(trades):
    done = [t for t in trades if t["closed"] and not t.get("dry") and t.get("outcome") in ("TP", "SL")][-20:]
    if len(done) < 3: return ""
    w = sum(1 for t in done if t["hits"])
    return f"\n📊 Last {len(done)} finished stock signals: {w} reached target 1 or better, {len(done) - w} hit the stop first"

def build_update(t, trades, sl_hit):
    tk, name, side, hits = t["ticker"], NAMES.get(t["ticker"], t["ticker"]), t["side"], t["hits"]
    entry = sum(t["zone"]) / 2
    if len(hits) == 3: head = "🏆 All 3 targets reached"
    elif sl_hit and hits: head = f"Target {len(hits)} was reached first, then price came back to the stop"
    elif sl_hit: head = "🛑 Stop loss hit. A small, planned loss."
    else: head = f"🎯 Target {len(hits)} reached"
    rows = []
    for i, tp in enumerate(t["tps"]):
        rows.append(f"Target {i+1}: {fmt(tp)} " + (f"✅ {pct(entry, tp, side):+.1f}% in {fmt_dur(hits[i] - t['entry_ts'])}" if i < len(hits)
                                                  else "➖" if sl_hit else "⏳ running"))
    tip = "\n💡 Move your stop to your entry price now so the trade can't turn into a loss." if len(hits) == 1 and not sl_hit else ""
    return f"""📣 Stock update: {name} (${tk}B) {side.title()}

{head}

Entry zone: {fmt(t['zone'][0])} - {fmt(t['zone'][1])}
{chr(10).join(rows)}
Stop loss: {fmt(t['sl'])}{' ❌ ' + format(pct(entry, t['sl'], side), '+.1f') + '%' if sl_hit else ''}
⏱ Open for {fmt_dur(time.time() - t['ts'])}{tip}{track_record(trades)}

{BRAND} · Not financial advice.
#bStocks #{tk} #TargetHit"""

def check_trades():
    trades, now = load_trades(), time.time()
    for idx, t in enumerate(trades):
        if t["closed"]: continue
        if t.get("dry") and not DRY_RUN: t["closed"], t["outcome"] = True, "dry"; continue
        if now - t["ts"] > TRADE_EXPIRY + 12 * 3600: t["closed"], t["outcome"] = True, "expired"; continue
        try:
            n = copy.deepcopy(t); d = 1 if n["side"] == "LONG" else -1
            top, bot = max(n["zone"]), min(n["zone"])
            k = get_klines(n["ticker"] + "BUSDT", "15m", 1000, int(n["ts"] * 1000))
            before, sl_hit = len(n["hits"]), False
            for c in k:
                ct, hi, lo = c[0] / 1000, float(c[2]), float(c[3])
                if not n["entered"]:
                    if lo <= top and hi >= bot: n["entered"], n["entry_ts"] = True, ct
                    else: continue
                if (lo <= n["sl"]) if d == 1 else (hi >= n["sl"]): sl_hit = True; break      # stop checked first
                while len(n["hits"]) < 3:
                    tp = n["tps"][len(n["hits"])]
                    if (hi >= tp) if d == 1 else (lo <= tp): n["hits"].append(ct)
                    else: break
                if len(n["hits"]) == 3: break
            if sl_hit or len(n["hits"]) == 3: n["closed"], n["outcome"] = True, ("SL" if sl_hit else "TP")
            elif not n["entered"] and now - n["ts"] > ENTRY_TIMEOUT: n["closed"], n["outcome"] = True, "cancelled"
            elif now - n["ts"] > TRADE_EXPIRY: n["closed"], n["outcome"] = True, "expired"
            if len(n["hits"]) > before or sl_hit:
                snap = trades[:idx] + [n] + trades[idx + 1:]
                k4 = get_klines(n["ticker"] + "BUSDT", "4h", 200)
                if post_to_square(build_update(n, snap, sl_hit), safe_chart(n, f"chart_stock_update_{n['ticker']}.png", k4)):
                    trades[idx] = n
            else: trades[idx] = n
        except Exception as e:
            logging.warning("tracker skipped %s: %s", t.get("ticker"), e)
    save_trades(trades)


# ---------- frequency control + scan ----------
def gate(trades):
    now = time.time(); mine = [t for t in trades if bool(t.get("dry")) == DRY_RUN]
    if mine:
        gap = (now - max(t["ts"] for t in mine)) / 3600
        if gap < MIN_GAP_HOURS: return False, f"cooldown: last signal {gap:.1f}h ago (min {MIN_GAP_HOURS:g}h)"
    if sum(1 for t in mine if now - t["ts"] < 86400) >= MAX_PER_DAY: return False, f"daily limit reached ({MAX_PER_DAY})"
    if sum(1 for t in mine if not t["closed"]) >= MAX_OPEN: return False, f"{MAX_OPEN} signals are still running"
    return True, ""

def scan(skip):
    mkt, perps = market_context(), stock_perps()
    cands = [d for d in get_universe() if d["ticker"] not in skip]
    def one(d):
        try:
            sym = d["symbol"]
            with ThreadPoolExecutor(2) as ex:
                f4, fd = ex.submit(get_klines, sym, "4h", 250), ex.submit(get_klines, sym, "1d", 250)
                k4, kd = f4.result()[:-1], fd.result()[:-1]
            r = research_stock(d["ticker"], k4, kd, mkt, perps); r["k4"] = k4; return r
        except Exception as e:
            logging.warning("skip %s: %s", d["ticker"], e); return None
    with ThreadPoolExecutor(6) as ex: results = [r for r in ex.map(one, cands) if r]
    return mkt, perps, len(cands), results

def run_once():
    try: check_trades()
    except Exception as e: logging.error("Tracker failed: %s", e)
    trades, now = load_trades(), time.time()
    forced = os.getenv("FORCE_SYMBOL", "").strip().upper().replace("USDT", "")
    forced = forced[:-1] if forced.endswith("B") and forced[:-1] in NAMES else forced
    if not forced and os.getenv("FORCE", "false").lower() != "true":
        if not SESSION_ANYTIME and not can_signal():
            st, t = market_state(); logging.info("US market is %s (%s ET): no new signals now.", st, t.strftime("%a %H:%M")); return
        ok, why = gate(trades)
        if not ok: logging.info("No new signal: %s", why); return
    mine = [t for t in trades if bool(t.get("dry")) == DRY_RUN]
    active = {t["ticker"] for t in trades if not t["closed"]}
    sides = [t["side"] for t in mine if not t["closed"]]
    need = MIN_SCORE
    if not mine or (now - max(t["ts"] for t in mine)) / 3600 > QUIET_HOURS: need = min(MIN_SCORE, QUIET_MIN)
    if forced:
        mkt, perps = market_context(), stock_perps(); sym = forced + "BUSDT"
        k4, kd = get_klines(sym, "4h", 250)[:-1], get_klines(sym, "1d", 250)[:-1]
        best = research_stock(forced, k4, kd, mkt, perps, relax=True); best["k4"] = k4
        if "reject" in best: logging.info("Forced %s: %s", forced, best["reject"]); return
    else:
        mkt, perps, n, results = scan(set(recent[-6:]) | active)
        logging.info("Market: %s | perps list: %s | researched %s bStocks",
                     f"{mkt['name']} daily {mkt['d1']:+d}" if mkt else "n/a", "live" if perps else "built-in", n)
        for r in sorted(results, key=lambda r: -r.get("score", 0))[:12]:
            logging.info("  %-6s %s", r["ticker"], r.get("reject") or f"{r['side']} {r['score']}/100 [{r['setup']}]")
        good = [r for r in results if "reject" not in r and r["score"] >= need and sides.count(r["side"]) < MAX_SAME_SIDE]
        if not good: logging.info("No setup good enough this round (need %s+/100), nothing posted.", need); return
        best = max(good, key=lambda r: (r["score"], r["vol"]))
    lv = best["lv"]
    sig = dict(ticker=best["ticker"], side=best["side"], zone=list(lv["zone"]), tps=lv["tps"], sl=lv["sl"], ts=now,
               hits=[], score=best["score"], setup=best["setup"], cats=best["cats"], cmax=best["cmax"])
    if post_to_square(build_post(best), safe_chart(sig, "chart_stock_signal.png", best["k4"])):
        recent.append(best["ticker"]); del recent[:-10]; json.dump(recent, open(STATE_FILE, "w"))
        trades.append(dict(sig, entered=False, entry_ts=None, closed=False, outcome=None, dry=DRY_RUN))
        save_trades(trades); logging.info("Signal posted: %s %s %s/100", best["ticker"], best["side"], best["score"])
    else:
        raise RuntimeError("POST FAILED on both Binance Square and Telegram, see the errors above")

def diagnose():
    st, t = market_state()
    print(f"\n== US market ==\n{st} ({t:%a %d %b %H:%M} ET) | new signals allowed now: {can_signal()}")
    try:
        uni = get_universe(); print(f"\n== bStocks found on Binance spot: {len(uni)} ==\n" + ", ".join(d['ticker'] for d in uni))
    except Exception as e: print("Universe FAILED:", e); return
    p = stock_perps(); print("\n== Equity perpetuals ==\n" + (f"live list from Binance: {len(p)} contracts" if p else
          f"Binance futures blocked here, using built-in list: {', '.join(sorted(KNOWN_PERPS))}"))
    mkt, perps, n, results = scan(set())
    print(f"\n== Dry scan ({n} stocks, need {MIN_SCORE}+) ==")
    for r in sorted(results, key=lambda r: -r.get("score", 0)):
        print(f"  {r['ticker']:<6}", r.get("reject") or f"{r['side']} {r['score']}/100 [{r['setup']}]")

if __name__ == "__main__":
    if "--diagnose" in sys.argv: diagnose(); raise SystemExit
    if os.getenv("RUN_ONCE", "false").lower() == "true":
        try: run_once()
        except Exception as e: logging.error("%s", e); raise SystemExit(1)
        raise SystemExit
    while True:
        try: run_once()
        except Exception as e: logging.error("Run failed: %s", e)
        time.sleep(SCAN_EVERY)
