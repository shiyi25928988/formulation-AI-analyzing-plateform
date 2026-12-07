# -*- coding: utf-8 -*-
"""data-hub-svc 最小可运行 HTTP 服务（标准库 http.server，零第三方依赖）。

对齐 `packages/contracts/openapi/data-hub-svc.json` 的三个操作：

    POST /formulas/import              importFormulas      → 202 + task
    POST /snapshots/freeze             freezeSnapshot      → 201
    GET  /formulas/{formula_id}/versions  listFormulaVersions → 200 / 404

**契约硬约束**（B04 决策 1/8，校验器强制）：
  * 所有 POST 必带 `X-Tenant-Id`（``^T-[0-9]{4}$``）与 `Idempotency-Key`
    （16–128 字符）；缺失即 400。
  * 幂等键命中且请求指纹一致 → 重放上次结果并标 ``idempotency_replay``；
    同键不同指纹 → 409（``/errors/idempotency-conflict``）。
  * 4xx/5xx 一律 RFC 9457 Problem Details，**不得吞错返回 200**。

**替身声明**（一期不做，接口不变）：
  * 导入源读取：``source_ref`` 走本地文件/目录读取，MinIO 对象存储待接；
  * 异步执行：契约要求 202 + 任务视图，本切片同步执行后返回
    ``status=succeeded`` 的任务，真实实现应入 ``batch`` 队列；
  * 幂等键表：进程内内存，真实实现应落库并跨实例共享。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from ingest.importer import DataImporter
from ingest.rules import RuleSet

from . import events as ev
from .lineage import LineageWriter
from .pg_store import PostgresStore, to_jsonable
from .rule_repo import RuleRepository

TENANT_RE = re.compile(r"^T-[0-9]{4}$")
IDEMPOTENCY_MIN, IDEMPOTENCY_MAX = 16, 128
ERROR_BASE = "https://adheform.ai/errors"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def problem(status: int, title: str, detail: str, instance: str,
            kind: str = "validation", **extra) -> dict:
    """RFC 9457 Problem Details。detail 不得含配方数值等敏感内容（§8.3）。"""
    body = {
        "type": f"{ERROR_BASE}/{kind}",
        "title": title,
        "status": status,
        "detail": detail,
        "instance": instance,
        "trace_id": str(uuid.uuid4()),
    }
    body.update(extra)
    return body


class SourceReader:
    """``source_ref`` 读取替身：本地 JSON 文件或目录（MinIO 待接）。"""

    def read(self, source_ref: str) -> list[dict]:
        from pathlib import Path
        path = Path(source_ref)
        if not path.exists():
            raise FileNotFoundError(f"source_ref 不存在：{source_ref}")
        if path.is_dir():
            rows: list[dict] = []
            for f in sorted(path.glob("*.json")):
                rows.extend(self._load(f))
            return rows
        return self._load(path)

    @staticmethod
    def _load(path) -> list[dict]:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("rows", [data])
        if not isinstance(data, list):
            raise ValueError(f"{path} 不是行数组")
        return data


class DataHubService:
    """三个操作的实现；与 HTTP 层解耦，便于单测直接调用。"""

    def __init__(self, store: PostgresStore, *,
                 reader: SourceReader | None = None,
                 rule_set: RuleSet | None = None,
                 project_code: str = "P-0001",
                 actor: str = "datahub"):
        self.store = store
        self.reader = reader or SourceReader()
        self.project_code = project_code
        self.actor = actor
        self._rule_set = rule_set
        self._idem: dict[tuple, tuple[str, dict]] = {}
        # §7.3：lineage_edge 写权限归 data-hub；本服务发出的事件就地消费成边，
        # 冻结时另走 record_snapshot_sources 补录来源（payload 不带行清单）。
        self.lineage = LineageWriter(store)

    # ---- 规则集：表优先，回落内置默认 -------------------------------------

    def rule_set(self) -> RuleSet:
        if self._rule_set is not None:
            return self._rule_set
        rows = self.store.where("quality_rule")
        if rows:
            self._rule_set = RuleRepository(self.store).load()
        else:                       # 表为空（未落表）→ 回落内置默认集
            from ingest.rules import DEFAULT_RULE_SET
            self._rule_set = DEFAULT_RULE_SET
        return self._rule_set

    # ---- 幂等 -------------------------------------------------------------

    def _fingerprint(self, method: str, path: str, body: dict) -> str:
        blob = json.dumps({"m": method, "p": path, "b": body},
                          sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def idempotent(self, tenant: str, method: str, path: str, key: str,
                   body: dict, produce: Callable[[], tuple[int, dict]]
                   ) -> tuple[int, dict]:
        """幂等执行：命中且指纹一致→重放；指纹不同→409。"""
        slot = (tenant, method, path, key)
        fp = self._fingerprint(method, path, body)
        hit = self._idem.get(slot)
        if hit is not None:
            prev_fp, prev_resp = hit
            if prev_fp != fp:
                raise IdempotencyConflict(
                    "同一 Idempotency-Key 携带了不同的请求指纹")
            replay = dict(prev_resp)
            if isinstance(replay.get("body"), dict):
                replay["body"] = {**replay["body"], "idempotency_replay": True}
            return replay["status"], replay["body"]
        status, resp = produce()
        self._idem[slot] = (fp, {"status": status, "body": resp})
        return status, resp

    # ---- POST /formulas/import -------------------------------------------

    def import_formulas(self, body: dict) -> tuple[int, dict]:
        source_ref = body["source_ref"]
        rows = self.reader.read(source_ref)
        batch_id = f"IMP-{uuid.uuid4().hex[:12]}"
        importer = DataImporter(self.store, rule_set=self.rule_set(),
                                project_id=self.project_code)
        result = importer.import_rows(rows, batch_id=batch_id,
                                      event_id=batch_id)
        for item in result.accepted:
            self._write_formula(item, batch_id)
        task = {
            "task_id": f"TSK-{uuid.uuid4().hex[:12]}",
            "status": "succeeded",
            "queue": "batch",
            "progress": 1.0,
            "created_at": _now(),
            "started_at": _now(),
            "finished_at": _now(),
            "result_ref": f"qc-report:{batch_id}",
        }
        return 202, task

    def _write_formula(self, item: dict, batch_id: str) -> None:
        """把放行行落到 DDL 形状的 formula / formula_version / 组分 / 工艺。

        内存替身用 ``x`` 向量 + ``FEATURE_NAMES`` 直接写；真库要求
        ``formula_component.material_id`` 非空（主数据），因此这里按
        ``material_code`` 解析主数据，缺主数据即报错而非静默跳过。
        """
        row = item["row"]
        code = row.get("formula_code") or f"F-{row['id']}"
        project_id = self.store.resolve_master("project", self.project_code)
        f = self.store.insert("formula", {
            "project_id": project_id, "code": code, "created_by": self.actor,
        })
        fv = self.store.insert("formula_version", {
            "formula_id": f["id"], "version_no": 1,
            "snapshot_json": {"x": row["x"], "candidate_id": row["id"],
                              "qc_flag": item["qc_flag"],
                              "qc_report_ref": item["qc_report_ref"]},
            "created_by": self.actor,
        })
        for i, comp in enumerate(row.get("components") or [], start=1):
            self.store.insert("formula_component", {
                "version_id": fv["id"],
                "material_id": self.store.resolve_master(
                    "material", comp["material_code"]),
                "role": comp["role"], "mass_part": comp["mass_part"],
                "equivalent_ratio": comp.get("equivalent_ratio"),
            })
        for i, proc in enumerate(row.get("process") or [], start=1):
            self.store.insert("process_condition", {
                "version_id": fv["id"], "step_seq": proc.get("step_seq", i),
                "param_key": proc["param_key"], "value": proc.get("value"),
                "unit": proc["unit"],
                "normalized_value": proc.get("normalized_value"),
            })
        env = self.store.emit("data-hub-svc", "FormulaVersionCreated",
                              {"formula_id": f["id"],
                               "formula_version_id": fv["id"], "version": 1},
                              event_id=f"FVC-{batch_id}-{row['id']}")
        self.lineage.consume(env)

    # ---- POST /snapshots/freeze ------------------------------------------

    def freeze_snapshot(self, body: dict) -> tuple[int, dict]:
        rows = self.store.where("formula_version")
        row_ids = [r["id"] for r in rows]
        rule_set = self.rule_set()
        scope = RuleRepository(self.store).freeze_scope(
            rule_set, project_id=self.project_code)
        basis = json.dumps({"row_ids": row_ids, "as_of": body["as_of"],
                            "qc_rule_set_version": rule_set.version},
                           sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"))
        content_hash = "sha256:" + hashlib.sha256(basis.encode()).hexdigest()
        code = (f"SNP-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
                f"-{uuid.uuid4().hex[:8]}")
        snap = self.store.insert("dataset_snapshot", {
            "code": code, "scope_json": scope,
            "storage_ref": f"minio://snapshots/{code}.json",
            "row_count": len(rows), "content_hash": content_hash,
            "created_by": self.actor,
        })
        env = self.store.emit("data-hub-svc", "DatasetSnapshotFrozen",
                              {"dataset_snapshot_id": code,
                               "content_hash": content_hash,
                               "train_row_count": len(rows)},
                              event_id=f"SNAP-{code}")
        self.lineage.consume(env)
        self.lineage.record_snapshot_sources(code, row_ids)
        return 201, {
            "dataset_snapshot_id": code,
            "content_hash": content_hash,
            "train_row_count": len(rows),
            "fidelity_breakdown": {"experiment": len(rows)},
        }

    # ---- GET /formulas/{id}/versions -------------------------------------

    def list_versions(self, formula_id: str) -> tuple[int, dict | list]:
        if not self.store.get("formula", formula_id):
            return 404, problem(404, "Not Found", "配方不存在",
                                f"/formulas/{formula_id}/versions",
                                kind="not-found")
        views = []
        for fv in self.store.where("formula_version", formula_id=formula_id):
            views.append({
                "formula_id": formula_id,
                "formula_version_id": fv["id"],
                "version": fv["version_no"],
                "measured": (fv.get("snapshot_json") or {}).get("measured", {}),
            })
        views.sort(key=lambda v: v["version"])
        return 200, views


class IdempotencyConflict(Exception):
    pass


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    service: DataHubService = None            # 由 make_server 注入
    server_version = "adheform-data-hub/0.1"

    def log_message(self, fmt, *args):        # noqa: A003  静默默认访问日志
        pass

    # ---- 响应 -------------------------------------------------------------

    def _send(self, status: int, body: Any, *, problem_json: bool = False):
        payload = json.dumps(to_jsonable(body), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type",
                         "application/problem+json" if problem_json
                         else "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _fail(self, status: int, title: str, detail: str, kind: str = "validation",
              **extra):
        self._send(status, problem(status, title, detail, self.path, kind, **extra),
                   problem_json=True)

    # ---- 请求解析与契约头 -------------------------------------------------

    def _read_json(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def _tenant(self) -> str | None:
        tenant = self.headers.get("X-Tenant-Id", "")
        if not TENANT_RE.match(tenant):
            self._fail(400, "Invalid Tenant",
                       "X-Tenant-Id 缺失或不符合 ^T-[0-9]{4}$")
            return None
        return tenant

    def _idempotency_key(self) -> str | None:
        key = self.headers.get("Idempotency-Key", "")
        if not (IDEMPOTENCY_MIN <= len(key) <= IDEMPOTENCY_MAX):
            self._fail(400, "Invalid Idempotency Key",
                       f"Idempotency-Key 必填且长度需在 "
                       f"{IDEMPOTENCY_MIN}–{IDEMPOTENCY_MAX} 之间")
            return None
        return key

    # ---- 路由 -------------------------------------------------------------

    def do_POST(self):                        # noqa: N802
        tenant = self._tenant()
        if tenant is None:
            return
        key = self._idempotency_key()
        if key is None:
            return
        body = self._read_json()
        if body is None:
            self._fail(400, "Malformed JSON", "请求体不是合法 JSON")
            return

        if self.path == "/formulas/import":
            if "source_ref" not in body:
                self._fail(400, "Validation Error", "缺必填字段 source_ref")
                return
            produce = lambda: self.service.import_formulas(body)  # noqa: E731
        elif self.path == "/snapshots/freeze":
            if "as_of" not in body:
                self._fail(400, "Validation Error", "缺必填字段 as_of")
                return
            produce = lambda: self.service.freeze_snapshot(body)  # noqa: E731
        else:
            self._fail(404, "Not Found", "未知路径", kind="not-found")
            return

        try:
            status, resp = self.service.idempotent(
                tenant, "POST", self.path, key, body, produce)
        except IdempotencyConflict as exc:
            self._fail(409, "Idempotency Conflict", str(exc),
                       kind="idempotency-conflict")
            return
        except FileNotFoundError as exc:
            self._fail(400, "Source Not Found", str(exc))
            return
        except ev.ContractViolation as exc:
            self._fail(500, "Contract Violation", str(exc), kind="internal")
            return
        except Exception as exc:               # noqa: BLE001  不吞错
            self._fail(500, "Internal Error", f"{type(exc).__name__}: {exc}",
                       kind="internal")
            return
        self._send(status, resp)

    def do_GET(self):                         # noqa: N802
        tenant = self._tenant()
        if tenant is None:
            return
        if self.path == "/healthz":
            self._send(200, {"status": "ok", "tenant": tenant})
            return
        # ---- 血缘只读端点（§7.3 扩展，不在 openapi 三操作内，/healthz 同级）----
        m = re.fullmatch(r"/lineage/([^/]+)/([^/]+)/trace", self.path.split("?")[0])
        if m:
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            direction = (q.get("direction") or ["forward"])[0]
            depth_raw = (q.get("depth") or ["10"])[0]
            if direction not in ("forward", "reverse"):
                self._fail(400, "Validation Error",
                           "direction 仅支持 forward / reverse")
                return
            try:
                depth = int(depth_raw)
                if not (1 <= depth <= 50):
                    raise ValueError
            except ValueError:
                self._fail(400, "Validation Error", "depth 需为 1–50 整数")
                return
            try:
                result = self.service.lineage.trace(
                    m.group(1), m.group(2), direction=direction,
                    max_depth=depth)
            except Exception as exc:           # noqa: BLE001
                self._fail(500, "Internal Error",
                           f"{type(exc).__name__}: {exc}", kind="internal")
                return
            self._send(200, result)
            return
        m = re.fullmatch(r"/lineage/audit/([^/]+)", self.path)
        if m:
            try:
                result = self.service.lineage.audit(m.group(1))
            except Exception as exc:           # noqa: BLE001
                self._fail(500, "Internal Error",
                           f"{type(exc).__name__}: {exc}", kind="internal")
                return
            self._send(200, result)
            return
        m = re.fullmatch(r"/formulas/([^/]+)/versions", self.path)
        if not m:
            self._fail(404, "Not Found", "未知路径", kind="not-found")
            return
        try:
            status, resp = self.service.list_versions(m.group(1))
        except Exception as exc:               # noqa: BLE001
            self._fail(500, "Internal Error", f"{type(exc).__name__}: {exc}",
                       kind="internal")
            return
        if status == 404:
            self._send(status, resp, problem_json=True)
        else:
            self._send(status, resp)


def make_server(store: PostgresStore, *, host: str = "127.0.0.1",
                port: int = 8080, **service_kwargs) -> ThreadingHTTPServer:
    """构造服务；``service_kwargs`` 透传给 DataHubService。"""
    service = DataHubService(store, **service_kwargs)

    class BoundHandler(Handler):
        pass

    BoundHandler.service = service
    return ThreadingHTTPServer((host, port), BoundHandler)


def main() -> int:                            # pragma: no cover - 手工入口
    import argparse
    import os
    parser = argparse.ArgumentParser(description="data-hub-svc")
    parser.add_argument("--dsn", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--tenant", default="T-0001")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    if not args.dsn:
        print("需要 --dsn 或 DATABASE_URL", flush=True)
        return 2
    store = PostgresStore.connect(args.dsn, tenant_code=args.tenant)
    srv = make_server(store, host=args.host, port=args.port)
    print(f"data-hub-svc listening on {args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":                    # pragma: no cover
    raise SystemExit(main())
