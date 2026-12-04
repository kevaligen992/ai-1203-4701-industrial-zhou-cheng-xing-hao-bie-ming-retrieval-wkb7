"""Tests for the banned-swap ruling lifecycle.

Covers late-arriving withdrawals (TRAP-61), idempotent interrupted-batch
retries (TRAP-62), immutable issued rulings with quarantined supplementary
evidence and partial-batch acceptance (TRAP-63), and per-candidate decision
bases including frozen historical traces (TRAP-64).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bearing_alias_search.banned_swap_gate.contracts import (
    BannedSwapRule,
    RulingLifecycleError,
)
from bearing_alias_search.banned_swap_gate.service import BannedSwapGateService
from bearing_alias_search.bearing_inverted.contracts import BearingSkuRecord
from bearing_alias_search.catalog_db import BearingCatalogDB
from bearing_alias_search.load_compat_scorer.contracts import (
    ChannelScoreBreakdown,
    ScoredBearingCandidate,
)


CONFIG_MATRIX = Path(__file__).resolve().parents[1] / "configs" / "standards_matrix.json"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = PROJECT_ROOT / "configs"
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


def _candidate(code: str, seal: str = "OPEN", cage: str = "E", max_temp: int = 200,
               precision: str = "P0", clearance: str = "C3") -> ScoredBearingCandidate:
    sku = BearingSkuRecord(
        sku_id=f"SKU-{code}",
        canonical_code=code,
        base_series=code.split("/")[0].rstrip("EK"),
        standard="ISO",
        brand="TEST",
        bearing_type="spherical_roller",
        bore_mm=60.0,
        outer_mm=110.0,
        width_mm=28.0,
        dynamic_load_kn=156.0,
        static_load_kn=166.0,
        max_temp_c=max_temp,
        precision_grade=precision,
        seal=seal,
        clearance=clearance,
        cage=cage,
        aliases=(),
        hist_avg_position=2,
        hist_clicks=100,
    )
    breakdown = ChannelScoreBreakdown(1, 1, 1, 1.0, 1.0, 1.0, 1.0, 1.0, 0.6, 1.5)
    return ScoredBearingCandidate(sku=sku, fused_score=0.9, debiased_score=1.0, breakdown=breakdown, matched_terms=())


def _block_rule(standard: str = "ISO", evidence: str = "E-1") -> BannedSwapRule:
    return BannedSwapRule(
        "22212E/C3", "22212EK/C3", "general_motor", "BLOCK", 200, standard,
        "Tapered bore mismatch without adapter sleeve", evidence_ref=evidence,
    )


class TestRulingLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BearingCatalogDB(Path(self._tmp.name) / "lifecycle.sqlite3")
        matrix = json.loads(CONFIG_MATRIX.read_text(encoding="utf-8"))
        self.gate = BannedSwapGateService(self.db, matrix)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------- TRAP-61

    def test_trap61_late_withdrawal_releases_candidate_and_cites_voided_basis(self) -> None:
        self.gate.import_rules([_block_rule()], batch_id="B1", evidence_ref="E-1")
        cyl = _candidate("22212E/C3")
        tap = _candidate("22212EK/C3")
        before = self.gate.evaluate_candidates([cyl, tap], scene="general_motor", source_hint="22212")
        self.assertEqual([b.canonical_code for b in before.blocked], ["22212EK/C3"])
        block_decision = next(d for d in before.decisions if d.canonical_code == "22212EK/C3")
        self.assertEqual(block_decision.verdict, "BLOCKED")
        self.assertEqual(block_decision.basis.basis_type, "EXPLICIT_RULE")
        self.assertEqual(block_decision.basis.evidence_ref, "E-1")

        withdrawal = self.gate.withdraw_rule(
            "22212E/C3=>22212EK/C3@general_motor",
            withdrawal_ref="WD-001",
            reason="Adapter sleeve now certified",
            effective_at="2026-11-20T00:00:00Z",
        )
        self.assertEqual(withdrawal.effective_at, "2026-11-20T00:00:00Z")

        after = self.gate.evaluate_candidates(
            [cyl, tap], scene="general_motor", source_hint="22212",
            as_of="2026-11-25T00:00:00Z",
        )
        self.assertIn("22212EK/C3", [c.sku.canonical_code for c in after.approved])
        release = next(d for d in after.decisions if d.canonical_code == "22212EK/C3")
        self.assertEqual(release.verdict, "APPROVED")
        self.assertEqual(release.basis.basis_type, "APPROVED_AFTER_WITHDRAWAL")
        self.assertEqual(release.basis.evidence_ref, "WD-001")
        self.assertIsNotNone(release.withdrawn_notice)
        self.assertEqual(release.withdrawn_notice.basis_type, "WITHDRAWN_RULE_NOTE")
        self.assertIn("Tapered bore", release.withdrawn_notice.detail)

    def test_trap61_point_in_time_query_before_withdrawal_still_blocks(self) -> None:
        self.gate.import_rules([_block_rule()], batch_id="B1")
        self.gate.withdraw_rule(
            "22212E/C3=>22212EK/C3@general_motor",
            withdrawal_ref="WD-001", reason="certified",
            effective_at="2026-11-20T00:00:00Z",
        )
        tap = _candidate("22212EK/C3")
        past = self.gate.evaluate_candidates(
            [tap], scene="general_motor", source_hint="22212",
            as_of="2026-11-10T00:00:00Z",
        )
        self.assertEqual([b.canonical_code for b in past.blocked], ["22212EK/C3"])
        future = self.gate.evaluate_candidates(
            [tap], scene="general_motor", source_hint="22212",
            as_of="2026-11-25T00:00:00Z",
        )
        self.assertEqual(future.blocked, ())

    def test_trap61_double_withdrawal_is_rejected_but_history_remains(self) -> None:
        self.gate.import_rules([_block_rule()], batch_id="B1")
        self.gate.withdraw_rule(
            "22212E/C3=>22212EK/C3@general_motor",
            withdrawal_ref="WD-001", reason="first",
        )
        with self.assertRaises(RulingLifecycleError):
            self.gate.withdraw_rule(
                "22212E/C3=>22212EK/C3@general_motor",
                withdrawal_ref="WD-002", reason="second",
            )
        withdrawals = self.gate.list_withdrawals()
        self.assertEqual(len(withdrawals), 1)
        self.assertEqual(withdrawals[0]["withdrawal_ref"], "WD-001")
        events = self.gate.list_rule_events("22212E/C3=>22212EK/C3@general_motor")
        self.assertEqual([e["event_type"] for e in events], ["ISSUED", "WITHDRAWN"])

    def test_trap61_withdraw_unknown_rule_raises(self) -> None:
        with self.assertRaises(RulingLifecycleError):
            self.gate.withdraw_rule("NOPE=>NOPE@general_motor", "WD-X", "missing")

    # ------------------------------------------------------------- TRAP-62

    def test_trap62_retried_batch_is_idempotent_and_never_double_books(self) -> None:
        rules = [_block_rule(evidence="E-1"), BannedSwapRule(
            "7010C/P4", "7010C/P0", "spindle_precision", "BLOCK", 120, "JIS",
            "Precision downgrade", evidence_ref="E-2",
        )]
        first = self.gate.import_rules(rules, batch_id="BATCH-A", evidence_ref="E-1")
        self.assertEqual(first.imported_count, 2)
        self.assertFalse(first.idempotent_replay)

        second = self.gate.import_rules(rules, batch_id="BATCH-A", evidence_ref="E-1")
        self.assertTrue(second.idempotent_replay)
        self.assertEqual(second.imported_count, 0)
        self.assertEqual(second.replayed_count, 2)

        with self.db.transaction() as conn:
            issued_rows = conn.execute(
                "SELECT COUNT(*) AS cnt FROM swap_rule_events WHERE event_type = 'ISSUED'"
            ).fetchone()
            rule_rows = conn.execute("SELECT COUNT(*) AS cnt FROM banned_swap_rules").fetchone()
        self.assertEqual(issued_rows["cnt"], 2)
        self.assertEqual(rule_rows["cnt"], 2)

        batches = self.gate.list_batches()
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]["batch_id"], "BATCH-A")

    def test_trap62_same_batch_id_with_different_payload_is_rejected(self) -> None:
        self.gate.import_rules([_block_rule()], batch_id="BATCH-A")
        with self.assertRaises(RulingLifecycleError):
            self.gate.import_rules(
                [BannedSwapRule("A", "B", "general_motor", "BLOCK", 100, "ISO", "other")],
                batch_id="BATCH-A",
            )

    def test_trap62_retry_returns_cached_conflicts_and_quarantine(self) -> None:
        rules = [
            BannedSwapRule("A", "B", "general_motor", "ALLOW", 150, "GB", "loose", evidence_ref="X1"),
            BannedSwapRule("A", "B", "general_motor", "BLOCK", 120, "ISO", "strict", evidence_ref="X2"),
        ]
        first = self.gate.import_rules(rules, batch_id="BATCH-C")
        self.assertEqual(first.conflict_count, 1)
        self.assertEqual(first.quarantined_count, 1)
        retry = self.gate.import_rules(rules, batch_id="BATCH-C")
        self.assertTrue(retry.idempotent_replay)
        self.assertEqual(retry.conflict_count, 1)
        self.assertEqual(retry.quarantined_count, 1)
        self.assertEqual(retry.quarantined[0].reason_code, "INTRA_BATCH_ARBITRATION")

    # ------------------------------------------------------------- TRAP-63

    def test_trap63_supplement_evidence_cannot_overwrite_issued_ruling(self) -> None:
        self.gate.import_rules([_block_rule(standard="ISO", evidence="E-ORIG")], batch_id="B1")
        supplement = BannedSwapRule(
            "22212E/C3", "22212EK/C3", "general_motor", "ALLOW", 150, "GB",
            "Warehouse note claiming swap is fine", evidence_ref="E-LATE",
        )
        report = self.gate.import_rules([supplement], batch_id="B2", evidence_ref="E-LATE")
        self.assertEqual(report.imported_count, 0)
        self.assertEqual(report.quarantined_count, 1)
        self.assertEqual(report.quarantined[0].reason_code, "EVIDENCE_QUARANTINED")

        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT decision, standard, evidence_ref FROM banned_swap_rules WHERE rule_key = ?",
                ("22212E/C3=>22212EK/C3@general_motor",),
            ).fetchone()
        self.assertEqual(row["decision"], "BLOCK")
        self.assertEqual(row["standard"], "ISO")
        self.assertEqual(row["evidence_ref"], "E-ORIG")

        tap = _candidate("22212EK/C3")
        res = self.gate.evaluate_candidates([tap], scene="general_motor", source_hint="22212")
        self.assertEqual([b.canonical_code for b in res.blocked], ["22212EK/C3"])

    def test_trap63_partial_batch_lands_independent_rulings_while_holding_conflicts(self) -> None:
        self.gate.import_rules([_block_rule(evidence="E-ORIG")], batch_id="B1")
        mixed_batch = [
            # Conflicts with the immutable issued ruling -> quarantined.
            BannedSwapRule("22212E/C3", "22212EK/C3", "general_motor", "ALLOW", 150, "GB",
                           "late note", evidence_ref="E-LATE"),
            # Independent ruling with its own basis -> lands immediately.
            BannedSwapRule("30207J2/Q", "30207A", "general_motor", "BLOCK", 150, "DIN",
                           "Cone assembly mismatch", evidence_ref="E-NEW"),
        ]
        report = self.gate.import_rules(mixed_batch, batch_id="BATCH-MIX")
        self.assertEqual(report.imported_count, 1)
        self.assertEqual(report.quarantined_count, 1)
        records = self.gate.list_quarantine(status="PENDING")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].rule.rule_key, "22212E/C3=>22212EK/C3@general_motor")

    def test_trap63_quarantine_release_rechecks_active_ruling(self) -> None:
        self.gate.import_rules([_block_rule(evidence="E-ORIG")], batch_id="B1")
        supplement = BannedSwapRule(
            "22212E/C3", "22212EK/C3", "general_motor", "ALLOW", 150, "GB",
            "warehouse note", evidence_ref="E-LATE",
        )
        report = self.gate.import_rules([supplement], batch_id="B2")
        qid = report.quarantined[0].quarantine_id

        # While the BLOCK ruling stands, release must keep the evidence held.
        review = self.gate.release_quarantined(qid, review_evidence_ref="E-REVIEW-1")
        self.assertEqual(review.imported_count, 0)
        self.assertEqual(review.quarantined_count, 1)
        still_pending = self.gate.list_quarantine(status="PENDING")
        self.assertEqual(len(still_pending), 1)

        # After the original ruling is withdrawn, the review path can release.
        self.gate.withdraw_rule(
            "22212E/C3=>22212EK/C3@general_motor",
            withdrawal_ref="WD-9", reason="obsolete",
        )
        review2 = self.gate.release_quarantined(qid, review_batch_id="REVIEW-OK",
                                                review_evidence_ref="E-REVIEW-2")
        self.assertEqual(review2.imported_count, 1)
        self.assertEqual(self.gate.list_quarantine(status="PENDING"), [])
        released = self.gate.list_quarantine(status="RELEASED")
        self.assertEqual(len(released), 1)

    def test_trap63_identical_duplicate_is_skipped_not_quarantined(self) -> None:
        self.gate.import_rules([_block_rule()], batch_id="B1")
        report = self.gate.import_rules([_block_rule()], batch_id="B2")
        self.assertEqual(report.imported_count, 0)
        self.assertEqual(report.quarantined_count, 0)
        self.assertEqual(report.skipped_duplicate_count, 1)

    # ------------------------------------------------------------- TRAP-64

    def test_trap64_every_candidate_carries_a_decision_basis(self) -> None:
        self.gate.import_rules([_block_rule()], batch_id="B1")
        cyl = _candidate("22212E/C3")
        tap = _candidate("22212EK/C3")
        res = self.gate.evaluate_candidates([cyl, tap], scene="general_motor", source_hint="22212")
        self.assertEqual(len(res.decisions), 2)
        for decision in res.decisions:
            self.assertTrue(decision.basis.basis_type)
            self.assertTrue(decision.basis.detail)
        approved_basis = next(d for d in res.decisions if d.canonical_code == "22212E/C3")
        self.assertEqual(approved_basis.basis.basis_type, "GENERAL_ELIGIBILITY")

    def test_trap64_scene_policy_block_records_policy_basis(self) -> None:
        hot_candidate = _candidate("NU208ECP/C3", cage="ECP", max_temp=120)
        res = self.gate.evaluate_candidates([hot_candidate], scene="high_temp_kiln")
        decision = res.decisions[0]
        self.assertEqual(decision.verdict, "BLOCKED")
        self.assertEqual(decision.basis.basis_type, "SCENE_POLICY")
        self.assertIn("ECP", decision.basis.detail)

    def test_trap64_reevaluation_after_withdrawal_cannot_read_voided_basis_as_ban(self) -> None:
        self.gate.import_rules([_block_rule()], batch_id="B1")
        self.gate.withdraw_rule(
            "22212E/C3=>22212EK/C3@general_motor",
            withdrawal_ref="WD-1", reason="certified",
            effective_at="2026-10-01T00:00:00Z",
        )
        tap = _candidate("22212EK/C3")
        res = self.gate.evaluate_candidates(
            [tap], scene="general_motor", source_hint="22212",
            as_of="2026-12-01T00:00:00Z",
        )
        blocked_sources = [b.block_source for b in res.blocked]
        self.assertNotIn("EXPLICIT_RULE:22212E/C3=>22212EK/C3@general_motor", blocked_sources)
        basis = res.decisions[0].basis
        self.assertEqual(basis.basis_type, "APPROVED_AFTER_WITHDRAWAL")


class TestRulingLifecyclePersistence(unittest.TestCase):
    def test_legacy_database_migrates_with_lifecycle_columns(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "legacy.sqlite3"
        import sqlite3

        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE banned_swap_rules (
                rule_key TEXT PRIMARY KEY, source_code TEXT, target_code TEXT, scene TEXT,
                decision TEXT, max_temp_c INTEGER, standard TEXT, reason TEXT, arbitration_note TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO banned_swap_rules VALUES (?,?,?,?,?,?,?,?,?)",
            ("A=>B@general_motor", "A", "B", "general_motor", "BLOCK", 120, "ISO", "legacy", "INITIAL_INSERT"),
        )
        conn.commit()
        conn.close()

        db = BearingCatalogDB(db_path)
        gate = BannedSwapGateService(db, json.loads(CONFIG_MATRIX.read_text(encoding="utf-8")))
        rules = gate._load_scene_rules("general_motor")
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].decision, "BLOCK")
        withdrawal = gate.withdraw_rule("A=>B@general_motor", "WD-LEGACY", "retire legacy")
        self.assertEqual(withdrawal.rule_key, "A=>B@general_motor")


class TestRulingLifecycleE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e-life.sqlite3"
        self.audit_dir = Path(self._tmp.name) / "audit"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_demo_rulings_cli_walkthrough_and_frozen_trace(self) -> None:
        import io
        from contextlib import redirect_stdout

        from bearing_alias_search.cli import main as cli_main

        argv_base = [
            "--db-path", str(self.db_path),
            "--config-dir", str(CONFIG_DIR),
            "--audit-dir", str(self.audit_dir),
        ]
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main([*argv_base, "init", "--sample-dir", str(SAMPLE_DIR)])
        self.assertEqual(code, 0)

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main([*argv_base, "demo-rulings", "--sample-dir", str(SAMPLE_DIR)])
        self.assertEqual(code, 0)
        demo = json.loads(buf.getvalue())
        self.assertEqual(demo["before_withdrawal_blocked"], ["22212EK/C3"])
        self.assertIn("22212EK/C3", demo["after_withdrawal_approved"])
        self.assertTrue(demo["retry_import"]["idempotent_replay"])
        self.assertEqual(demo["first_import"]["quarantined_count"], 1)
        frozen = demo["frozen_before_trace_basis"][0]
        self.assertEqual(frozen["verdict"], "BLOCKED")
        self.assertEqual(frozen["basis"]["basis_type"], "EXPLICIT_RULE")

        # The audit trace persisted for the later query carries its own basis
        # and never overwrote the earlier frozen trace.
        from bearing_alias_search.pipeline import BearingSearchPipeline

        pipeline = BearingSearchPipeline(self.db_path, CONFIG_DIR, self.audit_dir)
        traces = pipeline.audit.list_traces(limit=20)
        by_query = {t["trace_id"]: t for t in traces}
        before_traces = [t for t in traces if t["status_code"] == "OK" and t.get("evaluated_as_of") == "2026-11-10T00:00:00Z"]
        self.assertEqual(len(before_traces), 1)
        ek = next(d for d in before_traces[0]["gate_decisions"] if d["canonical_code"] == "22212EK/C3")
        self.assertEqual(ek["verdict"], "BLOCKED")

    def test_http_ruling_endpoints_roundtrip(self) -> None:
        import json as _json
        import threading
        import urllib.request

        from bearing_alias_search.http_server import build_http_server
        from bearing_alias_search.pipeline import BearingSearchPipeline

        pipeline = BearingSearchPipeline(self.db_path, CONFIG_DIR, self.audit_dir)
        pipeline.seed_from_directory(SAMPLE_DIR)
        server = build_http_server("127.0.0.1", 0, pipeline)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            import_body = _json.dumps({
                "batch_id": "HTTP-BATCH-1",
                "evidence_ref": "HTTP-E-1",
                "rules": [{
                    "source_code": "30207J2/Q", "target_code": "30207A",
                    "scene": "general_motor", "decision": "BLOCK", "max_temp_c": 150,
                    "standard": "DIN", "reason": "cone mismatch",
                }],
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{base}/api/v1/swap-rules/import", data=import_body,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                report = _json.loads(resp.read().decode("utf-8"))
            self.assertEqual(report["imported_count"], 1)

            req = urllib.request.Request(
                f"{base}/api/v1/swap-rules/import", data=import_body,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                replay = _json.loads(resp.read().decode("utf-8"))
            self.assertTrue(replay["idempotent_replay"])

            wd_body = _json.dumps({
                "rule_key": "22212E/C3=>22212EK/C3@general_motor",
                "withdrawal_ref": "HTTP-WD-1",
                "reason": "certified sleeve",
                "effective_at": "2026-11-20T00:00:00Z",
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{base}/api/v1/swap-rules/withdraw", data=wd_body,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                withdrawal = _json.loads(resp.read().decode("utf-8"))
            self.assertEqual(withdrawal["withdrawal_ref"], "HTTP-WD-1")

            with urllib.request.urlopen(f"{base}/api/v1/swap-rules/withdrawals", timeout=3) as resp:
                listing = _json.loads(resp.read().decode("utf-8"))
            self.assertEqual(listing["count"], 1)

            with urllib.request.urlopen(f"{base}/api/v1/swap-rules/batches", timeout=3) as resp:
                batches = _json.loads(resp.read().decode("utf-8"))
            self.assertGreaterEqual(batches["count"], 2)

            query_body = _json.dumps({
                "raw_query": "53512/C3", "scene": "general_motor",
                "as_of": "2026-12-01T00:00:00Z",
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{base}/api/v1/query", data=query_body,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                query_res = _json.loads(resp.read().decode("utf-8"))
            ek = next(d for d in query_res["gate_decisions"] if d["canonical_code"] == "22212EK/C3")
            self.assertEqual(ek["basis"]["basis_type"], "APPROVED_AFTER_WITHDRAWAL")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
