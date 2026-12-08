# -*- coding: utf-8 -*-
"""experiment-svc 最小可运行 HTTP 服务（标准库 http.server，零第三方依赖）。

对齐 `packages/contracts/openapi/experiment-svc.json` 的三个操作：

    POST /experiments                          createExperiment   → 201
    POST /experiments/{id}/transitions         transitionExperiment → 200 / 409
    GET  /experiments/{id}                     getExperiment      → 200 / 404

**契约硬约束**（同 data-hub-svc，校验器口径）：
  * 所有 POST 必带 `X-Tenant-Id`（``^T-[0-9]{4}$``）与 `Idempotency-Key`；
  * 同键不同指纹 → 409 idempotency-conflict；
  * 非法状态迁移 → 409 ``/errors/invalid-transition``（契约明文）；
  * 4xx/5xx 一律 RFC 9457 Problem Details。

**边界与替身声明**（一期不做，接口不变）：
  * 质量判定：QC_PENDING → ACCEPTED/REJECTED 由 data-hub-svc 规则引擎
    驱动（§7.1），本切片只校验迁移合法性并落状态日志，不判定；
  * ``results`` 约定：``{"items": [{metric, value, unit?, test_standard?,
    raw_value?, raw_unit?, condition?, measured_at?, raw_ref?}]}``——契约
    只约束「COMPLETED 时必带测试结果集」，行结构按 DDL test_result 列
    承载；``measured_at`` 落 ``test_condition_json.measured_at``（DDL 无
    独立列，不静默丢弃）；metric 按 code 解析 metric_definition；
  * ``recommendation_batch_id`` 双口径（R3.13 批次语义对齐）：契约批次
    标识（RB-YYYYMMDD-xxxxxxxx，006 recommendation.batch_code）按 code
    解析 recommendation uuid 后落 experiment.recommendation_id（uuid FK），
    并把批次回写为 accepted（decided_by=actor）；uuid 直存仍兼容（一期
    过渡口径）。批次不存在 = 400（MasterDataNotFound 同径）；
  * 幂等键表：进程内内存（同 data-hub-svc 替身），真实实现落库。
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

from datahub import events as ev
from datahub.pg_store import MasterDataNotFound, PostgresStore, StoreError, \
    to_jsonable
from .machine import (INITIAL_STATE, REASON_REQUIRED, IllegalTransition,
                      check_transition)

ERROR_BASE = "https://adheform.ai/errors"
TENANT_RE = re.compile(r"^T-[0-9]{4}$")
IDEMPOTENCY_MIN, IDEMPOTENCY_MAX = 16, 128
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
                     r"[0-9a-f]{12}$", re.IGNORECASE)
# 契约推荐批次标识（active-learning-svc _batch_id 生成；006 batch_code 落库口径）
BATCH_CODE_RE = re.compile(r"^RB-[0-9]{8}-[0-9a-f]{8}$")


class IdempotencyConflict(Exception):
    """同幂等键携带不同请求指纹——契约 409。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def problem(status: int, title: str, detail: str, instance: str,
            kind: str = "validation", **extra) -> dict:
    """RFC 9457 Problem Details（与 data-hub-svc 同构；detail 不含配方数值）。"""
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


class ExperimentService:
    """三个操作的实现；与 HTTP 层解耦，便于单测直接调用。"""

    def __init__(self, store: PostgresStore, *,
                 project_code: str = "P-0001",
                 actor: str = "experiment-svc"):
        self.store = store
        self.project_code = project_code
        self.actor = actor
        self._idem: dict[tuple, tuple[str, tuple[int, dict]]] = {}

    # ---- 幂等（与 data-hub-svc 同构的进程内替身） --------------------------

    @staticmethod
    def _fingerprint(method: str, path: str, body: dict) -> str:
        blob = json.dumps({"m": method, "p": path, "b": body},
                          sort_keys=True, ensure_ascii=False)
        import hashlib
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def idempotent(self, tenant: str, method: str, path: str, key: str,
                   body: dict, produce: Callable[[], tuple[int, dict]]
                   ) -> tuple[int, dict]:
        slot = (tenant, method, path, key)
        fp = self._fingerprint(method, path, body)
        hit = self._idem.get(slot)
        if hit is not None:
            prev_fp, prev_resp = hit
            if prev_fp != fp:
                raise IdempotencyConflict(
                    "同一 Idempotency-Key 携带了不同的请求指纹")
            replay = dict(prev_resp[1])
            if isinstance(replay, dict):
                replay = {**replay, "idempotency_replay": True}
            return prev_resp[0], replay
        status, resp = produce()
        self._idem[slot] = (fp, (status, resp))
        return status, resp

    # ---- 视图 ---------------------------------------------------------------

    @staticmethod
    def _view(exp: dict, state_log: list[dict]) -> dict:
        """ExperimentView（契约 additionalProperties=false，恰四字段）。"""
        log_items = []
        for row in state_log:
            item = {"from_state": row["from_state"],
                    "to_state": row["to_state"],
                    "actor": row["actor"],
                    "at": to_jsonable(row.get("logged_at"))}
            if row.get("reason") is not None:
                item["reason"] = row["reason"]
            log_items.append(item)
        return {"experiment_id": exp["id"],
                "formula_version_id": exp["formula_version_id"],
                "state": exp["state"],
                "state_log": log_items}

    def _state_log(self, experiment_id: str) -> list[dict]:
        rows = self.store.where("experiment_state_log",
                                experiment_id=experiment_id)
        rows.sort(key=lambda r: to_jsonable(r.get("logged_at")) or "")
        return rows

    # ---- POST /experiments ---------------------------------------------------

    def create_experiment(self, body: dict) -> tuple[int, dict]:
        fv_id = body["formula_version_id"]
        if not UUID_RE.match(fv_id or ""):
            raise ValueError("formula_version_id 必须是 uuid"
                             "（001 formula_version.id）")
        if self.store.get("formula_version", fv_id) is None:
            raise MasterDataNotFound(
                f"formula_version {fv_id!r} 不存在；先经 data-hub-svc 导入")

        project_id = self.store.resolve_master("project", self.project_code)
        rec_id = body.get("recommendation_batch_id")
        rec_uuid = None
        if rec_id is not None:
            if UUID_RE.match(rec_id):
                rec_uuid = rec_id          # uuid 直存（一期过渡口径，兼容）
            elif BATCH_CODE_RE.match(rec_id):
                # R3.13 批次语义对齐：按契约批次标识解析 uuid，采纳即回写
                rows = self.store.where("recommendation",
                                        batch_code=rec_id)
                if not rows:
                    raise MasterDataNotFound(
                        f"推荐批次 {rec_id!r} 不存在（recommendation."
                        "batch_code）；先经 active-learning-svc 推荐落表")
                rec_uuid = rows[0]["id"]
                if rows[0].get("state") == "proposed":
                    self.store.update("recommendation", rec_uuid, {
                        "state": "accepted",
                        "decided_by": self.actor,
                        "decided_at": datetime.now(timezone.utc)
                                      .isoformat(timespec="seconds"),
                    })
            else:
                raise ValueError(
                    "recommendation_batch_id 须为 uuid 或契约批次标识"
                    "（RB-YYYYMMDD-xxxxxxxx）")

        exp = self.store.insert("experiment", {
            "project_id": project_id,
            "code": f"EXP-{uuid.uuid4().hex[:8]}",
            "formula_version_id": fv_id,
            "recommendation_id": rec_uuid,
            "priority": body.get("priority", "normal"),
            "state": INITIAL_STATE,
        })
        self.store.insert("experiment_state_log", {
            "experiment_id": exp["id"],
            "from_state": INITIAL_STATE,
            "to_state": INITIAL_STATE,       # 创建记录：from=to
            "actor": self.actor,
        })
        return 201, self._view(exp, self._state_log(exp["id"]))

    # ---- POST /experiments/{id}/transitions ---------------------------------

    def transition(self, experiment_id: str, body: dict) -> tuple[int, dict]:
        exp = self.store.get("experiment", experiment_id)
        if exp is None:
            raise LookupError(f"experiment {experiment_id!r} 不存在")

        from_state, to_state = exp["state"], body["to_state"]
        check_transition(from_state, to_state)      # 非法 → IllegalTransition

        reason = body.get("reason")
        if to_state in REASON_REQUIRED and not (reason or "").strip():
            raise ValueError(
                f"迁移到 {to_state} 必填 reason（负结果一等数据，§3.3）")

        results = body.get("results")
        has_results = False
        if to_state == "COMPLETED":
            items = self._write_results(experiment_id, results)
            has_results = bool(items)

        finished_at = _now() if to_state in ("COMPLETED", "REJECTED",
                                             "CANCELLED") else None
        patch: dict = {"state": to_state, "state_reason": reason}
        if finished_at:
            patch["finished_at"] = finished_at
        updated = self.store.update("experiment", experiment_id, patch)

        self.store.insert("experiment_state_log", {
            "experiment_id": experiment_id,
            "from_state": from_state, "to_state": to_state,
            "actor": body["actor"], "reason": reason,
        })

        if to_state == "COMPLETED":
            # 目录注册 publisher == experiment-svc；data-hub-svc 的
            # DataAccepted/DataRejected 归 QC 侧（§7.1），此处不越界。
            self.store.emit("experiment-svc", "ExperimentCompleted", {
                "experiment_id": experiment_id,
                "formula_version_id": updated["formula_version_id"],
                "completed_at": finished_at,
                "has_results": has_results,
            }, event_id=f"EXPC-{experiment_id}",
                aggregate_id=experiment_id)

        return 200, self._view(updated, self._state_log(experiment_id))

    def _write_results(self, experiment_id: str,
                       results: dict | None) -> list[dict]:
        """COMPLETED 的测试结果集 → test_result 行（metric 按 code 解析）。"""
        if results is None:
            raise ValueError("迁移到 COMPLETED 必带 results（测试结果集）")
        items = results.get("items")
        if not isinstance(items, list):
            raise ValueError('results 须为 {"items": [...]} 行数组')
        written = []
        for item in items:
            metric_code = item.get("metric")
            rows = self.store.where("metric_definition", code=metric_code)
            if not rows:
                raise MasterDataNotFound(
                    f"metric_definition code={metric_code!r} 不存在")
            metric = rows[0]
            condition = dict(item.get("condition") or {})
            if item.get("measured_at") is not None:
                condition["measured_at"] = item["measured_at"]
            unit = item.get("unit")
            row = {
                "experiment_id": experiment_id,
                "metric_id": metric["id"],
                "test_standard": item.get("test_standard", "internal"),
                "test_condition_json": condition,
                "value": item["value"],
            }
            if unit and unit != metric.get("unit"):
                # 非基准单位：原始值/单位审计保留（§3.3 口径）
                row["raw_value"] = item["value"]
                row["raw_unit"] = unit
            if item.get("raw_ref") is not None:
                row["raw_ref"] = item["raw_ref"]
            written.append(self.store.insert("test_result", row))
        return written

    # ---- GET /experiments/{id} ----------------------------------------------

    def get_experiment(self, experiment_id: str) -> tuple[int, dict]:
        exp = self.store.get("experiment", experiment_id)
        if exp is None:
            return 404, problem(404, "Not Found", "实验不存在",
                                f"/experiments/{experiment_id}",
                                kind="not-found")
        return 200, self._view(exp, self._state_log(experiment_id))


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    service: ExperimentService = None         # 由 make_server 注入
    server_version = "adheform-experiment/0.1"

    def log_message(self, fmt, *args):        # noqa: A003  静默默认访问日志
        pass

    def _send(self, status: int, body, *, problem_json: bool = False):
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

        m = re.fullmatch(r"/experiments/([^/]+)/transitions", self.path)
        if self.path == "/experiments":
            if "formula_version_id" not in body:
                self._fail(400, "Validation Error",
                           "缺必填字段 formula_version_id")
                return
            produce = lambda: self.service.create_experiment(body)  # noqa: E731
        elif m:
            if "to_state" not in body or "actor" not in body:
                self._fail(400, "Validation Error",
                           "缺必填字段 to_state / actor")
                return
            produce = lambda: self.service.transition(  # noqa: E731
                m.group(1), body)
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
        except LookupError as exc:
            self._fail(404, "Not Found", str(exc), kind="not-found")
            return
        except IllegalTransition as exc:
            self._fail(409, "Invalid Transition", str(exc),
                       kind="invalid-transition")
            return
        except (ValueError, MasterDataNotFound) as exc:
            self._fail(400, "Validation Error", str(exc))
            return
        except StoreError as exc:
            self._fail(409, "Conflict", str(exc), kind="conflict")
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
        m = re.fullmatch(r"/experiments/([^/]+)", self.path)
        if not m:
            self._fail(404, "Not Found", "未知路径", kind="not-found")
            return
        try:
            status, resp = self.service.get_experiment(m.group(1))
        except Exception as exc:               # noqa: BLE001
            self._fail(500, "Internal Error", f"{type(exc).__name__}: {exc}",
                       kind="internal")
            return
        self._send(status, resp, problem_json=(status >= 400))


def make_server(store: PostgresStore, *, host: str = "127.0.0.1",
                port: int = 8081, **service_kwargs) -> ThreadingHTTPServer:
    """构造服务；``service_kwargs`` 透传给 ExperimentService。"""
    service = ExperimentService(store, **service_kwargs)

    class BoundHandler(Handler):
        pass

    BoundHandler.service = service
    return ThreadingHTTPServer((host, port), BoundHandler)


def main() -> int:                            # pragma: no cover - 手工入口
    import argparse
    import os
    parser = argparse.ArgumentParser(description="experiment-svc")
    parser.add_argument("--dsn", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--tenant", default="T-0001")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()
    if not args.dsn:
        print("需要 --dsn 或 DATABASE_URL", flush=True)
        return 2
    store = PostgresStore.connect(args.dsn, tenant_code=args.tenant)
    srv = make_server(store, host=args.host, port=args.port)
    print(f"experiment-svc listening on {args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":                    # pragma: no cover
    raise SystemExit(main())
