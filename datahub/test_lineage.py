# -*- coding: utf-8 -*-
"""lineage 单元测试（§7.3）：事件推导 + 幂等写边 + 双向遍历 + 溯源审计。

零第三方依赖。事件一律走真实契约信封（datahub.events.build_envelope）——
「血缘推导只消费契约里真实存在的字段」是本模块的核心立场：payload 缺字段
要在写入前显式报错，而不是静默少记一条边（少记 = 溯源完整率失守）。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from datahub import events as ev                      # noqa: E402
from datahub import mapping                           # noqa: E402
from datahub.lineage import AUDIT_REQUIRED, DERIVATIONS, LineageWriter  # noqa: E402
from datahub.pg_store import AppendOnlyError, PostgresStore  # noqa: E402
from ingest.rules import DEFAULT_RULE_SET             # noqa: E402

TENANT_UUID = "11111111-1111-4111-8111-111111111111"
SNAP = "SNP-20261207-aaaa1111"
SNAP2 = "SNP-20261207-bbbb2222"
MODEL = "M-v1.0.0"
MODEL2 = "M-v1.1.0"
FS = "FS-v1.0"
FV1 = "fv-0001"
FV2 = "fv-0002"
F1 = "F-1001"
E1 = "E-5001"
RB1 = "RB-9001"


def uuid4(seed: int) -> str:
    return f"{seed:08x}-0000-4000-8000-{seed:012d}"


# ---------------------------------------------------------------------------
# 假存储：记录行为；emit 走真实契约校验
# ---------------------------------------------------------------------------

class FakeStore:
    """够用的 PostgresStore 假身（insert / get / where / update / emit /
    resolve_master），列校验复用 mapping.TABLE_SPECS，append_only 同步强制。"""

    def __init__(self):
        self.tenant_id = TENANT_UUID
        self.tables: dict[str, list[dict]] = {}
        self._n = 0

    def _next_id(self) -> str:
        self._n += 1
        return uuid4(self._n)

    def insert(self, table: str, row: dict) -> dict:
        spec = mapping.TABLE_SPECS.get(table)
        if spec is None:
            raise mapping.MappingError(f"未登记的表 {table!r}")
        unknown = set(row) - set(spec.columns)
        if unknown:
            raise mapping.MappingError(f"{table}: 未知列 {sorted(unknown)}")
        missing = [c for c in spec.required if row.get(c) is None]
        if missing:
            raise mapping.MappingError(f"{table}: 缺必填列 {missing}")
        full = {"id": self._next_id(), "tenant_id": self.tenant_id, **row}
        self.tables.setdefault(table, []).append(full)
        return dict(full)

    def get(self, table: str, row_id: str) -> dict | None:
        for r in self.tables.get(table, []):
            if r["id"] == row_id:
                return dict(r)
        return None

    def where(self, table: str, **match) -> list[dict]:
        return [dict(r) for r in self.tables.get(table, [])
                if all(r.get(k) == v for k, v in match.items())]

    def update(self, table: str, row_id: str, patch: dict) -> dict:
        spec = mapping.TABLE_SPECS[table]
        if spec.append_only:
            raise AppendOnlyError(f"append-only 表 {table}：UPDATE 被拒")
        for r in self.tables.get(table, []):
            if r["id"] == row_id:
                r.update(patch)
                return dict(r)
        raise KeyError(row_id)

    def emit(self, source: str, event_type: str, payload: dict,
             event_id: str | None = None, **kw) -> dict:
        return ev.build_envelope(source=source, event_type=event_type,
                                 data=payload, tenant_code="T-0001",
                                 tenant_id=self.tenant_id,
                                 event_id=event_id, **kw)

    def resolve_master(self, table: str, code: str) -> str:
        return uuid4(abs(hash((table, code))) % 9000 + 1)


def emit(store: FakeStore, etype: str, payload: dict,
         event_id: str) -> dict:
    """按目录口径的 publisher 发出真实契约信封。"""
    publishers = {
        "FormulaVersionCreated": "data-hub-svc",
        "DatasetSnapshotFrozen": "data-hub-svc",
        "DataAccepted": "data-hub-svc",
        "ModelTrained": "model-lifecycle-svc",
        "ExperimentCompleted": "experiment-svc",
        "RecommendationIssued": "active-learning-svc",
        "FormulaImported": "data-hub-svc",
    }
    return store.emit(publishers[etype], etype, payload, event_id=event_id)


# ---------------------------------------------------------------------------
# mapping：lineage_edge 写入规格
# ---------------------------------------------------------------------------

class TestMappingLineage(unittest.TestCase):
    def test_lineage_edge_registered_append_only(self):
        spec = mapping.TABLE_SPECS["lineage_edge"]
        self.assertTrue(spec.append_only)
        for col in ("src_type", "src_id", "dst_type", "dst_id", "relation"):
            self.assertIn(col, spec.required)

    def test_insert_binds_tenant_and_casts(self):
        sql, params = mapping.build_insert("lineage_edge", {
            "src_type": "model", "src_id": MODEL,
            "dst_type": "snapshot", "dst_id": SNAP,
            "relation": "trained_on",
        }, tenant_id=TENANT_UUID)
        self.assertIn("INSERT INTO lineage_edge", sql)
        self.assertIn("tenant_id", sql)
        self.assertIn(TENANT_UUID, params)
        self.assertIn("trained_on", params)

    def test_insert_rejects_unknown_column(self):
        with self.assertRaises(mapping.MappingError):
            mapping.build_insert("lineage_edge", {
                "src_type": "model", "src_id": MODEL,
                "dst_type": "snapshot", "dst_id": SNAP,
                "relation": "trained_on", "note": "x",
            }, tenant_id=TENANT_UUID)

    def test_postgres_store_update_rejects_append_only(self):
        store = PostgresStore(object(), tenant_code="T-0001")
        with self.assertRaises(AppendOnlyError):
            store.update("lineage_edge", "1", {"relation": "x"})


# ---------------------------------------------------------------------------
# 事件推导规则
# ---------------------------------------------------------------------------

class TestDerivation(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.lw = LineageWriter(self.store)

    def _consume(self, etype: str, payload: dict, event_id: str) -> list[dict]:
        return self.lw.consume(emit(self.store, etype, payload, event_id))

    def test_formula_version_created_yields_version_of(self):
        edges = self._consume("FormulaVersionCreated",
                              {"formula_id": F1, "formula_version_id": FV1,
                               "version": 1}, "ev-1")
        self.assertEqual(len(edges), 1)
        e = edges[0]
        self.assertEqual((e["src_type"], e["src_id"],
                          e["dst_type"], e["dst_id"], e["relation"]),
                         ("formula_version", FV1, "formula", F1, "version_of"))
        self.assertEqual(e["tenant_id"], TENANT_UUID)

    def test_model_trained_yields_two_edges(self):
        edges = self._consume("ModelTrained",
                              {"model_version": MODEL,
                               "model_version_of": "adhe-tg",
                               "dataset_snapshot_id": SNAP,
                               "feature_set_version": FS,
                               "metrics": {"rmse": 1.2}}, "ev-2")
        got = {(e["relation"], e["dst_type"], e["dst_id"]) for e in edges}
        self.assertEqual(got, {("trained_on", "snapshot", SNAP),
                               ("featurized_by", "feature_set", FS)})
        self.assertTrue(all(e["src_type"] == "model"
                            and e["src_id"] == MODEL for e in edges))

    def test_experiment_completed_yields_executed_on(self):
        edges = self._consume("ExperimentCompleted",
                              {"experiment_id": E1,
                               "formula_version_id": FV1,
                               "completed_at": "2026-12-07T00:00:00+00:00",
                               "has_results": True}, "ev-3")
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["relation"], "executed_on")

    def test_data_accepted_yields_accepted_from(self):
        edges = self._consume("DataAccepted",
                              {"experiment_id": E1,
                               "formula_version_id": FV1,
                               "dataset_snapshot_id": SNAP}, "ev-4")
        self.assertEqual(len(edges), 1)
        e = edges[0]
        self.assertEqual((e["src_type"], e["src_id"], e["relation"]),
                         ("snapshot", SNAP, "accepted_from"))

    def test_recommendation_issued_yields_recommended_by(self):
        edges = self._consume("RecommendationIssued",
                              {"recommendation_batch_id": RB1,
                               "candidates": [{"candidate_id": "C-1",
                                               "x": [0.1, 0.2],
                                               "expected_gain": 0.5}],
                               "strategy": "active_ucb",
                               "model_version": MODEL}, "ev-5")
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["relation"], "recommended_by")

    def test_consume_twice_is_idempotent(self):
        self._consume("ModelTrained",
                      {"model_version": MODEL, "model_version_of": "adhe-tg",
                       "dataset_snapshot_id": SNAP,
                       "feature_set_version": FS, "metrics": {}}, "ev-6")
        again = self._consume("ModelTrained",
                              {"model_version": MODEL,
                               "model_version_of": "adhe-tg",
                               "dataset_snapshot_id": SNAP,
                               "feature_set_version": FS,
                               "metrics": {}}, "ev-6b")
        self.assertEqual(again, [])      # 全部命中去重
        rows = self.store.where("lineage_edge")
        self.assertEqual(len(rows), 2)

    def test_unknown_event_type_skipped(self):
        self.assertEqual(self.lw.consume({"type": "NotRegistered",
                                          "data": {}}), [])

    def test_registered_without_rule_skipped(self):
        env = emit(self.store, "FormulaImported",
                   {"import_batch_id": "IMP-1", "row_count": 1,
                    "blocked_count": 0}, "ev-7")
        self.assertEqual(self.lw.consume(env), [])

    def test_every_derivation_rule_produces_edges_from_contract_payloads(self):
        """推导规则必须能从契约合法 payload 产出边（字段名机械绑定）。"""
        samples = {
            "FormulaVersionCreated": {"formula_id": F1,
                                      "formula_version_id": FV1,
                                      "version": 1},
            "ModelTrained": {"model_version": MODEL,
                             "model_version_of": "adhe-tg",
                             "dataset_snapshot_id": SNAP,
                             "feature_set_version": FS, "metrics": {}},
            "ExperimentCompleted": {"experiment_id": E1,
                                    "formula_version_id": FV1,
                                    "completed_at":
                                        "2026-12-07T00:00:00+00:00"},
            "DataAccepted": {"experiment_id": E1,
                             "formula_version_id": FV1,
                             "dataset_snapshot_id": SNAP},
            "RecommendationIssued": {"recommendation_batch_id": RB1,
                                     "candidates": [
                                         {"candidate_id": "C-1",
                                          "x": [0.1], "expected_gain": 0}],
                                     "strategy": "doe",
                                     "model_version": MODEL},
        }
        schema = ev.events_doc()["$defs"]
        for etype, rule in DERIVATIONS.items():
            self.assertIn(etype, schema)
            self.assertIn(etype, samples)
            edges = rule(samples[etype])
            self.assertTrue(edges, f"{etype} 规则产出为空")

    def test_publisher_catalog_binding(self):
        """推导表覆盖的事件必须都在契约目录注册。"""
        for etype in DERIVATIONS:
            self.assertIn(etype, ev.registered_types())

    def test_audit_required_relation_names_are_known(self):
        known = {"version_of", "trained_on", "featurized_by", "derived_from",
                 "executed_on", "accepted_from", "recommended_by",
                 "predicted_by"}
        for rel, _ in AUDIT_REQUIRED:
            self.assertIn(rel, known)


# ---------------------------------------------------------------------------
# 快照来源补录
# ---------------------------------------------------------------------------

class TestSnapshotSources(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.lw = LineageWriter(self.store)

    def test_record_sources_writes_derived_from(self):
        out = self.lw.record_snapshot_sources(SNAP, [FV1, FV2])
        self.assertEqual(len(out), 2)
        self.assertTrue(all(e["relation"] == "derived_from" for e in out))

    def test_record_sources_replay_is_idempotent(self):
        self.lw.record_snapshot_sources(SNAP, [FV1])
        again = self.lw.record_snapshot_sources(SNAP, [FV1])
        self.assertEqual(again, [])
        rows = self.store.where("lineage_edge", relation="derived_from")
        self.assertEqual(len(rows), 1)


# ---------------------------------------------------------------------------
# 双向遍历（§7.3 两个查询方向）
# ---------------------------------------------------------------------------

def build_chain(store: FakeStore, lw: LineageWriter) -> None:
    """搭一条完整证据链：模型 → 快照/特征集 → 配方版本 → 配方，
    实验挂在配方版本上、结果被快照收编、推荐批次由模型产生。"""
    lw.consume(emit(store, "ModelTrained",
                    {"model_version": MODEL, "model_version_of": "adhe-tg",
                     "dataset_snapshot_id": SNAP,
                     "feature_set_version": FS, "metrics": {}}, "c-1"))
    lw.record_snapshot_sources(SNAP, [FV1, FV2])
    lw.consume(emit(store, "FormulaVersionCreated",
                    {"formula_id": F1, "formula_version_id": FV1,
                     "version": 1}, "c-2"))
    lw.consume(emit(store, "ExperimentCompleted",
                    {"experiment_id": E1, "formula_version_id": FV1,
                     "completed_at": "2026-12-07T00:00:00+00:00",
                     "has_results": True}, "c-3"))
    lw.consume(emit(store, "DataAccepted",
                    {"experiment_id": E1, "formula_version_id": FV1,
                     "dataset_snapshot_id": SNAP}, "c-4"))
    lw.consume(emit(store, "RecommendationIssued",
                    {"recommendation_batch_id": RB1,
                     "candidates": [{"candidate_id": "C-1", "x": [0.1],
                                     "expected_gain": 0}],
                     "strategy": "active_ucb", "model_version": MODEL},
                    "c-5"))


class TestTrace(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.lw = LineageWriter(self.store)
        build_chain(self.store, self.lw)

    def _types(self, result):
        return {(n["type"], n["depth"]) for n in result["nodes"]}

    def test_forward_from_model_reaches_formula(self):
        r = self.lw.trace("model", MODEL, direction="forward")
        types = self._types(r)
        self.assertIn(("snapshot", 1), types)
        self.assertIn(("feature_set", 1), types)
        self.assertIn(("formula_version", 2), types)
        self.assertIn(("formula", 3), types)

    def test_reverse_from_formula_finds_model_and_experiment(self):
        r = self.lw.trace("formula", F1, direction="reverse")
        types = self._types(r)
        self.assertIn(("formula_version", 1), types)
        self.assertIn(("snapshot", 2), types)
        self.assertIn(("experiment", 2), types)     # 经 executed_on 直连
        self.assertIn(("model", 3), types)
        self.assertIn(("recommendation_batch", 4), types)

    def test_forward_and_reverse_are_symmetric_on_chain(self):
        up = self.lw.trace("experiment", E1, direction="forward")
        down = self.lw.trace("experiment", E1, direction="reverse")
        self.assertIn(("formula_version", 1),
                      self._types(up))
        self.assertIn(("snapshot", 1),
                      self._types(down))            # accepted_from

    def test_max_depth_cutoff(self):
        r = self.lw.trace("model", MODEL, direction="forward", max_depth=1)
        self.assertEqual(self._types(r),
                         {("model", 0), ("snapshot", 1), ("feature_set", 1)})

    def test_cycle_safe(self):
        self.lw._insert_edge(("thing", "A", "thing", "B", "derived_from"))
        self.lw._insert_edge(("thing", "B", "thing", "A", "derived_from"))
        r = self.lw.trace("thing", "A", direction="forward")
        self.assertEqual({n["id"] for n in r["nodes"]}, {"A", "B"})

    def test_unknown_direction_raises(self):
        with self.assertRaises(ValueError):
            self.lw.trace("model", MODEL, direction="sideways")

    def test_unknown_node_returns_root_only(self):
        r = self.lw.trace("model", "M-v9.9.9", direction="forward")
        self.assertEqual(len(r["nodes"]), 1)
        self.assertEqual(r["edges"], [])


# ---------------------------------------------------------------------------
# 溯源完整率（验收硬指标）
# ---------------------------------------------------------------------------

class TestAudit(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.lw = LineageWriter(self.store)

    def test_complete_chain_passes(self):
        build_chain(self.store, self.lw)
        report = self.lw.audit(MODEL)
        self.assertTrue(report["complete"])
        self.assertEqual(report["missing"], [])
        self.assertEqual(len(report["chain"]["trained_on"]), 1)
        self.assertEqual(len(report["chain"]["derived_from"]), 2)

    def test_missing_featurized_by_flagged(self):
        # 只发 trained_on，不发特征集边（拆 payload 不可能，直接手工造边）
        self.lw._insert_edge(("model", MODEL, "snapshot", SNAP,
                              "trained_on"))
        self.lw.record_snapshot_sources(SNAP, [FV1])
        report = self.lw.audit(MODEL)
        self.assertFalse(report["complete"])
        self.assertTrue(any("featurized_by" in m for m in report["missing"]))

    def test_missing_derived_from_flagged(self):
        self.lw._insert_edge(("model", MODEL, "snapshot", SNAP,
                              "trained_on"))
        self.lw._insert_edge(("model", MODEL, "feature_set", FS,
                              "featurized_by"))
        report = self.lw.audit(MODEL)
        self.assertFalse(report["complete"])
        self.assertTrue(any("derived_from" in m for m in report["missing"]))

    def test_untrained_model_all_missing(self):
        report = self.lw.audit(MODEL2)
        self.assertFalse(report["complete"])
        self.assertEqual(len(report["missing"]), 2)

    def test_audit_required_has_three_segments(self):
        self.assertEqual(len(AUDIT_REQUIRED), 3)


# ---------------------------------------------------------------------------
# 服务接线：导入 / 冻结就地消费血缘
# ---------------------------------------------------------------------------

class TestServiceWiring(unittest.TestCase):
    def _svc(self, store):
        from datahub.service import DataHubService
        return DataHubService(store, rule_set=DEFAULT_RULE_SET)

    def test_freeze_writes_derived_from_edges(self):
        store = FakeStore()
        store.tables["formula_version"] = [
            {"id": FV1, "version_no": 1, "snapshot_json": {}},
            {"id": FV2, "version_no": 2, "snapshot_json": {}},
        ]
        svc = self._svc(store)
        status, body = svc.freeze_snapshot({"as_of": "2026-12-07T00:00:00Z"})
        self.assertEqual(status, 201)
        edges = store.where("lineage_edge", relation="derived_from")
        self.assertEqual({e["dst_id"] for e in edges}, {FV1, FV2})
        self.assertEqual({e["src_id"] for e in edges},
                         {body["dataset_snapshot_id"]})

    def test_freeze_replay_same_snapshot_no_duplicate_edges(self):
        """同快照重放来源补录不写重边；两次冻结是两个快照，各写各的边。"""
        store = FakeStore()
        store.tables["formula_version"] = [{"id": FV1, "version_no": 1}]
        svc = self._svc(store)
        _, body = svc.freeze_snapshot({"as_of": "2026-12-07T00:00:00Z"})
        code = body["dataset_snapshot_id"]
        replay = svc.lineage.record_snapshot_sources(code, [FV1])
        self.assertEqual(replay, [])                # 同快照重放 → 去重
        edges = store.where("lineage_edge", relation="derived_from")
        self.assertEqual(len(edges), 1)

    def test_import_writes_version_of_edges(self):
        from datahub.service import DataHubService
        store = FakeStore()
        svc = DataHubService(store, rule_set=DEFAULT_RULE_SET)
        svc.reader = type("R", (), {"read": lambda self, ref: [{
            "id": "R-1", "formula_code": "F-A",
            "x": [1.2, 10.0, 30.0, 1.0, 150.0, 3.0, 100.0, 40.0],
        }]})()
        status, _ = svc.import_formulas({"source_ref": "stub.json"})
        self.assertEqual(status, 202)
        edges = store.where("lineage_edge", relation="version_of")
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["src_id"],
                         svc.store.where("formula_version")[0]["id"])
        self.assertEqual(edges[0]["dst_id"],
                         svc.store.where("formula")[0]["id"])


# ---------------------------------------------------------------------------
# HTTP 层：血缘只读端点
# ---------------------------------------------------------------------------

class TestHttpLineage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import threading
        import urllib.error
        import urllib.request
        from datahub.service import DataHubService, make_server

        cls.urllib = urllib.request
        cls._http_error = urllib.error.HTTPError
        store = FakeStore()
        cls.store = store
        svc = DataHubService(store)
        build_chain(store, svc.lineage)     # 先造一条完整链再起服务
        cls.srv = make_server(store, host="127.0.0.1", port=0)
        cls.srv.RequestHandlerClass.service = svc
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _get(self, path, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = self.urllib.Request(url, method="GET", headers=headers or {})
        try:
            with self.urllib.urlopen(req) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except self._http_error as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    H = {"X-Tenant-Id": "T-0001"}

    def test_trace_endpoint_forward(self):
        status, body = self._get(
            f"/lineage/model/{MODEL}/trace?direction=forward", self.H)
        self.assertEqual(status, 200)
        self.assertEqual(body["root"], {"type": "model", "id": MODEL,
                                        "depth": 0})
        self.assertEqual(body["direction"], "forward")
        self.assertTrue(any(n["type"] == "snapshot" for n in body["nodes"]))

    def test_trace_endpoint_bad_direction_400(self):
        status, body = self._get(
            f"/lineage/model/{MODEL}/trace?direction=up", self.H)
        self.assertEqual(status, 400)
        self.assertEqual(body["title"], "Validation Error")

    def test_trace_endpoint_bad_depth_400(self):
        status, body = self._get(
            f"/lineage/model/{MODEL}/trace?depth=abc", self.H)
        self.assertEqual(status, 400)

    def test_trace_endpoint_depth_out_of_range_400(self):
        status, _ = self._get(f"/lineage/model/{MODEL}/trace?depth=99", self.H)
        self.assertEqual(status, 400)

    def test_audit_endpoint(self):
        status, body = self._get(f"/lineage/audit/{MODEL}", self.H)
        self.assertEqual(status, 200)
        self.assertEqual(body["model_version"], MODEL)
        self.assertIn("complete", body)

    def test_audit_endpoint_unknown_model_incomplete(self):
        status, body = self._get("/lineage/audit/M-v8.8.8", self.H)
        self.assertEqual(status, 200)
        self.assertFalse(body["complete"])

    def test_unknown_path_404(self):
        status, _ = self._get("/lineage/", self.H)
        self.assertEqual(status, 404)

    def test_without_tenant_header_400(self):
        status, body = self._get(f"/lineage/audit/{MODEL}")
        self.assertEqual(status, 400)
        self.assertEqual(body["title"], "Invalid Tenant")


if __name__ == "__main__":
    unittest.main()
