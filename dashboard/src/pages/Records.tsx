import { useEffect, useMemo, useState } from "react";
import { ApiError, scoped } from "../lib/api";
import { useNow, usePoll } from "../lib/hooks";
import {
  clock,
  own,
  relative,
  roleLabel,
  stageLabel,
  toDate,
} from "../lib/text";
import {
  Badge,
  Card,
  DataTable,
  Empty,
  Loaded,
  Loading,
  Notice,
  Segmented,
  Status,
  TaskLink,
  useApp,
  type Column,
} from "../ui";

type Doc = Record<string, unknown>;
const text = (value: unknown) => (value == null ? "" : String(value));

function Listing<T>({
  path,
  label,
  columns,
  empty,
  hint,
  interval = 6000,
}: {
  path: string;
  label: string;
  columns: Column<T>[];
  empty: string;
  hint: string;
  interval?: number;
}) {
  const { api, project } = useApp();
  const list = usePoll(
    path + ":" + project,
    (signal) => api<T[]>(scoped(path, project), "GET", undefined, signal),
    interval,
  );
  const rows = list.data ?? [];
  return (
    <Card>
      <Loaded loading={list.loading} error={list.error} reload={list.reload}>
        {rows.length === 0 && !list.error ? (
          <Empty title={empty} hint={hint} />
        ) : (
          <DataTable label={label} columns={columns} rows={rows} />
        )}
      </Loaded>
    </Card>
  );
}

export function Sessions() {
  return (
    <Listing<Doc>
      path="/sessions"
      label="会话"
      empty="没有进行中的 Worker 会话"
      hint="任务运行时，每个角色与 Worker 的会话会显示在这里。"
      columns={[
        { title: "角色", cell: (row) => roleLabel(row.role) },
        {
          title: "Worker",
          cell: (row) => <span className="mono">{text(row.worker)}</span>,
        },
        { title: "任务", cell: (row) => <TaskLink run={row.run_id} /> },
        { title: "租约令牌", cell: (row) => text(row.fence) },
      ]}
    />
  );
}

export function Publications() {
  return (
    <Listing<Doc>
      path="/publications"
      label="发布记录"
      interval={15000}
      empty="还没有发布记录"
      hint="草稿经过复核、审批并发布后，会在这里留下记录。"
      columns={[
        {
          title: "账号",
          cell: (row) => <span className="mono">{text(row.account_id)}</span>,
        },
        {
          title: "外部帖子 ID",
          cell: (row) => (
            <span className="mono">{text(row.external_post_id)}</span>
          ),
        },
        {
          title: "发布时间",
          cell: (row) => {
            const at = toDate(row.published_at);
            return at ? clock(at) : text(row.published_at);
          },
        },
        {
          title: "记录 ID",
          cell: (row) => <span className="mono">{text(row._id)}</span>,
        },
      ]}
    />
  );
}

type UsageRow = {
  source: "master" | "worker";
  run_id?: string;
  selection_reason?: string;
  profile?: string;
  tokens?: unknown;
  status?: string;
  state?: string;
  stage?: string;
  duration?: number;
  quota_group?: string;
  evidence?: { worker_id?: string; engine?: string; role?: string };
};

type Totals = {
  calls: number;
  tokens: number;
  unreported: number;
  stages: number;
};

function tokenCount(tokens: unknown): number | null {
  if (typeof tokens === "number") return tokens;
  if (typeof tokens !== "object" || tokens === null) return null;
  const values = Object.values(tokens).filter((v) => typeof v === "number");
  return values.length ? values.reduce((a, b) => a + b, 0) : null;
}

export function Usage() {
  const { api, project } = useApp();
  const list = usePoll(
    "usage:" + project,
    (signal) =>
      api<UsageRow[]>(scoped("/usage", project), "GET", undefined, signal),
    10000,
  );
  const [summarised, setSummarised] = useState(true);
  const summary = usePoll(
    summarised ? "usage-summary:" + project : "",
    (signal) =>
      api<Totals>(
        scoped("/usage/summary", project),
        "GET",
        undefined,
        signal,
      ).catch((e) => {
        // A controller started before this endpoint existed can only supply the listed rows.
        if (e instanceof ApiError && [404, 405].includes(e.status))
          setSummarised(false);
        return null;
      }),
    10000,
  );
  const rows = list.data ?? [];
  const listed = useMemo(() => {
    const master = rows.filter((row) => row.source === "master");
    const reported = master
      .map((row) => tokenCount(row.tokens))
      .filter((count) => count !== null);
    return {
      calls: master.length,
      stages: rows.length - master.length,
      tokens: reported.reduce((sum, count) => sum + count, 0),
      unreported: master.length - reported.length,
    };
  }, [rows]);
  // The list holds only the latest rows, so project totals come from the controller's own count.
  const whole = summary.data ?? null;
  const awaited = summarised && summary.data === undefined;
  const totals = whole ?? listed;
  // A call that reported no count is unknown usage, never zero.
  const tokens: [string, string] =
    totals.unreported === 0
      ? [totals.tokens.toLocaleString(), ""]
      : totals.unreported === totals.calls
        ? ["未上报", `${totals.unreported} 次调用均未上报 Token`]
        : [
            totals.tokens.toLocaleString(),
            `已上报部分的合计；另有 ${totals.unreported} 次调用未上报，实际用量更高`,
          ];
  const partial =
    whole !== null &&
    (listed.calls < whole.calls || listed.stages < whole.stages);
  return (
    <Loaded
      loading={list.loading || awaited}
      error={list.error}
      reload={list.reload}
    >
      <div className="grid gap-3 sm:grid-cols-3">
        {(
          [
            ["规划模型调用", totals.calls.toLocaleString(), ""],
            ["规划模型 Token", ...tokens],
            ["Worker 阶段", totals.stages.toLocaleString(), ""],
          ] as const
        ).map(([label, value, note]) => (
          <div key={label} className="card grid content-start gap-1 p-4">
            <span className="hint">{label}</span>
            <span className="text-2xl font-semibold">{value}</span>
            {note && <span className="hint">{note}</span>}
          </div>
        ))}
      </div>
      {!whole && rows.length > 0 && (
        <p className="hint">
          合计只按下方列出的明细计算。明细有条数上限，记录较多时合计会低于项目的实际用量。
        </p>
      )}
      <Card>
        {rows.length === 0 ? (
          <Empty
            title="还没有用量记录"
            hint="任务运行后，规划模型的调用和各阶段的 Worker 会列在这里。"
          />
        ) : (
          <>
            <DataTable<UsageRow>
              label="用量"
              rows={rows}
              columns={[
                {
                  title: "来源",
                  cell: (row) =>
                    row.source === "master" ? "规划模型" : "Worker",
                },
                {
                  title: "任务",
                  cell: (row) =>
                    // A probe checks a model for the project and belongs to no task.
                    row.selection_reason === "health probe" ? (
                      "模型验证"
                    ) : (
                      <TaskLink run={row.run_id} />
                    ),
                },
                {
                  title: "执行者",
                  cell: (row) => (
                    <span className="mono">
                      {row.source === "master"
                        ? text(row.profile)
                        : [row.evidence?.worker_id, row.evidence?.engine]
                            .filter(Boolean)
                            .join(" · ")}
                    </span>
                  ),
                },
                {
                  title: "阶段",
                  cell: (row) =>
                    row.stage
                      ? stageLabel(row.stage)
                      : row.quota_group
                        ? "额度组 " + row.quota_group
                        : "",
                },
                {
                  title: "Token",
                  cell: (row) =>
                    tokenCount(row.tokens)?.toLocaleString() ?? (
                      <span className="hint">未上报</span>
                    ),
                },
                {
                  title: "耗时",
                  cell: (row) =>
                    typeof row.duration === "number"
                      ? row.duration.toFixed(1) + " 秒"
                      : "",
                },
                {
                  title: "状态",
                  cell: (row) => <Status value={row.status ?? row.state} />,
                },
              ]}
            />
            <p className="hint border-t border-line px-4 py-2.5">
              {partial &&
                `明细只列出最近的 ${listed.calls.toLocaleString()} 次调用和 ${listed.stages.toLocaleString()} 个阶段，上方合计包含当前主体在该项目的全部任务及由项目预算支付的模型探测。`}
              Worker 阶段没有 Token 记录，这里只统计阶段数。
            </p>
          </>
        )}
      </Card>
    </Loaded>
  );
}

type EventRow = {
  source: string;
  run_id?: string;
  stage?: string;
  state?: string;
  account_id?: string;
  operation?: string;
  result?: string;
  created_at?: unknown;
  reference?: string;
  status?: string;
};
const SOURCES: Record<string, string> = {
  executions: "阶段执行",
  approvals: "审批",
  platform_actions: "发布动作",
  account_audit_logs: "账号审计",
};

export function Events({ token }: { token: string }) {
  const { project } = useApp();
  const now = useNow();
  const [rows, setRows] = useState<EventRow[] | null>(null);
  const [live, setLive] = useState(false);
  const [filter, setFilter] = useState("all");
  useEffect(() => {
    const control = new AbortController();
    let retry: number | undefined;
    async function watch() {
      let failed = true;
      try {
        const response = await fetch(scoped("/events/stream", project), {
          headers: { Authorization: "Bearer " + token },
          signal: control.signal,
        });
        if (!response.ok || !response.body) throw Error("事件流不可用");
        const stream = response.body
          .pipeThrough(new TextDecoderStream())
          .getReader();
        let pending = "";
        for (;;) {
          const { done, value } = await stream.read();
          if (done) {
            failed = false;
            break;
          }
          pending += value;
          let end;
          while ((end = pending.indexOf("\n\n")) >= 0) {
            const line = pending.slice(0, end);
            pending = pending.slice(end + 2);
            if (line.startsWith("data: ")) {
              setRows(JSON.parse(line.slice(6)) as EventRow[]);
              setLive(true);
            }
          }
        }
      } catch {
        // Reconnect below; the indicator tells the operator the list may be stale.
      }
      if (control.signal.aborted) return;
      // A stream that ended normally is simply reopened; only a failure is worth a warning.
      if (failed) setLive(false);
      retry = window.setTimeout(watch, 2000);
    }
    void watch();
    return () => {
      control.abort();
      window.clearTimeout(retry);
    };
  }, [project, token]);
  const shown = (rows ?? []).filter(
    (row) => filter === "all" || row.source === filter,
  );
  return (
    <Card>
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line px-3 py-2">
        <Segmented
          label="按类型筛选"
          value={filter}
          onChange={setFilter}
          options={[
            { value: "all", label: "全部" },
            ...Object.entries(SOURCES).map(([value, label]) => ({
              value,
              label,
            })),
          ]}
        />
        <Badge tone={live ? "good" : "warning"}>
          {live ? "实时更新" : "正在重新连接"}
        </Badge>
      </div>
      {rows === null ? (
        <Loading label="正在连接事件流…" />
      ) : shown.length === 0 ? (
        <Empty
          title="没有事件"
          hint="任务阶段、审批、发布动作和账号操作发生时，会实时出现在这里。"
        />
      ) : (
        <DataTable<EventRow>
          label="事件"
          rows={shown}
          columns={[
            {
              title: "类型",
              cell: (row) => own(SOURCES, row.source) ?? row.source,
            },
            {
              title: "对象",
              cell: (row) =>
                row.stage ? (
                  stageLabel(row.stage)
                ) : (
                  <span className="mono break-all">
                    {row.reference ??
                      [row.account_id, row.operation]
                        .filter(Boolean)
                        .join(" · ")}
                  </span>
                ),
            },
            {
              title: "状态",
              cell: (row) => (
                <Status value={row.state ?? row.status ?? row.result} />
              ),
            },
            { title: "任务", cell: (row) => <TaskLink run={row.run_id} /> },
            {
              title: "时间",
              cell: (row) => {
                const at = toDate(row.created_at);
                return at ? (
                  <span title={clock(at)}>{relative(at, now)}</span>
                ) : (
                  ""
                );
              },
            },
          ]}
        />
      )}
      {!live && rows !== null && (
        <div className="border-t border-line p-3">
          <Notice tone="warning">
            事件流已断开，列表可能不是最新的，正在自动重连。
          </Notice>
        </div>
      )}
    </Card>
  );
}
