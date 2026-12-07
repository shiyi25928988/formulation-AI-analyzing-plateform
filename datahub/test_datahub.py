# -*- coding: utf-8 -*-
"""datahub 单元测试 + 骨架事件的契约守护。

零第三方依赖：不导入 psycopg，PostgresStore 用假连接驱动。

最重要的一组是 ``TestSkeletonEventsMatchContracts``——它把「代码发出的事件
是否符合契约」变成机械断言。R3.3 之前契约校验器只校验契约文件自身，运行时
违规（必填缺失、字段名不符、ID 不合 pattern、publisher 错）完全无感。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from datahub import events as ev                       # noqa: E402
from datahub import mapping                            # noqa: E402
from datahub.pg_store import (AppendOnlyError, DuplicateEventError,  # noqa: E402
                              PostgresStore, to_jsonable)
from datahub.rule_repo import RuleRepository           # noqa: E402
from ingest.rules import DEFAULT_RULE_SET, Rule, RuleSet  # noqa: E402

TENANT_UUID = "11111111-1111-4111-8111-111111111111"


# ---------------------------------------------------------------------------
# 假连接：记录 SQL 与参数，按脚本返回结果
# ---------------------------------------------------------------------------

class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._rows = []

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))
        handler = self.conn.handler_for(sql)
        self._rows = handler(sql, params) if handler else []
        self.description = [(f"c{i}",) for i in range(
            len(self._rows[0]) if self._rows else 0)]

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConn:
    def __init__(self, handlers=None):
        self.executed: list[tuple] = []
        self.handlers = handlers or {}
        self.commits = 0
        self.rollbacks = 0

    def handler_for(self, sql):
        for key, fn in self.handlers.items():
            if key in sql:
                return fn
        return None

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def tenant_handler(sql, params):
    if "FROM tenant" in sql:
        return [(TENANT_UUID,)]
    return []


# ---------------------------------------------------------------------------
# mapping
# ---------------------------------------------------------------------------

class TestMapping(unittest.TestCase):
    def test_qc_reject_insert_binds_tenant_and_casts(self):
        sql, params = mapping.build_insert("qc_reject", {
            "import_batch_id": "IMP-1", "line_no": 7, "candidate_id": "C-1",
            "raw_row": {"id": "C-1", "x": [1, 2, 3]},
            "reason_codes": ["R-03"], "problems": ["negative"],
            "qc_report_ref": "IMP-1",
            "rule_set_version": DEFAULT_RULE_SET.version,
        }, tenant_id=TENANT_UUID)
        self.assertIn("INSERT INTO qc_reject", sql)
        self.assertIn("%s::jsonb", sql)
        self.assertIn("RETURNING *", sql)
        self.assertEqual(params[0], TENANT_UUID)          # tenant 由存储层注入
        self.assertIsInstance(params[5], list)            # reason_codes → text[]
        self.assertIsInstance(params[4], str)             # raw_row → json 文本

    def test_missing_required_columns_rejected(self):
        with self.assertRaises(mapping.MappingError) as ctx:
            mapping.build_insert("qc_reject", {"import_batch_id": "X"},
                                 tenant_id=TENANT_UUID)
        self.assertIn("缺必填列", str(ctx.exception))

    def test_unknown_column_rejected(self):
        with self.assertRaises(mapping.MappingError) as ctx:
            mapping.build_insert("formula", {
                "code": "F-1", "project_id": "p", "created_by": "u",
                "bogus": 1}, tenant_id=TENANT_UUID)
        self.assertIn("未知列", str(ctx.exception))

    def test_unregistered_table_rejected(self):
        with self.assertRaises(mapping.MappingError):
            mapping.build_insert("no_such_table", {}, tenant_id=TENANT_UUID)

    def test_row_tenant_id_cannot_override_context(self):
        """行内 tenant_id 不参与绑定——租户只能来自 RLS 上下文。"""
        sql, params = mapping.build_insert("formula", {
            "tenant_id": "99999999-9999-4999-8999-999999999999",
            "code": "F-1", "project_id": "p", "created_by": "u",
        }, tenant_id=TENANT_UUID)
        self.assertEqual(params[0], TENANT_UUID)
        self.assertNotIn("99999999-9999-4999-8999-999999999999", params)

    def test_numeric_column_uses_decimal_not_float(self):
        from decimal import Decimal
        _, params = mapping.build_insert("formula_component", {
            "version_id": "v", "material_id": "m", "role": "resin",
            "mass_part": 0.1,
        }, tenant_id=TENANT_UUID)
        self.assertIn(Decimal("0.1"), params)
        self.assertNotIn(0.1, params)          # 二进制浮点不得直入 DECIMAL

    def test_array_column_requires_list(self):
        with self.assertRaises(mapping.MappingError):
            mapping.build_insert("qc_reject", {
                "import_batch_id": "B", "line_no": 1, "raw_row": {},
                "reason_codes": "R-03", "qc_report_ref": "B",
                "rule_set_version": "QC-x"}, tenant_id=TENANT_UUID)

    def test_select_binds_tenant(self):
        sql, params = mapping.build_select("qc_reject",
                                           {"import_batch_id": "IMP-1"},
                                           tenant_id=TENANT_UUID)
        self.assertIn("tenant_id = %s", sql)
        self.assertEqual(params[0], TENANT_UUID)


# ---------------------------------------------------------------------------
# events：信封 + 运行时契约校验
# ---------------------------------------------------------------------------

class TestEvents(unittest.TestCase):
    def test_compliant_payload_builds_envelope(self):
        env = ev.build_envelope(
            source="data-hub-svc", event_type="FormulaImported",
            data={"import_batch_id": "IMP-1", "row_count": 3,
                  "blocked_count": 1},
            tenant_code="T-0001", tenant_id=TENANT_UUID, event_id="IMP-1")
        self.assertEqual(env["spec_version"], "1.0")
        self.assertEqual(env["tenant_id"], "T-0001")
        self.assertEqual(env["idempotency_key"],
                         "T-0001:FormulaImported:IMP-1:1")
        self.assertNotIn("_event_id", ev.strip_private(env))

    def test_missing_required_field_blocked(self):
        with self.assertRaises(ev.ContractViolation) as ctx:
            ev.build_envelope(
                source="data-hub-svc", event_type="FormulaVersionCreated",
                data={"count": 3}, tenant_code="T-0001",
                tenant_id=TENANT_UUID, event_id="FVC-1")
        self.assertIn("缺必填", str(ctx.exception))

    def test_additional_property_blocked(self):
        with self.assertRaises(ev.ContractViolation):
            ev.build_envelope(
                source="data-hub-svc", event_type="FormulaImported",
                data={"import_batch_id": "B", "row_count": 1,
                      "blocked_count": 0, "label": "x"},
                tenant_code="T-0001", tenant_id=TENANT_UUID, event_id="B")

    def test_wrong_publisher_blocked(self):
        with self.assertRaises(ev.ContractViolation) as ctx:
            ev.build_envelope(
                source="auth-audit-svc", event_type="DataAccepted",
                data={"experiment_id": "e", "formula_version_id": "f",
                      "dataset_snapshot_id": "SNP-20261124-aaaaaaaa"},
                tenant_code="T-0001", tenant_id=TENANT_UUID, event_id="DA-1")
        self.assertIn("publisher", str(ctx.exception))

    def test_unregistered_event_blocked(self):
        with self.assertRaises(ev.ContractViolation):
            ev.build_envelope(source="data-hub-svc", event_type="NoSuchEvent",
                              data={}, tenant_code="T-0001",
                              tenant_id=TENANT_UUID, event_id="X")

    def test_non_service_source_blocked(self):
        with self.assertRaises(ev.ContractViolation):
            ev.build_envelope(source="random-svc", event_type="FormulaImported",
                              data={"import_batch_id": "B", "row_count": 0,
                                    "blocked_count": 0},
                              tenant_code="T-0001", tenant_id=TENANT_UUID)

    def test_id_pattern_violation_blocked(self):
        """ModelVersion / DatasetSnapshotId 的 pattern 在信封校验里生效。"""
        with self.assertRaises(ev.ContractViolation):
            ev.build_envelope(
                source="model-lifecycle-svc", event_type="ModelTrained",
                data={"model_version": "SK-001", "model_version_of": "lgbm",
                      "dataset_snapshot_id": "DATA-1234abcd",
                      "feature_set_version": "FS-v1.0", "metrics": {}},
                tenant_code="T-0001", tenant_id=TENANT_UUID, event_id="MT-1")

    def test_import_row_rejected_payload_accepted(self):
        env = ev.build_envelope(
            source="data-hub-svc", event_type="ImportRowRejected",
            data={"import_batch_id": "IMP-1", "line_no": 7,
                  "reason_codes": ["R-03"],
                  "rule_set_version": DEFAULT_RULE_SET.version,
                  "qc_reject_id": "3f2a1b4c-5d6e-4f7a-8b9c-0d1e2f3a4b5c",
                  "candidate_id": "C-1"},
            tenant_code="T-0001", tenant_id=TENANT_UUID, event_id="IRR-1")
        self.assertEqual(env["type"], "ImportRowRejected")

    def test_catalog_and_defs_bidirectional(self):
        """目录 ↔ $defs 双向覆盖（与 validate.py 同口径，防单边漂移）。"""
        self.assertEqual(ev.registered_types(), set(ev.events_doc()["$defs"]))

    def test_hash_is_order_independent(self):
        a = ev.canonical_hash(1, "2026-12-07T00:00:00+00:00", "data-hub-svc",
                              "FormulaImported", {"b": 2, "a": 1}, "GENESIS")
        b = ev.canonical_hash(1, "2026-12-07T00:00:00+00:00", "data-hub-svc",
                              "FormulaImported", {"a": 1, "b": 2}, "GENESIS")
        self.assertEqual(a, b)

    def test_hash_changes_with_prev(self):
        args = (1, "2026-12-07T00:00:00+00:00", "data-hub-svc",
                "FormulaImported", {"a": 1})
        self.assertNotEqual(ev.canonical_hash(*args, "GENESIS"),
                            ev.canonical_hash(*args, "other"))


# ---------------------------------------------------------------------------
# rule_repo：quality_rule 落表
# ---------------------------------------------------------------------------

class FakeRuleStore:
    """够用的 quality_rule 假存储（insert / where / update / transaction）。"""

    def __init__(self):
        self.rows: list[dict] = []
        self.tenant_id = TENANT_UUID
        self._n = 0

    def where(self, table, **match):
        assert table == "quality_rule"
        return [r for r in self.rows
                if all(r.get(k) == v for k, v in match.items())]

    def update(self, table, row_id, patch):
        for r in self.rows:
            if r["id"] == row_id:
                r.update(patch)
                return r
        raise KeyError(row_id)

    class _Cur:
        def __init__(self, store):
            self.store = store

        def execute(self, sql, params):
            _, rule_id, level, expression, scope, message, params_json, enabled \
                = params
            self.store._n += 1
            existing = self.store.where("quality_rule", rule_id=rule_id)
            row = {"id": (existing[0]["id"] if existing
                          else f"qr-{self.store._n}"),
                   "rule_id": rule_id, "level": level,
                   "expression": expression,
                   "scope_json": json.loads(scope), "message": message,
                   "params_json": json.loads(params_json),
                   "enabled": enabled}
            if existing:
                existing[0].update(row)
            else:
                self.store.rows.append(row)

        def fetchone(self):
            return (None,)

        def close(self):
            pass

    def transaction(self):
        store = self

        class _Ctx:
            def __enter__(self_inner):
                return FakeRuleStore._Cur(store)

            def __exit__(self_inner, *a):
                return False

        return _Ctx()


class TestRuleRepository(unittest.TestCase):
    def test_roundtrip_preserves_version(self):
        store = FakeRuleStore()
        repo = RuleRepository(store)
        repo.save(DEFAULT_RULE_SET)
        loaded = repo.load()
        self.assertEqual(loaded.version, DEFAULT_RULE_SET.version)

    def test_roundtrip_preserves_fields(self):
        store = FakeRuleStore()
        repo = RuleRepository(store)
        repo.save(DEFAULT_RULE_SET)
        loaded = repo.load()
        by_id = {r.rule_id: r for r in loaded.rules}
        orig = {r.rule_id: r for r in DEFAULT_RULE_SET.rules}
        self.assertEqual(set(by_id), set(orig))
        for rid, rule in by_id.items():
            self.assertEqual(rule.expression, orig[rid].expression)
            self.assertEqual(rule.scope, orig[rid].scope)
            self.assertEqual(rule.level, orig[rid].level)
            self.assertEqual(rule.params, orig[rid].params)
            self.assertEqual(rule.enabled, orig[rid].enabled)

    def test_load_order_is_level_then_id(self):
        store = FakeRuleStore()
        repo = RuleRepository(store)
        repo.save(DEFAULT_RULE_SET)
        levels = [r.level for r in repo.load().rules]
        self.assertEqual(levels, sorted(levels, key=lambda l: {
            "blocking": 0, "warning": 1, "hint": 2}[l]))

    def test_removed_rule_disabled_not_deleted(self):
        store = FakeRuleStore()
        repo = RuleRepository(store)
        repo.save(DEFAULT_RULE_SET)
        trimmed = RuleSet(tuple(r for r in DEFAULT_RULE_SET.rules
                                if r.rule_id != "R-05"))
        repo.save(trimmed)
        self.assertEqual(len(store.rows), len(DEFAULT_RULE_SET.rules))
        self.assertFalse(repo.get("R-05").enabled)

    def test_freeze_scope_records_effective_rules(self):
        repo = RuleRepository(FakeRuleStore())
        frozen = repo.freeze_scope(DEFAULT_RULE_SET, project_id="P-0001")
        self.assertEqual(frozen["qc_rule_set_version"],
                         DEFAULT_RULE_SET.version)
        self.assertEqual(frozen["qc_rule_count"],
                         len(DEFAULT_RULE_SET.for_scope(project_id="P-0001")))
        self.assertEqual(frozen["scope"]["project_id"], "P-0001")

    def test_scoped_rule_only_applies_to_its_scope(self):
        scoped = RuleSet(DEFAULT_RULE_SET.rules + (
            Rule("R-99", "blocking", "min_field", ("project", "P-0001"),
                 "scoped", {"index": 4, "min": 200.0}),))
        self.assertNotIn("R-99",
                         {r.rule_id for r in scoped.for_scope(project_id="P-2")})
        self.assertIn("R-99",
                      {r.rule_id for r in scoped.for_scope(project_id="P-0001")})


# ---------------------------------------------------------------------------
# pg_store：假连接驱动
# ---------------------------------------------------------------------------

class TestPostgresStore(unittest.TestCase):
    def _store(self, handlers=None):
        conn = FakeConn({"FROM tenant": tenant_handler, **(handlers or {})})
        return PostgresStore(conn, tenant_code="T-0001"), conn

    def test_tenant_resolved_by_code(self):
        store, _ = self._store()
        self.assertEqual(store.tenant_id, TENANT_UUID)

    def test_transaction_sets_role_and_rls_context(self):
        store, conn = self._store()
        store.tenant_id                      # 先解析租户（独立提交一次）
        conn.commits = conn.rollbacks = 0
        with store.transaction() as cur:
            cur.execute("SELECT 1")
        sqls = [s for s, _ in conn.executed]
        self.assertIn("SET ROLE adhe_app_rw", sqls)
        self.assertTrue(any(s.startswith("SET app.tenant_id") for s in sqls))
        self.assertEqual(conn.commits, 1)
        self.assertEqual(conn.rollbacks, 0)

    def test_rollback_on_error(self):
        store, conn = self._store()
        store.tenant_id
        conn.commits = conn.rollbacks = 0
        with self.assertRaises(RuntimeError):
            with store.transaction() as cur:
                cur.execute("SELECT 1")
                raise RuntimeError("boom")
        self.assertEqual(conn.rollbacks, 1)
        self.assertEqual(conn.commits, 0)

    def test_append_only_update_rejected_before_sql(self):
        store, conn = self._store()
        with self.assertRaises(AppendOnlyError):
            store.update("qc_reject", "x", {"line_no": 2})
        self.assertFalse(any("UPDATE qc_reject" in s for s, _ in conn.executed))

    def test_emit_writes_event_and_advances_chain(self):
        def head(sql, params):
            return []                     # 无链头 → seq=1, prev=GENESIS
        store, conn = self._store({"domain_event_chain_head": head})
        env = store.emit("data-hub-svc", "FormulaImported",
                         {"import_batch_id": "IMP-1", "row_count": 1,
                          "blocked_count": 0}, event_id="IMP-1")
        sqls = [s for s, _ in conn.executed]
        self.assertTrue(any("pg_advisory_xact_lock" in s for s in sqls))
        self.assertTrue(any("INSERT INTO domain_event" in s for s in sqls))
        self.assertTrue(any("ON CONFLICT (tenant_id) DO UPDATE" in s
                            for s in sqls))
        self.assertEqual(env["_seq"], 1)
        self.assertEqual(len(env["_hash"]), 64)

    def test_emit_rejects_contract_violation_before_sql(self):
        store, conn = self._store()
        with self.assertRaises(ev.ContractViolation):
            store.emit("data-hub-svc", "FormulaVersionCreated", {"count": 1},
                       event_id="FVC-1")
        self.assertFalse(any("INSERT INTO domain_event" in s
                             for s, _ in conn.executed))

    def test_duplicate_event_raises(self):
        class UniqueViolation(Exception):
            sqlstate = "23505"
        store, conn = self._store()

        def boom(sql, params):
            raise UniqueViolation("dup")
        conn.handlers["INSERT INTO domain_event"] = boom
        with self.assertRaises(DuplicateEventError):
            store.emit("data-hub-svc", "FormulaImported",
                       {"import_batch_id": "B", "row_count": 0,
                        "blocked_count": 0}, event_id="B")

    def test_to_jsonable_keeps_decimal_precision(self):
        from decimal import Decimal
        out = to_jsonable({"v": Decimal("0.1"), "n": 1})
        self.assertEqual(out["v"], "0.1")      # 不转 float，精度不丢
        self.assertEqual(out["n"], 1)


# ---------------------------------------------------------------------------
# 骨架事件的契约守护（本模块最重要的一组）
# ---------------------------------------------------------------------------

class TestSkeletonEventsMatchContracts(unittest.TestCase):
    """骨架十步发出的每个事件都必须过契约——payload、信封、publisher、ID pattern。

    这是 R3.3 之前完全缺失的守护：契约校验器只校验契约文件，代码发出的
    payload 无人核对，曾有 8 处运行时违规静默存在。
    """

    @classmethod
    def setUpClass(cls):
        from skeleton.pipeline import SkeletonPipeline
        from skeleton.store import SkeletonStore
        from skeleton.test_skeleton import make_world_rows
        store = SkeletonStore()
        pipe = SkeletonPipeline(store, seed=11)
        pipe.step1_import(make_world_rows(seed=11))
        pipe.step2_snapshot("initial")
        pipe.step3_feature_set()
        pipe.step4_train()
        rec = pipe.step6_recommend(n=1)[0]
        pipe.step7_writeback(rec["id"])
        pipe.step8_retrain()
        cls.events = store.where("audit_event")

    def test_events_were_actually_emitted(self):
        self.assertGreaterEqual(len(self.events), 8)

    def test_every_payload_matches_contract(self):
        for e in self.events:
            with self.subTest(type=e["type"]):
                ev.validate_payload(e["type"], e["payload"])

    def test_every_source_is_registered_publisher(self):
        for e in self.events:
            with self.subTest(type=e["type"]):
                self.assertEqual(e["source"], ev.publisher_of(e["type"]))

    def test_every_event_type_is_registered(self):
        for e in self.events:
            self.assertIn(e["type"], ev.registered_types())

    def test_import_blocked_rows_emit_import_row_rejected(self):
        """导入级阻断必须有事件（此前明细无事件可发）。"""
        types = {e["type"] for e in self.events}
        self.assertIn("ImportRowRejected", types)

    def test_snapshot_ids_match_contract_pattern(self):
        import re
        pat = re.compile(r"^SNP-[0-9]{8}-[0-9a-f]{8}$")
        for e in self.events:
            sid = e["payload"].get("dataset_snapshot_id")
            if sid is not None:
                with self.subTest(type=e["type"]):
                    self.assertRegex(sid, pat)

    def test_model_versions_match_contract_pattern(self):
        import re
        pat = re.compile(r"^M-v[0-9]+\.[0-9]+\.[0-9]+$")
        for e in self.events:
            mv = e["payload"].get("model_version")
            if mv is not None:
                with self.subTest(type=e["type"]):
                    self.assertRegex(mv, pat)

    def test_audit_chain_intact(self):
        from skeleton.store import SkeletonStore  # noqa: F401
        # 哈希链由 store.verify_audit 保证；这里只断言事件序号连续
        seqs = [e["seq"] for e in self.events]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))

    def test_experiment_rejection_emits_data_rejected(self):
        """实验级 QC 拒收必须发 DataRejected（此前从不发出）。"""
        from skeleton.pipeline import SkeletonPipeline
        from skeleton.store import SkeletonStore
        from skeleton.test_skeleton import make_world_rows
        store = SkeletonStore()
        pipe = SkeletonPipeline(store, seed=12)
        pipe.step1_import(make_world_rows(seed=12))
        pipe.step2_snapshot("initial")
        pipe.step3_feature_set()
        pipe.step4_train()
        rec = pipe.step6_recommend(n=1)[0]
        pipe.step7_writeback(rec["id"], qc_pass=False)
        types = {e["type"] for e in store.where("audit_event")}
        self.assertIn("DataRejected", types)
        for e in store.where("audit_event"):
            ev.validate_payload(e["type"], e["payload"])


class TestHttpLayer(unittest.TestCase):
    """HTTP 契约层：必填头、幂等重放/冲突、RFC 9457 错误、路由。

    用真实 ThreadingHTTPServer（端口 0）+ urllib，不引第三方依赖。
    """

    @classmethod
    def setUpClass(cls):
        import threading
        import urllib.error
        import urllib.request
        from datahub.service import DataHubService, make_server

        cls.urllib = urllib.request
        cls._http_error = urllib.error.HTTPError
        store = PostgresStore(FakeConn({"FROM tenant": tenant_handler}),
                              tenant_code="T-0001")
        svc = DataHubService(store)
        cls.calls = {"import": 0, "freeze": 0}

        def fake_import(body):
            cls.calls["import"] += 1
            return 202, {"task_id": "TSK-1", "status": "succeeded",
                         "queue": "batch", "created_at": "2026-12-07T00:00:00+00:00"}

        def fake_freeze(body):
            cls.calls["freeze"] += 1
            return 201, {"dataset_snapshot_id": "SNP-20261207-aaaaaaaa",
                         "content_hash": "sha256:" + "0" * 64,
                         "train_row_count": 3,
                         "fidelity_breakdown": {"experiment": 3}}

        svc.import_formulas = fake_import
        svc.freeze_snapshot = fake_freeze
        svc.list_versions = lambda fid: (
            (404, {"type": "x", "title": "Not Found", "status": 404,
                   "detail": "配方不存在", "instance": "/x",
                   "trace_id": "00000000-0000-4000-8000-000000000000"})
            if fid == "missing"
            else (200, [{"formula_id": fid, "formula_version_id": "fv-1",
                         "version": 1}]))

        cls.srv = make_server(store, host="127.0.0.1", port=0)
        cls.srv.DataHubService = svc
        # make_server 内部已绑定 service；这里替换为已打桩的实例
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
                return r.status, json.loads(r.read().decode("utf-8"))
        except self._http_error as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _get(self, path, headers):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = self.urllib.Request(url, method="GET", headers=headers)
        try:
            with self.urllib.urlopen(req) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except self._http_error as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    OK_HEADERS = {"X-Tenant-Id": "T-0001",
                  "Idempotency-Key": "idem-key-0000000001"}

    def test_post_without_tenant_header_400(self):
        status, body = self._post("/formulas/import", {"source_ref": "x"},
                                  {"Idempotency-Key": "idem-key-0000000001"})
        self.assertEqual(status, 400)
        self.assertEqual(body["title"], "Invalid Tenant")

    def test_post_with_malformed_tenant_400(self):
        status, _ = self._post("/formulas/import", {"source_ref": "x"},
                               {"X-Tenant-Id": "TENANT",
                                "Idempotency-Key": "idem-key-0000000001"})
        self.assertEqual(status, 400)

    def test_post_without_idempotency_key_400(self):
        status, body = self._post("/formulas/import", {"source_ref": "x"},
                                  {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 400)
        self.assertEqual(body["title"], "Invalid Idempotency Key")

    def test_post_short_idempotency_key_400(self):
        status, _ = self._post("/formulas/import", {"source_ref": "x"},
                               {"X-Tenant-Id": "T-0001",
                                "Idempotency-Key": "short"})
        self.assertEqual(status, 400)

    def test_import_missing_source_ref_400(self):
        status, body = self._post("/formulas/import", {}, self.OK_HEADERS)
        self.assertEqual(status, 400)
        self.assertIn("source_ref", body["detail"])

    def test_freeze_missing_as_of_400(self):
        status, body = self._post("/snapshots/freeze", {}, self.OK_HEADERS)
        self.assertEqual(status, 400)
        self.assertIn("as_of", body["detail"])

    def test_import_returns_202_task(self):
        status, body = self._post("/formulas/import", {"source_ref": "x"},
                                  {**self.OK_HEADERS,
                                   "Idempotency-Key": "idem-import-0001"})
        self.assertEqual(status, 202)
        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(body["queue"], "batch")

    def test_idempotent_replay_marks_and_does_not_recompute(self):
        hdr = {**self.OK_HEADERS, "Idempotency-Key": "idem-replay-0001"}
        before = self.calls["import"]
        s1, b1 = self._post("/formulas/import", {"source_ref": "x"}, hdr)
        s2, b2 = self._post("/formulas/import", {"source_ref": "x"}, hdr)
        self.assertEqual((s1, s2), (202, 202))
        self.assertEqual(self.calls["import"], before + 1)   # 只算一次
        self.assertTrue(b2.get("idempotency_replay"))
        self.assertNotIn("idempotency_replay", b1)

    def test_same_key_different_body_409(self):
        hdr = {**self.OK_HEADERS, "Idempotency-Key": "idem-conflict-0001"}
        self._post("/formulas/import", {"source_ref": "x"}, hdr)
        status, body = self._post("/formulas/import", {"source_ref": "y"}, hdr)
        self.assertEqual(status, 409)
        self.assertIn("idempotency-conflict", body["type"])

    def test_unknown_post_path_404(self):
        status, body = self._post("/nope", {}, self.OK_HEADERS)
        self.assertEqual(status, 404)
        self.assertEqual(body["status"], 404)

    def test_error_body_is_problem_details(self):
        status, body = self._post("/formulas/import", {}, self.OK_HEADERS)
        self.assertEqual(status, 400)
        for field in ("type", "title", "status", "detail", "instance",
                      "trace_id"):
            self.assertIn(field, body)
        self.assertEqual(body["status"], 400)
        self.assertTrue(body["type"].startswith("https://adheform.ai/errors/"))

    def test_get_versions_200(self):
        status, body = self._get("/formulas/f-1/versions",
                                 {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 200)
        self.assertEqual(body[0]["version"], 1)

    def test_get_versions_404_is_problem_json(self):
        status, body = self._get("/formulas/missing/versions",
                                 {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 404)
        self.assertEqual(body["title"], "Not Found")

    def test_get_without_tenant_400(self):
        status, _ = self._get("/formulas/f-1/versions", {})
        self.assertEqual(status, 400)

    def test_healthz(self):
        status, body = self._get("/healthz", {"X-Tenant-Id": "T-0001"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")


if __name__ == "__main__":
    unittest.main()
