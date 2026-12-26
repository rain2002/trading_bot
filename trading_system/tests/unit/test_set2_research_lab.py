"""Unit tests for Set 2: Quant Research Lab & Strategy Families (Tasks 7-12)."""

import numpy as np
import pandas as pd
import pytest

from trading_system.app.research.research_lab import (
    BENCHMARK_SUITE,
    DonchianBreakoutStrategy,
    ExperimentRecord,
    ExperimentRegistry,
    MacroRiskParityAllocation,
    PurgedWalkForwardValidator,
    STRATEGY_FAMILY_CATALOG,
    VolatilityTargetingOverlay,
    compare_against_benchmark,
    evaluate_net_robustness,
    promote_candidate_to_paper_shadow,
)


def test_task7_experiment_registry_reproducibility(tmp_path):
    reg = ExperimentRegistry(str(tmp_path / "experiments.db"))
    fp1 = reg.compute_fingerprint("trend_momentum", {"lookback": 126}, seed=42, data_vintage_hash="v2026-12-01")
    fp2 = reg.compute_fingerprint("trend_momentum", {"lookback": 126}, seed=42, data_vintage_hash="v2026-12-01")
    fp3 = reg.compute_fingerprint("trend_momentum", {"lookback": 63}, seed=42, data_vintage_hash="v2026-12-01")
    assert fp1 == fp2
    assert fp1 != fp3

    reg.record(
        ExperimentRecord(
            experiment_id="EXP-001",
            hypothesis="6M momentum improves Sharpe over static benchmark",
            strategy_family="trend_momentum",
            params={"lookback": 126},
            seed=42,
            data_vintage_hash="v2026-12-01",
            train_start="2018-01-01",
            train_end="2023-12-31",
            oos_start="2024-01-01",
            oos_end="2024-12-31",
            net_cagr=0.14,
            net_sharpe=0.95,
            max_drawdown=-0.18,
            deflated_sharpe=0.88,
            status="PASSED_WFA",
        )
    )
    assert reg.total_trials() == 1
    assert reg.get("EXP-001")["fingerprint"] == fp1


def test_task8_purged_walk_forward_and_holdout_guard():
    dates = pd.bdate_range("2020-01-01", "2026-12-01")
    holdout_start = pd.Timestamp("2025-01-01")
    wfa = PurgedWalkForwardValidator(holdout_start=holdout_start, embargo_days=5)
    splits = wfa.generate_splits(dates, train_bars=252, oos_bars=63)
    assert len(splits) > 5
    for tr_idx, oos_idx in splits:
        assert tr_idx.max() < oos_idx.min()
        assert oos_idx.max() < holdout_start

    with pytest.raises(RuntimeError, match="FAIL_CLOSED: Attempted to touch locked holdout window"):
        wfa.assert_not_holdout(pd.Timestamp("2025-06-01"))


def test_task9_benchmarks_preserved_and_compared():
    assert set(BENCHMARK_SUITE.keys()) == {"ETF_AND_GOLD", "BOND_AND_CASH", "NSE_S2", "US_QC_LONG6"}
    ok, _ = compare_against_benchmark(0.16, 1.05, -0.15, "ETF_AND_GOLD")
    assert ok is True
    bad_sharpe, reason = compare_against_benchmark(0.20, 0.50, -0.15, "ETF_AND_GOLD")
    assert bad_sharpe is False and "SHARPE_BELOW_BENCHMARK" in reason
    bad_dd, reason2 = compare_against_benchmark(0.20, 1.10, -0.35, "ETF_AND_GOLD")
    assert bad_dd is False and "DRAWDOWN_WORSE_THAN_BENCHMARK" in reason2


def test_task10_six_strategy_families_produce_valid_allocations():
    assert len(STRATEGY_FAMILY_CATALOG) == 6
    rng = np.random.default_rng(7)
    dates = pd.bdate_range("2025-01-01", periods=100)
    mkt = {}
    for sym, drift in [("EQ", 0.001), ("GOLD", 0.0005), ("GILT", 0.0002)]:
        rets = drift + rng.normal(0.0, 0.01, size=len(dates))
        close = 100.0 * np.cumprod(1.0 + rets)
        mkt[sym] = pd.DataFrame(
            {"Open": close, "High": close * 1.005, "Low": close * 0.995, "Close": close, "Volume": 1000},
            index=dates,
        )
    # Force clear breakout on EQ
    mkt["EQ"].iloc[-1, mkt["EQ"].columns.get_loc("Close")] = mkt["EQ"]["High"].iloc[-21:-1].max() * 1.02

    cur = dates[-1]
    b_alloc = DonchianBreakoutStrategy().evaluate_allocations(cur, mkt, {"positions": {}})
    assert "EQ" in b_alloc and abs(sum(b_alloc.values()) - 1.0) <= 1e-4

    v_alloc = VolatilityTargetingOverlay(target_vol=0.12).evaluate_allocations(cur, mkt, {})
    assert len(v_alloc) == 3 and 0.0 < sum(v_alloc.values()) <= 1.0

    m_alloc = MacroRiskParityAllocation().evaluate_allocations(cur, mkt, {})
    assert len(m_alloc) == 3 and abs(sum(m_alloc.values()) - 1.0) <= 1e-4


def test_task11_and_task12_robustness_and_human_approved_promotion(tmp_path):
    rng = np.random.default_rng(99)
    strong_rets = pd.Series(rng.normal(0.0008, 0.006, size=504))
    rep_good = evaluate_net_robustness(strong_rets, annual_turnover=1.0, cost_bps_one_way=10.0, trial_count=5, mc_paths=200)
    assert rep_good.passed is True
    assert rep_good.net_sharpe > 0.75

    weak_rets = pd.Series(rng.normal(-0.0002, 0.015, size=504))
    rep_bad = evaluate_net_robustness(weak_rets, mc_paths=200)
    assert rep_bad.passed is False

    import subprocess

    full_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()

    reg = ExperimentRegistry(str(tmp_path / "exp.db"))
    trial_exp = ExperimentRecord(
        experiment_id="EXP-PROMOTE-1",
        hypothesis="Risk parity challenger",
        strategy_family="macro_asset_allocation",
        params={"lookback": 60},
        seed=99,
        data_vintage_hash="v1",
        train_start="2020-01-01",
        train_end="2023-12-31",
        oos_start="2024-01-01",
        oos_end="2024-12-31",
        net_cagr=0.0,
        net_sharpe=0.0,
        max_drawdown=0.0,
        deflated_sharpe=0.0,
        status="STARTED",
        commit_hash=full_commit,
        evaluation_config={
            "annual_turnover": 1.0,
            "cost_bps_one_way": 10.0,
            "slippage_stress_multiplier": 1.5,
            "mc_paths": 200,
            "block_size": 10,
            "block_sizes": None,
            "seed": 42,
            "order_costs_sha256": None,
        },
    )
    tfp = reg.register_trial(trial_exp)
    rep_good = evaluate_net_robustness(
        strong_rets,
        annual_turnover=1.0,
        cost_bps_one_way=10.0,
        trial_count=5,
        registry=reg,
        current_trial_fingerprint=tfp,
        trial_provenance=trial_exp,
        mc_paths=200,
        require_authoritative=True,
    )
    assert rep_good.passed is True
    assert rep_good.is_authoritative_dsr is True
    assert rep_good.net_sharpe > 0.75
    reg.finalize_trial(
        tfp,
        status="PASSED_WFA",
        net_cagr=rep_good.net_cagr,
        net_sharpe=rep_good.net_sharpe,
        max_drawdown=rep_good.max_drawdown,
        deflated_sharpe=rep_good.deflated_sharpe,
    )
    reg.record(
        ExperimentRecord(
            experiment_id="EXP-PROMOTE-1",
            hypothesis="Risk parity challenger",
            strategy_family="macro_asset_allocation",
            params={"lookback": 60},
            seed=99,
            data_vintage_hash="v1",
            train_start="2020-01-01",
            train_end="2023-12-31",
            oos_start="2024-01-01",
            oos_end="2024-12-31",
            net_cagr=rep_good.net_cagr,
            net_sharpe=rep_good.net_sharpe,
            max_drawdown=rep_good.max_drawdown,
            deflated_sharpe=rep_good.deflated_sharpe,
            status="PASSED_WFA",
            commit_hash=trial_exp.commit_hash,
            evaluation_config=trial_exp.evaluation_config,
        )
    )

    # Bare-string / missing SignalRegistry auth MUST fail closed
    ok_no_auth, msg = promote_candidate_to_paper_shadow(reg, "EXP-PROMOTE-1", rep_good, "ETF_AND_GOLD", None, {"rain2002"})
    assert ok_no_auth is False and "FAIL_CLOSED" in msg
    ok_str_bypass, bypass_msg = promote_candidate_to_paper_shadow(reg, "EXP-PROMOTE-1", rep_good, "ETF_AND_GOLD", "rain2002", {"rain2002"})
    assert ok_str_bypass is False and "FAIL_CLOSED" in bypass_msg

    # Wire real SignalRegistry + asymmetric JOSE ES256 auth bound to fingerprint, experiment_id, and evidence_hash
    import base64
    import json
    from datetime import datetime, timedelta, timezone

    import jwt
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from jwt.algorithms import ECAlgorithm

    from trading_system.app.research.research_lab import build_promotion_evidence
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

    idp_priv = ec.generate_private_key(ec.SECP256R1())
    idp_jwk = json.loads(ECAlgorithm.to_jwk(idp_priv.public_key()))
    idp_jwk.update({"kid": "idp-1", "use": "sig", "alg": "ES256"})
    kms_priv = ec.generate_private_key(ec.SECP256R1())
    kms_jwk = json.loads(ECAlgorithm.to_jwk(kms_priv.public_key()))
    kms_jwk.update({"kid": "kms-1", "use": "sig", "alg": "ES256"})

    class _Signer(ApprovalSigningProvider):
        algorithm = "ES256"
        key_id = "kms-1"

        def sign(self, payload: bytes) -> str:
            r, s = decode_dss_signature(kms_priv.sign(payload, ec.ECDSA(hashes.SHA256())))
            return base64.urlsafe_b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).rstrip(b"=").decode("ascii")

    t0 = datetime.now(timezone.utc)
    idp_v = OIDCJWTVerifier("https://idp.example.test", "signal-registry", CachingJWKSProvider(lambda: {"keys": [idp_jwk]}), ("ES256",))
    pol = SignalAuthorizationPolicy(
        "rain-approval-svc", {"rain2002": {"validated", "paper"}},
        signature_verifier=AsymmetricApprovalSignatureVerifier(CachingJWKSProvider(lambda: {"keys": [kms_jwk]})),
    )
    issuer = SignalApprovalIssuer("rain-approval-svc", identity_verifier=idp_v, signing_provider=_Signer())
    sreg = SignalRegistry(str(tmp_path / "sig_set2.db"), authorization_policy=pol, identity_verifier=idp_v)
    fp = sreg.register(
        SignalRecord(
            signal_id="SIG-SET2-1", version="1.0.0", name="Set2 Sig", hypothesis="Promotes cleanly",
            formula="close/close.shift(60)-1", params={"lookback": 60}, asset_class="EQUITY_ETF",
            timeframe="EOD", observation_frequency="daily", horizon_bars=1,
            required_data=("close",), data_vintage_hash="v1",
        )
    )
    sreg.transition_stage("SIG-SET2-1", "1.0.0", "registered", requested_by="researcher", as_of=t0)
    sreg.transition_stage("SIG-SET2-1", "1.0.0", "research", requested_by="researcher", as_of=t0)

    def _jwt(sub: str) -> str:
        return jwt.encode(
            {"iss": "https://idp.example.test", "aud": "signal-registry", "sub": sub,
             "iat": int(t0.timestamp()), "nbf": int(t0.timestamp()), "exp": int((t0 + timedelta(seconds=900)).timestamp()),
             "amr": ["pwd", "mfa"]},
            idp_priv, algorithm="ES256", headers={"kid": "idp-1"},
        )

    app_jwt, res_jwt = _jwt("rain2002"), _jwt("researcher")
    ev_good = build_promotion_evidence(reg.get("EXP-PROMOTE-1"), rep_good, "ETF_AND_GOLD")
    ev_hash = compute_evidence_hash(ev_good)
    val_tok = issuer.issue(app_jwt, "researcher", "SIG-SET2-1", "1.0.0", "validated", as_of=t0,
                           signal_fingerprint=fp, experiment_id="EXP-PROMOTE-1", evidence_hash=ev_hash)
    sreg.transition_stage("SIG-SET2-1", "1.0.0", "validated", requester_identity=res_jwt, approval_token=val_tok,
                          validation_metrics=ev_good, experiment_id="EXP-PROMOTE-1", require_evidence_binding=True, as_of=t0)

    # Failed robustness fails closed even with a valid signed approval token
    paper_tok = issuer.issue(app_jwt, "researcher", "SIG-SET2-1", "1.0.0", "paper", as_of=t0,
                             signal_fingerprint=fp, experiment_id="EXP-PROMOTE-1", evidence_hash=ev_hash)
    ok_bad_rep, _ = promote_candidate_to_paper_shadow(
        reg, "EXP-PROMOTE-1", rep_bad, "ETF_AND_GOLD",
        signal_registry=sreg, signal_id="SIG-SET2-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_bad_rep is False

    # Valid evidence-bound signed approval + passing robustness + beats benchmark -> promoted to PAPER_SHADOW
    ok_good, _ = promote_candidate_to_paper_shadow(
        reg, "EXP-PROMOTE-1", rep_good, "ETF_AND_GOLD",
        signal_registry=sreg, signal_id="SIG-SET2-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_good is True
    assert reg.get("EXP-PROMOTE-1")["status"] == "PAPER_SHADOW"
    assert reg.get("EXP-PROMOTE-1")["approved_by"] == "rain2002"
    assert sreg.get("SIG-SET2-1", "1.0.0")["stage"] == "paper"

    # Duplicate retry of the exact same completed token is idempotent; a fresh token fails closed
    ok_empty, _ = promote_candidate_to_paper_shadow(reg, "EXP-PROMOTE-1", rep_good, "ETF_AND_GOLD", "rain2002", None)
    assert ok_empty is False
    ok_idem, idem_msg = promote_candidate_to_paper_shadow(
        reg, "EXP-PROMOTE-1", rep_good, "ETF_AND_GOLD",
        signal_registry=sreg, signal_id="SIG-SET2-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_idem is True and "IDEMPOTENT_ALREADY_COMPLETED" in idem_msg
    fresh_tok = issuer.issue(app_jwt, "researcher", "SIG-SET2-1", "1.0.0", "paper", as_of=t0,
                             signal_fingerprint=fp, experiment_id="EXP-PROMOTE-1", evidence_hash=ev_hash)
    ok_already, _ = promote_candidate_to_paper_shadow(
        reg, "EXP-PROMOTE-1", rep_good, "ETF_AND_GOLD",
        signal_registry=sreg, signal_id="SIG-SET2-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=fresh_tok, as_of=t0,
    )
    assert ok_already is False  # Already PAPER_SHADOW, not PASSED_WFA


def test_task8_and_task11_full_wfa_loop_dsr_and_block_bootstrap():
    from trading_system.app.research.research_lab import compute_deflated_sharpe_ratio

    dates = pd.bdate_range("2020-01-01", "2024-12-31")
    rng = np.random.default_rng(123)
    base_rets = pd.Series(0.0005 + rng.normal(0, 0.008, size=len(dates)), index=dates)

    def _eval_win(idx: pd.DatetimeIndex, params: dict) -> pd.Series:
        return base_rets.loc[idx] * params["scale"]

    wfa = PurgedWalkForwardValidator(holdout_start=pd.Timestamp("2024-06-01"), embargo_days=5)
    out = wfa.run_walk_forward_backtest(dates, [{"scale": 0.8}, {"scale": 1.0}], _eval_win, train_bars=252, oos_bars=63)
    assert len(out["windows"]) >= 3
    assert out["oos_returns"].index.max() < pd.Timestamp("2024-06-01")

    dsr_1 = compute_deflated_sharpe_ratio(base_rets, trial_count=1)
    dsr_500 = compute_deflated_sharpe_ratio(base_rets, trial_count=500)
    assert 0.0 <= dsr_500 <= dsr_1 <= 1.0

    rep = evaluate_net_robustness(base_rets, block_size=10, order_costs=pd.Series(0.00005, index=dates), mc_paths=100)
    assert np.isfinite(rep.mc_5th_pct_dd)
    assert set(rep.mc_block_sensitivity.keys()) == {5, 10, 20}

    # Missing order_costs for return dates must fail closed
    partial_costs = pd.Series(0.00005, index=dates[:10])
    with pytest.raises(ValueError, match="FAIL_CLOSED: order_costs contains missing"):
        evaluate_net_robustness(base_rets, order_costs=partial_costs, mc_paths=50)


def test_set2_wfa_completeness_and_dsr_reference_check():
    from scipy.stats import norm
    from trading_system.app.research.research_lab import (
        PurgedWalkForwardValidator,
        compute_deflated_sharpe_ratio,
    )

    dates = pd.bdate_range("2022-01-03", periods=160)
    rets_base = pd.Series(np.linspace(-0.0005, 0.0012, len(dates)), index=dates)

    def incomplete_eval(idx: pd.DatetimeIndex, _params: dict) -> pd.Series:
        # Deliberately drop the last OOS row when evaluating OOS window -> must fail closed
        if len(idx) == 20:
            return rets_base.loc[idx[:-1]]
        return rets_base.loc[idx]

    wfa = PurgedWalkForwardValidator(holdout_start=pd.Timestamp("2024-06-01"), embargo_days=5)
    with pytest.raises(RuntimeError, match="FAIL_CLOSED: Incomplete or mismatched OOS coverage"):
        wfa.run_walk_forward_backtest(
            dates,
            [{"k": 1}],
            incomplete_eval,
            train_bars=60,
            oos_bars=20,
        )

    # Independent reference check against Bailey & Lopez de Prado (2014) DSR formula (daily Sharpe units)
    rng = np.random.default_rng(7)
    rets = pd.Series(rng.normal(0.0008, 0.01, size=252), index=pd.bdate_range("2023-01-02", periods=252))
    trial_count = 25
    sr_daily = float(rets.mean() / rets.std(ddof=1))
    gamma = 0.5772156649015329
    z1 = norm.ppf(1.0 - 1.0 / trial_count)
    z2 = norm.ppf(1.0 - 1.0 / (trial_count * np.e))
    sr0 = ((1.0 - gamma) * z1 + gamma * z2) / np.sqrt(len(rets))
    skew = float(rets.skew())
    kurt = float(rets.kurt() + 3.0)
    denom_sq = 1.0 - skew * sr_daily + ((kurt - 1.0) / 4.0) * (sr_daily ** 2)
    ref_dsr = float(norm.cdf(((sr_daily - sr0) * np.sqrt(len(rets) - 1.0)) / np.sqrt(denom_sq)))
    assert compute_deflated_sharpe_ratio(rets, trial_count=trial_count) == pytest.approx(ref_dsr, rel=1e-6, abs=1e-6)

    # Unsorted/duplicate index, negative embargo, and train-window OOS leakage must fail closed
    with pytest.raises(ValueError, match="must be >= 0"):
        PurgedWalkForwardValidator(holdout_start=pd.Timestamp("2024-06-01"), embargo_days=-1)
    unsorted_dates = dates[::-1]
    with pytest.raises(ValueError, match="chronologically ordered"):
        wfa.generate_splits(unsorted_dates, train_bars=60, oos_bars=20)
    dup_dates = dates.append(pd.DatetimeIndex([dates[0]]))
    with pytest.raises(ValueError, match="duplicate timestamps"):
        wfa.generate_splits(dup_dates, train_bars=60, oos_bars=20)

    def leaky_train_eval(idx: pd.DatetimeIndex, _params: dict) -> pd.Series:
        # Sneak in a timestamp outside idx during train evaluation
        extra = pd.DatetimeIndex([dates[-1]])
        return pd.Series(0.001, index=idx.append(extra))

    with pytest.raises(RuntimeError, match="accessed timestamps outside train window"):
        wfa.run_walk_forward_backtest(dates, [{"k": 1}], leaky_train_eval, train_bars=60, oos_bars=20)

    # Horizon-aware purging: label_horizon_bars + embargo_days must separate train and OOS
    with pytest.raises(ValueError, match="label_horizon_bars"):
        PurgedWalkForwardValidator(holdout_start=pd.Timestamp("2024-06-01"), label_horizon_bars=-1)
    wfa_h = PurgedWalkForwardValidator(holdout_start=pd.Timestamp("2024-06-01"), embargo_days=5, label_horizon_bars=5)
    h_splits = wfa_h.generate_splits(dates, train_bars=60, oos_bars=20)
    for tr_idx, oos_idx in h_splits:
        assert (dates.get_loc(oos_idx[0]) - dates.get_loc(tr_idx[-1])) >= 10

    # feature_lookback_bars > train_bars pushes initial split boundary to include full causal warmup
    wfa_lb = PurgedWalkForwardValidator(holdout_start=pd.Timestamp("2024-06-01"), embargo_days=5, label_horizon_bars=1, feature_lookback_bars=80)
    lb_splits = wfa_lb.generate_splits(dates, train_bars=60, oos_bars=20)
    assert len(lb_splits[0][0]) >= 80

    # Holdout dates (>= holdout_start) must never be passed into evaluate_window_fn
    seen_dates = []
    full_dates = pd.bdate_range("2022-01-03", "2025-12-31")
    holdout_dt = pd.Timestamp("2024-06-01")

    def tracking_eval(idx: pd.DatetimeIndex, _params: dict) -> pd.Series:
        seen_dates.extend(list(idx))
        return pd.Series(np.linspace(0.0005, 0.0015, len(idx)), index=idx)

    wfa_iso = PurgedWalkForwardValidator(holdout_start=holdout_dt, embargo_days=5, label_horizon_bars=1)
    wfa_iso.run_walk_forward_backtest(full_dates, [{"k": 1}], tracking_eval, train_bars=120, oos_bars=30)
    assert all(d < holdout_dt for d in seen_dates)




