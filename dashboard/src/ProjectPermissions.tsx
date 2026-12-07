import { useEffect, useState } from "react";

type Sites = { local: boolean; origins: string[] };
type Policy = {
  browsers: Record<string, Sites>;
  desktops: Record<string, string[]>;
};
type View = { revision: string; permissions: Policy; local_sites: string[] };
type Request = (
  path: string,
  method?: string,
  body?: unknown,
  signal?: AbortSignal,
) => Promise<View>;

export function ProjectPermissions({
  project,
  api,
}: {
  project: string;
  api: Request;
}) {
  const [view, setView] = useState<View | null>(null);
  const [apps, setApps] = useState<Policy["desktops"]>({});
  const [browsers, setBrowsers] = useState<
    Record<string, { local: boolean; text: string }>
  >({});
  const [message, setMessage] = useState(""),
    [error, setError] = useState("");
  const [saving, setSaving] = useState(false),
    [reload, setReload] = useState(0);
  const path = "/projects/" + encodeURIComponent(project) + "/permissions";
  function display(value: View) {
    setView(value);
    setApps(value.permissions.desktops);
    setBrowsers(
      Object.fromEntries(
        Object.entries(value.permissions.browsers).map(([key, sites]) => [
          key,
          { local: sites.local, text: sites.origins.join("\n") },
        ]),
      ),
    );
  }
  useEffect(() => {
    const a = new AbortController();
    setError("");
    setMessage("");
    setView(null);
    api(path, "GET", undefined, a.signal)
      .then((v) => {
        if (!a.signal.aborted) display(v);
      })
      .catch((e) => {
        if (!a.signal.aborted) setError(e.message);
      });
    return () => a.abort();
  }, [path, api, reload]);

  function change() {
    setMessage("");
    setError("");
  }
  async function save() {
    if (!view) return;
    setSaving(true);
    change();
    const sites = Object.fromEntries(
      Object.entries(browsers).map(([key, b]) => [
        key,
        {
          local: b.local,
          origins: b.text
            .split(/\r?\n/)
            .map((s) => s.trim())
            .filter(Boolean),
        },
      ]),
    );
    try {
      display(
        await api(path, "PUT", {
          revision: view.revision,
          permissions: { browsers: sites, desktops: apps },
        }),
      );
      setMessage("项目权限已保存");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  }

  if (!view)
    return (
      <section>
        {error ? (
          <>
            <p role="alert">{error}</p>
            <button onClick={() => setReload((n) => n + 1)}>重新加载</button>
          </>
        ) : (
          "正在读取项目权限…"
        )}
      </section>
    );
  if (!Object.keys(apps).length && !Object.keys(browsers).length)
    return <section>此项目尚未登记浏览器或桌面资源。</section>;

  return (
    <section>
      <form
        className="permissions"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        {Object.entries(apps).map(([key, selected]) => (
          <fieldset key={key} disabled={saving}>
            <legend>桌面应用 · {key}</legend>
            {Object.entries({
              editor: "文本编辑器",
              writer: "LibreOffice Writer",
            }).map(([id, label]) => (
              <label className="check" key={id}>
                <input
                  type="checkbox"
                  checked={selected.includes(id)}
                  onChange={(e) => {
                    change();
                    setApps({
                      ...apps,
                      [key]: e.target.checked
                        ? [...selected, id]
                        : selected.filter((a) => a !== id),
                    });
                  }}
                />
                {label}
              </label>
            ))}
          </fieldset>
        ))}
        {Object.entries(browsers).map(([key, sites]) => (
          <fieldset key={key} disabled={saving}>
            <legend>浏览器网站 · {key}</legend>
            {view.local_sites.includes(key) && (
              <label className="check">
                <input
                  type="checkbox"
                  checked={sites.local}
                  onChange={(e) => {
                    change();
                    setBrowsers({
                      ...browsers,
                      [key]: { ...sites, local: e.target.checked },
                    });
                  }}
                />
                允许项目本地站点
              </label>
            )}
            <label>
              允许访问的 HTTPS 网站
              <textarea
                placeholder="https://example.org"
                value={sites.text}
                onChange={(e) => {
                  change();
                  setBrowsers({
                    ...browsers,
                    [key]: { ...sites, text: e.target.value },
                  });
                }}
              />
            </label>
            <small>
              每行一个来源，可包含端口。子域名、登录跳转和页面依赖的网站需分别填写。
            </small>
          </fieldset>
        ))}
        <div className="actions">
          <button disabled={saving} type="submit">
            保存权限
          </button>
          <button
            disabled={saving}
            type="button"
            onClick={() => setReload((n) => n + 1)}
          >
            重新加载
          </button>
        </div>
        {error && <p role="alert">{error}</p>}
        {message && <p role="status">{message}</p>}
      </form>
    </section>
  );
}
