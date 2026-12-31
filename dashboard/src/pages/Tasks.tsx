import { useMemo, useRef, useState, type ReactNode } from "react";
import { ApiError, limitLabel, message, scoped } from "../lib/api";
import { currentRoute, here, useNow, usePoll } from "../lib/hooks";
import {
  MODES,
  ROLES,
  clock,
  modeLabel,
  own,
  relative,
  roleLabel,
  shortId,
  stageInfo,
  stageLabel,
  stageRole,
  statusInfo,
  succeeded,
  taskGroup,
  toDate,
  type TaskGroup,
} from "../lib/text";
import {
  Badge,
  Button,
  Card,
  Copy,
  Empty,
  Icon,
  KeyValue,
  Loaded,
  Loading,
  Notice,
  Panel,
  RawData,
  Segmented,
  Split,
  Status,
  TONE_ICON,
  cx,
  toneClass,
  useApp,
  useFeedback,
} from "../ui";

type Doc = Record<string, unknown>;
type TaskRow = {
  _id: string;
  request_id?: string;
  status?: string;
  queue?: { state?: string; outcome?: string; created?: number };
  mode?: string;
  kind?: string;
  objective?: string;
  cancel_requested?: boolean;
};
type Stage = {
  stage: string;
  state: string;
  outcome?: string;
  role?: string;
  worker_id?: string;
  model?: string;
  verdict?: string;
};
type TaskStatus = {
  run_id?: string;
  request_id?: string;
  status: string;
  text?: string;
  mode?: string;
  scheduler?: string;
  failed_dependency?: string;
  assignments?: Record<string, unknown>;
  site?: { reference?: string; snapshot?: { origin?: string } };
  limit?: string;
  stages?: Stage[];
  feedback?: { stage?: string; text?: string };
  cancel_requested?: boolean;
  google_drive?: {
    workspace_error?: string;
    review_status?: "rejected" | "per_post";
    state?: string;
    error?: string;
    files?: { name?: string; url?: string }[];
  };
};
type Command = "run" | "pause" | "resume" | "cancel";

const isDoc = (value: unknown): value is Doc =>
  typeof value === "object" && value !== null && !Array.isArray(value);
// A run asked to cancel keeps working until its stage stops, and is shown as cancelling.
const rowStatus = (row: TaskRow) =>
  row.status ||
  row.queue?.outcome ||
  (row.cancel_requested ? "cancel_requested" : row.queue?.state) ||
  "unknown";
// The controller lists every open task. Of history it lists the most recent of each kind, and
// names the kinds that hold more: finished runs, and requests cancelled before planning.
const OLDER: Record<string, string> = {
  runs: "执行过的任务",
  requests: "规划前取消的任务",
};
function olderHistory(header: string | null) {
  return [...(header ?? "").matchAll(/(\w+)=(\d+)/g)].flatMap(
    ([, kind, listed]) => {
      const label = own(OLDER, kind);
      return label ? [{ label, listed: Number(listed) }] : [];
    },
  );
}
// A request has no queue entry until the planning model has chosen how to run it.
const flowLabel = (row: TaskRow) =>
  row.queue || row.mode ? modeLabel(row.mode) : "等待规划";
const ASSIGNABLE = [
  "researcher",
  "engineer",
  "reviewer",
  "operator",
  "qa",
  "architect",
  "pm",
];
const FILTERS: { value: "all" | TaskGroup; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "active", label: "进行中" },
  { value: "attention", label: "待处理" },
  { value: "settled", label: "已结束" },
];
const DRIVE: Record<string, string> = {
  pending: "等待上传",
  uploaded: "已上传",
  no_documents: "没有可上传的文档",
  needs_authorization: "需要重新授权 Google Drive",
  needs_permission: "请恢复 Drive 写权限并重新连接项目目录",
  retry: "上传失败，稍后重试",
  blocked: "未能上传",
  disconnected: "项目已断开 Google Drive",
  needs_reconciliation: "从备份恢复，等待核对 Drive 交付",
  skipped_after_restore: "恢复后已确认跳过交付",
  not_delivered: "任务未完成，未上传",
};

function Composer({
  onSubmitted,
}: {
  onSubmitted: (run: string, stayed: boolean) => void;
}) {
  const { api, project, stopped } = useApp();
  const { toast } = useFeedback();
  const [objective, setObjective] = useState("");
  const [advanced, setAdvanced] = useState(false);
  const [mode, setMode] = useState("");
  const [dataClass, setDataClass] = useState("public");
  const [deliverable, setDeliverable] = useState("auto");
  const [resource, setResource] = useState("");
  const [role, setRole] = useState("");
  const [agent, setAgent] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [reply, setReply] = useState("");
  const attempt = useRef({ payload: "", id: "" });
  const info = usePoll(
    "project:" + project,
    (signal) =>
      api<{ resources?: string[] }>(
        "/projects/" + encodeURIComponent(project),
        "GET",
        undefined,
        signal,
      ),
    0,
  );
  const agents = usePoll(
    advanced ? "agents:" + project : "",
    (signal) =>
      api<{ agent_id: string; roles?: string[] }[]>(
        scoped("/agents", project),
        "GET",
        undefined,
        signal,
      ),
    30000,
  );
  const resources = info.data?.resources ?? [];
  const single = mode === "single";
  // A worker is named for a role, so it counts only once a role is chosen.
  const worker = role ? agent.trim() : "";
  const chosen = [
    mode,
    dataClass !== "public",
    deliverable !== "auto",
    resource,
    (single || worker) && role,
    worker,
  ].filter(Boolean).length;

  async function submit() {
    const sent = objective;
    const text = sent.trim();
    // The shortcut reaches this without the button, so a global stop is checked here too.
    if (!text || busy || stopped) return;
    const task = {
      objective: text,
      data_class: dataClass,
      ...(deliverable !== "auto" ? { deliverable_kind: deliverable } : {}),
      ...(resource ? { resources: [resource] } : {}),
      ...(mode ? { mode } : {}),
      ...(single && role ? { single_role: role } : {}),
      ...(worker ? { assignments: { [role]: worker } } : {}),
    };
    const payload = JSON.stringify(task);
    // Retrying the same task reuses its request ID, so one accepted task is never duplicated.
    if (attempt.current.payload !== payload)
      attempt.current = { payload, id: crypto.randomUUID() };
    setBusy(true);
    setError("");
    setReply("");
    const stayed = here();
    try {
      const result = await api<TaskStatus>("/tasks", "POST", {
        project,
        request: attempt.current.id,
        task,
      });
      attempt.current = { payload: "", id: "" };
      // Planning takes a while, and the next task may already be half written.
      setObjective((now) => (now === sent ? "" : now));
      setDataClass((now) => (now === dataClass ? "public" : now));
      setDeliverable((now) => (now === deliverable ? "auto" : now));
      if (result.status === "conversation") setReply(result.text ?? "");
      else {
        toast(
          currentRoute().project === project
            ? "任务已提交"
            : `项目 ${project} 的任务已提交`,
        );
        if (result.run_id) onSubmitted(result.run_id, stayed());
      }
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      className="card grid gap-3 p-4"
      onSubmit={(e) => {
        e.preventDefault();
        void submit();
      }}
    >
      <textarea
        aria-label="任务内容"
        required
        rows={3}
        placeholder="希望智能体完成什么任务？"
        value={objective}
        onChange={(e) => setObjective(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
            e.preventDefault();
            e.currentTarget.form?.requestSubmit();
          }
        }}
      />
      {advanced && (
        <div className="grid grid-cols-[repeat(auto-fit,minmax(12rem,1fr))] gap-3">
          <div className="grid content-start gap-1">
            <label className="field">
              协作模式
              <select value={mode} onChange={(e) => setMode(e.target.value)}>
                {MODES.map(([key, label]) => (
                  <option key={key} value={key}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <p className="hint">{MODES.find(([key]) => key === mode)?.[2]}</p>
          </div>
          <label className="field">
            项目交付物
            <select value={deliverable} onChange={(e) => setDeliverable(e.target.value)}>
              <option value="auto">按项目交付品识别</option>
              <option value="none">无，仅回复</option>
              <option value="files">最终文件（已绑定时上传 Drive）</option>
              <option value="report">独立文字报告（Markdown）</option>
            </select>
          </label>
          <label className="field content-start">
            资料等级
            <select
              value={dataClass}
              onChange={(e) => setDataClass(e.target.value)}
            >
              <option value="public">公开资料（public）</option>
              <option value="internal">内部资料（internal）</option>
              <option value="restricted">受限资料（restricted）</option>
            </select>
          </label>
          {resources.length > 0 && (
            <label className="field content-start">
              浏览器或桌面
              <select
                value={resource}
                onChange={(e) => setResource(e.target.value)}
              >
                <option value="">按任务选择</option>
                {resources.map((name) => (
                  <option key={name}>{name}</option>
                ))}
              </select>
            </label>
          )}
          <div className="grid content-start gap-1">
            <label className="field">
              指定角色
              <select value={role} onChange={(e) => setRole(e.target.value)}>
                <option value="">按任务决定</option>
                {ASSIGNABLE.map((key) => (
                  <option key={key} value={key}>
                    {ROLES[key]}（{key}）
                  </option>
                ))}
              </select>
            </label>
            <p className="hint">
              {single
                ? "单人模式由这个角色独立完成。"
                : "选择单人模式或填写 Worker ID 后生效。"}
            </p>
          </div>
          <div className="grid content-start gap-1">
            <label className="field">
              Worker ID
              <input
                list="task-workers"
                value={agent}
                disabled={!role}
                placeholder={role ? "自动分配" : "先选择角色"}
                onChange={(e) => setAgent(e.target.value)}
              />
            </label>
            <datalist id="task-workers">
              {(agents.data ?? [])
                .filter((item) => item.roles?.includes(role))
                .map((item) => (
                  <option key={item.agent_id} value={item.agent_id} />
                ))}
            </datalist>
            <p className="hint">
              把所选角色交给这个 Worker；留空时由控制器按健康状态分配。
            </p>
          </div>
        </div>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          className="btn btn-ghost btn-sm"
          aria-expanded={advanced}
          onClick={() => setAdvanced((open) => !open)}
        >
          高级选项
          {chosen > 0 && <span className="count">{chosen}</span>}
        </button>
        <div className="flex items-center gap-3">
          <span className="hint hidden sm:inline">Ctrl / ⌘ + Enter 提交</span>
          <Button
            type="submit"
            variant="primary"
            busy={busy}
            disabled={stopped}
          >
            <Icon name="send" />
            提交任务
          </Button>
        </div>
      </div>
      {busy && (
        <p className="hint">
          规划模型正在分析任务，可能需要一两分钟。这期间可以继续查看其他任务。
        </p>
      )}
      {stopped && (
        <p className="hint">全局已停止，恢复调度后才能提交新任务。</p>
      )}
      {error && (
        <Notice tone="critical" role="alert">
          {error}
        </Notice>
      )}
      {reply && (
        <Notice
          action={
            <Button small variant="ghost" onClick={() => setReply("")}>
              关闭
            </Button>
          }
        >
          <p className="prose">{reply}</p>
        </Notice>
      )}
    </form>
  );
}

function Timeline({ stages }: { stages: Stage[] }) {
  return (
    <ol className="timeline">
      {stages.map((item, index) => {
        const info = stageInfo(item.state, item.outcome);
        const role = item.role ?? stageRole(item.stage);
        const who = [role && roleLabel(role), item.worker_id, item.model]
          .filter(Boolean)
          .join(" · ");
        return (
          <li key={item.stage + index}>
            <span className={cx("dot", toneClass(info.tone))}>
              <Icon name={TONE_ICON[info.tone]} size={11} />
            </span>
            <span className="min-w-0">
              <span className="font-medium">{stageLabel(item.stage)}</span>
              {who && <span className="hint block truncate">{who}</span>}
            </span>
            <span className="flex items-center gap-2">
              {item.verdict && item.verdict !== "information" && (
                <Status value={item.verdict} />
              )}
              {info.tone === "serious" || info.tone === "critical" ? (
                <Badge tone={info.tone}>{info.label}</Badge>
              ) : (
                <span className="hint">{info.label}</span>
              )}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div>
      <h3 className="section-title">{title}</h3>
      {children}
    </div>
  );
}

function Results({ result, retryPost }: { result: Doc; retryPost?: (slot: string) => void }) {
  if (Array.isArray(result.post_reviews)) {
    return <Section title={String(result.summary ?? "短帖审核结果")}>
      <ul className="grid gap-2">
        {result.post_reviews.filter(isDoc).map((post) => <li key={String(post.slot)}>
          <Badge tone={post.verdict === "pass" ? "good" : "critical"}>{post.verdict === "pass" ? "通过" : "退稿"}</Badge>
          {" "}{String(post.slot)} · {String(post.title)}
          {post.verdict === "revise" && <>
            <p className="prose">{String(post.reason)}</p>
            {retryPost && <Button onClick={() => retryPost(String(post.slot))}>仅重试 {String(post.slot)}</Button>}
          </>}
        </li>)}
      </ul>
    </Section>;
  }
  const workers = Array.isArray(result.worker_results)
    ? result.worker_results.filter(isDoc)
    : [];
  const test = isDoc(result.controller_test) ? result.controller_test : null;
  const tests = isDoc(result.tests) ? result.tests : null;
  const review = isDoc(result.review) ? result.review : null;
  const disputes = Array.isArray(result.disagreements)
    ? result.disagreements
    : [];
  const patch = typeof result.patch === "string" ? result.patch : "";
  if (
    !workers.length &&
    !test &&
    !tests &&
    !review &&
    !patch &&
    !result.summary
  )
    return null;
  return (
    <section aria-label="任务成果" className="grid gap-4">
      {typeof result.summary === "string" && result.summary && (
        <Section title="成果摘要">
          <p className="prose">{result.summary}</p>
        </Section>
      )}
      {disputes.length > 0 && (
        <Section title="未消除的分歧">
          <ul className="grid list-disc gap-1 pl-5">
            {disputes.map((item, index) => (
              <li key={index} className="prose">
                {typeof item === "string" ? item : JSON.stringify(item)}
              </li>
            ))}
          </ul>
        </Section>
      )}
      {test && (
        <Section title="控制器测试">
          <KeyValue
            items={[
              [
                "结论",
                <Badge tone={test.passed === true ? "good" : "critical"}>
                  {test.passed === true ? "通过" : "未通过"}
                </Badge>,
              ],
              ["退出码", test.exit_code == null ? "" : String(test.exit_code)],
              ["测试目标", test.target ? String(test.target) : ""],
              [
                "日志",
                test.log ? (
                  <span className="mono">{String(test.log)}</span>
                ) : (
                  ""
                ),
              ],
              [
                "日志 SHA-256",
                test.sha256 ? <Copy value={String(test.sha256)} /> : "",
              ],
            ]}
          />
        </Section>
      )}
      {tests && (
        <Section title="原始测试">
          <KeyValue
            items={[
              [
                "测试文件",
                tests.file ? (
                  <span className="mono">{String(tests.file)}</span>
                ) : (
                  ""
                ),
              ],
              ["修复前退出码", String(tests.before_exit_code ?? "")],
              ["修复后退出码", String(tests.after_exit_code ?? "")],
            ]}
          />
        </Section>
      )}
      {patch && (
        <Section title="补丁">
          <pre className="code-block">{patch}</pre>
        </Section>
      )}
      {review && (
        <Section
          title={
            "独立审核 · " +
            [review.worker_id, review.engine].filter(Boolean).join(" · ")
          }
        >
          <p className="prose">{String(review.text ?? "")}</p>
        </Section>
      )}
      {workers.length > 0 && (
        <Section title={`Worker 交付（${workers.length}）`}>
          <div className="grid gap-2">
            {workers.map((proof, index) => (
              <details
                key={index}
                className="rounded-lg border border-line"
                open={workers.length === 1}
              >
                <summary className="flex flex-wrap items-center gap-2 px-3 py-2">
                  <span className="font-medium">
                    {stageLabel(String(proof.task_id ?? ""))}
                  </span>
                  <span className="hint">
                    {[roleLabel(proof.role), proof.worker_id, proof.model]
                      .filter(Boolean)
                      .join(" · ")}
                  </span>
                  {typeof proof.verdict === "string" &&
                    proof.verdict !== "information" && (
                      <Status value={proof.verdict} />
                    )}
                </summary>
                <p className="prose max-h-96 overflow-auto border-t border-line px-3 py-2">
                  {String(proof.text ?? "")}
                </p>
              </details>
            ))}
          </div>
        </Section>
      )}
      <RawData value={result} label="原始成果数据" />
    </section>
  );
}

function TaskDetail({
  id,
  row,
  staged,
  onUnstaged,
  onChanged,
}: {
  id: string;
  row?: TaskRow;
  staged: boolean;
  onUnstaged: () => void;
  onChanged: () => void;
}) {
  const { api, project, admin, navigate } = useApp();
  const { confirm, toast } = useFeedback();
  const now = useNow();
  const [pending, setPending] = useState<Partial<Record<Command, boolean>>>({});
  const [stopping, setStopping] = useState(false);
  const path = "/tasks/" + encodeURIComponent(id);
  const [settled, setSettled] = useState(false);
  const status = usePoll(
    "task:" + project + ":" + id,
    async (signal) => {
      const data = await api<TaskStatus>(
        scoped(path, project),
        "GET",
        undefined,
        signal,
      );
      setSettled(
        taskGroup(data.status, data.scheduler ?? row?.queue?.state) ===
          "settled",
      );
      return data;
    },
    settled ? 15000 : 3000,
  );
  const stages = usePoll(
    staged ? "stages:" + project + ":" + id : "",
    (signal) =>
      api<Stage[]>(
        scoped(path + "/stages", project),
        "GET",
        undefined,
        signal,
      ).catch((e) => {
        // A controller started before this endpoint existed reports study stages in the status.
        if (e instanceof ApiError && [404, 405].includes(e.status)) {
          onUnstaged();
          return null;
        }
        throw e;
      }),
    settled ? 0 : 4000,
  );
  const data = status.data;
  const state = data?.status ?? "";
  const result = usePoll<Doc | "unverified">(
    settled ? "result:" + project + ":" + id + ":" + state : "",
    (signal) =>
      api<Doc>(
        scoped(path + "/result", project),
        "GET",
        undefined,
        signal,
      ).catch((e) => {
        // The controller names the one refusal that means the evidence no longer verifies.
        if (e instanceof ApiError && e.code === "result_unverified")
          return "unverified";
        // Any other refusal says nothing about the result itself, so it can be retried.
        if (e instanceof ApiError && e.status === 409)
          throw new ApiError(409, "任务状态已变化，或控制器暂时无法读取");
        throw e;
      }),
    0,
  );
  const [retryingPost, setRetryingPost] = useState(false);
  async function retryPost(slot: string) {
    setRetryingPost(true);
    try {
      await api(scoped(path + "/posts/" + encodeURIComponent(slot) + "/retry?request=" + crypto.randomUUID(), project), "POST");
      setSettled(false);
      status.reload();
      onChanged();
    } catch (error) {
      toast(message(error), "critical");
    } finally {
      setRetryingPost(false);
    }
  }
  const close = () => navigate({ page: "tasks", id: "" });

  async function send(command: Command) {
    setPending((p) => ({ ...p, [command]: true }));
    // Running a task holds the request open until the task ends, so progress is refreshed early.
    const early = window.setTimeout(() => {
      status.reload();
      onChanged();
    }, 1200);
    try {
      const reply = await api<TaskStatus>(
        scoped(path + "/" + command, project),
        "POST",
      );
      if (command === "pause") toast("已请求暂停");
      if (command === "cancel") {
        if (reply.status === "cancelled") toast("任务已取消");
        else if (taskGroup(reply.status, reply.scheduler) === "settled")
          toast("任务在取消前已经结束", "warning");
        else {
          // A running stage only receives the request. Its worker stops some time later.
          setStopping(true);
          toast("已请求取消，运行中的阶段尚未停止", "warning");
        }
      }
    } catch (e) {
      toast(message(e), "critical");
    } finally {
      window.clearTimeout(early);
      setPending((p) => ({ ...p, [command]: false }));
      status.reload();
      stages.reload();
      onChanged();
    }
  }

  // The controller reports a recorded cancel request, so it survives a reload or another device:
  // as a flag beside the state, and for a fixed repair also as the state itself.
  const cancelling =
    !settled &&
    (stopping || !!data?.cancel_requested || state === "cancel_requested");
  const display =
    cancelling && state === "running" ? "cancel_requested" : state;
  const info = statusInfo(display);
  // A request the planning model has not yet turned into a run.
  const queued =
    !!data && !data.mode && !data.scheduler && !row?.queue && !settled;
  const flow =
    data?.scheduler && data.scheduler !== "done" ? data.scheduler : state;
  // A cancel request is final: the controller takes no other command until the task has stopped.
  const commanded = !!data && !settled && !cancelling;
  const resumable = [
    "paused",
    "waiting_master",
    "waiting_policy",
    "waiting_worker",
    "waiting_budget",
    "worker_unavailable",
  ].includes(flow);
  const canResume = commanded && resumable;
  const canRun = commanded && (flow === "queued" || (queued && !resumable));
  const canPause =
    commanded &&
    [
      "queued",
      "running",
      "accepted",
      "prepare_started",
      "ready_for_review",
      "review_started",
    ].includes(flow);
  const canCancel =
    commanded && !["needs_reconciliation", "closing"].includes(flow);
  const created = toDate(row?.queue?.created);
  const listed = stages.data ?? data?.stages ?? [];
  const drive = data?.google_drive;
  const hasPostReviews = isDoc(result.data) && Array.isArray(result.data.post_reviews);
  const assignments = Object.entries(data?.assignments ?? {});
  const reason: Record<string, ReactNode> = {
    waiting_site: (
      <Notice
        tone="warning"
        action={
          <Button
            small
            onClick={() =>
              navigate({ page: "approvals", id: data?.site?.reference ?? "" })
            }
          >
            前往审批
          </Button>
        }
      >
        任务需要访问{" "}
        <strong className="break-all">
          {data?.site?.snapshot?.origin ?? "一个新网站"}
        </strong>
        ，批准后会从该网站继续；拒绝会结束任务。
      </Notice>
    ),
    dependency_failed: (
      <Notice tone="serious">
        前置任务未成功，下游任务已结束。
        {data?.failed_dependency && <code>{data.failed_dependency}</code>}
      </Notice>
    ),
    site_access_revoked: (
      <Notice tone="critical">网站授权已撤销，本次任务已结束。</Notice>
    ),
    site_access_unavailable: (
      <Notice tone="critical">
        项目浏览器配置已变化，本次任务已结束。请核对浏览器资源后再提交。
      </Notice>
    ),
    waiting_policy: (
      <Notice tone="warning">
        项目当前的数据策略不允许本任务继续调用模型。请联系项目管理员核对资料等级，策略调整后可恢复。
      </Notice>
    ),
    waiting_budget: (
      <Notice
        tone="warning"
        action={
          admin && (
            <Button small onClick={() => navigate({ page: "limits" })}>
              调整限额
            </Button>
          )
        }
      >
        已达项目限额（{limitLabel(data?.limit)}
        ）。额度恢复或调整限额后，点击“恢复”继续。
      </Notice>
    ),
    waiting_worker: (
      <Notice
        tone="warning"
        action={
          <Button small onClick={() => navigate({ page: "agents" })}>
            查看智能体
          </Button>
        }
      >
        当前没有符合条件的 Worker。Worker 就绪后点击“恢复”继续。
      </Notice>
    ),
    waiting_master: (
      <Notice
        tone="warning"
        action={
          <Button small onClick={() => navigate({ page: "models" })}>
            查看模型
          </Button>
        }
      >
        规划模型暂时不可用。模型恢复后点击“恢复”继续。
      </Notice>
    ),
    needs_reconciliation: (
      <Notice tone="critical">
        有外部动作的结果未能确认。请先人工核对实际结果，此状态下控制台不提供恢复操作。
      </Notice>
    ),
  };
  reason.worker_unavailable = reason.waiting_worker;
  const retry = (
    <Button small onClick={result.reload}>
      重试
    </Button>
  );

  return (
    <Panel
      label="任务详情"
      title={row?.objective || shortId(id, 16, 8)}
      badge={
        data && (
          <>
            <Status value={display} />
            <span className="chip">
              {queued ? "等待规划" : modeLabel(data.mode ?? row?.mode)}
            </span>
          </>
        )
      }
      onClose={close}
      footer={
        (canRun || canResume || canPause || canCancel) && (
          <>
            {canRun && (
              <Button
                variant={queued ? "default" : "primary"}
                busy={pending.run}
                onClick={() => void send("run")}
              >
                {queued ? "重新规划" : "立即运行"}
              </Button>
            )}
            {canResume && (
              <Button
                variant="primary"
                busy={pending.resume}
                onClick={() => void send("resume")}
              >
                恢复
              </Button>
            )}
            {canPause && (
              <Button busy={pending.pause} onClick={() => void send("pause")}>
                暂停
              </Button>
            )}
            {canCancel && (
              <Button
                variant="danger"
                busy={pending.cancel}
                className="ml-auto"
                onClick={() =>
                  void confirm({
                    title: "取消这个任务？",
                    body: "已完成的阶段会保留记录，未完成的工作不会继续。此操作不能撤销。",
                    action: "取消任务",
                    danger: true,
                  }).then((ok) => {
                    if (ok) void send("cancel");
                  })
                }
              >
                取消任务
              </Button>
            )}
          </>
        )
      }
    >
      {status.loading ? (
        <Loading />
      ) : !data ? (
        <Notice tone="critical">
          {status.error || "找不到这个任务，它可能属于其他项目。"}
        </Notice>
      ) : (
        <>
          {reason[state]}
          {cancelling && (
            <Notice tone="warning">
              已请求取消，任务尚未停止。运行中的阶段收到请求后才会结束，在状态变为“已取消”之前
              Worker 可能仍在工作。
            </Notice>
          )}
          {pending.run || pending.resume ? (
            <p className="hint flex items-center gap-2">
              <Icon name="spinner" />
              控制器正在执行这个任务，进度会自动更新。
            </p>
          ) : null}
          <KeyValue
            items={[
              ["任务 ID", <Copy value={id} />],
              [
                "请求 ID",
                data.request_id ? <Copy value={data.request_id} /> : "",
              ],
              [
                "创建时间",
                created ? `${clock(created)}（${relative(created, now)}）` : "",
              ],
              ["当前状态", info.label],
            ]}
          />
          {assignments.length > 0 && !hasPostReviews && (
            <Section title="角色分工">
              <KeyValue
                items={assignments.map(([role, worker]) => [
                  roleLabel(role),
                  typeof worker === "string" ? (
                    <span className="mono">{worker}</span>
                  ) : (
                    JSON.stringify(worker)
                  ),
                ])}
              />
            </Section>
          )}
          {stages.error && (
            <Notice
              tone="warning"
              action={
                <Button small onClick={stages.reload}>
                  重试
                </Button>
              }
            >
              阶段加载失败。{stages.error}
            </Notice>
          )}
          {listed.length > 0 && !hasPostReviews && (
            <Section title="执行进度">
              <Timeline stages={listed} />
            </Section>
          )}
          {data.feedback?.text && (
            <Section
              title={"修改意见 · " + stageLabel(data.feedback.stage ?? "")}
            >
              <p className="prose">{data.feedback.text}</p>
            </Section>
          )}
          {drive?.state && (
            <Section title="Google Drive 交付">
              {drive.review_status === "rejected" && (
                <p>审核失败 · 最终退稿归档</p>
              )}
              <p>{own(DRIVE, drive.state) ?? drive.state}</p>
              {drive.workspace_error && (
                <Notice tone="warning">{drive.workspace_error}</Notice>
              )}
              {drive.error && <p className="hint">{drive.error}</p>}
              <ul className="mt-1 grid gap-1">
                {(drive.files ?? []).map((file) => (
                  <li key={file.url ?? file.name}>
                    <a
                      className="text-accent-ink hover:underline"
                      href={file.url}
                      target="_blank"
                      rel="noreferrer"
                    >
                      {file.name ?? file.url}
                    </a>
                  </li>
                ))}
              </ul>
            </Section>
          )}
          {isDoc(result.data) && <Results result={result.data} retryPost={settled && !retryingPost && (!drive || drive.state === "uploaded") ? (slot) => void retryPost(slot) : undefined} />}
          {result.data === "unverified" && succeeded(state) && (
            <Notice tone="serious" action={retry}>
              控制器未能验证这个任务的成果（证据缺失或与记录不符），因此不展示。
            </Notice>
          )}
          {result.error && (
            <Notice tone="warning" role="alert" action={retry}>
              成果暂时读取不到：{result.error}
            </Notice>
          )}
          <RawData value={data} label="原始状态数据" />
        </>
      )}
    </Panel>
  );
}

export function Tasks() {
  const { api, project, route, navigate } = useApp();
  const now = useNow();
  const [filter, setFilter] = useState<"all" | TaskGroup>("all");
  const [query, setQuery] = useState("");
  const [staged, setStaged] = useState(true);
  const list = usePoll(
    "tasks:" + project,
    async (signal) => {
      let older = "";
      const tasks = await api<TaskRow[]>(
        scoped("/tasks", project),
        "GET",
        undefined,
        signal,
        (headers) => (older = headers.get("X-Tasks-Truncated") ?? ""),
      );
      return { tasks, older };
    },
    4000,
  );
  const listed = list.data?.tasks;
  const rows = useMemo(() => {
    // A request has no queue entry, and so no time, until it is planned. Those still waiting
    // are the newest work; those cancelled before planning are history.
    const all = listed ?? [];
    const unplanned = all.filter((row) => !row.queue);
    const waiting = (row: TaskRow) =>
      taskGroup(rowStatus(row), row.queue?.state) !== "settled";
    return [
      ...unplanned.filter(waiting),
      ...all
        .filter((row) => row.queue)
        .sort((a, b) => (b.queue?.created ?? 0) - (a.queue?.created ?? 0)),
      ...unplanned.filter((row) => !waiting(row)),
    ];
  }, [listed]);
  const counts = useMemo(() => {
    const total: Record<string, number> = { all: rows.length };
    for (const row of rows) {
      const group = taskGroup(rowStatus(row), row.queue?.state);
      total[group] = (total[group] ?? 0) + 1;
    }
    return total;
  }, [rows]);
  const needle = query.trim().toLowerCase();
  const older = olderHistory(list.data?.older ?? "");
  const shown = rows.filter(
    (row) =>
      (filter === "all" ||
        taskGroup(rowStatus(row), row.queue?.state) === filter) &&
      (!needle ||
        [row.objective, row._id, row.request_id].some((text) =>
          text?.toLowerCase().includes(needle),
        )),
  );
  const open = (id: string) => navigate({ page: "tasks", id });
  return (
    <Split
      detail={
        route.id ? (
          <TaskDetail
            key={route.id}
            id={route.id}
            row={rows.find((row) => row._id === route.id)}
            staged={staged}
            onUnstaged={() => setStaged(false)}
            onChanged={list.reload}
          />
        ) : null
      }
    >
      <Composer
        onSubmitted={(run, stayed) => {
          list.reload();
          // Planning is slow. A reader who has moved on keeps the page they chose.
          if (stayed) open(run);
        }}
      />
      <Card>
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line px-3 py-2">
          <Segmented
            label="按状态筛选"
            value={filter}
            onChange={setFilter}
            options={FILTERS.map((item) => ({
              ...item,
              count: counts[item.value] ?? 0,
            }))}
          />
          <input
            type="search"
            aria-label="搜索任务"
            placeholder="搜索任务内容或 ID"
            className="max-w-64"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
        <Loaded loading={list.loading} error={list.error} reload={list.reload}>
          {shown.length === 0 && !list.error && (
            <Empty
              title={rows.length ? "没有符合条件的任务" : "还没有任务"}
              hint={
                rows.length
                  ? "换一个筛选条件，或清空搜索。"
                  : "在上方写下要完成的事情并提交，进展会显示在这里。"
              }
              action={
                // The list holds open tasks and recent history; any task opens by its full ID.
                needle && (
                  <Button small onClick={() => open(query.trim())}>
                    按任务 ID 打开“{shortId(query.trim(), 16, 8)}”
                  </Button>
                )
              }
            />
          )}
          {shown.map((row) => {
            const created = toDate(row.queue?.created);
            return (
              <button
                key={row._id}
                type="button"
                className="row grid-cols-1 gap-1.5 sm:grid-cols-[9.5rem_minmax(0,1fr)_auto] sm:gap-3"
                aria-current={row._id === route.id ? "true" : undefined}
                onClick={() => open(row._id)}
              >
                <span>
                  <Status value={rowStatus(row)} />
                </span>
                <span className="grid min-w-0 gap-0.5">
                  <span className="truncate font-medium">
                    {row.objective || row.request_id || row._id}
                  </span>
                  <span className="hint truncate">
                    {flowLabel(row)} ·{" "}
                    <span className="mono">{shortId(row._id, 12, 6)}</span>
                  </span>
                </span>
                <span className="hint hidden whitespace-nowrap sm:block">
                  {created ? relative(created, now) : ""}
                </span>
              </button>
            );
          })}
          {older.length > 0 && (filter === "all" || filter === "settled") && (
            <p className="hint border-t border-line px-4 py-2.5">
              已结束的任务没有全部列出：
              {older
                .map((kind) => `${kind.label}只列出最近 ${kind.listed} 条`)
                .join("，")}
              。上方计数和搜索也只含列出的任务，更早的任务可在搜索框输入完整任务
              ID 打开。
            </p>
          )}
        </Loaded>
      </Card>
    </Split>
  );
}
