"""Scale-invariant RRF/quantile fusion (TRAP-50) with temperature calibration & OOD gate (TRAP-44)."""

from __future__ import annotations

import math
from typing import Callable, Iterable, Sequence

from ..catalog_matcher.contracts import MatchCandidate
from ..hazmat_policy_filter.contracts import HazmatFilterSummary
from ..review_calibration.contracts import (
    CalibrationVersion,
    ScopeCalibrationDecision,
)
from .contracts import CalibratedReagentRank, CalibrationConfig, CalibrationOutcome


def _sigmoid(value: float) -> float:
    if value >= 0.0:
        z = math.exp(-value)
        return 1.0 / (1.0 + z)
    z = math.exp(value)
    return z / (1.0 + z)


def _rank_quantile_map(pairs: list[tuple[str, float]]) -> tuple[dict[str, int], dict[str, float]]:
    """Compute tie-aware 1-based ranks and scale-invariant [0, 1] quantiles."""
    if not pairs:
        return {}, {}
    ordered = sorted(pairs, key=lambda item: (-item[1], item[0]))
    total = len(ordered)
    ranks: dict[str, int] = {}
    quantiles: dict[str, float] = {}

    idx = 0
    while idx < total:
        end = idx + 1
        while end < total and math.isclose(ordered[end][1], ordered[idx][1], rel_tol=1e-12, abs_tol=1e-12):
            end += 1
        avg_rank = idx + 1
        if total == 1:
            q_val = 1.0 if ordered[idx][1] > 0.0 else 0.0
        else:
            q_val = 1.0 - (idx / (total - 1))
            if ordered[idx][1] <= 0.0:
                q_val = 0.0
        for pos in range(idx, end):
            sku = ordered[pos][0]
            ranks[sku] = avg_rank
            quantiles[sku] = q_val
        idx = end
    return ranks, quantiles


def compute_expected_calibration_error(
    probabilities: Sequence[float],
    labels: Sequence[int],
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error (ECE) over equal-width confidence bins."""
    if len(probabilities) != len(labels) or not probabilities:
        return 0.0
    total = len(probabilities)
    bin_count = max(2, int(num_bins))
    ece = 0.0
    for b_idx in range(bin_count):
        low = b_idx / bin_count
        high = (b_idx + 1) / bin_count
        members = [
            (prob, label)
            for prob, label in zip(probabilities, labels)
            if (low <= prob < high) or (b_idx == bin_count - 1 and math.isclose(prob, 1.0))
        ]
        if not members:
            continue
        avg_conf = sum(p for p, _ in members) / len(members)
        avg_acc = sum(float(y) for _, y in members) / len(members)
        ece += (len(members) / total) * abs(avg_acc - avg_conf)
    return ece


def fit_temperature_scalar(
    logits: Sequence[float],
    labels: Sequence[int],
    min_temp: float = 0.5,
    max_temp: float = 5.0,
    steps: int = 90,
) -> float:
    """Optimize positive temperature scalar T minimizing binary NLL on validation logits."""
    if len(logits) != len(labels) or not logits:
        return 1.0
    best_temp = 1.0
    best_nll = float("inf")
    span = max_temp - min_temp
    for step in range(steps + 1):
        temp = min_temp + span * (step / steps)
        nll = 0.0
        for logit, label in zip(logits, labels):
            prob = min(1.0 - 1e-12, max(1e-12, _sigmoid(logit / temp)))
            nll -= (label * math.log(prob) + (1 - label) * math.log(1.0 - prob))
        nll /= len(logits)
        if nll < best_nll:
            best_nll = nll
            best_temp = temp
    return round(best_temp, 4)


class GradeCalibratorService:
    """Fuses heterogeneous retrieval signals, debiases exposure position, and gates OOD inputs."""

    def __init__(self, config: CalibrationConfig | None = None) -> None:
        self._cfg = config or CalibrationConfig()

    @property
    def config(self) -> CalibrationConfig:
        return self._cfg

    def _ips_weight(self, historical_pos: int) -> float:
        """Inverse propensity weighting compensating for historical top-slot exposure bias."""
        clamped_pos = max(1, min(20, int(historical_pos)))
        propensity = self._cfg.position_propensity_decay ** (clamped_pos - 1)
        raw_ips = 1.0 / max(0.35, propensity)
        return 1.0 + 0.14 * math.log(raw_ips)

    def calibrate_and_rank(
        self,
        candidates: Iterable[MatchCandidate],
        hazmat_summary: HazmatFilterSummary | None = None,
        override_temperature: float | None = None,
        enable_ips_debias: bool = True,
        calibration_version: CalibrationVersion | None = None,
        scope_decider: "Callable[[CalibrationVersion | None, str, str, str], ScopeCalibrationDecision] | None" = None,
    ) -> CalibrationOutcome:
        """Fuse channels via RRF + rank quantile (TRAP-50), calibrate probs & reject OOD (TRAP-44).

        When ``calibration_version``/``scope_decider`` are supplied, each candidate's
        calibrated confidence uses the warehouse-review temperature of its narrowest
        adequately-supported scope, and is capped for borrowed broader scopes. An
        uncalibratable candidate falls back to raw confidence with explicit reason
        codes instead of a silently over-confident number.
        """
        cand_list = list(candidates)
        temp = max(0.25, float(override_temperature if override_temperature is not None else self._cfg.temperature))
        if not cand_list:
            return CalibrationOutcome(
                ranked_items=(),
                ood_rejected=True,
                ood_energy=0.0,
                ood_reason="NO_IN_DOMAIN_CANDIDATES",
                temperature_used=temp,
            )

        lex_ranks, lex_quants = _rank_quantile_map(
            [(c.item.sku_code, c.scores.lexical_bm25) for c in cand_list]
        )
        cas_ranks, cas_quants = _rank_quantile_map(
            [(c.item.sku_code, c.scores.cas_exact_score) for c in cand_list]
        )
        pur_ranks, pur_quants = _rank_quantile_map(
            [(c.item.sku_code, c.scores.purity_compat_score) for c in cand_list]
        )

        w_sum = self._cfg.lexical_weight + self._cfg.cas_weight + self._cfg.purity_weight
        w_lex = self._cfg.lexical_weight / w_sum
        w_cas = self._cfg.cas_weight / w_sum
        w_pur = self._cfg.purity_weight / w_sum

        scored_rows: list[tuple[float, float, float, float, float, MatchCandidate]] = []
        max_coverage = 0.0
        max_cas_exact = 0.0

        for cand in cand_list:
            sku = cand.item.sku_code
            max_coverage = max(max_coverage, cand.scores.query_coverage)
            max_cas_exact = max(max_cas_exact, cand.scores.cas_exact_score)

            rrf_lex = (1.0 / (self._cfg.rrf_k + lex_ranks[sku])) if cand.scores.lexical_bm25 > 0.0 else 0.0
            rrf_cas = (1.0 / (self._cfg.rrf_k + cas_ranks[sku])) if cand.scores.cas_exact_score > 0.0 else 0.0
            rrf_pur = (1.0 / (self._cfg.rrf_k + pur_ranks[sku])) if cand.scores.purity_compat_score > 0.0 else 0.0

            rrf_total = (w_lex * rrf_lex + w_cas * rrf_cas + w_pur * rrf_pur) * (self._cfg.rrf_k + 1.0)
            quant_total = (
                w_lex * lex_quants[sku]
                + w_cas * cas_quants[sku]
                + w_pur * pur_quants[sku]
            )
            ips_factor = self._ips_weight(cand.item.historical_pos) if enable_ips_debias else 1.0
            blended_signal = (0.55 * rrf_total + 0.45 * quant_total) * ips_factor

            evidence_strength = (
                0.55 * cand.scores.query_coverage
                + 0.30 * cand.scores.purity_compat_score
                + 0.45 * cand.scores.cas_exact_score
            )
            raw_logit = 5.4 * (0.50 * blended_signal + 0.50 * evidence_strength - 0.38)
            raw_conf = _sigmoid(raw_logit)

            scored_rows.append(
                (blended_signal, rrf_total, quant_total, ips_factor, raw_conf, cand)
            )

        scored_rows.sort(key=lambda row: (-row[0], row[5].item.sku_code))

        best_blended = scored_rows[0][0]
        ood_energy = min(1.0, 0.50 * max_coverage + 0.30 * max_cas_exact + 0.20 * min(1.0, best_blended))
        if (
            max_cas_exact <= 0.0
            and (
                max_coverage < self._cfg.min_coverage_for_in_domain
                or ood_energy < self._cfg.ood_energy_threshold
            )
        ):
            return CalibrationOutcome(
                ranked_items=(),
                ood_rejected=True,
                ood_energy=ood_energy,
                ood_reason=f"OOD_LOW_DOMAIN_ENERGY:{ood_energy:.3f}<{self._cfg.ood_energy_threshold:.3f}",
                temperature_used=temp,
            )

        ranked_output: list[CalibratedReagentRank] = []
        for pos, (blended, rrf_s, quant_s, ips_f, raw_c, cand) in enumerate(scored_rows, start=1):
            evidence_strength = (
                0.55 * cand.scores.query_coverage
                + 0.30 * cand.scores.purity_compat_score
                + 0.45 * cand.scores.cas_exact_score
            )
            raw_logit = 5.4 * (0.50 * blended + 0.50 * evidence_strength - 0.38)
            cal_c = _sigmoid(raw_logit / temp)
            calibration_scope = ""
            calibration_codes: tuple[str, ...] = ()
            calibration_version_no = 0
            if scope_decider is not None:
                scope_decision = scope_decider(
                    calibration_version,
                    cand.item.sku_code,
                    cand.item.cas_number,
                    cand.item.hazmat_tier,
                )
                calibration_codes = scope_decision.reason_codes
                if scope_decision.calibrated:
                    calibration_version_no = scope_decision.version
                    calibration_scope = f"{scope_decision.scope_level}:{scope_decision.scope_key}"
                    scoped_temp = max(0.25, float(scope_decision.temperature))
                    cal_c = min(
                        _sigmoid(raw_logit / scoped_temp),
                        float(scope_decision.confidence_cap),
                    )
                else:
                    # No adequately supported scope: expose raw confidence but label it
                    # uncalibrated so callers never mistake it for a calibrated probability.
                    cal_c = raw_c
                    calibration_codes = tuple(
                        code for code in scope_decision.reason_codes
                    ) + ("UNCALIBRATED_FALLBACK",)
            decision = hazmat_summary.decision_for(cand.item.sku_code) if hazmat_summary else None
            ranked_output.append(
                CalibratedReagentRank(
                    rank=pos,
                    sku_code=cand.item.sku_code,
                    cas_number=cand.item.cas_number,
                    canonical_name=cand.item.canonical_name,
                    purity_grade=cand.item.purity_grade,
                    hazmat_tier=cand.item.hazmat_tier,
                    rrf_fusion_score=rrf_s,
                    quantile_fusion_score=quant_s,
                    ips_debias_factor=ips_f,
                    raw_confidence=raw_c,
                    calibrated_confidence=cal_c,
                    approval_level=decision.approval_level if decision else "LAB_SELF_CHECK",
                    requires_dual_approval=decision.requires_dual_approval if decision else False,
                    raw_logit=raw_logit,
                    calibration_version=calibration_version_no,
                    calibration_scope=calibration_scope,
                    calibration_reason_codes=calibration_codes,
                )
            )

        return CalibrationOutcome(
            ranked_items=tuple(ranked_output),
            ood_rejected=False,
            ood_energy=ood_energy,
            ood_reason="",
            temperature_used=temp,
            calibration_version=int(calibration_version.version) if calibration_version else 0,
        )
