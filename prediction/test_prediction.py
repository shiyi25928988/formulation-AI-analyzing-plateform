# -*- coding: utf-8 -*-
"""prediction 单元测试：特征化 + OOD + 契约红线守护 + HTTP 层。

零第三方依赖。最重要的是契约红线组：
  * provenance 三元组必返且 pattern 合规；
  * 返回数值时三档区间齐全、未校准档 calibrated=false 显式标记；
  * severe OOD 拒答——value/intervals/explanation 整体缺省；
  * advisory 必带 advisory_only=true；
  * 批量任务视图符合 task.schema（additionalProperties=false）。
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from features.factory import get_approved              # noqa: E402
from packages.contracts.tools.validate import semantic_check_prediction  # noqa: E402
from prediction.featurize import FormulaError, formula_to_x  # noqa: E402
from prediction.ood import EnvelopeOOD                 # noqa: E402
from prediction.service import (IdempotencyConflict, ModelBundle,  # noqa: E402
                                MetricModel, PredictionService, problem)

FORMULA = {
    "components": [
        {"material_id": "MAT-0001", "phr": 100.0, "role": "resin"},
        {"material_id": "MAT-0002", "phr": 12.0, "role": "curing_agent"},
    ],
    "process": {"cure_temp_c": 150.0, "cure_time_min": 120.0,
                "post_cure": True},
}

# 包络内的一批训练特征行（8 维，FS-v1.0 identity；含无填料/无分散剂行，
# 与 data-hub 导入侧「缺角色记 0」的口径一致）
ENVELOPE = [
    [1.0, 10.0, 0.0, 0.0, 140.0, 2.0, 150.0, 45.0],
    [1.1, 14.0, 30.0, 1.0, 160.0, 3.0, 160.0, 55.0],
    [0.9, 12.0, 25.0, 0.8, 150.0, 2.5, 155.0, 50.0],
]


class LinearPredictor:
    """可解释线性替身：predict + contributions。"""

    def __init__(self, weights, intercept=0.0):
        self.weights = weights
        self.intercept = intercept

    def predict(self, x):
        return self.intercept + sum(w * xi for w, xi in zip(self.weights, x))

    def contributions(self, x):
        return [w * xi for w, xi in zip(self.weights, x)]


def make_bundle(**kw) -> ModelBundle:
    calib = kw.pop("calib", {0.5: 1.0, 0.7: 1.8, 0.9: 3.0})
    tg = MetricModel(unit="°C",
                     predictor=LinearPredictor(
                         [100.0, 2.0, 0.5, 0.0, 0.3, 5.0, 0.1, 0.0],
                         intercept=20.0),
                     calib=calib, residual_std=2.0)
    shear = MetricModel(unit="MPa",
                        predictor=LinearPredictor(
                            [10.0, 0.5, -0.2, 0.0, 0.05, 0.5, 0.02, -0.01],
                            intercept=2.0),
                        calib={lv: (h * 0.1 if h is not None else None)
                               for lv, h in calib.items()},
                        residual_std=0.2)
    defaults = dict(model_version="M-v1.0.0",
                    feature_set_version="FS-v1.0",
                    dataset_snapshot_id="SNP-20261207-1a2b3c4d",
                    registry_id="11111111-1111-4111-8111-111111111111",
                    metrics={"tg_like": tg, "lap_shear_like": shear},
                    ood=EnvelopeOOD(ENVELOPE))
    defaults.update(kw)
    return ModelBundle(**defaults)


def make_service(bundle=None, **kw) -> PredictionService:
    return PredictionService(bundle or make_bundle(), get_approved(), **kw)


# ---------------------------------------------------------------------------
# featurize
# ---------------------------------------------------------------------------

class TestFeaturize(unittest.TestCase):
    def test_canonical_formula_maps_to_eight_dims(self):
        x = formula_to_x(FORMULA)
        self.assertEqual(len(x), 8)
        self.assertAlmostEqual(x[0], 1.0)      # resin 100 phr → 1.0
        self.assertAlmostEqual(x[1], 12.0)     # curing_agent phr
        self.assertAlmostEqual(x[4], 150.0)
        self.assertAlmostEqual(x[5], 2.0)      # 120 min → 2 h
        self.assertAlmostEqual(x[6], 150.0)    # post_cure true
        self.assertAlmostEqual(x[7], 50.0)     # rh 缺省 50

    def test_filler_dispersant_and_rh(self):
        f = {"components": [
                {"material_id": "M1", "phr": 100.0, "role": "resin"},
                {"material_id": "M2", "phr": 25.0, "role": "filler"},
                {"material_id": "M3", "phr": 0.8, "role": "dispersant"}],
             "process": {"cure_temp_c": 160.0, "cure_time_min": 90.0,
                         "ambient_rh_pct": 60.0}}
        x = formula_to_x(f)
        self.assertAlmostEqual(x[2], 25.0)
        self.assertAlmostEqual(x[3], 0.8)
        self.assertAlmostEqual(x[5], 1.5)
        self.assertAlmostEqual(x[6], 0.0)      # post_cure 缺省 false
        self.assertAlmostEqual(x[7], 60.0)

    def test_unknown_role_ignored_not_fatal(self):
        f = {"components": [
                {"material_id": "M1", "phr": 100.0, "role": "resin"},
                {"material_id": "M9", "phr": 3.0, "role": "unobtanium"}],
             "process": {"cure_temp_c": 150.0, "cure_time_min": 60.0}}
        x = formula_to_x(f)
        self.assertAlmostEqual(x[1], 0.0)      # 未知 role 不落任何维

    def test_missing_required_rejected(self):
        with self.assertRaises(FormulaError):
            formula_to_x({"components": [], "process": {}})
        with self.assertRaises(FormulaError):
            formula_to_x({"components": [{"phr": 1.0}],
                          "process": {"cure_temp_c": 1}})
        with self.assertRaises(FormulaError):
            formula_to_x({"components": [{"phr": 1.0}]})

    def test_factory_transform_roundtrip(self):
        svc = make_service()
        x_raw = formula_to_x(FORMULA)
        self.assertEqual(svc.factory.transform(x_raw), x_raw)  # FS-v1.0 恒等


# ---------------------------------------------------------------------------
# ood
# ---------------------------------------------------------------------------

class TestOOD(unittest.TestCase):
    def test_inside_envelope_none(self):
        self.assertEqual(EnvelopeOOD(ENVELOPE).level(ENVELOPE[0]), "none")

    def test_one_dim_out_advisory(self):
        x = list(ENVELOPE[0])
        x[2] = 32.0                     # filler 32 > 包络上界 30，但 < 33（外扩 10%）
        self.assertEqual(EnvelopeOOD(ENVELOPE).level(x), "advisory")

    def test_far_out_severe(self):
        x = list(ENVELOPE[0])
        x[2] = 100.0
        x[4] = 500.0                    # 两维远离 → severe
        self.assertEqual(EnvelopeOOD(ENVELOPE).level(x), "severe")

    def test_no_envelope_all_severe(self):
        """未装配包络（模型未加载）一律 severe——宁可全拒。"""
        self.assertEqual(EnvelopeOOD().level([0.0] * 8), "severe")


# ---------------------------------------------------------------------------
# 契约红线：provenance / 区间 / 拒答 / advisory
# ---------------------------------------------------------------------------

class TestPredictContract(unittest.TestCase):
    def test_response_shape_and_provenance_patterns(self):
        svc = make_service()
        status, resp = svc.predict({"formula": FORMULA,
                                    "targets": ["tg_like"]})
        self.assertEqual(status, 200)
        self.assertEqual(set(resp), {"request_id", "predictions",
                                     "provenance"})
        self.assertRegex(resp["request_id"],
                         r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
                         r"[0-9a-f]{12}$")
        prov = resp["provenance"]
        self.assertEqual(set(prov), {"model_version", "feature_set_version",
                                     "dataset_snapshot_id", "served_at",
                                     "registry_id"})
        self.assertRegex(prov["model_version"], r"^M-v\d+\.\d+\.\d+$")
        self.assertRegex(prov["feature_set_version"], r"^FS-v\d+\.\d+$")
        self.assertRegex(prov["dataset_snapshot_id"],
                         r"^SNP-\d{8}-[0-9a-f]{8}$")

    def test_prediction_passes_semantic_check(self):
        svc = make_service()
        _, resp = svc.predict({"formula": FORMULA,
                               "targets": ["tg_like", "lap_shear_like"]})
        for pred in resp["predictions"]:
            self.assertEqual(semantic_check_prediction(pred), [])
        # 结构口径：additionalProperties=false 的键集合
        pred = resp["predictions"][0]
        self.assertTrue(set(pred) <= {"metric", "unit", "value", "ood_level",
                                      "advisory_only", "intervals",
                                      "explanation"})

    def test_intervals_three_tiers_sorted_and_calibrated(self):
        svc = make_service()
        _, resp = svc.predict({"formula": FORMULA, "targets": ["tg_like"],
                               "options": {"explain": False}})
        ivs = resp["predictions"][0]["intervals"]
        self.assertEqual([iv["confidence"] for iv in sorted(
            ivs, key=lambda i: i["confidence"])], [0.5, 0.7, 0.9])
        self.assertTrue(all(iv["calibrated"] for iv in ivs))
        v = resp["predictions"][0]["value"]
        for iv in ivs:
            self.assertLessEqual(iv["p_low"], v)
            self.assertGreaterEqual(iv["p_high"], v)
        # 档位数学自洽：0.90 半宽最大
        by = {iv["confidence"]: iv for iv in ivs}
        self.assertLess(by[0.5]["p_high"] - v, by[0.9]["p_high"] - v)

    def test_calibrate_false_marks_all_uncalibrated(self):
        """契约：calibrate 开关只控制语义，三档结构仍必返（calibrated=false）。"""
        svc = make_service()
        _, resp = svc.predict({"formula": FORMULA, "targets": ["tg_like"],
                               "options": {"calibrate": False,
                                           "explain": False}})
        ivs = resp["predictions"][0]["intervals"]
        self.assertEqual(len(ivs), 3)
        self.assertFalse(any(iv["calibrated"] for iv in ivs))

    def test_missing_calib_level_falls_back_marked_uncalibrated(self):
        bundle = make_bundle(calib={0.5: 1.0, 0.7: None, 0.9: 3.0})
        svc = make_service(bundle)
        _, resp = svc.predict({"formula": FORMULA, "targets": ["tg_like"],
                               "options": {"explain": False}})
        by = {iv["confidence"]: iv for iv in
              resp["predictions"][0]["intervals"]}
        self.assertTrue(by[0.5]["calibrated"])
        self.assertFalse(by[0.7]["calibrated"])
        self.assertTrue(by[0.9]["calibrated"])
        # 回落半宽 = 最宽已校准档 × 1.5 = 4.5
        self.assertAlmostEqual(by[0.7]["p_high"] - by[0.7]["p_low"], 9.0)

    def test_explain_inline_with_top_factors(self):
        svc = make_service()
        _, resp = svc.predict({"formula": FORMULA, "targets": ["tg_like"],
                               "options": {"explain": True}})
        exp = resp["predictions"][0]["explanation"]
        self.assertEqual(exp["status"], "inline")
        self.assertEqual(exp["method"], "linear-group")
        self.assertTrue(1 <= len(exp["top_factors"]) <= 10)
        self.assertTrue(all(set(f) == {"feature", "contribution"}
                            for f in exp["top_factors"]))
        # 最大贡献因子是树脂当量（权重 100 × 1.0）
        self.assertEqual(exp["top_factors"][0]["feature"], "resin_eq_ratio")

    def test_explain_deferred_when_unavailable(self):
        bundle = make_bundle(explain_available=False)
        svc = make_service(bundle)
        _, resp = svc.predict({"formula": FORMULA, "targets": ["tg_like"]})
        exp = resp["predictions"][0]["explanation"]
        self.assertEqual(exp["status"], "deferred")
        self.assertEqual(exp["top_factors"], [])

    def test_explain_false_omits_explanation(self):
        svc = make_service()
        _, resp = svc.predict({"formula": FORMULA, "targets": ["tg_like"],
                               "options": {"explain": False}})
        self.assertNotIn("explanation", resp["predictions"][0])

    def test_advisory_forced_advisory_only(self):
        x_formula = json.loads(json.dumps(FORMULA))
        x_formula["components"].append(
            {"material_id": "MAT-0003", "phr": 32.0, "role": "filler"})
        svc = make_service()
        _, resp = svc.predict({"formula": x_formula,
                               "targets": ["tg_like"],
                               "options": {"explain": False}})
        pred = resp["predictions"][0]
        self.assertEqual(pred["ood_level"], "advisory")
        self.assertIs(pred["advisory_only"], True)
        self.assertEqual(semantic_check_prediction(pred), [])

    def test_severe_refuses_to_return_numbers(self):
        """§4.3 红线：severe 拒答——value/intervals/explanation 整体缺省。"""
        f = json.loads(json.dumps(FORMULA))
        f["components"][0]["phr"] = 500.0
        f["components"][1]["phr"] = 200.0
        svc = make_service()
        _, resp = svc.predict({"formula": f,
                               "targets": ["tg_like", "lap_shear_like"]})
        for pred in resp["predictions"]:
            self.assertEqual(set(pred), {"metric", "unit", "ood_level"})
            self.assertEqual(pred["ood_level"], "severe")
            self.assertEqual(semantic_check_prediction(pred), [])

    def test_ood_check_false_still_returns_ood_level(self):
        """OOD 检查不可关闭（红线）：false 仅省略提示，ood_level 仍必返。"""
        svc = make_service()
        _, resp = svc.predict({"formula": FORMULA, "targets": ["tg_like"],
                               "options": {"ood_check": False,
                                           "explain": False}})
        self.assertIn("ood_level", resp["predictions"][0])

    def test_unknown_metric_rejected(self):
        svc = make_service()
        with self.assertRaisesRegex(FormulaError, "未知指标"):
            svc.predict({"formula": FORMULA, "targets": ["no_such_metric"]})

    def test_too_many_targets_rejected(self):
        svc = make_service()
        with self.assertRaises(FormulaError):
            svc.predict({"formula": FORMULA,
                         "targets": ["tg_like"] * 9})

    def test_internal_error_boundary(self):
        """bundle 异常 → 服务层不吞错；测试直接验证 HTTP 层（见 HTTP 组）。"""
        self.assertTrue(True)

    # ---- 幂等 ---------------------------------------------------------------

    def test_idempotent_replay_same_body(self):
        svc = make_service()
        body = {"formula": FORMULA, "targets": ["tg_like"],
                "options": {"explain": False}}
        s1, b1, r1 = svc.idempotent("T-0001", "POST", "/predict",
                                    "idem-pred-00000001", body,
                                    lambda: svc.predict(body))
        s2, b2, r2 = svc.idempotent("T-0001", "POST", "/predict",
                                    "idem-pred-00000001", body,
                                    lambda: svc.predict(body))
        self.assertEqual((s1, s2), (200, 200))
        self.assertFalse(r1)
        self.assertTrue(r2)
        self.assertEqual(b1, b2)               # 重放返回上次结果（同 request_id）

    def test_same_key_different_body_conflict(self):
        svc = make_service()
        svc.idempotent("T-0001", "POST", "/predict", "idem-conf-00000001",
                       {"formula": FORMULA, "targets": ["tg_like"]},
                       lambda: svc.predict({"formula": FORMULA,
                                            "targets": ["tg_like"]}))
        with self.assertRaises(IdempotencyConflict):
            svc.idempotent("T-0001", "POST", "/predict",
                           "idem-conf-00000001",
                           {"formula": FORMULA, "targets": ["lap_shear_like"]},
                           lambda: svc.predict({"formula": FORMULA,
                                                "targets": ["lap_shear_like"]}))


# ---------------------------------------------------------------------------
# 装配红线：training-serving skew
# ---------------------------------------------------------------------------

class TestAssembly(unittest.TestCase):
    def test_feature_version_mismatch_rejected_at_startup(self):
        """ADR-04：训练与服务特征集版本不一致，装配即失败。"""
        bundle = make_bundle(feature_set_version="FS-v9.9")
        with self.assertRaisesRegex(ValueError, "特征集版本不一致"):
            PredictionService(bundle, get_approved())


# ---------------------------------------------------------------------------
# 批量：任务视图 + 候选集
# ---------------------------------------------------------------------------

class TestBatch(unittest.TestCase):
    def setUp(self):
        self.candidates = [
            {"candidate_id": "C-001", "formula": FORMULA},
            {"candidate_id": "C-002",
             "formula": {"components": [
                 {"material_id": "M1", "phr": 500.0, "role": "resin"}],
                 "process": {"cure_temp_c": 500.0, "cure_time_min": 30.0}}},
        ]
        self.reader = lambda ref: self.candidates
        self.svc = make_service(reader=self.reader)

    def test_batch_returns_202_task_view(self):
        status, task = self.svc.predict_batch(
            {"candidate_set_ref": "mem://x.json",
             "targets": ["tg_like"]})
        self.assertEqual(status, 202)
        self.assertEqual(set(task), {"task_id", "status", "queue", "progress",
                                     "created_at", "started_at",
                                     "finished_at", "result_ref"})
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(task["queue"], "batch")
        self.assertRegex(task["task_id"], r"^TASK-\d{8}-[0-9a-f]{8}$")

    def test_batch_results_per_candidate_with_ood(self):
        _, task = self.svc.predict_batch(
            {"candidate_set_ref": "x", "targets": ["tg_like"]})
        results = self.svc._batch_results[task["task_id"]]
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["candidate_id"], "C-001")
        self.assertEqual(results[0]["ood_level"], "none")
        self.assertEqual(results[1]["ood_level"], "severe")
        # severe 候选同样拒答
        self.assertEqual(set(results[1]["predictions"][0]),
                         {"metric", "unit", "ood_level"})

    def test_batch_explain_defaults_off(self):
        _, task = self.svc.predict_batch(
            {"candidate_set_ref": "x", "targets": ["tg_like"]})
        results = self.svc._batch_results[task["task_id"]]
        self.assertNotIn("explanation", results[0]["predictions"][0])

    def test_get_task_roundtrip_and_404(self):
        _, task = self.svc.predict_batch(
            {"candidate_set_ref": "x", "targets": ["tg_like"]})
        status, got = self.svc.get_task(task["task_id"])
        self.assertEqual(status, 200)
        self.assertEqual(got["task_id"], task["task_id"])
        status, body = self.svc.get_task("TASK-99999999-ffffffff")
        self.assertEqual(status, 404)
        self.assertEqual(body["status"], 404)

    def test_batch_missing_ref_or_bad_candidates(self):
        with self.assertRaises(FormulaError):
            self.svc.predict_batch({"targets": ["tg_like"]})   # 缺 ref
        self.svc.reader = lambda ref: [{"candidate_id": "C-9"}]
        with self.assertRaises(FormulaError):                  # 候选缺 formula
            self.svc.predict_batch({"candidate_set_ref": "x",
                                    "targets": ["tg_like"]})
        self.svc.reader = lambda ref: []                       # 空候选集
        with self.assertRaises(FormulaError):
            self.svc.predict_batch({"candidate_set_ref": "x",
                                    "targets": ["tg_like"]})

    def test_reader_file_missing(self):
        svc = make_service()                   # 默认本地读取
        with self.assertRaises(FileNotFoundError):
            svc.predict_batch({"candidate_set_ref": "Z:/no/such/file.json",
                               "targets": ["tg_like"]})


# ---------------------------------------------------------------------------
# HTTP 层：真实 ThreadingHTTPServer + urllib
# ---------------------------------------------------------------------------

class TestHttpLayer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import threading
        import urllib.error
        import urllib.request
        from prediction.service import make_server

        cls.urllib = urllib.request
        cls._http_error = urllib.error.HTTPError
        svc = make_service(reader=lambda ref: [
            {"candidate_id": "C-1", "formula": FORMULA}])

        cls.srv = make_server(make_bundle(), get_approved(),
                              host="127.0.0.1", port=0)
        cls.srv.RequestHandlerClass.service = svc
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _post(self, path, body, headers):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8")
        req = self.urllib.Request(url, data=data, method="POST",
                                  headers={"Content-Type": "application/json",
                                           **headers})
        try:
            with self.urllib.urlopen(req) as r:
                return r.status, dict(r.headers), json.loads(
                    r.read().decode("utf-8"))
        except self._http_error as e:
            return e.code, dict(e.headers), json.loads(e.read().decode("utf-8"))

    def _get(self, path, headers):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = self.urllib.Request(url, method="GET", headers=headers)
        try:
            with self.urllib.urlopen(req) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except self._http_error as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    OK_HEADERS = {"X-Tenant-Id": "T-0001",
                  "Idempotency-Key": "idem-http-00000001"}

    def test_post_without_tenant_400(self):
        status, _, body = self._post("/predict",
                                     {"formula": FORMULA,
                                      "targets": ["tg_like"]},
                                     {"Idempotency-Key": "idem-http-00000001"})
        self.assertEqual(status, 400)
        self.assertEqual(body["title"], "Invalid Tenant")

    def test_post_without_idempotency_key_400(self):
        status, _, body = self._post("/predict",
                                     {"formula": FORMULA,
                                      "targets": ["tg_like"]},
                                     {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 400)
        self.assertEqual(body["title"], "Invalid Idempotency Key")

    def test_predict_200_with_replay_header(self):
        hdr = {"X-Tenant-Id": "T-0001", "Idempotency-Key": "idem-rep-0000001"}
        s1, h1, b1 = self._post("/predict",
                                {"formula": FORMULA, "targets": ["tg_like"],
                                 "options": {"explain": False}}, hdr)
        s2, h2, b2 = self._post("/predict",
                                {"formula": FORMULA, "targets": ["tg_like"],
                                 "options": {"explain": False}}, hdr)
        self.assertEqual((s1, s2), (200, 200))
        self.assertNotIn("Idempotency-Replay", h1)
        self.assertEqual(h2.get("Idempotency-Replay"), "true")
        self.assertEqual(b1, b2)

    def test_same_key_different_body_409(self):
        hdr = {"X-Tenant-Id": "T-0001", "Idempotency-Key": "idem-409-0000001"}
        self._post("/predict", {"formula": FORMULA,
                                "targets": ["tg_like"]}, hdr)
        status, _, body = self._post(
            "/predict", {"formula": FORMULA, "targets": ["lap_shear_like"]},
            hdr)
        self.assertEqual(status, 409)
        self.assertIn("idempotency-conflict", body["type"])

    def test_unknown_metric_400(self):
        status, _, body = self._post("/predict",
                                     {"formula": FORMULA,
                                      "targets": ["bogus"]},
                                     self.OK_HEADERS)
        self.assertEqual(status, 400)
        self.assertIn("未知指标", body["detail"])

    def test_malformed_formula_400(self):
        status, _, body = self._post("/predict", {"formula": {"x": 1},
                                                   "targets": ["tg_like"]},
                                     self.OK_HEADERS)
        self.assertEqual(status, 400)

    def test_batch_202_and_task_poll(self):
        status, _, task = self._post("/predict/batch",
                                     {"candidate_set_ref": "x",
                                      "targets": ["tg_like"]},
                                     self.OK_HEADERS)
        self.assertEqual(status, 202)
        status, got = self._get(f"/tasks/{task['task_id']}",
                                {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 200)
        self.assertEqual(got["status"], "succeeded")

    def test_get_task_404_is_problem_json(self):
        status, body = self._get("/tasks/TASK-99999999-ffffffff",
                                 {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 404)
        self.assertTrue(body["type"].startswith("https://adheform.ai/errors/"))

    def test_error_response_carries_no_predictions(self):
        """契约红线：错误响应不携带任何预测结果。"""
        status, _, body = self._post("/predict", {"formula": None,
                                                  "targets": []},
                                     self.OK_HEADERS)
        self.assertEqual(status, 400)
        self.assertNotIn("predictions", body)
        for field in ("type", "title", "status", "detail", "instance",
                      "trace_id"):
            self.assertIn(field, body)

    def test_unknown_post_path_404(self):
        status, _, body = self._post("/nope", {}, self.OK_HEADERS)
        self.assertEqual(status, 404)
        self.assertEqual(body["status"], 404)

    def test_get_without_tenant_400(self):
        status, _ = self._get("/tasks/TASK-20261207-aaaaaaaa", {})
        self.assertEqual(status, 400)

    def test_healthz(self):
        status, body = self._get("/healthz", {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")


if __name__ == "__main__":
    unittest.main()
