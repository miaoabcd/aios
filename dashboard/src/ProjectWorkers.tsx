import { useEffect, useState } from "react";

type Pool = Record<string, string | null>;
type View = {
  workers: Pool | null;
  available: {
    id: string;
    engine: string;
    roles: string[];
    models: string[];
  }[];
};

export function ProjectWorkers({
  project,
  api,
}: {
  project: string;
  api: (
    path: string,
    method?: string,
    body?: unknown,
    signal?: AbortSignal,
  ) => Promise<View>;
}) {
  const path = "/projects/" + encodeURIComponent(project) + "/workers";
  const [view, setView] = useState<View | null>(null);
  const [pool, setPool] = useState<Pool>({});
  const [inherited, setInherited] = useState(true);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  function show(v: View) {
    setView(v);
    setInherited(v.workers === null);
    setPool(
      v.workers ?? Object.fromEntries(v.available.map((w) => [w.id, null])),
    );
  }
  useEffect(() => {
    const controller = new AbortController();
    api(path, "GET", undefined, controller.signal)
      .then((v) => {
        if (!controller.signal.aborted) show(v);
      })
      .catch((e: Error) => {
        if (!controller.signal.aborted) setMessage(e.message);
      });
    return () => controller.abort();
  }, [api, path]);

  async function save() {
    setSaving(true);
    try {
      show(await api(path, "PUT", { workers: inherited ? null : pool }));
      setMessage("已保存，新任务将使用此配置。");
    } catch (e) {
      setMessage((e as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <section>
      {view && (
        <form
          className="limits-form"
          onChange={() => setMessage("")}
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <fieldset disabled={saving}>
            <label>
              <input
                type="checkbox"
                checked={inherited}
                onChange={(e) => setInherited(e.target.checked)}
              />
              使用部署默认 Worker 和模型
            </label>
            <p>
              取消默认设置后，可选择本项目的 Worker。模型留空时使用 CLI
              默认模型。
            </p>
            {view.available.map((w) => {
              const selected = inherited || Object.hasOwn(pool, w.id);
              return (
                <fieldset key={w.id} disabled={inherited}>
                  <legend>
                    {w.id} · {w.engine}
                  </legend>
                  <label>
                    <input
                      type="checkbox"
                      checked={selected}
                      onChange={(e) => {
                        const next = { ...pool };
                        if (e.target.checked) next[w.id] = null;
                        else delete next[w.id];
                        setPool(next);
                      }}
                    />
                    启用 · {w.roles.join(" / ")}
                  </label>
                  <label>
                    模型 ID
                    {w.models.length ? (
                      <select
                        disabled={!selected}
                        value={inherited ? "" : (pool[w.id] ?? "")}
                        onChange={(e) =>
                          setPool({ ...pool, [w.id]: e.target.value || null })
                        }
                      >
                        <option value="">CLI 默认模型</option>
                        {w.models.map((m) => (
                          <option key={m}>{m}</option>
                        ))}
                      </select>
                    ) : (
                      <input
                        disabled={!selected}
                        value={inherited ? "" : (pool[w.id] ?? "")}
                        placeholder="CLI 默认模型"
                        maxLength={128}
                        pattern="[a-zA-Z0-9_\-][a-zA-Z0-9_.\-]*"
                        onChange={(e) =>
                          setPool({ ...pool, [w.id]: e.target.value || null })
                        }
                      />
                    )}
                  </label>
                </fieldset>
              );
            })}
            <button disabled={saving}>保存项目 Worker</button>
          </fieldset>
        </form>
      )}
      <p role="status">{message}</p>
    </section>
  );
}
