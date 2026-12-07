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
  替身：进程内收集，事件总线/落库待接。

**intervals 立场（红线推导）**：interval schema 明文「未校准模型不得返回本
结构」。surrogate 端口无 conformal 校准 → 候选一律不返 intervals（schema
可选），待接 prediction-svc 校准输出后再返——宁缺毋假。
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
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
                 beta: float = acq.BETA_UCB):
        self.bundle = bundle
        self.surrogate = surrogate
        self.pool_reader = pool_reader
        self.ood = ood or EnvelopeOOD()          # 空包络 → 全 severe 披露
        self.beta = beta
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
        import hashlib
        import json as _json
        fp = hashlib.sha256(_json.dumps(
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
