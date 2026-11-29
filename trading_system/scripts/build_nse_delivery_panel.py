"""
NSE Delivery Volume Panel Builder & Data Gate (nse_delivery_panel_v1)
=====================================================================
Downloads daily NSE MTO_DDMMYYYY.DAT archives across all 4,116 aligned
NSE_PANEL_V2 trading dates (2007-09-17 to 2024-07-05), joins EQ-series
delivery % onto the 3,232-equity panel, verifies >= 95% S2 universe-day
coverage, checks 2007 vs 2024 definition consistency, and writes SHA-256.
ZERO backtests are run here.
"""

import os
import sys
import json
import time
import hashlib
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from trading_system.app.data.corporate_actions import is_etf_ticker

DATA_DIR = os.path.join(PROJECT_ROOT, "trading_system", "data")
MTO_CACHE_DIR = os.path.join(DATA_DIR, "mto_cache")
PANEL_CLOSE_FILE = os.path.join(DATA_DIR, "causal_panel_close.parquet")
PANEL_TURNOVER_FILE = os.path.join(DATA_DIR, "causal_panel_turnover.parquet")
BENCHMARK_FILE = os.path.join(DATA_DIR, "historical_cache_nse", "INDEX_NSEI.parquet")

OUT_PARQUET = os.path.join(DATA_DIR, "nse_delivery_panel_v1.parquet")
OUT_SHA = os.path.join(DATA_DIR, "nse_delivery_panel_v1.sha256")
OUT_AUDIT = os.path.join(DATA_DIR, "nse_delivery_panel_v1_audit.json")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_mto_text(text: str) -> pd.DataFrame:
    rows = []
    for line in text.splitlines():
        if not line.startswith("20,"):
            continue
        parts = line.split(",")
        if len(parts) < 7:
            continue
        sym = parts[2].strip().upper()
        series = parts[3].strip().upper()
        if series not in ("EQ", "BE"):
            continue
        try:
            qty = float(parts[4])
            deliv = float(parts[5])
            pct = float(parts[6])
            rows.append((sym, series, qty, deliv, pct))
        except ValueError:
            continue
    if not rows:
        return pd.DataFrame(columns=["SYMBOL", "SERIES", "QTY", "DELIV_QTY", "DELIV_PCT"])
    df = pd.DataFrame(rows, columns=["SYMBOL", "SERIES", "QTY", "DELIV_QTY", "DELIV_PCT"])
    # Prefer EQ over BE if both appear for same symbol on same day
    df["prio"] = np.where(df["SERIES"] == "EQ", 0, 1)
    df = df.sort_values("prio").drop_duplicates(subset=["SYMBOL"], keep="first").drop(columns=["prio"])
    return df


def fetch_single_mto(dt: pd.Timestamp) -> Tuple[pd.Timestamp, Optional[pd.DataFrame], str]:
    os.makedirs(MTO_CACHE_DIR, exist_ok=True)
    dt_str = dt.strftime("%Y-%m-%d")
    cache_path = os.path.join(MTO_CACHE_DIR, f"MTO_{dt_str}.parquet")
    if os.path.exists(cache_path):
        try:
            return dt, pd.read_parquet(cache_path), "CACHED"
        except Exception:
            pass

    dmy = dt.strftime("%d%m%Y")
    urls = [
        f"https://nsearchives.nseindia.com/archives/equities/mto/MTO_{dmy}.DAT",
        f"https://archives.nseindia.com/archives/equities/mto/MTO_{dmy}.DAT",
    ]
    for url in urls:
        for attempt in range(3):
            try:
                time.sleep(0.04)
                r = requests.get(url, headers=HEADERS, timeout=12)
                if r.status_code == 200 and "Security Wise Delivery" in r.text:
                    df = parse_mto_text(r.text)
                    if not df.empty:
                        df.to_parquet(cache_path, index=False)
                        return dt, df, "OK"
                    break
                elif r.status_code == 404:
                    break
                elif r.status_code in (403, 429):
                    time.sleep(1.5 * (attempt + 1))
            except Exception:
                time.sleep(0.5 * (attempt + 1))

    # Fallback for >= 2020: sec_bhavdata_full_DDMMYYYY.csv
    if dt.year >= 2020:
        for host in ["https://nsearchives.nseindia.com", "https://archives.nseindia.com"]:
            url2 = f"{host}/products/content/sec_bhavdata_full_{dmy}.csv"
            try:
                r2 = requests.get(url2, headers=HEADERS, timeout=12)
                if r2.status_code == 200 and "DELIV_PER" in r2.text:
                    from io import StringIO
                    raw = pd.read_csv(StringIO(r2.text))
                    raw.columns = [c.strip() for c in raw.columns]
                    raw["SERIES"] = raw["SERIES"].astype(str).str.strip().str.upper()
                    raw = raw[raw["SERIES"].isin(["EQ", "BE"])].copy()
                    raw["SYMBOL"] = raw["SYMBOL"].astype(str).str.strip().str.upper()
                    raw["QTY"] = pd.to_numeric(raw["TTL_TRD_QNTY"], errors="coerce")
                    raw["DELIV_QTY"] = pd.to_numeric(raw["DELIV_QTY"], errors="coerce")
                    raw["DELIV_PCT"] = pd.to_numeric(raw["DELIV_PER"], errors="coerce")
                    df = raw[["SYMBOL", "SERIES", "QTY", "DELIV_QTY", "DELIV_PCT"]].dropna()
                    df["prio"] = np.where(df["SERIES"] == "EQ", 0, 1)
                    df = df.sort_values("prio").drop_duplicates(subset=["SYMBOL"], keep="first").drop(columns=["prio"])
                    if not df.empty:
                        df.to_parquet(cache_path, index=False)
                        return dt, df, "OK_FULL_CSV"
            except Exception:
                pass

    return dt, None, "MISSING"


def main():
    print("=" * 80)
    print("BUILDING NSE DELIVERY PANEL V1 (DATA GATE ONLY — ZERO BACKTESTS)")
    print("=" * 80)

    close_df = pd.read_parquet(PANEL_CLOSE_FILE)
    turnover_df = pd.read_parquet(PANEL_TURNOVER_FILE)
    valid_cols = [c for c in close_df.columns if not is_etf_ticker(c)]
    close_df = close_df[valid_cols]
    turnover_df = turnover_df[[c for c in valid_cols if c in turnover_df.columns]]

    bench_raw = pd.read_parquet(BENCHMARK_FILE)
    if hasattr(bench_raw.index, "tz") and bench_raw.index.tz is not None:
        bench_raw.index = bench_raw.index.tz_localize(None)
    bench_raw.index = pd.to_datetime(bench_raw.index.date)

    common_dates = close_df.index.intersection(bench_raw.index).sort_values()
    close_df = close_df.loc[common_dates]
    turnover_df = turnover_df.loc[common_dates]
    print(f"Target Panel: {len(common_dates)} dates x {len(valid_cols)} equities ({common_dates[0].date()} to {common_dates[-1].date()})")

    # Download MTO files in parallel
    t0 = time.time()
    deliv_mat = np.full((len(common_dates), len(valid_cols)), np.nan, dtype=np.float32)
    col_idx = {s: i for i, s in enumerate(valid_cols)}
    date_idx = {d: i for i, d in enumerate(common_dates)}

    missing_dates: List[str] = []
    year_stats: Dict[int, Dict[str, List[float]]] = {}
    def_check_max_err = 0.0

    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(fetch_single_mto, d): d for d in common_dates}
        done = 0
        for fut in as_completed(futs):
            dt, df_mto, status = fut.result()
            done += 1
            if df_mto is None or df_mto.empty:
                missing_dates.append(str(dt.date()))
            else:
                r_i = date_idx[dt]
                # Definition consistency check: DELIV_QTY / QTY * 100 vs DELIV_PCT
                valid_q = df_mto[df_mto["QTY"] > 0]
                if not valid_q.empty:
                    calc_pct = (valid_q["DELIV_QTY"] / valid_q["QTY"]) * 100.0
                    err = float((calc_pct - valid_q["DELIV_PCT"]).abs().max())
                    if err > def_check_max_err:
                        def_check_max_err = err

                yr = dt.year
                if yr in (2007, 2015, 2024):
                    year_stats.setdefault(yr, {"medians": [], "means": []})
                    year_stats[yr]["medians"].append(float(df_mto["DELIV_PCT"].median()))
                    year_stats[yr]["means"].append(float(df_mto["DELIV_PCT"].mean()))

                for sym, pct in zip(df_mto["SYMBOL"].values, df_mto["DELIV_PCT"].values):
                    c_i = col_idx.get(sym)
                    if c_i is not None:
                        deliv_mat[r_i, c_i] = np.float32(pct)

            if done % 500 == 0 or done == len(common_dates):
                print(f"  Processed {done}/{len(common_dates)} days ({time.time()-t0:.1f}s), missing={len(missing_dates)}", flush=True)

    deliv_df = pd.DataFrame(deliv_mat, index=common_dates, columns=valid_cols)
    deliv_df.to_parquet(OUT_PARQUET)
    panel_sha = sha256_file(OUT_PARQUET)
    with open(OUT_SHA, "w", encoding="utf-8") as f:
        f.write(f"{panel_sha}  nse_delivery_panel_v1.parquet\n")

    # Coverage Audit against S2-eligible universe-days
    med_turnover = turnover_df.rolling(60, min_periods=5).median()
    seasoning = (close_df.notna() & (close_df > 0.0)).cumsum()
    s2_eligible = (close_df >= 20.0) & (med_turnover >= 20_000_000.0) & (seasoning >= 252)

    total_panel_cells = int((close_df.notna() & (close_df > 0.0)).sum().sum())
    matched_panel_cells = int(((close_df.notna() & (close_df > 0.0)) & deliv_df.notna()).sum().sum())

    total_s2_cells = int(s2_eligible.sum().sum())
    matched_s2_cells = int((s2_eligible & deliv_df.notna()).sum().sum())
    s2_coverage_pct = round(matched_s2_cells / max(total_s2_cells, 1) * 100.0, 2)

    # Top missing symbols among S2-eligible cells
    unmatched_s2_by_sym = (s2_eligible & deliv_df.isna()).sum(axis=0)
    top_missing_syms = {k: int(v) for k, v in unmatched_s2_by_sym[unmatched_s2_by_sym > 0].sort_values(ascending=False).head(25).items()}

    def_summary = {
        str(yr): {
            "days": len(vals["medians"]),
            "avg_daily_median_deliv_pct": round(float(np.mean(vals["medians"])), 2),
            "avg_daily_mean_deliv_pct": round(float(np.mean(vals["means"])), 2),
        }
        for yr, vals in sorted(year_stats.items())
    }

    audit = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "panel_version": "nse_delivery_panel_v1",
        "parquet_sha256": panel_sha,
        "date_range": {"start": str(common_dates[0].date()), "end": str(common_dates[-1].date()), "total_days": len(common_dates)},
        "missing_dates_count": len(missing_dates),
        "missing_dates": sorted(missing_dates),
        "all_panel_cells_matched_pct": round(matched_panel_cells / max(total_panel_cells, 1) * 100.0, 2),
        "s2_eligible_cells_total": total_s2_cells,
        "s2_eligible_cells_matched": matched_s2_cells,
        "s2_eligible_coverage_pct": s2_coverage_pct,
        "data_gate_95pct_passed": bool(s2_coverage_pct >= 95.0),
        "definition_check": {
            "formula": "DELIV_PCT == (DELIV_QTY / QTY) * 100 (EQ preferred over BE)",
            "max_abs_diff_pct": round(def_check_max_err, 4),
            "yearly_distribution_2007_2015_2024": def_summary,
        },
        "top_unmatched_s2_symbols": top_missing_syms,
    }
    with open(OUT_AUDIT, "w", encoding="utf-8") as f:
        json.dump(audit, f, indent=2)

    print(f"\nDATA GATE RESULT:")
    print(f"  Missing dates      : {len(missing_dates)} / {len(common_dates)}")
    print(f"  S2 Universe-Days   : {s2_coverage_pct}% ({matched_s2_cells:,} / {total_s2_cells:,})")
    print(f"  Gate (>= 95.0%)    : {'PASS' if audit['data_gate_95pct_passed'] else 'FAIL'}")
    print(f"  Max Formula Diff   : {def_check_max_err:.4f}%")
    print(f"  Parquet SHA-256    : {panel_sha}")


if __name__ == "__main__":
    main()
