import { useEffect, useState } from "react";
import { message as describe, type Api } from "../lib/api";
import { Button, Card, Loading, Meter } from "../ui";

type Limits = {
  daily_calls: bigint | null;
  daily_events: bigint | null;
  disk_bytes: bigint | null;
};
type View = {
  configured: boolean;
  limits: Limits;
  calls: bigint;
  events: bigint;
  day_utc: string;
};
const units = { GiB: 1073741824n, MiB: 1048576n, B: 1n };
type Unit = keyof typeof units;
const max = 2n ** 63n - 1n;

function quantity(text: string, label: string, scale = 1n, minimum = 0n) {
  if (!text.trim()) return null;
  if (!/^\d+$/.test(text.trim())) throw Error(label + "须填写整数");
  const value = BigInt(text.trim()) * scale;
  if (value < minimum || value > max)
    throw Error(label + (value < minimum ? "须大于零" : "超出支持的整数范围"));
  return value;
}

function Used({
  label,
  used,
  limit,
}: {
  label: string;
  used: bigint;
  limit: bigint | null;
}) {
  return (
    <div className="grid gap-1.5">
      <div className="flex items-baseline justify-between gap-2">
        <span className="hint">{label}</span>
        <span>
          <strong className="text-base font-semibold">{String(used)}</strong>
          <span className="hint">
            {" "}
            / {limit === null ? "不限额" : String(limit)}
          </span>
        </span>
      </div>
      {limit !== null && (
        <Meter label={label} value={Number(used)} max={Number(limit)} />
      )}
    </div>
  );
}

export function ProjectLimits({ project, api }: { project: string; api: Api }) {
  const path = "/projects/" + encodeURIComponent(project) + "/limits";
  const [view, setView] = useState<View | null>(null);
  const [calls, setCalls] = useState(""),
    [events, setEvents] = useState("");
  const [disk, setDisk] = useState(""),
    [unit, setUnit] = useState<Unit>("GiB");
  const [saving, setSaving] = useState(false),
    [reload, setReload] = useState(0);
  const [error, setError] = useState(""),
    [message, setMessage] = useState("");

  function display(value: View) {
    const bytes = value.limits.disk_bytes;
    const sizeUnit =
      bytes === null || bytes % units.GiB === 0n
        ? "GiB"
        : bytes % units.MiB === 0n
          ? "MiB"
          : "B";
    setView(value);
    setCalls(value.limits.daily_calls?.toString() ?? "");
    setEvents(value.limits.daily_events?.toString() ?? "");
    setUnit(sizeUnit);
    setDisk(bytes === null ? "" : String(bytes / units[sizeUnit]));
  }

  useEffect(() => {
    const controller = new AbortController();
    setView(null);
    setError("");
    setMessage("");
    api<View>(path, "GET", undefined, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) display(value);
      })
      .catch((err) => {
        if (!controller.signal.aborted) setError(describe(err));
      });
    return () => controller.abort();
  }, [api, path, reload]);

  async function save() {
    setError("");
    setMessage("");
    setSaving(true);
    try {
      const limits: Limits = {
        daily_calls: quantity(calls, "每日调用上限"),
        daily_events: quantity(events, "每日事件上限"),
        disk_bytes: quantity(disk, "磁盘上限", units[unit], 1n),
      };
      display(await api<View>(path, "PUT", limits));
      setMessage("项目限额已保存");
    } catch (err) {
      setError(describe(err));
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      {view?.configured && (
        <Card title={`当日用量（${view.day_utc} UTC）`}>
          <div className="grid gap-5 p-4 sm:grid-cols-2">
            <Used
              label="调用（次）"
              used={view.calls}
              limit={view.limits.daily_calls}
            />
            <Used
              label="事件（个）"
              used={view.events}
              limit={view.limits.daily_events}
            />
          </div>
        </Card>
      )}
      <Card>
        {view ? (
          <form
            className="grid gap-4 p-4"
            onChange={() => {
              setError("");
              setMessage("");
            }}
            onSubmit={(e) => {
              e.preventDefault();
              void save();
            }}
          >
            <p className="text-ink-2">
              每一项留空即为不限额。每日调用和事件按 UTC 自然日计算，填 0
              可暂停新增调用或事件。
            </p>
            <fieldset
              disabled={saving}
              className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3"
            >
              <label className="field content-start">
                每日调用上限
                <input
                  inputMode="numeric"
                  value={calls}
                  onChange={(e) => setCalls(e.target.value)}
                  placeholder="不限额"
                />
              </label>
              <label className="field content-start">
                每日事件上限
                <input
                  inputMode="numeric"
                  value={events}
                  onChange={(e) => setEvents(e.target.value)}
                  placeholder="不限额"
                />
              </label>
              <div className="grid content-start gap-1.5">
                <div className="grid grid-cols-[minmax(0,1fr)_7rem] gap-2">
                  <label className="field">
                    磁盘上限
                    <input
                      inputMode="numeric"
                      value={disk}
                      onChange={(e) => setDisk(e.target.value)}
                      placeholder="不限额"
                    />
                  </label>
                  <label className="field">
                    磁盘单位
                    <select
                      value={unit}
                      onChange={(e) => setUnit(e.target.value as Unit)}
                    >
                      <option>GiB</option>
                      <option>MiB</option>
                      <option value="B">字节</option>
                    </select>
                  </label>
                </div>
                <p className="hint">
                  启用磁盘上限前，需将项目工作区和成果目录放在容量符合上限的专用挂载卷上。
                </p>
              </div>
            </fieldset>
            <div className="flex flex-wrap items-center gap-2">
              <Button type="submit" variant="primary" busy={saving}>
                保存限额
              </Button>
              <Button
                disabled={saving || (!calls && !events && !disk)}
                onClick={() => {
                  setCalls("");
                  setEvents("");
                  setDisk("");
                  setError("");
                  setMessage("点击保存限额后，三项限额将全部解除。");
                }}
              >
                全部设为不限额
              </Button>
              <Button disabled={saving} onClick={() => setReload((n) => n + 1)}>
                重新加载
              </Button>
            </div>
          </form>
        ) : error ? (
          <div className="p-4">
            <Button onClick={() => setReload((n) => n + 1)}>重新加载</Button>
          </div>
        ) : (
          <Loading label="正在读取项目限额…" />
        )}
        {error && (
          <p role="alert" className="px-4 pb-4 text-danger-ink">
            {error}
          </p>
        )}
        {message && (
          <p role="status" className="px-4 pb-4 text-accent-ink">
            {message}
          </p>
        )}
      </Card>
    </>
  );
}
