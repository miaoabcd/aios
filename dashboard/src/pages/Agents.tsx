import { scoped } from "../lib/api";
import { usePoll } from "../lib/hooks";
import { roleLabel } from "../lib/text";
import {
  Card,
  DataTable,
  Empty,
  Icon,
  Loaded,
  Status,
  cx,
  useApp,
  type Column,
} from "../ui";

type Agent = {
  agent_id: string;
  engine?: string;
  model?: string | null;
  effort?: string | null;
  roles?: string[];
  eligible_roles?: string[];
  health?: string;
  available_slots?: number;
  max_concurrent?: number;
  quota_status?: string;
  remaining_calls?: number;
};

const COLUMNS: Column<Agent>[] = [
  {
    title: "Worker",
    cell: (row) => (
      <div className="grid gap-0.5">
        <span className="mono font-medium">{row.agent_id}</span>
        <span className="hint">
          {[
            row.engine,
            row.model || "Worker 默认模型",
            row.effort && `effort ${row.effort}`,
          ]
            .filter(Boolean)
            .join(" · ")}
        </span>
      </div>
    ),
  },
  { title: "状态", cell: (row) => <Status value={row.health} /> },
  {
    title: "角色",
    className: "wrap",
    cell: (row) => (
      <div className="flex flex-wrap gap-1.5">
        {(row.roles ?? []).map((role) => {
          const ready = row.eligible_roles?.includes(role);
          return (
            <span
              key={role}
              className={cx("chip gap-1", ready && "chip-on")}
              title={ready ? "已验证，可分配任务" : "尚未验证"}
            >
              {ready && <Icon name="check" size={11} />}
              {roleLabel(role)}
            </span>
          );
        })}
      </div>
    ),
  },
  {
    title: "空闲并发",
    cell: (row) =>
      row.available_slots == null
        ? ""
        : `${row.available_slots} / ${row.max_concurrent ?? "?"}`,
  },
  {
    title: "今日剩余调用",
    cell: (row) =>
      row.quota_status === "exhausted" ? (
        <Status value="exhausted" />
      ) : (
        (row.remaining_calls ?? "").toLocaleString()
      ),
  },
];

export function Agents() {
  const { api, project } = useApp();
  const list = usePoll(
    "agents:" + project,
    (signal) =>
      api<Agent[]>(scoped("/agents", project), "GET", undefined, signal),
    8000,
  );
  const rows = list.data ?? [];
  return (
    <Card>
      <Loaded loading={list.loading} error={list.error} reload={list.reload}>
        {rows.length === 0 && !list.error ? (
          <Empty
            title="此项目没有可用的 Worker"
            hint="管理员可以在“项目 Worker”中选择实例、模型和推理强度。"
          />
        ) : (
          <>
            <DataTable label="智能体" columns={COLUMNS} rows={rows} />
            <p className="hint border-t border-line px-4 py-2.5">
              带 ✓
              的角色已通过验证，可以分配任务；其余角色要等验证通过后才会参与分工。
            </p>
          </>
        )}
      </Loaded>
    </Card>
  );
}
