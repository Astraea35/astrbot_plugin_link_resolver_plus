const bridge = window.AstrBotPluginView;
const byId = id => document.getElementById(id);
const stages = {
  resolve: "解析", download: "下载", queue: "等待处理",
  classify: "分类／升图", transcode: "转码", send: "发送",
};
const states = {
  running: "运行中", succeeded: "已完成", partial: "部分完成",
  submitted: "已交给 AstrBot 发送",
  failed: "失败", send_failed: "处理完成，发送失败", cancelled: "已取消", unknown: "结束状态未知",
};
const login = {
  logged_in: "已登录", needs_login: "需要登录", unknown: "无法判断", not_applicable: "无需登录",
};
const platforms = new Map();
const stageFilters = ["download", "classify", "transcode", "send"];
const date = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "medium" });
const clock = time => time ? date.format(new Date(time * 1000)) : "—";
const elapsed = seconds => `${Number(seconds).toFixed(seconds < 10 ? 1 : 0)} 秒`;
const statusClass = state => ["send_failed", "failed", "partial"].includes(state) ? "failed" : "";
let rows = [];
let active = 0;
let selection = "";
let renderedList = "";
let timer;
let busy = false;
let lastPlatforms = 0;
let detailRequest = 0;
let displayedDetail;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

for (const [id, labels] of [["status", states], ["stage", stages]]) {
  for (const [key, label] of Object.entries(labels)) byId(id).add(new Option(label, key));
}
const platformName = key => platforms.get(key) || key;
function count(phase) {
  if (!phase) return "";
  const completed = phase.total == null ? phase.completed : `${phase.completed}/${phase.total}`;
  return `已完成 ${completed}${phase.submitted ? ` · 已交给 AstrBot ${phase.submitted}` : ""}${phase.failed ? ` · 失败 ${phase.failed}` : ""}`;
}

function renderList() {
  const platform = byId("platform").value;
  const status = byId("status").value;
  const stage = byId("stage").value;
  const filtered = rows.filter(row => (
    (!platform || row.platform === platform) &&
    (!status || row.status === status) &&
    (!stage || (row.status === "running" ? row.stage === stage : row.stages.includes(stage)))
  ));
  byId("summary").textContent = `${active} 个运行中 · ${rows.length - active} 条近期记录`;
  byId("empty").hidden = filtered.length > 0;
  byId("empty").textContent = rows.length ? "没有符合筛选条件的任务。" : "暂无任务记录。";

  const items = filtered.map(row => [
    row.id, platformName(row.platform), row.status, row.failed_stage || row.stage,
    row.status === "running" ? `${count(row.phase)} · 已用 ${elapsed(row.phase.elapsed)}` : "", row.started_at,
  ]);
  const key = JSON.stringify(items);
  if (key === renderedList) return;
  renderedList = key;
  const focused = document.activeElement?.dataset.task;
  const list = items.map(([id, label, status, stage, counts, start]) => {
    const item = element("li");
    const button = element("button");
    button.type = "button";
    button.dataset.task = id;
    button.setAttribute("aria-pressed", String(id === selection));
    const title = element("div", null, "task-title");
    title.append(element("strong", label), element("span", states[status], statusClass(status)));
    button.append(title, element("small", `#${id.slice(0, 8)} · ${stages[stage]} · ${clock(start)}${counts ? ` · ${counts}` : ""}`));
    button.addEventListener("click", () => selectTask(id));
    item.append(button);
    return item;
  });
  byId("tasks").replaceChildren(...list);
  if (focused) list.find(item => item.firstChild.dataset.task === focused)?.firstChild.focus();
}

function renderDetail(row) {
  const detail = byId("detail");
  const heading = element("h3", `${platformName(row.platform)} · ${states[row.status]}`, statusClass(row.status));
  const nodes = [
    heading,
    element("p", `任务编号 ${row.id}`, "id"),
    element("p", `开始 ${clock(row.started_at)}${row.ended_at ? ` · 结束 ${clock(row.ended_at)}` : ""}`),
  ];
  if (row.status === "unknown") {
    nodes.push(element("p", "插件重载前未写入终态，实际耗时和结果无法确认。"));
  } else {
    nodes.push(element("p", `总耗时 ${elapsed(row.elapsed)} · 已生成 ${row.outputs} 个可发送项`));
  }
  if (row.failed_stage) {
    const failed = row.stages[row.failed_stage];
    nodes.push(element("p", `失败阶段：${stages[row.failed_stage]}。${failed.reason || ""}`, "reason"));
  }
  if (row.stages.send?.submitted) nodes.push(element("p", "AstrBot 接管的消息没有适配器送达回执。"));
  for (const [key, label] of Object.entries(stages)) {
    const phase = row.stages[key];
    if (!phase && !stageFilters.includes(key)) continue;
    const part = element("div", null, "phase");
    part.append(element("h3", label));
    if (phase) {
      const state = phase.result === "skipped" ? "已跳过" : states[phase.result];
      const duration = phase.result === "unknown" ? "耗时未知" : `已用 ${elapsed(phase.elapsed)}`;
      part.append(element("p", `${state} · ${clock(phase.started_at)} · ${duration} · ${count(phase)}`));
      if (phase.percent != null && phase.result === "running") {
        const progress = element("progress");
        progress.max = 100;
        progress.value = phase.percent;
        progress.setAttribute("aria-label", `${label}当前项目 ${phase.percent}%`);
        part.append(progress, element("small", `当前项目 ${phase.percent}%`));
      }
      if (phase.reason && key !== row.failed_stage) part.append(element("p", phase.reason, "reason"));
    } else {
      part.append(element("p", row.status === "unknown" ? "无记录" : "未进入"));
    }
    nodes.push(part);
  }
  detail.replaceChildren(...nodes);
}

async function selectTask(id, showLoading = true) {
  selection = id;
  if (showLoading) {
    displayedDetail = undefined;
    for (const button of byId("tasks").querySelectorAll("button")) {
      button.setAttribute("aria-pressed", String(button.dataset.task === id));
    }
    byId("detail").textContent = "正在读取任务详情…";
    if (matchMedia("(max-width: 42rem)").matches) byId("detail-title").scrollIntoView({ block: "nearest" });
  }
  const request = ++detailRequest;
  try {
    const row = await bridge.apiGet(`media-tasks/${encodeURIComponent(id)}`);
    if (request === detailRequest) {
      displayedDetail = row;
      renderDetail(row);
    }
  } catch {
    if (request === detailRequest) byId("detail").textContent = "读取详情失败，任务可能已被清理。";
  }
}

async function refreshPlatforms() {
  const { platforms: data } = await bridge.apiGet("media-platforms");
  const select = byId("platform");
  const value = select.value;
  select.replaceChildren(new Option("全部平台", ""));
  const cards = data.map(item => {
    platforms.set(item.key, item.label);
    select.add(new Option(item.label, item.key));
    const card = element("li");
    card.append(
      element("h3", item.label),
      element("p", `${item.enabled ? "已配置" : "未启用"} · ${login[item.status]}`),
      element("small", `${item.source} · ${clock(item.updated_at)}`),
    );
    return card;
  });
  select.value = value;
  byId("platforms").replaceChildren(...cards);
  lastPlatforms = Date.now();
}

async function refresh(manual = false) {
  if (document.hidden || busy) return;
  clearTimeout(timer);
  busy = true;
  try {
    const data = await bridge.apiGet("media-tasks");
    rows = data.tasks;
    active = data.active;
    renderList();
    if (manual || !lastPlatforms || Date.now() - lastPlatforms > 30000) {
      await refreshPlatforms();
      renderList();
    }
    if (selection && (manual || displayedDetail?.status === "running" || !displayedDetail)) {
      await selectTask(selection, false);
    }
    byId("error").hidden = true;
  } catch {
    byId("error").textContent = "读取状态失败，请确认插件已启用并尝试刷新。";
    byId("error").hidden = false;
  } finally {
    busy = false;
    if (!document.hidden) timer = setTimeout(refresh, active ? 2000 : 20000);
  }
}

for (const id of ["platform", "status", "stage"]) byId(id).addEventListener("change", renderList);
try {
  await bridge.ready();
  byId("refresh").addEventListener("click", () => refresh(true));
  document.addEventListener("visibilitychange", () => {
    clearTimeout(timer);
    if (!document.hidden) refresh();
  });
  await refresh();
} catch {
  byId("summary").textContent = "无法连接 AstrBot。请从管理面板的扩展功能打开此页。";
}
