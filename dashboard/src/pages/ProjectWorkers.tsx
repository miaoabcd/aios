import { useEffect, useState } from "react";
import { message as describe, type Api } from "../lib/api";
import { roleLabel } from "../lib/text";
import { Button, Card, Loading } from "../ui";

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
  api: Api;
}) {
  const path = "/projects/" + encodeURIComponent(project) + "/workers";
  const [view, setView] = useState<View | null>(null);
  const [pool, setPool] = useState<Pool>({});
  const [inherited, setInherited] = useState(true);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  function show(v: View) {
    setView(v);
    setInherited(v.workers === null);
    setPool(
      v.workers ?? Object.fromEntries(v.available.map((w) => [w.id, null])),
    );
  }
  useEffect(() => {
    const controller = new AbortController();
    api<View>(path, "GET", undefined, controller.signal)
      .then((v) => {
        if (!controller.signal.aborted) show(v);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(describe(e));
      });
    return () => controller.abort();
  }, [api, path]);

  async function save() {
    setSaving(true);
    setError("");
    try {
      show(await api<View>(path, "PUT", { workers: inherited ? null : pool }));
      setMessage("已保存，新任务将使用此配置。");
    } catch (e) {
      setError(describe(e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <Card>
      {view ? (
        <form
          className="grid gap-4 p-4"
          onChange={() => {
            setMessage("");
            setError("");
          }}
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <fieldset disabled={saving} className="grid gap-4">
            <div className="grid gap-1">
              <label className="check font-medium">
                <input
                  type="checkbox"
                  checked={inherited}
                  onChange={(e) => setInherited(e.target.checked)}
                />
                使用部署默认 Worker 和模型
              </label>
              <p className="hint">
                取消默认设置后，可选择本项目的 Worker。模型留空时使用 CLI
                默认模型。
              </p>
            </div>
            <div className="grid gap-3 lg:grid-cols-2">
              {view.available.map((w) => {
                const selected = inherited || Object.hasOwn(pool, w.id);
                return (
                  <fieldset
                    key={w.id}
                    disabled={inherited}
                    className="group-card"
                  >
                    <legend>
                      {w.id} · {w.engine}
                    </legend>
                    <label className="check">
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
                      启用 · {w.roles.map(roleLabel).join(" / ")}
                    </label>
                    <label className="field">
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
            </div>
          </fieldset>
          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" variant="primary" busy={saving}>
              保存项目 Worker
            </Button>
            <p role="status" className="text-accent-ink">
              {message}
            </p>
          </div>
          {error && (
            <p role="alert" className="text-danger-ink">
              {error}
            </p>
          )}
        </form>
      ) : error ? (
        <p role="alert" className="p-4 text-danger-ink">
          {error}
        </p>
      ) : (
        <Loading label="正在读取项目 Worker…" />
      )}
    </Card>
  );
}
