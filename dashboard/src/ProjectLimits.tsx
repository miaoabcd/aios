import { useEffect, useState } from "react";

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
type Request = (
  path: string,
  method?: string,
  body?: unknown,
  signal?: AbortSignal,
) => Promise<View>;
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

export function ProjectLimits({
  project,
  api,
}: {
  project: string;
  api: Request;
}) {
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
    api(path, "GET", undefined, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) display(value);
      })
      .catch((err: Error) => {
        if (!controller.signal.aborted) setError(err.message);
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
      display(await api(path, "PUT", limits));
      setMessage("项目限额已保存");
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <section>
      {view ? (
        <form
          className="limits-form"
          onChange={() => {
            setError("");
            setMessage("");
          }}
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <p>
            每一项留空即为不限额。每日调用和事件按 UTC 自然日计算，填 0
            可暂停新增调用或事件。
          </p>
          <fieldset disabled={saving}>
            <label>
              每日调用上限
              <input
                inputMode="numeric"
                value={calls}
                onChange={(e) => setCalls(e.target.value)}
                placeholder="不限额"
              />
            </label>
            <label>
              每日事件上限
              <input
                inputMode="numeric"
                value={events}
                onChange={(e) => setEvents(e.target.value)}
                placeholder="不限额"
              />
            </label>
            <div className="disk-limit">
              <label>
                磁盘上限
                <input
                  inputMode="numeric"
                  value={disk}
                  onChange={(e) => setDisk(e.target.value)}
                  placeholder="不限额"
                />
              </label>
              <label>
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
          </fieldset>
          <small>
            启用磁盘上限前，需将项目工作区和成果目录放在容量符合上限的专用挂载卷上。
          </small>
          {view.configured && (
            <p>
              当日用量（{view.day_utc} UTC） · 调用 {String(view.calls)} 次 ·
              事件 {String(view.events)} 个
            </p>
          )}
          <div className="actions">
            <button disabled={saving} type="submit">
              保存限额
            </button>
            <button
              disabled={saving || (!calls && !events && !disk)}
              type="button"
              onClick={() => {
                setCalls("");
                setEvents("");
                setDisk("");
                setError("");
                setMessage("点击保存限额后，三项限额将全部解除。");
              }}
            >
              全部设为不限额
            </button>
            <button
              disabled={saving}
              type="button"
              onClick={() => setReload((n) => n + 1)}
            >
              重新加载
            </button>
          </div>
        </form>
      ) : error ? (
        <button onClick={() => setReload((n) => n + 1)}>重新加载</button>
      ) : (
        <p>正在读取项目限额…</p>
      )}
      {error && <p role="alert">{error}</p>}
      {message && <p role="status">{message}</p>}
    </section>
  );
}
