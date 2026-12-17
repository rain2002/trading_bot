"""Shared recovery, idempotent trade logging, and full-accounting reconciliation."""

from datetime import datetime, timezone
import os
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd


def parse_fill_timestamp(raw_ts: Any, fallback: Optional[datetime] = None) -> datetime:
    """Parses a SQLite fill timestamp into a timezone-aware UTC datetime."""
    if raw_ts:
        try:
            dt = datetime.fromisoformat(str(raw_ts).replace(" ", "T"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            pass
    return fallback or datetime.now(timezone.utc)


def append_trade_idempotent(
    trades_file: str,
    bot_name: str,
    symbol: str,
    side: str,
    shares: int,
    price: float,
    total_cost: float,
    fees: float,
    tax: float = 0.0,
    fill_id: Optional[str] = None,
    trade_timestamp: Optional[datetime] = None,
) -> bool:
    """
    Appends a trade row to `trades_file` idempotently using `fill_id`.
    Returns True if a new row was written, False if skipped as duplicate.
    """
    os.makedirs(os.path.dirname(trades_file), exist_ok=True)
    ts_str = (trade_timestamp or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")
    record = {
        "timestamp": ts_str,
        "bot": bot_name,
        "symbol": symbol,
        "side": side,
        "shares": shares,
        "price": round(price, 4),
        "trade_value": round(shares * price, 2),
        "fees_paid": round(fees, 2),
        "tax_paid": round(tax, 2),
        "net_cash_impact": round(total_cost, 2),
        "fill_id": fill_id or "",
    }

    if os.path.exists(trades_file) and os.path.getsize(trades_file) > 0:
        existing_df = pd.read_csv(trades_file, dtype={"fill_id": str})
        if "fill_id" not in existing_df.columns:
            existing_df["fill_id"] = ""
            new_df = pd.concat([existing_df, pd.DataFrame([record])], ignore_index=True)
            new_df.to_csv(trades_file, index=False)
            return True
        if fill_id and fill_id in set(existing_df["fill_id"].dropna().astype(str)):
            return False

    df = pd.DataFrame([record])
    header = not os.path.exists(trades_file) or os.path.getsize(trades_file) == 0
    df.to_csv(trades_file, mode="a", index=False, header=header)
    return True


def _load_executed_trade_rows(trades_file: str) -> Tuple[List[Dict[str, Any]], float]:
    """Loads BUY/SELL rows from `trades_file` and returns (rows, total_tax_paid)."""
    if not os.path.exists(trades_file) or os.path.getsize(trades_file) == 0:
        return [], 0.0
    df = pd.read_csv(trades_file)
    rows = [
        r
        for r in df.to_dict(orient="records")
        if str(r.get("side", "")).upper() in ("BUY", "SELL") and float(r.get("shares", 0) or 0) > 0
    ]
    total_tax = sum(float(r.get("tax_paid", 0.0) or 0.0) for r in rows)
    return rows, total_tax


def ensure_journal_integrity_and_replay(
    bot: Any,
    bot_prefix: str,
    logger: Any,
    extra_cash_credits: float = 0.0,
) -> None:
    """
    Recovers missing SQLite fills from CSV when needed, matches legacy state by content,
    replays unapplied fills using original timestamps, and verifies full accounting.
    """
    trades_records, total_tax_paid = _load_executed_trade_rows(bot.trades_file)
    all_fills = bot.order_journal.get_all_fills()

    if not all_fills and trades_records:
        reconstructed = bot.order_journal.reconstruct_from_trade_records(trades_records, bot_prefix=bot_prefix)
        if reconstructed:
            applied_map = bot.state.setdefault("applied_order_fills", {})
            applied_fills = bot.state.setdefault("applied_fill_ids", [])
            for item in reconstructed:
                applied_map[item["order_id"]] = item["shares"]
                if item["fill_id"] not in applied_fills:
                    applied_fills.append(item["fill_id"])
            logger.warning(f"Reconstructed {len(reconstructed)} historical orders into SQLite journal from {bot.trades_file}.")
            all_fills = bot.order_journal.get_all_fills()

    applied_fills = bot.state.setdefault("applied_fill_ids", [])

    # Content-level legacy recovery: match fills to CSV trade rows by (symbol, side, shares, price, fees)
    if (not applied_fills) and all_fills and trades_records and bot.state.get("positions"):
        unmatched_trades = list(trades_records)
        for f in all_fills:
            f_side = "BUY" if float(f["fill_qty"]) > 0 else "SELL"
            f_key = (
                str(f["symbol"]),
                f_side,
                int(round(abs(float(f["fill_qty"])))),
                round(float(f["fill_price"]), 2),
                round(float(f["fill_fees"]), 2),
            )
            match_idx = None
            for idx, tr in enumerate(unmatched_trades):
                t_key = (
                    str(tr["symbol"]),
                    str(tr["side"]).upper(),
                    int(round(float(tr["shares"]))),
                    round(float(tr["price"]), 2),
                    round(float(tr.get("fees_paid", tr.get("fees", 0.0)) or 0.0), 2),
                )
                if t_key == f_key:
                    match_idx = idx
                    break
            if match_idx is not None:
                unmatched_trades.pop(match_idx)
                applied_fills.append(f["fill_id"])
                bot.state.setdefault("applied_order_fills", {})[f["order_id"]] = (
                    bot.state.get("applied_order_fills", {}).get(f["order_id"], 0.0) + abs(float(f["fill_qty"]))
                )

    # Replay any fills missing from applied_fill_ids using their original fill timestamp
    replayed = 0
    for f in all_fills:
        if f["fill_id"] not in applied_fills:
            side = "BUY" if float(f["fill_qty"]) > 0 else "SELL"
            fill_dt = parse_fill_timestamp(f.get("created_at"))
            applied = bot._apply_single_fill(
                sym=f["symbol"],
                side=side,
                fill_id=f["fill_id"],
                order_id=f["order_id"],
                qty=abs(float(f["fill_qty"])),
                fill_px=float(f["fill_price"]),
                fill_fees=float(f["fill_fees"]),
                now_dt=fill_dt,
            )
            if applied > 0:
                replayed += 1
    if replayed > 0:
        logger.warning(f"Replayed {replayed} unapplied SQLite fill(s) after crash recovery.")
        bot._save_state()
        trades_records, total_tax_paid = _load_executed_trade_rows(bot.trades_file)

    # Executed fill history must exist if portfolio state has active positions or incubation history
    # (Rejected orders in paper_orders do NOT satisfy executed history!)
    if bot.state.get("positions") or bot.state.get("days_incubated", 0) > 0:
        if not all_fills:
            raise RuntimeError(
                "FAIL_CLOSED: SQLite executed fill history is missing/empty while portfolio state has active positions or history."
            )

    # Full accounting & complete symbol-universe reconciliation
    if all_fills:
        net_by_sym: Dict[str, float] = {}
        avg_cost: Dict[str, float] = {}
        cash_delta = 0.0
        for f in all_fills:
            sym = str(f["symbol"])
            q = float(f["fill_qty"])
            px = float(f["fill_price"])
            fees = float(f["fill_fees"])
            prev_sh = net_by_sym.get(sym, 0.0)
            if q > 0:
                new_sh = prev_sh + q
                prev_cost = avg_cost.get(sym, 0.0)
                avg_cost[sym] = ((prev_sh * prev_cost) + (q * px)) / new_sh if new_sh > 0 else px
                net_by_sym[sym] = new_sh
                cash_delta -= (q * px) + fees
            else:
                sell_sh = abs(q)
                net_by_sym[sym] = prev_sh - sell_sh
                if net_by_sym[sym] <= 0:
                    avg_cost[sym] = 0.0
                cash_delta += (sell_sh * px) - fees

        # 1. Reconcile complete symbol universe (including symbols missing from state["positions"])
        all_syms = set(net_by_sym.keys()) | set(bot.state.get("positions", {}).keys())
        for sym in all_syms:
            expected_sh = int(round(net_by_sym.get(sym, 0.0)))
            pos = bot.state.get("positions", {}).get(sym)
            actual_sh = int(pos.get("shares", 0)) if pos else 0
            if expected_sh != actual_sh:
                raise RuntimeError(
                    f"FAIL_CLOSED: SQLite journal fill history for {sym} ({expected_sh}) "
                    f"does not reconcile with portfolio shares ({actual_sh})."
                )
            if expected_sh > 0 and pos is not None:
                if abs(float(pos.get("entry_price", 0.0)) - avg_cost[sym]) > 0.05:
                    raise RuntimeError(
                        f"FAIL_CLOSED: Cost basis mismatch for {sym}: state={pos.get('entry_price')}, "
                        f"journal={avg_cost[sym]:.4f}."
                    )

        # 2. Reconcile cash equation
        expected_cash = float(bot.initial_capital) + float(extra_cash_credits) + cash_delta - float(total_tax_paid)
        if abs(float(bot.state.get("cash", 0.0)) - expected_cash) > 1.0:
            raise RuntimeError(
                f"FAIL_CLOSED: Cash balance mismatch: state={bot.state.get('cash')}, "
                f"expected={expected_cash:.2f}."
            )

        # 3. Verify trade-log completeness
        if len(trades_records) < len(all_fills):
            raise RuntimeError(
                f"FAIL_CLOSED: Trade log incomplete ({len(trades_records)} rows) vs SQLite fills ({len(all_fills)})."
            )
