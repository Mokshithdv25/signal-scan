# Signal scan

Scans every NSE mainboard stock and writes a report of things worth looking into. It reads public market data only. It has no broker connection and never places an order.

## Run it

```sh
signals/run.sh
```

Then open `signals/out/report.html`. The first run takes about 15 minutes because it fetches results for every stock; later runs take a few minutes because results are cached and only refreshed when a new quarter is due.

```sh
signals/run.sh --offline              # rebuild the report from cached data, no network
signals/run.sh --universe total-market  # only the Nifty Total Market 750
signals/run.sh --limit 80             # quick trial on the first 80 symbols
signals/run.sh --fresh                # download prices again, even if they were downloaded in the last 4 hours
```

Each list is also written as a CSV in `signals/out/`.

## Keep it current automatically

```sh
signals/auto.sh on
```

After that, macOS keeps the report current by itself. No terminal and no other app has to be open.

- **When it checks:** at login and every ten minutes while the laptop is on. NSE itself is asked at most every 25 minutes.
- **What a check does:** it asks NSE whether the closing file of a trading day newer than the report is out. If not, it stops there. If so, it runs the full scan. So the scan runs once per trading day, soon after NSE publishes, whatever time zone the laptop is in. Weekends and market holidays cost nothing.
- **Lid shut:** macOS wakes a closed laptop for a few seconds now and then. A check that lands in one of those notes that a new day is out and waits; the scan itself starts within ten minutes of you opening the laptop.
- **When a scan finishes:** a macOS notification says which day the report now shows and how many names joined each list. The names are in `signals/out/whats_new.txt`. If the report is open from `serve.sh`, reload the page.
- **If a scan fails** (no network, Yahoo not answering, an incomplete download): the report is left as it was and the scan is tried again after 1 hour, then 2, 4, 8 and 12.

```sh
signals/auto.sh status   # is it on, which day the report shows, what it last did
signals/auto.sh now      # check right now, in this window
signals/auto.sh off      # stop; nothing runs in the background after this
```

`on` adds one file, `~/Library/LaunchAgents/local.signal-scan.plist`, which is what tells macOS to run the check; `off` removes it. The activity log is `~/Library/Logs/signal-scan.log`, and the last scan's full output is `signals/cache/auto_last_scan.log`. If you move the project folder, run `signals/auto.sh on` again from the new place.

Only one scan runs at a time. If you start `run.sh` while the automatic scan is running, it says so and stops.

Two rules protect the report from a bad download, whoever starts the scan:

- **Incomplete prices.** If stocks that had prices last time come back empty, they are asked for again. If more than a handful are still missing, the scan stops and changes nothing.
- **Market still open.** Before 4 pm India time, today's prices are live prices and not closes, so that day is left out and the report shows the previous close.

## On your phone

```sh
signals/serve.sh --phone
```

It prints two addresses. Open either one on a phone that is on the same Wi-Fi. The page switches to a phone layout by itself: one card per stock, tabs that scroll sideways, and a "Sort by" box. Adding, selling and removing in the mock portfolio work from the phone too.

- **Like an app:** in Safari, use Share, then "Add to Home Screen". It opens full-screen from its own icon, with a Reload button beside the title.
- **When it works:** only while the laptop is awake, on the same Wi-Fi, and `serve.sh --phone` is running.
- **Who can reach it:** any device on that Wi-Fi, and they can change the mock portfolio as well as read it. Use it on your home network, not on public Wi-Fi. Without `--phone` the server answers this computer only.
- **First time:** macOS may ask whether Python may accept incoming connections. Allow it, or the phone cannot connect.

## On the web, without the laptop

`.github/workflows/scan.yml` runs the scan on GitHub every weekday evening (India time) and publishes the result with GitHub Pages. GitHub starts scheduled runs late, sometimes by hours. To run one right away, use "Run workflow" on the repo's Actions tab.

The page is public, so nothing personal is built into it:

- **Mock portfolio:** on the web page it is kept in your browser's own storage and worked out there, from price files published beside the page. It is never uploaded, and `portfolio.csv` is never committed (it is in `.gitignore`). Each device has its own; **Export** saves a `portfolio.csv` and **Import** loads one, including the laptop's `signals/portfolio.csv`.
- **Limits of that:** clearing the browser's site data erases it, and buy dates can go back about a year, which is as far as the published index history reaches.

```sh
signals/run.sh --public   # build the web copy here, in signals/public (out/ is left alone)
```

## Watchlist

Press ☆ beside any stock, on any list, to put it on the Watchlist tab. That tab shows each watched stock's price moves and which lists it is on today, and has a box to add any scanned stock by symbol. The watchlist is kept in the browser, on the web page and the laptop page alike, so each device (and each address the page is opened from) has its own.

## The signals

The numbers live in `RULES` at the top of `scan.py`. Change one and re-run.

| List | Rule |
|---|---|
| NSE sectors moving | An NSE sector or theme index (Nifty Auto, Nifty India Defence, Nifty Capital Goods and so on) is up 5% or more over one week or one month, on NSE's official index closes. |
| Industries moving | A finer cut: stocks grouped by Yahoo's industry label, where the median stock is up 5% or more over one week or one month. Groups need at least 4 stocks. |
| Up big | Stock is up 30% or more over one month (21 sessions), or up 60% or more over three months (63 sessions). The report shows which rule was met and can filter to either or both. |
| Cheap growth | Both at once: latest quarter's net profit is up 60% or more on the same quarter last year, and PEG is 1 or less (current P/E divided by annualised profit growth over the last 8 quarters). "Cheap growth ★" marks those also up 25% or more on the previous quarter. Stocks already on "Up big" are kept off this list, because momentum has its own. |
| Deep dips | Price is down 50% or more from its 3-year high, and P/E is down 50% or more from where it was at that high. |

The first tab, "On 2+ lists", shows stocks that appear on more than one list.

Stocks that trade less than ₹0.25 crore a day are skipped (`min_turnover_cr`). There is no market-cap rule; the report has a box to filter by market cap when you want one.

## Mock portfolio

A paper portfolio for trying out picks. It uses no real money, has no broker connection and places no orders.

```sh
signals/serve.sh
```

That opens the report in your browser from a small server on this computer, which is what lets the page save changes. It keeps running until you press Ctrl+C.

- Press **+** beside any stock on any list, give an amount and a buy date, and it is added. "Add a stock" on the Mock portfolio tab takes any NSE symbol.
- **Sell** books a sale on a date you choose. **Remove** deletes a purchase as if it was never made.
- Buys and sells are booked at that day's closing price. A day the market was shut moves to the next session.
- Buying the same stock again adds a second row, so adding on the way up is tracked purchase by purchase.

What the tab shows:

- **Portfolio gain**, and next to it what the same money would have gained in the Nifty 500, Nifty Midcap 150 and Nifty Smallcap 250 if it had gone in and come out on the same days. Each holding also shows what each index did over the days it was held.
- **Growth of 100**: the portfolio's day-to-day return on whatever it held, charted against the three indices from the first buy. Adding money later does not move the line.
- **From high since buy** on each holding, for reading a trailing stop by eye. Nothing is sold automatically.

Holdings are kept in `signals/portfolio.csv` (`id, symbol, buy_date, amount, sell_date, note`). You can edit it by hand; leave `id` blank on new rows. Opening `out/report.html` directly, without `serve.sh`, shows the portfolio as of the last scan but cannot change it.

To compare against other indices, change `BENCHMARKS` at the top of `portfolio.py`, using the names in NSE's index file (for example `Nifty 50`).

Limits: stock prices are adjusted for splits and dividends, so a buy price can differ slightly from the price quoted that day, and gains include dividends. The NSE indices used do not include dividends, which gives the portfolio a small head start, typically around 1% a year. No brokerage, tax or slippage is taken off. Booking at the closing price of the day a signal appears is slightly generous, since in practice you could only buy the next day.

## Where the numbers come from, and their limits

- Stock list and broad industries: NSE's public CSV files.
- Sector indices: NSE's end-of-day index file, one per session, which has the official close and P/E of every NSE index. The first run downloads a year of them (about a minute); after that only new days. Broad-market, factor, debt and leveraged indices are filtered out by name (`NOT_A_SECTOR` in `scan.py`); what is left is treated as a sector or theme.
- Index members: NSE's member-list file for each index (`NSE_SECTOR_FILES` in `scan.py`). NSE names these files irregularly, so a few indices have no list here. They still show their move, just without member stocks or the "Sector moving" mark on their stocks.
- NSE's indices hold mostly larger companies. The "Industries moving" list exists to catch moves among small stocks that no index holds.
- Newest closes Yahoo is missing: NSE's end-of-day price file (`sec_bhavdata_full`), which has the official close of every stock. While the next session is running, Yahoo often has no bar for the day before for most NSE stocks; those closes are filled from NSE's file, and the scan's output says how many. Where both sources have a close they agree.
- Prices, quarterly and annual net profit, market cap, P/E and fine-grained industry: Yahoo Finance, through the `yfinance` library. This is unofficial data for personal use. It can be late or wrong, so confirm a result at the source before acting on it.
- Year-on-year and quarter-on-quarter growth use reported quarterly net profit. Yahoo's statements sometimes run a quarter behind its headline stats, or miss the year-ago quarter. In those cases Yahoo's own published year-on-year figure is used and the quarter's profit is worked back from it (`yoy_src` is `yahoo` in the CSV).
- When Yahoo gives two different growth figures for the same quarter, the lower one is shown and the row gets a ⚠ (`yoy_src` is `disputed`). A ⚠ also marks a result that is a quarter old because Yahoo has nothing newer.
- Yahoo keeps only about five quarters per company. Because of that, the 8-quarter growth rate and the P/E at an earlier price high are estimated from annual results plus the latest trailing-twelve-month profit, with a straight line between known points. Companies with a loss in that window get no PEG.
- A company that went from a loss to a profit is left off the cheap growth list, since a percentage means nothing there.
- A ⚠ can also mark a one-day price move bigger than exchange limits normally allow. That usually means a split, bonus or demerger the price history has not adjusted for, which can fake a dip or a jump. Hover the mark to see the reason.
- Two kinds of rows are left off the cheap growth and dip lists even though they meet the rule, because the data behind them is distorted. The report says how many under each list and names them, and `out/signals.json` has them under `left_out`.
  - One quarter supplies over 75% of the year's profit. That is usually a one-off gain, so the P/E is not reliable.
  - The "dip" includes a one-day drop of over 30%, which is almost always an unadjusted split, bonus or demerger.
- SME-platform stocks and BSE-only stocks are not covered.
