name: Binance Stock Signal Bot

on:
  schedule:
    # US market hours only (Mon-Fri). 13:00-21:59 UTC covers New York open to close in both summer and winter time.
    # The script itself checks the real New York clock, holidays and early closes.
    - cron: "10,40 13-21 * * 1-5"
  workflow_dispatch:
    inputs:
      mode:
        description: "run = normal | diagnose = list bStocks found + dry scan"
        required: false
        default: "run"
      dry_run:
        description: "Test only: print the post, do not publish"
        required: false
        default: "false"
      force_symbol:
        description: "Optional: force one stock, e.g. NVDA (skips market hours, frequency rules and min score)"
        required: false
        default: ""

permissions:
  contents: write

concurrency:
  group: bot-state
  cancel-in-progress: false

jobs:
  post:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - run: pip install -r requirements.txt
      - name: Run stock bot
        env:
          SQUARE_API_KEY: ${{ secrets.SQUARE_API_KEY }}
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          BRAND_NAME: "Crypto Signals"
          DRY_RUN: ${{ github.event.inputs.dry_run || 'false' }}
          FORCE_SYMBOL: ${{ github.event.inputs.force_symbol || '' }}
          MODE: ${{ github.event.inputs.mode || 'run' }}
          RUN_ONCE: "true"
          # --- frequency and quality (all optional) ---
          MIN_SCORE: "68"        # higher = fewer, stronger signals
          QUIET_HOURS: "24"      # after this many hours with no signal...
          QUIET_MIN_SCORE: "60"  # ...accept a slightly lower score
          MIN_GAP_HOURS: "3"     # minimum hours between two signals
          MAX_PER_DAY: "3"
          MAX_OPEN: "4"
          MAX_SAME_SIDE: "3"
          # EXTRA_TICKERS: "XYZ,PATH"   # more stocks whose bStock pair exists (TICKER + B + USDT)
          # EXTRA_PERPS: "NVDA,AAPL"    # stocks that have a Binance equity perpetual (allows SHORT signals)
        run: |
          if [ "$MODE" = "diagnose" ]; then python stock_signal_bot.py --diagnose
          else python stock_signal_bot.py; fi
      - name: Save chart previews
        uses: actions/upload-artifact@v4
        if: always()
        with:
          name: stock-charts
          path: chart_stock_*.png
          if-no-files-found: ignore
      - name: Save state
        if: always()
        run: |
          git config user.name "stock-bot"
          git config user.email "bot@users.noreply.github.com"
          git pull --rebase || true
          git add stock_recent.json || true
          git add stock_trades.json || true
          git diff --cached --quiet || (git commit -m "update stock state" && git push)
