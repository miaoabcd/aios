import { useState } from "react";
import { message } from "../lib/api";
import { usePoll } from "../lib/hooks";
import { Button, Card, Loaded, useApp, useFeedback } from "../ui";

type Skill = {
  name: string;
  description: string;
  installed_by: string;
  source: string;
};
type Catalog = { global: string[]; installed: Skill[] };

export function ProjectSkills() {
  const { api, project, principal, admin } = useApp();
  const { confirm, toast } = useFeedback();
  const path = "/projects/" + encodeURIComponent(project) + "/skills";
  const catalog = usePoll(path, (signal) =>
    api<Catalog>(path, "GET", undefined, signal),
  );
  const [url, setUrl] = useState("");
  const [file, setFile] = useState<File>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function change(suffix: string, body?: File | { url: string }) {
    setBusy(true);
    setError("");
    try {
      await api(path + suffix, body ? "POST" : "DELETE", body);
      toast(body ? "已安装到 " + project : "已从 " + project + " 卸载");
      catalog.reload();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <Card title="安装到当前项目">
        <div className="grid gap-4 p-4">
          <form
            className="flex flex-wrap items-end gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              void change("/github", { url: url.trim() });
            }}
          >
            <label className="grid flex-1 gap-1">
              公开 GitHub 地址
              <input
                className="input"
                type="url"
                required
                placeholder="仓库、技能目录或 SKILL.md 的链接"
                value={url}
                onChange={(e) => setUrl(e.target.value)}
              />
            </label>
            <Button type="submit" disabled={busy || !url.trim()}>
              从 GitHub 安装
            </Button>
          </form>
          <form
            className="flex flex-wrap items-end gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              if (file)
                void change(
                  "/upload?kind=" +
                    (file.name.toLowerCase().endsWith(".zip")
                      ? "zip"
                      : "markdown"),
                  file,
                );
            }}
          >
            <label className="grid flex-1 gap-1">
              SKILL.md 或 ZIP 技能包
              <input
                type="file"
                required
                accept=".md,.zip"
                onChange={(e) => setFile(e.target.files?.[0])}
              />
            </label>
            <Button type="submit" disabled={busy || !file}>
              上传并安装
            </Button>
          </form>
          {error && (
            <p role="alert" className="text-danger-ink">
              {error}
            </p>
          )}
        </div>
      </Card>
      <Card title="项目已安装">
        <Loaded
          loading={catalog.loading}
          error={catalog.error}
          reload={catalog.reload}
        >
          {catalog.data?.installed.length === 0 && (
            <p className="hint p-4">本项目还没有安装技能。</p>
          )}
          <ul className="divide-y divide-line">
            {catalog.data?.installed.map((s) => (
              <li
                key={s.name}
                className="flex items-center justify-between gap-3 p-4"
              >
                <div>
                  <strong>{s.name}</strong>
                  <p>{s.description}</p>
                  <p className="hint">
                    {s.source.startsWith("https://github.com/") ? (
                      <a
                        className="underline"
                        href={s.source}
                        target="_blank"
                        rel="noreferrer"
                      >
                        GitHub 源版本
                      </a>
                    ) : (
                      "文件上传"
                    )}{" "}
                    · 安装人 {s.installed_by}
                  </p>
                </div>
                {(admin || principal === s.installed_by) && (
                  <Button
                    small
                    disabled={busy}
                    onClick={async () => {
                      if (
                        await confirm({
                          title: "卸载 " + s.name + "？",
                          body: "后续 Worker 将不再加载这个项目技能。",
                          action: "卸载",
                          danger: true,
                        })
                      )
                        await change("/" + encodeURIComponent(s.name));
                    }}
                  >
                    卸载
                  </Button>
                )}
              </li>
            ))}
          </ul>
        </Loaded>
      </Card>
      {catalog.data && (
        <Card title="全局技能">
          <p className="p-4">{catalog.data.global.join("、")}</p>
        </Card>
      )}
    </>
  );
}
