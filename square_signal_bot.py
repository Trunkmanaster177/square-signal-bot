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


def run_diagnostics(send_test=False):
    """Check public Binance market endpoints and Telegram credentials without placing trades."""
    ok = True
    logging.info("=== Binance Square Signal Bot diagnostics ===")

    try:
        _get_json(f"{FAPI}/api/v3/ping", timeout=10)
        ticker = _get_json(f"{FAPI}/api/v3/ticker/price", params={"symbol": "BTCUSDT"}, timeout=10)
        if not isinstance(ticker, dict) or "price" not in ticker:
            raise RuntimeError("unexpected BTCUSDT ticker response")
        logging.info("Spot API: OK (BTCUSDT %s)", ticker["price"])
    except Exception as exc:
        ok = False
        logging.error("Spot API: FAILED (%s)", exc)

    try:
        universe = futures_universe()
        if universe:
            logging.info("USDT Futures API: OK (%s active perpetual pairs)", len(universe))
        else:
            ok = False
            logging.error("USDT Futures API: FAILED (no usable exchangeInfo response)")
    except Exception as exc:
        ok = False
        logging.error("USDT Futures API: FAILED (%s)", exc)

    if TG_TOKEN and TG_CHAT:
        try:
            me = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getMe", timeout=12)
            me.raise_for_status()
            payload = me.json()
            if not payload.get("ok"):
                raise RuntimeError(payload.get("description", "Telegram getMe failed"))
            logging.info("Telegram API: OK (bot @%s)", payload.get("result", {}).get("username", "unknown"))
            if send_test:
                sent = requests.post(
                    f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                    data={"chat_id": TG_CHAT, "text": "✅ Binance Square Signal Bot connection test successful."},
                    timeout=20
                )
                sent.raise_for_status()
                result = sent.json()
                if not result.get("ok"):
                    raise RuntimeError(result.get("description", "Telegram test message failed"))
                logging.info("Telegram test message: SENT")
        except Exception as exc:
            ok = False
            logging.error("Telegram: FAILED (%s)", exc)
    else:
        logging.warning("Telegram: SKIPPED (TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID secret is missing)")
        if send_test:
            ok = False

    logging.info("Diagnostics result: %s", "ALL CHECKS PASSED" if ok else "ONE OR MORE CHECKS FAILED")
    return ok


if __name__ == "__main__":
    if "--diagnose" in sys.argv:
        raise SystemExit(0 if run_diagnostics(send_test="--send-test" in sys.argv) else 1)
    if "--backtest" in sys.argv:
        a = sys.argv
        syms = a[a.index("--backtest") + 1].upper().split(",")
        days = int(a[a.index("--days") + 1]) if "--days" in a else 90
        backtest([s if s.endswith("USDT") else s + "USDT" for s in syms], days)
        raise SystemExit
    if os.getenv("RUN_ONCE", "false").lower() == "true":   # GitHub Actions mode
        run_once()
        raise SystemExit
    while True:
        try:
            run_once()
        except Exception as e:
            logging.error("Run failed: %s", e)
        time.sleep(SCAN_EVERY)
