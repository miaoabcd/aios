import { useCallback, useEffect, useState } from "react";
import { parse, stringify, parseNumberAndBigInt } from "lossless-json";
import { ProjectWorkers } from "./ProjectWorkers";
import { ProjectLimits } from "./ProjectLimits";
import { createRoot } from "react-dom/client";
import "./style.css";
import { ProjectPermissions } from "./ProjectPermissions";

type Row = Record<string, unknown>;
type Tab =
  | "tasks"
  | "approvals"
  | "workers"
  | "agents"
  | "sessions"
  | "limits"
  | "permissions"
  | "desktops"
  | "accounts"
  | "drafts"
  | "publications"
  | "events"
  | "models"
  | "usage";
const tabs: Record<Tab, string> = {
  tasks: "任务",
  approvals: "审批",
  agents: "智能体",
  workers: "项目 Worker",
  sessions: "会话",
  desktops: "桌面",
  permissions: "项目权限",
  limits: "项目限额",
  accounts: "外部账号",
  drafts: "草稿",
  publications: "发布记录",
  events: "事件",
  models: "模型",
  usage: "用量",
};
class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

function App() {
  const [secret, setSecret] = useState(""),
    [token, setToken] = useState(""),
    [projects, setProjects] = useState<string[]>([]),
    [project, setProject] = useState(""),
    [tab, setTab] = useState<Tab>("tasks");
  const [mode, setMode] = useState(""),
    [role, setRole] = useState("researcher"),
    [agent, setAgent] = useState("");
  const [resources, setResources] = useState<string[]>([]),
    [resource, setResource] = useState("");
  const [formText, setFormText] = useState(""),
    [image, setImage] = useState("");
  const [rows, setRows] = useState<Row[]>([]),
    [detail, setDetail] = useState<Row | null>(null),
    [error, setError] = useState(""),
    [input, setInput] = useState(""),
    [projectName, setProjectName] = useState(""),
    [createdDirectory, setCreatedDirectory] = useState(""),
    [refresh, setRefresh] = useState(0),
    [health, setHealth] = useState<Row>({}),
    [busy, setBusy] = useState(false);
  const api = useCallback(
    async (
      path: string,
      method = "GET",
      body?: unknown,
      signal?: AbortSignal,
    ) => {
      const quota = /^\/projects\/[^/]+\/limits$/.test(path);
      const res = await fetch(path, {
        method,
        signal,
        headers: {
          Authorization: "Bearer " + token,
          ...(body ? { "Content-Type": "application/json" } : {}),
        },
        body: body
          ? quota
            ? stringify(body)
            : JSON.stringify(body)
          : undefined,
      });
      if (quota && method === "PUT" && res.status === 429)
        throw new ApiError(
          429,
          "磁盘上限无法启用，请核对项目专用卷的挂载、容量和资源目录",
        );
      if (quota && method === "PUT" && res.status === 409)
        throw new ApiError(
          409,
          "无法保存限额，请检查该挂载卷是否已分配给其他项目",
        );
      if (/\/(claude|codex)-model\?/.test(path) && res.status === 409)
        throw new ApiError(
          409,
          "模型验证未通过，请核对模型 ID、本机 CLI 登录和可用额度",
        );
      if (!res.ok)
        throw new ApiError(
          res.status,
          res.status === 401
            ? "身份令牌无效"
            : res.status === 403
              ? "当前身份无权执行此操作"
              : res.status === 423
                ? "项目权限正在使用，请结束本项目的浏览器、桌面会话或接管后再保存"
                : res.status === 412
                  ? "权限已被修改，请重新加载后再编辑"
                  : res.status === 422 && path.endsWith("/permissions")
                    ? "请填写有效的公网 HTTPS 来源，每行一个，仅包含主机和可选端口"
                    : "操作未完成，请核对参数和当前状态",
        );
      return quota
        ? parse(await res.text(), null, parseNumberAndBigInt)
        : await res.json();
    },
    [token],
  );
  function url(path: string) {
    return (
      path +
      (path.includes("?") ? "&" : "?") +
      "project=" +
      encodeURIComponent(project)
    );
  }
  useEffect(() => {
    if (!token) return;
    const a = new AbortController();
    Promise.all([
      api("/projects", "GET", undefined, a.signal),
      api("/health", "GET", undefined, a.signal),
    ])
      .then(([p, h]) => {
        setProjects(p);
        setProject((v) => (p.includes(v) ? v : p[0] || ""));
        setHealth(h);
        setError("");
      })
      .catch((e) => {
        if (!a.signal.aborted) setError(e.message);
      });
    return () => a.abort();
  }, [token, refresh]);
  useEffect(() => {
    setResource("");
    setResources([]);
    if (!token || !project) return;
    const a = new AbortController();
    void api(
      "/projects/" + encodeURIComponent(project),
      "GET",
      undefined,
      a.signal,
    )
      .then((v) => {
        if (!a.signal.aborted) setResources(v.resources);
      })
      .catch((e) => {
        if (!a.signal.aborted) setError(e.message);
      });
    return () => a.abort();
  }, [token, project]);
  const projectSettings = tab === "permissions" || tab === "limits" || tab === "workers";
  useEffect(() => {
    setRows([]);
    setDetail(null);
    setImage("");
    if (!project || !token || projectSettings) return;
    const a = new AbortController();
    if (tab === "events") {
      let retry: ReturnType<typeof setTimeout>;
      async function watch() {
        try {
          const r = await fetch(url("/events/stream"), {
            headers: { Authorization: "Bearer " + token },
            signal: a.signal,
          });
          if (!r.ok || !r.body) throw Error("事件流不可用");
          const stream = r.body
            .pipeThrough(new TextDecoderStream())
            .getReader();
          let pending = "";
          while (true) {
            const { done, value } = await stream.read();
            if (done) break;
            pending += value;
            let end;
            while ((end = pending.indexOf("\n\n")) >= 0) {
              const line = pending.slice(0, end);
              pending = pending.slice(end + 2);
              if (line.startsWith("data: ")) setRows(JSON.parse(line.slice(6)));
            }
          }
        } catch (e) {
          if (!a.signal.aborted) setError((e as Error).message);
        }
        if (!a.signal.aborted) retry = setTimeout(watch, 2000);
      }
      void watch();
      return () => {
        a.abort();
        clearTimeout(retry);
      };
    }
    const load = () =>
      api(url("/" + tab), "GET", undefined, a.signal)
        .then((v) => {
          if (!a.signal.aborted)
            setRows(
              (Array.isArray(v) ? v : [v]).map((x) =>
                typeof x === "object" ? x : { name: x },
              ),
            );
        })
        .catch((e) => {
          if (!a.signal.aborted) setError(e.message);
        });
    void load();
    const timer = setInterval(load, 5000);
    return () => {
      a.abort();
      clearInterval(timer);
    };
  }, [tab, project, token, refresh]);
  async function act(fn: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await fn();
      setRefresh((x) => x + 1);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function inspect(r: Row) {
    setImage("");
    try {
      setDetail(tab === "tasks" ? await api(url("/tasks/" + r._id)) : r);
    } catch (e) {
      setError((e as Error).message);
    }
  }
  const ref = String(detail?.reference || ""),
    run = String(detail?.run_id || detail?._id || "");
  const label = (r: Row) => {
    const site = r.snapshot as Row | undefined;
    if (site?.operation === "allow_browser_origin")
      return `${site.project} · ${site.origin}`;
    return String(
      r.reference ||
        r.agent_id ||
        r.account_id ||
        r.request_id ||
        r.name ||
        r.role ||
        r.operation ||
        r.profile ||
        r._id ||
        r.source ||
        "详情",
    );
  };
  const signout = () => {
    setTab("tasks");
    setToken("");
    setProjects([]);
    setProject("");
    setCreatedDirectory("");
    setHealth({});
    setRows([]);
    setDetail(null);
    setError("");
  };
  if (!token || !health.status)
    return (
      <main className="login">
        <form
          onSubmit={(e) => {
            e.preventDefault();
            setToken(secret);
            setSecret("");
            setRefresh((v) => v + 1);
          }}
        >
          <span className="brand">Personal AI OS</span>
          <h1>控制台登录</h1>
          <label>
            访问令牌
            <input
              autoComplete="off"
              type="password"
              value={secret}
              onChange={(e) => setSecret(e.target.value)}
              required
            />
          </label>
          <button>登录</button>
          {error && <p role="alert">{error}</p>}
        </form>
      </main>
    );
  return (
    <div className="shell">
      <aside>
        <strong className="brand">Personal AI OS</strong>
        <label>
          当前项目
          <select value={project} onChange={(e) => setProject(e.target.value)}>
            {projects.map((p) => (
              <option key={p}>{p}</option>
            ))}
          </select>
        </label>
        <nav>
          {Object.entries(tabs)
            .filter(
              ([k]) =>
                (k !== "permissions" && k !== "limits" && k !== "workers") || !!health.admin,
            )
            .map(([k, t]) => (
              <button
                key={k}
                className={tab === k ? "sel" : ""}
                onClick={() => setTab(k as Tab)}
              >
                {t}
              </button>
            ))}
        </nav>
        <button onClick={signout}>退出登录</button>
      </aside>
      <main>
        <header>
          <div>
            <small>项目 / {project || "尚未创建"}</small>
            <h1>{tabs[tab]}</h1>
          </div>
          <div className="actions">
            <span className="status">
              {health.status === "ready" ? "控制器在线" : "全局已停止"}
            </span>
            {!!health.admin && (
              <button
                disabled={busy}
                className="danger"
                onClick={() => {
                  const stop = health.status !== "stopped";
                  if (
                    confirm(
                      stop
                        ? "停止所有项目的新任务和外部操作？"
                        : "确认对账完毕并恢复调度？",
                    )
                  )
                    void act(() =>
                      api("/admin/" + (stop ? "stop" : "resume"), "POST"),
                    );
                }}
              >
                {health.status === "stopped" ? "恢复调度" : "紧急停止"}
              </button>
            )}
          </div>
        </header>
        {error && <p role="alert">{error}</p>}
        <details>
          <summary>创建项目</summary>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void act(async () => {
                setCreatedDirectory("");
                const result = await api("/projects", "POST", { name: projectName });
                setCreatedDirectory(result.directory || "");
                setProject(projectName);
                setProjectName("");
              });
            }}
          >
            <input
              aria-label="项目 ID"
              placeholder="项目 ID"
              value={projectName}
              onChange={(e) => setProjectName(e.target.value)}
              required
            />
            <button disabled={busy}>创建</button>
          </form>
          {createdDirectory && <p role="status">项目目录 <code>{createdDirectory}</code></p>}
        </details>
        {tab === "tasks" && project && (
          <form
            className="task"
            onSubmit={(e) => {
              e.preventDefault();
              void act(async () => {
                await api("/tasks", "POST", {
                  project,
                  request: crypto.randomUUID(),
                  task: {
                    objective: input,
                    ...(resource ? { resources: [resource] } : {}),
                    ...(mode ? { mode } : {}),
                    ...(agent ? { assignments: { [role]: agent } } : {}),
                  },
                });
                setInput("");
              });
            }}
          >
            <label>
              协作模式
              <select value={mode} onChange={(e) => setMode(e.target.value)}>
                {[
                  "",
                  "single",
                  "pipeline",
                  "parallel",
                  "debate",
                  "review_repair",
                  "study",
                ].map((m) => (
                  <option key={m} value={m}>
                    {m === "study" ? "综合研究与交付" : m || "自动"}
                  </option>
                ))}
              </select>
            </label>
            {resources.length > 0 && (
              <label>
                浏览器或桌面
                <select
                  value={resource}
                  onChange={(e) => setResource(e.target.value)}
                >
                  <option value="">按任务选择</option>
                  {resources.map((r) => (
                    <option key={r}>{r}</option>
                  ))}
                </select>
              </label>
            )}
            <label>
              指定角色
              <select value={role} onChange={(e) => setRole(e.target.value)}>
                {[
                  "researcher",
                  "engineer",
                  "reviewer",
                  "operator",
                  "qa",
                  "architect",
                  "pm",
                ].map((r) => (
                  <option key={r}>{r}</option>
                ))}
              </select>
            </label>
            <label>
              Worker ID
              <input
                value={agent}
                onChange={(e) => setAgent(e.target.value)}
                placeholder="自动分配"
              />
            </label>
            <label>
              提交任务
              <textarea
                required
                placeholder="希望智能体完成什么任务？"
                value={input}
                onChange={(e) => setInput(e.target.value)}
              />
            </label>
            <button disabled={busy || health.status === "stopped"}>
              提交任务
            </button>
          </form>
        )}
        {tab === "models" &&
          !!health.admin &&
          ((rows[0]?.profiles as Row[]) || [])
            .filter(
              (p) =>
                (p.auth === "claude_cli" || p.auth === "codex_cli") &&
                p.selectable &&
                p.enabled,
            )
            .map((p) => (
              <section key={String(p.id) + ":" + String(p.model)}>
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    const model = String(
                      new FormData(e.currentTarget).get("model") || "",
                    ).trim();
                    void act(() =>
                      api(
                        url(
                          "/admin/models/" +
                            encodeURIComponent(String(p.id)) +
                            (p.auth === "codex_cli"
                              ? "/codex-model"
                              : "/claude-model"),
                        ),
                        "PUT",
                        { model },
                      ),
                    );
                  }}
                >
                  <label>
                    {p.auth === "codex_cli" ? "Codex" : "Claude"} CLI{" "}
                    {p.id === rows[0]?.primary ? "主模型" : "备用模型"} ID
                    <input
                      name="model"
                      required
                      defaultValue={String(p.model)}
                    />
                  </label>
                  <button disabled={busy}>
                    {busy ? "正在验证…" : "验证并启用"}
                  </button>
                </form>
                <small>
                  通过本机 CLI
                  登录发送公开测试样例。验证成功后，此配置对所有项目生效。
                </small>
              </section>
            ))}
        {tab === "models" &&
          !!health.admin &&
          ((rows[0]?.call_limits as Row[]) || []).map((limit) => (
            <section key={String(limit.group)}>
              <h3>模型额度组 · {String(limit.group)}</h3>
              <p>
                所有项目共用，按 UTC 日计数。今日已调用 {String(limit.calls)}{" "}
                次， 当前
                {limit.max_calls == null
                  ? "不限额"
                  : `上限为 ${limit.max_calls} 次`}
                。
              </p>
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  const value = String(
                    new FormData(e.currentTarget).get("max_calls") ?? "",
                  );
                  void act(() =>
                    api(
                      url(
                        "/admin/model-groups/" +
                          encodeURIComponent(String(limit.group)) +
                          "/call-limit",
                      ),
                      "PUT",
                      { max_calls: value === "" ? null : Number(value) },
                    ),
                  );
                }}
              >
                <label>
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
                <button disabled={busy}>保存调用上限</button>
              </form>
            </section>
          ))}
        {((tab === "accounts" && !!health.admin) || tab === "drafts") && (
          <details>
            <summary>{tab === "accounts" ? "登记账号" : "录入草稿"}</summary>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                void act(async () => {
                  await api(url("/" + tab), "POST", JSON.parse(formText));
                  setFormText("");
                });
              }}
            >
              <label>
                {tab === "accounts"
                  ? "账号配置 JSON"
                  : "草稿、来源与请求 ID（JSON）"}
                <textarea
                  value={formText}
                  onChange={(e) => setFormText(e.target.value)}
                  required
                />
              </label>
              <button disabled={busy}>保存</button>
            </form>
          </details>
        )}
        {projectSettings ? (
          project &&
          !!health.admin &&
          (tab === "workers" ? (
            <ProjectWorkers key={project} project={project} api={api} />
          ) : tab === "limits" ? (
            <ProjectLimits key={project} project={project} api={api} />
          ) : (
            <ProjectPermissions key={project} project={project} api={api} />
          ))
        ) : (
          <section>
            {rows.length === 0 ? (
              <p className="empty">暂无{tabs[tab]}记录</p>
            ) : (
              rows.map((r, i) => (
                <button className="row" key={i} onClick={() => void inspect(r)}>
                  <strong>{label(r)}</strong>
                  <span>
                    {String(
                      r.status ||
                        (r.queue as Row)?.outcome ||
                        (r.queue as Row)?.state ||
                        r.platform ||
                        r.state ||
                        "查看",
                    )}
                  </span>
                </button>
              ))
            )}
          </section>
        )}
        {!projectSettings && detail && (
          <article>
            <button className="close" onClick={() => setDetail(null)}>
              关闭
            </button>
            <h2>{label(detail)}</h2>
            {ref.startsWith("site:") && (
              <p>
                批准后，该项目的浏览器可在以后的任务中访问此网站。管理员可在项目权限中撤销授权。
              </p>
            )}
            <pre>{JSON.stringify(detail, null, 2)}</pre>
            <div className="actions">
              {tab === "approvals" &&
                detail.status === "WAITING_APPROVAL" &&
                ["approve", "reject"].map((c) => (
                  <button
                    key={c}
                    disabled={busy}
                    onClick={() =>
                      void act(() =>
                        api(
                          url(
                            "/approvals/" + encodeURIComponent(ref) + "/" + c,
                          ),
                          "POST",
                          { action_hash: detail.action_hash },
                        ).then(setDetail),
                      )
                    }
                  >
                    {c === "approve"
                      ? ref.startsWith("site:")
                        ? "允许此网站"
                        : "批准此版本"
                      : "拒绝"}
                  </button>
                ))}
              {tab === "approvals" &&
                (((detail.snapshot as Row)?.media as Row[]) || []).map(
                  (m, i) => (
                    <button
                      key={i}
                      onClick={() =>
                        void api(
                          url(
                            "/approvals/" +
                              encodeURIComponent(ref) +
                              "/attachments/" +
                              i,
                          ),
                        )
                          .then((v) => {
                            const a = document.createElement("a");
                            a.download =
                              String(m.path).split("/").pop() || "attachment";
                            a.href =
                              "data:application/octet-stream;base64," +
                              v.base64;
                            a.click();
                          })
                          .catch((e) => setError(e.message))
                      }
                    >
                      下载 {String(m.path)}
                    </button>
                  ),
                )}
              {tab === "models" &&
                !!health.admin &&
                ((detail.profiles as Row[]) || [])
                  .filter((p) => p.selectable && p.enabled)
                  .map((p) => (
                    <button
                      key={String(p.id)}
                      onClick={() =>
                        void act(() =>
                          api(
                            "/admin/models/" +
                              encodeURIComponent(String(p.id)) +
                              "/select",
                            "POST",
                          ),
                        )
                      }
                    >
                      选择 {String(p.id)}
                    </button>
                  ))}
              {tab === "tasks" &&
                ["run", "pause", "resume", "cancel", "result"].map((c, i) => (
                  <button
                    key={c}
                    disabled={busy}
                    onClick={() => {
                      if (c === "result")
                        void api(url("/tasks/" + run + "/result"))
                          .then(setDetail)
                          .catch((e) => setError(e.message));
                      else
                        void act(() =>
                          api(url("/tasks/" + run + "/" + c), "POST"),
                        );
                    }}
                  >
                    {["运行", "暂停", "恢复", "取消任务", "查看成果"][i]}
                  </button>
                ))}
              {tab === "accounts" &&
                !!health.admin &&
                (detail.platform === "generic_website"
                  ? ["authorize", "finish-login", "revoke"]
                  : ["authorize", "revoke"]
                ).map((c) => (
                  <button
                    key={c}
                    disabled={busy}
                    onClick={() => {
                      if (c === "revoke" && !confirm("确认撤销该账号？"))
                        return;
                      void act(async () => {
                        const v = await api(
                          url("/accounts/" + detail.account_id + "/" + c),
                          "POST",
                        );
                        if (v.authorization_url)
                          window.location.assign(v.authorization_url);
                      });
                    }}
                  >
                    {c === "authorize"
                      ? "核验身份 / 授权"
                      : c === "finish-login"
                        ? "完成登录"
                        : "撤销账号"}
                  </button>
                ))}
              {tab === "drafts" &&
                ["review", "request-approval", "publish"].map((c, i) => (
                  <button
                    key={c}
                    disabled={busy}
                    onClick={() =>
                      void act(() =>
                        api(
                          url(
                            (c === "publish"
                              ? "/platform-actions/"
                              : "/drafts/") +
                              detail._id +
                              "/" +
                              c +
                              "?request=" +
                              encodeURIComponent(String(detail.request_id)),
                          ),
                          "POST",
                          c === "review"
                            ? { accept: true, draft_hash: detail.draft_hash }
                            : undefined,
                        ),
                      )
                    }
                  >
                    {["复核此稿", "请求审批", "发布已批准版本"][i]}
                  </button>
                ))}
              {tab === "desktops" && (
                <>
                  <button
                    disabled={busy}
                    onClick={() => {
                      setError("");
                      setImage("");
                      void api(
                        url(
                          "/desktops/" +
                            encodeURIComponent(String(detail.name)) +
                            "/screenshot",
                        ),
                        "POST",
                      )
                        .then((v) => setImage(v.png))
                        .catch((e) =>
                          setError(
                            e instanceof ApiError && e.status === 409
                              ? "截图需要有效的桌面操作授权。要直接查看桌面，请点击“接管桌面”。"
                              : e.message,
                          ),
                        );
                    }}
                  >
                    查看截图
                  </button>
                  <button
                    disabled={busy}
                    onClick={() =>
                      void act(() =>
                        api(
                          url(
                            "/desktops/" +
                              encodeURIComponent(String(detail.name)) +
                              "/release",
                          ),
                          "POST",
                        ),
                      )
                    }
                  >
                    结束接管
                  </button>
                </>
              )}
              {tab === "desktops" && (
                <button
                  disabled={busy}
                  onClick={() => {
                    const viewer = window.open("about:blank", "_blank");
                    if (!viewer) {
                      setError("请允许此控制台打开桌面窗口");
                      return;
                    }
                    viewer.opener = null;
                    setError("");
                    void api(
                      url(
                        "/desktops/" +
                          encodeURIComponent(String(detail.name)) +
                          "/takeover",
                      ),
                      "POST",
                    )
                      .then((v) => viewer.location.replace(v.viewer))
                      .catch((e) => {
                        viewer.close();
                        setError(e.message);
                      });
                  }}
                >
                  接管桌面
                </button>
              )}
            </div>
            {image && (
              <img alt="授权桌面截图" src={"data:image/png;base64," + image} />
            )}
          </article>
        )}
      </main>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
