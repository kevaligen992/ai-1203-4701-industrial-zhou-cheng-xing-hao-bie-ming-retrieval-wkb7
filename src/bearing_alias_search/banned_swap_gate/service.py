"""Banned bearing swap gate.

Combines the original duplicate-key conflict arbitration (TRAP-14) and scene
guards with an append-only ruling lifecycle ledger:

* late-arriving withdrawals take effect at a stated instant and voided rules
  can no longer be cited by current conclusions (TRAP-61);
* batch imports are idempotent: an interrupted batch retried with the same
  batch id never double-books a ruling (TRAP-62);
* later supplementary evidence can never overwrite an issued ruling or its
  original basis — conflicting evidence is quarantined, while independent
  rulings in the same batch still land, so the whole batch is never shelved
  (TRAP-63);
* every gate verdict carries the exact basis it cites (TRAP-64).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bearing_alias_search.banned_swap_gate.contracts import (
    BATCH_REPLAY_CODE,
    BannedSwapRule,
    BlockedCandidateNotice,
    CandidateDecision,
    DecisionBasis,
    EVIDENCE_QUARANTINED_CODE,
    GateEvaluationResult,
    QUARANTINE_HOLD_CODE,
    QuarantinedRuleRecord,
    RuleConflictRecord,
    RuleImportReport,
    RULING_WITHDRAWN_CODE,
    RulingLifecycleError,
    WithdrawalRecord,
)
from bearing_alias_search.catalog_db import BearingCatalogDB, atomic_write_json, stable_digest
from bearing_alias_search.load_compat_scorer.contracts import ScoredBearingCandidate


PRECISION_ORDER = {"P0": 0, "P6": 1, "P5": 2, "P4": 3, "P4A": 3, "P4S": 4, "SP": 4, "ABEC7": 3, "UP": 5}
CLEARANCE_ORDER = {"C2": 0, "CN": 1, "CM": 2, "C3": 2, "C3HT": 3, "C4": 4, "C5": 5}
DECISION_SEVERITY = {"BLOCK": 3, "WARN": 2, "ALLOW": 1}

FAR_PAST = "1970-01-01T00:00:00Z"
FAR_FUTURE = "9999-12-31T23:59:59Z"


def parse_iso_utc(timestamp_text: str) -> datetime:
    normalized = timestamp_text.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _rule_from_row(row: Any) -> BannedSwapRule:
    return BannedSwapRule(
        source_code=row["source_code"],
        target_code=row["target_code"],
        scene=row["scene"],
        decision=row["decision"],
        max_temp_c=int(row["max_temp_c"]),
        standard=row["standard"],
        reason=row["reason"],
        evidence_ref=row["evidence_ref"] or "",
        effective_from=row["effective_from"] or FAR_PAST,
        effective_to=row["effective_to"] or FAR_FUTURE,
    )


class BannedSwapGateService:
    """Enforces industrial swap bans with an append-only ruling/withdrawal ledger."""

    def __init__(
        self,
        db: BearingCatalogDB,
        standards_matrix: dict[str, Any] | None = None,
    ) -> None:
        self._db = db
        matrix = standards_matrix or {}
        self._scene_policies: dict[str, dict[str, Any]] = matrix.get("scene_policies") or {}
        self._authority_rank: dict[str, int] = matrix.get("standard_authority_rank") or {
            "ISO": 4,
            "DIN": 3,
            "JIS": 2,
            "GB": 1,
        }

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _now_iso(self) -> str:
        return self._now().strftime("%Y-%m-%dT%H:%M:%SZ")

    # ------------------------------------------------------------------ rules

    def _rule_priority_tuple(self, rule: BannedSwapRule) -> tuple[int, int, int]:
        decision_score = DECISION_SEVERITY.get(rule.decision.upper(), 0)
        auth_score = self._authority_rank.get(rule.standard.upper(), 0)
        temp_strictness = -int(rule.max_temp_c)
        return (decision_score, auth_score, temp_strictness)

    def _values_conflict(self, left: BannedSwapRule, right: BannedSwapRule) -> bool:
        return (
            left.decision.upper() != right.decision.upper()
            or int(left.max_temp_c) != int(right.max_temp_c)
        )

    def _arbitrate_duplicate(self, existing: BannedSwapRule, incoming: BannedSwapRule) -> tuple[BannedSwapRule, BannedSwapRule, str]:
        """Choose winning rule deterministically on duplicate business key conflict (TRAP-14)."""
        left_rank = self._rule_priority_tuple(existing)
        right_rank = self._rule_priority_tuple(incoming)
        if right_rank > left_rank:
            winner, loser = incoming, existing
        else:
            winner, loser = existing, incoming
        reason = (
            f"Retained {winner.standard}/{winner.decision} (max_temp={winner.max_temp_c}C) "
            f"over {loser.standard}/{loser.decision} (max_temp={loser.max_temp_c}C): "
            "stricter block decision and higher standard authority take precedence"
        )
        return winner, loser, reason

    def _append_event(
        self,
        conn: Any,
        event_type: str,
        rule: BannedSwapRule,
        batch_id: str,
        evidence_ref: str,
        event_time: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        payload = rule.to_dict()
        if extra:
            payload = {**payload, **extra}
        conn.execute(
            """
            INSERT OR IGNORE INTO swap_rule_events
            (event_type, rule_key, batch_id, evidence_ref, payload_json, event_time)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                rule.rule_key,
                batch_id,
                evidence_ref,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                event_time,
            ),
        )

    def _quarantine(
        self,
        conn: Any,
        rule: BannedSwapRule,
        batch_id: str,
        evidence_ref: str,
        reason_code: str,
        reason_detail: str,
        now_iso: str,
        originating_quarantine_id: int | None = None,
    ) -> QuarantinedRuleRecord:
        self._append_event(
            conn,
            "QUARANTINED",
            rule,
            batch_id,
            evidence_ref,
            now_iso,
            {"reason_code": reason_code, "reason_detail": reason_detail},
        )
        if originating_quarantine_id is not None:
            conn.execute(
                """
                UPDATE swap_rule_quarantine
                SET batch_id = ?, evidence_ref = ?, payload_json = ?, reason_code = ?,
                    reason_detail = ?, status = 'PENDING', recorded_at = ?
                WHERE quarantine_id = ?
                """,
                (
                    batch_id,
                    evidence_ref,
                    json.dumps(rule.to_dict(), ensure_ascii=False, sort_keys=True),
                    reason_code,
                    reason_detail,
                    now_iso,
                    originating_quarantine_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM swap_rule_quarantine WHERE quarantine_id = ?",
                (originating_quarantine_id,),
            ).fetchone()
            return self._quarantine_record_from_row(row)
        cursor = conn.execute(
            """
            INSERT INTO swap_rule_quarantine
            (rule_key, batch_id, evidence_ref, payload_json, reason_code, reason_detail, status, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
            """,
            (
                rule.rule_key,
                batch_id,
                evidence_ref,
                json.dumps(rule.to_dict(), ensure_ascii=False, sort_keys=True),
                reason_code,
                reason_detail,
                now_iso,
            ),
        )
        return QuarantinedRuleRecord(
            quarantine_id=int(cursor.lastrowid),
            rule_key=rule.rule_key,
            batch_id=batch_id,
            evidence_ref=evidence_ref,
            reason_code=reason_code,
            reason_detail=reason_detail,
            status="PENDING",
            recorded_at=now_iso,
            rule=rule,
        )

    def import_rules(
        self,
        rules: list[BannedSwapRule],
        batch_id: str = "",
        evidence_ref: str = "",
        originating_quarantine_id: int | None = None,
    ) -> RuleImportReport:
        """Import a batch of swap rulings.

        Rulings already booked under the same batch id are never re-posted on
        retry (TRAP-62). Conflicting evidence arriving after a ruling was
        issued is quarantined instead of overwriting it; independent rulings
        in the batch still land (TRAP-63). Duplicate-key conflicts *inside*
        one batch keep the original TRAP-14 arbitration semantics.
        """
        now_iso = self._now_iso()
        resolved_batch = batch_id or f"BATCH-{now_iso}-{stable_digest([r.to_dict() for r in rules])[:10]}"
        payload_hash = stable_digest(
            {"rules": [r.to_dict() for r in rules], "evidence_ref": evidence_ref}
        )

        with self._db.transaction() as conn:
            batch_row = conn.execute(
                "SELECT * FROM swap_rule_batches WHERE batch_id = ?",
                (resolved_batch,),
            ).fetchone()
            if batch_row is not None:
                if batch_row["payload_hash"] != payload_hash:
                    raise RulingLifecycleError(
                        f"BATCH_PAYLOAD_MISMATCH: batch {resolved_batch} was already booked "
                        "with a different rule payload; resubmit under a new batch id"
                    )
                event_count = int(
                    conn.execute(
                        "SELECT COUNT(*) AS cnt FROM swap_rule_events WHERE batch_id = ?",
                        (resolved_batch,),
                    ).fetchone()["cnt"]
                )
                if event_count == 0:
                    raise RulingLifecycleError(
                        f"{BATCH_REPLAY_CODE}: batch {resolved_batch} is marked complete but has no events"
                    )
                replay_quarantine = [
                    self._quarantine_record_from_row(row)
                    for row in conn.execute(
                        "SELECT * FROM swap_rule_quarantine WHERE batch_id = ? ORDER BY quarantine_id ASC",
                        (resolved_batch,),
                    ).fetchall()
                ]
                replay_conflicts = [
                    RuleConflictRecord(
                        rule_key=row["rule_key"],
                        kept_standard=row["kept_standard"],
                        kept_decision=row["kept_decision"],
                        dropped_standard=row["dropped_standard"],
                        dropped_decision=row["dropped_decision"],
                        resolution_reason=row["resolution_reason"],
                        recorded_at=row["recorded_at"],
                    )
                    for row in conn.execute(
                        """
                        SELECT * FROM banned_swap_conflicts
                        WHERE payload_json LIKE ?
                        ORDER BY conflict_id ASC
                        """,
                        (f'%"{resolved_batch}"%',),
                    ).fetchall()
                ]
                return RuleImportReport(
                    imported_count=0,
                    conflict_count=int(batch_row["conflict_count"]),
                    conflicts=tuple(replay_conflicts),
                    quarantined_count=int(batch_row["quarantined_count"]),
                    skipped_duplicate_count=0,
                    replayed_count=event_count,
                    quarantined=tuple(replay_quarantine),
                    batch_id=resolved_batch,
                    idempotent_replay=True,
                )

            active_rows = conn.execute(
                "SELECT * FROM banned_swap_rules WHERE status = 'ACTIVE'"
            ).fetchall()
            known: dict[str, BannedSwapRule] = {row["rule_key"]: _rule_from_row(row) for row in active_rows}
            withdrawn_keys = {
                row["rule_key"]
                for row in conn.execute(
                    "SELECT rule_key FROM banned_swap_rules WHERE status = 'WITHDRAWN'"
                ).fetchall()
            }

            conflicts: list[RuleConflictRecord] = []
            quarantined: list[QuarantinedRuleRecord] = []
            imported = 0
            skipped_duplicate = 0

            # Stage 1: resolve duplicate business keys *within* this batch via
            # the deterministic TRAP-14 arbitration; losers are quarantined.
            staged: dict[str, BannedSwapRule] = {}
            staged_evidence: dict[str, str] = {}
            for incoming in rules:
                key = incoming.rule_key
                ref = evidence_ref or incoming.evidence_ref
                if key not in staged:
                    staged[key] = incoming
                    staged_evidence[key] = ref
                    continue
                existing_in_batch = staged[key]
                if not self._values_conflict(existing_in_batch, incoming):
                    skipped_duplicate += 1
                    continue
                winner, loser, resolution = self._arbitrate_duplicate(existing_in_batch, incoming)
                staged[key] = winner
                conflict_rec = RuleConflictRecord(
                    rule_key=key,
                    kept_standard=winner.standard.upper(),
                    kept_decision=winner.decision.upper(),
                    dropped_standard=loser.standard.upper(),
                    dropped_decision=loser.decision.upper(),
                    resolution_reason=resolution,
                    recorded_at=now_iso,
                )
                conflicts.append(conflict_rec)
                conn.execute(
                    """
                    INSERT INTO banned_swap_conflicts
                    (rule_key, kept_standard, kept_decision, dropped_standard, dropped_decision,
                     resolution_reason, payload_json, recorded_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key,
                        conflict_rec.kept_standard,
                        conflict_rec.kept_decision,
                        conflict_rec.dropped_standard,
                        conflict_rec.dropped_decision,
                        resolution,
                        json.dumps(
                            {
                                "batch_id": resolved_batch,
                                "kept": winner.to_dict(),
                                "dropped": loser.to_dict(),
                            },
                            ensure_ascii=False,
                        ),
                        now_iso,
                    ),
                )
                quarantined.append(
                    self._quarantine(
                        conn,
                        loser,
                        resolved_batch,
                        ref,
                        "INTRA_BATCH_ARBITRATION",
                        resolution,
                        now_iso,
                        originating_quarantine_id=originating_quarantine_id,
                    )
                )

            # Stage 2: stage winners against the immutable issued rulings.
            for key, incoming in staged.items():
                ref = staged_evidence[key]
                if key in known:
                    existing = known[key]
                    if self._values_conflict(existing, incoming):
                        detail = (
                            f"Issued ruling {existing.standard}/{existing.decision} "
                            f"(max_temp={existing.max_temp_c}C, evidence={existing.evidence_ref or 'n/a'}) "
                            "is immutable; supplementary evidence cannot overwrite it and is held for review"
                        )
                        quarantined.append(
                            self._quarantine(
                                conn,
                                incoming,
                                resolved_batch,
                                ref,
                                EVIDENCE_QUARANTINED_CODE,
                                detail,
                                now_iso,
                                originating_quarantine_id=originating_quarantine_id,
                            )
                        )
                        continue
                    skipped_duplicate += 1
                    continue
                if key in withdrawn_keys:
                    # A withdrawn ruling may be re-issued as a fresh current
                    # state, but the old row's withdrawal columns and the
                    # append-only event ledger keep the full history.
                    incoming_note = "REISSUED_AFTER_WITHDRAWAL"
                else:
                    incoming_note = "INITIAL_INSERT"
                known[key] = incoming
                conn.execute(
                    """
                    INSERT OR REPLACE INTO banned_swap_rules
                    (rule_key, source_code, target_code, scene, decision, max_temp_c, standard, reason,
                     arbitration_note, status, effective_from, effective_to, evidence_ref, issued_at, batch_id,
                     withdrawn_at, withdrawal_reason, withdrawal_ref)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, NULL, NULL, NULL)
                    """,
                    (
                        key,
                        incoming.source_code.upper(),
                        incoming.target_code.upper(),
                        incoming.scene.lower(),
                        incoming.decision.upper(),
                        int(incoming.max_temp_c),
                        incoming.standard.upper(),
                        incoming.reason,
                        incoming_note,
                        incoming.effective_from or FAR_PAST,
                        incoming.effective_to or FAR_FUTURE,
                        ref,
                        now_iso,
                        resolved_batch,
                    ),
                )
                self._append_event(conn, "ISSUED", incoming, resolved_batch, ref, now_iso)
                imported += 1

            conn.execute(
                """
                INSERT INTO swap_rule_batches
                (batch_id, payload_hash, status, total_count, issued_count, conflict_count,
                 quarantined_count, skipped_duplicate_count, replayed_count, received_at, completed_at)
                VALUES (?, ?, 'COMPLETED', ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    resolved_batch,
                    payload_hash,
                    len(rules),
                    imported,
                    len(conflicts),
                    len(quarantined),
                    skipped_duplicate,
                    now_iso,
                    now_iso,
                ),
            )

        return RuleImportReport(
            imported_count=imported,
            conflict_count=len(conflicts),
            conflicts=tuple(conflicts),
            quarantined_count=len(quarantined),
            skipped_duplicate_count=skipped_duplicate,
            replayed_count=0,
            quarantined=tuple(quarantined),
            batch_id=resolved_batch,
            idempotent_replay=False,
        )

    # ------------------------------------------------------------ quarantine

    def _quarantine_record_from_row(self, row: Any) -> QuarantinedRuleRecord:
        rule_payload = json.loads(row["payload_json"])
        rule = BannedSwapRule(
            source_code=rule_payload["source_code"],
            target_code=rule_payload["target_code"],
            scene=rule_payload["scene"],
            decision=rule_payload["decision"],
            max_temp_c=int(rule_payload["max_temp_c"]),
            standard=rule_payload["standard"],
            reason=rule_payload["reason"],
            evidence_ref=rule_payload.get("evidence_ref", ""),
            effective_from=rule_payload.get("effective_from", FAR_PAST),
            effective_to=rule_payload.get("effective_to", FAR_FUTURE),
        )
        return QuarantinedRuleRecord(
            quarantine_id=int(row["quarantine_id"]),
            rule_key=row["rule_key"],
            batch_id=row["batch_id"],
            evidence_ref=row["evidence_ref"],
            reason_code=row["reason_code"],
            reason_detail=row["reason_detail"],
            status=row["status"],
            recorded_at=row["recorded_at"],
            rule=rule,
        )

    def list_quarantine(self, status: str = "") -> list[QuarantinedRuleRecord]:
        with self._db.transaction() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM swap_rule_quarantine WHERE status = ? ORDER BY quarantine_id ASC",
                    (status.upper(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM swap_rule_quarantine ORDER BY quarantine_id ASC"
                ).fetchall()
        return [self._quarantine_record_from_row(row) for row in rows]

    def release_quarantined(
        self,
        quarantine_id: int,
        review_batch_id: str = "",
        review_evidence_ref: str = "",
    ) -> RuleImportReport:
        """Promote held evidence through the same immutable-ruling import path.

        If the active ruling still conflicts, the evidence stays quarantined
        rather than forcing an override (TRAP-63).
        """
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM swap_rule_quarantine WHERE quarantine_id = ?",
                (int(quarantine_id),),
            ).fetchone()
            if row is None:
                raise RulingLifecycleError(f"Unknown quarantine_id: {quarantine_id}")
            if row["status"] != "PENDING":
                raise RulingLifecycleError(
                    f"{QUARANTINE_HOLD_CODE}: quarantine record {quarantine_id} is already {row['status']}"
                )
            record = self._quarantine_record_from_row(row)
        batch_id = review_batch_id or f"REVIEW-Q{quarantine_id}-{self._now_iso()}"
        report = self.import_rules(
            [record.rule],
            batch_id=batch_id,
            evidence_ref=review_evidence_ref or record.evidence_ref,
            originating_quarantine_id=quarantine_id,
        )
        still_held = any(item.quarantine_id == quarantine_id for item in report.quarantined)
        if not still_held and report.imported_count == 1:
            with self._db.transaction() as conn:
                conn.execute(
                    "UPDATE swap_rule_quarantine SET status = 'RELEASED', reviewed_at = ? WHERE quarantine_id = ?",
                    (self._now_iso(), int(quarantine_id)),
                )
        return report

    # ------------------------------------------------------------- withdrawal

    def withdraw_rule(
        self,
        rule_key: str,
        withdrawal_ref: str,
        reason: str,
        effective_at: str = "",
    ) -> WithdrawalRecord:
        """Retire an issued ruling; the withdrawal takes effect at ``effective_at``.

        The original ruling row and its ISSUED event stay untouched for
        historical traceability, while current evaluations stop citing the
        voided basis once the withdrawal instant is reached (TRAP-61).
        """
        now_iso = self._now_iso()
        effective_text = effective_at or now_iso
        effective_dt = parse_iso_utc(effective_text)
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM banned_swap_rules WHERE rule_key = ?",
                (rule_key,),
            ).fetchone()
            if row is None:
                raise RulingLifecycleError(f"Unknown ruling rule_key: {rule_key}")
            if row["status"] == "WITHDRAWN":
                raise RulingLifecycleError(
                    f"Ruling {rule_key} was already withdrawn at {row['withdrawn_at']}"
                )
            rule = _rule_from_row(row)
            conn.execute(
                """
                UPDATE banned_swap_rules
                SET status = 'WITHDRAWN', effective_to = ?, withdrawn_at = ?,
                    withdrawal_reason = ?, withdrawal_ref = ?
                WHERE rule_key = ?
                """,
                (
                    effective_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    now_iso,
                    reason,
                    withdrawal_ref,
                    rule_key,
                ),
            )
            self._append_event(
                conn,
                "WITHDRAWN",
                rule,
                f"WD-{rule_key}",
                withdrawal_ref,
                now_iso,
                {
                    "withdrawal_ref": withdrawal_ref,
                    "withdrawal_reason": reason,
                    "effective_at": effective_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
        return WithdrawalRecord(
            rule_key=rule_key,
            withdrawal_ref=withdrawal_ref,
            reason=reason,
            effective_at=effective_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            recorded_at=now_iso,
        )

    def list_withdrawals(self) -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT rule_key, standard, decision, reason, evidence_ref, issued_at, batch_id,
                       withdrawn_at, withdrawal_reason, withdrawal_ref, effective_from, effective_to
                FROM banned_swap_rules
                WHERE status = 'WITHDRAWN'
                ORDER BY withdrawn_at ASC, rule_key ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def list_rule_events(self, rule_key: str = "") -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            if rule_key:
                rows = conn.execute(
                    "SELECT * FROM swap_rule_events WHERE rule_key = ? ORDER BY event_id ASC",
                    (rule_key,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM swap_rule_events ORDER BY event_id ASC"
                ).fetchall()
        return [
            {
                "event_id": int(row["event_id"]),
                "event_type": row["event_type"],
                "rule_key": row["rule_key"],
                "batch_id": row["batch_id"],
                "evidence_ref": row["evidence_ref"],
                "event_time": row["event_time"],
                "payload": json.loads(row["payload_json"]),
            }
            for row in rows
        ]

    def list_batches(self) -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM swap_rule_batches ORDER BY received_at ASC, batch_id ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    # --------------------------------------------------------------- conflicts

    def list_conflicts(self) -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM banned_swap_conflicts ORDER BY conflict_id ASC"
            ).fetchall()
        return [
            {
                "conflict_id": int(row["conflict_id"]),
                "rule_key": row["rule_key"],
                "kept_standard": row["kept_standard"],
                "kept_decision": row["kept_decision"],
                "dropped_standard": row["dropped_standard"],
                "dropped_decision": row["dropped_decision"],
                "resolution_reason": row["resolution_reason"],
                "details": json.loads(row["payload_json"]),
                "recorded_at": row["recorded_at"],
            }
            for row in rows
        ]

    def export_conflicts_json(self, output_path: str | Path) -> Path:
        conflicts = self.list_conflicts()
        return atomic_write_json(
            Path(output_path),
            {"conflict_count": len(conflicts), "conflicts": conflicts},
        )

    # -------------------------------------------------------------- evaluation

    def _load_scene_rules(self, scene: str, as_of: datetime | None = None) -> list[BannedSwapRule]:
        """Load BLOCK/ALLOW rules effective at ``as_of`` (half-open windows).

        Point-in-time queries reconstruct the ruling state from lifecycle
        columns: a rule withdrawn at ``t`` still blocks evaluations dated
        before ``t`` and never blocks evaluations dated at/after ``t``.
        """
        point = as_of or self._now()
        point_text = point.strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT * FROM banned_swap_rules
                WHERE scene = ?
                  AND effective_from <= ? AND effective_to > ?
                ORDER BY rule_key ASC
                """,
                (scene.lower(), point_text, point_text),
            ).fetchall()
        return [_rule_from_row(row) for row in rows]

    def _load_withdrawn_notes(self, scene: str, as_of: datetime) -> dict[str, dict[str, Any]]:
        """Withdrawn BLOCK rules whose withdrawal is already effective at ``as_of``."""
        point_text = as_of.strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT * FROM banned_swap_rules
                WHERE scene = ? AND status = 'WITHDRAWN' AND effective_to <= ?
                ORDER BY rule_key ASC
                """,
                (scene.lower(), point_text),
            ).fetchall()
        notes: dict[str, dict[str, Any]] = {}
        for row in rows:
            if row["decision"].upper() != "BLOCK":
                continue
            notes[row["rule_key"]] = {
                "rule_key": row["rule_key"],
                "standard": row["standard"],
                "reason": row["reason"],
                "evidence_ref": row["evidence_ref"] or "",
                "withdrawal_ref": row["withdrawal_ref"] or "",
                "withdrawal_reason": row["withdrawal_reason"] or "",
                "withdrawn_at": row["withdrawn_at"] or "",
                "effective_to": row["effective_to"],
            }
        return notes

    def _check_scene_policy(self, candidate: ScoredBearingCandidate, scene: str) -> str | None:
        policy = self._scene_policies.get(scene.lower())
        if not policy:
            return None
        sku = candidate.sku
        min_temp = policy.get("min_temp_c")
        if min_temp is not None and sku.max_temp_c < int(min_temp):
            return f"Scene {scene} requires >= {min_temp}C thermal rating, but {sku.canonical_code} is limited to {sku.max_temp_c}C"
        forbidden_seals = {s.upper() for s in policy.get("forbidden_seals", [])}
        if sku.seal.upper() in forbidden_seals:
            return f"Scene {scene} prohibits seal {sku.seal} on {sku.canonical_code}"
        forbidden_cages = {c.upper() for c in policy.get("forbidden_cages", [])}
        if sku.cage.upper() in forbidden_cages:
            return f"Scene {scene} prohibits cage {sku.cage} on {sku.canonical_code}"
        forbidden_clearances = {cl.upper() for cl in policy.get("forbidden_clearances", [])}
        if sku.clearance.upper() in forbidden_clearances:
            return f"Scene {scene} prohibits clearance {sku.clearance} on {sku.canonical_code}"
        min_prec = policy.get("min_precision_rank")
        if min_prec is not None:
            actual_rank = PRECISION_ORDER.get(sku.precision_grade.upper(), 0)
            if actual_rank < int(min_prec):
                return f"Scene {scene} requires precision rank >= {min_prec}, got {sku.precision_grade}"
        req_clearance = policy.get("required_min_clearance")
        if req_clearance:
            if CLEARANCE_ORDER.get(sku.clearance.upper(), 0) < CLEARANCE_ORDER.get(req_clearance.upper(), 0):
                return f"Scene {scene} requires minimum clearance {req_clearance}, got {sku.clearance}"
        return None

    def evaluate_candidates(
        self,
        candidates: tuple[ScoredBearingCandidate, ...] | list[ScoredBearingCandidate],
        scene: str,
        source_hint: str = "",
        as_of: str = "",
    ) -> GateEvaluationResult:
        """Filter candidates against active bans and scene guards, citing a basis per verdict."""
        scene_norm = scene.lower()
        point = parse_iso_utc(as_of) if as_of else self._now()
        rules = self._load_scene_rules(scene_norm, point)
        withdrawn_notes = self._load_withdrawn_notes(scene_norm, point)
        approved: list[ScoredBearingCandidate] = []
        blocked: list[BlockedCandidateNotice] = []
        decisions: list[CandidateDecision] = []
        source_upper = source_hint.upper()

        for cand in candidates:
            target_upper = cand.sku.canonical_code.upper()
            matched_rule: BannedSwapRule | None = None
            for rule in rules:
                if rule.decision.upper() != "BLOCK":
                    continue
                if rule.target_code.upper() == target_upper and self._source_matches(
                    rule.source_code.upper(), source_upper
                ):
                    matched_rule = rule
                    break
            if matched_rule is not None:
                notice = BlockedCandidateNotice(
                    sku_id=cand.sku.sku_id,
                    canonical_code=cand.sku.canonical_code,
                    scene=scene_norm,
                    block_source=f"EXPLICIT_RULE:{matched_rule.rule_key}",
                    reason=matched_rule.reason,
                )
                blocked.append(notice)
                decisions.append(
                    CandidateDecision(
                        sku_id=cand.sku.sku_id,
                        canonical_code=cand.sku.canonical_code,
                        scene=scene_norm,
                        verdict="BLOCKED",
                        basis=DecisionBasis(
                            basis_type="EXPLICIT_RULE",
                            source=f"EXPLICIT_RULE:{matched_rule.rule_key}",
                            detail=matched_rule.reason,
                            rule_key=matched_rule.rule_key,
                            standard=matched_rule.standard.upper(),
                            evidence_ref=matched_rule.evidence_ref,
                        ),
                    )
                )
                continue
            policy_violation = self._check_scene_policy(cand, scene_norm)
            if policy_violation is not None:
                blocked.append(
                    BlockedCandidateNotice(
                        sku_id=cand.sku.sku_id,
                        canonical_code=cand.sku.canonical_code,
                        scene=scene_norm,
                        block_source=f"SCENE_POLICY:{scene_norm}",
                        reason=policy_violation,
                    )
                )
                decisions.append(
                    CandidateDecision(
                        sku_id=cand.sku.sku_id,
                        canonical_code=cand.sku.canonical_code,
                        scene=scene_norm,
                        verdict="BLOCKED",
                        basis=DecisionBasis(
                            basis_type="SCENE_POLICY",
                            source=f"SCENE_POLICY:{scene_norm}",
                            detail=policy_violation,
                        ),
                    )
                )
                continue

            approved.append(cand)
            withdrawn_key = self._match_withdrawn_key(withdrawn_notes, target_upper, source_upper)
            if withdrawn_key is not None:
                note = withdrawn_notes[withdrawn_key]
                withdrawn_basis = DecisionBasis(
                    basis_type="APPROVED_AFTER_WITHDRAWAL",
                    source=RULING_WITHDRAWN_CODE,
                    detail=(
                        f"Former ban {note['rule_key']} ({note['standard']}) was withdrawn at "
                        f"{note['effective_to']} via {note['withdrawal_ref']}: {note['withdrawal_reason']}. "
                        "The voided basis is no longer cited; substitute released subject to scene guards."
                    ),
                    rule_key=note["rule_key"],
                    standard=note["standard"],
                    evidence_ref=note["withdrawal_ref"],
                )
                decisions.append(
                    CandidateDecision(
                        sku_id=cand.sku.sku_id,
                        canonical_code=cand.sku.canonical_code,
                        scene=scene_norm,
                        verdict="APPROVED",
                        basis=withdrawn_basis,
                        withdrawn_notice=DecisionBasis(
                            basis_type="WITHDRAWN_RULE_NOTE",
                            source=RULING_WITHDRAWN_CODE,
                            detail=(
                                f"Original ban reason kept for audit: {note['reason']} "
                                f"(evidence {note['evidence_ref'] or 'n/a'})"
                            ),
                            rule_key=note["rule_key"],
                            standard=note["standard"],
                            evidence_ref=note["evidence_ref"],
                        ),
                    )
                )
            else:
                decisions.append(
                    CandidateDecision(
                        sku_id=cand.sku.sku_id,
                        canonical_code=cand.sku.canonical_code,
                        scene=scene_norm,
                        verdict="APPROVED",
                        basis=DecisionBasis(
                            basis_type="GENERAL_ELIGIBILITY",
                            source=f"SCENE_POLICY:{scene_norm}",
                            detail=(
                                "No active explicit ban for this source/target/scene and the "
                                "candidate passes every thermal, seal, cage, clearance and precision guard"
                            ),
                        ),
                    )
                )

        conflict_count = len(self.list_conflicts())
        return GateEvaluationResult(
            scene=scene_norm,
            approved=tuple(approved),
            blocked=tuple(blocked),
            active_conflict_count=conflict_count,
            decisions=tuple(decisions),
            evaluated_as_of=point.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )

    @staticmethod
    def _source_matches(rule_source_upper: str, source_upper: str) -> bool:
        """Match an explicit rule to a query hint on either the full code or base series."""
        if not source_upper:
            return True
        if rule_source_upper == source_upper:
            return True
        # The query hint is often the canonical base series (e.g. "22212") while
        # the rule cites the fully suffixed source code (e.g. "22212E/C3").
        return source_upper in rule_source_upper or rule_source_upper in source_upper

    def _match_withdrawn_key(
        self,
        notes: dict[str, dict[str, Any]],
        target_upper: str,
        source_upper: str,
    ) -> str | None:
        for key in notes:
            left, scene_part = key.split("@", 1)
            source_code, target_code = left.split("=>", 1)
            if target_code.upper() == target_upper and self._source_matches(
                source_code.upper(), source_upper
            ):
                return key
        return None
