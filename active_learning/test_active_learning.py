# -*- coding: utf-8 -*-
"""active-learning-svc 测试（R3.8，服务层）。

采集函数纯函数 + 服务两操作 + 端口缺失拒绝 + 运行时契约门禁 + 幂等。
HTTP 层待接（与 optimization R3.7 同节奏，先钉死服务层红线）。
"""
from __future__ import annotations

import json
import unittest

from active_learning import acquisition as acq
from active_learning.acquisition import ConfigurationError
from active_learning.service import (ActiveLearningService,
                                     IdempotencyConflict)
from prediction.ood import EnvelopeOOD
from prediction.service import ModelBundle

FORMULA = {"components": [
    {"material_id": "MAT-1", "phr": 100, "role": "resin"},
    {"material_id": "MAT-2", "phr": 5, "role": "curing_agent"},
    {"material_id": "MAT-3", "phr": 30, "role": "filler"},
], "process": {"cure_temp_c": 150, "cure_time_min": 60, "post_cure": True}}


def make_pool(n=12, spread=True):
    """候选池：n 个点，x 沿第 0 维铺开（其余常数），formula 同一模板。"""
    out = []
    for i in range(n):
        x = [0.1 * i, 10.0, 30.0, 1.0, 150.0, 3.0, 100.0, 40.0]
        if not spread:
            x = [0.5, 10.0, 30.0, 1.0, 150.0, 3.0, 100.0, 40.0]
        out.append({"candidate_id": f"C-{i:03d}", "x": x,
                    "formula": json.loads(json.dumps(FORMULA))})
    return out


class _Surrogate:
    """点估计 + bagged std；X_fit 模拟已标注训练输入（novelty 探索项）。"""

    def __init__(self, slope=1.0, std=1.0, x_fit=None):
        self.slope, self.std = slope, std
        self.X_fit = x_fit or []

    def predict(self, x):
        return self.slope * x[0]

    def predict_std(self, x):
        return self.std


def make_bundle(**kw) -> ModelBundle:
    return ModelBundle(
        model_version=kw.get("model_version", "M-v1.0.0"),
        feature_set_version=kw.get("feature_set_version", "FS-v1.0"),
        dataset_snapshot_id=kw.get("dataset_snapshot_id",
                                   "SNP-20261207-deadbeef"),
        registry_id=kw.get("registry_id", "REG-0001"),
        metrics={})


def make_svc(**kw) -> ActiveLearningService:
    kw.setdefault("surrogate", _Surrogate())
    kw.setdefault("pool_reader", lambda ref: make_pool())
    return ActiveLearningService(make_bundle(**{
        k: kw.pop(k) for k in list(kw)
        if k in ("model_version", "feature_set_version",
                 "dataset_snapshot_id", "registry_id")}), **kw)


def body(**kw) -> dict:
    b = {"objective": {"metric": "tg_like", "target_min": 120.0},
         "batch_size": 3, "candidate_pool_ref": "pool://t0",
         "model_version": "M-v1.0.0",
         "feature_set_version": "FS-v1.0",
         "strategy": "active_ucb"}
    b.update(kw)
    return b


# ---------------------------------------------------------------------------
# 采集函数
# ---------------------------------------------------------------------------

class TestAcquisition(unittest.TestCase):
    def test_ucb_prefers_unexplored_region(self):
        # 点估计相同 → 探索项决定排序：离已标注点远的先选
        xs = [[float(i), 0, 0, 0, 0, 0, 0, 0] for i in range(6)]
        preds = [1.0] * 6
        labeled = [[0.0, 0, 0, 0, 0, 0, 0, 0]]      # 只覆盖 x0=0
        g = acq.score_ucb(xs, preds, labeled)
        self.assertEqual(sorted(range(6), key=lambda i: g[i],
                                reverse=True)[0], 5)

    def test_ucb_matches_replay_reference(self):
        # §17.2 口径回归：与回放实现同输入同排序（β=0.8）
        xs = [c["x"] for c in make_pool(8)]
        preds = [0.3 * x[0] for x in xs]
        g = acq.score_ucb(xs, preds, [xs[0]])
        self.assertEqual(max(range(8), key=lambda i: g[i]), 7)

    def test_ei_positive_above_target_and_grows_with_sigma(self):
        g1 = acq.score_ei([130.0], [1.0], 120.0)
        g2 = acq.score_ei([130.0], [5.0], 120.0)
        self.assertGreater(g1[0], 0.0)
        self.assertGreater(g2[0], g1[0])            # 不确定性越大 EI 越高
        g3 = acq.score_ei([100.0], [0.0], 120.0)    # σ=0 且低于目标 → 0
        self.assertEqual(g3[0], 0.0)

    def test_select_diverse_respects_min_distance(self):
        xs = [[float(i)] for i in range(10)]        # 归一化后步长 1/9
        gains = [9 - i for i in range(10)]          # 贪心偏好靠前
        idx = acq.select_diverse(gains, xs, 3, 0.35)
        self.assertEqual(idx, [0, 4, 8])            # 3/9≈0.33 < 0.35 跳近邻
        idx0 = acq.select_diverse(gains, xs, 3, 0.0)
        self.assertEqual(idx0, [0, 1, 2])           # 无约束时纯贪心

    def test_latin_covers_layers(self):
        xs = [[float(i), float(i % 4)] for i in range(12)]
        idx = acq.latin_indices(xs, 4)
        self.assertEqual(len(idx), 4)
        self.assertEqual(len(set(idx)), 4)
        # 第 0 维至少跨 3 个不同层（k=4 分层）
        cells = {min(3, int(v[0] / 11 * 4)) for v in (xs[i] for i in idx)}
        self.assertGreaterEqual(len(cells), 3)

    def test_maximin_spreads_points(self):
        xs = [[float(i)] for i in range(10)]
        idx = acq.maximin_indices(xs, 3)
        self.assertEqual(len(idx), 3)
        first, second, third = sorted(idx)
        self.assertGreaterEqual(min(second - first, third - second), 3)


# ---------------------------------------------------------------------------
# 服务层
# ---------------------------------------------------------------------------

class TestRecommend(unittest.TestCase):
    def test_ucb_success_shape_and_provenance(self):
        svc = make_svc()
        status, task = svc.recommend(body())
        self.assertEqual(status, 202)
        self.assertEqual(task["status"], "succeeded")
        self.assertTrue(task["result_ref"].startswith("recommendation:RB-"))
        bid = task["result_ref"].split(":", 1)[1]
        code, rec = svc.get_recommendations(bid)
        self.assertEqual(code, 200)
        self.assertEqual(set(rec), {"batch_id", "strategy", "candidates",
                                    "provenance"})
        self.assertEqual(rec["strategy"], "active_ucb")
        self.assertEqual(len(rec["candidates"]), 3)
        c = rec["candidates"][0]
        self.assertEqual(set(c), {"candidate_id", "formula", "expected_gain",
                                  "ood_level"})   # 无 intervals（未校准红线）
        self.assertIn(c["ood_level"], ("none", "advisory", "severe"))
        p = rec["provenance"]
        self.assertEqual(set(p), {"model_version", "feature_set_version",
                                  "dataset_snapshot_id", "served_at",
                                  "registry_id"})
        self.assertEqual(p["model_version"], "M-v1.0.0")

    def test_event_published_with_runtime_contract_gate(self):
        svc = make_svc()
        svc.recommend(body())
        self.assertEqual(len(svc._published), 1)
        etype, payload = svc._published[0]
        self.assertEqual(etype, "RecommendationIssued")
        self.assertEqual(
            set(payload), {"recommendation_batch_id", "candidates",
                           "strategy", "model_version"})
        row = payload["candidates"][0]
        self.assertEqual(set(row), {"candidate_id", "x", "expected_gain"})
        self.assertEqual(len(row["x"]), 8)

    def test_event_gate_blocks_wrong_publisher(self):
        svc = make_svc()
        with self.assertRaises(Exception):
            svc.emit("FormulaImported", {"import_batch_id": "IMP-x",
                                         "row_count": 1})
        self.assertEqual(svc._published, [])

    def test_event_gate_blocks_bad_payload(self):
        svc = make_svc()
        with self.assertRaises(Exception):
            svc.emit("RecommendationIssued", {"recommendation_batch_id": "R",
                                              "candidates": [],
                                              "strategy": "active_ucb",
                                              "model_version": "M-v1.0.0"})
        self.assertEqual(svc._published, [])

    def test_severe_ood_disclosed_not_dropped(self):
        # 红线级语义差异：AL 披露 severe（前端强制复核），不拒答不剔除
        svc = make_svc()                            # 空包络 → 全 severe
        _, task = svc.recommend(body())
        self.assertEqual(task["status"], "succeeded")
        _, rec = svc.get_recommendations(
            task["result_ref"].split(":", 1)[1])
        self.assertTrue(rec["candidates"])
        self.assertTrue(all(c["ood_level"] == "severe"
                            for c in rec["candidates"]))

    def test_ei_strategy_uses_target_min(self):
        # target 提高到池内点估计之上 → EI 由不确定性主导，仍能选出批次
        svc = make_svc()
        b = body(strategy="active_ei",
                 objective={"metric": "tg_like", "target_min": 9.0})
        status, task = svc.recommend(b)
        self.assertEqual(task["status"], "succeeded")
        _, rec = svc.get_recommendations(
            task["result_ref"].split(":", 1)[1])
        self.assertEqual(rec["strategy"], "active_ei")
        self.assertEqual(len(rec["candidates"]), 3)

    def test_doe_cold_start_without_surrogate(self):
        svc = make_svc(surrogate=None)
        for strat in ("doe_latin", "doe_full_fractional"):
            status, task = svc.recommend(body(strategy=strat))
            self.assertEqual(task["status"], "succeeded", strat)
            self.assertTrue(task["result_ref"].startswith("recommendation:"))

    def test_batch_size_respected_and_capped_by_pool(self):
        svc = make_svc()
        _, task = svc.recommend(body(batch_size=24))
        _, rec = svc.get_recommendations(
            task["result_ref"].split(":", 1)[1])
        self.assertEqual(len(rec["candidates"]), 12)   # 池只有 12 个

    def test_diversity_constraint_applied(self):
        pool = make_pool(12)
        for c in pool:
            c["x"][0] = 0.0                        # 全部同点 → 近邻
        svc = make_svc(pool_reader=lambda ref: pool)
        _, task = svc.recommend(body(
            batch_size=4, diversity_constraint={"min_distance": 0.5}))
        _, rec = svc.get_recommendations(
            task["result_ref"].split(":", 1)[1])
        self.assertEqual(len(rec["candidates"]), 1)  # 去冗余后只剩 1 个


class TestValidation(unittest.TestCase):
    def setUp(self):
        self.svc = make_svc()

    def _assert_reject(self, mut):
        b = body()
        mut(b)
        with self.assertRaises(ValueError):
            self.svc.recommend(b)

    def test_unknown_and_missing_fields(self):
        self._assert_reject(lambda b: b.update(foo=1))
        self._assert_reject(lambda b: b.pop("batch_size"))
        self._assert_reject(lambda b: b.pop("candidate_pool_ref"))

    def test_batch_size_bounds(self):
        for bad in (0, 25, "3", 2.5, True):
            with self.assertRaises(ValueError):
                self.svc.recommend(body(batch_size=bad))
        self.svc.recommend(body(batch_size=1))       # 边界合法
        self.svc.recommend(body(batch_size=24))

    def test_model_version_pattern_and_strategy_enum(self):
        self._assert_reject(lambda b: b.update(model_version="MV-1.0.0"))
        self._assert_reject(lambda b: b.update(strategy="greedy"))

    def test_feature_set_skew_rejected(self):
        with self.assertRaises(ValueError):
            self.svc.recommend(body(feature_set_version="FS-v9.9"))

    def test_diversity_negative_rejected(self):
        self._assert_reject(lambda b: b.update(
            diversity_constraint={"min_distance": -0.1}))

    def test_objective_shape(self):
        self._assert_reject(lambda b: b.update(objective={"metric": "x"}))
        self._assert_reject(lambda b: b.update(
            objective={"metric": "x", "target_min": 1, "extra": 2}))
        self._assert_reject(lambda b: b.update(
            objective={"metric": "", "target_min": 1}))


class TestPorts(unittest.TestCase):
    def test_missing_pool_reader_refuses(self):
        svc = make_svc(pool_reader=None)
        _, task = svc.recommend(body())
        self.assertEqual(task["status"], "failed")
        self.assertTrue(task["failure"]["retryable"])
        code, rec = svc.get_recommendations("RB-none")
        self.assertEqual(code, 404)

    def test_missing_surrogate_for_active_refuses(self):
        svc = make_svc(surrogate=None)
        _, task = svc.recommend(body())
        self.assertEqual(task["status"], "failed")
        self.assertIn("surrogate", task["failure"]["reason"])

    def test_empty_pool_fails_not_retries(self):
        svc = make_svc(pool_reader=lambda ref: [])
        _, task = svc.recommend(body())
        self.assertEqual(task["status"], "failed")
        self.assertFalse(task["failure"]["retryable"])

    def test_malformed_pool_rows_rejected(self):
        bad = [{"candidate_id": "C-1", "x": [1, 2]}]        # 缺 formula
        svc = make_svc(pool_reader=lambda ref: bad)
        _, task = svc.recommend(body())
        self.assertEqual(task["status"], "failed")
        bad2 = [{"candidate_id": "C-1", "x": ["a"], "formula": FORMULA}]
        svc = make_svc(pool_reader=lambda ref: bad2)
        _, task = svc.recommend(body())
        self.assertEqual(task["status"], "failed")

    def test_none_in_feature_vector_treated_as_zero(self):
        pool = make_pool(3)
        pool[1]["x"][3] = None
        svc = make_svc(pool_reader=lambda ref: pool)
        _, task = svc.recommend(body())
        self.assertEqual(task["status"], "succeeded")


class TestIdempotency(unittest.TestCase):
    def test_replay_and_conflict(self):
        svc = make_svc()
        s1, t1, r1 = svc.idempotent("T-0001", "idem-key-0000000001",
                                    body(), lambda: svc.recommend(body()))
        s2, t2, r2 = svc.idempotent("T-0001", "idem-key-0000000001",
                                    body(), lambda: svc.recommend(body()))
        self.assertEqual((s1, r1), (202, False))
        self.assertEqual((s2, r2), (202, True))
        self.assertEqual(t1["task_id"], t2["task_id"])  # 重放返回上次结果
        with self.assertRaises(IdempotencyConflict):
            svc.idempotent("T-0001", "idem-key-0000000001",
                           body(batch_size=5),
                           lambda: svc.recommend(body(batch_size=5)))


class TestBatchWriter(unittest.TestCase):
    """R3.13 批次落表端口：成功推荐写 recommendation（001 + 006 batch_code）。

    立场：先持久化后广播；落表失败 = 批次失败（retryable）——契约批次
    标识不入库的批次不允许对外发布，否则 experiment-svc 无法按 code
    解析采纳（批次语义悬空）。
    """

    def test_writer_called_on_success(self):
        calls = []
        svc = make_svc(batch_writer=calls.append)
        _, task = svc.recommend(body())
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(len(calls), 1)
        rec = calls[0]
        self.assertRegex(rec["batch_code"], r"^RB-\d{8}-[0-9a-f]{8}$")
        self.assertEqual(rec["batch_code"],
                         task["result_ref"].split(":", 1)[1])
        self.assertEqual(rec["model_version"], "M-v1.0.0")
        self.assertEqual(len(rec["candidates"]), 3)
        self.assertEqual(
            set(rec["scores"]),
            {c["candidate_id"] for c in rec["candidates"]})

    def test_writer_failure_fails_batch_retryable(self):
        def boom(rec):
            raise RuntimeError("db down")
        svc = make_svc(batch_writer=boom)
        _, task = svc.recommend(body())
        self.assertEqual(task["status"], "failed")
        self.assertTrue(task["failure"]["retryable"])
        self.assertIn("落表失败", task["failure"]["reason"])

    def test_no_writer_skips_persist(self):
        """batch_writer 缺省 = 不落表（服务层单测口径；生产装配必配）。"""
        svc = make_svc()
        _, task = svc.recommend(body())
        self.assertEqual(task["status"], "succeeded")

    def test_pg_batch_writer_lands_real_row(self):
        """pg_batch_writer：真 DDL 行形状（uuid FK 图谱 + 006 batch_code）。"""
        import sys as _sys
        from pathlib import Path
        root = str(Path(__file__).resolve().parent.parent)
        if root not in _sys.path:
            _sys.path.insert(0, root)
        from web.demo_stack import DemoStore
        from active_learning.service import pg_batch_writer

        store = DemoStore(tenant_id="T-0001", project_id="P-DEMO")
        store.insert("project", {"code": "P-0001", "name": "p"})
        pid = store.resolve_master("project", "P-0001")
        snap = store.insert("dataset_snapshot", {
            "code": "SNP-20261207-aaaaaa01", "scope_json": {},
            "storage_ref": "minio://s.json", "row_count": 0,
            "content_hash": "sha256:" + "0" * 64, "created_by": "t"})
        doe = store.insert("doe_design", {
            "project_id": pid, "code": "POOL-1", "method": "m",
            "params_json": {"candidates": []}})
        row = pg_batch_writer(store, project_id=pid)({
            "batch_code": "RB-20261207-00000001",
            "candidates": [{"candidate_id": "c1", "expected_gain": 0.5}],
            "scores": {"c1": 0.5},
            "model_version": "M-v1.0.0",
            "pool_ref": "doe:POOL-1",
            "dataset_snapshot_id": "SNP-20261207-aaaaaa01"})
        self.assertEqual(row["batch_code"], "RB-20261207-00000001")
        self.assertEqual(row["batch_id"], doe["id"])
        self.assertEqual(row["input_snapshot_id"], snap["id"])
        self.assertEqual(row["project_id"], pid)
        self.assertEqual(row["state"], "proposed")
        self.assertEqual(row["constraint_set_version"], "rules:default")
        self.assertEqual(len(store.where(
            "recommendation", batch_code="RB-20261207-00000001")), 1)


class TestPgEventSink(unittest.TestCase):
    """事件总线适配：emit -> domain_event（pg_store.emit 内含双门禁）。"""

    def _fake_store(self):
        calls = []

        class _Store:
            """模拟 pg_store.emit 的第一步：先过 build_envelope 双门禁再落库。"""

            def emit(self, source, event_type, payload,
                     event_id=None, aggregate_id=None, **kw):
                from datahub.events import build_envelope
                build_envelope(source=source, event_type=event_type,
                               data=payload, tenant_code="T-0001",
                               tenant_id="1", event_id=event_id,
                               aggregate_id=aggregate_id)
                calls.append({"source": source, "type": event_type,
                              "payload": payload, "aggregate_id": aggregate_id})
                return {"seq": len(calls)}

        return _Store(), calls

    def test_forwards_with_publisher_and_aggregate(self):
        from active_learning.service import pg_event_sink
        store, calls = self._fake_store()
        sink = pg_event_sink(store)
        p = {"recommendation_batch_id": "RB-20261207-abcd1234",
             "candidates": [{"candidate_id": "C-1", "x": [0.0],
                             "expected_gain": 0.5}],
             "strategy": "active_ucb", "model_version": "M-v1.0.0"}
        sink("RecommendationIssued", p)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["source"], "active-learning-svc")
        self.assertEqual(calls[0]["aggregate_id"],
                         "RB-20261207-abcd1234")   # 聚合根 = 推荐批次
        self.assertEqual(calls[0]["payload"], p)

    def test_consumers_get_type_data_envelope(self):
        from active_learning.service import pg_event_sink
        store, _ = self._fake_store()
        seen = []
        sink = pg_event_sink(store, consumers=(seen.append,))
        sink("RecommendationIssued", {
            "recommendation_batch_id": "RB-20261207-abcd1234",
            "candidates": [{"candidate_id": "C-1", "x": [0.0],
                            "expected_gain": 0.5}],
            "strategy": "active_ucb", "model_version": "M-v1.0.0"})
        self.assertEqual(seen, [{"type": "RecommendationIssued",
                                 "data": seen[0]["data"]}])

    def test_gate_blocks_out_of_scope_publisher_before_store(self):
        from active_learning.service import pg_event_sink
        store, calls = self._fake_store()
        sink = pg_event_sink(store)
        with self.assertRaises(Exception):
            sink("FormulaImported", {"import_batch_id": "IMP-x",
                                     "row_count": 1})
        self.assertEqual(calls, [])               # 门禁先于落库，不产生半写


class TestHttpRecommend(unittest.TestCase):
    """HTTP 层：两操作薄映射 + RFC 9457 + 幂等重放头。"""

    H = {"X-Tenant-Id": "T-0001"}
    _key_n = 0

    @classmethod
    def _key(cls) -> str:
        cls._key_n += 1
        return f"idem-key-{cls._key_n:016d}"

    @classmethod
    def setUpClass(cls):
        import threading
        import urllib.error
        import urllib.request
        from active_learning.service import make_server

        cls.urllib = urllib.request
        cls._http_error = urllib.error.HTTPError
        svc = make_svc()
        cls.svc = svc
        cls.srv = make_server(svc, host="127.0.0.1", port=0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def _req(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = self.urllib.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        h = {**self.H, "Idempotency-Key": self._key(), **(headers or {})}
        for k, v in h.items():
            if v is not None:
                req.add_header(k, v)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with self.urllib.urlopen(req) as r:
                return r.status, dict(r.headers), json.loads(r.read())
        except self._http_error as e:
            return e.code, dict(e.headers), json.loads(e.read())

    def test_recommend_202_and_get_200(self):
        status, headers, task = self._req("POST", "/recommend", body())
        self.assertEqual(status, 202)
        self.assertEqual(task["status"], "succeeded")
        self.assertNotIn("Idempotency-Replay", headers)
        bid = task["result_ref"].split(":", 1)[1]
        status, _, rec = self._req("GET", f"/recommendations/{bid}")
        self.assertEqual(status, 200)
        self.assertEqual(set(rec), {"batch_id", "strategy", "candidates",
                                    "provenance"})

    def test_idempotent_replay_header_and_conflict(self):
        key = self._key()
        s1, h1, t1 = self._req("POST", "/recommend", body(),
                               headers={"Idempotency-Key": key})
        s2, h2, t2 = self._req("POST", "/recommend", body(),
                               headers={"Idempotency-Key": key})
        self.assertEqual((s1, s2), (202, 202))
        self.assertEqual(t1["task_id"], t2["task_id"])
        self.assertNotIn("Idempotency-Replay", h1)
        self.assertEqual(h2.get("Idempotency-Replay"), "true")
        s3, _, _ = self._req("POST", "/recommend", body(batch_size=5),
                             headers={"Idempotency-Key": key})
        self.assertEqual(s3, 409)

    def test_missing_tenant_and_short_key_400(self):
        s, _, b = self._req("POST", "/recommend", body(),
                            headers={"X-Tenant-Id": "nope"})
        self.assertEqual(s, 400)
        self.assertTrue(b["type"].endswith("/errors/validation"))
        s, _, _ = self._req("POST", "/recommend", body(),
                            headers={"Idempotency-Key": "short"})
        self.assertEqual(s, 400)

    def test_unknown_path_and_malformed_json(self):
        s, _, b = self._req("POST", "/nope", body())
        self.assertEqual((s, b["status"]), (404, 404))
        # 非法 JSON 体
        req = self.urllib.Request(
            f"http://127.0.0.1:{self.port}/recommend",
            data=b"{not json", method="POST")
        for k, v in self.H.items():
            req.add_header(k, v)
        try:
            with self.urllib.urlopen(req) as r:
                code = r.status
        except self._http_error as e:
            code = e.code
        self.assertEqual(code, 400)

    def test_validation_error_is_problem_json(self):
        s, _, b = self._req("POST", "/recommend", body(batch_size=99))
        self.assertEqual(s, 400)
        self.assertEqual(b["title"], "Validation Error")

    def test_healthz_and_404_get(self):
        s, _, b = self._req("GET", "/healthz")
        self.assertEqual((s, b["status"]), (200, "ok"))
        s, _, _ = self._req("GET", "/recommendations/RB-99999999-ffffffff")
        self.assertEqual(s, 404)

    def test_event_published_via_http_flow(self):
        before = len(self.svc._published)
        self._req("POST", "/recommend", body(),
                  headers={"Idempotency-Key": "idem-key-0000000009"})
        self.assertEqual(len(self.svc._published), before + 1)
        etype, payload = self.svc._published[-1]
        self.assertEqual(etype, "RecommendationIssued")
        self.assertTrue(payload["recommendation_batch_id"].startswith("RB-"))


class TestTreeEnsembleArtifact(unittest.TestCase):
    """TreeEnsemble：与回放代理语义等价 + 工件往返 + checksum。"""

    X = [[float(i % 7) * 0.5, float(i % 3), float(i) * 0.1] for i in range(24)]
    Y = [0.3 * x[0] + 0.1 * x[1] + (i % 2) * 0.05
         for i, x in enumerate(X)]

    def _fit(self):
        from active_learning.surrogate import TreeEnsemble
        return TreeEnsemble(n_trees=12, seed=7).fit(self.X, self.Y)

    def test_semantics_match_replay_ensemble(self):
        # 等价性钉住：同 seed 同输入逐位一致（回放背书的前提）
        from tests.replay.surrogate import BaggedEnsemble
        ref = BaggedEnsemble(n_trees=12, seed=7).fit(self.X, self.Y)
        mine = self._fit()
        probe = [[0.5, 1.0, 0.7], [2.0, 0.0, 1.5], [3.0, 2.0, 0.1]]
        for x in probe:
            self.assertEqual(mine.predict(x), ref.predict(x))
            self.assertEqual(mine.predict_std(x), ref.predict_std(x))

    def test_artifact_roundtrip_preserves_predictions(self):
        from active_learning.surrogate import TreeEnsemble
        ens = self._fit()
        payload = ens.to_artifact()
        blob = json.dumps(payload, sort_keys=True)
        restored = TreeEnsemble.from_artifact(json.loads(blob))
        probe = [[1.5, 2.0, 0.3], [0.0, 1.0, 2.0]]
        for x in probe:
            self.assertEqual(restored.predict(x), ens.predict(x))
            self.assertEqual(restored.predict_std(x), ens.predict_std(x))
        self.assertEqual(restored.X_fit, ens.X_fit)

    def test_untrained_artifact_rejected(self):
        from active_learning.surrogate import ArtifactError, TreeEnsemble
        with self.assertRaises(ArtifactError):
            TreeEnsemble.from_artifact({"format":
                                        "bagged-ensemble-json/1",
                                        "trees": []})


class TestArtifactStore(unittest.TestCase):
    """save/load_artifact：幂等拒绝重发 + checksum 复算。"""

    def _store(self):
        from experiment.test_experiment import FakeStore
        return FakeStore()

    def _payload(self):
        from active_learning.surrogate import ARTIFACT_FORMAT, TreeEnsemble
        ens = TreeEnsemble(n_trees=4, seed=1).fit([[0.0], [1.0], [2.0]],
                                                  [0.1, 0.2, 0.3])
        return {"format": ARTIFACT_FORMAT,
                "metrics": {"tg_like": ens.to_artifact()}}

    def test_save_load_roundtrip_and_immutability(self):
        from active_learning.surrogate import (load_artifact, save_artifact,
                                               TreeEnsemble)
        store = self._store()
        save_artifact(store, "M-v1.0.0", self._payload())
        payload, checksum = load_artifact(store, "M-v1.0.0")
        self.assertEqual(payload["metrics"]["tg_like"]["seed"], 1)
        # 版本不可变：同版本重发拒绝（append-only）
        with self.assertRaises(Exception):
            save_artifact(store, "M-v1.0.0", self._payload())
        # 加载可用
        ens = TreeEnsemble.from_artifact(payload["metrics"]["tg_like"])
        self.assertEqual(ens.predict([0.5]), ens.predict([0.5]))

    def test_checksum_mismatch_rejected(self):
        from active_learning.surrogate import (ArtifactError, load_artifact,
                                               save_artifact)
        store = self._store()
        save_artifact(store, "M-v2.0.0", self._payload())
        store.tables["model_artifact"][0]["checksum"] = "0" * 64
        with self.assertRaises(ArtifactError):
            load_artifact(store, "M-v2.0.0")

    def test_missing_artifact(self):
        from active_learning.surrogate import ArtifactError, load_artifact
        with self.assertRaises(ArtifactError):
            load_artifact(self._store(), "M-v9.9.9")


class TestRegistrySurrogate(unittest.TestCase):
    """真 DDL 口径的注册表加载 + 三重守卫。"""

    def _store(self):
        from experiment.test_experiment import FakeStore
        store = FakeStore()
        fs = store.insert("feature_set", {"version": "FS-v1.0",
                                          "definition_hash": "h",
                                          "generator_version": "gv"})
        store._fs_id = fs["id"]                 # registry 外键用真实 id
        # R3.13 uuid FK 图谱：快照行主键 uuid，code 走契约 SNP 口径
        snap = store.insert("dataset_snapshot", {
            "code": "SNP-20261207-deadbeef", "scope_json": {},
            "storage_ref": "minio://s.json", "row_count": 0,
            "content_hash": "sha256:" + "0" * 64, "created_by": "t"})
        store._snp_id = snap["id"]
        store.insert("doe_design", {"project_id": "P-1", "code": "LHS-001",
                                    "method": "LHS",
                                    "params_json": {"candidates":
                                                    make_pool(6)}})
        return store

    def _register(self, store, version="M-v1.0.0",
                  stage="production", ref="db://model_artifact/M-v1.0.0"):
        store.insert("model_registry", {
            "model_type": "lgbm_multitask",
            "version": version, "feature_set_id": store._fs_id,
            "dataset_snapshot_id": store._snp_id,
            "metrics_json": {}, "stage": stage, "artifact_ref": ref,
        })

    def _save(self, store, version="M-v1.0.0"):
        from active_learning.surrogate import ARTIFACT_FORMAT, TreeEnsemble, \
            save_artifact
        ens = TreeEnsemble(n_trees=6, seed=3).fit(
            [[float(i), float(i % 3)] for i in range(12)],
            [0.2 * i for i in range(12)])
        save_artifact(store, version, {
            "format": ARTIFACT_FORMAT,
            "metrics": {"tg_like": ens.to_artifact()}})

    def test_load_and_predict_port_complete(self):
        from active_learning.surrogate import RegistrySurrogate
        store = self._store()
        self._save(store)
        self._register(store)
        s = RegistrySurrogate(store, "M-v1.0.0", "tg_like")
        x = [1.0, 1.0]
        self.assertIsInstance(s.predict(x), float)
        self.assertIsInstance(s.predict_std(x), float)
        self.assertTrue(s.X_fit)
        self.assertEqual(s.registry_row["version"], "M-v1.0.0")

    def test_deprecated_stage_refuses(self):
        from active_learning.surrogate import ConfigurationError, \
            RegistrySurrogate
        store = self._store()
        self._save(store)
        self._register(store, stage="deprecated")
        with self.assertRaises(ConfigurationError):
            RegistrySurrogate(store, "M-v1.0.0", "tg_like")

    def test_minio_ref_refuses(self):
        from active_learning.surrogate import ConfigurationError, \
            RegistrySurrogate
        store = self._store()
        self._save(store)
        self._register(store, ref="minio://artifacts/M-v1.0.0.pkl")
        with self.assertRaises(ConfigurationError):
            RegistrySurrogate(store, "M-v1.0.0", "tg_like")

    def test_unknown_metric_refuses(self):
        from active_learning.surrogate import ConfigurationError, \
            RegistrySurrogate
        store = self._store()
        self._save(store)
        self._register(store)
        with self.assertRaises(ConfigurationError):
            RegistrySurrogate(store, "M-v1.0.0", "lap_shear_like")


class TestDbPoolReader(unittest.TestCase):
    def _store(self):
        from experiment.test_experiment import FakeStore
        store = FakeStore()
        store.insert("doe_design", {"project_id": "P-1", "code": "LHS-001",
                                    "method": "LHS",
                                    "params_json": {"candidates":
                                                    make_pool(5)}})
        return store

    def test_doe_ref_reads_candidates(self):
        from active_learning.surrogate import DbPoolReader
        pool = DbPoolReader(self._store())("doe:LHS-001")
        self.assertEqual(len(pool), 5)
        self.assertIn("formula", pool[0])

    def test_ref_protocol_and_missing_rows(self):
        from active_learning.surrogate import DbPoolReader
        r = DbPoolReader(self._store())
        with self.assertRaises(ValueError):
            r("minio://pools/x.json")
        with self.assertRaises(ValueError):
            r("doe:")
        with self.assertRaises(LookupError):
            r("doe:NOPE")

    def test_malformed_candidates_rejected(self):
        from active_learning.surrogate import DbPoolReader
        store = self._store()
        row = store.where("doe_design", code="LHS-001")[0]
        store.update("doe_design", row["id"], {"params_json": {
            "candidates": [{"candidate_id": "C-1", "x": [1.0]}]}})  # 缺 formula
        with self.assertRaises(ValueError):
            DbPoolReader(store)("doe:LHS-001")


class TestAssembleService(unittest.TestCase):
    """assemble_service：真库装配的端到端（假存储驱动的全链路）。"""

    def _setup(self):
        from active_learning.service import assemble_service
        from active_learning.surrogate import TreeEnsemble
        store = TestRegistrySurrogate._store(self)
        # TreeEnsemble 训练并落工件（与回放代理逐位等价，等价性单独钉住）
        X = [[float(i), float(i % 3)] for i in range(16)]
        Y = [0.2 * i + (i % 3) * 0.1 for i in range(16)]
        ens = TreeEnsemble(n_trees=8, seed=5).fit(X, Y)
        from active_learning.surrogate import ARTIFACT_FORMAT, save_artifact
        save_artifact(store, "M-v1.0.0", {
            "format": ARTIFACT_FORMAT,
            "metrics": {"tg_like": ens.to_artifact()}})
        store.insert("model_registry", {
            "model_type": "lgbm_multitask",
            "version": "M-v1.0.0", "feature_set_id": store._fs_id,
            "dataset_snapshot_id": store._snp_id,
            "metrics_json": {}, "stage": "production",
            "artifact_ref": "db://model_artifact/M-v1.0.0"})
        svc = assemble_service(store, "M-v1.0.0", "tg_like")
        return svc

    def test_end_to_end_recommend_via_real_ports(self):
        svc = self._setup()
        store = svc.pool_reader.store
        status, task = svc.recommend(body(
                    candidate_pool_ref="doe:LHS-001"))
        self.assertEqual(status, 202)
        self.assertEqual(task["status"], "succeeded")
        bid = task["result_ref"].split(":", 1)[1]
        code, rec = svc.get_recommendations(bid)
        self.assertEqual(code, 200)
        # provenance 来自 model_registry 真实行（registry_id = uuid 主键）
        reg = svc.surrogate.registry_row
        self.assertEqual(rec["provenance"]["registry_id"], reg["id"])
        self.assertEqual(rec["provenance"]["model_version"], "M-v1.0.0")
        self.assertEqual(rec["provenance"]["feature_set_version"], "FS-v1.0")
        self.assertEqual(rec["provenance"]["dataset_snapshot_id"],
                         "SNP-20261207-deadbeef")
        # 事件已落事件总线（RecommendationIssued 过契约门禁，FakeStore.emit 记录）
        self.assertTrue(any(e["type"] == "RecommendationIssued"
                            for e in store.emitted))

    def test_metric_outside_assembly_rejected(self):
        svc = self._setup()
        with self.assertRaises(ValueError):
            svc.recommend(body(
                candidate_pool_ref="doe:LHS-001",
                objective={"metric": "lap_shear_like", "target_min": 1.0}))

    def test_missing_feature_set_refuses_assembly(self):
        from active_learning.service import assemble_service
        from active_learning.surrogate import ConfigurationError, \
            TreeEnsemble, save_artifact
        store = TestRegistrySurrogate._store(self)
        store.tables["feature_set"] = []           # provenance 无法构造
        ens = TreeEnsemble(n_trees=4, seed=1).fit([[0.0], [1.0]], [0.1, 0.2])
        save_artifact(store, "M-v3.0.0", {
            "format": "bagged-ensemble-json/1",
            "metrics": {"tg_like": ens.to_artifact()}})
        store.insert("model_registry", {
            "model_type": "x", "version": "M-v3.0.0",
            "feature_set_id": "fs-gone",
            "dataset_snapshot_id": "SNP-20261207-deadbeef",
            "metrics_json": {}, "stage": "production",
            "artifact_ref": "db://model_artifact/M-v3.0.0"})
        with self.assertRaises(ConfigurationError):
            assemble_service(store, "M-v3.0.0", "tg_like")


if __name__ == "__main__":
    unittest.main()
