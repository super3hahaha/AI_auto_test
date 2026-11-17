<script setup lang="ts">
import { ref, reactive, computed, onMounted, onActivated, watch } from "vue";
import { confirm, message } from "@tauri-apps/plugin-dialog";
import { api, type FlowRow, type DeviceRow, type ApkInfo, type ApkVersionInfo } from "../api";
import { store } from "../store";
import { runStore, AUTO_LANG, type RerunPlan } from "../runStore";
import {
  missingRerunSerials,
  resolveRerunPlan,
  type ResolvedRerunPlan,
} from "../rerunPlan";
import RerunDeviceDialog from "../components/RerunDeviceDialog.vue";
import RunMonitor from "./RunMonitor.vue";
import RunHistory from "./RunHistory.vue";

// keep-alive 精确保活本组件（App.vue <keep-alive include="Runner">），切走 tab 不销毁选择状态。
// 运行状态本身放模块级 runStore（跨组件/跨子 tab 共享、独立于组件生命周期），本组件只管选择 UI + 触发编排。
defineOptions({ name: "Runner" });

// 子 tab：场景库（选择）/ 执行台（实时监控）/ 执行记录（保存的历史快照）——资源库已提升为侧栏一级入口（views/Resources.vue）
const subTab = ref<"library" | "monitor" | "history">("library");
// 切到「执行记录」子 tab 时刷新列表（Runner 被 keep-alive 保活，子 tab 用 v-show 不会触发子组件生命周期）
const historyRef = ref<InstanceType<typeof RunHistory> | null>(null);
watch(subTab, (v) => { if (v === "history") historyRef.value?.reload(); });
// 执行台看板常驻挂载，别名/型号缓存靠 loadDevices() 主动催更新（见 loadDevices 内注释）
const monitorRef = ref<InstanceType<typeof RunMonitor> | null>(null);

// ── 中栏：当前 App 的用例/固化脚本 ──
const flows = ref<FlowRow[]>([]);
const pickedCases = ref<string[]>([]); // 勾选的固化用例 case_id

// ── 左栏：语言选择（LANG_CODE）──
// 只给三档：自动 / 简体中文 / 英语。语言表现在是从 apk 直接建的，覆盖 98 个 locale（见
// docs/decisions.md #55），全列出来下拉根本没法用，而实际回归只跑这三档。要临时跑别的语言
// 走命令行：`LANG_CODE=ja bash apps/<slug>/flows/flow_xxx.sh <serial>`。
//
// 原来那档「跟随脚本原文」（空串 = 不注入 LANG_CODE）一并去掉：绝大多数固化脚本的 SRC_LANG
// 就是 zh-rCN，选「简体中文」时 LANG_CODE == SRC_LANG，t() 原样直通、不查表，跟不注入完全等价。
// （少数 `export SRC_LANG=en` 的脚本选中文会真去查表把英文原文换成中文——那正是期望行为。）
//
// 三档仍受「该 App 表里到底有没有这个语言」约束：表里没有 zh-rCN/en 的 App 不显示对应那项，
// 避免给出一个选了必然查不到的选项。一张表都没建过的 App 整张卡片隐藏。
const LANG_LABELS: Record<string, string> = {
  "zh-rCN": "简体中文", "zh-rTW": "繁体中文", en: "英语", ja: "日语", ko: "韩语",
  fr: "法语", de: "德语", es: "西班牙语", it: "意大利语", pt: "葡萄牙语", ru: "俄语",
  ar: "阿拉伯语", th: "泰语", vi: "越南语", in: "印尼语", ms: "马来语", tr: "土耳其语",
  nl: "荷兰语", pl: "波兰语", cs: "捷克语", ro: "罗马尼亚语", uk: "乌克兰语", fa: "波斯语",
};
function langLabel(code: string) {
  if (code === AUTO_LANG) return "自动（跟随设备当前系统语言）";
  return LANG_LABELS[code] ? `${LANG_LABELS[code]}（${code}）` : code;
}
// 下拉实际提供的语言档（AUTO 之外）。想加档改这里，不用动后端——后端 listLangLocales 仍返回
// 表里全部 locale，这里只是挑要暴露的几个。
const LANG_CHOICES = ["zh-rCN", "en"] as const;
const langLocales = ref<string[]>([]);
// 表里真有的那几档才给选
const langOptions = computed(() => LANG_CHOICES.filter((c) => langLocales.value.includes(c)));
const langCodeBySlug = reactive<Record<string, string>>({}); // slug -> 上次选的语言，切 App 记住各自的选择
// 默认「自动」——没手动选过的 App 默认让每台设备执行前现查自己的系统语言，而不是默认不切换。
const langCode = computed({
  get: () => (store.activeSlug ? langCodeBySlug[store.activeSlug] ?? AUTO_LANG : AUTO_LANG),
  set: (v: string) => { if (store.activeSlug) langCodeBySlug[store.activeSlug] = v; },
});
async function loadLangLocales() {
  langLocales.value = store.activeSlug ? await api.listLangLocales(store.activeSlug) : [];
  // 之前记住的选择已不在下拉里（换了张新表、或本来选的是收窄前那 98 档里的某个语言）→ 退回
  // 「自动」，别拿着一个下拉里根本不存在的值去跑（v-model 会显示成空白，用户看不出跑的是什么）。
  const v = langCode.value;
  if (v !== AUTO_LANG && !langOptions.value.includes(v as typeof LANG_CHOICES[number])) {
    langCode.value = AUTO_LANG;
  }
}
// ── 右栏：设备 + 看板 + 执行 ──
const devices = ref<DeviceRow[]>([]);
const pickedSerials = ref<string[]>([]);
type ActiveRerunContext = { source: RerunPlan; resolved: ResolvedRerunPlan };
const activeRerun = ref<ActiveRerunContext | null>(null);
const rerunDialogPlan = ref<RerunPlan | null>(null);
const rerunDialogRefreshing = ref(false);
const rerunDialogInitialReplacements = ref<Record<string, string>>({});

// ── 「用例 × 设备」逐格分派（docs/handoff-parallel-multidevice.md §5.4）──
// 默认语义不变：勾了的用例在所有勾选设备上跑（=矩阵，整行铺满）。勾选 >1 台设备时，
// 每条已勾用例行尾出现设备 chips，可逐格取消 → 显式分派（该用例只落勾中的设备）。
// rowSerials[caseId] 存该行的显式覆盖；没有条目 = 跟随 pickedSerials 全铺（含后勾的新设备）。
const rowSerials = reactive<Record<string, string[]>>({});
function rowDevs(caseId: string): string[] {
  // 失败重跑确认后的逐用例分配要冻结：即使只剩一台已选设备，也必须尊重显式 rowSerials。
  // 否则 A 在线、B 掉线后 pickedSerials 只剩 A，B 对应的用例会被单设备兜底静默转给 A。
  if (activeRerun.value && Object.prototype.hasOwnProperty.call(rowSerials, caseId)) {
    return rowSerials[caseId].filter((s) => pickedSerials.value.includes(s));
  }
  // 只勾 1 台设备时 chips 不出现（见下方模板 v-if），此时不存在"分派"这回事——必须无条件跟随
  // pickedSerials，不能套用之前多设备时留下的覆盖（哪怕它是空数组）。否则「之前勾 2 台时把某
  // 几条用例的 chips 全点掉」这个历史状态，会在退回单设备后变成"看不见 chips 却分派不到任何
  // 设备"，用户既看不到问题、也无从修复（真实复现过：CUT-EDGE-01/02、MERGE-COUNT-01）。
  if (pickedSerials.value.length <= 1) return pickedSerials.value;
  const base = rowSerials[caseId] ?? pickedSerials.value;
  return base.filter((s) => pickedSerials.value.includes(s)); // 与当前勾选设备求交，掉线/取消勾选自动剪枝
}
function toggleRowDev(caseId: string, serial: string) {
  const cur = new Set(rowDevs(caseId));
  if (cur.has(serial)) cur.delete(serial);
  else cur.add(serial);
  // 按 pickedSerials 顺序存，chips 显示顺序稳定
  rowSerials[caseId] = pickedSerials.value.filter((s) => cur.has(s));
}
// 一行是不是"整行铺满"（跟随全部勾选设备）——铺满时可以把覆盖条目删掉，让后勾的新设备自动加入
function resetRowDevs(caseId: string) {
  delete rowSerials[caseId];
}
// chips 显示文本：优先设备别名，其次型号（无线设备 serial 是 ip:port，截尾 4 位会变成端口号 5555，
// 没意义，所以型号优先于截尾兜底），最后才退回 serial 尾 4 位（完整 serial 放 title 悬停可见）。
// 【必须能区分同名设备】手上两台 Pixel_4 没设别名时 model 完全一样，chips 上是两个"Pixel_4"，
// 逐格分派时根本不知道点的是哪台（真实踩过：以为在用有线那台，其实选的是另一台无线的）。
// 所以重名时补一段区分标识——无线取 IP 末段（.239 比端口 5555 有意义），USB 取 serial 尾 4 位。
// 只在**真有重名**时才补，避免所有 chip 无脑变长。根治办法仍是去「设备」tab 给它们起别名。
function baseLabel(serial: string) {
  const d = devices.value.find((x) => x.serial === serial);
  return d?.alias || d?.model || serial.slice(-4);
}
function chipLabel(serial: string) {
  const base = baseLabel(serial);
  if (devices.value.filter((x) => baseLabel(x.serial) === base).length < 2) return base;
  const tail = serial.includes(":") ? serial.split(":")[0].split(".").pop() : serial.slice(-4);
  return `${base}·${tail}`;
}
function chipTitle(serial: string) {
  const d = devices.value.find((x) => x.serial === serial);
  return `${serial}（${serial.includes(":") ? "无线" : "USB"}）${d?.model ? " · " + d.model : ""}`;
}
// 执行计划：serial → caseId[]（用例顺序按中栏列表顺序，即 frozen 的顺序）
function buildPlan(cases: { case_id: string }[]): Record<string, string[]> {
  const plan: Record<string, string[]> = {};
  for (const s of pickedSerials.value) plan[s] = [];
  for (const c of cases) {
    for (const s of rowDevs(c.case_id)) plan[s].push(c.case_id);
  }
  for (const s of Object.keys(plan)) {
    if (!plan[s].length) delete plan[s]; // 一格没分到的设备不起 worker
  }
  return plan;
}
const boardMode = ref<"current" | "new">("current"); // 关联当前 / 新建看板
const brainMode = ref(false); // 脚本自愈：失败自动交全局 AI 引擎诊断+改脚本重跑
const aiName = computed(() => store.cfg?.ai_provider === "codex" ? "Codex" : "Claude");
// UI dump 后端：shell(默认,纯adb,零依赖) / u2(uiautomator2,整轮实测约快2倍，需设备预装并保活
// atx-agent，跟 Appium 会抢 UiAutomation 互斥，见 decisions.md #30)。切 App 时随 loadAll 从
// target.json 读回当前值；执行前若与勾选状态不一致，写回 target.json 再跑（adbkit 按
// target.json 的 dump_backend 选后端，不是运行时参数）。
const dumpU2 = ref(false);
// 失败不登记：本轮所有格子的 issueSkip 预设为真，收尾登记问题清单阶段（issue_register）直接跳过，
// 且 publish() 连带跳过同步表格/刷新Doc——探索性/调试跑（比如还在改固化脚本时反复试跑）失败往往
// 是脚本没写好，不是真 App 缺陷，不想占用 issues.csv，也不想拿中间状态去刷新给别人看的线上产物。
// 本轮只落本地执行记录，线上表格/Doc 维持上一轮已发布的样子。执行台里逐格仍是原来那套 issueSkip
// 机制，收尾登记跑到某一格之前都能反悔（反悔不影响本轮是否同步/刷Doc——那个只看这里的勾选状态）。
const noRegister = ref(false);
async function loadDumpBackend() {
  if (!store.activeSlug) { dumpU2.value = false; return; }
  try {
    const cfg = await api.readTargetConfig(store.activeSlug);
    dumpU2.value = cfg?.dump_backend === "u2";
  } catch {
    dumpU2.value = false;
  }
}
const err = ref("");
const confirmNewBoard = ref(false);

const frozen = computed(() => flows.value.filter((f) => f.has_flow && matchesPriority(f)));
const nonFrozen = computed(() => flows.value.filter((f) => !f.has_flow && matchesPriority(f)));
// 不受优先级筛选影响的固化用例全集——pickedCases 是跨筛选状态持续勾选的，筛掉某档只是让它
// 暂时不可见，不代表用户取消了勾选；剪枝勾选、以及真正拿去执行的用例列表都必须对着这份全集算，
// 否则「勾了 P1 全选后切到 P2 筛选」会让 P1 那些不可见但仍勾着的用例在执行/loadFlows 剪枝时被
// 静默丢弃（真实复现：先全选 P1 三台设备，再切 P2 选 1 条 1 台设备点执行，执行台里只剩 P2 那条）。
const allFrozen = computed(() => flows.value.filter((f) => f.has_flow));

// 优先级配色：P0(danger) > P1(warning) > P2(accent，浅蓝区分于 P3) > P3(muted)
function priorityPill(p: string) {
  if (p === "P0") return "pill-danger";
  if (p === "P1") return "pill-warning";
  if (p === "P2") return "pill-accent";
  return "pill-muted";
}

// 优先级筛选：勾中的几档只看这几档；一档都不勾 = 不筛选（全部显示），避免"取消到一档不剩=空列表"的反直觉。
// 只列出当前 flows 里实际出现过的优先级（P0 通常没有用例就不出现按钮），按 P0>P1>P2>P3 固定顺序。
const priorityFilter = ref<Set<string>>(new Set());
const showPriorityMenu = ref(false);
const allPriorities = computed(() => {
  const present = new Set(flows.value.map((f) => f.priority).filter(Boolean));
  return ["P0", "P1", "P2", "P3"].filter((p) => present.has(p));
});
function togglePriority(p: string) {
  const set = new Set(priorityFilter.value);
  if (set.has(p)) set.delete(p);
  else set.add(p);
  priorityFilter.value = set;
}
function matchesPriority(f: FlowRow) {
  return priorityFilter.value.size === 0 || (!!f.priority && priorityFilter.value.has(f.priority));
}

// 全选/取消全选：只对固化用例生效（非固化用例本来就锁着不可勾）；frozen 已按优先级筛选，
// 筛选生效时「全选」只选中当前可见的那些，符合直觉。
function selectAllCases() {
  pickedCases.value = frozen.value.map((f) => f.case_id);
}
function clearAllCases() {
  pickedCases.value = [];
}

// 区间选择：先勾选两个（不必相邻的）用例作为起止点，再点这个按钮，
// 把它们在列表中之间的所有用例一并选中（含端点），已勾选的其它用例不受影响。
function selectRange() {
  const idxs = pickedCases.value
    .map((id) => frozen.value.findIndex((f) => f.case_id === id))
    .filter((i) => i >= 0);
  if (idxs.length < 2) {
    err.value = "区间选择需先勾选至少两个用例作为起止点";
    return;
  }
  const lo = Math.min(...idxs);
  const hi = Math.max(...idxs);
  const ids = frozen.value.slice(lo, hi + 1).map((f) => f.case_id);
  const set = new Set(pickedCases.value);
  ids.forEach((id) => set.add(id));
  pickedCases.value = Array.from(set);
}

// 悬停提示浮层：用例条目=steps/expected 编号列出（预览用例内容而不必打开 yaml）；看板选项=纯文字说明
// （原来直接铺在 checkbox 后面，挤占面板；收进「?」按钮悬停展示）。两种内容共用同一套浮层/定位逻辑。
// 用自绘浮层而非原生 title（原生 tooltip 是系统灰底，跟应用配色不搭）；悬停满 2 秒才弹出，避免扫视列表时框到处闪。
const HOVER_DELAY = 2000;
const HIDE_GRACE = 150; // 离开条目到落到浮层上之间留的缓冲，否则鼠标一移到浮层上就先被 mouseleave 关掉了
type TipContent = { steps: string[]; expected: string[] } | { text: string };
const hoverTip = ref<{ x: number; y: number; content: TipContent } | null>(null);
let hoverTimer: ReturnType<typeof setTimeout> | undefined;
let hideTimer: ReturnType<typeof setTimeout> | undefined;
let pendingPos = { x: 0, y: 0 };
function showTip(e: MouseEvent, content: TipContent) {
  clearTimeout(hideTimer);
  const empty = "text" in content ? !content.text : !content.steps.length && !content.expected.length;
  if (empty) return;
  clearTimeout(hoverTimer);
  pendingPos = { x: e.clientX, y: e.clientY };
  hoverTimer = setTimeout(() => {
    // 弹出后位置定住不再跟手，方便把鼠标移进浮层里滚动
    hoverTip.value = { x: pendingPos.x, y: pendingPos.y, content };
  }, HOVER_DELAY);
}
function moveTip(e: MouseEvent) {
  pendingPos = { x: e.clientX, y: e.clientY };
}
function hideTip() {
  clearTimeout(hoverTimer);
  hideTimer = setTimeout(() => { hoverTip.value = null; }, HIDE_GRACE);
}
function cancelHide() {
  clearTimeout(hideTimer);
}
const tipStyle = computed(() => {
  if (!hoverTip.value) return {};
  const pad = 18;
  // 防越界要按浮层实际最大尺寸算，不能不管内容种类都套用用例浮层(620×520)那个大盒子的尺寸算——
  // 「?」按钮的纯文字浮层框小得多，套用大盒子的尺寸去clamp，越界判断会在按钮靠近窗口角落时
  // 早早触发，把浮层甩到离鼠标一两百像素远的地方（实测：脚本自愈按钮贴在看板卡片右下角时，
  // 浮层被算法搬到了屏幕中间）。
  const compact = "text" in hoverTip.value.content;
  const maxW = compact ? 320 : 620;
  const maxH = compact ? 200 : 520;
  let left = hoverTip.value.x + pad;
  let top = hoverTip.value.y + pad;
  if (left + maxW > window.innerWidth) left = Math.max(8, hoverTip.value.x - maxW - pad);
  if (top + maxH > window.innerHeight) top = Math.max(8, window.innerHeight - maxH - 8);
  return { left: `${left}px`, top: `${top}px` };
});

async function loadFlows() {
  if (!store.activeSlug) { flows.value = []; return; }
  flows.value = await api.listFlows(store.activeSlug);
  // 剔除已不存在的勾选（对全集剪枝，不能用当前优先级筛选后的 frozen——否则筛掉的那档会被当成
  // "已不存在"一并清空）
  const ids = new Set(allFrozen.value.map((f) => f.case_id));
  pickedCases.value = pickedCases.value.filter((c) => ids.has(c));
}

async function refreshDeviceList(reconcileSelection: boolean) {
  devices.value = await api.listDevices(store.activeSlug || "");
  if (reconcileSelection) {
    // 普通选择态仍保持原有不变量：剔除已掉线/未授权的隐形勾选，空时默认第一台在线设备。
    // 已确认的失败重跑分配则不走这里——掉线目标必须保留到启动复查并要求用户重新确认，不能
    // 因刷新动作静默改成第一台在线设备。
    const online = new Set(devices.value.filter((d) => d.state === "device").map((d) => d.serial));
    pickedSerials.value = pickedSerials.value.filter((s) => online.has(s));
    if (!pickedSerials.value.length) {
      const first = devices.value.find((d) => d.state === "device");
      if (first) pickedSerials.value = [first.serial];
    }
  }
  // list_devices 刚查到的型号已经落盘（config/device_info_cache.json），但执行台看板（RunMonitor）
  // 靠 v-show 常驻挂载，自己的别名/型号缓存只在首次挂载时读过一次——这里主动催它重读，不然场景库
  // 这边刷新出了型号，看板标题栏还停在挂载那一刻的旧值（无线设备表现为一直露 ip:port）。
  await monitorRef.value?.reload();
}

async function loadDevices() {
  await refreshDeviceList(!activeRerun.value);
}

const offlineRerunTargets = computed(() => {
  if (!activeRerun.value) return [];
  const online = new Set(devices.value.filter((d) => d.state === "device").map((d) => d.serial));
  return [...new Set(activeRerun.value.resolved.assignments.map((a) => a.targetSerial))]
    .filter((serial) => !online.has(serial));
});

async function loadAll() {
  err.value = "";
  try {
    await Promise.all([loadFlows(), loadDevices(), loadLangLocales(), loadDumpBackend()]);
  } catch (e: any) {
    err.value = String(e);
  }
}

// 「▶ 执行选中」→ 校验 → 跳到执行台 tab → 交给 runStore 串行编排（for 设备 × for 用例）
function runSelected() {
  // 收尾阶段（登记问题清单→同步表格→刷新Doc→存执行记录）跑完前禁止开新一轮：一是 sync_sheets/
  // doc_report 会把当前 doc_id 写回 target.json，若这时新一轮已经开跑（尤其「新建看板」会先建一份
  // 新 Doc、也回写 target.json），旧一轮收尾晚完成的那次写入会把新 Doc 的 doc_id 覆盖回旧的——线上
  // 明明刷新成功，desktop 却把指针指回了上一轮的 Doc（见 docs/gotchas.md 对应条目）；二是旧一轮收尾
  // 还在流式 push 的日志会串进新一轮已经清空重建的事件面板。runStore.publishing 覆盖收尾全程（不只
  // syncing/docGenerating 两段，「登记问题清单」「存执行记录」这两段窗口也要挡），start() 内部也会
  // 再挡一层（防住「新建看板」二次确认弹窗直接调 launch() 绕过这里的情况）。
  if (runStore.running || runStore.publishing) return;
  if (!store.activeSlug) { err.value = "请先在左栏选一个 App"; return; }
  const cases = allFrozen.value.filter((f) => pickedCases.value.includes(f.case_id));
  if (!cases.length) { err.value = "中栏请至少勾选一个固化用例"; return; }
  if (!pickedSerials.value.length) { err.value = "右栏请至少勾选一台设备"; return; }
  // 逐格分派校验：每个勾选用例至少落一台设备（把设备 chips 全点掉的行拦下来）
  const orphan = cases.filter((c) => !rowDevs(c.case_id).length).map((c) => c.case_id);
  if (orphan.length) { err.value = `这些用例没有分配任何设备：${orphan.join(", ")}（点行尾设备 chips 或重置整行）`; return; }
  err.value = "";
  if (boardMode.value === "new") { confirmNewBoard.value = true; return; }
  launch(false);
}

async function launch(newBoard: boolean) {
  confirmNewBoard.value = false;
  const cases = allFrozen.value
    .filter((f) => pickedCases.value.includes(f.case_id))
    .map((f) => ({ case_id: f.case_id, script: f.script, module: f.module }));
  // 失败重跑在真正启动前再次现查目标设备。确认后到点执行之间设备仍可能掉线；此时重开映射弹窗，
  // 不让 loadDevices 的默认首台逻辑接管，也不把任务交给已经离线的 serial。
  if (activeRerun.value) {
    try {
      await refreshDeviceList(false);
    } catch (e: any) {
      err.value = `刷新设备失败：${e}`;
      return;
    }
    const online = new Set(devices.value.filter((d) => d.state === "device").map((d) => d.serial));
    const pendingPlan = buildPlan(cases);
    const disconnected = Object.keys(pendingPlan).filter((serial) => !online.has(serial));
    if (disconnected.length) {
      const replacements: Record<string, string> = {};
      for (const assignment of activeRerun.value.resolved.assignments) {
        for (const source of assignment.sources) {
          if (source.serial !== assignment.targetSerial) replacements[source.serial] = assignment.targetSerial;
        }
      }
      rerunDialogInitialReplacements.value = replacements;
      rerunDialogPlan.value = activeRerun.value.source;
      err.value = `本次重跑目标设备已掉线：${disconnected.map(baseLabel).join("、")}。请重新确认设备分配。`;
      return;
    }
  }
  // 执行计划：整行全铺 = 矩阵；有行做过 chips 取舍 = 显式分派。两者同一条编排路径。
  const plan = buildPlan(cases);
  const planSerials = Object.keys(plan);
  const cellCount = planSerials.reduce((n, s) => n + plan[s].length, 0);
  const isMatrix = cellCount === cases.length * planSerials.length;
  // adbkit 按 target.json 的 dump_backend 选后端，不是运行时参数——执行前先把勾选状态写回，
  // 保证固化脚本这次真的用的是 UI 上看到的后端（而不是上次残留的值）。
  const slug = store.activeSlug;
  await api.setTargetDumpBackend(slug, dumpU2.value ? "u2" : "shell");
  subTab.value = "monitor"; // 立即跳到执行台看实时过程
  // 选了某个留存版本 → 执行前先在每台设备上强制重装这个版本（不管设备当前是不是已经是它）
  const ver = selectedVersion[slug];
  const apkPath = ver && ver !== FOLLOW_DEVICE ? appVersions[slug]?.find((v) => v.version === ver)?.path : undefined;
  const pkg = store.activeApp()?.package;
  const rerun = activeRerun.value
    ? (() => {
        const context = activeRerun.value!;
        const resolvedByCell = new Map(
          context.resolved.assignments.map((a) => [`${a.targetSerial}|${a.caseId}`, a] as const)
        );
        const assignments = Object.entries(plan).flatMap(([targetSerial, caseIds]) =>
          caseIds.flatMap((caseId) => {
            const exact = resolvedByCell.get(`${targetSerial}|${caseId}`);
            if (exact) return [exact];
            // 用户在返回场景库后可继续用 chips 微调。新加的目标格无法再反推出某个来源设备与它的
            // 一一对应关系，因此按该用例的全部原失败来源留痕，并明确标记为场景库手动调整。
            const sources = [...new Set(context.source.serialsByCase[caseId] ?? [])]
              .map((serial) => ({ serial, label: context.source.labels[serial] || serial }));
            return sources.length ? [{ caseId, targetSerial, sources, manual: true }] : [];
          })
        );
        const sourceKeys = new Set(
          assignments.flatMap((a) => a.sources.map((source) => `${a.caseId}|${source.serial}`))
        );
        const failureCount = sourceKeys.size;
        return assignments.length
          ? {
              ...context.resolved,
              assignments,
              failureCount,
              executionCount: assignments.length,
              mergedCount: Math.max(0, failureCount - assignments.length),
            }
          : undefined;
      })()
    : undefined;
  activeRerun.value = null;
  runStore
    .start({
      slug,
      cases,
      plan,
      brain: brainMode.value,
      newBoard,
      title: `${slug} · ${cases.length} 用例 × ${planSerials.length} 设备${isMatrix ? "" : `（分派 ${cellCount} 格）`}${ver === FOLLOW_DEVICE ? " · 跟随设备" : ver ? ` · ${ver}` : ""}${langCode.value === AUTO_LANG ? " · 语言自动" : langCode.value ? ` · ${langLabel(langCode.value)}` : ""}`,
      apkPath: apkPath && pkg ? apkPath : undefined,
      package: apkPath && pkg ? pkg : undefined,
      langCode: langCode.value || undefined,
      followDevice: ver === FOLLOW_DEVICE,
      noRegister: noRegister.value,
      rerun,
    })
    .then(() => loadFlows()); // 跑完刷新用例列表拿最新 last_result
}

function applyRerunPlan(source: RerunPlan, resolved: ResolvedRerunPlan) {
  const targets = [...new Set(resolved.assignments.map((a) => a.targetSerial))];
  boardMode.value = "current"; // 重跑失败用例是续用当前批次，不应该顺手开新一轮
  pickedCases.value = [...resolved.cases];
  pickedSerials.value = targets;
  Object.keys(rowSerials).forEach((k) => delete rowSerials[k]);
  for (const caseId of resolved.cases) rowSerials[caseId] = [...(resolved.serialsByCase[caseId] ?? [])];
  activeRerun.value = { source, resolved };
  rerunDialogPlan.value = null;
  rerunDialogInitialReplacements.value = {};
  err.value = resolved.mergedCount > 0
    ? `已将 ${resolved.failureCount} 个失败格合并为 ${resolved.executionCount} 次实际执行；失败来源会随执行记录保留。`
    : "";
  subTab.value = "library";
}

// 放弃「失败重跑」自动注入的场景，回到干净的普通选择态，让用户自行重选用例和设备。
// 这里只清本次注入直接写入的状态；当前 App、语言、APK 版本、看板和其它运行偏好都保留。
// rowSerials 必须一起清，否则用户重新选多台设备后，旧的逐格分派仍会暗中生效。
function cancelRerunInjection() {
  pickedCases.value = [];
  pickedSerials.value = [];
  Object.keys(rowSerials).forEach((k) => delete rowSerials[k]);
  activeRerun.value = null;
  rerunDialogPlan.value = null;
  rerunDialogInitialReplacements.value = {};
  err.value = "";
}

function confirmRerunDevices(replacements: Record<string, string>) {
  const source = rerunDialogPlan.value;
  if (!source) return;
  const online = devices.value.filter((d) => d.state === "device").map((d) => d.serial);
  try {
    applyRerunPlan(source, resolveRerunPlan(source, online, replacements));
  } catch (e: any) {
    err.value = String(e);
  }
}

async function refreshRerunDialog() {
  rerunDialogRefreshing.value = true;
  try {
    await refreshDeviceList(false);
  } catch (e: any) {
    err.value = `刷新设备失败：${e}`;
  } finally {
    rerunDialogRefreshing.value = false;
  }
}

// 「执行记录」页点「失败重跑」：在线原设备直接回填；有离线原设备时只打开临时映射弹窗，
// 用户确认前完全不改场景库现有勾选，取消也不会覆盖原选择。
async function onRerunFailed(plan: RerunPlan) {
  try {
    await refreshDeviceList(false);
  } catch (e: any) {
    err.value = `刷新设备失败：${e}`;
    return;
  }
  const online = devices.value.filter((d) => d.state === "device").map((d) => d.serial);
  if (missingRerunSerials(plan, online).length) {
    rerunDialogInitialReplacements.value = {};
    rerunDialogPlan.value = plan;
    return;
  }
  applyRerunPlan(plan, resolveRerunPlan(plan, online, {}));
}

// ── 左栏顶部：上传 APK（本地解析 → 装机 → 注册）──
const uploadOpen = ref(false);
const apkPath = ref("");
const apkInfo = ref<ApkInfo | null>(null);
const slugEdit = ref("");
const uploadSerials = ref<string[]>([]);
const uploadLog = ref<string[]>([]);
const uploadStatus = ref("");
const uploadErr = ref("");
const uploading = ref(false);

function openUpload() {
  uploadOpen.value = true;
  apkPath.value = ""; apkInfo.value = null; slugEdit.value = "";
  uploadSerials.value = []; uploadLog.value = []; uploadStatus.value = ""; uploadErr.value = "";
  loadDevices();
}

async function chooseApk() {
  uploadErr.value = "";
  try {
    const p = await api.pickApk();
    if (!p) return;
    apkPath.value = p;
    apkInfo.value = await api.probeApk(p);
    // 同包名之前注册过就沿用那次的 slug（可能有多条，取最近更新的一条），
    // 而不是每次都从 APK label 重新拆一个新 slug 出来
    const prior = store.apps
      .filter((a) => a.package === apkInfo.value!.package)
      .sort((a, b) => b.updated_at - a.updated_at)[0];
    slugEdit.value = prior ? prior.slug : apkInfo.value.suggested_slug;
  } catch (e: any) {
    uploadErr.value = String(e);
    apkInfo.value = null;
  }
}

async function doUpload() {
  uploadErr.value = "";
  const slug = slugEdit.value.trim();
  if (!apkInfo.value || !apkPath.value) { uploadErr.value = "先选一个 APK"; return; }
  if (!slug) { uploadErr.value = "slug 不能为空"; return; }
  uploading.value = true;
  uploadStatus.value = "";
  uploadLog.value = [];
  try {
    // 1) 装到勾选的设备（可选；不勾就跳过，直接注册——前提是这个包已经装在某台在线设备上）
    for (const serial of uploadSerials.value) {
      uploadLog.value.push(`$ adb -s ${serial} install -r ${apkPath.value}`);
      const code = await api.installApk(apkPath.value, apkInfo.value.package, serial, (l) => uploadLog.value.push(l));
      if (code !== 0) { uploadStatus.value = `✖ 装机失败（${serial}，exit ${code}）`; uploading.value = false; return; }
    }
    // 2) 注册（init_target.py + 补 app_slug + 建工作区）：勾了设备用第一台探测；没勾（仅注册，跳过装机）
    // 也必须给 --serial，否则多台设备在线时 init_target.py 因无法唯一确定探测设备而报错退出——
    // 用户明确要求"不勾就该直接注册成功"，所以静默兜底取在线列表第一台。
    const primary = uploadSerials.value[0] || devices.value.find((d) => d.state === "device")?.serial || "";
    uploadLog.value.push(`$ AITEST_APP=${slug} python3 tools/init_target.py ${apkInfo.value.package}${primary ? ` --serial ${primary}` : ""} --write`);
    const code = await api.registerApp(slug, apkInfo.value.package, primary, (l) => uploadLog.value.push(l));
    if (code !== 0) { uploadStatus.value = `✖ 注册失败（exit ${code}）`; uploading.value = false; return; }
    // 留存这个版本的 apk 文件，供以后同 slug 下多版本切换执行时直接装机用
    await api.saveApkVersion(slug, apkPath.value, apkInfo.value.version || "unknown");
    // 已展开的话直接重新拉取（带上刚存的这个版本）；没展开就只清缓存，等下次展开再拉——
    // 光 delete 缓存对已展开的树不够：它不会再触发 toggleAppExpand，会一直卡在清缓存后的空态上。
    if (expandedApps.has(slug)) await fetchApkVersions(slug);
    else delete appVersions[slug];
    uploadStatus.value = `✔ 已注册并选中 ${slug}`;
    await store.loadApps();
    await store.setActive(slug);
    await loadAll();
  } catch (e: any) {
    uploadStatus.value = "✖ " + String(e);
  } finally {
    uploading.value = false;
  }
}

function selectApp(slug: string) {
  if (slug === store.activeSlug) return;
  activeRerun.value = null;
  rerunDialogPlan.value = null;
  store.setActive(slug).then(loadAll);
}

// ── App 库折叠树：同 slug 下留存的多版本 APK（apps/<slug>/apks/*.apk）──
// 懒加载：第一次展开某个 App 才去查它的版本列表，查过就缓存，不用一次性把所有 App 的版本都拉一遍。
const expandedApps = reactive(new Set<string>());
const appVersions = reactive<Record<string, ApkVersionInfo[]>>({});
// slug -> 用户手动点选的版本。不点选就一直是 undefined——展示为"—"（target.json 不再存静态
// app_version 快照，没有旧值可退），执行时也不强制重装，都走老逻辑。只有显式点了某个版本行，
// 这两处才会跟着切换到点选的那个版本。
// 哨兵值 FOLLOW_DEVICE：显式选择"跟随设备"——语义上等同于不选任何版本（执行前不装机），
// 但作为列表里一个可点选的条目存在，让用户能从"之前点过某个版本"的状态显式切回来
// （原逻辑里 selectedVersion 一旦点过某个版本就没有办法回到"不强制装机"，见本次需求）。
const FOLLOW_DEVICE = "__follow_device__";
const selectedVersion = reactive<Record<string, string>>({});

async function fetchApkVersions(slug: string) {
  try {
    appVersions[slug] = await api.listApkVersions(slug); // 仅供选择列表用；不自动预选，选不选是用户的事
  } catch (e: any) {
    err.value = String(e);
  }
}

async function toggleAppExpand(slug: string) {
  if (expandedApps.has(slug)) { expandedApps.delete(slug); return; }
  expandedApps.add(slug);
  if (!appVersions[slug]) await fetchApkVersions(slug);
}

function pickVersion(slug: string, version: string) {
  selectedVersion[slug] = version;
  if (slug !== store.activeSlug) selectApp(slug);
}

function fmtSize(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)}KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)}MB`;
}

// 从 App 库版本树移出一个留存 APK（apps/<slug>/apks/<version>.apk）。硬删不进回收站——
// 只是本地缓存的安装包，重新上传即可找回，不像 removeApp 那样牵连用例/账本。
async function removeApkVersion(slug: string, version: string) {
  const ok = await confirm(`删除后需要重新上传才能再选到这个版本。`, {
    title: `确认删除留存版本「${version}」？`,
    kind: "warning",
  });
  if (!ok) return;
  try {
    await api.deleteApkVersion(slug, version);
    // 删的正是当前选中版本：文件已经没了，没有旧元数据可退，显式切成「跟随设备」——
    // 跟 FOLLOW_DEVICE 哨兵值本来的语义一致。
    if (selectedVersion[slug] === version) selectedVersion[slug] = FOLLOW_DEVICE;
    await fetchApkVersions(slug);
  } catch (e: any) {
    err.value = String(e);
  }
}

async function removeApp(slug: string) {
  const ok = await confirm(`会移出 App 库（用例/固化脚本/执行账本一起挪走），不是硬删除，挪进 apps/.trash/ 回收站，手滑了可以手动挪回来。`, {
    title: `确认删除 App「${slug}」的注册？`,
    kind: "warning",
  });
  if (!ok) return;
  try {
    const trashPath = await store.deleteApp(slug);
    await message(`已挪进回收站：\n${trashPath}\n\n手滑误删的话，把这个目录挪到 apps/ 下并改名回「${slug}」即可恢复。`, {
      title: "已删除",
    });
    await loadAll();
  } catch (e: any) {
    err.value = String(e);
  }
}

watch(() => store.activeSlug, () => {
  pickedCases.value = [];
  Object.keys(rowSerials).forEach((k) => delete rowSerials[k]); // 逐格分派覆盖是 per-App 的，切 App 清掉
  loadAll();
});
onMounted(() => { loadAll(); });
// keep-alive 保活后切回本 tab 时刷新设备/用例列表；正在执行则不动，避免打断在跑的任务与日志。
onActivated(() => { if (!runStore.running) loadAll(); });
</script>

<template>
  <div class="runner">
    <div class="subtabs">
      <button class="stab" :class="{ on: subTab === 'library' }" @click="subTab = 'library'">场景库</button>
      <button class="stab" :class="{ on: subTab === 'monitor' }" @click="subTab = 'monitor'">
        执行台<span v-if="runStore.running" class="live-dot" title="正在执行" />
      </button>
      <button class="stab" :class="{ on: subTab === 'history' }" @click="subTab = 'history'">执行记录</button>
    </div>

    <!-- ══════ 场景库：选择 App / 用例 / 设备 / 看板 + 执行 ══════ -->
    <div v-show="subTab === 'library'" class="library">
    <div v-if="err" class="err">{{ err }}</div>
    <div v-if="activeRerun" class="rerun-injection-banner">
      <span>当前为失败重跑场景：已注入 {{ pickedCases.length }} 条用例、{{ pickedSerials.length }} 台设备</span>
      <button class="sm" :disabled="runStore.running || runStore.publishing" @click="cancelRerunInjection">
        取消失败重跑
      </button>
    </div>

    <div class="cols">
      <!-- ── 左：App 库 ── -->
      <div class="col app-col">
        <div class="card applist">
          <div class="col-hd">
            <span>App 库</span>
            <button class="primary sm" @click="openUpload">+ 上传 APK</button>
          </div>
          <div class="col-body">
            <div v-if="!store.apps.length" class="muted empty-hint">
              还没有被测 App。点「上传 APK」注册第一个。
            </div>
            <div v-for="a in store.apps" :key="a.slug" class="app-group">
              <div
                class="app-item"
                :class="{ on: a.slug === store.activeSlug }"
                @click="selectApp(a.slug)"
              >
                <span class="app-caret" @click.stop="toggleAppExpand(a.slug)">{{ expandedApps.has(a.slug) ? "▾" : "▸" }}</span>
                <div class="app-main">
                  <div class="app-name">
                    {{ a.slug }}
                    <span v-if="a.slug === store.activeSlug" class="dot">●</span>
                    <button class="app-del" title="删除此 App" @click.stop="removeApp(a.slug)">✕</button>
                  </div>
                  <div class="app-sub muted">{{ selectedVersion[a.slug] === FOLLOW_DEVICE ? "跟随设备" : (selectedVersion[a.slug] || "—") }} · {{ a.package }}</div>
                </div>
              </div>
              <div v-if="expandedApps.has(a.slug)" class="app-version-list">
                <div
                  class="app-version-item follow-device"
                  :class="{ on: selectedVersion[a.slug] === FOLLOW_DEVICE }"
                  @click="pickVersion(a.slug, FOLLOW_DEVICE)"
                  title="不装机，直接用设备上按包名找到的当前已装 App 来回归"
                >
                  <span>跟随设备</span>
                  <span class="muted app-version-size">不装机</span>
                </div>
                <div v-if="!appVersions[a.slug]?.length" class="muted app-version-empty">还没有留存的 APK 版本</div>
                <div
                  v-for="v in appVersions[a.slug]"
                  :key="v.version"
                  class="app-version-item"
                  :class="{ on: selectedVersion[a.slug] === v.version }"
                  @click="pickVersion(a.slug, v.version)"
                  :title="`执行时先在设备上强制重装此版本`"
                >
                  <span class="mono">{{ v.version }}</span>
                  <span class="muted app-version-size">{{ fmtSize(v.size) }}</span>
                  <button class="app-version-del" title="删除此留存版本" @click.stop="removeApkVersion(a.slug, v.version)">✕</button>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- 语言选择（LANG_CODE）：只在该 App 已建过语言表（apps/<slug>/lang/index.json 有记录）时才出现，
             没建表的 App 这里不显示，不强迫每个 App 都配语言。只暴露 自动/简体中文/英语 三档，
             见上面 LANG_CHOICES 处的说明。选中的语言透传给 run_flow/run_flow_repair
             注入 LANG_CODE 环境变量，接入了 tools/lang_helper.sh 的固化脚本据此查表换算断言文案；
             未接入的老脚本不受影响（跟没有这项选择之前行为一致）。-->
        <div class="card langbox" v-if="langLocales.length">
          <div class="col-hd"><span>语言</span></div>
          <div class="col-body lang-body">
            <select class="lang-select" v-model="langCode">
              <option :value="AUTO_LANG">自动（跟随设备当前系统语言）</option>
              <option v-for="code in langOptions" :key="code" :value="code">{{ langLabel(code) }}</option>
            </select>
            <div class="muted lang-hint" v-if="langCode === AUTO_LANG">
              执行前逐台设备现查系统当前语言并换算成表里的代号再注入 LANG_CODE；某台设备的语言在
              语言表里没有对应词条时，那台不注入、仍按脚本原文断言（其它设备不受影响）。
            </div>
            <div class="muted lang-hint" v-else>
              执行时注入 LANG_CODE={{ langCode }}；只影响已接入
              <span class="mono">tools/lang_helper.sh</span> 的固化脚本，未接入的仍按固化时的原文断言。
              要跑这三档以外的语言，命令行传 <span class="mono">LANG_CODE=&lt;代号&gt;</span>。
            </div>
          </div>
        </div>
      </div>

      <!-- ── 中：用例 / 固化脚本 ── -->
      <div class="col case-col card">
        <div class="col-hd">
          <span>用例（{{ store.activeSlug || "未选 App" }}）</span>
          <div class="case-toolbar">
            <div v-if="allPriorities.length" class="filter-wrap">
              <button
                class="sm icon-btn"
                :class="{ on: priorityFilter.size }"
                title="按优先级筛选"
                @click="showPriorityMenu = !showPriorityMenu"
              >
                <svg width="13" height="13" viewBox="0 0 16 16" fill="none" xmlns="http://www.w3.org/2000/svg">
                  <path d="M1 2h14l-5 6v5l-4 2v-7L1 2z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round" />
                </svg>
                <span v-if="priorityFilter.size" class="filter-badge">{{ priorityFilter.size }}</span>
              </button>
              <div v-if="showPriorityMenu" class="menu-backdrop" @click="showPriorityMenu = false"></div>
              <div v-if="showPriorityMenu" class="priority-menu" @click.stop>
                <label v-for="p in allPriorities" :key="p" class="priority-menu-item">
                  <input type="checkbox" :checked="priorityFilter.has(p)" @change="togglePriority(p)" />
                  <span class="pill sm" :class="priorityPill(p)">{{ p }}</span>
                </label>
                <button v-if="priorityFilter.size" class="sm menu-clear" @click="priorityFilter = new Set()">清空</button>
              </div>
            </div>
            <button class="sm" @click="selectAllCases">全选</button>
            <button class="sm" @click="selectRange">区间选择</button>
            <button class="sm" @click="clearAllCases">取消全选</button>
            <button class="sm" @click="loadFlows">刷新</button>
          </div>
        </div>
        <div class="col-body">
          <div v-if="frozen.length && pickedSerials.length > 1" class="muted grid-hint">
            已勾 {{ pickedSerials.length }} 台设备：默认每条勾选用例在所有设备上跑（矩阵）；点用例行尾的
            设备 chips 可逐格取消 → 指定用例只落指定设备（显式分派）。
          </div>
          <template v-if="frozen.length">
            <label
              v-for="f in frozen"
              :key="f.case_id"
              class="case-item"
              @mouseenter="showTip($event, { steps: f.steps, expected: f.expected })"
              @mousemove="moveTip"
              @mouseleave="hideTip"
            >
              <input type="checkbox" :value="f.case_id" v-model="pickedCases" />
              <span class="case-id mono">{{ f.case_id }}</span>
              <span class="case-mod muted">{{ f.module }}</span>
              <span v-if="f.purpose" class="case-purpose muted">{{ f.purpose }}</span>
              <span v-if="f.priority" class="pill sm" :class="priorityPill(f.priority)">{{ f.priority }}</span>
              <!-- 逐格分派 chips：仅多设备 + 该用例已勾时出现；点击不联动 label 的勾选框 -->
              <span v-if="pickedCases.includes(f.case_id) && pickedSerials.length > 1" class="dev-chips">
                <button
                  v-for="s in pickedSerials"
                  :key="s"
                  class="dev-chip mono"
                  :class="{ on: rowDevs(f.case_id).includes(s) }"
                  :title="chipTitle(s)"
                  @click.prevent.stop="toggleRowDev(f.case_id, s)"
                >{{ chipLabel(s) }}</button>
                <button
                  v-if="rowSerials[f.case_id]"
                  class="dev-chip reset"
                  title="重置：该用例回到「所有勾选设备都跑」"
                  @click.prevent.stop="resetRowDevs(f.case_id)"
                >↺</button>
              </span>
            </label>
          </template>
          <div v-else-if="store.activeSlug" class="muted empty-hint">该 App 还没有固化用例（queue.csv 无固化脚本行）。</div>

          <template v-if="nonFrozen.length">
            <div class="divider muted">非固化用例（锁，走主循环）</div>
            <div
              v-for="f in nonFrozen"
              :key="f.case_id"
              class="case-item locked"
              @mouseenter="showTip($event, { steps: f.steps, expected: f.expected })"
              @mousemove="moveTip"
              @mouseleave="hideTip"
            >
              <input type="checkbox" disabled />
              <span class="case-id mono">{{ f.case_id }}</span>
              <span class="case-mod muted">{{ f.module }}</span>
              <span v-if="f.purpose" class="case-purpose muted">{{ f.purpose }}</span>
              <span v-if="f.priority" class="pill sm" :class="priorityPill(f.priority)">{{ f.priority }}</span>
              <span class="pill pill-muted sm">{{ aiName }}</span>
            </div>
          </template>
        </div>
      </div>

      <!-- 悬停浮层：用例条目=steps/expected 编号列表；看板选项「?」按钮=纯文字说明。定位在弹出那一刻的鼠标位置附近。
           Teleport 到 body：保证不受任何祖先容器的 overflow/flex 布局影响（更稳健，虽然实测跑偏的真因
           是 tipStyle() 防越界 clamp 用的盒子尺寸不对，见下方注释）。 -->
      <Teleport to="body">
        <div
          v-if="hoverTip"
          class="case-tip"
          :class="'text' in hoverTip.content ? 'tip-compact' : 'tip-wide'"
          :style="tipStyle"
          @mouseenter="cancelHide"
          @mouseleave="hideTip"
        >
          <template v-if="'text' in hoverTip.content">
            <p class="tip-text">{{ hoverTip.content.text }}</p>
          </template>
          <template v-else>
            <div v-if="hoverTip.content.steps.length" class="tip-sec">
              <div class="tip-hd">步骤</div>
              <ol><li v-for="(s, i) in hoverTip.content.steps" :key="i">{{ s }}</li></ol>
            </div>
            <div v-if="hoverTip.content.expected.length" class="tip-sec">
              <div class="tip-hd">预期</div>
              <ol><li v-for="(s, i) in hoverTip.content.expected" :key="i">{{ s }}</li></ol>
            </div>
          </template>
        </div>
      </Teleport>

      <!-- ── 右：设备 + 看板 + 执行 ── -->
      <div class="col dev-col">
        <div class="card devbox">
          <div class="col-hd">
            <span>设备</span>
            <button class="sm" @click="loadDevices">刷新</button>
          </div>
          <div class="col-body">
            <div v-if="!devices.length" class="muted empty-hint">无在线设备（adb devices 为空）。</div>
            <label v-for="d in devices" :key="d.serial" class="dev-item">
              <input type="checkbox" :value="d.serial" v-model="pickedSerials" :disabled="d.state !== 'device'" />
              <span class="mono">{{ d.serial }}</span>
              <span class="muted">{{ d.model || d.state }}</span>
            </label>
            <div v-if="offlineRerunTargets.length" class="rerun-target-warning">
              已确认的重跑目标设备掉线：{{ offlineRerunTargets.join("、") }}。点击执行时会要求重新选择，不会自动换机。
            </div>
          </div>
        </div>

        <div class="card boardbox">
          <div class="col-hd"><span>看板</span></div>
          <div class="col-body board-opts">
            <label class="radio"><input type="radio" value="current" v-model="boardMode" />关联当前批次（续用）</label>
            <label class="radio"><input type="radio" value="new" v-model="boardMode" />
              新建看板 <span class="muted">（开新一轮 · 旧账本自动归档）</span>
            </label>
          </div>
          <label class="brain-opt" :class="{ on: brainMode }">
            <input type="checkbox" v-model="brainMode" />
            <span class="brain-txt">脚本自愈</span>
            <button
              type="button" class="help-btn" @click.stop.prevent
              @mouseenter="showTip($event, { text: `失败时 ${aiName} 接管：诊断→只改导航/健壮性→重跑（至多 3 次）。判为 App 缺陷则停。` })"
              @mousemove="moveTip" @mouseleave="hideTip"
            >?</button>
          </label>
          <label class="brain-opt" :class="{ on: dumpU2 }">
            <input type="checkbox" v-model="dumpU2" />
            <span class="brain-txt">UI dump 用 u2 加速</span>
            <button
              type="button" class="help-btn" @click.stop.prevent
              @mouseenter="showTip($event, { text: 'uiautomator2 单次 dump 更快，整轮实测约省一半时间；但需设备预装并保活 atx-agent，跟 Appium 互斥。写入 target.json 的 dump_backend。' })"
              @mousemove="moveTip" @mouseleave="hideTip"
            >?</button>
          </label>
          <label class="brain-opt" :class="{ on: noRegister }">
            <input type="checkbox" v-model="noRegister" />
            <span class="brain-txt">失败不登记</span>
            <button
              type="button" class="help-btn" @click.stop.prevent
              @mouseenter="showTip($event, { text: '本轮失败/需复核格不写入问题清单（issues.csv），收尾也不同步表格/不刷新Doc，只存本地执行记录——线上表格/Doc 维持上一轮的样子。适合调试固化脚本时的反复试跑；执行台里仍可逐格反悔登记（不影响是否同步/刷Doc）。' })"
              @mousemove="moveTip" @mouseleave="hideTip"
            >?</button>
          </label>
          <button
            class="primary run-btn"
            :disabled="runStore.running || runStore.publishing"
            @click="runSelected"
          >
            {{
              runStore.running ? "执行中…"
              : runStore.publishing ? (runStore.noRegister ? "收尾中…（仅存执行记录）" : "收尾中…（登记/同步/刷新Doc）")
              : "▶ 执行选中"
            }}
          </button>
        </div>
      </div>
    </div>

    </div><!-- /场景库 -->

    <!-- ══════ 执行台：实时监控（矩阵 + 进度 + 过程 + 中止）══════ -->
    <div v-show="subTab === 'monitor'" class="monitor-wrap">
      <RunMonitor ref="monitorRef" />
    </div>

    <!-- ══════ 执行记录：完整跑完（未中止）的历史执行台快照，按 run 记录切换回看 ══════ -->
    <div v-show="subTab === 'history'" class="monitor-wrap">
      <RunHistory ref="historyRef" @rerun-failed="onRerunFailed" />
    </div>

    <RerunDeviceDialog
      v-if="rerunDialogPlan"
      :plan="rerunDialogPlan"
      :devices="devices"
      :refreshing="rerunDialogRefreshing"
      :initial-replacements="rerunDialogInitialReplacements"
      @cancel="rerunDialogPlan = null"
      @refresh="refreshRerunDialog"
      @confirm="confirmRerunDevices"
    />

    <!-- 新建看板二次确认 -->
    <div v-if="confirmNewBoard" class="overlay">
      <div class="dialog card">
        <div class="dtitle">执行前先开新一轮？</div>
        <p class="muted">
          你选了「新建看板」。将先执行 <span class="mono">new_run.py</span>：新建 Sheet + 新 run_id，把
          {{ store.activeSlug }} 当前账本<b>整份归档到 archive/&lt;run_id&gt;</b>后切到新一轮，随后再跑选中的用例。
          <br />历史不丢：证据文件原地保留，旧账本可在 archive 与上一轮云端 Sheet 查看。
        </p>
        <div class="dactions">
          <button @click="confirmNewBoard = false">取消</button>
          <button
            class="primary"
            :disabled="runStore.running || runStore.publishing"
            @click="launch(true)"
          >
            {{ runStore.publishing ? "上一轮收尾中，请稍候…" : "确认开新一轮并执行" }}
          </button>
        </div>
      </div>
    </div>

    <!-- 上传 APK 模态 -->
    <div v-if="uploadOpen" class="overlay">
      <div class="dialog card upload">
        <div class="dtitle">上传 APK = 注册被测 App（装机可选）</div>
        <div class="up-row">
          <button @click="chooseApk">选择 APK…</button>
          <span class="mono small path">{{ apkPath || "（未选）" }}</span>
        </div>
        <div v-if="uploadErr" class="err">{{ uploadErr }}</div>

        <div v-if="apkInfo" class="apk-info">
          <div><span class="muted">包名</span> <span class="mono">{{ apkInfo.package }}</span></div>
          <div><span class="muted">版本</span> {{ apkInfo.version || "—" }}</div>
          <div><span class="muted">名称</span> {{ apkInfo.label || "—" }}</div>
          <div class="slug-row">
            <span class="muted">slug（证据目录名，可改）</span>
            <input v-model="slugEdit" class="slug-input mono" />
          </div>
          <div class="up-dev">
            <div class="muted small">装到哪些设备（可不选；不选则跳过装机直接注册，仅当该包已装在某台在线设备上时可行——多台在线且不选时默认取列表第一台探测）</div>
            <div v-if="!devices.length" class="muted small">无在线设备。</div>
            <label v-for="d in devices" :key="d.serial" class="dev-item">
              <input type="checkbox" :value="d.serial" v-model="uploadSerials" :disabled="d.state !== 'device'" />
              <span class="mono">{{ d.serial }}</span><span class="muted">{{ d.model || d.state }}</span>
            </label>
          </div>
        </div>

        <div v-if="uploadLog.length" class="log-scroll up-log">
          <pre class="log mono">{{ uploadLog.join("\n") }}</pre>
        </div>
        <div v-if="uploadStatus" class="up-status" :class="{ bad: uploadStatus.startsWith('✖') }">{{ uploadStatus }}</div>

        <div class="dactions">
          <button @click="uploadOpen = false">关闭</button>
          <button class="primary" :disabled="uploading || !apkInfo" @click="doUpload">
            {{ uploading ? "处理中…" : (uploadSerials.length ? "装机并注册" : "仅注册") }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.runner { display: flex; flex-direction: column; height: 100%; }
h2 { margin: 0; font-weight: 500; }

/* 子 tab */
.subtabs { display: flex; gap: 4px; margin-bottom: 12px; border-bottom: 0.5px solid var(--border); }
.stab { position: relative; background: transparent; border: none; padding: 8px 16px; font-size: 14px; color: var(--text-secondary); border-bottom: 2px solid transparent; margin-bottom: -0.5px; cursor: pointer; }
.stab:hover { color: var(--text-primary, #111); }
.stab.on { color: var(--text-primary, #111); border-bottom-color: var(--text-accent); font-weight: 500; }
.live-dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: var(--text-accent); margin-left: 6px; vertical-align: middle; animation: livepulse 1.2s infinite; }
@keyframes livepulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.3; } }
.library { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.monitor-wrap { flex: 1; min-height: 0; display: flex; }
.monitor-wrap :deep(.monitor) { flex: 1; min-width: 0; }
.err { color: var(--text-danger); background: var(--bg-danger); padding: 8px 12px; border-radius: var(--radius); margin: 6px 0; font-size: 13px; }
.rerun-target-warning { margin-top: 8px; padding: 7px 9px; border-radius: var(--radius); color: var(--text-danger); background: var(--bg-danger); font-size: 11px; line-height: 1.5; }

.cols { display: flex; gap: 12px; flex: 1; min-height: 0; }
.col { display: flex; flex-direction: column; min-height: 0; }
.app-col { width: 260px; flex-shrink: 0; display: flex; flex-direction: column; gap: 12px; }
.applist { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.langbox { flex-shrink: 0; }
.lang-body { display: flex; flex-direction: column; gap: 8px; padding: 10px 12px; }
.lang-select { padding: 6px 8px; font-size: 13px; border-radius: var(--radius); border: 0.5px solid var(--border); background: var(--surface-1); color: var(--text-primary); }
.lang-hint { font-size: 11px; line-height: 1.5; }
.case-col { flex: 1; min-width: 0; }
.dev-col { width: 260px; flex-shrink: 0; display: flex; flex-direction: column; gap: 12px; }
.col-hd { display: flex; align-items: center; justify-content: space-between; padding: 10px 12px; border-bottom: 0.5px solid var(--border); font-size: 13px; font-weight: 500; }
.hd-actions { display: flex; align-items: center; gap: 6px; }
.col-body { flex: 1; overflow: auto; padding: 6px; min-height: 0; }
.empty-hint { padding: 14px 10px; font-size: 12px; line-height: 1.5; }

.app-group { margin-bottom: 2px; }
.app-item { padding: 8px 10px; border-radius: var(--radius); cursor: pointer; display: flex; align-items: flex-start; gap: 6px; }
.app-item:hover { background: var(--surface-1); }
.app-item.on { background: var(--bg-accent); }
.app-caret { flex-shrink: 0; width: 12px; font-size: 10px; line-height: 20px; cursor: pointer; color: var(--text-muted); }
.app-main { flex: 1; min-width: 0; }
.app-name { font-size: 13px; font-weight: 500; display: flex; align-items: center; gap: 6px; }
.app-item.on .app-name { color: var(--text-accent); }
.dot { color: var(--text-accent); font-size: 9px; }
.app-del {
  margin-left: auto; padding: 0 6px; font-size: 12px; line-height: 18px;
  color: var(--text-muted); background: transparent; border: none; border-radius: 4px; cursor: pointer;
}
.app-del:hover { color: var(--text-danger, #d33); background: var(--surface-2, rgba(0,0,0,0.06)); }
.app-sub { font-size: 11px; margin-top: 2px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.app-version-list { padding: 2px 4px 4px 28px; }
.app-version-empty { padding: 4px 6px; font-size: 11px; }
.app-version-item {
  display: flex; align-items: center; gap: 8px; padding: 5px 8px; border-radius: var(--radius);
  cursor: pointer; font-size: 12px;
}
.app-version-item:hover { background: var(--surface-1); }
.app-version-item.on { background: var(--bg-accent); color: var(--text-accent); }
.app-version-size { margin-left: auto; font-size: 11px; }
.app-version-del {
  padding: 0 5px; font-size: 11px; line-height: 16px;
  color: var(--text-muted); background: transparent; border: none; border-radius: 4px; cursor: pointer;
}
.app-version-del:hover { color: var(--text-danger, #d33); background: var(--surface-2, rgba(0,0,0,0.06)); }
.follow-device { border-bottom: 0.5px solid var(--border); margin-bottom: 2px; padding-bottom: 6px; }

.case-item { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-radius: var(--radius); font-size: 13px; cursor: pointer; }
.case-item:hover { background: var(--surface-1); }
.case-item.locked { opacity: 0.6; cursor: default; }

/* 「用例 × 设备」逐格分派 */
.grid-hint { font-size: 11px; line-height: 1.5; padding: 6px 8px 2px; }
.dev-chips { display: inline-flex; align-items: center; gap: 4px; flex-shrink: 0; margin-left: auto; }
.dev-chip {
  font-size: 10px; padding: 1px 7px; border-radius: 999px; cursor: pointer;
  border: 0.5px solid var(--border); background: var(--surface-2); color: var(--text-muted);
  text-decoration: line-through; opacity: 0.7;
}
.dev-chip.on { background: var(--bg-accent); color: var(--text-accent); border-color: var(--text-accent); text-decoration: none; opacity: 1; }
.dev-chip.reset { text-decoration: none; opacity: 1; }
.dev-chip:hover { border-color: var(--border-strong, var(--text-accent)); }

.case-toolbar { display: flex; gap: 6px; }
.filter-wrap { position: relative; }
.icon-btn { display: inline-flex; align-items: center; justify-content: center; padding: 3px 7px; position: relative; color: var(--text-secondary); }
.icon-btn.on { color: var(--text-accent); border-color: var(--text-accent); }
.filter-badge {
  position: absolute; top: -5px; right: -5px; background: var(--text-accent); color: #fff;
  font-size: 9px; line-height: 1; padding: 2px 4px; border-radius: 999px;
}
.menu-backdrop { position: fixed; inset: 0; z-index: 39; }
.priority-menu {
  position: absolute; top: 100%; left: 0; margin-top: 4px; z-index: 40; min-width: 100px;
  display: flex; flex-direction: column; gap: 6px; padding: 8px;
  background: var(--surface-2); border: 0.5px solid var(--border); border-radius: var(--radius);
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.18);
}
.priority-menu-item { display: flex; align-items: center; gap: 6px; font-size: 12px; cursor: pointer; }
.menu-clear { align-self: flex-end; }
.case-id { flex-shrink: 0; }
.case-mod { flex-shrink: 0; font-size: 12px; max-width: 25%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.case-purpose { flex: 1; font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.divider { font-size: 11px; padding: 10px 8px 4px; border-top: 0.5px solid var(--border); margin-top: 6px; }

.case-tip {
  position: fixed; z-index: 50; pointer-events: auto;
  max-width: 90vw; overflow: auto;
  background: var(--surface-2); border: 0.5px solid var(--border); border-radius: 10px;
  box-shadow: 0 8px 28px rgba(0, 0, 0, 0.22);
  padding: 12px 14px; font-size: 12px; line-height: 1.6; color: var(--text-primary);
}
/* 尺寸必须跟 tipStyle() 里 clamp 计算用的 maxW/maxH 对应，否则防越界算出来的位置和浮层实际
   占用的空间不一致，靠近窗口角落时会把浮层甩得离鼠标很远（看板选项「?」按钮踩过这个坑）。 */
.case-tip.tip-wide { width: 620px; max-height: 520px; }
.case-tip.tip-compact { width: max-content; max-width: min(320px, 90vw); max-height: 200px; }
.tip-sec + .tip-sec { margin-top: 10px; }
.tip-text { margin: 0; white-space: pre-wrap; }
.tip-hd { font-size: 11px; font-weight: 600; color: var(--text-accent); text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 4px; }
.case-tip ol { margin: 0; padding-left: 18px; }
.case-tip li { margin-bottom: 4px; }
.case-tip li:last-child { margin-bottom: 0; }

.devbox { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.dev-item { display: flex; align-items: center; gap: 8px; padding: 5px 8px; font-size: 12px; cursor: pointer; }
.boardbox { flex-shrink: 0; }
.board-opts { display: flex; flex-direction: column; gap: 8px; padding: 12px; }
.radio { display: flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; }
.warn { color: var(--text-danger); font-size: 11px; }
.brain-opt { display: flex; align-items: center; gap: 8px; margin: 2px 12px 10px; padding: 8px 10px; border: 0.5px solid var(--border); border-radius: var(--radius); cursor: pointer; }
.brain-opt.on { background: var(--bg-accent); border-color: var(--text-accent); }
.brain-txt { font-size: 13px; line-height: 1.4; flex: 1; }
.help-btn {
  flex-shrink: 0; width: 16px; height: 16px; border-radius: 50%; padding: 0;
  border: 0.5px solid var(--border); background: transparent; color: var(--text-secondary);
  font-size: 11px; line-height: 1; cursor: pointer; /* 按钮本身已显示「?」，cursor:help 会在光标旁再叠一个系统「?」图标，冗余 */
  display: inline-flex; align-items: center; justify-content: center;
}
.help-btn:hover { border-color: var(--text-accent); color: var(--text-accent); }
.run-btn { margin: 0 12px 12px; }

.rerun-injection-banner {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  margin-bottom: 10px; padding: 8px 10px; border: 0.5px solid var(--text-accent);
  border-radius: var(--radius); background: var(--bg-accent); color: var(--text-primary);
  font-size: 12px;
}
.rerun-injection-banner button { flex-shrink: 0; }

.pill.sm, .sm { font-size: 11px; }
button.sm { padding: 3px 8px; }

.logwrap { margin-top: 12px; flex-shrink: 0; }
.log-hd { font-size: 12px; color: var(--text-secondary); margin-bottom: 6px; }
.log-scroll { max-height: 240px; overflow: auto; background: var(--surface-2); border: 0.5px solid var(--border); border-radius: var(--radius); padding: 8px; }
.grp { margin-bottom: 10px; }
.grp-hd { display: flex; align-items: center; justify-content: space-between; gap: 10px; font-size: 12px; margin-bottom: 3px; }
.grp-status { color: var(--text-secondary); }
.grp-status.good { color: var(--text-success); }
.grp-status.bad { color: var(--text-danger); }
.log { font-size: 12px; white-space: pre-wrap; word-break: break-all; margin: 0; color: var(--text-secondary); }

.overlay { position: fixed; inset: 0; background: rgba(0,0,0,0.45); display: flex; align-items: center; justify-content: center; z-index: 10; }
.dialog { padding: 20px 22px; max-width: 460px; }
.dialog.upload { width: 480px; max-width: 90vw; max-height: 86vh; overflow: auto; }
.dtitle { font-size: 15px; font-weight: 500; margin-bottom: 12px; }
.dactions { display: flex; gap: 10px; justify-content: flex-end; margin-top: 16px; }
.up-row { display: flex; align-items: center; gap: 10px; }
.path { color: var(--text-secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.small { font-size: 12px; }
.apk-info { margin-top: 12px; display: flex; flex-direction: column; gap: 6px; font-size: 13px; }
.slug-row { display: flex; flex-direction: column; gap: 4px; margin-top: 4px; }
.slug-input { padding: 5px 8px; font-size: 13px; }
.up-dev { margin-top: 8px; border-top: 0.5px solid var(--border); padding-top: 8px; }
.up-log { max-height: 160px; margin-top: 10px; }
.up-status { margin-top: 8px; font-size: 13px; color: var(--text-success); }
.up-status.bad { color: var(--text-danger); }
</style>
