# -*- coding: utf-8 -*-
"""web/test_web.py —— B08 前端启动验收：demo 栈装配 + 反代五链路。

全部走真实 ThreadingHTTPServer（端口 0）+ urllib，零第三方依赖。断言的是
「五条链路经 /api 反代可接」与契约红线（provenance 必返、未校准显式标记、
severe 拒答、剔除披露、九态迁移、血缘成边），不是 UI 渲染细节。
"""

from __future__ import annotations

import json
import sys
import os
import threading
import unittest
import urllib.request
import urllib.error
import uuid
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web.demo_stack import (                         # noqa: E402
    MODEL_VERSION, PROJECT_CODE, build_demo_stack,
)
from web.serve import build_handler                  # noqa: E402

TENANT = "T-0001"


class _Stack(unittest.TestCase):
    """共享一个 demo 栈 + 五个真实 HTTP 服务 + 反代（类级，一次装配）。"""

    @classmethod
    def setUpClass(cls):
        from datahub.service import make_server as dh_server
        from experiment.service import make_server as exp_server
        from prediction.service import make_server as pred_server
        from optimization.service import make_server as opt_server
        from active_learning.service import make_server as al_server
        from web.demo_stack import SERVICE_PORTS

        stack = cls.stack = build_demo_stack()
        cls.store = stack["store"]
        cls.factory = stack["factory"]

        def start(make, **kwargs):
            srv = make(host="127.0.0.1", port=0, **kwargs)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            return srv.server_address[1]

        cls.upstreams = {
            "datahub": start(dh_server, store=stack["store"]),
            "experiment": start(exp_server, store=stack["store"]),
            "prediction": start(pred_server, bundle=stack["prediction"].bundle,
                                feature_factory=stack["factory"]),
            "optimization": start(opt_server,
                                  predictor=stack["optimization"].predictor,
                                  proposer=stack["optimization"].proposer),
            "active_learning": start(al_server, service=stack["active_learning"]),
        }
        handler = build_handler(cls.upstreams)
        cls.web = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.web.server_address[1]
        threading.Thread(target=cls.web.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.web.shutdown()

    # ---- 请求助手 ---------------------------------------------------------

    def call(self, svc, path, body=None):
        url = f"http://127.0.0.1:{self.port}/api/{svc}{path}"
        headers = {"X-Tenant-Id": TENANT}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = "test-" + os.urandom(8).hex()
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def get(self, svc, path):
        return self.call(svc, path)


class TestDemoStackAssembly(_Stack):
    """demo 栈：五服务真实装配 + R3.11 工件链路。"""

    def test_five_services_built(self):
        for key in ("datahub", "experiment", "prediction", "optimization",
                    "active_learning"):
            self.assertIsNotNone(self.stack[key], key)

    def test_artifact_chain_trained_to_registry(self):
        """R3.11：训练落工件 → 注册行 artifact_ref → RegistrySurrogate 可载。"""
        from active_learning.surrogate import load_artifact
        payload, checksum = load_artifact(self.store, MODEL_VERSION)
        rows = self.store.where("model_registry", version=MODEL_VERSION)
        self.assertEqual(rows[0]["artifact_ref"],
                         f"db://model_artifact/{MODEL_VERSION}")
        self.assertIn("tg_like", payload["metrics"])

    def test_import_qc_blocked_dirty_rows(self):
        """导入行含 3 条脏行：阻断级 QC 拒收 + ImportRowRejected 事件。"""
        types = {e["type"] for e in self.store.tables.get("audit_event", [])}
        self.assertIn("ImportRowRejected", types)
        # 3 条脏行必拒 + 温度低于活化窗的行按 R-05 阻断（合成世界共 11 条）
        rejects = self.store.where("qc_reject")
        self.assertEqual(len(rejects), 11)
        self.assertEqual({r["line_no"] for r in rejects},
                         {38, 39, 40} | {8, 9, 15, 21, 29, 30, 35, 36})


class TestProxyFiveLinks(_Stack):
    """五链路经 /api 反代可接（健康 + 核心操作 + 契约红线）。"""

    def test_all_healthz_via_proxy(self):
        for svc in self.upstreams:
            status, body = self.get(svc, "/healthz")
            self.assertEqual(status, 200, svc)

    def test_unknown_service_404(self):
        url = f"http://127.0.0.1:{self.port}/api/nope/healthz"
        req = urllib.request.Request(url, headers={"X-Tenant-Id": TENANT})
        try:
            with urllib.request.urlopen(req) as resp:
                status = resp.status
        except urllib.error.HTTPError as exc:
            status = exc.code
        self.assertEqual(status, 404)

    def test_static_index_served(self):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/") as resp:
            body = resp.read().decode("utf-8")
        self.assertEqual(resp.status, 200)
        self.assertIn("配方研发工作台", body)
        self.assertIn("app.js", body)

    def test_static_traversal_blocked(self):
        url = f"http://127.0.0.1:{self.port}/..%2Fserve.py"
        req = urllib.request.Request(url)
        try:
            with urllib.request.urlopen(req) as resp:
                status, body_text = resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            status, body_text = exc.code, ""
        self.assertEqual(status, 404)
        self.assertNotIn("build_handler", body_text)

    def test_predict_via_proxy_contract(self):
        """预测契约：provenance 必返 + 区间三档 + calibrated 显式 + 解释降级。"""
        cand = self.store.where("doe_design", code="DEMO-POOL")[0][
            "params_json"]["candidates"][0]
        status, body = self.call("prediction", "/predict",
                                 {"formula": cand["formula"],
                                  "targets": ["tg_like"]})
        self.assertEqual(status, 200)
        p = body["predictions"][0]
        self.assertIn("value", p)
        self.assertEqual(len(p["intervals"]), 3)
        for iv in p["intervals"]:
            self.assertIsInstance(iv["calibrated"], bool)
        self.assertEqual(p["explanation"]["status"], "deferred")
        pv = body["provenance"]
        self.assertEqual(pv["model_version"], MODEL_VERSION)
        self.assertEqual(pv["feature_set_version"],
                         self.stack["feature_set_version"])

    def test_optimization_check_and_pareto_via_proxy(self):
        cand = self.store.where("doe_design", code="DEMO-POOL")[0][
            "params_json"]["candidates"][0]
        status, chk = self.call("optimization", "/constraints/check",
                                {"formula": cand["formula"]})
        self.assertEqual(status, 200)
        self.assertTrue(chk["passed"])
        status, task = self.call("optimization", "/pareto/run", {
            "objectives": [{"metric": "tg_like", "direction": "maximize",
                            "target_min": 95.0}],
            "constraints_ref": "rules:default",
            "feature_set_version": self.stack["feature_set_version"],
            "search_budget": {"max_evaluations": 100, "max_runtime_s": 60}})
        self.assertEqual(status, 202)
        self.assertEqual(task["status"], "succeeded", task.get("failure"))
        run_id = task["result_ref"].split(":", 1)[1]
        status, front = self.get("optimization",
                                 f"/pareto/runs/{run_id}/front")
        self.assertEqual(status, 200)
        self.assertGreater(len(front["points"]), 0)
        # 剔除三分类披露（§16.3）
        self.assertIn("rejected", front)

    def test_pg_validated_tables_enforced(self):
        """R3.13：DemoStore 对登记表强制 pg 写侧校验——坏列 demo 即暴露。"""
        from datahub.mapping import MappingError
        with self.assertRaises(MappingError):
            self.store.insert("dataset_snapshot", {
                "code": "SNP-20261207-badbad01", "scope_json": {},
                "storage_ref": "minio://x.json", "row_count": 0,
                "content_hash": "sha256:" + "0" * 64,
                "created_by": "t", "label": "骨架替身列，真库写不进"})

    def test_demo_pool_lands_via_production_writer(self):
        """R3.14：demo 不再代写 doe_design 行——候选池由写入端落表。"""
        row = self.store.where("doe_design", code="DEMO-POOL")[0]
        params = row["params_json"]
        self.assertTrue(params["pool_version"].startswith("POOL-"))
        self.assertTrue(params["constraint_set_version"].startswith("QC-"))
        self.assertEqual(params["candidate_count"], len(params["candidates"]))
        self.assertEqual(params["source_ref"], "demo://constraint-library/t0")
        from prediction.featurize import formula_to_x
        for c in params["candidates"]:
            self.assertEqual(set(c), {"candidate_id", "x", "formula"})
            for a, b in zip(formula_to_x(c["formula"]), c["x"]):
                self.assertAlmostEqual(a, b, places=6)

    def test_recommendation_row_landed(self):
        """R3.13 批次落表：recommend 经 pg_batch_writer 落 recommendation 行
        （batch_code = 契约批次标识，input_snapshot_id = uuid 外键）。"""
        import re as _re
        status, task = self.stack["active_learning"].recommend({
            "batch_size": 2, "candidate_pool_ref": "doe:DEMO-POOL",
            "model_version": MODEL_VERSION,
            "objective": {"metric": "tg_like", "target_min": 95.0},
            "strategy": "active_ucb"})
        self.assertEqual(task["status"], "succeeded", task.get("failure"))
        bid = task["result_ref"].split(":", 1)[1]
        rows = self.store.where("recommendation", batch_code=bid)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["model_version"], MODEL_VERSION)
        self.assertEqual(row["state"], "proposed")
        self.assertEqual(len(row["candidates_json"]), 2)
        uuid.UUID(row["input_snapshot_id"])            # uuid FK 形态
        snap = self.store.where("dataset_snapshot",
                                id=row["input_snapshot_id"])
        self.assertEqual(len(snap), 1)
        self.assertRegex(snap[0]["code"], _re.compile(r"^SNP-\d{8}-"))
        self.assertEqual(row["project_id"],
                         self.store.resolve_master("project", PROJECT_CODE))

    def test_recommend_to_experiment_closed_loop(self):
        """推荐 → 采纳 → 九态到 ACCEPTED（传输面全链路）。"""
        status, task = self.call("active_learning", "/recommend", {
            "batch_size": 2, "candidate_pool_ref": "doe:DEMO-POOL",
            "model_version": MODEL_VERSION,
            "objective": {"metric": "tg_like", "target_min": 95.0},
            "strategy": "active_ucb"})
        self.assertEqual(status, 202)
        self.assertEqual(task["status"], "succeeded", task.get("failure"))
        bid = task["result_ref"].split(":", 1)[1]
        status, batch = self.get("active_learning",
                                 f"/recommendations/{bid}")
        self.assertEqual(status, 200)
        self.assertGreater(len(batch["candidates"]), 0)
        # severe OOD 披露而非剔除（契约语义：字段必返，不在响应里剔除）
        for c in batch["candidates"]:
            self.assertIn("ood_level", c)
        fv_id = batch["candidates"][0]["candidate_id"]
        # R3.13 批次语义对齐：按契约批次标识采纳（experiment 内解析
        # recommendation uuid 并回写 accepted / decided_by / decided_at）
        status, exp = self.call("experiment", "/experiments", {
            "formula_version_id": fv_id,
            "recommendation_batch_id": bid})
        self.assertEqual(status, 201)
        eid = exp["experiment_id"]
        self.assertEqual(exp["state"], "RECOMMENDED")
        rec_rows = self.store.where("recommendation", batch_code=bid)
        self.assertEqual(len(rec_rows), 1)
        self.assertEqual(rec_rows[0]["state"], "accepted")
        self.assertTrue(rec_rows[0]["decided_by"])       # 决定人留痕
        self.assertTrue(rec_rows[0]["decided_at"])
        # experiment.recommendation_id 落 uuid FK（视图层不暴露，查行）
        exp_row = self.store.get("experiment", eid)
        self.assertEqual(exp_row["recommendation_id"], rec_rows[0]["id"])
        # 九态主线（传输面逐态）
        for st in ("REVIEWED", "SCHEDULED", "IN_PROGRESS"):
            status, exp = self.call(
                "experiment", f"/experiments/{eid}/transitions",
                {"to_state": st, "actor": "工程师A"})
            self.assertEqual(status, 200, st)
        status, exp = self.call(
            "experiment", f"/experiments/{eid}/transitions",
            {"to_state": "COMPLETED", "actor": "工程师A",
             "results": {"items": [{"metric": "tg_like", "value": 96.5}]}})
        self.assertEqual(status, 200)
        status, exp = self.call(
            "experiment", f"/experiments/{eid}/transitions",
            {"to_state": "QC_PENDING", "actor": "QC员"})
        status, exp = self.call(
            "experiment", f"/experiments/{eid}/transitions",
            {"to_state": "ACCEPTED", "actor": "QC员"})
        self.assertEqual(status, 200)
        self.assertEqual(exp["state"], "ACCEPTED")
        # 状态日志追加写可反查（九态全程留痕）
        states = [l["to_state"] for l in exp["state_log"]]
        self.assertEqual(states, ["RECOMMENDED", "REVIEWED", "SCHEDULED",
                                  "IN_PROGRESS", "COMPLETED", "QC_PENDING",
                                  "ACCEPTED"])

    def test_recommendation_becomes_lineage_edge(self):
        """R3.9 接线经 demo 栈仍生效：RecommendationIssued → recommended_by 边。"""
        status, task = self.call("active_learning", "/recommend", {
            "batch_size": 1, "candidate_pool_ref": "doe:DEMO-POOL",
            "model_version": MODEL_VERSION,
            "objective": {"metric": "tg_like", "target_min": 95.0},
            "strategy": "active_ucb"})
        bid = task["result_ref"].split(":", 1)[1]
        # 边方向「下游 → 上游」：推荐批次 recommended_by 模型
        edges = self.store.where("lineage_edge", src_id=bid)
        relations = {e["relation"] for e in edges}
        self.assertIn("recommended_by", relations)

    def test_datahub_freeze_and_lineage_audit_via_proxy(self):
        status, snap = self.call("datahub", "/snapshots/freeze",
                                 {"as_of": "2026-12-07T00:00:00+00:00"})
        self.assertEqual(status, 201)
        code = snap["dataset_snapshot_id"]
        status, audit = self.get("datahub", f"/lineage/audit/{code}")
        self.assertEqual(status, 200)
        self.assertIsInstance(audit, (dict, list))

    def test_degraded_upstream_returns_503_problem(self):
        """§16.3：上游不可达 → 503 problem JSON（前端按可用性降级）。"""
        from web.serve import build_handler as bh
        handler = bh({"prediction": 59999})   # 无监听端口
        dead = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = dead.server_address[1]
        threading.Thread(target=dead.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/prediction/healthz",
                headers={"X-Tenant-Id": TENANT})
            try:
                with urllib.request.urlopen(req) as resp:
                    status = resp.status
            except urllib.error.HTTPError as exc:
                status = exc.code
            self.assertEqual(status, 503)
        finally:
            dead.shutdown()


class TestPredictionAdapter(_Stack):
    """optimization main() 形状错位修复：predictions → metrics 适配。"""

    def test_adapter_maps_predictions_to_metrics(self):
        from optimization.service import prediction_response_to_metrics
        response = {"predictions": [{"metric": "tg_like", "value": 1.5,
                                     "ood_level": "none", "intervals": []}],
                    "provenance": {"model_version": "M-v1.0.0"}}
        out = prediction_response_to_metrics(response)
        self.assertEqual(out["metrics"]["tg_like"]["value"], 1.5)
        self.assertEqual(out["provenance"]["model_version"], "M-v1.0.0")

    def test_pareto_predictor_uses_adapter(self):
        """demo 栈 predictor 输出 metrics 字典（全 severe 误判回归）。"""
        cand = self.store.where("doe_design", code="DEMO-POOL")[0][
            "params_json"]["candidates"][0]
        out = self.stack["optimization"].predictor(cand["formula"])
        self.assertIn("tg_like", out["metrics"])
        self.assertNotEqual(out["metrics"]["tg_like"].get("ood_level"),
                            "severe")


if __name__ == "__main__":
    unittest.main()
