"""Mock portfolio: paper holdings tracked against NSE benchmarks.

Nothing here talks to a broker or places an order. Holdings live in portfolio.csv,
one row per purchase, and are valued at closing prices from the scan's price data.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
FILE = ROOT / "portfolio.csv"
FIELDS = ["id", "symbol", "buy_date", "amount", "sell_date", "note"]
# The indices the portfolio is measured against, by the names NSE's daily index file uses.
# The first one is the main yardstick. Add or swap names here (for example "Nifty 50").
BENCHMARKS = ["Nifty 500", "Nifty Midcap 150", "Nifty Smallcap 250"]


# ---------------------------------------------------------------------------
# The holdings file
# ---------------------------------------------------------------------------
def load_lots(path: Path = FILE) -> list[dict]:
    """One dict per purchase. Rows typed in by hand may leave `id` blank; one is assigned."""
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as f:
        rows = [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f)]
    lots = [{k: r.get(k, "") for k in FIELDS} for r in rows if r.get("symbol")]
    next_id = max((int(lot["id"]) for lot in lots if lot["id"].isdigit()), default=0) + 1
    seen: set[str] = set()
    for lot in lots:
        if not lot["id"].isdigit() or lot["id"] in seen:
            lot["id"], next_id = str(next_id), next_id + 1
        seen.add(lot["id"])
        lot["symbol"] = lot["symbol"].upper()
    return lots


def save_lots(lots: list[dict], path: Path = FILE) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(lots)
    os.replace(tmp, path)


def _first_session(px: pd.Series, day: dt.date):
    """Position of the first session on or after `day` on which the stock has a price."""
    pos = int(px.index.searchsorted(pd.Timestamp(day)))
    vals = px.values
    while pos < len(vals) and np.isnan(vals[pos]):
        pos += 1
    return pos if pos < len(vals) else None


def _find(lots: list[dict], lot_id) -> dict:
    for lot in lots:
        if lot["id"] == str(lot_id):
            return lot
    raise ValueError("That holding is no longer in the portfolio. Reload the page.")


def add_lot(lots: list[dict], close: pd.DataFrame, symbol: str, amount: float, day: dt.date, note: str = "") -> dict:
    """Book a paper purchase at the closing price of `day` (or the next session if `day` had none)."""
    symbol = symbol.strip().upper()
    if symbol not in close.columns:
        raise ValueError(f"{symbol or 'That'} is not in the price data. Use the NSE symbol of a mainboard stock.")
    if not (isinstance(amount, (int, float)) and math.isfinite(amount) and 0 < amount <= 1e12):
        raise ValueError("The amount must be a number above zero.")
    px = close[symbol]
    first, last = px.first_valid_index(), px.last_valid_index()
    if first is None:
        raise ValueError(f"There are no prices for {symbol}.")
    if pd.Timestamp(day) < first:
        raise ValueError(f"Prices for {symbol} start on {first.date()}. Pick that date or later.")
    pos = _first_session(px, day)
    if pos is None:
        raise ValueError(f"There is no closing price for {symbol} on or after {day} yet. The latest is {last.date()}.")
    lot = {"id": str(max((int(x["id"]) for x in lots), default=0) + 1), "symbol": symbol,
           "buy_date": px.index[pos].date().isoformat(), "amount": f"{amount:.2f}", "sell_date": "",
           "note": note.strip()[:200]}
    lots.append(lot)
    return lot


def sell_lot(lots: list[dict], close: pd.DataFrame, lot_id, day: dt.date) -> dict:
    """Book a paper sale of one purchase at the closing price of `day`."""
    lot = _find(lots, lot_id)
    if lot["sell_date"]:
        raise ValueError(f"{lot['symbol']} bought on {lot['buy_date']} is already marked as sold.")
    if lot["symbol"] not in close.columns:
        raise ValueError(f"{lot['symbol']} is not in the price data.")
    if day < dt.date.fromisoformat(lot["buy_date"]):
        raise ValueError("The sell date is before the buy date.")
    px = close[lot["symbol"]]
    pos = _first_session(px, day)
    if pos is None:
        raise ValueError(f"There is no closing price for {lot['symbol']} on or after {day} yet.")
    lot["sell_date"] = px.index[pos].date().isoformat()
    return lot


def remove_lot(lots: list[dict], lot_id) -> dict:
    """Delete a purchase outright, as if it was never made."""
    lot = _find(lots, lot_id)
    lots.remove(lot)
    return lot


# ---------------------------------------------------------------------------
# Performance
# ---------------------------------------------------------------------------
def compute(lots: list[dict], close: pd.DataFrame, idx_close: pd.DataFrame, meta: dict | None = None) -> dict:
    """Value every purchase and compare it with the benchmarks.

    Two comparisons are made, because money goes in on different days:
    - "Same money, same days": each purchase is matched by an equal amount put into the
      index on the same day and taken out on the same day. That gives the gain figures.
    - "Growth of 100": the portfolio's day-to-day return on whatever it held, chained
      together (a time-weighted return), next to each index. That gives the chart.
    """
    meta = meta or {}
    sessions = close.index
    n = len(sessions)
    idx = idx_close.reindex(sessions).ffill(limit=3) if len(idx_close) else pd.DataFrame(index=sessions)
    bench_names = [b for b in BENCHMARKS if b in idx.columns]
    bvals = {b: idx[b].to_numpy(dtype=float) for b in bench_names}

    gain_now = np.zeros(n)   # value today of everything held since yesterday
    held_before = np.zeros(n)  # value yesterday of the same holdings
    holdings, closed, problems, starts = [], [], [], []
    for lot in lots:
        sym = lot["symbol"]
        try:
            amount = float(lot["amount"])
            buy = dt.date.fromisoformat(lot["buy_date"])
            sell = dt.date.fromisoformat(lot["sell_date"]) if lot["sell_date"] else None
        except ValueError:
            problems.append(f"{sym}: the amount or a date could not be read, so the row is not counted.")
            continue
        if sym not in close.columns:
            problems.append(f"{sym}: not in the price data, so the row is not counted.")
            continue
        raw = close[sym]
        first = raw.first_valid_index()
        if not (math.isfinite(amount) and amount > 0) or first is None:
            problems.append(f"{sym}: the amount must be above zero and the stock must have prices.")
            continue
        if pd.Timestamp(buy) < first:
            problems.append(f"{sym}: bought on {buy}, before its prices start ({first.date()}), so it is not counted.")
            continue
        p0 = _first_session(raw, buy)
        if p0 is None:
            problems.append(f"{sym}: no closing price on or after {buy} yet, so it is not counted.")
            continue
        if sell and sell < buy:
            problems.append(f"{sym}: the sell date is before the buy date, so the row is not counted.")
            continue
        px = raw.ffill().to_numpy(dtype=float)  # carry the last price across days it did not trade
        p1, sold = n - 1, False
        if sell:
            ps = _first_session(raw, sell)
            if ps is not None:
                p1, sold = ps, True
        value = amount / px[p0] * px[p0:p1 + 1]
        if p1 > p0:
            gain_now[p0 + 1:p1 + 1] += value[1:]
            held_before[p0 + 1:p1 + 1] += value[:-1]
        starts.append(p0)

        m = meta.get(sym) or {}
        row = {"id": lot["id"], "sym": sym, "name": m.get("name") or sym, "industry": m.get("industry"),
               "buy_date": sessions[p0].date().isoformat(), "amount": amount,
               "buy_price": float(px[p0]), "price": float(px[p1]), "value": float(value[-1]),
               "gain": float(value[-1]) - amount, "ret": (float(value[-1]) / amount - 1) * 100,
               "days": int((sessions[p1] - sessions[p0]).days), "note": lot["note"], "bench": {}}
        for b in bench_names:
            b0, b1 = bvals[b][p0], bvals[b][p1]
            row["bench"][b] = (b1 / b0 - 1) * 100 if (b0 == b0 and b1 == b1 and b0 > 0) else None
        if sold:
            row["sell_date"] = sessions[p1].date().isoformat()
            closed.append(row)
        else:
            row["from_high"] = (px[p1] / float(np.max(px[p0:p1 + 1])) - 1) * 100
            row["tags"] = m.get("tags") or []
            row["flag"] = m.get("flag") or ""
            holdings.append(row)

    rows = holdings + closed
    invested = sum(r["amount"] for r in rows)
    open_cost = sum(r["amount"] for r in holdings)
    open_value = sum(r["value"] for r in holdings)
    closed_cost = sum(r["amount"] for r in closed)
    proceeds = sum(r["value"] for r in closed)
    gain = open_value + proceeds - invested
    summary = {"invested": invested, "open_cost": open_cost, "value": open_value,
               "unrealised": open_value - open_cost, "realised": proceeds - closed_cost,
               "gain": gain, "ret": gain / invested * 100 if invested else None,
               "n_open": len(holdings), "n_closed": len(closed)}

    bench = []
    for b in bench_names:
        covered = bool(rows) and all(r["bench"][b] is not None for r in rows)
        if covered:
            b_gain = sum(r["amount"] * r["bench"][b] / 100 for r in rows)
            b_ret = b_gain / invested * 100
            bench.append({"name": b, "gain": b_gain, "ret": b_ret, "diff": summary["ret"] - b_ret})
        else:
            bench.append({"name": b, "gain": None, "ret": None, "diff": None})

    series = None
    if starts:
        t0 = min(starts)
        step = np.divide(gain_now, held_before, out=np.ones(n), where=held_before > 0)
        lines = {"Portfolio": [100.0] + (100 * np.cumprod(step[t0 + 1:])).tolist()}
        for b in bench_names:
            base = bvals[b][t0]
            lines[b] = ([float(x) / base * 100 if x == x else None for x in bvals[b][t0:]]
                        if (base == base and base > 0) else None)
        series = {"dates": [d.date().isoformat() for d in sessions[t0:]], "lines": lines}
        if any(lines[b] is None for b in bench_names):
            problems.append(f"NSE index history does not reach back to {sessions[t0].date()} yet. "
                            "Run signals/run.sh once and it will be fetched.")

    known = [idx[b].first_valid_index() for b in bench_names]
    bench_from = max(k for k in known if k is not None).date().isoformat() if any(k is not None for k in known) else None
    return {"asof": sessions[-1].date().isoformat(), "benchmarks": bench_names, "bench_from": bench_from,
            "summary": summary, "bench": bench,
            "holdings": sorted(holdings, key=lambda r: (r["buy_date"], int(r["id"])), reverse=True),
            "closed": sorted(closed, key=lambda r: (r["sell_date"], int(r["id"])), reverse=True),
            "series": series, "problems": problems}


def meta_from_outputs(out_dir: Path, cache_dir: Path) -> dict:
    """Names and current signal tags for stocks, read from the last scan's files."""
    meta: dict[str, dict] = {}
    try:
        for sym, q in json.loads((cache_dir / "quotes.json").read_text()).items():
            if q.get("name"):
                meta[sym] = {"name": q["name"]}
    except (OSError, ValueError):
        pass
    try:
        data = json.loads((out_dir / "signals.json").read_text())
        for key in ("movers", "growth", "dips", "multi"):
            for r in data.get(key, []):
                meta[r["sym"]] = {"name": r.get("name"), "industry": r.get("industry"),
                                  "tags": r.get("tags") or [], "flag": r.get("flag") or ""}
    except (OSError, ValueError):
        pass
    return meta
