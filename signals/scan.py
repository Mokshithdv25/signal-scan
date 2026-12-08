#!/usr/bin/env python3
"""Signal scanner for NSE-listed stocks.

Reads public market data and writes a report of things worth looking into.
It never places orders and has no broker connection.

    signals/run.sh                 # full scan, writes signals/out/report.html
    signals/run.sh --limit 80      # quick trial on the first 80 symbols
    signals/run.sh --offline       # rebuild the report from cached data only
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import io
import json
import logging
import re
import shutil
import sys
import time
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf
from yfinance.data import YfData

import portfolio

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "cache"
OUT = ROOT / "out"
BUSY = 3  # exit code when another scan holds the lock
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))  # India has no daylight saving
SESSION_FINAL = dt.time(16, 0)  # India time; before this, today's prices are not closing prices yet

# ---------------------------------------------------------------------------
# The rules. Change a number here and re-run; nothing else needs editing.
# ---------------------------------------------------------------------------
RULES = {
    # 1. Sectors: an NSE sector index is up this much over a week OR a month.
    #    The same number is used for the finer industry groups (median stock in the group).
    "sector_move_pct": 5.0,
    "sector_min_stocks": 4,
    # 2. Stocks doing unusually well: up this much in one month (21 sessions),
    #    OR this much in three months (63 sessions).
    "mover_1m_pct": 30.0,
    "mover_3m_pct": 60.0,
    # 3. Cheap growth: one list, and a stock must meet both halves.
    #    a) latest quarter's net profit up this much on the same quarter last year, and
    "yoy_profit_pct": 60.0,
    #    b) PEG at or under this: P/E divided by annualised profit growth over the last 8 quarters.
    "peg_max": 1.0,
    #    Special mention within the list: profit also up this much on the previous quarter.
    "qoq_profit_pct": 25.0,
    #    Stocks already on the "Up big" list are kept off this one: momentum has its own list.
    # 5. Deep dips: price AND P/E both down at least this much from the high.
    "dip_price_pct": 50.0,
    "dip_pe_pct": 50.0,
    "dip_lookback_years": 3,
    # Housekeeping, not a strategy rule: skip stocks that barely trade
    # (median daily traded value over 20 sessions, in Rs crore). Set 0 to keep everything.
    "min_turnover_cr": 0.25,
}

NSE_EQUITY_LIST = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
NSE_TOTAL_MARKET = "https://nsearchives.nseindia.com/content/indices/ind_niftytotalmarket_list.csv"
# NSE's end-of-day file with the official close of every index, one file per session.
NSE_INDEX_CLOSE = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv"
# NSE's end-of-day price file: the official close of every stock, one file per session.
NSE_DAILY_PRICES = "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv"
NSE_INDEX_MEMBERS = "https://nsearchives.nseindia.com/content/indices/{file}.csv"
# Everything in that file that is NOT a sector or theme: broad-market, factor/strategy,
# leveraged, debt and volatility indices. What is left is treated as a sector.
NOT_A_SECTOR = re.compile(
    r"(^nifty ?(50|100|200|500|1000)$|next (50|100)|midcap|smallcap|microcap|largemid|total market|"
    r"multicap 50:25:25|equal-cap|sme emerge|dividend|shariah|volatility|alpha|beta|equal weight|liquid|"
    r"value|quality|momentum|growth|esg|multifactor|top \d+|ahimsa|fpi|vix|inverse|leverage|futures|"
    r"arbitrage|g-sec|bond|rate index|usd|corporate group|invits)", re.I)
# Member-list file for each sector index (NSE's file names are irregular, so they are spelled out).
# An index with no entry here still shows its move; it just has no member stocks listed.
NSE_SECTOR_FILES = {
    "Nifty Auto": "ind_niftyautolist",
    "Nifty Bank": "ind_niftybanklist",
    "Nifty Energy": "ind_niftyenergylist",
    "Nifty Financial Services": "ind_niftyfinancelist",
    "Nifty FMCG": "ind_niftyfmcglist",
    "Nifty IT": "ind_niftyitlist",
    "Nifty Media": "ind_niftymedialist",
    "Nifty Metal": "ind_niftymetallist",
    "Nifty MNC": "ind_niftymnclist",
    "Nifty Pharma": "ind_niftypharmalist",
    "Nifty PSU Bank": "ind_niftypsubanklist",
    "Nifty Realty": "ind_niftyrealtylist",
    "Nifty India Consumption": "ind_niftyconsumptionlist",
    "Nifty Commodities": "ind_niftycommoditieslist",
    "Nifty Infrastructure": "ind_niftyinfralist",
    "Nifty PSE": "ind_niftypselist",
    "Nifty Services Sector": "ind_niftyservicelist",
    "Nifty CPSE": "ind_niftycpselist",
    "Nifty Private Bank": "ind_nifty_privatebanklist",
    "Nifty Oil & Gas": "ind_niftyoilgaslist",
    "Nifty Financial Services 25/50": "ind_niftyfinancialservices25-50list",
    "Nifty Healthcare Index": "ind_niftyhealthcarelist",
    "Nifty India Digital": "ind_niftyindiadigital_list",
    "Nifty Mobility": "ind_niftymobility_list",
    "Nifty India Defence": "ind_niftyindiadefence_list",
    "Nifty Financial Services Ex-Bank": "ind_niftyfinancialservicesexbank_list",
    "Nifty Transportation & Logistics": "ind_niftytransportationandlogistics_list",
    "Nifty MidSmall Financial Services": "ind_niftymidsmallfinancailservice_list",
    "Nifty MidSmall Healthcare": "ind_niftymidsmallhealthcare_list",
    "Nifty MidSmall IT & Telecom": "ind_niftymidsmallitAndtelecom_list",
    "Nifty MidSmall India Consumption": "ind_niftymidsmallindiaconsumption_list",
    "Nifty Core Housing": "ind_niftycorehousing_list",
    "Nifty Consumer Durables": "ind_niftyconsumerdurableslist",
    "Nifty Non-Cyclical Consumer": "ind_niftynon-cyclicalconsumer_list",
    "Nifty EV & New Age Automotive": "ind_niftyEv_NewAgeAutomotive_list",
    "Nifty India Tourism": "ind_niftyindiatourism_list",
    "Nifty AI Catalysts": "ind_niftyaicatalystslist",
    "Nifty India Manufacturing": "ind_niftyindiamanufacturing_list",
    "Nifty Rural": "ind_niftyRural_list",
    "Nifty Capital Markets": "ind_niftyCapitalMarkets_list",
    "Nifty India New Age Consumption": "ind_niftyIndiaNewAgeConsumption_list",
    "Nifty India Railways PSU": "ind_niftyIndiaRailwaysPSU_list",
    "Nifty IPO": "ind_niftyIPO_list",
    "Nifty India Internet": "ind_niftyIndiaInternet_list",
    "Nifty Chemicals": "ind_niftyChemicals_list",
    "Nifty Conglomerate 50": "ind_niftyConglomerate50_list",
    "Nifty NBFC": "ind_niftyNBFC_list",
    "Nifty Waves": "ind_niftyWaves_list",
    "Nifty Cement": "ind_niftyCement_list",
    "Nifty Construction": "ind_niftyConstruction_list",
    "Nifty Hospitals": "ind_niftyHospitals_list",
    "Nifty Housing Finance": "ind_niftyHousingFinance_list",
    "Nifty Insurance": "ind_niftyInsurance_list",
    "Nifty Power": "ind_niftyPower_list",
    "Nifty Retail": "ind_niftyRetail_list",
    "Nifty Consumer Services": "ind_niftyConsumerServices_list",
    "Nifty Capital Goods": "ind_niftyCapitalGoods_list",
    "Nifty Telecommunications": "ind_niftyTelecommunications_list",
}
YH_TIMESERIES = "https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{sym}"
YH_SUMMARY = "https://query2.finance.yahoo.com/v10/finance/quoteSummary/{sym}"
YH_QUOTE = "https://query1.finance.yahoo.com/v7/finance/quote"
TS_TYPES = [
    "quarterlyNetIncomeCommonStockholders", "quarterlyNetIncome", "quarterlyTotalRevenue",
    "annualNetIncomeCommonStockholders", "annualNetIncome", "annualTotalRevenue",
    "trailingNetIncomeCommonStockholders", "trailingNetIncome",
]

logging.getLogger("yfinance").setLevel(logging.CRITICAL)


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Universe
# ---------------------------------------------------------------------------
def _cached_csv(url: str, name: str, max_age_days: int, offline: bool) -> pd.DataFrame:
    path = CACHE / name
    fresh = path.exists() and (time.time() - path.stat().st_mtime) < max_age_days * 86400
    if not fresh and not offline:
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
            r.raise_for_status()
            path.write_bytes(r.content)
        except Exception as exc:  # keep going on an older copy if we have one
            if not path.exists():
                raise SystemExit(f"Could not download {url}: {exc}")
            log(f"warning: using older copy of {name} ({exc})")
    if not path.exists():
        raise SystemExit(f"{name} is not cached yet; run once without --offline.")
    df = pd.read_csv(io.BytesIO(path.read_bytes()))
    df.columns = [c.strip() for c in df.columns]
    return df


def load_universe(which: str, offline: bool) -> pd.DataFrame:
    """Return symbol, name and NSE's broad industry (known for ~750 larger names)."""
    tm = _cached_csv(NSE_TOTAL_MARKET, "nse_total_market.csv", 7, offline)
    broad = dict(zip(tm["Symbol"].str.strip(), tm["Industry"].str.strip()))
    if which == "total-market":
        uni = pd.DataFrame({"symbol": tm["Symbol"].str.strip(), "name": tm["Company Name"].str.strip()})
    else:
        eq = _cached_csv(NSE_EQUITY_LIST, "nse_equity_list.csv", 7, offline)
        eq = eq[eq["SERIES"].str.strip().isin(["EQ", "BE"])]
        uni = pd.DataFrame({"symbol": eq["SYMBOL"].str.strip(), "name": eq["NAME OF COMPANY"].str.strip()})
    uni["nse_industry"] = uni["symbol"].map(broad)
    return uni.drop_duplicates("symbol").reset_index(drop=True)


# ---------------------------------------------------------------------------
# NSE sector indices
# ---------------------------------------------------------------------------
def load_index_history(sessions: list[pd.Timestamp], offline: bool) -> tuple[pd.DataFrame, dict]:
    """Official closes of every NSE index for the given sessions, plus the newest index P/Es.

    NSE publishes one small file per session. They are fetched once and kept, so a
    normal run only downloads the days it has not seen."""
    path = CACHE / "nse_indices.pkl"
    store = pd.read_pickle(path) if path.exists() else {"close": {}, "absent": set(), "pe": {}, "pe_date": ""}
    want = [d.date() for d in sessions]
    todo = [d for d in want if d.isoformat() not in store["close"]
            # a day NSE had no file for is only asked for again while it is recent
            and (d.isoformat() not in store["absent"] or (want[-1] - d).days <= 5)]
    if todo and not offline:
        log(f"NSE index closes: fetching {len(todo)} daily files")
        web = requests.Session()
        web.headers["User-Agent"] = "Mozilla/5.0"
        failures = 0
        for n, d in enumerate(todo, 1):
            key = d.isoformat()
            try:
                r = web.get(NSE_INDEX_CLOSE.format(d=d), timeout=30)
                code = r.status_code
            except requests.RequestException:
                code = -1
            if code == 404:
                store["absent"].add(key)
            elif code == 200:
                try:
                    df = pd.read_csv(io.BytesIO(r.content))
                    df.columns = [c.strip() for c in df.columns]
                    if str(df["Index Date"].iloc[0]).strip() != f"{d:%d-%m-%Y}":
                        raise ValueError("NSE served another day's file under this name")
                    names = df["Index Name"].astype(str).str.strip()
                    closes = pd.to_numeric(df["Closing Index Value"], errors="coerce")
                    store["close"][key] = {k: float(v) for k, v in zip(names, closes) if v == v}
                    if "P/E" in df.columns and key >= store["pe_date"]:
                        pes = pd.to_numeric(df["P/E"], errors="coerce")
                        store["pe"] = {k: float(v) for k, v in zip(names, pes) if v == v}
                        store["pe_date"] = key
                except Exception:
                    store["absent"].add(key)  # not the file we expected
            else:
                failures += 1
                if failures >= 5:
                    log("NSE is not answering; carrying on with the index data already saved")
                    break
                time.sleep(5)
            time.sleep(0.1)
            if n % 50 == 0:
                pd.to_pickle(store, path)
                log(f"NSE index closes {n}/{len(todo)}")
        pd.to_pickle(store, path)
    if not store["close"]:
        return pd.DataFrame(), {}
    frame = pd.DataFrame.from_dict({pd.Timestamp(k): v for k, v in store["close"].items()}, orient="index")
    frame = frame.sort_index().reindex(pd.DatetimeIndex(sessions))
    while len(frame) and frame.iloc[-1].isna().all():  # newest file not published yet
        frame = frame.iloc[:-1]
    return frame.ffill(limit=3), store["pe"]


def load_index_members(offline: bool) -> dict[str, list[str]]:
    """Which stocks are in each NSE sector index."""
    folder = CACHE / "nse_members"
    folder.mkdir(exist_ok=True)
    out: dict[str, list[str]] = {}
    for name, file in NSE_SECTOR_FILES.items():
        path = folder / f"{file}.csv"
        fresh = path.exists() and (time.time() - path.stat().st_mtime) < 7 * 86400
        if not fresh and not offline:
            try:
                r = requests.get(NSE_INDEX_MEMBERS.format(file=file), headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
                if r.status_code == 200 and b"Symbol" in r.content[:400]:
                    path.write_bytes(r.content)
            except requests.RequestException:
                pass  # keep any older copy
            time.sleep(0.1)
        if path.exists():
            df = pd.read_csv(io.BytesIO(path.read_bytes()))
            df.columns = [c.strip() for c in df.columns]
            out[name] = [s.strip() for s in df["Symbol"].astype(str)]
    return out


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------
def _download_prices(batch: list[str], years: int):
    """Daily closes and volumes for one batch, keeping only the stocks that came back with data."""
    tickers = [s + ".NS" for s in batch]
    df = None
    for attempt in range(3):
        try:
            df = yf.download(tickers, period=f"{years}y", interval="1d", auto_adjust=True,
                             progress=False, threads=True)
            if df is not None and not df.empty:
                break
        except Exception as exc:
            log(f"price download retry ({exc})")
        time.sleep(20 * (attempt + 1))
    if df is None or df.empty:
        return None
    c, v = df["Close"], df["Volume"]
    if isinstance(c, pd.Series):
        c, v = c.to_frame(tickers[0]), v.to_frame(tickers[0])
    c = c.dropna(axis=1, how="all")
    return (c, v[c.columns]) if c.shape[1] else None


def load_prices(symbols: list[str], years: int, offline: bool,
                fresh: bool = False) -> tuple[pd.DataFrame, pd.DataFrame]:
    path = CACHE / "prices.pkl"
    cached = pd.read_pickle(path) if path.exists() else None
    if cached is not None:
        age_h = (time.time() - path.stat().st_mtime) / 3600
        # Reuse a download from the last few hours if it covered everything asked for now.
        if offline or (not fresh and age_h < 4 and set(symbols) <= cached["asked"]):
            keep = [s for s in symbols if s in cached["close"].columns]
            return cached["close"][keep], cached["volume"][keep]
    if offline:
        raise SystemExit("No cached prices; run once without --offline.")

    closes, volumes = [], []
    step = 150
    for i in range(0, len(symbols), step):
        got = _download_prices(symbols[i:i + step], years)
        if got:
            closes.append(got[0])
            volumes.append(got[1])
        log(f"prices {min(i + step, len(symbols))}/{len(symbols)}")

    # A connection that drops mid-download (the laptop going to sleep, say) loses stocks without
    # any error. Ask again for every stock that had prices last time and has none now.
    known = [s for s in symbols if cached is not None and s in cached["close"].columns]
    lost: list[str] = []
    for attempt in range(3):
        have = set().union(*(c.columns for c in closes)) if closes else set()
        lost = [s for s in known if s + ".NS" not in have]
        if not lost or attempt == 2:
            break
        log(f"{len(lost)} stocks came back without prices; asking for them again")
        time.sleep(15)
        for i in range(0, len(lost), step):
            got = _download_prices(lost[i:i + step], years)
            if got:
                closes.append(got[0])
                volumes.append(got[1])
    if not closes:
        raise SystemExit("Price download returned nothing; Yahoo may be rate-limiting. Try again later.")
    # Never let a thin download replace a full one: stop here, before anything saved is touched.
    # A few can go for real reasons (a delisting, a symbol change), so a handful is allowed.
    if len(lost) > max(10, 0.005 * len(known)):
        raise SystemExit(f"Price download is incomplete: {len(lost)} stocks that had prices last time came back "
                         f"empty ({', '.join(lost[:5])}, ...). Nothing was changed. Try again later.")
    if lost:
        log(f"no prices this time for {len(lost)} stocks: {', '.join(lost)}")

    close = pd.concat(closes, axis=1).sort_index()
    volume = pd.concat(volumes, axis=1).sort_index()
    close.columns = [c[:-3] for c in close.columns]
    volume.columns = [c[:-3] for c in volume.columns]
    close = close.loc[:, ~close.columns.duplicated()]
    volume = volume.loc[:, ~volume.columns.duplicated()][close.columns]
    close.index = pd.to_datetime(close.index).tz_localize(None)
    volume.index = close.index
    # While the Indian session is still running, today's row holds live prices, not closes.
    now = dt.datetime.now(IST)
    if len(close) and close.index[-1].date() == now.date() and now.time() < SESSION_FINAL:
        log(f"the {close.index[-1].date()} session has not finished; using closes through the day before")
        close = close.iloc[:-1].dropna(axis=1, how="all")  # also drops a stock that only listed today
        volume = volume.iloc[:-1][close.columns]
    close, volume = fill_from_nse(close, volume)
    pd.to_pickle({"close": close, "volume": volume, "asked": set(symbols)}, path)
    return close, volume


def _nse_daily_file(day: dt.date) -> pd.DataFrame | None:
    """NSE's price file for one session, indexed by symbol. None if there is none (yet)."""
    folder = CACHE / "nse_daily"
    folder.mkdir(exist_ok=True)
    path = folder / f"{day.isoformat()}.csv"
    if not path.exists():
        try:
            r = requests.get(NSE_DAILY_PRICES.format(d=day), headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        except requests.RequestException:
            return None
        if r.status_code != 200 or b"CLOSE_PRICE" not in r.content[:400]:
            return None
        # On a day without trading NSE can serve the previous session's file under the new name.
        if f"{day:%d-%b-%Y}".encode() not in r.content[:600]:
            return None
        path.write_bytes(r.content)
        for old in sorted(folder.glob("*.csv"))[:-6]:  # only the newest few are ever needed
            old.unlink()
    df = pd.read_csv(io.BytesIO(path.read_bytes()))
    df.columns = [c.strip() for c in df.columns]
    for col in ("SYMBOL", "SERIES"):
        df[col] = df[col].astype(str).str.strip()
    df = df[df["SERIES"].isin(["EQ", "BE", "BZ"])].drop_duplicates("SYMBOL").set_index("SYMBOL")
    for col in ("PREV_CLOSE", "CLOSE_PRICE", "TTL_TRD_QNTY"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def fill_from_nse(close: pd.DataFrame, volume: pd.DataFrame):
    """Fill the closes Yahoo is missing for the newest sessions from NSE's own daily file.

    While the next session is running, Yahoo often has no bar for the day before for most NSE
    stocks. NSE's file has every official close, and that close is used as it is. One case needs
    care: a split or bonus that took effect after that day. Yahoo has then already scaled the
    older prices down, so NSE's close would look like a huge one-day jump; there the close is
    instead worked out from the previous close and NSE's own change on the day."""
    now = dt.datetime.now(IST)
    last_done = now.date() if now.time() >= SESSION_FINAL else now.date() - dt.timedelta(days=1)
    days = [d.date() for d in close.index[-3:]]
    day = days[-1] + dt.timedelta(days=1)
    while day <= last_done and len(days) < 10:  # finished sessions Yahoo has no row for at all
        days.append(day)
        day += dt.timedelta(days=1)
    for day in days:
        ts = pd.Timestamp(day)
        before = close.loc[close.index < ts].iloc[-10:]
        if before.empty or day > last_done:
            continue
        prev = before.ffill().iloc[-1]  # each stock's last close in the two weeks before
        have = close.loc[ts] if ts in close.index else pd.Series(float("nan"), index=close.columns)
        need = prev.index[prev.notna() & have.isna()]
        if len(need) <= 10:  # a few stocks do not trade on any given day
            continue
        nse = _nse_daily_file(day)
        if nse is None:
            continue  # a holiday or a weekend, or NSE has not published it
        need = [s for s in need if s in nse.index and nse.at[s, "PREV_CLOSE"] > 0 and nse.at[s, "CLOSE_PRICE"] > 0]
        if not need:
            continue
        if ts not in close.index:
            close.loc[ts] = float("nan")
            volume.loc[ts] = float("nan")
            close, volume = close.sort_index(), volume.sort_index()
        official, base = nse.loc[need, "CLOSE_PRICE"], nse.loc[need, "PREV_CLOSE"]
        jump = (official / prev[need] - 1).abs() > 0.25  # against Yahoo's adjusted previous close
        calm = (official / base - 1).abs() <= 0.25       # against NSE's own previous close
        close.loc[ts, need] = official.where(~(jump & calm), prev[need] * official / base).values
        volume.loc[ts, need] = nse.loc[need, "TTL_TRD_QNTY"].values
        log(f"{len(need)} closes for {day} were missing on Yahoo and were filled from NSE's daily price file")
    return close, volume


def trim_partial_session(close: pd.DataFrame, volume: pd.DataFrame):
    """Drop a trailing row that only a few stocks have (data still arriving)."""
    counts = close.notna().sum(axis=1)
    while len(close) > 30 and counts.iloc[-1] < 0.5 * counts.iloc[-30:].max():
        close, volume, counts = close.iloc[:-1], volume.iloc[:-1], counts.iloc[:-1]
    return close, volume


def price_metrics(close: pd.DataFrame, volume: pd.DataFrame, lookback_years: int) -> dict[str, dict]:
    asof = close.index[-1]
    start = asof - pd.DateOffset(years=lookback_years)
    out: dict[str, dict] = {}
    for sym in close.columns:
        c = close[sym].dropna()
        if len(c) < 6 or (asof - c.index[-1]).days > 7:
            continue  # too new, or stale/suspended
        last = float(c.iloc[-1])
        if not last > 0:
            continue

        def ret(n: int):
            if len(c) <= n or not c.iloc[-1 - n] > 0:
                return None
            return (last / float(c.iloc[-1 - n]) - 1) * 100

        look = c[c.index >= start]
        peak_at = look.idxmax()
        peak = float(look.loc[peak_at])
        since_peak = c[c.index >= peak_at].pct_change()
        quarter = c.iloc[-64:].pct_change()
        v = volume[sym].reindex(c.index).fillna(0)
        out[sym] = {
            "price": last,
            "r1w": ret(5), "r1m": ret(21), "r3m": ret(63),
            "off52": (last / float(c.iloc[-252:].max()) - 1) * 100,
            "peak": peak, "peak_date": peak_at.date().isoformat(),
            "dd": (last / peak - 1) * 100,
            # One-day moves beyond exchange price bands usually mean an unadjusted
            # split, bonus or demerger in the data rather than a real move.
            "worst_day": float(since_peak.min()) * 100 if since_peak.notna().any() else 0.0,
            "best_day_3m": float(quarter.max()) * 100 if quarter.notna().any() else 0.0,
            "turnover": float((c * v).iloc[-20:].median() / 1e7),
        }
    return out


# ---------------------------------------------------------------------------
# Fundamentals (Yahoo Finance)
# ---------------------------------------------------------------------------
class Yahoo:
    def __init__(self) -> None:
        self.data = YfData()
        self.calls = 0

    def get(self, url: str, params: dict):
        """Return parsed JSON, None if Yahoo has no such symbol. Backs off when throttled."""
        for attempt in range(5):
            self.calls += 1
            try:
                r = self.data.get(url, params=params, timeout=25)
                code = r.status_code
            except Exception as exc:
                code, r = -1, None
                if "404" in str(exc) or "Not Found" in str(exc):
                    return None
            if code == 200:
                try:
                    return r.json()
                except Exception:
                    return None
            if code in (400, 404):
                return None
            wait = 30 * (2 ** attempt)
            log(f"Yahoo is throttling (status {code}); waiting {wait}s")
            time.sleep(wait)
        raise RuntimeError("Yahoo kept refusing requests")


def _raw(x):
    if isinstance(x, dict):
        x = x.get("raw")
    return x if isinstance(x, (int, float)) and x == x else None


def fetch_fundamentals(yh: Yahoo, sym: str, today: dt.date) -> dict:
    ysym = sym + ".NS"
    rec = {"fetched": today.isoformat(), "q": {}, "a": {}, "ttm": None,
           "industry": None, "sector": None, "eqg": None, "revg": None, "mrq": None, "ttm_ks": None}
    j = yh.get(YH_TIMESERIES.format(sym=ysym), {
        "symbol": ysym, "type": ",".join(TS_TYPES),
        "period1": int(time.time()) - 6 * 366 * 86400, "period2": int(time.time()) + 86400})
    series: dict[str, dict[str, float]] = {}
    for res in ((j or {}).get("timeseries") or {}).get("result") or []:
        kind = (res.get("meta") or {}).get("type", [None])[0]
        pts = {}
        for item in res.get(kind) or []:
            if item and _raw(item.get("reportedValue")) is not None:
                pts[item["asOfDate"]] = float(_raw(item["reportedValue"]))
        if kind:
            series[kind] = pts
    for prefix, key in (("quarterly", "q"), ("annual", "a")):
        ni = series.get(prefix + "NetIncomeCommonStockholders") or series.get(prefix + "NetIncome") or {}
        rev = series.get(prefix + "TotalRevenue") or {}
        for d in sorted(set(ni) | set(rev)):
            rec[key][d] = {"ni": ni.get(d), "rev": rev.get(d)}
    ttm = series.get("trailingNetIncomeCommonStockholders") or series.get("trailingNetIncome") or {}
    if ttm:
        d = max(ttm)
        rec["ttm"] = {"date": d, "ni": ttm[d]}

    j = yh.get(YH_SUMMARY.format(sym=ysym), {
        "modules": "assetProfile,defaultKeyStatistics,financialData",
        "corsDomain": "finance.yahoo.com", "formatted": "false", "symbol": ysym})
    res = ((j or {}).get("quoteSummary") or {}).get("result") or []
    if res:
        prof = res[0].get("assetProfile") or {}
        rec["industry"], rec["sector"] = prof.get("industry") or None, prof.get("sector") or None
        stats = res[0].get("defaultKeyStatistics") or {}
        # Yahoo's headline stats: year-on-year profit growth for its "most recent quarter",
        # which can be a quarter newer (or older) than the statements fetched above.
        rec["eqg"] = _raw(stats.get("earningsQuarterlyGrowth"))
        rec["ttm_ks"] = _raw(stats.get("netIncomeToCommon"))
        mrq = _raw(stats.get("mostRecentQuarter"))
        if mrq:
            rec["mrq"] = dt.datetime.fromtimestamp(mrq, dt.timezone.utc).date().isoformat()
        rec["revg"] = _raw((res[0].get("financialData") or {}).get("revenueGrowth"))
    return rec


def last_quarter_end(today: dt.date) -> dt.date:
    q_month = ((today.month - 1) // 3) * 3  # 0, 3, 6, 9 -> end of previous quarter
    if q_month == 0:
        return dt.date(today.year - 1, 12, 31)
    return dt.date(today.year, q_month + 1, 1) - dt.timedelta(days=1)


def needs_refresh(rec: dict | None, today: dt.date) -> bool:
    if not rec or "mrq" not in rec:  # missing, or saved by an older version of this script
        return True
    age = (today - dt.date.fromisoformat(rec["fetched"])).days
    if age < 1:
        return False
    dates = list(rec.get("q") or {}) + ([rec["ttm"]["date"]] if rec.get("ttm") else [])
    if not dates:
        return age >= 30  # Yahoo has nothing for it; look again monthly
    latest = dt.date.fromisoformat(max(dates))
    expected = last_quarter_end(today)
    if latest >= expected:
        return age >= 45  # already has the newest quarter
    if (today - expected).days <= 75:
        return age >= 2  # results season: new numbers may land any day
    return age >= 14


def load_fundamentals(symbols: list[str], today: dt.date, offline: bool) -> dict[str, dict]:
    path = CACHE / "fundamentals.json"
    store = json.loads(path.read_text()) if path.exists() else {}
    todo = [] if offline else [s for s in symbols if needs_refresh(store.get(s), today)]
    if todo:
        log(f"fetching results for {len(todo)} stocks (cached: {len(symbols) - len(todo)})")
        yh = Yahoo()
        for n, sym in enumerate(todo, 1):
            try:
                store[sym] = fetch_fundamentals(yh, sym, today)
            except RuntimeError as exc:
                log(f"stopping fundamentals fetch early: {exc}. Re-run later to continue.")
                break
            time.sleep(0.12)
            if n % 100 == 0 or n == len(todo):
                path.write_text(json.dumps(store))
                log(f"results {n}/{len(todo)}")
        path.write_text(json.dumps(store))
    return store


def load_quotes(symbols: list[str], offline: bool) -> dict[str, dict]:
    path = CACHE / "quotes.json"
    store = json.loads(path.read_text()) if path.exists() else {}
    if offline:
        return store
    yh = Yahoo()
    fields = "marketCap,trailingPE,longName,shortName,financialCurrency,regularMarketPrice"
    step = 150
    for i in range(0, len(symbols), step):
        chunk = symbols[i:i + step]
        try:
            j = yh.get(YH_QUOTE, {"symbols": ",".join(s + ".NS" for s in chunk), "fields": fields})
        except RuntimeError as exc:
            log(f"quote fetch stopped early: {exc}")
            break
        for q in ((j or {}).get("quoteResponse") or {}).get("result") or []:
            sym = (q.get("symbol") or "")[:-3]
            store[sym] = {"mcap": q.get("marketCap"), "pe": q.get("trailingPE"),
                          "name": q.get("longName") or q.get("shortName"),
                          "ccy": q.get("financialCurrency")}
        time.sleep(0.2)
    path.write_text(json.dumps(store))
    return store


# ---------------------------------------------------------------------------
# Fundamental metrics
# ---------------------------------------------------------------------------
def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def _pct(new, old):
    if new is None or old is None or not old > 0:
        return None
    return (new / old - 1) * 100


def _near(points: dict[str, dict], target: dt.date, tol: int = 20):
    best = None
    for ds, v in points.items():
        gap = abs((_d(ds) - target).days)
        if gap <= tol and (best is None or gap < best[0]):
            best = (gap, v)
    return best[1] if best else None


def quarter_growth(rec: dict, today: dt.date) -> dict:
    """Latest quarter's profit vs a year ago and vs the previous quarter."""
    q = {d: v for d, v in (rec.get("q") or {}).items() if v.get("ni") is not None}
    if not q:
        return {}
    latest_s = max(q)
    latest_d = _d(latest_s)
    mrq = _d(rec["mrq"]) if rec.get("mrq") else None
    eqg, revg = rec.get("eqg"), rec.get("revg")
    out: dict = {}

    if mrq and 80 <= (mrq - latest_d).days <= 100:
        # Yahoo's headline stats already cover a quarter its statements do not have yet.
        # Rebuild that quarter's profit from the year-ago quarter and the published growth,
        # or from trailing-twelve-month profit minus the three quarters we do have.
        yago = _near(q, mrq - dt.timedelta(days=365))
        last3 = sorted(q)[-3:]
        via_growth = via_ttm = None
        if eqg is not None and yago and yago["ni"] > 0:
            via_growth = yago["ni"] * (1 + eqg)
        if (rec.get("ttm_ks") is not None and len(last3) == 3
                and all(80 <= (_d(b) - _d(a)).days <= 100 for a, b in zip(last3, last3[1:]))):
            via_ttm = rec["ttm_ks"] - sum(q[d]["ni"] for d in last3)
        cur_ni = via_growth if via_growth is not None else via_ttm
        disputed = (via_growth is not None and via_ttm is not None
                    and abs(via_growth - via_ttm) > 0.25 * max(abs(via_growth), abs(via_ttm)))
        if disputed:
            cur_ni = min(via_growth, via_ttm)
        if cur_ni is not None:
            out = {"quarter": mrq.isoformat(), "q_ni": cur_ni / 1e7,
                   "yoy": _pct(cur_ni, yago["ni"]) if (yago and cur_ni > 0) else None,
                   "yoy_src": "disputed" if disputed else "yahoo",
                   "rev_yoy": revg * 100 if revg is not None else None,
                   "qoq": _pct(cur_ni, q[latest_s]["ni"]) if cur_ni > 0 else None,
                   "turnaround": bool(yago and yago["ni"] <= 0 < cur_ni)}
            if disputed:
                out["gflag"] = "Yahoo's figures for the newest quarter do not reconcile; the lower profit is used"

    if not out:
        cur = q[latest_s]
        prev = _near(q, latest_d - dt.timedelta(days=91))
        yago = _near(q, latest_d - dt.timedelta(days=365))
        reported = _pct(cur["ni"], yago["ni"]) if yago and cur["ni"] > 0 else None
        same_quarter = mrq is not None and abs((mrq - latest_d).days) <= 20
        yahoo = eqg * 100 if (same_quarter and eqg is not None and cur["ni"] > 0) else None
        out = {"quarter": latest_s, "q_ni": cur["ni"] / 1e7, "yoy": reported, "yoy_src": "reported"}
        if reported is not None and yahoo is not None:
            gap = abs(reported - yahoo)
            if gap > 15 and gap > 0.2 * max(abs(reported), abs(yahoo)):
                # Two Yahoo figures for the same quarter disagree: take the lower and say so.
                out["yoy"], out["yoy_src"] = min(reported, yahoo), "disputed"
                out["gflag"] = (f"Yahoo gives two different profit-growth figures for this quarter "
                                f"({reported:+.0f}% and {yahoo:+.0f}%); the lower is shown")
        elif reported is None and yahoo is not None and yago is None:
            out["yoy"], out["yoy_src"] = yahoo, "yahoo"  # year-ago quarter missing from statements
        out["rev_yoy"] = _pct(cur.get("rev"), yago.get("rev")) if yago else None
        if out["rev_yoy"] is None and yago is None and same_quarter and revg is not None:
            out["rev_yoy"] = revg * 100
        out["qoq"] = _pct(cur["ni"], prev["ni"]) if prev and cur["ni"] > 0 else None
        out["turnaround"] = bool(yago and yago["ni"] <= 0 < cur["ni"])

    quarter = _d(out["quarter"])
    if (today - quarter).days > 200:
        return {}  # last result on Yahoo is too old to call "latest"
    newest = last_quarter_end(today)
    if quarter < newest and (today - newest).days > 50 and "gflag" not in out:
        out["gflag"] = f"result is for the quarter ended {quarter:%b %Y}; Yahoo does not have a newer one yet"
    return out


def ttm_points(rec: dict) -> list[tuple[dt.date, float]]:
    """Trailing-twelve-month net profit at every date we can establish it."""
    pts: dict[str, float] = {d: v["ni"] for d, v in (rec.get("a") or {}).items() if v.get("ni") is not None}
    q = sorted((d, v["ni"]) for d, v in (rec.get("q") or {}).items() if v.get("ni") is not None)
    for i in range(3, len(q)):
        four = q[i - 3:i + 1]
        gaps = [(_d(four[k + 1][0]) - _d(four[k][0])).days for k in range(3)]
        if all(80 <= g <= 100 for g in gaps):
            pts[four[-1][0]] = sum(x[1] for x in four)
    if rec.get("ttm"):
        pts[rec["ttm"]["date"]] = rec["ttm"]["ni"]
    if rec.get("mrq") and rec.get("ttm_ks") is not None and (not pts or rec["mrq"] > max(pts)):
        pts[rec["mrq"]] = rec["ttm_ks"]  # headline stats are a quarter ahead of the statements
    return sorted((_d(d), v) for d, v in pts.items())


def ttm_at(pts: list[tuple[dt.date, float]], when: dt.date):
    """Straight-line estimate of trailing profit on a date between known points."""
    if not pts:
        return None
    if when <= pts[0][0]:
        return pts[0][1] if (pts[0][0] - when).days <= 200 else None
    if when >= pts[-1][0]:
        return pts[-1][1]
    for (d0, v0), (d1, v1) in zip(pts, pts[1:]):
        if d0 <= when <= d1:
            if v0 <= 0 or v1 <= 0:
                return None  # a loss on either side makes the in-between figure meaningless
            return v0 + (v1 - v0) * (when - d0).days / max((d1 - d0).days, 1)
    return None


def valuation(rec: dict, quote: dict, px: dict, today: dt.date, growth: dict) -> dict:
    """P/E, 8-quarter growth, PEG, and how far the P/E has come down from the price peak."""
    out: dict = {}
    pts = ttm_points(rec)
    mcap = quote.get("mcap")
    if not pts or (today - pts[-1][0]).days > 280:
        return out  # newest profit figure is too old to value the company on
    now_date, now_ni = pts[-1]

    # If a single quarter supplies most of the year's profit, it is usually a one-off gain
    # (asset sale, settlement, write-back) and any P/E or growth rate built on it misleads.
    quarters = rec.get("q") or {}
    recent = [v["ni"] for d, v in quarters.items()
              if v.get("ni") is not None and 0 <= (now_date - _d(d)).days < 350]
    if growth.get("quarter") and growth["quarter"] not in quarters and _d(growth["quarter"]) <= now_date:
        recent.append(growth["q_ni"] * 1e7)
    out["oneoff"] = bool(now_ni > 0 and recent and max(recent) > 0.75 * now_ni)
    inr = quote.get("ccy") in (None, "INR")
    pe = quote.get("pe")
    if not (pe and pe > 0):
        pe = mcap / now_ni if (mcap and now_ni > 0 and inr) else None
    out["pe"] = pe

    base_date = now_date - dt.timedelta(days=730)
    base = ttm_at(pts, base_date)
    # A growth rate across a loss-making stretch is not a rate worth dividing a P/E by.
    profitable_throughout = all(v > 0 for d, v in pts if d >= base_date)
    if base and base > 0 and now_ni > 0 and profitable_throughout:
        out["g2y"] = ((now_ni / base) ** 0.5 - 1) * 100
        if pe and out["g2y"] > 0:
            out["peg"] = pe / out["g2y"]

    # P/E at the price peak. Profit ratios are used so the result does not depend on
    # share count or currency: PE_now / PE_then = (price_now/price_then) / (profit_now/profit_then).
    then_ni = ttm_at(pts, _d(px["peak_date"]))
    if then_ni and then_ni > 0 and now_ni > 0 and pe:
        price_ratio = px["price"] / px["peak"]
        profit_ratio = now_ni / then_ni
        out["pe_then"] = pe / (price_ratio / profit_ratio)
        out["pe_chg"] = (price_ratio / profit_ratio - 1) * 100
        out["profit_chg"] = (profit_ratio - 1) * 100
    return out


# ---------------------------------------------------------------------------
# Assemble
# ---------------------------------------------------------------------------
def index_moves(c: pd.Series) -> dict:
    """Change in an index over 1 week, 1 month and 3 months of sessions."""
    last = float(c.iloc[-1])

    def ret(n: int):
        if len(c) <= n or pd.isna(c.iloc[-1 - n]) or not c.iloc[-1 - n] > 0:
            return None
        return (last / float(c.iloc[-1 - n]) - 1) * 100

    return {"r1w": ret(5), "r1m": ret(21), "r3m": ret(63)}


def nse_sector_table(idx_close: pd.DataFrame, idx_pe: dict, members: dict[str, list[str]],
                     stocks: dict[str, dict]) -> list[dict]:
    """One row per NSE sector or theme index, from NSE's official index closes."""
    rows = []
    for name in idx_close.columns:
        if NOT_A_SECTOR.search(name):
            continue
        c = idx_close[name]
        if len(c) < 6 or pd.isna(c.iloc[-1]):
            continue
        inside = [stocks[s] for s in members.get(name, []) if s in stocks]
        with_1m = [m for m in inside if m.get("r1m") is not None]
        leaders = sorted(with_1m, key=lambda m: -m["r1m"])[:3]
        row = {"name": name, **index_moves(c),
               "off_high": (float(c.iloc[-1]) / float(c.iloc[-252:].max()) - 1) * 100,
               "pe": idx_pe.get(name),
               "n": len(members[name]) if name in members else None,
               "up": 100 * sum(m["r1m"] > 0 for m in with_1m) / len(with_1m) if with_1m else None,
               "leaders": ", ".join(f"{m['sym']} {m['r1m']:+.0f}%" for m in leaders)}
        row["hot"] = bool((row["r1w"] or 0) >= RULES["sector_move_pct"]
                          or (row["r1m"] or 0) >= RULES["sector_move_pct"])
        rows.append(row)
    rows.sort(key=lambda s: -(s["r1m"] if s["r1m"] is not None else -999))
    return rows


def build(uni: pd.DataFrame, close: pd.DataFrame, volume: pd.DataFrame, funda: dict, quotes: dict,
          today: dt.date, idx_close: pd.DataFrame, idx_pe: dict, members: dict[str, list[str]],
          lots: list[dict]) -> dict:
    R = RULES
    px = price_metrics(close, volume, R["dip_lookback_years"])
    names = dict(zip(uni["symbol"], uni["name"]))
    broad = dict(zip(uni["symbol"], uni["nse_industry"]))

    stocks: dict[str, dict] = {}
    for sym, p in px.items():
        if p["turnover"] < R["min_turnover_cr"]:
            continue
        rec = funda.get(sym) or {}
        quote = quotes.get(sym) or {}
        row = {"sym": sym, "name": quote.get("name") or names.get(sym) or sym,
               "industry": rec.get("industry") or (broad.get(sym) if isinstance(broad.get(sym), str) else None),
               "mcap": quote["mcap"] / 1e7 if quote.get("mcap") else None}
        row.update(p)
        growth = quarter_growth(rec, today)
        row.update(growth)
        row.update(valuation(rec, quote, p, today, growth))
        flags = []
        if row.get("oneoff"):
            flags.append("one quarter is over 75% of the year's profit: probably a one-off gain, "
                         "so P/E and growth are distorted")
        if p["worst_day"] < -30:
            flags.append("one-day drop over 30% since the high: check for a split, bonus or demerger")
        if p["best_day_3m"] > 30:
            flags.append("one-day jump over 30% in the last 3 months: check the data")
        if row.get("gflag"):
            flags.append(row.pop("gflag"))
        row["flag"] = "; ".join(flags)
        stocks[sym] = row

    # 1a. NSE's own sector and theme indices
    nse_sectors = nse_sector_table(idx_close, idx_pe, members, stocks)
    hot_idx = {s["name"] for s in nse_sectors if s["hot"]}
    # The whole market's move, shown next to the sector list so a sector's rise can be
    # read against it. It is context only and does not change which sectors qualify.
    market = None
    if "Nifty 500" in idx_close.columns and pd.notna(idx_close["Nifty 500"].iloc[-1]):
        market = {"name": "Nifty 500", **index_moves(idx_close["Nifty 500"])}
    member_of: dict[str, list[str]] = {}
    for name, syms in members.items():
        for s in syms:
            member_of.setdefault(s, []).append(name)

    # 1b. Finer industry groups (Yahoo's industry label), which reach stocks no index holds
    daily = close.iloc[-253:].pct_change().clip(-0.25, 0.25)
    groups: dict[str, list[dict]] = {}
    for row in stocks.values():
        if row["industry"]:
            groups.setdefault(row["industry"], []).append(row)
    sectors = []
    for ind, members in groups.items():
        if len(members) < R["sector_min_stocks"]:
            continue

        def med(key):
            vals = [m[key] for m in members if m.get(key) is not None]
            return float(pd.Series(vals).median()) if vals else None

        with_1m = [m for m in members if m.get("r1m") is not None]
        index = (1 + daily[[m["sym"] for m in members]].mean(axis=1).fillna(0)).cumprod()
        leaders = sorted(with_1m, key=lambda m: -m["r1m"])[:3]
        s = {"industry": ind, "n": len(members), "r1w": med("r1w"), "r1m": med("r1m"), "r3m": med("r3m"),
             "up": 100 * sum(m["r1m"] > 0 for m in with_1m) / len(with_1m) if with_1m else None,
             "off_high": float(index.iloc[-1] / index.max() - 1) * 100,
             "leaders": ", ".join(f"{m['sym']} {m['r1m']:+.0f}%" for m in leaders)}
        s["hot"] = bool((s["r1w"] or 0) >= R["sector_move_pct"] or (s["r1m"] or 0) >= R["sector_move_pct"])
        sectors.append(s)
    sectors.sort(key=lambda s: -(s["r1m"] if s["r1m"] is not None else -999))
    hot = {s["industry"] for s in sectors if s["hot"]}

    # 2-5. Stock signals. Rows that meet a rule only because of bad or distorted data are
    # left off the list and recorded here, so nothing disappears silently.
    left_out = {"growth_momentum": [], "growth_oneoff": [], "dips_oneoff": [], "dips_split": []}
    for row in stocks.values():
        tags = []
        windows = [w for w, key, rule in (("1m", "r1m", "mover_1m_pct"), ("3m", "r3m", "mover_3m_pct"))
                   if (row.get(key) or 0) >= R[rule]]
        row["mover"] = "+".join(windows) or None  # "1m", "3m" or "1m+3m"
        if windows:
            tags.append("Mover")
        # Cheap growth: big profit growth AND a low PEG, both at once.
        if (row.get("yoy") or 0) >= R["yoy_profit_pct"] and row.get("peg") is not None and row["peg"] <= R["peg_max"]:
            if windows:
                left_out["growth_momentum"].append(row["sym"])  # already on the Up big list
            elif row.get("oneoff"):
                left_out["growth_oneoff"].append(row["sym"])
            else:
                tags.append("Growth+" if (row.get("qoq") or 0) >= R["qoq_profit_pct"] else "Growth")
        if row["dd"] <= -R["dip_price_pct"] and row.get("pe_chg") is not None and row["pe_chg"] <= -R["dip_pe_pct"]:
            if row["worst_day"] < -30:
                left_out["dips_split"].append(row["sym"])
            elif row.get("oneoff"):
                left_out["dips_oneoff"].append(row["sym"])
            else:
                tags.append("Dip")
        row["tags"] = tags
        row["hot_in"] = ([n for n in member_of.get(row["sym"], []) if n in hot_idx]
                         + ([row["industry"]] if row["industry"] in hot else []))
        row["hot_sector"] = bool(row["hot_in"])

    def pick(tag_prefix, key, reverse=True):
        rows = [r for r in stocks.values() if any(t.startswith(tag_prefix) for t in r["tags"])]
        return sorted(rows, key=lambda r: (r.get(key) is None, -(r.get(key) or 0) if reverse else (r.get(key) or 0)))

    # Mock portfolio: names and current signal tags for whatever is held
    meta = {s: {"name": r["name"], "industry": r["industry"], "tags": r["tags"], "flag": r["flag"]}
            for s, r in stocks.items()}
    for s in close.columns:
        meta.setdefault(s, {"name": (quotes.get(s) or {}).get("name") or names.get(s) or s})

    with_results = sum(1 for r in stocks.values() if r.get("quarter"))
    return {
        "portfolio": portfolio.compute(lots, close, idx_close, meta),
        "asof": close.index[-1].date().isoformat(),
        "generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "rules": R,
        "coverage": {"listed": len(uni), "priced": len(px), "scanned": len(stocks),
                     "with_results": with_results,
                     "with_pe": sum(1 for r in stocks.values() if r.get("pe")),
                     "with_industry": sum(1 for r in stocks.values() if r["industry"])},
        "left_out": {k: sorted(v) for k, v in left_out.items()},
        "idx_asof": idx_close.index[-1].date().isoformat() if len(idx_close) else None,
        "market": market,
        "nse_sectors": nse_sectors,
        "sectors": sectors,
        "movers": pick("Mover", "r1m"),
        "growth": pick("Growth", "yoy"),
        "dips": pick("Dip", "dd", reverse=False),
        "multi": sorted([r for r in stocks.values() if len(r["tags"]) >= 2],
                        key=lambda r: (-len(r["tags"]), -(r.get("r1m") or 0))),
        # Every scanned stock in brief, so the page's watchlist can show any of them.
        "all": [{k: r.get(k) for k in WATCH_FIELDS} for r in sorted(stocks.values(), key=lambda r: r["sym"])],
    }


WATCH_FIELDS = ["sym", "name", "industry", "mcap", "price", "r1w", "r1m", "r3m", "off52", "yoy", "pe",
                "tags", "flag", "hot_sector", "hot_in"]


def write_price_files(close: pd.DataFrame, idx_close: pd.DataFrame) -> None:
    """Closing prices, one small file per stock, for the public page.

    That page keeps the mock portfolio in the reader's own browser and values it there,
    so it needs prices it can fetch. The files cover the days the benchmark indices cover.
    """
    idx = idx_close.reindex(close.index).ffill(limit=3) if len(idx_close) else pd.DataFrame(index=close.index)
    names = [b for b in portfolio.BENCHMARKS if b in idx.columns]
    firsts = [f for f in (idx[b].first_valid_index() for b in names) if f is not None]
    start = int(close.index.get_loc(max(firsts))) if firsts else max(len(close) - 253, 0)
    window = close.iloc[start:]

    def values(series):
        return [None if v != v else round(float(v), 2) for v in series.to_numpy(dtype=float)]

    folder = OUT / "px"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    (folder / "_days.json").write_text(json.dumps(
        {"days": [d.date().isoformat() for d in window.index],
         "bench": {b: values(idx[b].iloc[start:]) for b in names}}, separators=(",", ":")))
    for sym in window.columns:
        vals = values(window[sym])
        if any(v is not None for v in vals):
            (folder / f"{sym}.json").write_text(json.dumps(vals, separators=(",", ":")))


def _clean(obj):
    """Make the result JSON-safe (no NaN, rounded floats)."""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, float):
        return None if obj != obj or obj in (float("inf"), float("-inf")) else round(obj, 2)
    if hasattr(obj, "item"):
        return _clean(obj.item())
    return obj


CSV_COLUMNS = {
    "nse_sectors": ["name", "r1w", "r1m", "r3m", "off_high", "pe", "n", "up", "hot", "leaders"],
    "sectors": ["industry", "n", "r1w", "r1m", "r3m", "up", "off_high", "hot", "leaders"],
    "movers": ["sym", "name", "industry", "mcap", "price", "r1w", "r1m", "r3m", "mover", "off52", "turnover",
               "tags", "flag"],
    "growth": ["sym", "name", "industry", "mcap", "quarter", "q_ni", "yoy", "qoq", "rev_yoy", "pe", "g2y", "peg",
               "yoy_src", "tags"],
    "dips": ["sym", "name", "industry", "mcap", "price", "peak", "peak_date", "dd", "pe_then", "pe", "pe_chg",
             "profit_chg", "tags", "flag"],
    "multi": ["sym", "name", "industry", "mcap", "tags", "hot_sector", "r1m", "yoy", "qoq", "peg", "dd", "pe_chg"],
}


def write_outputs(result: dict) -> Path:
    OUT.mkdir(exist_ok=True)
    data = _clean(result)
    (OUT / "signals.json").write_text(json.dumps(data, indent=1))
    for key, cols in CSV_COLUMNS.items():
        rows = [{c: (" ".join(r[c]) if isinstance(r.get(c), list) else r.get(c)) for c in cols} for r in data[key]]
        pd.DataFrame(rows, columns=cols).to_csv(OUT / f"{key}.csv", index=False)
    template = (ROOT / "report_template.html").read_text()
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    report = OUT / "report.html"
    report.write_text(template.replace("/*__DATA__*/null", payload))
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Scan NSE stocks for sector, momentum, growth, value and dip signals.")
    ap.add_argument("--universe", choices=["all", "total-market"], default="all",
                    help="all NSE mainboard stocks (default) or the Nifty Total Market 750")
    ap.add_argument("--limit", type=int, help="only the first N symbols (for a quick trial)")
    ap.add_argument("--offline", action="store_true", help="use cached data only; no network")
    ap.add_argument("--fresh", action="store_true",
                    help="download prices again even if they were downloaded in the last few hours")
    ap.add_argument("--public", action="store_true",
                    help="build the copy for the web in signals/public: no mock portfolio is built in, "
                         "the page keeps one in the reader's own browser")
    args = ap.parse_args()
    if args.public:
        global OUT
        OUT = ROOT / "public"  # the laptop's own report in out/ is left alone

    CACHE.mkdir(exist_ok=True)
    # One scan at a time: a run by hand and the automatic one must not write the same files together.
    lock = open(CACHE / "scan.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Another scan is already running (possibly the automatic one). Try again when it has finished.")
        return BUSY
    today = dt.date.today()
    uni = load_universe(args.universe, args.offline)
    if args.limit:
        uni = uni.head(args.limit)
    symbols = list(uni["symbol"])
    log(f"universe: {len(symbols)} stocks")

    close, volume = load_prices(symbols, RULES["dip_lookback_years"], args.offline, args.fresh)
    close, volume = trim_partial_session(close, volume)
    log(f"prices for {close.shape[1]} stocks through {close.index[-1].date()}")

    priced = list(close.columns)
    funda = load_fundamentals(priced, today, args.offline)
    quotes = load_quotes(priced, args.offline)

    # A year of index history, or back to the mock portfolio's first purchase if that is earlier.
    lots = [] if args.public else portfolio.load_lots()
    start = len(close) - 253
    for lot in lots:
        try:
            start = min(start, int(close.index.searchsorted(pd.Timestamp(lot["buy_date"]))) - 1)
        except ValueError:
            pass  # unreadable date; the portfolio report says so
    idx_close, idx_pe = load_index_history(list(close.index[max(start, 0):]), args.offline)
    members = load_index_members(args.offline)
    if len(idx_close):
        log(f"NSE index closes through {idx_close.index[-1].date()}; member lists for {len(members)} sector indices")
    else:
        log("warning: no NSE index data, so the NSE sector list will be empty")

    result = build(uni, close, volume, funda, quotes, today, idx_close, idx_pe, members, lots)
    if args.public:
        result["public"] = True
    report = write_outputs(result)
    if args.public:
        write_price_files(close, idx_close)
        shutil.copyfile(report, OUT / "index.html")

    c = result["coverage"]
    log(f"scanned {c['scanned']} liquid stocks; {c['with_results']} have a recent quarterly result on Yahoo")
    hot = [s for s in result["sectors"] if s["hot"]]
    hot_nse = [s for s in result["nse_sectors"] if s["hot"]]
    log(f"NSE sectors moving: {len(hot_nse)} of {len(result['nse_sectors'])} | industries moving: {len(hot)} "
        f"| movers: {len(result['movers'])} "
        f"| cheap growth: {len(result['growth'])} | deep dips: {len(result['dips'])} "
        f"| on 2+ lists: {len(result['multi'])}")
    log(f"report: {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
