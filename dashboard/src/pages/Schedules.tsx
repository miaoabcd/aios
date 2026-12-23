import { useState, type FormEvent } from "react";
import { message } from "../lib/api";
import { usePoll } from "../lib/hooks";
import { Button, Card, Empty, Loaded, useApp, useFeedback } from "../ui";

type Task = { objective: string; data_class: string; deliverable_kind?: string; [key: string]: unknown };
type Research = { worker?: string; skill: string; sha256: string; days: number; pool_size: number };
type Spec = { pitch_research?: Research | null; candidate_count?: number; candidate_language?: string | null; issue_label?: string | null; weekly_selection?: boolean; product?: string | null; local_time: string; timezone: string; weekdays?: number[] | null; topic?: string | null; task: Task };
const days = [1, 2, 3, 4, 5, 6, 7];
const dayLabel = (n: number) => "周" + "一二三四五六日"[n - 1];
function executionDays(value: Spec["weekdays"]): number[] {
  return Array.isArray(value) && value.length > 0 && value.every(d => days.includes(d)) ? value : days;
}
function frequency(value: Spec["weekdays"]) {
  const selected = executionDays(value);
  return selected.length === 7 ? "每天" : selected.map(dayLabel).join("、");
}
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
  weekly_selection: "已安排本周选题",
  awaiting_topic: "待设置主题",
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
  const { project, admin, api, navigate } = useApp();
  const { confirm, toast } = useFeedback();
  const [cursors, setCursors] = useState([""]);
  const [name, setName] = useState("");
  const [spec, setSpec] = useState(defaults);
  const [editing, setEditing] = useState("");
  const [shared, setShared] = useState(false);
  const [busy, setBusy] = useState(false);
  const base = "/projects/" + encodeURIComponent(project) + "/schedules";
  const productsPath = "/projects/" + encodeURIComponent(project) + "/products";
  const products = usePoll(productsPath, signal => api<{products: {names: string[]}[]}>(productsPath, "GET", undefined, signal), 30000);
  const skillsPath = "/projects/" + encodeURIComponent(project) + "/skills";
  const skills = usePoll(spec.weekly_selection ? skillsPath : "", signal =>
    api<{installed: {name: string; sha256: string}[]}>(skillsPath, "GET", undefined, signal), 30000);
  const research = spec.pitch_research;
  const researchKey = research ? research.skill + "/" + research.sha256 : "";
  const installed = skills.data?.installed ?? [];
  const scope = shared ? "&shared=true" : "";
  const path =
    base + "?after=" + encodeURIComponent(cursors[cursors.length - 1]) + scope;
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
        url(name) + (editing ? "?revision=" + editing : "?create_only=true") + scope,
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
          row.revision + scope,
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
      {admin && <label className="field">计划范围
        <select disabled={busy} value={shared ? "shared" : "personal"} onChange={e => {
          reset(); setCursors([""]); setShared(e.target.value === "shared");
        }}>
          <option value="personal">我的计划</option><option value="shared">项目共享计划</option>
        </select>
      </label>}
      {(!shared || editing) && <Card title={editing ? "编辑定时任务" : "创建定时任务"}>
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
              提交时间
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
          <fieldset>
            <legend>执行日</legend>
            <div className="flex flex-wrap gap-3">
              {days.map(day => {
                const selected = executionDays(spec.weekdays);
                return <label key={day}>
                  <input type="checkbox" checked={selected.includes(day)}
                    disabled={selected.length === 1 && selected[0] === day}
                    onChange={e => {
                      const chosen = e.target.checked ? [...selected, day].sort() : selected.filter(d => d !== day);
                      setSpec({ ...spec, weekdays: chosen.length === 7 ? null : chosen });
                    }} /> {dayLabel(day)}
                </label>;
              })}
            </div>
          </fieldset>
          <label>
            <input type="checkbox" checked={typeof spec.topic === "string"}
              onChange={e => setSpec({ ...spec, topic: e.target.checked ? "" : null, weekly_selection: false,
                candidate_count: undefined, candidate_language: undefined, issue_label: undefined, pitch_research: null })} /> 共享主题计划
          </label>
          {typeof spec.topic === "string" && (
            <label className="field">
              共享主题（留空停用）
              <textarea value={spec.topic} maxLength={4096}
                onChange={e => setSpec({ ...spec, topic: e.target.value })} />
            </label>
          )}
          {typeof spec.topic === "string" && <label>
            <input type="checkbox" checked={!!spec.weekly_selection}
              onChange={e => setSpec({ ...spec, weekly_selection: e.target.checked, candidate_count: undefined,
                candidate_language: undefined, issue_label: undefined, pitch_research: null })} /> 每周先由成员选题（选择一个执行日和一个项目成品）
          </label>}
          {spec.weekly_selection && <div className="grid gap-3 sm:grid-cols-3">
            <label className="field">每期候选数
              <input type="number" required min={2} max={8} value={spec.candidate_count ?? 3}
                onChange={e => setSpec({ ...spec, candidate_count: Number(e.target.value) })} />
            </label>
            <label className="field">候选语言（默认跟随主题）
              <input maxLength={64} value={spec.candidate_language ?? ""}
                onChange={e => setSpec({ ...spec, candidate_language: e.target.value || null })} />
            </label>
            <label className="field">文章期号前缀（可选）
              <input maxLength={40} value={spec.issue_label ?? ""}
                onChange={e => setSpec({ ...spec, issue_label: e.target.value || null })} />
            </label>
          </div>}
          {spec.weekly_selection && <fieldset className="grid gap-3">
            <label className="field">选题前调研技能
              <select value={researchKey} onChange={e => {
                const skill = installed.find(s => s.name + "/" + s.sha256 === e.target.value);
                setSpec({ ...spec, pitch_research: skill ? {
                  skill: skill.name, sha256: skill.sha256, worker: research?.worker, days: research?.days ?? 7, pool_size: research?.pool_size ?? 10
                } : null });
              }}>
                <option value="">跳过调研，直接策划候选题</option>
                {research && !installed.some(s => s.name + "/" + s.sha256 === researchKey) &&
                  <option value={researchKey}>{research.skill}（{skills.loading ? "核对中" : "请检查已绑定版本"}）</option>}
                {installed.map(s => <option key={s.name} value={s.name + "/" + s.sha256}>{s.name} · {s.sha256.slice(0, 8)}</option>)}
              </select>
            </label>
            {skills.error && <p role="alert">{skills.error}</p>}
            {research && <>
              <label className="field">独立调研 Worker（可选）
                <input value={research.worker ?? ""} placeholder="留空由撰稿人调研" maxLength={128}
                  onChange={e => setSpec({ ...spec, pitch_research: { ...research, worker: e.target.value.trim() || undefined } })} />
              </label>
              <p>填写写作团队以外的项目 Worker ID，须支持浏览器和公开资料。独立调研使用单独的临时浏览器，可以与写作同时进行。网站权限不变。</p>
              <div className="grid gap-3 sm:grid-cols-2">
                <label className="field">回溯天数
                  <input type="number" min={1} max={31} required value={research.days}
                    onChange={e => setSpec({ ...spec, pitch_research: { ...research, days: Number(e.target.value) } })} />
                </label>
                <label className="field">调研目标事件数
                  <input type="number" min={spec.candidate_count ?? 3} max={15} required value={research.pool_size}
                    onChange={e => setSpec({ ...spec, pitch_research: { ...research, pool_size: Number(e.target.value) } })} />
                </label>
              </div>
            </>}
          </fieldset>}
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
          {Boolean(products.data?.products.length || spec.product) && <label className="field">
            项目成品
            <select value={spec.product || ""} onChange={e => setSpec({ ...spec, product: e.target.value || null,
              task: { ...spec.task, deliverable_kind: e.target.value ? "files" : "none" } })}>
              <option value="">无</option>
              {Array.from(new Set([...(products.data?.products.map(p => p.names[0]) ?? []), ...(spec.product ? [spec.product] : [])])).map(n => <option key={n}>{n}</option>)}
            </select>
          </label>}
          <label className="field">
            项目交付物
            <select disabled={Boolean(spec.product)} value={spec.task.deliverable_kind ?? "none"} onChange={(e) => setSpec({ ...spec, task: { ...spec.task, deliverable_kind: e.target.value } })}>
              <option value="none">无，仅回复</option>
              <option value="files">最终文件（已绑定时上传 Drive）</option>
              <option value="report">独立文字报告（Markdown）</option>
            </select>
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
      </Card>}
      <Card title={shared ? "项目共享定时任务" : "我的定时任务"}>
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
                  {frequency(row.spec?.weekdays)} {row.spec?.local_time} · {row.spec?.timezone} ·{" "}
                  {row.spec?.task?.data_class}
                </p>
                {row.spec?.pitch_research && <p>选题前由 {row.spec.pitch_research.worker ?? "撰稿人"} 使用 {row.spec.pitch_research.skill} 调研近 {row.spec.pitch_research.days} 天的事件，目标 {row.spec.pitch_research.pool_size} 件。</p>}
                {row.spec?.weekly_selection && <p>每期 {row.spec.candidate_count ?? 3} 个候选，成员选定后执行。在 Telegram 用 /pitches 查看。</p>}
                {row.spec?.topic && <p className="whitespace-pre-wrap break-words">主题：{row.spec.topic}</p>}
                <p>
                  {row.next_at
                    ? (row.spec?.weekly_selection ? "下次选题 " : "下次提交 ") +
                      formatTime(row.next_at, row.spec?.timezone ?? "UTC")
                    : (labels[row.paused_reason ?? "paused"] ?? "已暂停")}
                </p>
                {row.last && (
                  <p>
                    上次 {row.last.day} ·{" "}
                    {labels[row.last.status] ?? row.last.status}
                    {!shared && row.last.run_id && (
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
                        weekdays: executionDays(row.spec?.weekdays).length === 7 ? null : row.spec.weekdays,
                        task: { ...initial.task, ...row.spec?.task },
                      });
                    }}
                  >
                    编辑
                  </Button>
                  <Button
                    disabled={busy || row.spec?.topic === ""}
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
