import { useEffect, useState } from "react";
import { message as describe, type Api } from "../lib/api";
import { Button, Card, Empty, Loading } from "../ui";

type Sites = { local: boolean; origins: string[]; public_web?: boolean };
type Policy = {
  browsers: Record<string, Sites>;
  desktops: Record<string, string[]>;
};
type View = { revision: string; permissions: Policy; local_sites: string[] };

export function ProjectPermissions({
  project,
  api,
}: {
  project: string;
  api: Api;
}) {
  const [view, setView] = useState<View | null>(null);
  const [apps, setApps] = useState<Policy["desktops"]>({});
  const [browsers, setBrowsers] = useState<
    Record<string, { local: boolean; publicWeb: boolean; text: string }>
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
          { local: sites.local, publicWeb: sites.public_web === true, text: sites.origins.join("\n") },
        ]),
      ),
    );
  }
  useEffect(() => {
    const a = new AbortController();
    setError("");
    setMessage("");
    setView(null);
    api<View>(path, "GET", undefined, a.signal)
      .then((v) => {
        if (!a.signal.aborted) display(v);
      })
      .catch((e) => {
        if (!a.signal.aborted) setError(describe(e));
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
          public_web: b.publicWeb,
          origins: b.text
            .split(/\r?\n/)
            .map((s) => s.trim())
            .filter(Boolean),
        },
      ]),
    );
    try {
      display(
        await api<View>(path, "PUT", {
          revision: view.revision,
          permissions: { browsers: sites, desktops: apps },
        }),
      );
      setMessage("项目权限已保存");
    } catch (e) {
      setError(describe(e));
    } finally {
      setSaving(false);
    }
  }

  if (!view)
    return (
      <Card>
        {error ? (
          <div className="grid justify-items-start gap-3 p-4">
            <p role="alert" className="text-danger-ink">
              {error}
            </p>
            <Button onClick={() => setReload((n) => n + 1)}>重新加载</Button>
          </div>
        ) : (
          <Loading label="正在读取项目权限…" />
        )}
      </Card>
    );
  if (!Object.keys(apps).length && !Object.keys(browsers).length)
    return (
      <Card>
        <Empty
          title="此项目尚未登记浏览器或桌面资源。"
          hint="在部署配置中为项目登记浏览器或桌面后，可以在这里管理它们能访问的网站和应用。"
        />
      </Card>
    );

  return (
    <Card>
      <form
        className="grid gap-4 p-4"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        <div className="grid gap-3 lg:grid-cols-2">
          {Object.entries(apps).map(([key, selected]) => (
            <fieldset key={key} disabled={saving} className="group-card">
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
            <fieldset key={key} disabled={saving} className="group-card">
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
              <label className="check">
                <input type="checkbox" checked={sites.publicWeb} onChange={(e) => {
                  change();
                  setBrowsers({ ...browsers, [key]: { ...sites, publicWeb: e.target.checked } });
                }} />
                自动允许公开 HTTPS 网站
              </label>
              <label className="field">
                允许访问的 HTTPS 网站
                <textarea
                  className="mono"
                  spellCheck={false}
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
              <p className="hint">
                {sites.publicWeb ? "此模式允许访问公开 HTTPS 网站。关闭后恢复使用下列名单。" : "每行一个来源，可包含端口。子域名、登录跳转和页面依赖的网站需分别填写。"}
              </p>
            </fieldset>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button type="submit" variant="primary" busy={saving}>
            保存权限
          </Button>
          <Button disabled={saving} onClick={() => setReload((n) => n + 1)}>
            重新加载
          </Button>
          {message && (
            <p role="status" className="text-accent-ink">
              {message}
            </p>
          )}
        </div>
        {error && (
          <p role="alert" className="text-danger-ink">
            {error}
          </p>
        )}
      </form>
    </Card>
  );
}
