import { useState } from "react";
import { message, scoped } from "../lib/api";
import { useNow, usePoll } from "../lib/hooks";
import { own, relative, toDate } from "../lib/text";
import {
  Button,
  Card,
  Loaded,
  Meter,
  Notice,
  Status,
  useApp,
  useFeedback,
} from "../ui";

type Profile = {
  id: string;
  model: string;
  auth: string;
  provider?: string;
  enabled: boolean;
  selectable: boolean;
  health?: { state?: string; checked?: number };
};
type CallLimit = { group: string; max_calls: number | null; calls: number };
type View = {
  primary?: string;
  fallback?: string;
  selected?: string;
  profiles?: Profile[];
  call_limits?: CallLimit[];
};
const AUTH: Record<string, string> = {
  claude_cli: "Claude CLI 登录",
  codex_cli: "Codex CLI 登录",
};

export function Models() {
  const { api, project, admin } = useApp();
  const { toast } = useFeedback();
  const now = useNow();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const view = usePoll(
    "models:" + project,
    (signal) => api<View>(scoped("/models", project), "GET", undefined, signal),
    10000,
  );
  const data = view.data ?? {};

  async function act(
    key: string,
    done: string,
    action: () => Promise<unknown>,
  ) {
    setBusy(key);
    setError("");
    try {
      await action();
      toast(done);
      view.reload();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy("");
    }
  }

  return (
    <Loaded loading={view.loading} error={view.error} reload={view.reload}>
      {error && (
        <Notice tone="critical" role="alert">
          {error}
        </Notice>
      )}
      <Card title="规划模型">
        <ul>
          {(data.profiles ?? []).map((profile) => {
            const cli =
              profile.auth === "claude_cli" || profile.auth === "codex_cli";
            const usable = profile.selectable && profile.enabled;
            const current = profile.id === data.selected;
            const checked = toDate(profile.health?.checked);
            const slot = profile.id === data.primary ? "主模型" : "备用模型";
            return (
              <li
                key={profile.id + ":" + profile.model}
                className="grid gap-3 border-b border-line p-4 last:border-b-0"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="mono font-medium">{profile.id}</span>
                  {(profile.id === data.primary ||
                    profile.id === data.fallback) && (
                    <span className="chip">{slot}</span>
                  )}
                  {current && <span className="chip chip-on">当前使用</span>}
                  {!profile.enabled && <span className="chip">已停用</span>}
                  <span className="ml-auto flex items-center gap-2">
                    {checked && (
                      <span className="hint">{relative(checked, now)}检查</span>
                    )}
                    <Status value={profile.health?.state ?? "unknown"} />
                  </span>
                </div>
                <p className="hint">
                  <span className="mono text-ink">{profile.model}</span> ·{" "}
                  {[profile.provider, own(AUTH, profile.auth) ?? profile.auth]
                    .filter(Boolean)
                    .join(" · ")}
                </p>
                {admin && usable && (
                  <div className="flex flex-wrap items-end gap-2">
                    {cli && (
                      <form
                        className="flex min-w-0 flex-1 flex-wrap items-end gap-2"
                        onSubmit={(e) => {
                          e.preventDefault();
                          const model = String(
                            new FormData(e.currentTarget).get("model") || "",
                          ).trim();
                          void act(
                            "verify:" + profile.id,
                            "模型已验证并启用",
                            () =>
                              api(
                                scoped(
                                  `/admin/models/${encodeURIComponent(profile.id)}/${
                                    profile.auth === "codex_cli"
                                      ? "codex-model"
                                      : "claude-model"
                                  }`,
                                  project,
                                ),
                                "PUT",
                                { model },
                              ),
                          );
                        }}
                      >
                        <label className="field min-w-48 max-w-md flex-1">
                          {profile.auth === "codex_cli" ? "Codex" : "Claude"}{" "}
                          CLI {slot} ID
                          <input
                            key={profile.model}
                            name="model"
                            required
                            defaultValue={profile.model}
                          />
                        </label>
                        <Button
                          type="submit"
                          busy={busy === "verify:" + profile.id}
                          disabled={!!busy}
                        >
                          {busy === "verify:" + profile.id
                            ? "正在验证…"
                            : "验证并启用"}
                        </Button>
                      </form>
                    )}
                    {!current && (
                      <Button
                        busy={busy === "select:" + profile.id}
                        disabled={!!busy}
                        onClick={() =>
                          void act(
                            "select:" + profile.id,
                            "已切换规划模型",
                            () =>
                              api(
                                `/admin/models/${encodeURIComponent(profile.id)}/select`,
                                "POST",
                              ),
                          )
                        }
                      >
                        设为当前模型
                      </Button>
                    )}
                  </div>
                )}
                {admin && usable && cli && (
                  <p className="hint">
                    通过本机 CLI
                    登录发送公开测试样例。验证成功后，此配置对所有项目生效。
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      </Card>
      {(data.call_limits ?? []).map((limit) => (
        <Card key={limit.group} title={"模型额度组 · " + limit.group}>
          <div className="grid gap-3 p-4">
            <p>
              所有项目共用，按 UTC 日计数。今日已调用 {limit.calls} 次，
              {limit.max_calls == null
                ? "当前不限额"
                : `当前上限为 ${limit.max_calls} 次`}
              。
            </p>
            {limit.max_calls != null && (
              <div className="max-w-md">
                <Meter
                  label={"额度组 " + limit.group + " 今日用量"}
                  value={limit.calls}
                  max={limit.max_calls}
                />
              </div>
            )}
            <form
              className="flex flex-wrap items-end gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                const value = String(
                  new FormData(e.currentTarget).get("max_calls") ?? "",
                );
                void act("limit:" + limit.group, "调用上限已保存", () =>
                  api(
                    scoped(
                      `/admin/model-groups/${encodeURIComponent(limit.group)}/call-limit`,
                      project,
                    ),
                    "PUT",
                    { max_calls: value === "" ? null : Number(value) },
                  ),
                );
              }}
            >
              <label className="field w-56">
                模型组每日调用上限
                <input
                  key={String(limit.max_calls)}
                  name="max_calls"
                  type="number"
                  min={0}
                  max={1000000}
                  step={1}
                  placeholder="留空即不限额"
                  defaultValue={String(limit.max_calls ?? "")}
                />
              </label>
              <Button
                type="submit"
                busy={busy === "limit:" + limit.group}
                disabled={!!busy}
              >
                保存调用上限
              </Button>
            </form>
          </div>
        </Card>
      ))}
    </Loaded>
  );
}
