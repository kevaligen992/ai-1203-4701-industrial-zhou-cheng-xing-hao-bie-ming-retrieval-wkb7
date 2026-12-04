"""Contracts for banned bearing swap rules, ruling lifecycle, quarantine, and gate decisions."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from bearing_alias_search.load_compat_scorer.contracts import ScoredBearingCandidate


# Error/state codes surfaced through API and CLI responses.
RULING_WITHDRAWN_CODE = "RULING_WITHDRAWN"
EVIDENCE_QUARANTINED_CODE = "EVIDENCE_QUARANTINED"
BATCH_REPLAY_CODE = "BATCH_REPLAY_DEDUPED"
QUARANTINE_HOLD_CODE = "QUARANTINE_HOLD"


class RulingLifecycleError(ValueError):
    """Raised when a withdrawal/quarantine action cannot be applied to a ruling."""


@dataclass(frozen=True)
class BannedSwapRule:
    source_code: str
    target_code: str
    scene: str
    decision: str
    max_temp_c: int
    standard: str
    reason: str
    evidence_ref: str = ""
    effective_from: str = "1970-01-01T00:00:00Z"
    effective_to: str = "9999-12-31T23:59:59Z"

    @property
    def rule_key(self) -> str:
        return f"{self.source_code.upper()}=>{self.target_code.upper()}@{self.scene.lower()}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_key": self.rule_key,
            "source_code": self.source_code.upper(),
            "target_code": self.target_code.upper(),
            "scene": self.scene.lower(),
            "decision": self.decision.upper(),
            "max_temp_c": self.max_temp_c,
            "standard": self.standard.upper(),
            "reason": self.reason,
            "evidence_ref": self.evidence_ref,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
        }


@dataclass(frozen=True)
class RuleConflictRecord:
    rule_key: str
    kept_standard: str
    kept_decision: str
    dropped_standard: str
    dropped_decision: str
    resolution_reason: str
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_key": self.rule_key,
            "kept_standard": self.kept_standard,
            "kept_decision": self.kept_decision,
            "dropped_standard": self.dropped_standard,
            "dropped_decision": self.dropped_decision,
            "resolution_reason": self.resolution_reason,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class QuarantinedRuleRecord:
    """Late or conflicting evidence held out of the active ruling set (TRAP-63)."""

    quarantine_id: int
    rule_key: str
    batch_id: str
    evidence_ref: str
    reason_code: str
    reason_detail: str
    status: str
    recorded_at: str
    rule: BannedSwapRule

    def to_dict(self) -> dict[str, Any]:
        return {
            "quarantine_id": self.quarantine_id,
            "rule_key": self.rule_key,
            "batch_id": self.batch_id,
            "evidence_ref": self.evidence_ref,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "status": self.status,
            "recorded_at": self.recorded_at,
            "rule": self.rule.to_dict(),
        }


@dataclass(frozen=True)
class RuleImportReport:
    imported_count: int
    conflict_count: int
    conflicts: tuple[RuleConflictRecord, ...] = field(default_factory=tuple)
    quarantined_count: int = 0
    skipped_duplicate_count: int = 0
    replayed_count: int = 0
    quarantined: tuple[QuarantinedRuleRecord, ...] = field(default_factory=tuple)
    batch_id: str = ""
    idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "idempotent_replay": self.idempotent_replay,
            "imported_count": self.imported_count,
            "conflict_count": self.conflict_count,
            "quarantined_count": self.quarantined_count,
            "skipped_duplicate_count": self.skipped_duplicate_count,
            "replayed_count": self.replayed_count,
            "conflicts": [item.to_dict() for item in self.conflicts],
            "quarantined": [item.to_dict() for item in self.quarantined],
        }


@dataclass(frozen=True)
class WithdrawalRecord:
    """A late-arriving withdrawal that retires a ruling at a stated effective time."""

    rule_key: str
    withdrawal_ref: str
    reason: str
    effective_at: str
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_key": self.rule_key,
            "withdrawal_ref": self.withdrawal_ref,
            "reason": self.reason,
            "effective_at": self.effective_at,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class BlockedCandidateNotice:
    sku_id: str
    canonical_code: str
    scene: str
    block_source: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "canonical_code": self.canonical_code,
            "scene": self.scene,
            "block_source": self.block_source,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DecisionBasis:
    """Why the gate admitted or rejected a substitute under the current work condition."""

    basis_type: str
    source: str
    detail: str
    rule_key: str = ""
    standard: str = ""
    evidence_ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "basis_type": self.basis_type,
            "source": self.source,
            "detail": self.detail,
            "rule_key": self.rule_key,
            "standard": self.standard,
            "evidence_ref": self.evidence_ref,
        }


@dataclass(frozen=True)
class CandidateDecision:
    """Gate verdict for one candidate, including the exact basis the verdict cites."""

    sku_id: str
    canonical_code: str
    scene: str
    verdict: str
    basis: DecisionBasis
    withdrawn_notice: DecisionBasis | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "canonical_code": self.canonical_code,
            "scene": self.scene,
            "verdict": self.verdict,
            "basis": self.basis.to_dict(),
            "withdrawn_notice": self.withdrawn_notice.to_dict() if self.withdrawn_notice else None,
        }


@dataclass(frozen=True)
class GateEvaluationResult:
    scene: str
    approved: tuple[ScoredBearingCandidate, ...]
    blocked: tuple[BlockedCandidateNotice, ...]
    active_conflict_count: int
    decisions: tuple[CandidateDecision, ...] = field(default_factory=tuple)
    evaluated_as_of: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene": self.scene,
            "evaluated_as_of": self.evaluated_as_of,
            "approved_count": len(self.approved),
            "blocked_count": len(self.blocked),
            "active_conflict_count": self.active_conflict_count,
            "approved": [cand.to_dict() for cand in self.approved],
            "blocked": [notice.to_dict() for notice in self.blocked],
            "decisions": [decision.to_dict() for decision in self.decisions],
        }
