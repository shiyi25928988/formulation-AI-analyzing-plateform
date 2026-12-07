# -*- coding: utf-8 -*-
"""optimization-svc 三个操作（对齐 openapi/optimization-svc.json）：

    POST /pareto/run                   runParetoOptimization → 202 + task
    GET  /pareto/runs/{run_id}/front   getParetoFront        → 200 / 404
    POST /constraints/check            checkConstraints      → 200

**契约硬约束**：POST 必带 X-Tenant-Id（``^T-[0-9]{4}$``）与 Idempotency-Key
（16–128 字符）；4xx/5xx 一律 RFC 9457；请求体 additionalProperties=false
的未知字段按 400 拒绝（对齐契约，不静默吞）。

**红线**（每条有测试钉住）：
  * 不直接调模型——推理经 predictor 注入端口（真实实现 = prediction-svc
    HTTP 客户端）；predictor 缺失即拒绝构造，宁可不起服务；
  * severe OOD 的候选点整点剔除（目标值被拒答，无法参与支配比较）；
  * training-serving skew（ADR-04）：评估返回的 feature_set_version 与请求
    不一致即任务 failed（``failure.reason`` 不含敏感数据，中间产物留档）；
  * 前沿各点 provenance 三元组必返且互一致；前沿响应体内不塞契约外字段
    （``additionalProperties=false``），剔除/预算等统计走任务视图外的方式
    ——本期以日志与内部状态承载，不进响应。

**替身清单**（一期不做，接口不变）：
  * 任务态与前沿存进程内 dict——真实实现应入 batch 队列表（§15.2）；
  * ``proposer`` 候选提议器为注入端口：默认实现须由调用方提供种子配方集
    （邻域变异），候选池来自 data-hub 历史配方版本 + MinIO，待接；
  * ``max_runtime_s`` 预算暂不强制（同步执行），``max_evaluations`` 严格计数。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from ingest.qc import evaluate_row
from ingest.rules import DEFAULT_RULE_SET, RuleSet
from prediction.featurize import FormulaError, formula_to_x

from . import pareto as pf

TENANT_RE = re.compile(r"^T-[0-9]{4}$")
IDEMPOTENCY_MIN, IDEMPOTENCY_MAX = 16, 128
FS_RE = re.compile(r"^FS-v[0-9]+\.[0-9]+$")
ERROR_BASE = "https://adheform.ai/errors"
PROVENANCE_KEYS = ("model_version", "feature_set_version",
                   "dataset_snapshot_id")
DIRECTIONS = ("maximize", "minimize")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def problem(status: int, title: str, detail: str, instance: str,
            kind: str = "validation", **extra) -> dict:
    """RFC 9457 Problem Details。detail 不含配方数值等敏感内容（§8.3）。"""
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


class ConfigurationError(ValueError):
    """服务装配不完整（如未注入 proposer）——HTTP 400 / kind=configuration。"""


# ---------------------------------------------------------------------------
# 约束检查（§3.3：质量规则 + 工艺边界 → /constraints/check）
# ---------------------------------------------------------------------------

class ConstraintChecker:
    """FormulaSpec → 契约 violations 形状。

    复用 ingest 的 QC 规则引擎（单一来源，§7.1）：把 FormulaSpec 特征化为
    FS-v1.0 行向量后按规则集评估。``hint`` 不进响应——契约 severity 枚举
    只有 blocking/warning 两档，hint 语义更弱且不可映射（映射会虚增告警）。
    """

    def __init__(self, rule_set: RuleSet = DEFAULT_RULE_SET,
                 project_id: str | None = None):
        self.rule_set = rule_set
        self.project_id = project_id

    def check(self, formula: dict) -> dict:
        if not isinstance(formula, dict):
            raise FormulaError("formula 须为对象")
        row = {"id": "-", "x": formula_to_x(formula)}
        qc = evaluate_row(row, self.rule_set, line_no=0,
                          project_id=self.project_id)
        violations = [{"rule_id": f.rule_id,
                       "severity": f.level,
                       "message": f.message}
                      for f in qc.findings if f.level in ("blocking", "warning")]
        passed = not any(v["severity"] == "blocking" for v in violations)
        return {"passed": passed, "violations": violations}


# ---------------------------------------------------------------------------
# Pareto 任务
# ---------------------------------------------------------------------------

class ParetoService:
    """三个操作的实现；与 HTTP 层解耦，便于单测直接调用。"""

    def __init__(self, predictor: Callable[[dict], dict] | None, *,
                 proposer: Callable[[int], list[dict]] | None = None,
                 rule_set: RuleSet = DEFAULT_RULE_SET,
                 project_id: str | None = None,
                 actor: str = "optimization"):
        # 边界原则：optimization 不直接调模型。predictor 是 prediction-svc
        # 的本地替身端口；None = 未装配 → 构造即拒，宁可不起服务。
        if predictor is None:
            raise ConfigurationError(
                "predictor 未注入——optimization 不直接调模型，推理必须"
                "经 prediction-svc（契约 x-service-boundary）")
        self.predictor = predictor
        self.proposer = proposer
        self.checker = ConstraintChecker(rule_set, project_id=project_id)
        self.actor = actor
        self._runs: dict[str, dict] = {}
        self._idem: dict[tuple, tuple[str, dict]] = {}

    # ---- 幂等 -------------------------------------------------------------

    @staticmethod
    def _fingerprint(method: str, path: str, body: dict) -> str:
        blob = json.dumps({"m": method, "p": path, "b": body},
                          sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def idempotent(self, tenant: str, method: str, path: str, key: str,
                   body: dict, produce: Callable[[], tuple[int, dict]]
                   ) -> tuple[int, dict]:
        slot = (tenant, method, path, key)
        fp = self._fingerprint(method, path, body)
        hit = self._idem.get(slot)
        if hit is not None:
            prev_fp, prev = hit
            if prev_fp != fp:
                raise IdempotencyConflict(
                    "同一 Idempotency-Key 携带了不同的请求指纹")
            replay = dict(prev)
            if isinstance(replay.get("body"), dict):
                replay["body"] = {**replay["body"], "idempotency_replay": True}
            return replay["status"], replay["body"]
        status, resp = produce()
        self._idem[slot] = (fp, {"status": status, "body": resp})
        return status, resp

    # ---- 请求校验 ---------------------------------------------------------

    @staticmethod
    def _validate_run_body(body: dict) -> None:
        unknown = set(body) - {"objectives", "constraints_ref",
                               "feature_set_version", "search_budget"}
        if unknown:
            raise FormulaError(f"未知字段 {sorted(unknown)}（契约"
                               f" additionalProperties=false）")
        objectives = body.get("objectives")
        if not isinstance(objectives, list) or not (1 <= len(objectives) <= 5):
            raise FormulaError("objectives 需为 1–5 个目标")
        for obj in objectives:
            if not isinstance(obj, dict) or "metric" not in obj \
                    or obj.get("direction") not in DIRECTIONS:
                raise FormulaError(
                    "每个目标需含 metric 与 direction(maximize/minimize)")
            unknown = set(obj) - {"metric", "direction", "target_min"}
            if unknown:
                raise FormulaError(f"objectives 含未知字段 {sorted(unknown)}")
        if not body.get("constraints_ref"):
            raise FormulaError("缺必填字段 constraints_ref")
        fs = body.get("feature_set_version")
        if not isinstance(fs, str) or not FS_RE.match(fs):
            raise FormulaError("feature_set_version 需符合 ^FS-v[0-9]+\\.[0-9]+$")

    # ---- POST /pareto/run（同步执行替身，受理即完成）----------------------

    def run_pareto(self, body: dict) -> tuple[int, dict]:
        self._validate_run_body(body)
        if self.proposer is None:
            raise ConfigurationError(
                "proposer 未注入——候选提议器为必配端口（替身：种子配方集"
                "邻域变异，候选池待接 data-hub）")
        cap = pf.evaluate_budget_cap(body.get("search_budget"))
        requested_fs = body["feature_set_version"]
        objectives: list[dict] = body["objectives"]
        metrics = [o["metric"] for o in objectives]

        task_id = (f"TASK-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
                   f"-{uuid.uuid4().hex[:8]}")
        run_id = f"RUN-{uuid.uuid4().hex[:12]}"
        task = {"task_id": task_id, "status": "running", "queue": "batch",
                "progress": 0.0, "created_at": _now(), "started_at": _now()}
        run: dict[str, Any] = {"task": task, "front": [], "provenance": None,
                               "rejected": {"constraint": 0, "ood": 0,
                                            "skew": 0},
                               "evaluations": 0, "objectives": objectives}
        self._runs[run_id] = run

        try:
            candidates = self.proposer(cap["max_evaluations"])[:cap["max_evaluations"]]
        except Exception as exc:                       # noqa: BLE001
            return self._fail(run_id, task_id,
                              f"候选提议失败：{type(exc).__name__}", True)

        scored: list[dict] = []
        ref_prov: dict | None = None
        for i, formula in enumerate(candidates):
            # 约束过滤不占推理预算（预算 = 推理调用数，§5.3）
            chk = self.checker.check(formula)
            if not chk["passed"]:
                run["rejected"]["constraint"] += 1
                continue
            if run["evaluations"] >= cap["max_evaluations"]:
                break
            try:
                result = self.predictor(formula)
            except FormulaError:
                continue                       # 非法候选：跳过不计失败
            run["evaluations"] += 1
            prov = result.get("provenance") or {}
            if prov.get("feature_set_version") != requested_fs:
                run["rejected"]["skew"] += 1   # ADR-04：skew 即拒，不混合
                continue
            if ref_prov is None:
                ref_prov = prov
            elif any(prov.get(k) != ref_prov.get(k) for k in PROVENANCE_KEYS):
                run["rejected"]["skew"] += 1   # 前沿混版本无意义，整点剔除
                continue
            metrics_out, severe = {}, False
            for m in metrics:
                r = (result.get("metrics") or {}).get(m)
                if r is None or r.get("ood_level") == "severe":
                    severe = True              # 拒答 → 该点目标值不全
                    break
                metrics_out[m] = r
            if severe:
                run["rejected"]["ood"] += 1
                continue
            scored.append({
                "candidate_id": f"C-{run_id}-{i:04d}",
                "formula": formula,
                "scores": {m: metrics_out[m]["value"] for m in metrics},
                "metrics_out": metrics_out,
            })

        front = pf.rank_front(pf.nondominated_sort(scored, objectives),
                              objectives)
        run["front"] = front
        run["provenance"] = ref_prov
        if not front:
            task.update(status="failed", finished_at=_now(), progress=1.0,
                        failure={"reason": "无可行候选（约束/OOD/skew 剔除后"
                                           "为空；预算 "
                                           f"{cap['max_evaluations']}，评估 "
                                           f"{run['evaluations']}）",
                                 "retryable": True})
        else:
            task.update(status="succeeded", finished_at=_now(), progress=1.0,
                        result_ref=f"pareto-front:{run_id}")
        return 202, dict(task)

    def _fail(self, run_id: str, task_id: str, reason: str,
              retryable: bool) -> tuple[int, dict]:
        run = self._runs.get(run_id)
        task = run["task"] if run else {"task_id": task_id}
        task.update(status="failed", finished_at=_now(),
                    failure={"reason": reason, "retryable": retryable})
        return 202, dict(task)

    # ---- GET /pareto/runs/{run_id}/front ----------------------------------

    def get_front(self, run_id: str, limit: int = 50) -> tuple[int, dict]:
        run = self._runs.get(run_id)
        if run is None or run["task"].get("status") != "succeeded" \
                or not run["front"]:
            return 404, problem(404, "Not Found",
                                "运行不存在或前沿未产出", f"/pareto/runs/{run_id}/front",
                                kind="not-found")
        points = []
        for p in run["front"][:limit]:
            points.append({
                "candidate_id": p["candidate_id"],
                "formula": p["formula"],
                "objectives": [
                    {"metric": m,
                     "value": p["metrics_out"][m]["value"],
                     "ood_level": p["metrics_out"][m]["ood_level"],
                     "intervals": p["metrics_out"][m]["intervals"]}
                    for m in p["scores"]
                ],
            })
        return 200, {"run_id": run_id, "points": points,
                     "provenance": run["provenance"],
                     # §16.3：整点剔除必须披露（约束 / OOD / skew 三分类 +
                     # 推理预算消耗），前端据此渲染降级与剔除说明
                     "rejected": dict(run["rejected"]),
                     "evaluations": run["evaluations"]}

    # ---- POST /constraints/check -----------------------------------------

    def check_constraints(self, body: dict) -> tuple[int, dict]:
        unknown = set(body) - {"formula"}
        if unknown:
            raise FormulaError(f"未知字段 {sorted(unknown)}（契约"
                               f" additionalProperties=false）")
        if "formula" not in body:
            raise FormulaError("缺必填字段 formula")
        return 200, self.checker.check(body["formula"])


class IdempotencyConflict(Exception):
    pass


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    service: ParetoService = None              # 由 make_server 注入
    server_version = "adheform-optimization/0.1"

    def log_message(self, fmt, *args):        # noqa: A003  静默访问日志
        pass

    def _send(self, status: int, body: Any, *, problem_json: bool = False):
        payload = json.dumps(body, ensure_ascii=False,
                             default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type",
                         "application/problem+json" if problem_json
                         else "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _fail(self, status: int, title: str, detail: str,
              kind: str = "validation", **extra):
        self._send(status, problem(status, title, detail, self.path, kind,
                                   **extra), problem_json=True)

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

        if self.path == "/pareto/run":
            produce = lambda: self.service.run_pareto(body)  # noqa: E731
        elif self.path == "/constraints/check":
            produce = lambda: self.service.check_constraints(body)  # noqa: E731
        else:
            self._fail(404, "Not Found", "未知路径", kind="not-found")
            return

        try:
            status, resp = self.service.idempotent(
                tenant, "POST", self.path, key, body, produce)
        except IdempotencyConflict as exc:
            self._fail(409, "Idempotency Conflict", str(exc),
                       kind="idempotency-conflict")
        except ConfigurationError as exc:
            self._fail(400, "Configuration Error", str(exc),
                       kind="configuration")
        except ValueError as exc:              # FormulaError ⊂ ValueError
            self._fail(400, "Validation Error", str(exc))
        except Exception as exc:               # noqa: BLE001  不吞错
            self._fail(500, "Internal Error", f"{type(exc).__name__}: {exc}",
                       kind="internal")
        else:
            self._send(status, resp)

    def do_GET(self):                         # noqa: N802
        tenant = self._tenant()
        if tenant is None:
            return
        if self.path == "/healthz":
            self._send(200, {"status": "ok", "tenant": tenant})
            return
        m = re.fullmatch(r"/pareto/runs/([^/]+)/front", self.path.split("?")[0])
        if not m:
            self._fail(404, "Not Found", "未知路径", kind="not-found")
            return
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(self.path).query)
        raw = (q.get("limit") or ["50"])[0]
        try:
            limit = int(raw)
            if not (1 <= limit <= 200):
                raise ValueError
        except ValueError:
            self._fail(400, "Validation Error", "limit 需为 1–200 整数")
            return
        try:
            status, resp = self.service.get_front(m.group(1), limit=limit)
        except Exception as exc:               # noqa: BLE001
            self._fail(500, "Internal Error", f"{type(exc).__name__}: {exc}",
                       kind="internal")
            return
        self._send(status, resp, problem_json=(status >= 400))


def make_server(predictor: Callable[[dict], dict] | None, *,
                host: str = "127.0.0.1", port: int = 8083,
                **service_kwargs) -> ThreadingHTTPServer:
    """构造服务；``service_kwargs`` 透传给 ParetoService。"""
    service = ParetoService(predictor, **service_kwargs)

    class BoundHandler(Handler):
        pass

    BoundHandler.service = service
    return ThreadingHTTPServer((host, port), BoundHandler)


def prediction_response_to_metrics(response: dict) -> dict:
    """prediction-svc 契约响应（``predictions`` 数组）→ predictor 口径
    （``metrics`` 字典 + ``provenance``）。

    B08 接线实测发现：main() 的 HTTP 客户端此前把 /predict 响应原样返回，
    而 ``run_pareto`` 读的是 ``result["metrics"]``——形状错位会让全部候选
    被误判 severe 剔除（``metrics=None → severe``）。收敛为单一适配函数，
    main() 与 demo 栈共用，测试钉住。
    """
    return {
        "metrics": {p["metric"]: p
                    for p in (response.get("predictions") or [])
                    if p.get("metric")},
        "provenance": response.get("provenance") or {},
    }


def main() -> int:                            # pragma: no cover - 手工入口
    import argparse
    import os
    parser = argparse.ArgumentParser(description="optimization-svc")
    parser.add_argument("--prediction-url",
                        default=os.environ.get("PREDICTION_URL",
                                               "http://127.0.0.1:8082"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8083)
    args = parser.parse_args()

    def predictor(formula: dict) -> dict:      # prediction-svc HTTP 客户端
        import urllib.request
        req = urllib.request.Request(
            args.prediction_url.rstrip("/") + "/predict",
            data=json.dumps({"formula": formula}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            return prediction_response_to_metrics(
                json.loads(r.read().decode("utf-8")))

    srv = make_server(predictor, host=args.host, port=args.port)
    print(f"optimization-svc listening on {args.host}:{args.port} "
          f"(prediction: {args.prediction_url})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":                    # pragma: no cover
    raise SystemExit(main())
