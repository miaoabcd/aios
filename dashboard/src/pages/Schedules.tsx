import { useState, type FormEvent } from "react";
import { message } from "../lib/api";
import { usePoll } from "../lib/hooks";
import { Button, Card, Empty, Loaded, useApp, useFeedback } from "../ui";

type Task = { objective: string; data_class: string; [key: string]: unknown };
type Spec = { local_time: string; timezone: string; task: Task };
type Schedule = {
  name: string;
  revision: string;
  spec: Spec;
  enabled: boolean;
  next_at: number | null;
  last: { day: string; status: string; run_id?: string; limit?: string } | null;
  paused_reason: string | null;
};
const labels: Record<string, string> = {
  submitted: "已提交",
  policy_denied: "项目资料策略拒绝",
  budget_denied: "项目额度不足",
  submission_refused: "提交未获受理",
  paused: "已暂停",
  restored: "备份恢复后暂停",
  access_revoked: "成员权限已收回",
  invalid_schedule: "配置已失效，请编辑后恢复",
};

function formatTime(seconds: number, zone: string) {
  const instant = new Date(seconds * 1000);
  try {
    return instant.toLocaleString("zh-CN", { timeZone: zone });
  } catch {
    return instant.toISOString();
  }
}

function defaults(): Spec {
  return {
    local_time: "09:00",
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
    task: { objective: "", data_class: "public" },
  };
}

export function Schedules() {
  const { project, api, navigate } = useApp();
  const { confirm, toast } = useFeedback();
  const [cursors, setCursors] = useState([""]);
  const [name, setName] = useState("");
  const [spec, setSpec] = useState(defaults);
  const [editing, setEditing] = useState("");
  const [busy, setBusy] = useState(false);
  const base = "/projects/" + encodeURIComponent(project) + "/schedules";
  const path =
    base + "?after=" + encodeURIComponent(cursors[cursors.length - 1]);
  const page = usePoll(path, (signal) =>
    api<{ items: Schedule[]; next: string | null }>(
      path,
      "GET",
      undefined,
      signal,
    ),
  );
  const url = (id: string) => base + "/" + encodeURIComponent(id);
  function reset() {
    setEditing("");
    setName("");
    setSpec(defaults());
  }
  async function save(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    try {
      await api(
        url(name) + (editing ? "?revision=" + editing : "?create_only=true"),
        "PUT",
        spec,
      );
      toast(editing ? "已保存定时任务" : "已创建定时任务");
      reset();
      setCursors([""]);
      page.reload();
    } catch (err) {
      toast(message(err), "critical");
    } finally {
      setBusy(false);
    }
  }
  async function change(row: Schedule, action: "pause" | "resume" | "delete") {
    if (
      action === "delete" &&
      !(await confirm({
        title: "删除定时任务 " + row.name + "？",
        body: "已提交的运行仍可在任务页查看。",
        action: "删除",
        danger: true,
      }))
    )
      return;
    setBusy(true);
    try {
      await api(
        url(row.name) +
          (action === "delete" ? "" : "/" + action) +
          "?revision=" +
          row.revision,
        action === "delete" ? "DELETE" : "POST",
      );
      if (action === "delete" && name === row.name) reset();
      page.reload();
    } catch (err) {
      toast(message(err), "critical");
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <Card title={editing ? "编辑每日任务" : "创建每日任务"}>
        <form className="grid gap-3" onSubmit={save}>
          <label className="field">
            计划名称
            <input
              required
              maxLength={128}
              pattern="[a-zA-Z0-9_\-][a-zA-Z0-9_.\-]*"
              placeholder="daily-report"
              disabled={Boolean(editing)}
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </label>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="field">
              每日提交时间
              <input
                type="time"
                required
                value={spec.local_time}
                onChange={(e) =>
                  setSpec({ ...spec, local_time: e.target.value })
                }
              />
            </label>
            <label className="field">
              时区
              <input
                required
                placeholder="Asia/Shanghai"
                value={spec.timezone}
                onChange={(e) => setSpec({ ...spec, timezone: e.target.value })}
              />
            </label>
          </div>
          <label className="field">
            任务说明
            <textarea
              required
              maxLength={8192}
              value={spec.task.objective}
              onChange={(e) =>
                setSpec({
                  ...spec,
                  task: { ...spec.task, objective: e.target.value },
                })
              }
            />
          </label>
          <label className="field">
            资料等级
            <select
              value={spec.task.data_class}
              onChange={(e) =>
                setSpec({
                  ...spec,
                  task: { ...spec.task, data_class: e.target.value },
                })
              }
            >
              <option value="public">公开</option>
              <option value="internal">内部</option>
              <option value="restricted">受限</option>
            </select>
          </label>
          <div className="flex gap-2">
            <Button type="submit" variant="primary" busy={busy}>
              {editing ? "保存" : "创建"}
            </Button>
            {editing && (
              <Button disabled={busy} onClick={reset}>
                取消编辑
              </Button>
            )}
          </div>
        </form>
      </Card>
      <Card title="我的定时任务">
        <Loaded loading={page.loading} error={page.error} reload={page.reload}>
          {!page.data?.items.length && <Empty title="本页暂无定时任务" />}
          <ul className="grid gap-3">
            {page.data?.items.map((row) => (
              <li
                key={row.name}
                className="grid gap-2 border-b border-line py-3"
              >
                <strong>{row.name}</strong>
                <p className="whitespace-pre-wrap break-words">
                  {row.spec?.task?.objective}
                </p>
                <p>
                  每天 {row.spec?.local_time} · {row.spec?.timezone} ·{" "}
                  {row.spec?.task?.data_class}
                </p>
                <p>
                  {row.next_at
                    ? "下次提交 " +
                      formatTime(row.next_at, row.spec?.timezone ?? "UTC")
                    : (labels[row.paused_reason ?? "paused"] ?? "已暂停")}
                </p>
                {row.last && (
                  <p>
                    上次 {row.last.day} ·{" "}
                    {labels[row.last.status] ?? row.last.status}
                    {row.last.run_id && (
                      <Button
                        onClick={() =>
                          navigate({ page: "tasks", id: row.last!.run_id! })
                        }
                      >
                        查看任务与成果
                      </Button>
                    )}
                  </p>
                )}
                <div className="flex gap-2">
                  <Button
                    disabled={busy}
                    onClick={() => {
                      setEditing(row.revision);
                      setName(row.name);
                      const initial = defaults();
                      setSpec({
                        ...initial,
                        ...row.spec,
                        task: { ...initial.task, ...row.spec?.task },
                      });
                    }}
                  >
                    编辑
                  </Button>
                  <Button
                    disabled={busy}
                    onClick={() =>
                      void change(row, row.enabled ? "pause" : "resume")
                    }
                  >
                    {row.enabled ? "暂停" : "恢复"}
                  </Button>
                  <Button
                    disabled={busy}
                    onClick={() => void change(row, "delete")}
                  >
                    删除
                  </Button>
                </div>
              </li>
            ))}
          </ul>
          <div className="flex gap-2">
            {cursors.length > 1 && (
              <Button onClick={() => setCursors(cursors.slice(0, -1))}>
                上一页
              </Button>
            )}
            {page.data?.next && (
              <Button
                onClick={() => setCursors([...cursors, page.data!.next!])}
              >
                下一页
              </Button>
            )}
          </div>
        </Loaded>
      </Card>
    </>
  );
}
