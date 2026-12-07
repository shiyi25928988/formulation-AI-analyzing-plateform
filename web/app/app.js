/* AdheFormAI B08 原型：五链路接入（vanilla JS，零依赖）。
   契约：POST 必带 X-Tenant-Id + Idempotency-Key；响应按 §16.3 披露降级。 */
"use strict";

const TENANT = "T-0001";
const $ = (id) => document.getElementById(id);

async function api(svc, path, body) {
  const headers = { "X-Tenant-Id": TENANT, "Accept": "application/json" };
  const opt = { method: body === undefined ? "GET" : "POST", headers };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    headers["Idempotency-Key"] = crypto.randomUUID();
    opt.body = JSON.stringify(body);
  }
  let resp;
  try {
    resp = await fetch(`/api/${svc}${path}`, opt);
  } catch (e) {
    return { ok: false, status: 503, data: { detail: "网络错误：" + e.message } };
  }
  const data = await resp.json().catch(() => null);
  return { ok: resp.ok, status: resp.status, data,
           replay: resp.headers.get("Idempotency-Replay") };
}

const oodBadge = (lv) =>
  `<span class="badge ${lv}">OOD ${lv}</span>`;

/* ---------- 健康状态灯 + §16.3 降级横幅 ---------- */
const SERVICES = [
  ["datahub", "data-hub"], ["experiment", "experiment"],
  ["prediction", "prediction"], ["optimization", "optimization"],
  ["active_learning", "active-learning"],
];
const serviceUp = {};

async function pollHealth() {
  let degraded = [];
  for (const [svc, label] of SERVICES) {
    const r = await api(svc, "/healthz");
    serviceUp[svc] = r.ok;
    degraded.push(r.ok ? null : label);
  }
  $("health").innerHTML = SERVICES.map(([svc, label]) =>
    `<span class="lamp ${serviceUp[svc] ? "up" : "down"}"><i></i>${label}</span>`
  ).join("");
  const down = degraded.filter(Boolean);
  const banner = $("degrade-banner");
  if (down.length) {
    banner.textContent = `§16.3 降级提示：${down.join(" / ")} 服务不可达——相关功能停用，` +
      "其余功能按可用性降级运行（宁可慢，不可带病运行）。";
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }
}
setInterval(pollHealth, 8000);

/* ---------- Tab 切换 ---------- */
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".page").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    $("tab-" + btn.dataset.tab).classList.add("active");
  });
});

/* ---------- FormulaSpec ↔ 八维 ---------- */
const DIMS = [
  ["resin_eq_ratio", "树脂当量配比", 0.8, 2.2, 0.05],
  ["curing_agent_phr", "固化剂 phr", 5, 40, 1],
  ["filler_phr", "填料 phr", 0, 120, 5],
  ["dispersant_phr", "分散剂 phr", 0, 8, 0.5],
  ["cure_temp_c", "固化温度 °C", 100, 200, 5],
  ["cure_time_h", "固化时长 h", 1, 8, 0.5],
  ["post_cure", "后固化（150°C）", 0, 1, 1],
  ["ambient_rh_pct", "环境湿度 %", 20, 85, 5],
];
DIMS.forEach(([key, label, min, max, step], i) => {
  $("bench-form").insertAdjacentHTML("beforeend",
    `<label>${label} <input id="dim-${i}" type="number" value="${min + (max - min) / 2}" min="${min}" max="${max}" step="${step}"></label>`);
});
function readX() { return DIMS.map((_, i) => parseFloat($("dim-" + i).value)); }
function xToFormula(x) {          // 与服务端 featurize.formula_to_x 严格互逆
  return {
    components: [
      { material_id: "RESIN-DEMO", role: "resin", phr: Math.round(x[0] * 10000) / 100 },
      { material_id: "CUR-DEMO", role: "curing_agent", phr: x[1] },
      { material_id: "FILL-DEMO", role: "filler", phr: x[2] },
      { material_id: "DISP-DEMO", role: "dispersant", phr: x[3] },
    ],
    process: { cure_temp_c: x[4], cure_time_min: Math.round(x[5] * 60),
               post_cure: x[6] >= 0.5, ambient_rh_pct: x[7] },
  };
}

/* ---------- 配方工作台：predict ---------- */
$("bench-run").addEventListener("click", async () => {
  const targets = [];
  if ($("bench-tg").checked) targets.push("tg_like");
  if ($("bench-shear").checked) targets.push("lap_shear_like");
  if (!targets.length) {
    $("bench-result").innerHTML = "<h2>预测结果</h2><p class='muted'>至少选择一个指标。</p>";
    return;
  }
  const formula = xToFormula(readX());
  $("bench-curl").textContent =
    "POST /api/prediction/predict  formula=" + JSON.stringify(formula);
  const r = await api("prediction", "/predict", { formula, targets });
  if (!r.ok) {
    $("bench-result").innerHTML = `<h2>预测结果</h2>
      <div class="metric-card severe"><b>请求失败（${r.status}）</b>
      <div class="muted">${r.data && r.data.detail || ""}</div></div>`;
    return;
  }
  const d = r.data;
  const cards = d.predictions.map((p) => {
    if (p.ood_level === "severe") {
      return `<div class="metric-card severe"><b>${p.metric}</b> ${oodBadge(p.ood_level)}
        <div class="muted">分布外（severe）：拒答，绝不返回看似合理的数字（§4.3 红线）。请回到训练包络附近。</div></div>`;
    }
    const ivs = (p.intervals || []).map((iv) =>
      `<tr><td>${iv.confidence}</td><td>[${iv.p_low}, ${iv.p_high}]</td>
       <td>${iv.calibrated ? "✓ 已校准" : "✗ 未校准（回落/残差，宁缺毋假口径）"}</td></tr>`).join("");
    const expl = p.explanation
      ? (p.explanation.status === "deferred"
          ? `<div class="muted">解释降级 deferred（§15.2：解释是可降级项，不阻塞推理）</div>`
          : `<div class="muted">解释：${p.explanation.top_factors.slice(0, 5).map(f => `${f.feature} ${f.contribution}`).join("，")}</div>`)
      : "";
    return `<div class="metric-card"><b>${p.metric}</b>（${p.unit || ""}）
      ${oodBadge(p.ood_level)} ${p.advisory_only ? "<b class='muted'>advisory 仅提示，采纳前须人工复核</b>" : ""}
      <div class="value">${p.value}</div>
      <table><tr><th>置信</th><th>区间</th><th>校准</th></tr>${ivs}</table>${expl}</div>`;
  }).join("");
  const pv = d.provenance || {};
  $("bench-result").innerHTML = `<h2>预测结果</h2>${cards}
    <div class="muted">溯源：model ${pv.model_version} · fs ${pv.feature_set_version} · snapshot ${pv.dataset_snapshot_id} · registry ${pv.registry_id}</div>`;
});

/* ---------- Pareto ---------- */
function renderParetoChart(points, o1, o2) {
  const W = 520, H = 340, PAD = 46;
  const vals = (p, m) => p.objectives.find((o) => o.metric === m).value;
  const xs = points.map((p) => vals(p, o1)), ys = points.map((p) => vals(p, o2));
  const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
  const sx = (v) => PAD + ((v - x0) / Math.max(x1 - x0, 1e-9)) * (W - PAD - 20);
  const sy = (v) => H - PAD - ((v - y0) / Math.max(y1 - y0, 1e-9)) * (H - PAD - 20);
  const dots = points.map((p, i) => {
    const ood = p.objectives.some((o) => o.ood_level !== "none");
    return `<circle class="dot ${p.on_front ? "front" : ""}" cx="${sx(vals(p, o1))}" cy="${sy(vals(p, o2))}" r="5">
      <title>${p.candidate_id}\n${o1}=${vals(p, o1)} ${o2}=${vals(p, o2)}${ood ? "\n含 advisory OOD" : ""}</title></circle>`;
  }).join("");
  $("pareto-chart").innerHTML =
    `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}">
      <line class="axis" x1="${PAD}" y1="${H - PAD}" x2="${W - 10}" y2="${H - PAD}"/>
      <line class="axis" x1="${PAD}" y1="${H - PAD}" x2="${PAD}" y2="10"/>
      <text x="${W / 2}" y="${H - 8}" text-anchor="middle" font-size="12">${o1} →</text>
      <text x="14" y="${H / 2}" font-size="12" transform="rotate(-90 14 ${H / 2})">${o2} →</text>
      ${dots}</svg>
    <div class="muted">绿点 = 非支配前沿；悬停看明细。区间与 OOD 见下表（整点剔除已披露）。</div>`;
}
$("pareto-run").addEventListener("click", async () => {
  const objectives = [{ metric: $("pareto-m1").value, direction: $("pareto-d1").value,
                        target_min: parseFloat($("pareto-tmin").value) }];
  const m2 = $("pareto-m2").value;
  if (m2 !== "_none") objectives.push({ metric: m2, direction: $("pareto-d2").value,
                                        target_min: parseFloat($("pareto-tmin").value) });
  const body = { objectives, constraints_ref: "rules:default",
                 feature_set_version: window.DEMO_FS_VERSION || "FS-v1.0",
                 search_budget: { max_evaluations: Math.max(100, parseInt($("pareto-budget").value) || 100),
                                  max_runtime_s: 60 } };
  $("pareto-status").textContent = "运行中…（受理即完成，同步替身）";
  const r = await api("optimization", "/pareto/run", body);
  if (!r.ok || r.data.status !== "succeeded") {
    $("pareto-status").textContent = "运行失败：" + JSON.stringify(r.data.failure || r.data, null, 1);
    return;
  }
  const runId = r.data.result_ref.split(":")[1];
  const f = await api("optimization", `/pareto/runs/${runId}/front`);
  if (!f.ok) { $("pareto-status").textContent = "前沿查询失败"; return; }
  const pts = f.data.points || [];
  const o1 = objectives[0].metric, o2v = objectives[1] ? objectives[1].metric : objectives[0].metric;
  if (pts.length) renderParetoChart(pts, o1, o2v);
  $("pareto-meta").innerHTML =
    `评估数 ${f.data.evaluations ?? "n/a"} · 剔除：约束 ${f.data.rejected?.constraint ?? 0} / OOD ${f.data.rejected?.ood ?? 0} / skew ${f.data.rejected?.skew ?? 0}<br>` +
    `provenance：${JSON.stringify(f.data.provenance)}`;
  $("pareto-table").innerHTML =
    `<table><tr><th>candidate</th>${objectives.map((o) => `<th>${o.metric}</th>`).join("")}<th>OOD</th><th>0.90 区间（目标1）</th></tr>` +
    pts.map((p) => {
      const o = p.objectives[0];
      const iv = (o.intervals || []).find((v) => v.confidence === 0.9);
      return `<tr><td>${p.candidate_id}</td>` +
        p.objectives.map((x) => `<td>${x.value}</td>`).join("") +
        `<td>${oodBadge(o.ood_level)}</td>` +
        `<td>${iv ? `[${iv.p_low}, ${iv.p_high}]${iv.calibrated ? "" : "（未校准）"}` : "—"}</td></tr>`;
    }).join("") + "</table>";
  $("pareto-status").textContent = `完成：前沿 ${pts.length} 点（run ${runId}）`;
});

/* ---------- 推荐 · 实验 ---------- */
let lastBatch = null;
$("al-run").addEventListener("click", async () => {
  const strategy = $("al-strategy").value;
  const body = { batch_size: parseInt($("al-k").value) || 3,
                 candidate_pool_ref: "doe:DEMO-POOL",
                 model_version: window.DEMO_MODEL_VERSION || "M-v1.0.0",
                 objective: { metric: "tg_like",
                              target_min: parseFloat($("al-tmin").value) || 95 },
                 strategy,
                 diversity_constraint: { min_distance: parseFloat($("al-dist").value) || 0 } };
  $("al-status").textContent = "运行中…";
  const r = await api("active_learning", "/recommend", body);
  if (!r.ok || r.data.status !== "succeeded") {
    $("al-status").textContent = "推荐失败：" + JSON.stringify(r.data.failure || r.data, null, 1);
    return;
  }
  const bid = r.data.result_ref.split(":")[1];
  const b = await api("active_learning", `/recommendations/${bid}`);
  if (!b.ok) { $("al-status").textContent = "批次查询失败"; return; }
  lastBatch = b.data;
  const cands = b.data.candidates || [];
  $("al-status").textContent =
    `批次 ${b.data.batch_id} · 策略 ${b.data.strategy} · provenance ${b.data.provenance.model_version} / ${b.data.provenance.feature_set_version}`;
  $("al-batch").innerHTML =
    `<table><tr><th>candidate</th><th>expected_gain</th><th>OOD</th><th>操作</th></tr>` +
    cands.map((c) => `<tr><td>${c.candidate_id}</td><td>${c.expected_gain}</td>
      <td>${oodBadge(c.ood_level)}</td>
      <td><button onclick="adopt('${c.candidate_id}')">采纳为实验</button></td></tr>`).join("") +
    `</table><div class="muted">severe OOD 候选按契约**披露而非剔除**——采纳前强制人工复核。</div>`;
});
window.adopt = async function (fvId) {
  const r = await api("experiment", "/experiments", { formula_version_id: fvId });
  if (!r.ok) { alert("创建实验失败：" + JSON.stringify(r.data)); return; }
  $("exp-id").value = r.data.experiment_id;
  renderExperiment(r.data);
  document.querySelector('[data-tab="al"]').click();
};
const NEXT = { RECOMMENDED: ["REVIEWED", "CANCELLED"], REVIEWED: ["SCHEDULED", "CANCELLED"],
               SCHEDULED: ["IN_PROGRESS", "CANCELLED"], IN_PROGRESS: ["COMPLETED", "CANCELLED"],
               COMPLETED: ["QC_PENDING", "CANCELLED"], QC_PENDING: ["ACCEPTED", "REJECTED"],
               ACCEPTED: [], REJECTED: [], CANCELLED: [] };
function renderExperiment(exp) {
  $("exp-state").textContent = exp.state;
  const id = $("exp-id").value;
  const actor = $("exp-actor").value || "工程师A";
  const btns = NEXT[exp.state].map((st) => {
    if (st === "COMPLETED") return `<button onclick="trans('${id}','COMPLETED','${actor}',true)">COMPLETED（带结果）</button>`;
    return `<button onclick="trans('${id}','${st}','${actor}',false)">${st}</button>`;
  }).join("");
  $("exp-actions").innerHTML = btns || "<span class='muted'>终态，无后续迁移</span>";
  const log = (exp.state_log || []).map((l) =>
    `<tr><td>${l.from_state} → ${l.to_state}</td><td>${l.actor || ""}</td><td>${l.reason || ""}</td></tr>`).join("");
  $("exp-log").innerHTML = `<h2>状态日志（experiment_state_log，追加写）</h2>
    <table><tr><th>迁移</th><th>操作者</th><th>原因</th></tr>${log}</table>`;
}
window.trans = async function (id, toState, actor, withResults) {
  const body = { to_state: toState, actor };
  if (toState === "REJECTED" || toState === "CANCELLED") {
    const reason = prompt("必填原因（负结果一等数据，§3.3）：");
    if (!reason) return;
    body.reason = reason;
  }
  if (withResults) {
    const tg = prompt("tg_like 实测值：");
    if (tg === null) return;
    const shear = prompt("lap_shear_like 实测值：");
    body.results = { items: [{ metric: "tg_like", value: parseFloat(tg), test_standard: "internal" },
                             { metric: "lap_shear_like", value: parseFloat(shear), test_standard: "internal" }] };
  }
  const r = await api("experiment", `/experiments/${id}/transitions`, body);
  if (!r.ok) { alert("迁移失败：" + JSON.stringify(r.data)); return; }
  renderExperiment(r.data);
};
$("exp-id").addEventListener("change", async () => {
  const id = $("exp-id").value.trim();
  if (!id) return;
  const r = await api("experiment", `/experiments/${id}`);
  if (r.ok) renderExperiment(r.data);
  else $("exp-log").innerHTML = `<div class="muted">实验 ${id} 不存在</div>`;
});

/* ---------- 数据面 ---------- */
$("data-import").addEventListener("click", async () => {
  const r = await api("datahub", "/formulas/import", { source_ref: "demo://seed" });
  $("data-status").textContent = r.ok
    ? `导入受理：${r.data.task_id} · ${r.data.status} · 报告 ${r.data.result_ref}`
    : "导入失败：" + JSON.stringify(r.data);
});
$("data-freeze").addEventListener("click", async () => {
  const r = await api("datahub", "/snapshots/freeze", { as_of: new Date().toISOString() });
  if (r.ok) {
    $("lin-snap").value = r.data.dataset_snapshot_id;
    $("data-status").textContent =
      `快照 ${r.data.dataset_snapshot_id} · 行数 ${r.data.train_row_count} · hash ${r.data.content_hash.slice(0, 20)}…`;
  } else $("data-status").textContent = "冻结失败：" + JSON.stringify(r.data);
});
$("lin-audit").addEventListener("click", async () => {
  const code = $("lin-snap").value.trim();
  const r = await api("datahub", `/lineage/audit/${code}`);
  $("lin-out").textContent = JSON.stringify(r.data, null, 2);
});
$("lin-trace").addEventListener("click", async () => {
  const t = $("lin-type").value, id = $("lin-id").value.trim();
  const r = await api("datahub", `/lineage/${t}/${id}/trace`);
  $("lin-out").textContent = JSON.stringify(r.data, null, 2);
});

/* ---------- 启动 ---------- */
(async function init() {
  pollHealth();
  // demo 世界常量（经 /api/prediction 的 provenance 反查，不容前端硬猜）
  const x = readX();
  const r = await api("prediction", "/predict",
                      { formula: xToFormula(x), targets: ["tg_like"] });
  if (r.ok) {
    const pv = r.data.provenance || {};
    window.DEMO_MODEL_VERSION = pv.model_version;
    window.DEMO_FS_VERSION = pv.feature_set_version;
  }
})();
