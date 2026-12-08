# -*- coding: utf-8 -*-
"""T0 约束库候选池**写入端**测试（R3.14）。

钉两件事：①重建只认约束（边界 + 规则），确定性、不从结果反推；
②写入与 DbPoolReader 读侧同口径，且 T0 不可变（按 code 幂等/冲突）。
"""
from __future__ import annotations

import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from datahub.constraint_pool import (            # noqa: E402
    ConstraintPoolWriter, GenerationSpec, PoolConflict, PoolSpec,
    PoolValidationError, build_params, generate_candidates,
    pool_spec_from_generation, x_to_formula,
)
from ingest.rules import DEFAULT_RULE_SET, Rule, RuleSet  # noqa: E402
from prediction.featurize import formula_to_x               # noqa: E402
from skeleton.store import SkeletonStore                    # noqa: E402
from active_learning.surrogate import DbPoolReader          # noqa: E402

TENANT = "11111111-1111-4111-8111-111111111111"
PROJECT = "22222222-2222-4222-8222-222222222222"
MATERIALS = {"resin": "RESIN-T1", "curing_agent": "CUR-T1",
             "filler": "FILL-T1", "dispersant": "DISP-T1"}
BOUNDS = ((0.8, 2.2), (5.0, 40.0), (0.0, 120.0), (0.0, 8.0),
          (100.0, 200.0), (1.0, 8.0), (0.0, 150.0), (20.0, 85.0))


def generation_spec(*, code: str = "DOE-T0-TEST", n: int = 12,
                    seed: int = 7, version: str = "QC-test") -> GenerationSpec:
    return GenerationSpec(code=code, bounds=BOUNDS, n=n, seed=seed,
                          material_ids=MATERIALS,
                          constraint_set_version=version)


def candidates(n: int = 2) -> list[dict]:
    out = []
    for i in range(n):
        x = [1.0 + i * 0.1, 10.0, 30.0, 1.0, 150.0, 3.0, 0.0, 50.0]
        out.append({"candidate_id": str(uuid.uuid5(uuid.NAMESPACE_URL,
                                                   f"test-cand-{i}")),
                    "x": x, "formula": x_to_formula(x, material_ids=MATERIALS)})
    return out


def pool_spec(**kw) -> PoolSpec:
    defaults = dict(code="DOE-T0-TEST", candidates=candidates(),
                    constraint_set_version="QC-test")
    defaults.update(kw)
    return PoolSpec(**defaults)


class _CloseX(unittest.TestCase):
    """FormulaSpec 经 phr 缩放回环存在 ~1e-15 浮点误差，按维度比到 6 位。"""

    def assert_x_close(self, actual: list, expected: list) -> None:
        self.assertEqual(len(actual), len(expected))
        for a, b in zip(actual, expected):
            self.assertAlmostEqual(float(a), float(b), places=6)


class TestFormulaInverse(_CloseX):
    def test_roundtrip_exact(self):
        x = [1.234, 12.5, 33.3, 1.2, 165.0, 2.75, 150.0, 47.0]
        f = x_to_formula(x, material_ids=MATERIALS)
        self.assert_x_close(formula_to_x(f), [float(v) for v in x])

    def test_post_cure_binonly(self):
        x = [1.0, 10, 30, 1, 150, 3, 100.0, 50]
        with self.assertRaises(PoolValidationError):
            x_to_formula(x, material_ids=MATERIALS)

    def test_material_ids_required(self):
        with self.assertRaises(PoolValidationError):
            x_to_formula([1, 10, 30, 1, 150, 3, 0, 50], material_ids={})

    def test_dim_guard(self):
        with self.assertRaises(PoolValidationError):
            x_to_formula([1, 2, 3], material_ids=MATERIALS)


class TestT0Generation(_CloseX):
    def test_deterministic_and_stable_ids(self):
        a = generate_candidates(generation_spec())
        b = generate_candidates(generation_spec())
        self.assertEqual(a.candidates, b.candidates)
        ids = [c["candidate_id"] for c in a.candidates]
        self.assertEqual(len(ids), len(set(ids)))
        for cid in ids:
            uuid.UUID(cid)                    # 稳定 uuid 口径（可落 uuid FK）

    def test_blocking_rule_filters_candidate_pool(self):
        result = generate_candidates(generation_spec(n=40))
        self.assertTrue(result.rejected.get("R-05", 0) > 0)
        self.assertTrue(all(c["x"][4] >= 120.0 for c in result.candidates))
        self.assertEqual(len(result.candidates), 40 - result.rejected["R-05"])

    def test_rule_version_change_changes_pool(self):
        strict = DEFAULT_RULE_SET.override(Rule(
            "R-05", "blocking", "min_field", ("*", "*"),
            "process: stricter activation window", {"index": 4, "min": 175.0}))
        loose = generate_candidates(generation_spec(n=40))
        tight = generate_candidates(generation_spec(n=40), rule_set=strict)
        self.assertLess(len(tight.candidates), len(loose.candidates))
        self.assertNotEqual(
            [c["candidate_id"] for c in loose.candidates],
            [c["candidate_id"] for c in tight.candidates])

    def test_candidates_carry_no_result_fields(self):
        result = generate_candidates(generation_spec())
        for c in result.candidates:
            self.assertEqual(set(c), {"candidate_id", "x", "formula"})
            self.assert_x_close(formula_to_x(c["formula"]), c["x"])

    def test_empty_pool_rejected(self):
        all_blocked = RuleSet((Rule(
            "R-05", "blocking", "min_field", ("*", "*"), "block all",
            {"index": 4, "min": 999.0}),))
        with self.assertRaises(PoolValidationError):
            generate_candidates(generation_spec(), rule_set=all_blocked)


class TestPoolWritePort(_CloseX):
    def setUp(self):
        self.store = SkeletonStore(tenant_id=TENANT, project_id=PROJECT)
        self.writer = ConstraintPoolWriter(self.store)

    def test_build_params_content_version(self):
        spec = pool_spec()
        p1, p2 = build_params(spec), build_params(spec)
        self.assertEqual(p1, p2)
        self.assertTrue(p1["pool_version"].startswith("POOL-"))
        self.assertEqual(p1["constraint_set_version"], "QC-test")
        self.assertEqual(p1["candidate_count"], len(candidates()))
        other = PoolSpec(code=spec.code, candidates=candidates()[:1],
                         constraint_set_version="QC-test")
        self.assertNotEqual(p1["pool_version"], build_params(other)["pool_version"])

    def test_reject_label_leakage(self):
        bad = candidates()
        bad[0]["measured"] = {"tg_like": 99.0}
        with self.assertRaises(PoolValidationError):
            build_params(PoolSpec(code="X", candidates=bad,
                                  constraint_set_version="QC-test"))

    def test_reject_bad_shape_and_broken_roundtrip(self):
        base = candidates()
        broken = [dict(base[0]), base[1]]
        broken[0] = {**base[0], "formula": {}}
        with self.assertRaises(PoolValidationError):
            build_params(PoolSpec(code="X", candidates=broken,
                                  constraint_set_version="QC-test"))
        dup = [base[0], dict(base[0], x=list(base[1]["x"]))]
        with self.assertRaises(PoolValidationError):
            build_params(PoolSpec(code="X", candidates=dup,
                                  constraint_set_version="QC-test"))
        with self.assertRaises(PoolValidationError):
            build_params(PoolSpec(code="X", candidates=[],
                                  constraint_set_version="QC-test"))

    def test_writer_lands_pg_shaped_row(self):
        row = self.writer.rebuild(project_id=PROJECT, spec=pool_spec())
        self.assertEqual(row["code"], "DOE-T0-TEST")
        self.assertEqual(row["project_id"], PROJECT)
        self.assertEqual(row["method"], "constraint-rebuild-t0")
        self.assertEqual(row["params_json"]["candidate_count"], 2)
        from datahub.mapping import build_insert
        build_insert("doe_design", row, tenant_id=TENANT)   # 列集 ⊆ 真 DDL

    def test_writer_idempotent_by_code(self):
        first = self.writer.rebuild(project_id=PROJECT, spec=pool_spec())
        again = self.writer.rebuild(project_id=PROJECT, spec=pool_spec())
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(len(self.store.where("doe_design")), 1)

    def test_writer_conflict_on_changed_pool(self):
        self.writer.rebuild(project_id=PROJECT, spec=pool_spec())
        with self.assertRaises(PoolConflict):
            self.writer.rebuild(project_id=PROJECT, spec=pool_spec(
                constraint_set_version="QC-other"))

    def test_read_side_consumes_written_pool(self):
        self.writer.rebuild(project_id=PROJECT, spec=pool_spec())
        pool = DbPoolReader(self.store)("doe:DOE-T0-TEST")
        self.assertEqual(sorted(c["candidate_id"] for c in pool),
                         sorted(c["candidate_id"] for c in candidates()))

    def test_generation_to_writer_end_to_end(self):
        spec = generation_spec()
        result = generate_candidates(spec)
        self.writer.rebuild(project_id=PROJECT,
                            spec=pool_spec_from_generation(spec, result))
        pool = DbPoolReader(self.store)("doe:DOE-T0-TEST")
        self.assertEqual(len(pool), len(result.candidates))
        self.assert_x_close(formula_to_x(pool[0]["formula"]), pool[0]["x"])


if __name__ == "__main__":
    unittest.main()
