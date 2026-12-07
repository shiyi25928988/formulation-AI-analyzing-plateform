# -*- coding: utf-8 -*-
"""prediction-svc 最小可运行 HTTP 服务（标准库 http.server，零第三方依赖）。

对齐 `packages/contracts/openapi/prediction-svc.json` 的三个操作：

    POST /predict          predictSingle  → 200（同步，< 2s P95）
    POST /predict/batch    predictBatch   → 202 + 任务视图（异步替身：同步执行）
    GET  /tasks/{task_id}  getTask        → 200 / 404

**契约硬约束**：
  * POST 必带 `X-Tenant-Id` / `Idempotency-Key`；同键不同指纹 → 409；
    重放经响应头 ``Idempotency-Replay: true`` 标记（PredictResponse 的
    additionalProperties=false，不能像 data-hub 那样往体里塞标记字段）；
  * 4xx/5xx 一律 RFC 9457；**错误响应不携带任何预测结果**（契约明文）；
  * severe OOD 拒答：value/intervals/explanation 整体缺省；
  * provenance 三元组必返（红线）；返回数值时三档区间必返，未校准档
    ``calibrated=false`` 显式标记。

**替身声明**（一期不做，接口不变）：
  * 模型工件：启动时注入 ``ModelBundle``（生产从 model_registry + MinIO 加载）；
  * OOD 检测器：训练包络替身（§5.3 生产检测器接口不变）；
  * 解释器：``ModelBundle.explain_available=False`` 时降级 deferred；
  * ``candidate_set_ref``：本地 JSON 文件读取（MinIO 待接）；批量任务同步
    执行后直接 succeeded（应入 batch 队列），结果驻进程内存。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from datahub.pg_store import to_jsonable

from .featurize import FormulaError, formula_to_x
from .ood import EnvelopeOOD

ERROR_BASE = "https://adheform.ai/errors"
TENANT_RE = re.compile(r"^T-[0-9]{4}$")
IDEMPOTENCY_MIN, IDEMPOTENCY_MAX = 16, 128
CONFIDENCE_LEVELS = (0.5, 0.7, 0.9)
MAX_TARGETS = 8


class IdempotencyConflict(Exception):
    """同幂等键携带不同请求指纹——契约 409。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def problem(status: int, title: str, detail: str, instance: str,
            kind: str = "validation", **extra) -> dict:
    """RFC 9457；detail 不得含配方数值等敏感内容（§8.3）。"""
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


# ---------------------------------------------------------------------------
# 模型工件（启动时注入；生产从 model_registry + MinIO 加载）
# ---------------------------------------------------------------------------

@dataclass
class MetricModel:
    """单指标的模型 + 校准（§5.2 三档半宽；None = 样本不足未校准）。"""

    unit: str
    predictor: Any                      # predict(x) / contributions(x)
    calib: dict[float, float | None] = field(
        default_factory=lambda: {lv: None for lv in CONFIDENCE_LEVELS})
    residual_std: float = 0.0


@dataclass
class ModelBundle:
    """一次推理会话绑定的模型工件（无状态服务的启动装配）。"""

    model_version: str                  # M-vX.Y.Z（契约 pattern）
    feature_set_version: str            # FS-vX.Y（与工厂不一致即拒装配）
    dataset_snapshot_id: str            # SNP-YYYYMMDD-xxxxxxxx
    registry_id: str                    # model_registry 行 id（审计反查）
    metrics: dict[str, MetricModel]
    ood: EnvelopeOOD = field(default_factory=EnvelopeOOD)
    explain_available: bool = True      # False → 解释降级 deferred


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------

class PredictionService:
    """三个操作的实现；与 HTTP 层解耦，便于单测直接调用。"""

    def __init__(self, bundle: ModelBundle, feature_factory,
                 *, reader: Callable[[str], dict] | None = None):
        if bundle.feature_set_version != feature_factory.version:
            # ADR-04 红线：训练与服务特征集版本不一致即拒绝装配
            raise ValueError(
                f"特征集版本不一致：模型 {bundle.feature_set_version} ≠ "
                f"工厂 {feature_factory.version}（training-serving skew）")
        self.bundle = bundle
        self.factory = feature_factory
        self.reader = reader or self._read_local
        self._idem: dict[tuple, tuple[str, tuple[int, dict]]] = {}
        self._tasks: dict[str, dict] = {}
        self._batch_results: dict[str, list] = {}

    # ---- 幂等（进程内替身；重放标记走响应头，见模块 docstring） ------------

    @staticmethod
    def _fingerprint(method: str, path: str, body: dict) -> str:
        blob = json.dumps({"m": method, "p": path, "b": body},
                          sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def idempotent(self, tenant: str, method: str, path: str, key: str,
                   body: dict, produce: Callable[[], tuple[int, dict]]
                   ) -> tuple[int, dict, bool]:
        """返回 (status, body, is_replay)；同键不同指纹抛 IdempotencyConflict。"""
        slot = (tenant, method, path, key)
        fp = self._fingerprint(method, path, body)
        hit = self._idem.get(slot)
        if hit is not None:
            prev_fp, prev_resp = hit
            if prev_fp != fp:
                raise IdempotencyConflict(
                    "同一 Idempotency-Key 携带了不同的请求指纹")
            return prev_resp[0], prev_resp[1], True
        status, resp = produce()
        self._idem[slot] = (fp, (status, resp))
        return status, resp, False

    # ---- 校验 ---------------------------------------------------------------

    @staticmethod
    def _check_targets(bundle: ModelBundle, targets: Any) -> list[str]:
        if not isinstance(targets, list) or not (1 <= len(targets) <= MAX_TARGETS):
            raise FormulaError(f"targets 须为 1–{MAX_TARGETS} 个指标的数组")
        unknown = [t for t in targets if t not in bundle.metrics]
        if unknown:
            raise FormulaError(f"未知指标代码 {unknown}（须与 model_registry "
                               f"注册的训练目标一致）")
        return list(targets)

    # ---- POST /predict -------------------------------------------------------

    def predict(self, body: dict) -> tuple[int, dict]:
        formula = body.get("formula")
        if not isinstance(formula, dict):
            raise FormulaError("缺必填字段 formula")
        targets = self._check_targets(self.bundle, body.get("targets"))
        options = body.get("options") or {}
        explain = bool(options.get("explain", True))
        calibrate = bool(options.get("calibrate", True))
        # ood_check=false 仅省略提示语义；ood_level 永远计算（红线不可关闭）

        x = self.factory.transform(formula_to_x(formula))
        ood = self.bundle.ood.level(x)

        predictions = []
        for code in targets:
            predictions.append(self._predict_one(code, x, ood,
                                                 explain=explain,
                                                 calibrate=calibrate))
        return 200, {
            "request_id": str(uuid.uuid4()),
            "predictions": predictions,
            "provenance": self._provenance(),
        }

    def _provenance(self) -> dict:
        return {"model_version": self.bundle.model_version,
                "feature_set_version": self.factory.version,
                "dataset_snapshot_id": self.bundle.dataset_snapshot_id,
                "served_at": _now(),
                "registry_id": self.bundle.registry_id}

    def _interval(self, mm: MetricModel, value: float, level: float,
                  calibrate: bool) -> dict:
        """conformal 单档；未校准/关闭校准时 calibrated=false 显式标记。"""
        hw = mm.calib.get(level)
        if calibrate and hw is not None:
            calibrated = True
        else:
            calibrated = False
            if calibrate:               # 该档样本不足 → 回落（最宽已校准档或残差）
                calibrated_hws = [h for h in mm.calib.values() if h is not None]
                hw = (max(calibrated_hws) * 1.5 if calibrated_hws
                      else mm.residual_std)
            else:                       # 显式关校准：结构必返，标记未校准
                hw = mm.residual_std
        return {"confidence": level, "p_low": round(value - hw, 3),
                "p_high": round(value + hw, 3), "calibrated": calibrated}

    def _predict_one(self, code: str, x: list[float], ood: str, *,
                     explain: bool, calibrate: bool) -> dict:
        mm = self.bundle.metrics[code]
        entry: dict = {"metric": code, "unit": mm.unit, "ood_level": ood}
        if ood == "severe":
            # §4.3 红线：拒答该指标，绝不返回看似合理的数字
            return entry
        value = round(float(mm.predictor.predict(x)), 3)
        entry["value"] = value
        if ood == "advisory":
            entry["advisory_only"] = True    # 语义红线：advisory 必标
        entry["intervals"] = [self._interval(mm, value, lv, calibrate)
                              for lv in CONFIDENCE_LEVELS]
        if explain:
            entry["explanation"] = self._explain(mm, x)
        return entry

    def _explain(self, mm: MetricModel, x: list[float]) -> dict:
        if not self.bundle.explain_available:
            # §15.2：解释比推理贵 5 倍以上，是可降级项——不阻塞推理
            return {"method": "linear-group", "top_factors": [],
                    "status": "deferred"}
        contribs = mm.predictor.contributions(x)
        names = self.factory.feature_names()
        ranked = sorted(((names[i], c) for i, c in enumerate(contribs)
                         if i < len(names)), key=lambda p: -abs(p[1]))
        return {"method": "linear-group",
                "top_factors": [{"feature": f, "contribution": round(c, 4)}
                                for f, c in ranked[:10]],
                "status": "inline"}

    # ---- POST /predict/batch + GET /tasks/{id} ------------------------------

    def predict_batch(self, body: dict) -> tuple[int, dict]:
        ref = body.get("candidate_set_ref")
        if not ref:
            raise FormulaError("缺必填字段 candidate_set_ref")
        targets = self._check_targets(self.bundle, body.get("targets"))
        options = body.get("options") or {}
        explain = bool(options.get("explain", False))    # 批量默认关（成本）
        calibrate = bool(options.get("calibrate", True))

        candidates = self.reader(ref)
        if not isinstance(candidates, list) or not candidates:
            raise FormulaError("candidate_set 须为非空数组")
        if not isinstance(candidates[0], dict) or "formula" not in candidates[0]:
            raise FormulaError('candidate 须为 {"candidate_id", "formula"}')

        task_id = (f"TASK-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
                   f"-{uuid.uuid4().hex[:8]}")
        task = {"task_id": task_id, "status": "succeeded", "queue": "batch",
                "progress": 1.0, "created_at": _now(), "started_at": _now(),
                "finished_at": _now(),
                "result_ref": f"mem://batch-results/{task_id}.json"}
        results = []
        for cand in candidates:
            x = self.factory.transform(formula_to_x(cand["formula"]))
            ood = self.bundle.ood.level(x)
            results.append({
                "candidate_id": cand.get("candidate_id"),
                "ood_level": ood,
                "predictions": [
                    self._predict_one(code, x, ood, explain=explain,
                                      calibrate=calibrate)
                    for code in targets],
            })
        self._batch_results[task_id] = results
        self._tasks[task_id] = task
        return 202, task

    def get_task(self, task_id: str) -> tuple[int, dict]:
        task = self._tasks.get(task_id)
        if task is None:
            return 404, problem(404, "Not Found", "任务不存在",
                                f"/tasks/{task_id}", kind="not-found")
        return 200, dict(task)

    # ---- candidate_set_ref 读取替身 ------------------------------------------

    @staticmethod
    def _read_local(ref: str) -> list:
        path = Path(ref)
        if not path.exists():
            raise FileNotFoundError(f"candidate_set_ref 不存在：{ref}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("candidates", [data])
        return data


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    service: PredictionService = None         # 由 make_server 注入
    server_version = "adheform-prediction/0.1"

    def log_message(self, fmt, *args):        # noqa: A003  静默默认访问日志
        pass

    def _send(self, status: int, body, *, problem_json: bool = False,
              extra_headers: dict | None = None):
        payload = json.dumps(to_jsonable(body), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type",
                         "application/problem+json" if problem_json
                         else "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def _fail(self, status: int, title: str, detail: str, kind: str = "validation"):
        self._send(status, problem(status, title, detail, self.path, kind),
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

        if self.path == "/predict":
            produce = lambda: self.service.predict(body)  # noqa: E731
        elif self.path == "/predict/batch":
            produce = lambda: self.service.predict_batch(body)  # noqa: E731
        else:
            self._fail(404, "Not Found", "未知路径", kind="not-found")
            return

        try:
            status, resp, replay = self.service.idempotent(
                tenant, "POST", self.path, key, body, produce)
        except IdempotencyConflict as exc:
            self._fail(409, "Idempotency Conflict", str(exc),
                       kind="idempotency-conflict")
            return
        except FileNotFoundError as exc:
            self._fail(400, "Candidate Set Not Found", str(exc))
            return
        except (FormulaError, ValueError) as exc:
            self._fail(400, "Validation Error", str(exc))
            return
        except Exception as exc:               # noqa: BLE001  不吞错
            # 契约：错误响应不携带任何预测结果
            self._fail(500, "Internal Error", f"{type(exc).__name__}: {exc}",
                       kind="internal")
            return
        headers = {"Idempotency-Replay": "true"} if replay else None
        self._send(status, resp, extra_headers=headers)

    def do_GET(self):                         # noqa: N802
        tenant = self._tenant()
        if tenant is None:
            return
        if self.path == "/healthz":
            self._send(200, {"status": "ok", "tenant": tenant})
            return
        m = re.fullmatch(r"/tasks/([^/]+)", self.path)
        if not m:
            self._fail(404, "Not Found", "未知路径", kind="not-found")
            return
        try:
            status, resp = self.service.get_task(m.group(1))
        except Exception as exc:               # noqa: BLE001
            self._fail(500, "Internal Error", f"{type(exc).__name__}: {exc}",
                       kind="internal")
            return
        self._send(status, resp, problem_json=(status >= 400))


def make_server(bundle: ModelBundle, feature_factory, *,
                host: str = "127.0.0.1", port: int = 8082,
                **service_kwargs) -> ThreadingHTTPServer:
    """构造服务；``service_kwargs`` 透传给 PredictionService。"""
    service = PredictionService(bundle, feature_factory, **service_kwargs)

    class BoundHandler(Handler):
        pass

    BoundHandler.service = service
    return ThreadingHTTPServer((host, port), BoundHandler)


def main() -> int:                            # pragma: no cover - 手工入口
    import argparse
    import os
    from features.factory import get_approved

    parser = argparse.ArgumentParser(description="prediction-svc")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8082)
    args = parser.parse_args()
    # 模型工件加载（model_registry + MinIO）待接：当前以默认空包络启动，
    # 所有预测 severe 拒答——宁可全拒也不返回看似合理的数字。
    bundle = ModelBundle(model_version="M-v0.0.0",
                         feature_set_version=get_approved().version,
                         dataset_snapshot_id="SNP-00000000-00000000",
                         registry_id="unloaded", metrics={})
    srv = make_server(bundle, get_approved(), host=args.host, port=args.port)
    print(f"prediction-svc listening on {args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":                    # pragma: no cover
    raise SystemExit(main())
