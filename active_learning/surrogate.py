# -*- coding: utf-8 -*-
"""surrogate / pool_reader 接真实现（R3.10）。

**TreeEnsemble**：bootstrap 浅树集成，算法语义与回放代理
``tests/replay/surrogate.BaggedEnsemble`` 一致（同 seed 同输入逐位一致，
由等价测试钉住）。**不 import tests/**——回放是世界模型，本模块是生产
实现；LightGBM 适配器按「predict / predict_std / X_fit 三方法接口不变」
的约定替换（§17.2 口径）。

**工件（artifact）**：``save_artifact`` / ``load_artifact`` 落
``model_artifact`` 表（migration 005，append-only）。payload 为规范化
JSON，checksum = 规范化 JSON 的 sha256；加载侧必须复算比对（防静默
损坏）。``model_registry.artifact_ref`` 以 ``db://model_artifact/<model_version>``
指向本表；MinIO 接通后 ``ArtifactRef`` 解析层替换为对象存储客户端，
接口不变。

**RegistrySurrogate**：从 model_registry（真 DDL 口径：version / stage /
artifact_ref / metrics_json）+ model_artifact 加载单指标 surrogate。
stage 守卫：registered/shadow/canary/production 可载，deprecated 拒绝。

**DbPoolReader**：候选池纪律（§17.2 陷阱三）的读取端接真——
``candidate_pool_ref`` = ``doe:{code}`` → ``doe_design.params_json["candidates"]``
（约束库在 T0 重建后落表）。约束库写入端（T0 重建落表）属上游接真，
本切片只接读取端并校验形状。
"""
from __future__ import annotations

import hashlib
import json
import math
import random

from datahub.mapping import MappingError
from datahub.pg_store import StoreError

ARTIFACT_FORMAT = "bagged-ensemble-json/1"
ARTIFACT_REF_PREFIX = "db://model_artifact/"
LOADABLE_STAGES = ("registered", "shadow", "canary", "production")


class ArtifactError(Exception):
    """工件缺失 / 损坏 / 协议不符——宁可拒载不可错载。"""


class ConfigurationError(ValueError):
    """装配错误（stage 守卫、协议不符）——拒绝构造，不带病运行。"""


def _canonical_hash(payload: dict) -> str:
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# TreeEnsemble：与回放 BaggedEnsemble 同语义的树集成（可序列化）
# ---------------------------------------------------------------------------

def _sse(y):
    n = len(y)
    m = sum(y) / n
    return sum((v - m) ** 2 for v in y), m


def _build_tree(X, y, feat_idx, k, depth, *, max_depth, min_samples_leaf,
                rng):
    sse, mean = _sse(y)
    n = len(y)
    if depth >= max_depth or n < 2 * min_samples_leaf or sse < 1e-12:
        return {"leaf": True, "value": mean, "n": n}
    feats = rng.sample(list(feat_idx), k)
    best = None
    for f in feats:
        values = sorted({row[f] for row in X})
        if len(values) < 2:
            continue
        for i in range(len(values) - 1):
            thr = (values[i] + values[i + 1]) / 2.0
            left = [yv for xv, yv in zip(X, y) if xv[f] <= thr]
            right = [yv for xv, yv in zip(X, y) if xv[f] > thr]
            if len(left) < min_samples_leaf or len(right) < min_samples_leaf:
                continue
            sl, _ = _sse(left)
            sr, _ = _sse(right)
            gain = sse - sl - sr
            if best is None or gain > best[0]:
                best = (gain, f, thr)
    if best is None or best[0] <= 0:
        return {"leaf": True, "value": mean, "n": n}
    _, f, thr = best
    Xl, yl, Xr, yr = [], [], [], []
    for xv, yv in zip(X, y):
        (Xl if xv[f] <= thr else Xr).append(xv)
        (yl if xv[f] <= thr else yr).append(yv)
    return {"leaf": False, "feat": f, "thr": thr,
            "left": _build_tree(Xl, yl, feat_idx, k, depth + 1,
                                max_depth=max_depth,
                                min_samples_leaf=min_samples_leaf, rng=rng),
            "right": _build_tree(Xr, yr, feat_idx, k, depth + 1,
                                 max_depth=max_depth,
                                 min_samples_leaf=min_samples_leaf, rng=rng)}


def _tree_predict(node, x):
    while not node["leaf"]:
        node = node["left"] if x[node["feat"]] <= node["thr"] else node["right"]
    return node["value"]


class TreeEnsemble:
    """单指标树集成 surrogate：predict / predict_std / X_fit。"""

    def __init__(self, n_trees: int = 40, max_depth: int = 4,
                 min_samples_leaf: int = 5, seed: int = 0):
        self.n_trees = n_trees
        self.max_depth = max_depth
        self.min_samples_leaf = min_samples_leaf
        self.seed = seed
        self.trees: list[dict] = []
        self.X_fit: list[list[float]] = []

    # ---- 训练（实现与回放 _Tree._build 逐行同语义） -------------------

    def fit(self, X: list[list[float]], y: list[float]) -> "TreeEnsemble":
        self.trees = []
        self.X_fit = [list(x) for x in X]
        if not X or len(X) != len(y):
            return self
        for t in range(self.n_trees):
            rng = random.Random(self.seed * 1000 + t)
            bag = [rng.randrange(len(X)) for _ in range(len(X))]
            tree = _build_tree([X[i] for i in bag], [y[i] for i in bag],
                               list(range(len(X[0]))),
                               max(1, int(len(X[0]) * 0.8)), 0,
                               max_depth=self.max_depth,
                               min_samples_leaf=self.min_samples_leaf,
                               rng=rng)
            self.trees.append(tree)
        return self

    def predict(self, x: list[float]) -> float:
        if not self.trees:
            return 0.0
        vals = [_tree_predict(t, x) for t in self.trees]
        return sum(vals) / len(vals)

    def predict_std(self, x: list[float]) -> float:
        if not self.trees:
            return 0.0
        vals = [_tree_predict(t, x) for t in self.trees]
        n = len(vals)
        m = sum(vals) / n
        return math.sqrt(sum((v - m) ** 2 for v in vals) / n)

    # ---- 工件往返 ------------------------------------------------------

    def to_artifact(self) -> dict:
        return {"format": ARTIFACT_FORMAT, "seed": self.seed,
                "n_trees": self.n_trees, "max_depth": self.max_depth,
                "min_samples_leaf": self.min_samples_leaf,
                "feature_dim": len(self.X_fit[0]) if self.X_fit else 0,
                "x_fit": self.X_fit, "trees": self.trees}

    @classmethod
    def from_artifact(cls, payload: dict) -> "TreeEnsemble":
        if not isinstance(payload, dict) \
                or payload.get("format") != ARTIFACT_FORMAT:
            raise ArtifactError(
                f"工件 format {payload.get('format') if isinstance(payload, dict) else type(payload).__name__!r}"
                f" ≠ {ARTIFACT_FORMAT!r}")
        missing = {"n_trees", "max_depth", "min_samples_leaf", "seed",
                   "trees"} - set(payload)
        if missing:
            raise ArtifactError(f"工件缺字段：{sorted(missing)}")
        ens = cls(n_trees=payload["n_trees"], max_depth=payload["max_depth"],
                  min_samples_leaf=payload["min_samples_leaf"],
                  seed=payload["seed"])
        ens.X_fit = [list(x) for x in payload.get("x_fit") or []]
        ens.trees = payload["trees"]
        if not ens.trees:
            raise ArtifactError("工件无树（未训练的模型不可上服务）")
        return ens


# ---------------------------------------------------------------------------
# 工件落表 / 加载（model_artifact，migration 005）
# ---------------------------------------------------------------------------

def save_artifact(store, model_version: str, payload: dict) -> dict:
    """工件落 model_artifact（append-only）；同版本重发即拒绝。"""
    payload = dict(payload)
    payload.setdefault("format", ARTIFACT_FORMAT)
    if payload["format"] != ARTIFACT_FORMAT:
        raise ArtifactError(f"format {payload['format']!r} 不受支持")
    existing = store.where("model_artifact", model_version=model_version)
    if existing:
        raise StoreError(
            f"model_artifact/{model_version} 已存在（工件版本不可变）")
    checksum = _canonical_hash(payload)
    return store.insert("model_artifact", {
        "model_version": model_version,
        "format": ARTIFACT_FORMAT,
        "payload": payload,
        "checksum": checksum,
    })


def load_artifact(store, model_version: str) -> tuple[dict, str]:
    """读工件并复算 checksum；不匹配即 ArtifactError（防静默损坏）。"""
    rows = store.where("model_artifact", model_version=model_version)
    if not rows:
        raise ArtifactError(f"model_artifact/{model_version} 不存在")
    row = rows[0]
    if row["format"] != ARTIFACT_FORMAT:
        raise ArtifactError(f"format {row['format']!r} 不受支持")
    if _canonical_hash(row["payload"]) != row["checksum"]:
        raise ArtifactError(
            f"model_artifact/{model_version} checksum 不匹配（静默损坏？）")
    return row["payload"], row["checksum"]


# ---------------------------------------------------------------------------
# RegistrySurrogate：surrogate 端口的接真实现
# ---------------------------------------------------------------------------

class RegistrySurrogate:
    """从 model_registry + model_artifact 加载的单指标 surrogate。

    满足 active-learning 端口（predict / predict_std / X_fit），
    ``X_fit`` 供 active_ucb 的 novelty 探索项使用。
    """

    def __init__(self, store, model_version: str, metric: str):
        self.metric = metric
        rows = store.where("model_registry", version=model_version)
        if not rows:
            raise ConfigurationError(
                f"model_registry/{model_version} 不存在")
        row = rows[0]
        if row["stage"] not in LOADABLE_STAGES:
            raise ConfigurationError(
                f"{model_version} stage={row['stage']!r} 不可上服务"
                f"（可载：{LOADABLE_STAGES}）")
        ref = row["artifact_ref"]
        if not ref.startswith(ARTIFACT_REF_PREFIX):
            raise ConfigurationError(
                f"artifact_ref {ref!r} 非 {ARTIFACT_REF_PREFIX}*"
                "（MinIO 客户端待接）")
        payload, _ = load_artifact(store, model_version)
        per_metric = payload.get("metrics") or {}
        if metric not in per_metric:
            raise ConfigurationError(
                f"工件不含指标 {metric!r}（可用：{sorted(per_metric)}）")
        self.ensemble = TreeEnsemble.from_artifact(per_metric[metric])
        self.registry_row = row

    # 端口三方法
    def predict(self, x: list[float]) -> float:
        return self.ensemble.predict(x)

    def predict_std(self, x: list[float]) -> float:
        return self.ensemble.predict_std(x)

    @property
    def X_fit(self) -> list[list[float]]:
        return self.ensemble.X_fit


# ---------------------------------------------------------------------------
# DbPoolReader：pool_reader 端口的接真实现
# ---------------------------------------------------------------------------

def _parse_doe_ref(ref: str) -> str:
    if not ref.startswith("doe:"):
        raise ValueError(
            f"candidate_pool_ref {ref!r} 仅支持 doe:<code>（约束库 T0 落表"
            "口径；其它引用协议待接）")
    code = ref[4:]
    if not code:
        raise ValueError("candidate_pool_ref 缺 doe_design code")
    return code


class DbPoolReader:
    """``doe:{code}`` → doe_design.params_json["candidates"]。

    候选池由约束库在 T0 重建后落 ``doe_design.params_json``（§17.2 陷阱三：
    服务只消费不从结果反推）。行不存在或池为空/形状非法一律拒绝。
    """

    def __init__(self, store):
        self.store = store

    @staticmethod
    def _validate(candidates) -> list[dict]:
        if not isinstance(candidates, list) or not candidates:
            raise ValueError("候选池为空（doe_design.params_json.candidates）")
        for c in candidates:
            if not isinstance(c, dict) or \
                    not {"candidate_id", "x", "formula"} <= set(c):
                raise ValueError(
                    "候选必须含 candidate_id / x / formula"
                    "（doe_design.params_json.candidates 形状非法）")
        return candidates

    def __call__(self, ref: str) -> list[dict]:
        code = _parse_doe_ref(ref)
        rows = self.store.where("doe_design", code=code)
        if not rows:
            raise LookupError(f"doe_design/{code} 不存在")
        candidates = (rows[0].get("params_json") or {}).get("candidates")
        return self._validate(candidates)
