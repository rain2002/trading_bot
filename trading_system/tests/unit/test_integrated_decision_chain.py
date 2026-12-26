"""End-to-end connected decision-chain integration test (Sets 1 -> 2 -> 3 -> 4)."""

import base64
import json
from datetime import datetime, timedelta, timezone

import jwt
import numpy as np
import pandas as pd
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from jwt.algorithms import ECAlgorithm

from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner
from trading_system.app.monitoring.readiness import (
    evaluate_live_readiness_gate,
)
from trading_system.app.portfolio.market_intelligence import (
    ProbabilisticRegimeEngine,
    RegimeTransitionController,
    allocate_multi_strategy_portfolio,
    apply_portfolio_risk_and_liquidity_overlay,
    map_regimes_to_strategy_budgets,
)
from trading_system.app.research.research_lab import (
    ExperimentRecord,
    ExperimentRegistry,
    PurgedWalkForwardValidator,
    build_promotion_evidence,
    evaluate_net_robustness,
    promote_candidate_to_paper_shadow,
)
from trading_system.app.research.signal_registry import (
    ApprovalSigningProvider,
    AsymmetricApprovalSignatureVerifier,
    CachingJWKSProvider,
    OIDCJWTVerifier,
    SignalApprovalIssuer,
    SignalAuthorizationPolicy,
    SignalRecord,
    SignalRegistry,
    compute_evidence_hash,
)


def _setup_signal_auth(tmp_path):
    idp_priv = ec.generate_private_key(ec.SECP256R1())
    idp_jwk = json.loads(ECAlgorithm.to_jwk(idp_priv.public_key()))
    idp_jwk.update({"kid": "idp-ec-1", "use": "sig", "alg": "ES256"})

    kms_priv = ec.generate_private_key(ec.SECP256R1())
    kms_jwk = json.loads(ECAlgorithm.to_jwk(kms_priv.public_key()))
    kms_jwk.update({"kid": "kms-ec-1", "use": "sig", "alg": "ES256"})

    class _JOSEES256Signer(ApprovalSigningProvider):
        algorithm = "ES256"
        key_id = "kms-ec-1"

        def sign(self, payload: bytes) -> str:
            r, s = decode_dss_signature(kms_priv.sign(payload, ec.ECDSA(hashes.SHA256())))
            return base64.urlsafe_b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).rstrip(b"=").decode("ascii")

    idp_verifier = OIDCJWTVerifier(
        trusted_issuer="https://idp.example.test",
        expected_audience="signal-registry",
        jwks_provider=CachingJWKSProvider(lambda: {"keys": [idp_jwk]}, ttl_seconds=300.0),
        allowed_algorithms=("ES256",),
    )
    policy = SignalAuthorizationPolicy(
        trusted_issuer="rain-approval-svc",
        approvers={"rain2002": {"validated", "paper", "approved", "retired"}},
        signature_verifier=AsymmetricApprovalSignatureVerifier(
            CachingJWKSProvider(lambda: {"keys": [kms_jwk]}, ttl_seconds=300.0)
        ),
    )
    issuer = SignalApprovalIssuer("rain-approval-svc", identity_verifier=idp_verifier, signing_provider=_JOSEES256Signer())
    sig_reg = SignalRegistry(str(tmp_path / "signals.db"), authorization_policy=policy, identity_verifier=idp_verifier)

    def _mint_jwt(sub: str, now: datetime) -> str:
        return jwt.encode(
            {
                "iss": "https://idp.example.test",
                "aud": "signal-registry",
                "sub": sub,
                "iat": int(now.timestamp()),
                "nbf": int(now.timestamp()),
                "exp": int((now + timedelta(seconds=900)).timestamp()),
                "amr": ["pwd", "mfa"],
            },
            idp_priv,
            algorithm="ES256",
            headers={"kid": "idp-ec-1"},
        )

    return sig_reg, issuer, _mint_jwt


def test_connected_decision_chain_from_research_to_paper_execution(tmp_path):
    # 1. Set 2: Research -> Purged WFA -> Robustness -> SignalRegistry + Asymmetric Approval -> PAPER_SHADOW
    dates = pd.bdate_range("2021-01-01", "2024-12-31")
    rng = np.random.default_rng(77)
    strat_rets = pd.Series(0.0007 + rng.normal(0, 0.006, size=len(dates)), index=dates)

    wfa = PurgedWalkForwardValidator(holdout_start=pd.Timestamp("2024-06-01"), embargo_days=5)
    wfa_res = wfa.run_walk_forward_backtest(
        dates, [{"k": 1.0}], lambda idx, p: strat_rets.loc[idx] * p["k"], train_bars=252, oos_bars=63
    )
    import subprocess

    full_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()

    reg = ExperimentRegistry(str(tmp_path / "exp.db"))
    trial_exp = ExperimentRecord(
        experiment_id="CHAIN-EXP-1",
        hypothesis="Connected chain validation",
        strategy_family="macro_asset_allocation",
        params={"k": 1.0},
        seed=77,
        data_vintage_hash="v1",
        train_start="2021-01-01",
        train_end="2024-05-31",
        oos_start="2022-01-01",
        oos_end="2024-05-31",
        net_cagr=0.0,
        net_sharpe=0.0,
        max_drawdown=0.0,
        deflated_sharpe=0.0,
        status="STARTED",
        commit_hash=full_commit,
        evaluation_config={
            "annual_turnover": 1.0,
            "cost_bps_one_way": 15.0,
            "slippage_stress_multiplier": 1.5,
            "mc_paths": 100,
            "block_size": 10,
            "block_sizes": None,
            "seed": 42,
            "order_costs_sha256": None,
        },
    )
    tfp = reg.register_trial(trial_exp)
    rep = evaluate_net_robustness(
        wfa_res["oos_returns"],
        registry=reg,
        current_trial_fingerprint=tfp,
        trial_provenance=trial_exp,
        mc_paths=100,
        require_authoritative=True,
    )
    assert rep.passed is True
    assert rep.is_authoritative_dsr is True
    reg.finalize_trial(
        tfp,
        status="PASSED_WFA",
        net_cagr=rep.net_cagr,
        net_sharpe=rep.net_sharpe,
        max_drawdown=rep.max_drawdown,
        deflated_sharpe=rep.deflated_sharpe,
    )
    reg.record(
        ExperimentRecord(
            experiment_id="CHAIN-EXP-1",
            hypothesis="Connected chain validation",
            strategy_family="macro_asset_allocation",
            params={"k": 1.0},
            seed=77,
            data_vintage_hash="v1",
            train_start="2021-01-01",
            train_end="2024-05-31",
            oos_start="2022-01-01",
            oos_end="2024-05-31",
            net_cagr=rep.net_cagr,
            net_sharpe=rep.net_sharpe,
            max_drawdown=rep.max_drawdown,
            deflated_sharpe=rep.deflated_sharpe,
            status="PASSED_WFA",
            commit_hash=trial_exp.commit_hash,
            evaluation_config=trial_exp.evaluation_config,
        )
    )

    # Bare-string bypass MUST fail closed
    ok_bypass, bypass_msg = promote_candidate_to_paper_shadow(reg, "CHAIN-EXP-1", rep, "ETF_AND_GOLD", "rain2002", {"rain2002"})
    assert ok_bypass is False and "FAIL_CLOSED" in bypass_msg

    # Register & validate signal in SignalRegistry
    sig_reg, issuer, mint_jwt = _setup_signal_auth(tmp_path)
    t0 = datetime.now(timezone.utc)
    sig_fp = sig_reg.register(
        SignalRecord(
            signal_id="SIG-CHAIN-1",
            version="1.0.0",
            name="Chain Macro Signal",
            hypothesis="Connected chain validation",
            formula="macro_allocation(k=1.0)",
            params={"k": 1.0},
            asset_class="EQUITY_ETF",
            asset_universe=("GOLDBEES.NS", "NIFTYBEES.NS"),
            timeframe="EOD",
            observation_frequency="daily",
            horizon_bars=1,
            required_data=("close",),
            data_vintage_hash="v1",
        )
    )
    sig_reg.transition_stage("SIG-CHAIN-1", "1.0.0", "registered", requested_by="researcher", as_of=t0)
    sig_reg.transition_stage("SIG-CHAIN-1", "1.0.0", "research", requested_by="researcher", as_of=t0)

    approver_jwt = mint_jwt("rain2002", t0)
    researcher_jwt = mint_jwt("researcher", t0)
    exp_row = reg.get("CHAIN-EXP-1")
    evidence = build_promotion_evidence(exp_row, rep, "ETF_AND_GOLD")
    ev_hash = compute_evidence_hash(evidence)

    # Move signal to 'validated' with evidence-bound token
    val_tok = issuer.issue(
        approver_jwt, "researcher", "SIG-CHAIN-1", "1.0.0", "validated",
        as_of=t0, signal_fingerprint=sig_fp, experiment_id="CHAIN-EXP-1", evidence_hash=ev_hash,
    )
    sig_reg.transition_stage(
        "SIG-CHAIN-1", "1.0.0", "validated",
        requester_identity=researcher_jwt, approval_token=val_tok,
        validation_metrics=evidence, experiment_id="CHAIN-EXP-1", require_evidence_binding=True, as_of=t0,
    )

    # Mismatched fingerprint, experiment_id, and evidence_hash must fail closed
    bad_fp_tok = issuer.issue(
        approver_jwt, "researcher", "SIG-CHAIN-1", "1.0.0", "paper",
        as_of=t0, signal_fingerprint="wrong-fp", experiment_id="CHAIN-EXP-1", evidence_hash=ev_hash,
    )
    ok_bad_fp, _ = promote_candidate_to_paper_shadow(
        reg, "CHAIN-EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-CHAIN-1", version="1.0.0",
        requester_identity=researcher_jwt, approval_token=bad_fp_tok, as_of=t0,
    )
    assert ok_bad_fp is False

    bad_ev_tok = issuer.issue(
        approver_jwt, "researcher", "SIG-CHAIN-1", "1.0.0", "paper",
        as_of=t0, signal_fingerprint=sig_fp, experiment_id="CHAIN-EXP-1", evidence_hash="wrong-ev-hash",
    )
    ok_bad_ev, _ = promote_candidate_to_paper_shadow(
        reg, "CHAIN-EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-CHAIN-1", version="1.0.0",
        requester_identity=researcher_jwt, approval_token=bad_ev_tok, as_of=t0,
    )
    assert ok_bad_ev is False

    # Valid evidence-bound asymmetric approval promotes to PAPER_SHADOW
    paper_tok = issuer.issue(
        approver_jwt, "researcher", "SIG-CHAIN-1", "1.0.0", "paper",
        as_of=t0, signal_fingerprint=sig_fp, experiment_id="CHAIN-EXP-1", evidence_hash=ev_hash,
    )
    ok_prom, _ = promote_candidate_to_paper_shadow(
        reg, "CHAIN-EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-CHAIN-1", version="1.0.0",
        requester_identity=researcher_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_prom is True
    assert sig_reg.get("SIG-CHAIN-1", "1.0.0")["stage"] == "paper"
    assert reg.get("CHAIN-EXP-1")["status"] == "PAPER_SHADOW"
    assert reg.get("CHAIN-EXP-1")["approved_by"] == "rain2002"

    # Idempotent retry of the exact same completed promotion returns success without mutating state
    ok_idem, idem_msg = promote_candidate_to_paper_shadow(
        reg, "CHAIN-EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-CHAIN-1", version="1.0.0",
        requester_identity=researcher_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_idem is True and "IDEMPOTENT_ALREADY_COMPLETED" in idem_msg

    # Replaying the exact same approval token for a different experiment or altered evidence fails closed
    ok_replay_bad, replay_msg = promote_candidate_to_paper_shadow(
        reg, "CHAIN-EXP-OTHER", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-CHAIN-1", version="1.0.0",
        requester_identity=researcher_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_replay_bad is False and "FAIL_CLOSED" in replay_msg

    # 2. Set 3: Market Intelligence -> Regime -> Allocator -> CRO & Liquidity Overlay
    px = pd.Series(100.0 * np.cumprod(1.0 + strat_rets.iloc[-80:].to_numpy()))
    probs = ProbabilisticRegimeEngine().estimate_probabilities(px)
    smoothed, _ = RegimeTransitionController().update(probs)
    budgets = map_regimes_to_strategy_budgets(smoothed, eligible_families=["macro_asset_allocation", "trend_momentum"])
    strat_df = pd.DataFrame({
        "macro_asset_allocation": strat_rets.iloc[-60:].to_numpy(),
        "trend_momentum": rng.normal(0.0005, 0.008, size=60),
    })
    weights = allocate_multi_strategy_portfolio(budgets, strat_df, max_strategy_weight=0.60)
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-3)
    overlay = apply_portfolio_risk_and_liquidity_overlay(
        {"GOLDBEES.NS": 0.5, "LTGILTBEES.NS": 0.5},
        {"GOLDBEES.NS": 500_000_000.0, "LTGILTBEES.NS": 500_000_000.0},
        portfolio_nav=80_000.0,
        cro_exposure_scale=1.0,
    )
    assert len(overlay) == 2

    # 3. Set 4 + Set 1: Readiness Gate blocks LIVE, allows PAPER_ONLY execution with SQLite journal
    readiness = evaluate_live_readiness_gate(
        verified_incubation_days=31,
        missed_sessions=0,
        worst_reconciliation_gap_pct=0.0,
        cro_is_halted=False,
        is_stale=False,
        execution_healthy=True,
        oos_net_sharpe=rep.net_sharpe,
        oos_max_dd=rep.max_drawdown,
        human_signed_off=False,
    )
    assert readiness.mode == "PAPER_ONLY"

    quotes = {"GOLDBEES.NS": 100.0, "MON100.NS": 200.0, "NIFTYBEES.NS": 250.0, "MID150BEES.NS": 200.0, "LTGILTBEES.NS": 30.0}
    inav = {"MON100.NS": (200.0, datetime.now(timezone.utc))}

    # Attempted LIVE mode without LIVE_ELIGIBLE readiness fails closed at order submission
    live_blocked_bot = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "live_s.json"),
        trades_file=str(tmp_path / "live_t.csv"),
        equity_log_file=str(tmp_path / "live_e.csv"),
        execution_mode="LIVE",
        readiness_result=readiness,
    )
    with pytest.raises(RuntimeError, match="LIVE_BROKER_NOT_WIRED|Live order submission blocked by LiveReadinessGate"):
        live_blocked_bot.run_daily_cycle(quotes=quotes, inav_quotes=inav)

    # PAPER_ONLY succeeds and persists durable SQLite fills
    paper_bot = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "p_s.json"),
        trades_file=str(tmp_path / "p_t.csv"),
        equity_log_file=str(tmp_path / "p_e.csv"),
        execution_mode="PAPER_ONLY",
        readiness_result=readiness,
    )
    res = paper_bot.run_daily_cycle(quotes=quotes, inav_quotes=inav)
    assert res["status"] == "SUCCESS"
    assert len(paper_bot.order_journal.get_all_fills()) == 5
