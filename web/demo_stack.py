# -*- coding: utf-8 -*-
"""B08 演示栈：一个进程内拉起五条真实链路（前端可接）。

**这是演示装配器，不是生产部署**——存储用 ``DemoStore``（SkeletonStore +
uuid 主键 + resolve_master + 信封形状 emit 的内存替身），五个服务层全部是
生产代码原样运行：

    DataHubService        导入（QC 三路处置 + 血缘成边）/ 冻结 / 血缘查询
    ExperimentService     实验创建 + 九态状态机 + 结果回写
    PredictionService     bundle 注入（注册行构造 + conformal 三档 + 包络 OOD）
    ParetoService         predictor 注入（进程内直调 prediction；约束检查）
    ActiveLearningService assemble_service 接真装配（RegistrySurrogate 加载
                          model_artifact 工件 + DbPoolReader 候选池 + 事件汇
                          → 血缘成边）

世界模型：tests/replay 合成材料世界（单一事实来源）。训练侧走 R3.11 口径：
TreeEnsemble（生产 surrogate 实现）→ ``save_artifact`` 落 model_artifact →
注册行真 DDL 列口径 → ``assemble_service`` 从注册表加载——训练落工件到
推理加载同一条工件链路，前端推荐/优化/预测全部消费同一注册版本。

端口规划（一起跑时错开；默认值冲突是历史遗留，demo 显式指定）：

    data-hub        8080
    experiment      8081
    prediction      8082
    optimization    8083（--prediction-url 指向 8082）
    active-learning 8084
    前端（web/serve.py）9090，/api/{svc}/... 反代
"""
from __future__ import annotations

import json
import random
import sys
import os
import uuid

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from skeleton.store import SkeletonStore                      # noqa: E402
from skeleton.pipeline import METRICS, _lap_shear_truth, _quantile  # noqa: E402
from active_learning.surrogate import (                       # noqa: E402
    ARTIFACT_REF_PREFIX, TreeEnsemble, save_artifact,
)
from features.factory import get_approved                     # noqa: E402
from prediction.featurize import formula_to_x                 # noqa: E402
from tests.replay import synthetic as world                   # noqa: E402

TENANT = "T-0001"
PROJECT_CODE = "P-0001"
MODEL_VERSION = "M-v1.0.0"

#: 服务名 → 默认端口（demo 栈显式端口；与 web/serve.py / 前端文档一致）
SERVICE_PORTS = {
    "datahub": 8080,
    "experiment": 8081,
    "prediction": 8082,
    "optimization": 8083,
    "active_learning": 8084,
}


class DemoStore(SkeletonStore):
    """内存替身 + pg 形状的三个补丁（够五服务跑通，不校验列集）：

    * ``insert`` 主键一律 uuid（experiment-svc 契约要求 uuid 外键口径）；
    * ``resolve_master``（experiment/datahub 按 code 解析主数据 id）；
    * ``emit`` 返回信封形状 ``{"type", "data", ...}``——LineageWriter.consume
      只读这两键（真库 domain_event 行同口径）。
    * R3.13 起对登记表强制 pg 写侧校验（``_PG_VALIDATED`` 五表走
      ``mapping.build_insert``：列集 ⊆ DDL、必填齐备、jsonb 归一）——
      「内存行能写、真库写不进」的错位在 demo 即暴露，而非上线时。
    """

    #: 与真库写入口径逐字对齐的表（uuid FK 图谱 + 批次落表，R3.13）
    _PG_VALIDATED = frozenset({
        "dataset_snapshot", "feature_set", "model_registry",
        "model_artifact", "recommendation",
    })

    def insert(self, table: str, row: dict) -> dict:
        if table in self._PG_VALIDATED:
            from datahub.mapping import TABLE_SPECS, build_insert
            build_insert(table, dict(row), tenant_id=self.tenant_id)
            # 对齐 pg DEFAULT：spec.defaults 进落表行（state 默认 proposed 等）
            row = {**TABLE_SPECS[table].defaults, **row}
        row = dict(row)
        if "id" not in row:
            row["id"] = str(uuid.uuid4())
        return super().insert(table, row)

    def resolve_master(self, table: str, code: str) -> str:
        rows = self.where(table, code=code)
        if not rows:
            raise LookupError(f"{table} code={code!r} 不存在")
        return rows[0]["id"]

    def emit(self, source: str, event_type: str, payload: dict,
             event_id: str | None = None,
             aggregate_id: str | None = None) -> dict:
        row = super().emit(source, event_type, payload,
                           event_id=event_id, aggregate_id=aggregate_id)
        return {"type": event_type, "data": payload,
                "event_id": row["id"], "aggregate_id": aggregate_id}


class StaticReader:
    """``source_ref`` 读取替身：返回构造时给定的行（MinIO 待接）。"""

    def __init__(self, rows: list[dict]):
        self.rows = rows

    def read(self, source_ref: str) -> list[dict]:
        return self.rows


def x_to_formula(x: list[float]) -> dict:
    """FS-v1.0 原始八维 → 契约 FormulaSpec（与 featurize.formula_to_x
    严格互逆；post_cure 维按一期口径二值 0/150）。"""
    return {
        "components": [
            {"material_id": "RESIN-DEMO", "role": "resin",
             "phr": round(float(x[0]) * 100.0, 2)},
            {"material_id": "CUR-DEMO", "role": "curing_agent",
             "phr": float(x[1])},
            {"material_id": "FILL-DEMO", "role": "filler",
             "phr": float(x[2])},
            {"material_id": "DISP-DEMO", "role": "dispersant",
             "phr": float(x[3])},
        ],
        "process": {
            "cure_temp_c": float(x[4]),
            "cure_time_min": int(round(float(x[5]) * 60)),
            "post_cure": float(x[6]) >= 75.0,
            "ambient_rh_pct": float(x[7]),
        },
    }


def make_demo_rows(n: int = 40, seed: int = 11) -> list[dict]:
    """合成「脱敏配方 CSV」：实测行 + 三条必然被 QC 阻断的脏行。

    与 skeleton.test_skeleton.make_world_rows 同口径，但 post_cure 维按
    FS-v1.0 二值约定（0/150）生成——保证 FormulaSpec ↔ 原始向量严格
    互逆（预测特征化与训练特征化同一空间，ADR-04）。
    """
    cands = world.generate_candidates(n, seed)
    rng = random.Random(seed + 1)
    rows = []
    for c in cands[: n - 3]:
        x = list(c["x"])
        x[6] = 150.0 if x[6] >= 105.0 else 0.0     # FS-v1.0 二值口径
        measured = {}
        if world.is_feasible(x) and c["raw_available"]:
            measured = {
                "tg_like": round(world.true_value(x) + rng.gauss(0, 2.5), 3),
                "lap_shear_like": round(_lap_shear_truth(x)
                                        + rng.gauss(0, 0.8), 3),
            }
        rows.append({"id": c["id"], "x": x, "measured": measured})
    rows += [
        {"id": "BAD-01", "x": [-1.0, 10, 30, 1, 150, 3, 100, 40],
         "measured": {}},
        {"id": "BAD-02", "x": [1.2, 10, 30, 1, 90, 3, 100, 40],
         "measured": {}},
        {"id": "BAD-03", "x": [1.2, 10, 30, 1, None, 3, 100, 40],
         "measured": {}},
    ]
    return rows


def _train_bundle_models(store: DemoStore, factory, *, seed: int = 11):
    """从注册行世界训练双指标 TreeEnsemble + conformal 三档 + 包络。

    返回 (metrics_dict_for_bundle, registry_metrics_json)。训练特征 =
    factory.transform(原始 x)——与 prediction 服务侧同一变换（ADR-04）。
    """
    rows = [r for r in store.where("formula_version")
            if (r.get("snapshot_json") or {}).get("x") is not None]
    measured_by_cand = {}
    # 训练目标来自导入行世界（measured 只在 harness 侧保留：
    # data-hub 落表口径不带实测值，实测经 experiment-svc 结果回写进入）
    x_by_cand = {r["snapshot_json"]["candidate_id"]: r["snapshot_json"]["x"]
                 for r in rows}
    rng = random.Random(seed + 1)
    for c in world.generate_candidates(40, seed):
        x = list(c["x"])
        x[6] = 150.0 if x[6] >= 105.0 else 0.0
        if world.is_feasible(x) and c["raw_available"] \
                and c["id"] in x_by_cand:
            measured_by_cand[c["id"]] = {
                "tg_like": round(world.true_value(x) + rng.gauss(0, 2.5), 3),
                "lap_shear_like": round(_lap_shear_truth(x)
                                        + rng.gauss(0, 0.8), 3),
            }

    items = [(x_by_cand[cid], m) for cid, m in measured_by_cand.items()
             if cid in x_by_cand]
    items.sort(key=lambda p: p[0][0])            # 确定性排序（可复现）
    k = max(4, len(items) // 4)
    train, holdout = items[:-k], items[-k:]
    X_train = [factory.transform(x) for x, _ in train]
    X_hold = [factory.transform(x) for x, _ in holdout]

    metrics = {}
    rmse = {}
    for code, spec in METRICS.items():
        y_train = [m[code] for _, m in train]
        ens = TreeEnsemble(n_trees=25, seed=seed).fit(X_train, y_train)
        resid = sorted(abs(ens.predict(fx) - m[code])
                       for fx, m in zip(X_hold, (m for _, m in holdout)))
        calib = {lv: _quantile(resid, lv) for lv in (0.5, 0.7, 0.9)}
        std = (sum((r - sum(resid) / len(resid)) ** 2 for r in resid)
               / max(len(resid) - 1, 1)) ** 0.5 if resid else 0.0
        metrics[code] = {"ensemble": ens, "unit": spec["unit"],
                         "calib": calib, "residual_std": round(std, 4)}
        sse = sum((ens.predict(fx) - m[code]) ** 2
                  for fx, m in zip(X_hold, (m for _, m in holdout)))
        rmse[code] = round((sse / max(len(holdout), 1)) ** 0.5, 3)
    return metrics, X_train, rmse


def build_demo_stack(seed: int = 11) -> dict:
    """装配五服务（不启 HTTP；HTTP 由 serve.py / 测试各自启动）。"""
    from datahub.service import DataHubService
    from experiment.service import ExperimentService
    from prediction.ood import EnvelopeOOD
    from prediction.service import MetricModel, ModelBundle, PredictionService
    from optimization.service import ParetoService
    from active_learning.service import assemble_service
    from datahub.lineage import LineageWriter

    store = DemoStore(tenant_id=TENANT, project_id="P-DEMO")
    store.insert("project", {"code": PROJECT_CODE, "name": "demo-project"})
    for code, name, unit in (("tg_like", "Tg 类比", "degC"),
                             ("lap_shear_like", "拉剪类比", "MPa")):
        store.insert("metric_definition", {
            "code": code, "name": name, "unit": unit,
            "direction": "higher_better"})

    # ---- data-hub：真实导入链路（QC 三路处置 + 事件 + 血缘成边） ----------
    rows = make_demo_rows(seed=seed)
    dh = DataHubService(store, reader=StaticReader(rows),
                        project_code=PROJECT_CODE)
    dh.import_formulas({"source_ref": "demo://seed"})

    # ---- 训练侧落工件（R3.11 口径）：TreeEnsemble → model_artifact → 注册 --
    factory = get_approved()
    if not store.where("feature_set", version=factory.version):
        store.insert("feature_set", {
            "version": factory.version,
            "definition_hash": factory.fingerprint(),
            "generator_version": "features.factory"})
    fs_id = store.where("feature_set", version=factory.version)[0]["id"]
    snap = store.insert("dataset_snapshot", {
        "code": f"SNP-20261207-{uuid.uuid4().hex[:8]}",
        "scope_json": {"demo": True},
        "storage_ref": "minio://snapshots/demo.json",
        "row_count": len(store.where("formula_version")),
        "content_hash": "sha256:" + "0" * 64,
        "created_by": "demo"})
    trained, X_train, rmse = _train_bundle_models(store, factory, seed=seed)
    payload = {"metrics": {code: m["ensemble"].to_artifact()
                           for code, m in trained.items()},
               "feature_set_version": factory.version,
               "dataset_snapshot_id": snap["id"]}
    save_artifact(store, MODEL_VERSION, payload)
    registry_row = store.insert("model_registry", {
        "model_type": "lgbm-reg",
        "version": MODEL_VERSION,
        "stage": "registered",
        "artifact_ref": ARTIFACT_REF_PREFIX + MODEL_VERSION,
        "feature_set_id": fs_id,
        "dataset_snapshot_id": snap["id"],
        "metrics_json": {"rmse": rmse, "trained_n": len(X_train)}})

    # ---- prediction：bundle 从注册行口径构造 ------------------------------
    # R3.13 口径分流：provenance.dataset_snapshot_id 走契约 SNP pattern
    # code；注册行的 uuid 外键仅落 model_registry 行。
    snapshot_code = snap["code"]
    bundle = ModelBundle(
        model_version=MODEL_VERSION,
        feature_set_version=factory.version,
        dataset_snapshot_id=snapshot_code,
        registry_id=registry_row["id"],
        metrics={code: MetricModel(unit=m["unit"],
                                   predictor=m["ensemble"],
                                   calib=dict(m["calib"]),
                                   residual_std=m["residual_std"])
                 for code, m in trained.items()},
        ood=EnvelopeOOD(X_train),
        # TreeEnsemble 无 contributions 实现——解释一律降级 deferred
        # （§15.2：解释是可降级项，不阻塞推理；前端按 §16.3 提示）
        explain_available=False)
    pred = PredictionService(bundle, factory)

    # ---- optimization：predictor 进程内直调 prediction（同一适配口径） ----
    from optimization.service import prediction_response_to_metrics

    def predictor(formula: dict) -> dict:
        _, body = pred.predict({"formula": formula,
                                "targets": list(METRICS)})
        return prediction_response_to_metrics(body)

    feasible_x = [r["snapshot_json"]["x"] for r in store.where("formula_version")
                  if (r.get("snapshot_json") or {}).get("x")
                  and world.is_feasible(r["snapshot_json"]["x"])]
    rng = random.Random(seed + 7)

    def proposer(max_evaluations: int) -> list[dict]:
        out = []
        while len(out) < max_evaluations:
            base = list(rng.choice(feasible_x))
            for i in range(1, 5):                    # 组分/温度邻域变异
                base[i] = round(base[i] * rng.uniform(0.85, 1.15), 3)
            base[4] = round(min(max(base[4], 100.0), 200.0), 1)
            out.append(x_to_formula(base))
        return out

    opt = ParetoService(predictor, proposer=proposer,
                        project_id=store.resolve_master("project",
                                                        PROJECT_CODE))

    # ---- active-learning：assemble_service 接真装配 + 候选池落表 ----------
    candidates = []
    for r in store.where("formula_version"):
        sj = r.get("snapshot_json") or {}
        x = sj.get("x")
        if x and world.is_feasible(x):
            candidates.append({"candidate_id": r["id"], "x": list(x),
                               "formula": x_to_formula(x)})
    store.insert("doe_design", {
        "project_id": store.resolve_master("project", PROJECT_CODE),
        "code": "DEMO-POOL", "method": "demo-synthetic",
        "params_json": {"candidates": candidates}})
    al = assemble_service(store, MODEL_VERSION, "tg_like",
                          event_consumers=(LineageWriter(store).consume,),
                          project_id=store.resolve_master("project",
                                                          PROJECT_CODE))

    # ---- experiment --------------------------------------------------------
    exp = ExperimentService(store)

    return {"store": store, "datahub": dh, "experiment": exp,
            "prediction": pred, "optimization": opt,
            "active_learning": al,
            "factory": factory, "model_version": MODEL_VERSION,
            "feature_set_version": factory.version,
            "snapshot_id": snap["id"],
            "ports": dict(SERVICE_PORTS)}
