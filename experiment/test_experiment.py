# -*- coding: utf-8 -*-
"""experiment 单元测试：状态机镜像 + 服务逻辑 + 契约守护 + HTTP 层。

零第三方依赖。存储用假对象（记录行为），但 emit 走真实的契约校验
（datahub.events.build_envelope）——「服务发出的 payload 是否符合契约」
是本模块最重要的机械断言（R3.3 教训：运行时违规静态校验器无感）。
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

from datahub import events as ev                      # noqa: E402
from datahub import mapping                           # noqa: E402
from datahub.pg_store import MasterDataNotFound       # noqa: E402
from experiment.machine import (EXPERIMENT_TRANSITIONS, REASON_REQUIRED,  # noqa: E402
                                STATES, IllegalTransition,
                                check_transition)
from experiment.service import (ExperimentService, IdempotencyConflict,  # noqa: E402
                                problem)

TENANT_UUID = "11111111-1111-4111-8111-111111111111"
PROJECT_ID = "22222222-2222-4222-8222-222222222222"
FV_ID = "33333333-3333-4333-8333-333333333333"
METRIC_TG = "44444444-4444-4444-8444-444444444441"
METRIC_SHEAR = "44444444-4444-4444-8444-444444444442"


def uuid4(seed: int) -> str:
    return f"{seed:08x}-0000-4000-8000-{seed:012d}"


# ---------------------------------------------------------------------------
# 假存储：记录行为；emit 走真实契约校验
# ---------------------------------------------------------------------------

class FakeStore:
    """够用的 PostgresStore 假身（insert / get / where / update / emit /
    resolve_master），列校验复用 mapping.TABLE_SPECS。"""

    def __init__(self):
        self.tenant_id = TENANT_UUID
        self.tables: dict[str, list[dict]] = {}
        self._n = 0
        self.emitted: list[dict] = []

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
        missing = [c for c in spec.required
                   if {**spec.defaults, **row}.get(c) is None]
        if missing:
            raise mapping.MappingError(f"{table}: 缺必填列 {missing}")
        full = {"id": self._next_id(), **spec.defaults, **row}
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
        spec = mapping.TABLE_SPECS.get(table)
        unknown = set(patch) - set(spec.columns)
        if unknown:
            raise mapping.MappingError(f"{table}: patch 含未知列 {sorted(unknown)}")
        for r in self.tables.get(table, []):
            if r["id"] == row_id:
                r.update(patch)
                return dict(r)
        raise LookupError(f"{table}/{row_id} not found")

    def resolve_master(self, table: str, code: str) -> str:
        rows = self.where(table, code=code)
        if not rows:
            raise MasterDataNotFound(f"{table} code={code!r} 不存在")
        return rows[0]["id"]

    def emit(self, source: str, event_type: str, payload: dict,
             event_id: str | None = None, aggregate_id: str | None = None,
             aggregate_version: str = "1", correlation_id: str | None = None
             ) -> dict:
        # 真实契约门禁：payload / publisher / ID pattern 违规即抛
        envelope = ev.build_envelope(
            source=source, event_type=event_type, data=payload,
            tenant_code="T-0001", tenant_id=self.tenant_id,
            event_id=event_id, aggregate_id=aggregate_id,
            aggregate_version=aggregate_version,
            correlation_id=correlation_id)
        record = {"type": event_type, "source": source, "payload": payload,
                  "event_id": event_id, "seq": len(self.emitted) + 1}
        self.emitted.append(record)
        return envelope


def seed_store() -> FakeStore:
    store = FakeStore()
    store.tables["project"] = [{"id": PROJECT_ID, "code": "P-0001"}]
    store.tables["formula_version"] = [{"id": FV_ID, "code": "F-1"}]
    store.tables["metric_definition"] = [
        {"id": METRIC_TG, "code": "tg_like", "unit": "°C"},
        {"id": METRIC_SHEAR, "code": "lap_shear_like", "unit": "MPa"},
    ]
    return store


def make_service(store: FakeStore | None = None) -> tuple[FakeStore, ExperimentService]:
    store = store or seed_store()
    return store, ExperimentService(store)


RESULTS = {"items": [
    {"metric": "tg_like", "value": 152.3, "unit": "°C",
     "measured_at": "2026-12-07T09:00:00+00:00"},
    {"metric": "lap_shear_like", "value": 18.6, "unit": "MPa",
     "test_standard": "GB/T 7124"},
]}


# ---------------------------------------------------------------------------
# machine：白名单镜像 001 DDL
# ---------------------------------------------------------------------------

class TestMachine(unittest.TestCase):
    def test_migration_001_whitelist_mirrors_machine(self):
        """机械绑定：001 experiment_transition_guard 白名单 == 代码白名单。
        改动任何一侧必须同批同步另一侧。"""
        sql_path = ROOT / "db" / "migrations" / "001_init_schema.sql"
        sql = sql_path.read_text(encoding="utf-8")
        pairs = set()
        for m in re.finditer(
                r"OLD\.state = '(\w+)'\s+AND NEW\.state IN \(([^)]+)\)", sql):
            for b in re.findall(r"'(\w+)'", m.group(2)):
                pairs.add((m.group(1), b))
        self.assertEqual(pairs, EXPERIMENT_TRANSITIONS)
        # INSERT 必须从 RECOMMENDED 起步
        self.assertIn("experiment must start at RECOMMENDED", sql)

    def test_happy_path_transitions_legal(self):
        path = [("RECOMMENDED", "REVIEWED"), ("REVIEWED", "SCHEDULED"),
                ("SCHEDULED", "IN_PROGRESS"), ("IN_PROGRESS", "COMPLETED"),
                ("COMPLETED", "QC_PENDING"), ("QC_PENDING", "ACCEPTED")]
        for a, b in path:
            check_transition(a, b)              # 不抛即合法

    def test_terminal_states_cannot_leave(self):
        for terminal in ("ACCEPTED", "REJECTED", "CANCELLED"):
            for target in STATES - {terminal}:
                with self.assertRaises(IllegalTransition,
                                       msg=f"{terminal}->{target}"):
                    check_transition(terminal, target)

    def test_skip_transition_illegal(self):
        with self.assertRaises(IllegalTransition):
            check_transition("RECOMMENDED", "SCHEDULED")
        with self.assertRaises(IllegalTransition):
            check_transition("RECOMMENDED", "ACCEPTED")

    def test_unknown_state_rejected(self):
        with self.assertRaises(IllegalTransition):
            check_transition("FOO", "REVIEWED")
        with self.assertRaises(IllegalTransition):
            check_transition("RECOMMENDED", "BAR")

    def test_reason_required_states(self):
        self.assertEqual(REASON_REQUIRED, {"REJECTED", "CANCELLED"})


# ---------------------------------------------------------------------------
# create_experiment
# ---------------------------------------------------------------------------

class TestCreate(unittest.TestCase):
    def test_create_returns_view_with_initial_state_log(self):
        store, svc = make_service()
        status, view = svc.create_experiment({"formula_version_id": FV_ID})
        self.assertEqual(status, 201)
        self.assertEqual(view["state"], "RECOMMENDED")
        self.assertEqual(view["experiment_id"], store.tables["experiment"][0]["id"])
        self.assertEqual(view["formula_version_id"], FV_ID)
        self.assertEqual(len(view["state_log"]), 1)
        self.assertEqual((view["state_log"][0]["from_state"],
                          view["state_log"][0]["to_state"]),
                         ("RECOMMENDED", "RECOMMENDED"))
        self.assertIn("at", view["state_log"][0])

    def test_view_matches_contract_shape(self):
        """ExperimentView additionalProperties=false：恰四字段；
        state_log 条目字段 ∈ {from_state, to_state, actor, at, reason}。"""
        _, svc = make_service()
        _, view = svc.create_experiment({"formula_version_id": FV_ID})
        self.assertEqual(set(view),
                         {"experiment_id", "formula_version_id", "state",
                          "state_log"})
        item = view["state_log"][0]
        self.assertTrue(set(item) <= {"from_state", "to_state", "actor",
                                      "at", "reason"})
        self.assertTrue({"from_state", "to_state", "actor", "at"} <= set(item))

    def test_create_unknown_formula_version_rejected(self):
        _, svc = make_service()
        with self.assertRaises(MasterDataNotFound):
            svc.create_experiment({"formula_version_id": uuid4(999)})

    def test_create_non_uuid_formula_version_rejected(self):
        _, svc = make_service()
        with self.assertRaises(ValueError):
            svc.create_experiment({"formula_version_id": "FV-001"})

    def test_create_records_priority_and_recommendation(self):
        store, svc = make_service()
        rec_id = uuid4(555)
        _, view = svc.create_experiment({
            "formula_version_id": FV_ID, "priority": "high",
            "recommendation_batch_id": rec_id})
        exp = store.get("experiment", view["experiment_id"])
        self.assertEqual(exp["priority"], "high")
        self.assertEqual(exp["recommendation_id"], rec_id)

    def test_create_resolves_batch_code_and_accepts(self):
        """R3.13 批次语义对齐：契约批次标识 → recommendation uuid，采纳回写。"""
        store, svc = make_service()
        snap_id = uuid4(901)
        store.insert("recommendation", {
            "project_id": PROJECT_ID, "batch_code": "RB-20261207-000000ab",
            "candidates_json": [], "scores_json": {},
            "model_version": "M-v1.0.0",
            "constraint_set_version": "rules:default",
            "input_snapshot_id": snap_id})
        _, view = svc.create_experiment({
            "formula_version_id": FV_ID,
            "recommendation_batch_id": "RB-20261207-000000ab"})
        exp = store.get("experiment", view["experiment_id"])
        rec = store.where("recommendation",
                          batch_code="RB-20261207-000000ab")[0]
        self.assertEqual(exp["recommendation_id"], rec["id"])
        self.assertEqual(rec["state"], "accepted")
        self.assertEqual(rec["decided_by"], svc.actor)
        self.assertIsNotNone(rec["decided_at"])

    def test_create_unknown_batch_code_rejected(self):
        store, svc = make_service()
        with self.assertRaises(MasterDataNotFound):
            svc.create_experiment({
                "formula_version_id": FV_ID,
                "recommendation_batch_id": "RB-20261207-ffffffff"})

    def test_create_bad_batch_id_format_rejected(self):
        store, svc = make_service()
        with self.assertRaises(ValueError):
            svc.create_experiment({
                "formula_version_id": FV_ID,
                "recommendation_batch_id": "not-a-batch"})

    def test_create_idempotent_replay(self):
        _, svc = make_service()
        body = {"formula_version_id": FV_ID}
        s1, v1 = svc.idempotent("T-0001", "POST", "/experiments",
                                "idem-create-0001", body,
                                lambda: svc.create_experiment(body))
        s2, v2 = svc.idempotent("T-0001", "POST", "/experiments",
                                "idem-create-0001", body,
                                lambda: svc.create_experiment(body))
        self.assertEqual((s1, s2), (201, 201))
        self.assertTrue(v2.get("idempotency_replay"))
        self.assertNotIn("idempotency_replay", v1)

    def test_same_key_different_body_conflict(self):
        _, svc = make_service()
        svc.idempotent("T-0001", "POST", "/experiments", "idem-conf-0001",
                       {"formula_version_id": FV_ID},
                       lambda: svc.create_experiment(
                           {"formula_version_id": FV_ID}))
        with self.assertRaises(IdempotencyConflict):
            svc.idempotent("T-0001", "POST", "/experiments",
                           "idem-conf-0001", {"formula_version_id": uuid4(777)},
                           lambda: svc.create_experiment(
                               {"formula_version_id": uuid4(777)}))


# ---------------------------------------------------------------------------
# transition：九态流转 + 结果回写 + 事件
# ---------------------------------------------------------------------------

class TestTransition(unittest.TestCase):
    def _drive(self, svc, exp_id, to_state, *, actor="工程师A", reason=None,
               results=None):
        body = {"to_state": to_state, "actor": actor}
        if reason is not None:
            body["reason"] = reason
        if results is not None:
            body["results"] = results
        return svc.transition(exp_id, body)

    def _exp(self, svc):
        _, view = svc.create_experiment({"formula_version_id": FV_ID})
        return view["experiment_id"]

    def test_full_happy_path_to_accepted(self):
        store, svc = make_service()
        exp = self._exp(svc)
        self._drive(svc, exp, "REVIEWED")
        self._drive(svc, exp, "SCHEDULED")
        self._drive(svc, exp, "IN_PROGRESS")
        status, view = self._drive(svc, exp, "COMPLETED", results=RESULTS)
        self._drive(svc, exp, "QC_PENDING")
        status, view = self._drive(svc, exp, "ACCEPTED")
        self.assertEqual(status, 200)
        self.assertEqual(view["state"], "ACCEPTED")
        self.assertEqual(len(view["state_log"]), 7)   # 创建 + 6 次迁移
        pairs = [(i["from_state"], i["to_state"]) for i in view["state_log"]]
        self.assertEqual(pairs[0], ("RECOMMENDED", "RECOMMENDED"))
        self.assertEqual(pairs[-1], ("QC_PENDING", "ACCEPTED"))
        self.assertEqual(len(store.tables["experiment_state_log"]), 7)

    def test_illegal_transition_409_semantics(self):
        _, svc = make_service()
        exp = self._exp(svc)
        with self.assertRaises(IllegalTransition):
            self._drive(svc, exp, "SCHEDULED")     # 跳过 REVIEWED

    def test_rejected_without_reason_rejected(self):
        _, svc = make_service()
        exp = self._exp(svc)
        self._drive(svc, exp, "REVIEWED")
        self._drive(svc, exp, "SCHEDULED")
        self._drive(svc, exp, "IN_PROGRESS")
        self._drive(svc, exp, "COMPLETED", results=RESULTS)
        self._drive(svc, exp, "QC_PENDING")
        with self.assertRaises(ValueError):
            self._drive(svc, exp, "REJECTED")

    def test_cancelled_requires_reason_and_records_it(self):
        _, svc = make_service()
        exp = self._exp(svc)
        self._drive(svc, exp, "REVIEWED")
        _, view = self._drive(svc, exp, "CANCELLED", reason="实验资源冲突")
        self.assertEqual(view["state"], "CANCELLED")
        self.assertEqual(view["state_log"][-1]["reason"], "实验资源冲突")

    def test_completed_requires_results(self):
        _, svc = make_service()
        exp = self._exp(svc)
        self._drive(svc, exp, "REVIEWED")
        self._drive(svc, exp, "SCHEDULED")
        self._drive(svc, exp, "IN_PROGRESS")
        with self.assertRaises(ValueError):
            self._drive(svc, exp, "COMPLETED")

    def test_completed_writes_test_results(self):
        store, svc = make_service()
        exp = self._exp(svc)
        for s in ("REVIEWED", "SCHEDULED", "IN_PROGRESS"):
            self._drive(svc, exp, s)
        self._drive(svc, exp, "COMPLETED", results=RESULTS)
        rows = store.where("test_result", experiment_id=exp)
        self.assertEqual(len(rows), 2)
        by_metric = {r["metric_id"] for r in rows}
        self.assertEqual(by_metric, {METRIC_TG, METRIC_SHEAR})
        tg = next(r for r in rows if r["metric_id"] == METRIC_TG)
        self.assertEqual(tg["test_condition_json"]["measured_at"],
                         "2026-12-07T09:00:00+00:00")
        shear = next(r for r in rows if r["metric_id"] == METRIC_SHEAR)
        self.assertEqual(shear["test_standard"], "GB/T 7124")

    def test_non_baseline_unit_kept_as_raw(self):
        store, svc = make_service()
        exp = self._exp(svc)
        for s in ("REVIEWED", "SCHEDULED", "IN_PROGRESS"):
            self._drive(svc, exp, s)
        self._drive(svc, exp, "COMPLETED", results={
            "items": [{"metric": "lap_shear_like", "value": 0.0186,
                       "unit": "GPa"}]})
        row = store.where("test_result", experiment_id=exp)[0]
        self.assertEqual(row["raw_unit"], "GPa")
        self.assertEqual(row["raw_value"], 0.0186)

    def test_unknown_metric_rejected(self):
        _, svc = make_service()
        exp = self._exp(svc)
        for s in ("REVIEWED", "SCHEDULED", "IN_PROGRESS"):
            self._drive(svc, exp, s)
        with self.assertRaises(MasterDataNotFound):
            self._drive(svc, exp, "COMPLETED", results={
                "items": [{"metric": "no_such_metric", "value": 1}]})

    def test_transition_missing_experiment_404_semantics(self):
        _, svc = make_service()
        with self.assertRaises(LookupError):
            self._drive(svc, uuid4(888), "REVIEWED")

    def test_experiment_completed_emitted_once_and_matches_contract(self):
        """目录 publisher == experiment-svc；payload 过契约校验。"""
        store, svc = make_service()
        exp = self._exp(svc)
        for s in ("REVIEWED", "SCHEDULED", "IN_PROGRESS"):
            self._drive(svc, exp, s)
        self._drive(svc, exp, "COMPLETED", results=RESULTS)
        self._drive(svc, exp, "QC_PENDING")
        self._drive(svc, exp, "ACCEPTED")
        completed = [e for e in store.emitted
                     if e["type"] == "ExperimentCompleted"]
        self.assertEqual(len(completed), 1)
        e = completed[0]
        self.assertEqual(e["source"], "experiment-svc")
        self.assertEqual(e["source"], ev.publisher_of("ExperimentCompleted"))
        ev.validate_payload("ExperimentCompleted", e["payload"])
        self.assertEqual(e["payload"]["experiment_id"], exp)
        self.assertEqual(e["payload"]["formula_version_id"], FV_ID)
        self.assertTrue(e["payload"]["has_results"])

    def test_no_event_for_non_completed_transitions(self):
        store, svc = make_service()
        exp = self._exp(svc)
        self._drive(svc, exp, "REVIEWED")
        self._drive(svc, exp, "SCHEDULED")
        self.assertEqual(store.emitted, [])      # 只有 COMPLETED 发事件

    def test_empty_results_is_negative_result(self):
        store, svc = make_service()
        exp = self._exp(svc)
        for s in ("REVIEWED", "SCHEDULED", "IN_PROGRESS"):
            self._drive(svc, exp, s)
        self._drive(svc, exp, "COMPLETED", results={"items": []})
        completed = store.emitted[-1]
        self.assertEqual(completed["type"], "ExperimentCompleted")
        self.assertFalse(completed["payload"]["has_results"])
        self.assertEqual(store.where("test_result", experiment_id=exp), [])

    def test_finished_at_set_on_completion(self):
        store, svc = make_service()
        exp = self._exp(svc)
        for s in ("REVIEWED", "SCHEDULED", "IN_PROGRESS"):
            self._drive(svc, exp, s)
        self._drive(svc, exp, "COMPLETED", results=RESULTS)
        self.assertIsNotNone(store.get("experiment", exp)["finished_at"])


# ---------------------------------------------------------------------------
# get_experiment
# ---------------------------------------------------------------------------

class TestGet(unittest.TestCase):
    def test_get_returns_view_with_timeline(self):
        _, svc = make_service()
        _, view = svc.create_experiment({"formula_version_id": FV_ID})
        exp = view["experiment_id"]
        svc.transition(exp, {"to_state": "REVIEWED", "actor": "工程师A"})
        status, got = svc.get_experiment(exp)
        self.assertEqual(status, 200)
        self.assertEqual(got["state"], "REVIEWED")
        self.assertEqual([i["to_state"] for i in got["state_log"]],
                         ["RECOMMENDED", "REVIEWED"])

    def test_get_missing_404(self):
        _, svc = make_service()
        status, body = svc.get_experiment(uuid4(999))
        self.assertEqual(status, 404)
        self.assertEqual(body["status"], 404)
        self.assertIn("type", body)


# ---------------------------------------------------------------------------
# HTTP 层：真实 ThreadingHTTPServer + urllib（同 datahub 测试口径）
# ---------------------------------------------------------------------------

class TestHttpLayer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import threading
        import urllib.error
        import urllib.request
        from experiment.service import make_server

        cls.urllib = urllib.request
        cls._http_error = urllib.error.HTTPError
        store = seed_store()
        svc = ExperimentService(store)

        def fake_create(body):
            return 201, {"experiment_id": uuid4(1),
                         "formula_version_id": FV_ID,
                         "state": "RECOMMENDED",
                         "state_log": [{"from_state": "RECOMMENDED",
                                        "to_state": "RECOMMENDED",
                                        "actor": "experiment-svc",
                                        "at": "2026-12-07T00:00:00+00:00"}]}

        def fake_transition(exp_id, body):
            if exp_id == "missing":
                raise LookupError("experiment 不存在")
            if body["to_state"] == "SCHEDULED":
                raise IllegalTransition("非法实验迁移 RECOMMENDED -> SCHEDULED")
            return 200, {"experiment_id": exp_id,
                         "formula_version_id": FV_ID,
                         "state": body["to_state"], "state_log": []}

        def fake_get(exp_id):
            if exp_id == "missing":
                return 404, problem(404, "Not Found", "实验不存在",
                                    f"/experiments/{exp_id}", kind="not-found")
            return 200, {"experiment_id": exp_id,
                         "formula_version_id": FV_ID,
                         "state": "RECOMMENDED", "state_log": []}

        svc.create_experiment = fake_create
        svc.transition = fake_transition
        svc.get_experiment = fake_get

        cls.srv = make_server(store, host="127.0.0.1", port=0)
        cls.srv.RequestHandlerClass.service = svc
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _post(self, path, body, headers):
        import urllib.request
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json",
                                              **headers})
        try:
            with self.urllib.urlopen(req) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except self._http_error as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _get(self, path, headers):
        import urllib.request
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(url, method="GET", headers=headers)
        try:
            with self.urllib.urlopen(req) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except self._http_error as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    OK_HEADERS = {"X-Tenant-Id": "T-0001",
                  "Idempotency-Key": "idem-exp-00000001"}

    def test_post_without_tenant_400(self):
        status, body = self._post("/experiments", {"formula_version_id": FV_ID},
                                  {"Idempotency-Key": "idem-exp-00000001"})
        self.assertEqual(status, 400)
        self.assertEqual(body["title"], "Invalid Tenant")

    def test_post_without_idempotency_key_400(self):
        status, body = self._post("/experiments",
                                  {"formula_version_id": FV_ID},
                                  {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 400)
        self.assertEqual(body["title"], "Invalid Idempotency Key")

    def test_create_missing_field_400(self):
        status, body = self._post("/experiments", {}, self.OK_HEADERS)
        self.assertEqual(status, 400)
        self.assertIn("formula_version_id", body["detail"])

    def test_create_201(self):
        status, body = self._post("/experiments",
                                  {"formula_version_id": FV_ID},
                                  self.OK_HEADERS)
        self.assertEqual(status, 201)
        self.assertEqual(body["state"], "RECOMMENDED")

    def test_transition_missing_field_400(self):
        status, body = self._post(f"/experiments/{uuid4(1)}/transitions",
                                  {"to_state": "REVIEWED"}, self.OK_HEADERS)
        self.assertEqual(status, 400)
        self.assertIn("actor", body["detail"])

    def test_illegal_transition_409_invalid_transition_type(self):
        status, body = self._post(f"/experiments/{uuid4(2)}/transitions",
                                  {"to_state": "SCHEDULED", "actor": "x"},
                                  self.OK_HEADERS)
        self.assertEqual(status, 409)
        self.assertIn("/errors/invalid-transition", body["type"])

    def test_transition_missing_experiment_404(self):
        status, body = self._post("/experiments/missing/transitions",
                                  {"to_state": "REVIEWED", "actor": "x"},
                                  self.OK_HEADERS)
        self.assertEqual(status, 404)
        self.assertEqual(body["title"], "Not Found")

    def test_transition_200(self):
        status, body = self._post(f"/experiments/{uuid4(3)}/transitions",
                                  {"to_state": "REVIEWED", "actor": "x"},
                                  self.OK_HEADERS)
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "REVIEWED")

    def test_get_experiment_200_and_404(self):
        status, body = self._get(f"/experiments/{uuid4(4)}",
                                 {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 200)
        self.assertIn("state_log", body)
        status, body = self._get("/experiments/missing",
                                 {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 404)
        self.assertTrue(body["type"].startswith("https://adheform.ai/errors/"))

    def test_get_without_tenant_400(self):
        status, _ = self._get(f"/experiments/{uuid4(5)}", {})
        self.assertEqual(status, 400)

    def test_unknown_post_path_404(self):
        status, body = self._post("/nope", {}, self.OK_HEADERS)
        self.assertEqual(status, 404)
        self.assertEqual(body["status"], 404)

    def test_error_body_is_problem_details(self):
        status, body = self._post("/experiments", {}, self.OK_HEADERS)
        self.assertEqual(status, 400)
        for field in ("type", "title", "status", "detail", "instance",
                      "trace_id"):
            self.assertIn(field, body)

    def test_healthz(self):
        status, body = self._get("/healthz", {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")


if __name__ == "__main__":
    unittest.main()
