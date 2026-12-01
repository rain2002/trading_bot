"""
US ETF Panel Builder & Data Gate (us_etf_panel_v1)
==================================================
Downloads dividend-adjusted daily Open and Close for SPY, QQQ, TLT, GLD, SHY
strictly from 2005-01-01 to 2022-12-31 (never reading >= 2023-01-01).
Missing dates stay NaN (never filled or carried forward).
Saves us_etf_panel_v1.parquet, .sha256, and _audit.json (zero backtests).
"""

import os
import sys
import json
import hashlib
from datetime import datetime, timezone

import pandas as pd
import yfinance as yf

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DATA_DIR = os.path.join(PROJECT_ROOT, "trading_system", "data")

TICKERS = ["SPY", "QQQ", "TLT", "GLD", "SHY"]
START_DATE = "2005-01-01"
END_DATE = "2023-01-01"  # yf.download end is exclusive -> last bar <= 2022-12-30

OUT_PARQUET = os.path.join(DATA_DIR, "us_etf_panel_v1.parquet")
OUT_SHA = os.path.join(DATA_DIR, "us_etf_panel_v1.sha256")
OUT_AUDIT = os.path.join(DATA_DIR, "us_etf_panel_v1_audit.json")


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    print("=" * 80)
    print("BUILDING US ETF PANEL V1 (DATA GATE ONLY — ZERO BACKTESTS)")
    print("=" * 80)

    cols = {}
    per_ticker_audit = {}

    for sym in TICKERS:
        tk = yf.Ticker(sym)
        hist_adj = tk.history(start=START_DATE, end=END_DATE, auto_adjust=True)
        hist_raw = tk.history(start=START_DATE, end=END_DATE, auto_adjust=False)

        hist_adj.index = pd.to_datetime(hist_adj.index).tz_localize(None).normalize()
        hist_raw.index = pd.to_datetime(hist_raw.index).tz_localize(None).normalize()

        # Strictly enforce <= 2022-12-31
        hist_adj = hist_adj.loc[: "2022-12-31"]
        hist_raw = hist_raw.loc[: "2022-12-31"]

        cols[f"{sym}_open"] = hist_adj["Open"]
        cols[f"{sym}_close"] = hist_adj["Close"]

        div_count = int((hist_raw.get("Dividends", pd.Series(dtype=float)) > 0).sum())
        split_count = int((hist_raw.get("Stock Splits", pd.Series(dtype=float)) > 0).sum())
        per_ticker_audit[sym] = {
            "rows": int(len(hist_adj)),
            "start": str(hist_adj.index[0].date()),
            "end": str(hist_adj.index[-1].date()),
            "missing_close": int(hist_adj["Close"].isna().sum()),
            "missing_open": int(hist_adj["Open"].isna().sum()),
            "dividend_events_in_window": div_count,
            "split_events_in_window": split_count,
        }
        print(f"  {sym}: {len(hist_adj)} rows ({per_ticker_audit[sym]['start']} -> {per_ticker_audit[sym]['end']}), divs={div_count}, splits={split_count}")

    panel = pd.DataFrame(cols).sort_index()
    panel = panel.loc[: "2022-12-31"]
    panel.to_parquet(OUT_PARQUET)

    sha = sha256_file(OUT_PARQUET)
    with open(OUT_SHA, "w", encoding="utf-8") as f:
        f.write(f"{sha}  us_etf_panel_v1.parquet\n")

    audit = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "panel_version": "us_etf_panel_v1",
        "parquet_sha256": sha,
        "tickers": TICKERS,
        "date_range": {"start": str(panel.index[0].date()), "end": str(panel.index[-1].date()), "total_days": int(len(panel))},
        "total_nan_cells": int(panel.isna().sum().sum()),
        "per_ticker": per_ticker_audit,
    }
    with open(OUT_AUDIT, "w", encoding="utf-8") as f:
        json.dump(audit, f, indent=2)

    print(f"\nSaved {OUT_PARQUET} (SHA-256: {sha})")


if __name__ == "__main__":
    main()
