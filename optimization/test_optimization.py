# -*- coding: utf-8 -*-
"""optimization 单元测试：Pareto 纯函数 + 约束检查 + 任务红线 + HTTP 层。

零第三方依赖。predictor / proposer 均为注入端口（本服务不直接调模型，
推理端口语义与 prediction-svc 响应对齐）——红线每条有测试钉住。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ingest.rules import DEFAULT_RULE_SET             # noqa: E402
from optimization import pareto as pf                 # noqa: E402
from optimization.service import (ConfigurationError, ParetoService,  # noqa: E402
                                  problem)
from prediction.featurize import FormulaError         # noqa: E402

FS = "FS-v1.0"
PROV = {"model_version": "M-v1.0.0", "feature_set_version": FS,
        "dataset_snapshot_id": "SNP-20261207-aaaa1111", "served_at":
        "2026-12-07T00:00:00+00:00", "registry_id": "reg-1"}

FORMULA = {"components": [
    {"material_id": "MAT-1", "phr": 100, "role": "resin"},
    {"material_id": "MAT-2", "phr": 5, "role": "curing_agent"},
    {"material_id": "MAT-3", "phr": 30, "role": "filler"},
], "process": {"cure_temp_c": 150, "cure_time_min": 60, "post_cure": True}}

OBJECTIVES = [{"metric": "tg_like", "direction": "maximize"},
              {"metric": "lap_shear_like", "direction": "maximize"}]


def intervals(center: float) -> list[dict]:
    out = []
    for lv, half in ((0.5, 1.0), (0.7, 2.0), (0.9, 3.0)):
        out.append({"level": lv, "low": center - half, "high": center + half,
                    "calibrated": True})
    return out


def metric(value: float, ood: str = "none") -> dict:
    return {"value": value, "ood_level": ood, "intervals": intervals(value)}


def make_predictor(values: dict[str, tuple[float, float]] | None = None,
                   ood: str = "none", **prov_overrides):
    """按 formula 的首个组分 phr 路由到预设 (tg, shear) 值。"""
    table = values or {}
    prov = {**PROV, **prov_overrides}

    def predictor(formula: dict) -> dict:
        key = str(formula["components"][0]["phr"])
        tg, shear = table.get(key, (110.0, 12.0))
        return {"metrics": {"tg_like": metric(tg, ood),
                            "lap_shear_like": metric(shear, ood)},
                "provenance": prov}

    return predictor


def run_body(candidates: list[dict] | None = None, **over) -> dict:
    body = {"objectives": OBJECTIVES, "constraints_ref": "qc-default",
            "feature_set_version": FS}
    body.update(over)
    return body


def make_proposer(phrs: list[float]):
    def proposer(budget: int) -> list[dict]:
        out = []
        for phr in phrs[:budget]:
            f = json.loads(json.dumps(FORMULA))
            f["components"][0]["phr"] = phr
            out.append(f)
        return out
    return proposer


def make_service(**kw) -> ParetoService:
    values = kw.pop("values", {})
    proposer = kw.pop("proposer", make_proposer([100.0, 110.0, 120.0]))
    ood = kw.pop("ood", "none")
    prov_over = {k: kw.pop(k) for k in list(kw) if k in
                 ("model_version", "feature_set_version",
                  "dataset_snapshot_id")}
    predictor = kw.pop("predictor", None) or make_predictor(values, ood=ood,
                                                            **prov_over)
    return ParetoService(predictor, proposer=proposer,
                         rule_set=DEFAULT_RULE_SET, **kw)


# ---------------------------------------------------------------------------
# Pareto 纯函数
# ---------------------------------------------------------------------------

def pt(cid: str, scores: dict) -> dict:
    return {"candidate_id": cid, "scores": scores}


class TestParetoPure(unittest.TestCase):
    OBJS = [{"metric": "a", "direction": "maximize"},
            {"metric": "b", "direction": "minimize"}]

    def test_dominates_strict_on_one_equal_on_other(self):
        a = pt("A", {"a": 10.0, "b": 5.0})
        b = pt("B", {"a": 10.0, "b": 6.0})
        self.assertTrue(pf.dominates(a, b, self.OBJS))
        self.assertFalse(pf.dominates(b, a, self.OBJS))

    def test_dominates_false_when_worse_on_any(self):
        a = pt("A", {"a": 9.0, "b": 5.0})
        b = pt("B", {"a": 10.0, "b": 6.0})
        self.assertFalse(pf.dominates(a, b, self.OBJS))

    def test_equal_points_do_not_dominate_each_other(self):
        a = pt("A", {"a": 10.0, "b": 5.0})
        b = pt("B", {"a": 10.0, "b": 5.0})
        self.assertFalse(pf.dominates(a, b, self.OBJS))
        self.assertFalse(pf.dominates(b, a, self.OBJS))

    def test_front_excludes_dominated(self):
        pts = [pt("A", {"a": 10.0, "b": 5.0}),
               pt("B", {"a": 10.0, "b": 6.0}),      # 被 A 支配
               pt("C", {"a": 12.0, "b": 7.0})]      # 与 A 互不支配
        front = pf.nondominated_sort(pts, self.OBJS)
        self.assertEqual({p["candidate_id"] for p in front}, {"A", "C"})

    def test_front_preserves_input_order(self):
        pts = [pt("C", {"a": 12.0, "b": 7.0}),
               pt("A", {"a": 10.0, "b": 5.0})]
        self.assertEqual([p["candidate_id"] for p in
                          pf.nondominated_sort(pts, self.OBJS)], ["C", "A"])

    def test_rank_front_prefers_target_hits_then_first_objective(self):
        objs = [{"metric": "a", "direction": "maximize", "target_min": 100.0},
                {"metric": "b", "direction": "maximize"}]
        low = pt("low", {"a": 95.0, "b": 1.0})       # 未达标
        high = pt("high", {"a": 105.0, "b": 0.5})    # 达标
        ranked = pf.rank_front([low, high], objs)
        self.assertEqual([p["candidate_id"] for p in ranked], ["high", "low"])

    def test_rank_front_tie_breaks_by_candidate_id(self):
        objs = [{"metric": "a", "direction": "maximize"}]
        b = pt("B", {"a": 10.0})
        a = pt("A", {"a": 10.0})
        ranked = pf.rank_front([b, a], objs)
        self.assertEqual([p["candidate_id"] for p in ranked], ["A", "B"])

    def test_budget_cap_defaults_and_validation(self):
        cap = pf.evaluate_budget_cap(None)
        self.assertEqual(cap, {"max_evaluations": 1000, "max_runtime_s": 600})
        with self.assertRaises(ValueError):
            pf.evaluate_budget_cap({"max_evaluations": 99})
        with self.assertRaises(ValueError):
            pf.evaluate_budget_cap({"max_runtime_s": 10})
        with self.assertRaises(ValueError):
            pf.evaluate_budget_cap({"max_evaluations": "many"})

    def test_minimize_direction_flips_utility(self):
        self.assertEqual(pf.utility(5.0, {"direction": "minimize"}), -5.0)


# ---------------------------------------------------------------------------
# 约束检查（§3.3 → /constraints/check）
# ---------------------------------------------------------------------------

class TestConstraintChecker(unittest.TestCase):
    def setUp(self):
        from optimization.service import ConstraintChecker
        self.chk = ConstraintChecker(DEFAULT_RULE_SET)

    def test_valid_formula_passes_with_no_violations(self):
        result = self.chk.check(FORMULA)
        self.assertTrue(result["passed"])
        blocking = [v for v in result["violations"]
                    if v["severity"] == "blocking"]
        self.assertEqual(blocking, [])

    def test_out_of_window_process_yields_blocking(self):
        bad = json.loads(json.dumps(FORMULA))
        bad["process"]["cure_temp_c"] = 80.0         # 低于 R-05 激活窗口下限
        result = self.chk.check(bad)
        self.assertFalse(result["passed"])
        self.assertTrue(any(v["severity"] == "blocking"
                            for v in result["violations"]))
        for v in result["violations"]:
            self.assertEqual(set(v), {"rule_id", "severity", "message"})

    def test_hint_level_excluded_from_response(self):
        unnamed = json.loads(json.dumps(FORMULA))
        unnamed["components"][0]["material_id"] = "bad-name"
        result = self.chk.check(unnamed)
        severities = {v["severity"] for v in result["violations"]}
        self.assertTrue(severities <= {"blocking", "warning"})

    def test_malformed_formula_raises(self):
        with self.assertRaises(FormulaError):
            self.chk.check({"components": []})
        with self.assertRaises(FormulaError):
            self.chk.check("not-a-formula")


# ---------------------------------------------------------------------------
# Pareto 任务：红线
# ---------------------------------------------------------------------------

class TestRunPareto(unittest.TestCase):
    def test_happy_path_succeeds_with_provenance(self):
        svc = make_service(values={"100.0": (110.0, 12.0),
                                   "110.0": (120.0, 14.0),
                                   "120.0": (105.0, 15.0)})
        status, task = svc.run_pareto(run_body())
        self.assertEqual(status, 202)
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(task["queue"], "batch")
        self.assertIn("TASK-", task["task_id"])
        run_id = task["result_ref"].split(":")[1]
        code, front = svc.get_front(run_id)
        self.assertEqual(code, 200)
        self.assertEqual(front["run_id"], run_id)
        self.assertEqual(front["provenance"]["model_version"], "M-v1.0.0")
        for p in front["points"]:
            self.assertEqual(set(p), {"candidate_id", "formula", "objectives"})
            for o in p["objectives"]:
                self.assertEqual(set(o), {"metric", "value", "ood_level",
                                          "intervals"})
                self.assertEqual(len(o["intervals"]), 3)

    def test_front_orders_by_first_objective(self):
        svc = make_service(values={"100.0": (110.0, 12.0),
                                   "110.0": (120.0, 14.0),
                                   "120.0": (105.0, 15.0)})
        _, task = svc.run_pareto(run_body())
        run_id = task["result_ref"].split(":")[1]
        _, front = svc.get_front(run_id)
        # 110.0 的 tg 最高（120）→ 排第一；若互不支配按首目标降序
        values = [next(o["value"] for o in p["objectives"]
                       if o["metric"] == "tg_like")
                  for p in front["points"]]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_severe_ood_point_removed(self):
        # phr=110 的候选 severe 拒答 → 整点剔除
        svc = make_service(values={"110.0": (0.0, 0.0)}, ood="severe")
        # 需按候选区分 OOD：换 predictor 逐点判定
        def predictor(formula):
            ood_lv = "severe" if formula["components"][0]["phr"] == 110.0 \
                else "none"
            base = make_predictor({"110.0": (999.0, 999.0)})(formula)
            for m in base["metrics"]:
                base["metrics"][m]["ood_level"] = ood_lv
            return base
        svc2 = ParetoService(predictor, proposer=make_proposer(
            [100.0, 110.0, 120.0]), rule_set=DEFAULT_RULE_SET)
        _, task = svc2.run_pareto(run_body())
        self.assertEqual(task["status"], "succeeded")
        run_id = task["result_ref"].split(":")[1]
        _, front = svc2.get_front(run_id)
        phrs = [c["phr"] for p in front["points"]
                for c in p["formula"]["components"][:1]]
        self.assertNotIn(110.0, phrs)

    def test_skew_rejected_and_task_fails_when_all_points_skew(self):
        svc = make_service(feature_set_version="FS-v2.0")   # 与请求 FS-v1.0 不符
        status, task = svc.run_pareto(run_body())
        self.assertEqual(status, 202)
        self.assertEqual(task["status"], "failed")
        self.assertFalse(task["failure"]["reason"] == "")
        self.assertTrue(task["failure"]["retryable"])

    def test_mixed_provenance_points_excluded(self):
        # 第二个候选返回不同 model_version → 剔除，其余照常
        def predictor(formula):
            base = make_predictor({
                "110.0": (120.0, 14.0),
                "120.0": (125.0, 15.0),
            })(formula)
            if formula["components"][0]["phr"] == 120.0:
                base["provenance"] = {**PROV, "model_version": "M-v9.9.9"}
            return base
        svc = ParetoService(predictor, proposer=make_proposer(
            [100.0, 110.0, 120.0]), rule_set=DEFAULT_RULE_SET)
        _, task = svc.run_pareto(run_body())
        self.assertEqual(task["status"], "succeeded")
        run_id = task["result_ref"].split(":")[1]
        _, front = svc.get_front(run_id)
        # 前沿 provenance 是单对象且来自未混入的版本
        self.assertEqual(front["provenance"]["model_version"], "M-v1.0.0")

    def test_constraint_blocked_candidates_never_reach_predictor(self):
        calls = {"n": 0}

        def counting_predictor(formula):
            calls["n"] += 1
            return make_predictor()(formula)

        def bad_proposer(budget):
            bad = json.loads(json.dumps(FORMULA))
            bad["process"]["cure_temp_c"] = 80.0     # R-05 阻断级违规
            return [bad, json.loads(json.dumps(FORMULA))]

        svc = ParetoService(counting_predictor, proposer=bad_proposer,
                            rule_set=DEFAULT_RULE_SET)
        _, task = svc.run_pareto(run_body())
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(calls["n"], 1)              # 违规候选不占推理预算

    def test_budget_limits_evaluations(self):
        counter = {"n": 0}

        def counting(formula):
            counter["n"] += 1
            return make_predictor()(formula)

        svc = ParetoService(counting, proposer=make_proposer([100.0] * 150),
                            rule_set=DEFAULT_RULE_SET)
        _, task = svc.run_pareto(run_body(
            search_budget={"max_evaluations": 100, "max_runtime_s": 600}))
        self.assertEqual(task["status"], "succeeded")
        self.assertLessEqual(counter["n"], 100)
        self.assertGreater(counter["n"], 0)

    def test_no_front_after_rejections_fails_task_with_404_front(self):
        svc = make_service(ood="severe")             # 全部 severe → 前沿为空
        _, task = svc.run_pareto(run_body())
        self.assertEqual(task["status"], "failed")
        self.assertIn("failure", task)
        code, _ = svc.get_front("RUN-nonexistent")
        self.assertEqual(code, 404)

    def test_validation_errors(self):
        svc = make_service()
        with self.assertRaises(ValueError):
            svc.run_pareto({"constraints_ref": "x",
                            "feature_set_version": FS})     # 缺 objectives
        with self.assertRaises(ValueError):
            svc.run_pareto(run_body(objectives=[
                {"metric": "tg_like", "direction": "upward"}]))
        with self.assertRaises(ValueError):
            svc.run_pareto(run_body(feature_set_version="FS-1"))  # pattern
        with self.assertRaises(ValueError):
            svc.run_pareto(run_body(extra_field=1))          # 未知字段
        with self.assertRaises(ValueError):
            svc.run_pareto(run_body(objectives=[{
                "metric": "tg_like", "direction": "maximize",
                "foo": 1}]))                                  # 目标内未知字段

    def test_missing_proposer_is_configuration_error(self):
        svc = ParetoService(make_predictor(), proposer=None,
                            rule_set=DEFAULT_RULE_SET)
        with self.assertRaises(ConfigurationError):
            svc.run_pareto(run_body())

    def test_predictor_required_at_construction(self):
        with self.assertRaises(ConfigurationError):
            ParetoService(None, proposer=make_proposer([100.0]))

    def test_objectives_max_five(self):
        svc = make_service()
        six = [{"metric": f"m{i}", "direction": "maximize"}
               for i in range(6)]
        with self.assertRaises(ValueError):
            svc.run_pareto(run_body(objectives=six))


class TestIdempotency(unittest.TestCase):
    def test_replay_marks_and_conflict(self):
        from optimization.service import IdempotencyConflict
        svc = make_service()
        status, _ = svc.idempotent(
            "T-0001", "POST", "/pareto/run", "idem-key-0000000001",
            run_body(), lambda: svc.run_pareto(run_body()))
        status2, task2 = svc.idempotent(
            "T-0001", "POST", "/pareto/run", "idem-key-0000000001",
            run_body(), lambda: svc.run_pareto(run_body()))
        self.assertEqual(status, status2)
        self.assertTrue(task2.get("idempotency_replay"))
        with self.assertRaises(IdempotencyConflict):
            svc.idempotent("T-0001", "POST", "/pareto/run",
                           "idem-key-0000000001", run_body(extra=1),
                           lambda: svc.run_pareto(run_body()))


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

class TestHttpOptimization(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import threading
        import urllib.error
        import urllib.request
        from optimization.service import make_server

        cls.urllib = urllib.request
        cls._http_error = urllib.error.HTTPError
        cls.srv = make_server(make_predictor(
            {"100.0": (110.0, 12.0), "110.0": (120.0, 14.0)}),
            proposer=make_proposer([100.0, 110.0]),
            rule_set=DEFAULT_RULE_SET, host="127.0.0.1", port=0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _post(self, path, body, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8")
        req = self.urllib.Request(url, data=data, method="POST",
                                  headers={"Content-Type": "application/json",
                                           **(headers or {})})
        try:
            with self.urllib.urlopen(req) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except self._http_error as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _get(self, path, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = self.urllib.Request(url, method="GET", headers=headers or {})
        try:
            with self.urllib.urlopen(req) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except self._http_error as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    H = {"X-Tenant-Id": "T-0001", "Idempotency-Key": "opt-key-0000000001"}
    GH = {"X-Tenant-Id": "T-0001"}

    def test_constraints_check_endpoint(self):
        status, body = self._post("/constraints/check",
                                  {"formula": FORMULA}, self.H)
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"passed", "violations"})

    def test_pareto_run_then_front(self):
        status, task = self._post("/pareto/run", run_body(), self.H)
        self.assertEqual(status, 202)
        self.assertEqual(task["status"], "succeeded")
        run_id = task["result_ref"].split(":")[1]
        code, front = self._get(f"/pareto/runs/{run_id}/front?limit=1", self.GH)
        self.assertEqual(code, 200)
        self.assertEqual(len(front["points"]), 1)
        code, front_all = self._get(f"/pareto/runs/{run_id}/front", self.GH)
        self.assertGreaterEqual(len(front_all["points"]), 1)

    def test_front_unknown_run_404(self):
        code, body = self._get("/pareto/runs/RUN-missing/front", self.GH)
        self.assertEqual(code, 404)
        self.assertEqual(body["title"], "Not Found")

    def test_front_bad_limit_400(self):
        code, _ = self._get("/pareto/runs/RUN-x/front?limit=0", self.GH)
        self.assertEqual(code, 400)
        code, _ = self._get("/pareto/runs/RUN-x/front?limit=201", self.GH)
        self.assertEqual(code, 400)
        code, _ = self._get("/pareto/runs/RUN-x/front?limit=abc", self.GH)
        self.assertEqual(code, 400)

    def test_post_without_tenant_400(self):
        code, body = self._post("/pareto/run", run_body(),
                                {"Idempotency-Key": "opt-key-0000000001"})
        self.assertEqual(code, 400)
        self.assertEqual(body["title"], "Invalid Tenant")

    def test_post_without_idem_key_400(self):
        code, body = self._post("/pareto/run", run_body(),
                                {"X-Tenant-Id": "T-0001"})
        self.assertEqual(code, 400)
        self.assertEqual(body["title"], "Invalid Idempotency Key")

    def test_unknown_body_field_400(self):
        h = {"X-Tenant-Id": "T-0001", "Idempotency-Key": "opt-unknown-000001"}
        code, body = self._post("/pareto/run", run_body(foo=1), h)
        self.assertEqual(code, 400)
        self.assertEqual(body["type"].endswith("/errors/validation"), True)

    def test_idempotency_conflict_409(self):
        h = {"X-Tenant-Id": "T-0001", "Idempotency-Key": "opt-conflict-000001"}
        s1, _ = self._post("/constraints/check", {"formula": FORMULA}, h)
        s2, body = self._post("/constraints/check", {"formula": FORMULA,
                                                     "extra": 1}, h)
        self.assertEqual(s1, 200)
        self.assertEqual(s2, 409)
        self.assertEqual(body["type"].endswith("/errors/idempotency-conflict"),
                         True)

    def test_unknown_path_404(self):
        code, _ = self._get("/nope", self.GH)
        self.assertEqual(code, 404)

    def test_healthz(self):
        code, body = self._get("/healthz", self.GH)
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "ok")


if __name__ == "__main__":
    unittest.main()
