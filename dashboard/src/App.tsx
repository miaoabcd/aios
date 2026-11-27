import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";

type Row = Record<string, unknown>;
type Tab =
  | "tasks"
  | "approvals"
  | "agents"
  | "sessions"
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
  sessions: "会话",
  desktops: "桌面",
  accounts: "外部账号",
  drafts: "草稿",
  publications: "发布记录",
  events: "事件",
  models: "模型",
  usage: "用量",
};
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
    [refresh, setRefresh] = useState(0),
    [health, setHealth] = useState<Row>({}),
    [busy, setBusy] = useState(false);
  async function api(
    path: string,
    method = "GET",
    body?: unknown,
    signal?: AbortSignal,
  ) {
    const res = await fetch(path, {
      method,
      signal,
      headers: {
        Authorization: "Bearer " + token,
        ...(body ? { "Content-Type": "application/json" } : {}),
      },
      body: body ? JSON.stringify(body) : undefined,
    });
    if (!res.ok)
      throw Error(
        res.status === 401
          ? "身份令牌无效"
          : res.status === 403
            ? "当前身份无权执行此操作"
            : "操作未完成，请核对参数和当前状态",
      );
    return res.json();
  }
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
  useEffect(() => {
    setRows([]);
    setDetail(null);
    setImage("");
    if (!project || !token) return;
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
  const label = (r: Row) =>
    String(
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
  const signout = () => {
    setToken("");
    setProjects([]);
    setProject("");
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
          {Object.entries(tabs).map(([k, t]) => (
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
                await api("/projects", "POST", { name: projectName });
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
                    ...(resource
                      ? { kind: resource.split(":")[0], resources: [resource] }
                      : {}),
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
                ].map((m) => (
                  <option key={m} value={m}>
                    {m || "自动"}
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
        {detail && (
          <article>
            <button className="close" onClick={() => setDetail(null)}>
              关闭
            </button>
            <h2>{label(detail)}</h2>
            <pre>{JSON.stringify(detail, null, 2)}</pre>
            <div className="actions">
              {tab === "approvals" &&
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
                        ),
                      )
                    }
                  >
                    {c === "approve" ? "批准此版本" : "拒绝"}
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
                    onClick={() =>
                      void api(
                        url(
                          "/desktops/" +
                            encodeURIComponent(String(detail.name)) +
                            "/screenshot",
                        ),
                        "POST",
                      )
                        .then((v) => setImage(v.png))
                        .catch((e) => setError(e.message))
                    }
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
