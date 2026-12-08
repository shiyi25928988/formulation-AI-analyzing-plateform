# -*- coding: utf-8 -*-
"""约束库 T0 重建的**写入端**：候选池落 ``doe_design.params_json``。

读侧已由 ``active_learning.surrogate.DbPoolReader`` 接真（``doe:{code}``），
但此前只有 demo 装配器直接 ``store.insert`` 代写——没有生产写入端口，也没有
「候选池由约束库在 T0 重建、不从结果反推」的落表纪律（架构 §17.2 陷阱三）。
本模块补齐三件事：

  * ``x_to_formula`` —— FS-v1.0 原始八维 → 契约 FormulaSpec 的**生产反变换**
    （与 ``prediction.featurize.formula_to_x`` 严格互逆；post_cure 只接受
    0/150 二值）。此前该映射只活在 demo 装配器里，写入端不能依赖 web/。
  * ``generate_candidates`` —— 按约束边界 + 落表的 blocking 规则集确定性
    重建候选池（LHS 分层 + 规则过滤；无第三方依赖）。候选 id 是稳定 uuid5，
    不来自实验结果；规则过滤只用结构化谓词，不 eval。
  * ``ConstraintPoolWriter`` —— 生产写入端口：形状/公式互逆/无标签字段校验、
    内容寻址 pool_version、按 code 幂等（同内容重放返回原行，异内容冲突）、
    写前过 ``mapping.build_insert`` 的 pg 列口径校验。与读侧同字段
    ``candidate_id / x / formula``，可直接被 DbPoolReader 消费。

立场：重建生成器只认**约束边界 + 规则**，不接触 measured / test_result /
成功样本；结果回流修正约束库属后续闭环，不能反向污染 T0 候选池。
"""
from __future__ import annotations

import hashlib
import json
import random
import uuid
from dataclasses import dataclass
from typing import Any

from ingest.rules import PREDICATES, RuleSet
from prediction.featurize import POST_CURE_TEMP_C, RAW_DIM, formula_to_x

#: 对配方向量可执行的 blocking 谓词（其余规则依赖测量/主数据上下文，
#: 在候选池构建阶段不适用——显式跳过而不是静默套用）。
VECTOR_PREDICATES = frozenset({
    "vector_shape", "no_null", "non_negative",
    "positive_field", "min_field", "range_field",
})

#: 候选行只允许这三个字段——measured / value / label 一旦混入即视为
#: 「从结果反推候选池」（§17.2 陷阱三），写入端直接拒绝。
CANDIDATE_KEYS = frozenset({"candidate_id", "x", "formula"})


class PoolValidationError(ValueError):
    """候选池形状 / 公式互逆 / 约束边界非法——拒绝落表。"""


class PoolConflict(ValueError):
    """同 code 已落过不同内容的池——T0 不可变，拒绝覆盖。"""


# ---------------------------------------------------------------------------
# FormulaSpec 反变换（生产口径，demo 与生成侧共用）
# ---------------------------------------------------------------------------

def x_to_formula(x: list[float], *, material_ids: dict[str, str]) -> dict:
    """FS-v1.0 八维 → 契约 FormulaSpec（``formula_to_x`` 的严格逆）。

    ``material_ids`` 必须显式给出四类角色的主数据 code——写入端不猜物料身份
    （与 ``assemble_service`` 不猜 provenance 同一立场）。不做四舍五入：
    FormulaSpec 的 phr / 分钟允许浮点，round-trip 必须逐位一致。
    """
    roles = ("resin", "curing_agent", "filler", "dispersant")
    missing = [r for r in roles if not material_ids.get(r)]
    if missing:
        raise PoolValidationError(f"x_to_formula 缺物料主数据角色 {missing}")
    if not isinstance(x, (list, tuple)) or len(x) != RAW_DIM:
        raise PoolValidationError(f"x 须为 {RAW_DIM} 维向量，实际 {type(x).__name__}/{len(x) if isinstance(x, (list, tuple)) else '-'}")
    vals: list[float] = []
    for v in x:
        if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
            raise PoolValidationError(f"x 含非法元素 {v!r}")
        vals.append(float(v))
    # FS-v1.0：post_cure 是布尔契约 / 二值特征（0 或 150），不接受中间温度
    if vals[6] not in (0.0, POST_CURE_TEMP_C):
        raise PoolValidationError(
            f"post_cure 维须为 0/{POST_CURE_TEMP_C:g}（FS-v1.0 二值），实际 {vals[6]}")
    return {
        "components": [
            {"material_id": material_ids["resin"], "role": "resin",
             "phr": vals[0] * 100.0},
            {"material_id": material_ids["curing_agent"], "role": "curing_agent",
             "phr": vals[1]},
            {"material_id": material_ids["filler"], "role": "filler",
             "phr": vals[2]},
            {"material_id": material_ids["dispersant"], "role": "dispersant",
             "phr": vals[3]},
        ],
        "process": {
            "cure_temp_c": vals[4],
            "cure_time_min": vals[5] * 60.0,
            "post_cure": vals[6] == POST_CURE_TEMP_C,
            "ambient_rh_pct": vals[7],
        },
    }


def _roundtrip_ok(x: list[float], formula: dict) -> bool:
    try:
        back = formula_to_x(formula)
    except Exception:                       # 契约公式非法 → 不可能互逆
        return False
    return len(back) == len(x) and all(
        abs(float(a) - float(b)) < 1e-9 for a, b in zip(x, back))


# ---------------------------------------------------------------------------
# T0 重建生成器：约束边界 + blocking 规则 → 候选池
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GenerationSpec:
    """重建输入：只含约束口径，不含任何实验/测量结果。"""

    code: str
    bounds: tuple[tuple[float, float], ...]   # 八维，与 FS-v1.0 顺序一致
    n: int
    seed: int
    material_ids: dict[str, str]
    constraint_set_version: str

    def __post_init__(self) -> None:
        if not self.code:
            raise PoolValidationError("重建 code 不可为空")
        if len(self.bounds) != RAW_DIM:
            raise PoolValidationError(f"bounds 须为 {RAW_DIM} 维")
        if self.n < 1:
            raise PoolValidationError("n 须 ≥ 1")
        for i, (lo, hi) in enumerate(self.bounds):
            if lo > hi:
                raise PoolValidationError(f"bounds[{i}] 下界大于上界")


@dataclass(frozen=True)
class GenerationResult:
    candidates: tuple[dict, ...]
    rejected: dict[str, int]                  # rule_id → 命中次数（留痕）
    constraint_set_version: str


def generate_candidates(spec: GenerationSpec,
                        rule_set: RuleSet | None = None) -> GenerationResult:
    """从约束边界确定性重建候选池（T0 时刻不可变）。

    LHS 分层：每维在 [lo, hi] 内取 n 个中点并按 seed 洗牌；post_cure 维
    固定 0/150 交替（FS-v1.0 二值）。随后套用规则集中可执行的 blocking
    向量谓词（如 R-05 温度下限），命中即剔除并计数。候选 id 用 uuid5
    （namespace + code + 规则版本 + 序号），同一 T0 重建逐位可复现。
    """
    from ingest.rules import DEFAULT_RULE_SET
    rules = (rule_set or DEFAULT_RULE_SET).for_scope()
    applicable = [r for r in rules
                  if r.level == "blocking" and r.expression in VECTOR_PREDICATES]
    rng = random.Random(spec.seed)
    levels: list[list[float]] = []
    for d, (lo, hi) in enumerate(spec.bounds):
        if d == 6:
            column = [POST_CURE_TEMP_C if i % 2 else 0.0 for i in range(spec.n)]
        else:
            column = [lo + (hi - lo) * (i + 0.5) / spec.n
                      for i in range(spec.n)]
        rng.shuffle(column)
        levels.append(column)

    ns = uuid.uuid5(uuid.NAMESPACE_URL, "formulation-ai/t0-constraint-pool")
    out: list[dict] = []
    rejected: dict[str, int] = {}
    for i in range(spec.n):
        x = [round(levels[d][i], 6) for d in range(RAW_DIM)]
        hit = [r.rule_id for r in applicable
               if PREDICATES[r.expression]({"x": x}, r.params, {})[0]]
        if hit:
            for rid in hit:
                rejected[rid] = rejected.get(rid, 0) + 1
            continue
        cid = str(uuid.uuid5(ns, f"{spec.code}:{spec.constraint_set_version}:{i}"))
        out.append({"candidate_id": cid, "x": x,
                    "formula": x_to_formula(x, material_ids=spec.material_ids)})
    if not out:
        raise PoolValidationError("约束过滤后候选池为空——拒绝落表")
    return GenerationResult(tuple(out), rejected, spec.constraint_set_version)


# ---------------------------------------------------------------------------
# 写入端口：校验 + 版本 + 幂等 + pg 列口径
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PoolSpec:
    """一次 T0 候选池落表的完整输入。"""

    code: str
    candidates: tuple[dict, ...] | list[dict]
    constraint_set_version: str
    method: str = "constraint-rebuild-t0"
    source_ref: str = "constraint-library:t0"


def build_params(spec: PoolSpec) -> dict:
    """规范化候选池并计算内容寻址版本；不合法一律拒绝。"""
    if not spec.code or not spec.constraint_set_version:
        raise PoolValidationError("code / constraint_set_version 不可为空")
    normalized: list[dict] = []
    seen: set[str] = set()
    for c in spec.candidates:
        if not isinstance(c, dict) or set(c) != CANDIDATE_KEYS:
            raise PoolValidationError(
                f"候选字段须恰为 {sorted(CANDIDATE_KEYS)}"
                "（测量值/标签不得进入候选池，§17.2 陷阱三）")
        cid = c["candidate_id"]
        if not isinstance(cid, str) or not cid or cid in seen:
            raise PoolValidationError(f"candidate_id 非法或重复：{cid!r}")
        seen.add(cid)
        x = c["x"]
        if not isinstance(x, list) or len(x) != RAW_DIM or \
                any(isinstance(v, bool) or not isinstance(v, (int, float))
                    for v in x):
            raise PoolValidationError(f"候选 {cid} 的 x 须为 {RAW_DIM} 维数值向量")
        if not isinstance(c["formula"], dict) or not _roundtrip_ok(x, c["formula"]):
            raise PoolValidationError(f"候选 {cid} 的 formula 与 x 不互逆")
        normalized.append({"candidate_id": cid, "x": [float(v) for v in x],
                           "formula": c["formula"]})
    if not normalized:
        raise PoolValidationError("候选池为空——拒绝落表")
    normalized.sort(key=lambda c: c["candidate_id"])
    blob = json.dumps({"candidates": normalized,
                       "constraint_set_version": spec.constraint_set_version},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return {
        "candidates": normalized,
        "constraint_set_version": spec.constraint_set_version,
        "pool_version": "POOL-" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12],
        "candidate_count": len(normalized),
        "source_ref": spec.source_ref,
        "method": spec.method,
    }


class ConstraintPoolWriter:
    """把 T0 重建的候选池写入 ``doe_design``（与 DbPoolReader 读侧对齐）。"""

    def __init__(self, store: Any):
        self.store = store

    def rebuild(self, *, project_id: str, spec: PoolSpec) -> dict:
        """按 code 幂等落表；同内容重放返回原行，异内容冲突拒绝覆盖。"""
        params = build_params(spec)
        existing = self.store.where("doe_design", code=spec.code)
        if existing:
            if existing[0].get("params_json") == params:
                return existing[0]
            raise PoolConflict(
                f"doe_design/{spec.code} 已落表且内容不同"
                "（T0 候选池不可变；重建须换 code / 新版本）")
        row = {"project_id": project_id, "code": spec.code,
               "method": spec.method, "params_json": params}
        # 写前过 pg 列口径：demo 内存行与真库写侧同一道门禁。
        from datahub.mapping import build_insert
        build_insert("doe_design", row, tenant_id=self.store.tenant_id)
        return self.store.insert("doe_design", row)


def pool_spec_from_generation(spec: GenerationSpec,
                              result: GenerationResult) -> PoolSpec:
    """生成器结果 → 写入端口输入（两者版本口径单一来源）。"""
    return PoolSpec(code=spec.code, candidates=list(result.candidates),
                    constraint_set_version=spec.constraint_set_version,
                    source_ref="constraint-library:t0",
                    method="constraint-rebuild-t0")
