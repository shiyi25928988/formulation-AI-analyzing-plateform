# -*- coding: utf-8 -*-
"""B05 验收测试：规则可配置可测试 / 三路处置 / 失败样本库 / 快照冻结 / 骨架收口。

运行：仓库根 `python -m unittest discover -s ingest -q`
"""
from __future__ import annotations

import unittest

from ingest import (
    DEFAULT_RULE_SET, DataImporter, Finding, Rule, RuleSet,
    blocking_problems, evaluate_row, normalize_measurement, normalize_row,
)
from ingest.rules import PREDICATES
from ingest.units import UnitError
from skeleton.store import SkeletonStore
from skeleton.pipeline import SkeletonPipeline


def good_row(ident: str = "C-001") -> dict:
    return {"id": ident, "x": [1.2, 10.0, 30.0, 1.0, 150.0, 3.0, 100.0, 40.0]}


def bad_row(ident: str) -> dict:
    variants = {
        "NEG": [-1.0, 10, 30, 1, 150, 3, 100, 40],
        "NULL": [1.2, 10, 30, 1, None, 3, 100, 40],
        "TEMP": [1.2, 10, 30, 1, 90, 3, 100, 40],
        "TIME": [1.2, 10, 30, 1, 150, 0.5, 100, 40],
        "SHAPE": [1.2, 10],
    }
    return {"id": ident, "x": variants[ident]}


class TestRuleSet(unittest.TestCase):
    def test_declarative_fields_and_whitelisted_predicates(self):
        for r in DEFAULT_RULE_SET.rules:
            d = r.to_dict()
            for key in ("rule_id", "level", "expression", "scope", "message"):
                self.assertIn(key, d)
            self.assertIn(r.level, ("blocking", "warning", "hint"))
            self.assertIn(r.expression, PREDICATES)
            self.assertEqual(len(r.scope), 2)

    def test_version_is_content_addressed(self):
        self.assertEqual(DEFAULT_RULE_SET.version,
                         RuleSet(DEFAULT_RULE_SET.rules).version)
        changed = DEFAULT_RULE_SET.override(
            Rule("R-05", "blocking", "min_field", ("*", "*"),
                 "process: cure_temp below activation window",
                 {"index": 4, "min": 130.0}))
        self.assertNotEqual(changed.version, DEFAULT_RULE_SET.version)

    def test_scope_activation(self):
        rs = RuleSet(DEFAULT_RULE_SET.rules + (
            Rule("P-01", "blocking", "min_field", ("project", "P-X"),
                 "project: custom lower bound", {"index": 4, "min": 140.0}),))
        ids = {r.rule_id for r in rs.for_scope(project_id="P-X")}
        self.assertIn("P-01", ids)
        self.assertNotIn("P-01", {r.rule_id for r in rs.for_scope(project_id="P-Y")})

    def test_disabled_rule_is_not_applied(self):
        rs = DEFAULT_RULE_SET.override(
            Rule("R-05", "blocking", "min_field", ("*", "*"),
                 "process: cure_temp below activation window",
                 {"index": 4, "min": 120.0}, enabled=False))
        self.assertNotIn("R-05", {r.rule_id for r in rs.for_scope()})

    def test_arbitrary_expression_rejected(self):
        with self.assertRaises(ValueError):
            Rule("X-01", "blocking", "__import__('os').system", ("*", "*"), "bad")

    def test_override_keeps_original_immutable(self):
        new = DEFAULT_RULE_SET.override(
            Rule("R-05", "blocking", "min_field", ("*", "*"),
                 "process: cure_temp below activation window", {"index": 4, "min": 130.0}))
        self.assertNotEqual(new.version, DEFAULT_RULE_SET.version)
        self.assertEqual(DEFAULT_RULE_SET.rules[4].params["min"], 120.0)


class TestQCEvaluation(unittest.TestCase):
    def test_blocking_rules_never_pass_silently(self):
        for ident in ("NEG", "NULL", "TEMP", "TIME", "SHAPE"):
            qc = evaluate_row(bad_row(ident))
            self.assertEqual(qc.level, "blocking", ident)
            self.assertTrue(qc.problems("blocking"), ident)

    def test_legacy_reason_strings_preserved(self):
        reasons = " ".join(p for ident in ("NEG", "NULL", "TEMP")
                           for p in blocking_problems(bad_row(ident)))
        for token in ("negative", "missing", "activation window"):
            self.assertIn(token, reasons)

    def test_good_row_passes(self):
        qc = evaluate_row(good_row())
        self.assertEqual(qc.level, "pass")
        self.assertEqual(qc.findings, ())

    def test_warning_is_reported_not_blocked(self):
        row = good_row("C-W01")
        row["coa_valid_until"] = "2020-01-01"
        qc = evaluate_row(row, ctx={"import_date": "2026-12-07"})
        self.assertEqual(qc.level, "warning")
        self.assertIn("W-01", [f.rule_id for f in qc.findings])

    def test_hint_does_not_block(self):
        row = good_row("C-H01")
        row["notes"] = "secret formula"
        qc = evaluate_row(row)
        self.assertEqual(qc.level, "hint")
        self.assertIn("H-02", [f.rule_id for f in qc.findings])

    def test_duplicate_key_blocked_within_batch(self):
        ctx = {}
        row = {"id": "CD-001", "x": good_row()["x"],
               "formula_code": "F-1", "batch_id": "B-1"}
        first = evaluate_row(row, ctx=ctx)
        second = evaluate_row(row, ctx=ctx)
        self.assertEqual(first.level, "pass")
        self.assertEqual(second.level, "blocking")
        self.assertIn("R-08", [f.rule_id for f in second.findings])

    def test_missing_measurement_unit_is_blocking(self):
        row = good_row("C-U01")
        row["measurements"] = {"tg_like": 96.0}
        qc = evaluate_row(row)
        self.assertEqual(qc.level, "blocking")
        self.assertIn("R-07", [f.rule_id for f in qc.findings])

    def test_out_of_3sigma_is_warning(self):
        row = good_row("C-S01")
        row["measured"] = {"tg_like": 200.0}
        qc = evaluate_row(row, ctx={"baseline_stats": {"tg_like": {"mean": 90, "std": 2}}})
        self.assertEqual(qc.level, "warning")

    def test_phr_basis_inconsistency_blocked(self):
        row = good_row("C-P01")
        row["components"] = {"resin": 90.0}
        qc = evaluate_row(row)
        self.assertEqual(qc.level, "blocking")
        self.assertIn("R-09", [f.rule_id for f in qc.findings])

    def test_findings_carry_rule_id_level_and_message(self):
        qc = evaluate_row(bad_row("TEMP"))
        for f in qc.findings:
            self.assertIsInstance(f, Finding)
            self.assertTrue(f.rule_id and f.level and f.message)


class TestUnits(unittest.TestCase):
    def test_conductivity_and_viscosity_to_base(self):
        self.assertEqual(normalize_measurement("thermal_conductivity", 250, "mW/(m*K)")["value"], 0.25)
        self.assertEqual(normalize_measurement("viscosity", 1, "Pa*s")["value"], 1000.0)

    def test_kelvin_to_celsius(self):
        self.assertEqual(normalize_measurement("tg", 373.15, "K")["value"], 100.0)

    def test_raw_value_and_unit_preserved(self):
        out = normalize_measurement("lap_shear", 1000, "kPa")
        self.assertEqual(out["raw_value"], 1000)
        self.assertEqual(out["raw_unit"], "kPa")
        self.assertEqual(out["unit"], "MPa")

    def test_unknown_unit_raises(self):
        with self.assertRaises(UnitError):
            normalize_measurement("tg", 25, "furlong")

    def test_row_normalization_is_noop_without_measurements(self):
        row = good_row()
        self.assertEqual(normalize_row(row), row)


class TestImporterThreeWay(unittest.TestCase):
    def test_block_warn_hint_pass_disposition(self):
        store = SkeletonStore()
        importer = DataImporter(store, import_date="2026-12-07")
        warn = good_row("C-W02")
        warn["coa_valid_until"] = "2020-01-01"
        hint = good_row("C-H02")
        hint["notes"] = "confidential note"
        rows = [good_row("C-001"), bad_row("TEMP"), warn, hint]
        result = importer.import_rows(rows, batch_id="B-TEST-1")

        self.assertEqual(len(result.accepted), 3)
        self.assertEqual(len(result.blocked), 1)
        self.assertEqual(len(result.warnings), 1)
        self.assertEqual(len(store.where("qc_reject")), 1)
        self.assertGreaterEqual(len(store.where("qc_review_queue")), 1)
        self.assertIn("C-H02", [e["candidate_id"]
                                for e in store.where("qc_review_queue")])
        flags = {i["candidate_id"]: i["qc_flag"] for i in result.accepted}
        self.assertEqual(flags.get("C-W02"), "warn")
        self.assertEqual(flags.get("C-001"), "pass")

    def test_reject_keeps_line_number_rule_ids_and_version(self):
        store = SkeletonStore()
        result = DataImporter(store).import_rows([good_row(), bad_row("TEMP")],
                                                 batch_id="B-TEST-2")
        reject = store.where("qc_reject")[0]
        self.assertEqual(reject["line_no"], 2)
        self.assertIn("R-05", reject["reason_codes"])
        self.assertEqual(reject["rule_set_version"], result.rule_set_version)
        self.assertEqual(result.report.to_dict()["blocked"], 1)

    def test_reimport_after_fix_keeps_original_reject(self):
        store = SkeletonStore()
        importer = DataImporter(store)
        importer.import_rows([bad_row("TEMP")], batch_id="B-BAD")
        fixed = good_row("TEMP")
        result = importer.import_rows([fixed], batch_id="B-FIX")
        self.assertEqual(len(result.accepted), 1)
        self.assertEqual(len(store.where("qc_reject")), 1)
        self.assertEqual(store.where("qc_reject")[0]["raw_row"]["x"][4], 90)

    def test_formula_imported_event_matches_contract(self):
        store = SkeletonStore()
        DataImporter(store).import_rows([good_row(), bad_row("NEG")],
                                        batch_id="B-EVT")
        events = [e for e in store.where("audit_event")
                  if e["type"] == "FormulaImported"]
        self.assertTrue(events)
        payload = events[-1]["payload"]
        self.assertEqual(set(payload), {"import_batch_id", "row_count", "blocked_count"})
        self.assertEqual(payload["blocked_count"], 1)

    def test_configurable_rule_changes_verdict(self):
        relaxed = DEFAULT_RULE_SET.override(
            Rule("R-05", "blocking", "min_field", ("*", "*"),
                 "process: cure_temp below activation window",
                 {"index": 4, "min": 120.0}, enabled=False))
        store = SkeletonStore()
        result = DataImporter(store, rule_set=relaxed).import_rows(
            [bad_row("TEMP")], batch_id="B-RELAX")
        self.assertEqual(len(result.accepted), 1)
        self.assertEqual(store.where("qc_reject"), [])

    def test_nine_state_transition_for_rejected_result(self):
        store = SkeletonStore()
        exp = store.insert("experiment", {"tenant_id": store.tenant_id,
                                          "state": "RECOMMENDED"})
        for state in ("REVIEWED", "SCHEDULED", "IN_PROGRESS", "COMPLETED", "QC_PENDING"):
            store.update("experiment", exp["id"], {"state": state})
        store.update("experiment", exp["id"], {"state": "REJECTED"})
        self.assertEqual(store.get("experiment", exp["id"])["state"], "REJECTED")


class TestSkeletonIntegration(unittest.TestCase):
    def test_snapshot_freezes_rule_set_version(self):
        store = SkeletonStore()
        pipe = SkeletonPipeline(store, seed=3)
        imp = pipe.step1_import([good_row("C-001"), bad_row("TEMP")])
        pipe.step2_snapshot("b05")
        snap = store.where("dataset_snapshot")[0]
        # R3.13 真 DDL 口径：QC 冻结元数据在 scope_json（001 列集无顶列）
        scope = snap["scope_json"]
        self.assertEqual(scope["qc_rule_set_version"],
                         imp["rule_set_version"])
        self.assertEqual(scope["qc_report_ref"], "IMP-3")
        self.assertEqual(len(store.where("qc_reject")), 1)

    def test_step1_result_carries_qc_report(self):
        store = SkeletonStore()
        imp = SkeletonPipeline(store, seed=4).step1_import(
            [good_row("C-001"), bad_row("NEG")])
        self.assertEqual(imp["qc_report"]["row_count"], 2)
        self.assertEqual(imp["qc_report"]["blocked"], 1)
        self.assertIn("R-03", imp["blocked"][0]["rule_ids"])


if __name__ == "__main__":
    unittest.main()
