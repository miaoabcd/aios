export type Tone =
  "neutral" | "active" | "good" | "warning" | "serious" | "critical";

/** Look up a server-supplied key without reaching inherited object properties. */
export function own<T>(map: Record<string, T>, key: string): T | undefined {
  return Object.hasOwn(map, key) ? map[key] : undefined;
}

const STATUS: Record<string, [string, Tone]> = {
  // Scheduler states and task outcomes
  received: ["已接收", "neutral"],
  accepted: ["已受理", "neutral"],
  queued: ["排队中", "neutral"],
  running: ["运行中", "active"],
  pause_requested: ["暂停中", "warning"],
  paused: ["已暂停", "warning"],
  waiting_site: ["等待网站授权", "warning"],
  waiting_policy: ["等待项目数据授权", "warning"],
  waiting_budget: ["等待额度", "warning"],
  waiting_master: ["等待规划模型", "warning"],
  waiting_worker: ["等待 Worker", "warning"],
  worker_unavailable: ["Worker 不可用", "warning"],
  needs_reconciliation: ["需要对账", "critical"],
  closing: ["正在关闭", "neutral"],
  cancel_requested: ["正在取消", "neutral"],
  cancelled: ["已取消", "neutral"],
  completed: ["已完成", "good"],
  changes_required: ["需要修改", "serious"],
  site_access_rejected: ["网站授权被拒", "critical"],
  site_access_revoked: ["网站授权已撤销", "critical"],
  site_access_unavailable: ["项目浏览器不可用", "critical"],
  dependency_failed: ["前置任务未成功", "serious"],
  conversation: ["已回复", "neutral"],
  // Fixed repair workflow
  prepare_started: ["实现中", "active"],
  ready_for_review: ["待审核", "active"],
  review_started: ["审核中", "active"],
  review_received: ["已完成", "good"],
  baseline_failed_to_reproduce: ["基线未复现", "neutral"],
  implementation_failed: ["实现失败", "critical"],
  tests_failed: ["测试未通过", "serious"],
  verification_failed: ["校验失败", "critical"],
  verifier_error: ["验证器错误", "critical"],
  review_failed: ["审核失败", "critical"],
  // Stage executions
  started: ["进行中", "active"],
  finished: ["已完成", "good"],
  // Approvals
  WAITING_APPROVAL: ["待审批", "warning"],
  APPROVED: ["已批准", "good"],
  GRANTED: ["已授权", "good"],
  REJECTED: ["已拒绝", "critical"],
  EXPIRED: ["已过期", "neutral"],
  INVALIDATED: ["已失效", "neutral"],
  // Accounts, drafts and publishing
  ACTIVE: ["已激活", "good"],
  WAITING_AUTH: ["待授权", "warning"],
  REVOKED: ["已撤销", "neutral"],
  DRAFT: ["草稿", "neutral"],
  REVIEWED: ["已复核", "good"],
  CHANGES_REQUIRED: ["需修改", "serious"],
  EXECUTING: ["发布中", "active"],
  PUBLISHED: ["已发布", "good"],
  UNKNOWN: ["结果不明", "critical"],
  FAILED: ["失败", "critical"],
  // Health and verdicts
  ready: ["就绪", "good"],
  ok: ["正常", "good"],
  unknown: ["未验证", "neutral"],
  unprobed: ["未探测", "neutral"],
  available: ["可用", "good"],
  exhausted: ["额度用尽", "serious"],
  RATE_LIMIT: ["限流中", "warning"],
  BUDGET_EXHAUSTED: ["额度用尽", "serious"],
  AUTH_REQUIRED: ["需要登录", "serious"],
  SERVICE_ERROR: ["服务异常", "critical"],
  PROVIDER_ERROR: ["服务商错误", "critical"],
  INVALID_OUTPUT: ["输出无效", "serious"],
  WAITING_MASTER: ["等待规划模型", "warning"],
  pass: ["通过", "good"],
  revise: ["要求修改", "serious"],
  information: ["信息", "neutral"],
};

export function statusInfo(status: unknown): { label: string; tone: Tone } {
  const key = String(status ?? "");
  const known = own(STATUS, key);
  return known
    ? { label: known[0], tone: known[1] }
    : { label: key || "未知", tone: "neutral" };
}

/** A stage that finished shows how it ended when that was anything short of success. */
export function stageInfo(state: unknown, outcome: unknown) {
  const ended =
    state === "finished" ? own(STATUS, String(outcome ?? "")) : null;
  return ended && ended[1] !== "good" && ended[1] !== "active"
    ? { label: ended[0], tone: ended[1] }
    : statusInfo(state);
}

const SETTLED = new Set([
  "completed",
  "changes_required",
  "cancelled",
  "site_access_rejected",
  "site_access_revoked",
  "site_access_unavailable",
  "dependency_failed",
  "conversation",
  "review_received",
  "baseline_failed_to_reproduce",
  "implementation_failed",
  "tests_failed",
  "verification_failed",
  "verifier_error",
  "review_failed",
]);
const ATTENTION = new Set([
  "paused",
  "waiting_site",
  "waiting_budget",
  "waiting_policy",
  "waiting_master",
  "waiting_worker",
  "worker_unavailable",
  "needs_reconciliation",
]);

export type TaskGroup = "active" | "attention" | "settled";

export function taskGroup(status: string, queueState?: string): TaskGroup {
  return queueState === "done" || SETTLED.has(status)
    ? "settled"
    : ATTENTION.has(status)
      ? "attention"
      : "active";
}

export const succeeded = (status: unknown) =>
  status === "completed" || status === "review_received";

export const ROLES: Record<string, string> = {
  pm: "项目管理",
  architect: "架构",
  engineer: "工程",
  reviewer: "审核",
  qa: "QA 验收",
  researcher: "研究",
  operator: "操作员",
  branch_2: "第二分工",
  master: "规划模型",
};

export const roleLabel = (role: unknown) =>
  own(ROLES, String(role)) ?? String(role ?? "");

export const MODES: [string, string, string][] = [
  ["", "自动", "由规划模型或任务内容决定"],
  ["single", "单人", "一名 Worker 独立完成"],
  ["pipeline", "顺序交接", "设计、实现、复核、QA 依次交接"],
  ["parallel", "并行汇总", "两名 Worker 独立工作后汇总"],
  ["debate", "辩论仲裁", "交叉质疑，由规划模型仲裁"],
  ["review_repair", "审核修复", "限轮修复，复核和 QA 均通过才交付"],
  ["study", "综合研究与交付", "研究、分工、报告、审核和 QA 一次完成"],
];

export const modeLabel = (mode: unknown) =>
  (mode === "editorial" ? "撰稿与独立审核" : MODES.find(([key]) => key === mode)?.[1]) ??
  (mode ? String(mode) : "固定修复");

const STAGES: Record<string, string> = {
  browse: "浏览器取证",
  research: "资料研究",
  design: "设计与分工",
  "branch-1": "分工一",
  "branch-2": "分工二",
  report: "撰写报告",
  "verify-browser": "网页复核",
  "final-review": "终审",
  prepare: "实现与原始测试",
  review: "独立审核",
  single: "原始测试",
  pm: "需求与验收条件",
  architect: "架构设计",
  engineer: "工程实现",
  reviewer: "独立审核",
  qa: "QA 验收",
  researcher: "资料研究",
  operator: "界面操作",
};

/** `branch-1-2` reads as work package one, round two. */
export function stageLabel(stage: string): string {
  const match = /^(.*)-(\d+)$/.exec(stage);
  const base = match && own(STAGES, match[1]) ? match[1] : stage;
  const round = match && base !== stage ? Number(match[2]) : 1;
  return (own(STAGES, base) ?? stage) + (round > 1 ? ` · 第 ${round} 轮` : "");
}

export function stageRole(stage: string): string | undefined {
  const base = stage.replace(/-\d+$/, "");
  return (
    own<string>(
      {
        browse: "operator",
        "verify-browser": "operator",
        research: "researcher",
        design: "architect",
        report: "architect",
        "final-review": "reviewer",
        "branch-2": "branch_2",
        prepare: "engineer",
        review: "reviewer",
      },
      base,
    ) ?? (Object.hasOwn(ROLES, base) ? base : undefined)
  );
}

const pad = (n: number) => String(n).padStart(2, "0");

export function clock(value: Date) {
  return `${value.getFullYear()}-${pad(value.getMonth() + 1)}-${pad(value.getDate())} ${pad(value.getHours())}:${pad(value.getMinutes())}`;
}

export function toDate(value: unknown): Date | null {
  if (typeof value === "number" && Number.isFinite(value))
    return new Date(value < 1e12 ? value * 1000 : value);
  if (typeof value === "string" && value) {
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }
  return null;
}

export function relative(value: Date, now: number): string {
  const seconds = Math.round((now - value.getTime()) / 1000);
  if (seconds < 0) {
    const ahead = -seconds;
    if (ahead < 60) return "不到 1 分钟后";
    if (ahead < 3600) return `${Math.round(ahead / 60)} 分钟后`;
    if (ahead < 86400) return `${Math.round(ahead / 3600)} 小时后`;
    return clock(value);
  }
  if (seconds < 45) return "刚刚";
  if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))} 分钟前`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} 小时前`;
  if (seconds < 86400 * 7) return `${Math.round(seconds / 86400)} 天前`;
  return clock(value);
}

export function shortId(id: unknown, head = 10, tail = 6): string {
  const text = String(id ?? "");
  return text.length > head + tail + 1
    ? text.slice(0, head) + "…" + text.slice(-tail)
    : text;
}

export function bytes(size: unknown): string {
  const n = Number(size);
  if (!Number.isFinite(n)) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1048576).toFixed(1)} MB`;
}
