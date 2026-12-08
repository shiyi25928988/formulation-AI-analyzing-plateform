# -*- coding: utf-8 -*-
"""active-learning-svc 服务层（R3.8）：两操作实现，HTTP 层待接。

**端口注入（边界原则机械化，沿 optimization R3.7 惯例）**：

* ``bundle`` —— ``prediction.service.ModelBundle``：provenance 三元组来源
  （model_version / feature_set_version / dataset_snapshot_id / registry_id），
  契约红线「推荐响应必返 provenance」由构造参数结构性保证；
* ``surrogate`` —— ``predict(x) -> float`` / ``predict_std(x) -> float``，
  签名对齐 ``tests/replay/surrogate.BaggedEnsemble``（LightGBM 适配器接口
  不变）。active_* 策略缺失即 ``ConfigurationError``；doe_* 冷启动不需要；
* ``pool_reader`` —— ``candidate_pool_ref -> [{candidate_id, x, formula}]``。
  候选池由约束库在 T0 重建（§17.2 陷阱三），服务只消费不从结果反推；
  替身：data-hub 候选集落表后的查询端口待接；
* ``ood`` —— ``EnvelopeOOD.level(x)``（复用 prediction.ood）；空包络 → 全
  severe 披露（诚实降级，语义见模块 docstring）；
* ``emit`` —— 事件汇 ``(event_type, payload)``。payload 先过
  ``datahub.events.validate_payload`` 运行时契约门禁 + publisher 交叉检查，
  违约抛 ``ContractViolation``——发出即违约，宁可抛错不可静默放行。
  默认进程内收集；``pg_event_sink`` 把事件汇接到共享事件存储
  ``domain_event``（§16.4 信封 + 审计哈希链，R3.9 接线）。

**intervals 立场（红线推导）**：interval schema 明文「未校准模型不得返回本
结构」。surrogate 端口无 conformal 校准 → 候选一律不返 intervals（schema
可选），待接 prediction-svc 校准输出后再返——宁缺毋假。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from datahub.events import ContractViolation, publisher_of, validate_payload
from prediction.ood import EnvelopeOOD
from prediction.service import ModelBundle

from . import acquisition as acq

_MODEL_RE = re.compile(r"^M-v\d+\.\d+\.\d+$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _batch_id() -> str:
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"RB-{day}-{uuid.uuid4().hex[:8]}"


class IdempotencyConflict(Exception):
    """同幂等键不同请求指纹——409 语义，由 HTTP 层映射。"""


class ActiveLearningService:
    """推荐两操作的实现；与 HTTP 层解耦，单测直接调用。"""

    def __init__(self, bundle: ModelBundle, *, surrogate=None,
                 pool_reader: Callable[[str], list[dict]] | None = None,
                 ood: EnvelopeOOD | None = None,
                 emit: Callable[[str, dict], None] | None = None,
                 batch_writer: Callable[[dict], dict] | None = None,
                 beta: float = acq.BETA_UCB,
                 metrics_allowed: frozenset[str] | None = None):
        self.bundle = bundle
        self.surrogate = surrogate
        self.pool_reader = pool_reader
        self.ood = ood or EnvelopeOOD()          # 空包络 → 全 severe 披露
        self.beta = beta
        # 装配指标绑定：surrogate 是单指标的（RegistrySurrogate 按 metric
        # 加载），objective.metric 超出装配集即拒——否则不同指标会拿到
        # 同一份预测（provenance 混淆）。None = 不限（服务层单测用假端口）。
        self.metrics_allowed = metrics_allowed
        # 批次落表端口（R3.13）：成功推荐写 recommendation 行（001 + 006
        # batch_code）。None = 不落表（批次只在进程内）——生产装配路径
        # （assemble_service/main）必配 pg_batch_writer；服务层单测可注入
        # 捕获替身。落表先于事件广播（先持久化后广播，outbox 精神）。
        self.batch_writer = batch_writer
        if emit is None:
            self._published: list[tuple[str, dict]] = []
            self.emit = self._collect
        else:
            self.emit = emit
            self._published = []
        self._tasks: dict[str, dict] = {}
        self._batches: dict[str, dict] = {}

    # ---- 事件汇（替身）：运行时契约门禁 --------------------------------

    def _collect(self, event_type: str, payload: dict) -> None:
        if publisher_of(event_type) != "active-learning-svc":
            raise ContractViolation(
                f"{event_type} 的 publisher 是 "
                f"{publisher_of(event_type)}，本服务不得越界发出")
        validate_payload(event_type, payload)
        self._published.append((event_type, payload))

    # ---- 校验 --------------------------------------------------------

    def _validate_body(self, body: dict) -> None:
        if not isinstance(body, dict):
            raise ValueError("请求体必须是 JSON 对象")
        allowed = {"objective", "batch_size", "candidate_pool_ref",
                   "model_version", "feature_set_version", "strategy",
                   "diversity_constraint"}
        unknown = set(body) - allowed
        if unknown:
            raise ValueError(f"未知字段：{sorted(unknown)}")
        missing = {"objective", "batch_size", "candidate_pool_ref",
                   "model_version"} - set(body)
        if missing:
            raise ValueError(f"缺必填字段：{sorted(missing)}")
        obj = body["objective"]
        if not isinstance(obj, dict) or set(obj) - {"metric", "target_min"} \
                or "metric" not in obj or "target_min" not in obj:
            raise ValueError("objective 仅允许 {metric, target_min} 且必填")
        if not isinstance(obj["metric"], str) or not obj["metric"]:
            raise ValueError("objective.metric 必须是非空指标代码")
        if self.metrics_allowed is not None \
                and obj["metric"] not in self.metrics_allowed:
            raise ValueError(
                f"objective.metric {obj['metric']!r} 超出装配指标集 "
                f"{sorted(self.metrics_allowed)}（surrogate 为单指标装配）")
        if not isinstance(obj["target_min"], (int, float)) \
                or isinstance(obj["target_min"], bool):
            raise ValueError("objective.target_min 必须是数值")
        bs = body["batch_size"]
        if not isinstance(bs, int) or isinstance(bs, bool) \
                or not 1 <= bs <= 24:
            raise ValueError("batch_size 必须是 1..24 的整数")
        if not _MODEL_RE.match(body["model_version"]):
            raise ValueError("model_version 须为 M-vX.Y.Z（契约 pattern）")
        strategy = body.get("strategy", "active_ucb")
        if strategy not in acq.STRATEGIES:
            raise ValueError(f"strategy 须为 {acq.STRATEGIES} 之一")
        fs = body.get("feature_set_version")
        if fs is not None and fs != self.bundle.feature_set_version:
            # ADR-04：请求特征集与模型绑定特征集不一致即拒（training-serving skew）
            raise ValueError(
                f"feature_set_version 不一致：请求 {fs} ≠ 模型 "
                f"{self.bundle.feature_set_version}（skew，拒绝推荐）")
        div = body.get("diversity_constraint")
        if div is not None:
            if not isinstance(div, dict) or set(div) - {"min_distance"}:
                raise ValueError("diversity_constraint 仅允许 min_distance")
            md = div.get("min_distance")
            if not isinstance(md, (int, float)) or isinstance(md, bool) \
                    or md < 0:
                raise ValueError("min_distance 必须是非负数值")

    def _load_pool(self, ref: str) -> list[dict]:
        if self.pool_reader is None:
            raise acq.ConfigurationError(
                "pool_reader 未注入——候选池读取为必配端口（约束库 T0 重建，"
                "§17.2 陷阱三；替身：data-hub 候选集落表后的查询待接）")
        pool = self.pool_reader(ref)
        if not isinstance(pool, list) or not pool:
            raise ValueError(f"候选池 {ref} 为空或不可读")
        for c in pool:
            if not isinstance(c, dict) or \
                    not {"candidate_id", "x", "formula"} <= set(c):
                raise ValueError("候选必须含 candidate_id / x / formula")
            if not isinstance(c["x"], list) or not c["x"] or any(
                    v is not None and not isinstance(v, (int, float))
                    for v in c["x"]):
                raise ValueError(f"候选 {c['candidate_id']} 的 x 非法")
        return pool

    # ---- 操作一：POST /recommend（异步任务） --------------------------

    def recommend(self, body: dict) -> tuple[int, dict]:
        self._validate_body(body)
        task_id = (f"TASK-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
                   f"-{uuid.uuid4().hex[:8]}")
        batch_id = _batch_id()
        task = {"task_id": task_id, "status": "running", "queue": "batch",
                "progress": 0.0, "created_at": _now(), "started_at": _now()}
        self._tasks[task_id] = task
        self._batches[batch_id] = {"task": task, "result": None}

        strategy = body.get("strategy", "active_ucb")
        k: int = body["batch_size"]
        min_distance = (body.get("diversity_constraint") or {}).get(
            "min_distance", 0.0)
        try:
            pool = self._load_pool(body["candidate_pool_ref"])
            xs = [[0.0 if v is None else float(v) for v in c["x"]]
                  for c in pool]
            if strategy in acq.DOE_STRATEGIES:
                if strategy == "doe_latin":
                    idx = acq.latin_indices(xs, k)
                    gains = acq._cold_gains(xs)
                else:
                    idx = acq.maximin_indices(xs, k)
                    gains = acq._cold_gains(xs)
            else:
                if self.surrogate is None:
                    raise acq.ConfigurationError(
                        f"surrogate 未注入——{strategy} 需要点估计与不确定性"
                        "（predict / predict_std，对齐回放代理模型接口）")
                preds = [float(self.surrogate.predict(x)) for x in xs]
                if strategy == "active_ucb":
                    labeled = list(getattr(self.surrogate, "X_fit", []) or [])
                    gains = acq.score_ucb(xs, preds, labeled, beta=self.beta)
                else:                       # active_ei
                    stds = [float(self.surrogate.predict_std(x)) for x in xs]
                    gains = acq.score_ei(
                        preds, stds, float(body["objective"]["target_min"]))
                idx = acq.select_diverse(gains, xs, k, min_distance)
        except acq.ConfigurationError as exc:
            return self._fail(batch_id, task, str(exc), retryable=True)
        except (ValueError, KeyError, TypeError) as exc:
            return self._fail(batch_id, task, str(exc), retryable=False)

        candidates = []
        event_rows = []
        for i in idx:
            c = pool[i]
            candidates.append({
                "candidate_id": c["candidate_id"],
                "formula": c["formula"],
                "expected_gain": round(float(gains[i]), 6),
                "ood_level": self.ood.level(xs[i]),
                # intervals：不返——未校准模型不得返回 interval 结构（红线）
            })
            event_rows.append({"candidate_id": c["candidate_id"],
                               "x": xs[i],
                               "expected_gain": round(float(gains[i]), 6)})
        result = {"batch_id": batch_id, "strategy": strategy,
                  "candidates": candidates,
                  "provenance": {"model_version": self.bundle.model_version,
                                 "feature_set_version":
                                     self.bundle.feature_set_version,
                                 "dataset_snapshot_id":
                                     self.bundle.dataset_snapshot_id,
                                 "served_at": _now(),
                                 "registry_id": self.bundle.registry_id}}
        if not candidates:
            return self._fail(batch_id, task,
                              "候选池去冗余后为空（min_distance 过大或池过小）",
                              retryable=False)
        self._batches[batch_id]["result"] = result
        # R3.13 批次落表：先持久化后广播（outbox 精神）。落表失败 = 批次
        # 失败（retryable）——契约批次标识不入库的批次不允许对外发布，
        # 否则 experiment-svc 无法按 code 解析采纳（批次语义悬空）。
        if self.batch_writer is not None:
            try:
                self.batch_writer({
                    "batch_code": batch_id,
                    "candidates": candidates,
                    "scores": {c["candidate_id"]: c["expected_gain"]
                               for c in candidates},
                    "model_version": self.bundle.model_version,
                    "pool_ref": body["candidate_pool_ref"],
                    # 契约 provenance 口径（SNP code）；writer 内解析行 uuid FK
                    "dataset_snapshot_id": self.bundle.dataset_snapshot_id,
                })
            except Exception as exc:              # noqa: BLE001
                return self._fail(batch_id, task,
                                  f"推荐批次落表失败：{exc}", retryable=True)
        task.update(status="succeeded", finished_at=_now(), progress=1.0,
                    result_ref=f"recommendation:{batch_id}")
        # 发布 RecommendationIssued（payload 用特征向量口径，运行时契约门禁）
        self.emit("RecommendationIssued", {
            "recommendation_batch_id": batch_id,
            "candidates": event_rows,
            "strategy": strategy,
            "model_version": self.bundle.model_version,
        })
        return 202, task

    def _fail(self, batch_id: str, task: dict, reason: str,
              *, retryable: bool) -> tuple[int, dict]:
        task.update(status="failed", finished_at=_now(), progress=1.0,
                    failure={"reason": reason, "retryable": retryable})
        self._batches.setdefault(
            batch_id, {"task": task, "result": None})
        return 202, task

    # ---- 操作二：GET /recommendations/{batch_id} ---------------------

    def get_recommendations(self, batch_id: str) -> tuple[int, dict]:
        rec = self._batches.get(batch_id)
        if rec is None or rec["result"] is None:
            return 404, {"title": "Not Found",
                         "detail": f"推荐批次 {batch_id} 不存在或任务未成功"}
        return 200, rec["result"]

    # ---- 幂等（进程内替身；跨实例共享待接） ---------------------------

    def idempotent(self, tenant: str, key: str, body: dict,
                   produce: Callable[[], tuple[int, dict]]
                   ) -> tuple[int, dict, bool]:
        fp = hashlib.sha256(json.dumps(
            body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        slot = (tenant, "POST", "/recommend", key)
        self._idem = getattr(self, "_idem", {})
        hit = self._idem.get(slot)
        if hit is not None:
            prev_fp, prev = hit
            if prev_fp != fp:
                raise IdempotencyConflict("幂等键冲突：同键不同请求体")
            return prev[0], prev[1], True
        status, resp = produce()
        self._idem[slot] = (fp, (status, resp))
        return status, resp, False


# ---------------------------------------------------------------------------
# 事件总线适配（R3.9）：emit -> domain_event（§16.4 信封 + 审计哈希链）
# ---------------------------------------------------------------------------

def pg_event_sink(store, *, consumers: tuple = ()) \
        -> Callable[[str, dict], None]:
    """把 ``(event_type, payload)`` 事件汇接到共享事件存储。

    * 写入走 ``PostgresStore.emit``——``build_envelope`` 内含 publisher 归属
      检查 + ``validate_payload`` 运行时门禁 + 审计哈希链串行化，双门禁不因
      换通道而弱化；
    * ``aggregate_id`` = 推荐批次 id（同一批次重放由 emit 的 ``DuplicateEventError``
      幂等兜底，至少一次投递重放安全）；
    * ``consumers``：写库成功后的同事务消费者（进程内同步投递）。事件总线
      真正的解耦投递（outbox 轮询）待接；当前惯例沿 experiment——事件落库
      后同步喂血缘 ``LineageWriter.consume``，推荐批次自动成边。
    """
    def sink(event_type: str, payload: dict) -> None:
        store.emit("active-learning-svc", event_type, payload,
                   aggregate_id=payload.get("recommendation_batch_id"))
        envelope = {"type": event_type, "data": payload}
        for consume in consumers:
            consume(envelope)
    return sink


# ---------------------------------------------------------------------------
# HTTP 层（R3.9）：两操作薄映射，沿 datahub/experiment 的 problem() 惯例
# ---------------------------------------------------------------------------

TENANT_RE = re.compile(r"^T-[0-9]{4}$")
IDEMPOTENCY_MIN, IDEMPOTENCY_MAX = 16, 128


def problem(status: int, title: str, detail: str, instance: str,
            kind: str = "validation", **extra) -> dict:
    body: dict = {"type": f"https://adheform.ai/errors/{kind}",
                  "title": title, "status": status, "detail": detail,
                  "instance": instance}
    body.update(extra)
    return body


class Handler(BaseHTTPRequestHandler):
    service: ActiveLearningService = None     # 由 make_server 注入
    server_version = "adheform-active-learning/0.1"

    def log_message(self, fmt, *args):        # noqa: A003  静默默认访问日志
        pass

    def _send(self, status: int, body, *, problem_json: bool = False,
              replay: bool = False):
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type",
                         "application/problem+json" if problem_json
                         else "application/json")
        self.send_header("Content-Length", str(len(payload)))
        if replay:
            # 幂等重放标记走响应头（PredictResponse 口径：additionalProperties
            # =false 的响应体不能塞额外字段）
            self.send_header("Idempotency-Replay", "true")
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
        if self.path != "/recommend":
            self._fail(404, "Not Found", "未知路径", kind="not-found")
            return
        body = self._read_json()
        if body is None:
            self._fail(400, "Malformed JSON", "请求体不是合法 JSON")
            return
        try:
            status, resp, replay = self.service.idempotent(
                tenant, key, body,
                lambda: self.service.recommend(body))
        except IdempotencyConflict as exc:
            self._fail(409, "Idempotency Conflict", str(exc),
                       kind="idempotency-conflict")
            return
        except acq.ConfigurationError as exc:
            self._fail(400, "Configuration Error", str(exc),
                       kind="configuration")
            return
        except (ValueError, TypeError, KeyError) as exc:
            self._fail(400, "Validation Error", str(exc))
            return
        except ContractViolation as exc:
            self._fail(500, "Contract Violation", str(exc), kind="internal")
            return
        except Exception as exc:               # noqa: BLE001  不吞错
            self._fail(500, "Internal Error", f"{type(exc).__name__}: {exc}",
                       kind="internal")
            return
        self._send(status, resp, replay=replay)

    def do_GET(self):                         # noqa: N802
        tenant = self._tenant()
        if tenant is None:
            return
        if self.path == "/healthz":
            self._send(200, {"status": "ok", "tenant": tenant})
            return
        m = re.fullmatch(r"/recommendations/([^/]+)", self.path)
        if not m:
            self._fail(404, "Not Found", "未知路径", kind="not-found")
            return
        try:
            status, resp = self.service.get_recommendations(m.group(1))
        except Exception as exc:               # noqa: BLE001
            self._fail(500, "Internal Error", f"{type(exc).__name__}: {exc}",
                       kind="internal")
            return
        self._send(status, resp, problem_json=(status >= 400))


def make_server(service: ActiveLearningService, *, host: str = "127.0.0.1",
                port: int = 8082) -> ThreadingHTTPServer:
    """构造服务；``service`` 已完成端口装配（bundle/surrogate/pool_reader/emit）。"""

    class BoundHandler(Handler):
        pass

    BoundHandler.service = service
    return ThreadingHTTPServer((host, port), BoundHandler)


def assemble_service(store, model_version: str, metric: str, *,
                     event_consumers: tuple = (),
                     project_id: str | None = None) -> ActiveLearningService:
    """从真库装配 active-learning-svc（R3.10 接真；main 与单测共用）。

    * ``bundle`` —— model_registry 行真实构造（version / feature_set_version /
      dataset_snapshot_id / registry_id = 行 id），provenance 三元组如实；
    * ``surrogate`` —— RegistrySurrogate（model_artifact 工件加载 + checksum
      复算 + stage 守卫），``predict`` / ``predict_std`` / ``X_fit`` 端口齐备；
    * ``pool_reader`` —— DbPoolReader（``doe:{code}`` → doe_design 候选池）；
    * ``emit`` —— pg_event_sink（domain_event 落库 + consumers 同事务消费，
      main 接血缘成边）。

    装配失败（模型不存在 / stage 守卫 / 工件损坏 / 指标缺失）抛
    ``ConfigurationError``——拒绝启动，不带病运行。
    """
    from .surrogate import DbPoolReader, RegistrySurrogate

    surrogate = RegistrySurrogate(store, model_version, metric)
    row = surrogate.registry_row
    bundle = ModelBundle(
        model_version=model_version,
        feature_set_version=_feature_set_version_of(store,
                                                    row["feature_set_id"]),
        # 契约 provenance 口径：dataset_snapshot_id 走 SNP pattern code；
        # 注册行存的是 uuid 外键（R3.13 口径分流），此处反查。
        dataset_snapshot_id=_snapshot_code_of(store,
                                              row["dataset_snapshot_id"]),
        registry_id=row["id"],
        metrics={})
    return ActiveLearningService(
        bundle, surrogate=surrogate,
        pool_reader=DbPoolReader(store),
        emit=pg_event_sink(store, consumers=event_consumers),
        batch_writer=(pg_batch_writer(store, project_id=project_id)
                      if project_id else None),
        metrics_allowed=frozenset({metric}))


def _feature_set_version_of(store, feature_set_id: str) -> str:
    """feature_set_id → FS-vX.Y（feature_set 表版本列）。

    model_registry 存的是 uuid 外键，契约 provenance 要 FS-vX.Y 字符串；
    缺失即 ConfigurationError（不猜版本——provenance 红线不容猜测）。
    """
    from .surrogate import ConfigurationError
    rows = store.where("feature_set", id=feature_set_id)
    if not rows:
        raise ConfigurationError(
            f"feature_set/{feature_set_id} 不存在——provenance 缺"
            " feature_set_version，拒绝装配")
    return rows[0]["version"]


def _snapshot_code_of(store, snapshot_id: str) -> str:
    """dataset_snapshot uuid 外键 → SNP pattern code（契约 provenance 口径）。

    注册行存 uuid 外键（R3.13 口径分流：行 FK 用 uuid、契约字段用 code），
    provenance 红线不容猜测——快照行缺失即 ConfigurationError。
    """
    from .surrogate import ConfigurationError
    rows = store.where("dataset_snapshot", id=snapshot_id)
    if not rows:
        raise ConfigurationError(
            f"dataset_snapshot/{snapshot_id} 不存在——provenance 缺"
            " dataset_snapshot_id（SNP 口径），拒绝装配")
    return rows[0]["code"]


def pg_batch_writer(store, *, project_id: str,
                    constraint_set_version: str = "rules:default") \
        -> Callable[[dict], dict]:
    """推荐批次落表装配器（R3.13）：recommendation 行写入 001 + 006。

    * ``batch_code`` = 契约批次标识（RB-YYYYMMDD-xxxxxxxx，006 补列，
      UNIQUE (tenant_id, batch_code)——experiment-svc 按 code 解析采纳）；
    * ``batch_id`` = 候选池 doe_design 行 uuid（001 FK → doe_design；
      pool_ref ``doe:{code}`` 解析）；
    * ``input_snapshot_id`` = dataset_snapshot uuid 外键（001 FK 口径；
      契约 provenance 仍走 SNP code——口径分流见 _snapshot_code_of）；
    * ``candidates_json`` / ``scores_json`` = 契约候选 + expected_gain 映射；
    * state 默认 'proposed'，采纳回写归 experiment-svc（decided_by/decided_at）。
    """
    def write(rec: dict) -> dict:
        pool_ref = rec.get("pool_ref") or ""
        batch_uuid = None
        if pool_ref.startswith("doe:"):
            rows = store.where("doe_design",
                               code=pool_ref.split(":", 1)[1])
            batch_uuid = rows[0]["id"] if rows else None
        snap_rows = store.where("dataset_snapshot",
                                code=rec["dataset_snapshot_id"])
        if not snap_rows:
            raise ValueError(
                f"dataset_snapshot code={rec['dataset_snapshot_id']!r} "
                "不存在——批次 input_snapshot_id 无法落 uuid 外键")
        return store.insert("recommendation", {
            "project_id": project_id,
            "batch_id": batch_uuid,
            "batch_code": rec["batch_code"],
            "candidates_json": rec["candidates"],
            "scores_json": rec["scores"],
            "model_version": rec["model_version"],
            "constraint_set_version": constraint_set_version,
            "input_snapshot_id": snap_rows[0]["id"],
        })
    return write


def main() -> int:                            # pragma: no cover - 手工入口
    import argparse
    import os
    from datahub.lineage import LineageWriter
    from datahub.pg_store import PostgresStore

    parser = argparse.ArgumentParser(description="active-learning-svc")
    parser.add_argument("--dsn", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--tenant", default="T-0001")
    parser.add_argument("--project", default="P-0001",
                        help="批次落表归属项目 code（recommendation.project_id）")
    parser.add_argument("--model-version", required=True,
                        help="M-vX.Y.Z：model_registry 中可上服务的版本")
    parser.add_argument("--metric", required=True,
                        help="装配指标（surrogate 单指标绑定）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8082)
    args = parser.parse_args()
    if not args.dsn:
        print("需要 --dsn 或 DATABASE_URL（事件总线：domain_event 落库）",
              flush=True)
        return 2
    store = PostgresStore.connect(args.dsn, tenant_code=args.tenant)
    # 事件总线接线：emit -> domain_event（契约门禁在 emit 内）-> 血缘成边；
    # 批次落表接线：recommendation 行（001 + 006 batch_code，R3.13）
    svc = assemble_service(
        store, args.model_version, args.metric,
        event_consumers=(LineageWriter(store).consume,),
        project_id=store.resolve_master("project", args.project))
    srv = make_server(svc, host=args.host, port=args.port)
    print(f"active-learning-svc listening on {args.host}:{args.port} "
          f"(model={args.model_version}, metric={args.metric})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":                    # pragma: no cover
    raise SystemExit(main())
