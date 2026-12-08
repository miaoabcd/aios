import { useState } from "react";
import { message } from "../lib/api";
import { usePoll } from "../lib/hooks";
import { Button, Card, Loaded, useApp, useFeedback } from "../ui";

type Settings = { profiles: string[] | null; data_classes: string[] | null };
type View = {
  settings: Settings;
  available: { id: string; slot: string; model: string; classes: string[] }[];
};

export function ProjectModelPolicy() {
  const { api, project } = useApp();
  const { toast } = useFeedback();
  const path = "/projects/" + encodeURIComponent(project) + "/model-policy";
  const view = usePoll(
    path,
    (signal) => api<View>(path, "GET", undefined, signal),
    0,
  );
  const [draft, setDraft] = useState<Settings | null>(null);
  const [busy, setBusy] = useState(false);
  const settings = draft ?? view.data?.settings;
  const groups = [
    {
      key: "profiles" as const,
      title: "允许的规划模型",
      choices: (view.data?.available ?? []).map((p) => ({
        id: p.id,
        label:
          (p.slot === "primary" ? "主模型" : "备用模型") +
          " · " +
          p.id +
          " · " +
          p.model,
        hint: p.classes.join(" / "),
      })),
    },
    {
      key: "data_classes" as const,
      title: "允许发送给规划模型和 Worker 的资料",
      choices: [
        { id: "public", label: "公开资料", hint: "public" },
        { id: "internal", label: "内部资料", hint: "internal" },
        { id: "restricted", label: "受限资料", hint: "restricted" },
      ],
    },
  ];

  async function save() {
    if (!draft) return;
    setBusy(true);
    try {
      await api<View>(path, "PUT", draft);
      toast("项目模型与数据权限已保存");
      setDraft(null);
      view.reload();
    } catch (e) {
      toast(message(e), "critical");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card title="模型与数据权限">
      <Loaded loading={view.loading} error={view.error} reload={view.reload}>
        {settings && (
          <fieldset disabled={busy} className="grid gap-4 p-4">
            {groups.map(({ key, title, choices }) => {
              const selected = settings[key];
              return (
                <fieldset className="group-card grid gap-2" key={key}>
                  <legend>{title}</legend>
                  <label className="check">
                    <input
                      type="checkbox"
                      checked={selected === null}
                      onChange={(e) =>
                        setDraft({
                          ...settings,
                          [key]: e.target.checked
                            ? null
                            : choices.map((c) => c.id),
                        })
                      }
                    />
                    继承部署策略
                  </label>
                  {choices.map(({ id, label, hint }) => (
                    <label className="check" key={id}>
                      <input
                        type="checkbox"
                        disabled={selected === null}
                        checked={selected === null || selected.includes(id)}
                        onChange={(e) =>
                          setDraft({
                            ...settings,
                            [key]: e.target.checked
                              ? [...(selected ?? []), id]
                              : (selected ?? []).filter((v) => v !== id),
                          })
                        }
                      />
                      {label} <span className="hint">{hint}</span>
                    </label>
                  ))}
                </fieldset>
              );
            })}
            <p className="hint">
              取消继承后，未勾选的项将被禁用。模型自身的数据权限仍然生效。已受理任务在下一次规划调用或启动新 Worker 回合时检查这些设置。
            </p>
            <div>
              <Button
                variant="primary"
                busy={busy}
                disabled={!draft}
                onClick={() => void save()}
              >
                保存权限
              </Button>
            </div>
          </fieldset>
        )}
      </Loaded>
    </Card>
  );
}
