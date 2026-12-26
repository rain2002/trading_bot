"""
Standalone, operator-authorized manual recovery entry point for QC_US_LONG6 Alpaca PAPER state.

Strictly separate from `run_us_qc_long6_alpaca.run_cycle()` so ordinary scheduled runs,
dry runs, and normal workflow dispatches can never invoke recovery automatically.

Requires:
- --confirm (explicit operator confirmation)
- --authorized-by matching explicit QC_LONG6_RECOVERY_OPERATORS allowlist
- --approval-ref matching ticket/approval identifier format
- Authenticated Alpaca PAPER_ONLY broker credentials (PAPER_API_KEY / PAPER_API_SECRET)
"""

from __future__ import annotations

import argparse
import os
from datetime import datetime, timezone

from dotenv import load_dotenv

from trading_system.app.broker.alpaca import AlpacaBrokerAdapter
from trading_system.scripts.run_us_qc_long6_alpaca import (
    PAPER_BASE_URL,
    TRADES_CSV,
    _load_state,
    authorize_manual_recovery,
)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Operator-authorized manual recovery for QC_US_LONG6 PENDING_MANUAL_REVIEW state (PAPER_ONLY)."
    )
    parser.add_argument("--authorized-by", required=True, help="Operator identity present in QC_LONG6_RECOVERY_OPERATORS.")
    parser.add_argument("--approval-ref", required=True, help="Approval/incident reference ID (e.g. INC-2026-1225).")
    parser.add_argument("--confirm", action="store_true", help="Explicit confirmation to execute manual recovery.")
    args = parser.parse_args()

    load_dotenv()
    api_key = os.getenv("PAPER_API_KEY") or os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY") or ""
    api_secret = os.getenv("PAPER_API_SECRET") or os.getenv("ALPACA_SECRET_KEY") or os.getenv("ALPACA_SECRET") or ""
    if not api_key or api_key == "mock" or not api_secret:
        raise RuntimeError("Fail-Closed: Authenticated PAPER_API_KEY/PAPER_API_SECRET required for manual recovery.")

    broker = AlpacaBrokerAdapter(api_key=api_key, api_secret=api_secret, base_url=PAPER_BASE_URL)
    state = _load_state()
    authorize_manual_recovery(
        state,
        authorized_by=args.authorized_by,
        approval_ref=args.approval_ref,
        broker=broker,
        positions=None,  # Always pull authoritative positions directly from authenticated broker.
        trades_csv_path=TRADES_CSV,
        now_utc=datetime.now(timezone.utc),
        confirm=args.confirm,
    )
    print("Manual recovery completed successfully (migration_status=MIGRATED).")


if __name__ == "__main__":
    main()
