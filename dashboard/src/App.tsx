import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createApi, message, scoped } from "./lib/api";
import {
  currentRoute,
  usePoll,
  useRoute,
  useTheme,
  type Theme,
} from "./lib/hooks";
import { Agents } from "./pages/Agents";
import { Approvals } from "./pages/Approvals";
import { Desktops } from "./pages/Desktops";
import { Events, Publications, Sessions, Usage } from "./pages/Records";
import { Models } from "./pages/Models";
import { ProjectLimits } from "./pages/ProjectLimits";
import { Studio } from "./pages/Studio";
import { ProjectSkills } from "./pages/ProjectSkills";
import { ProjectMembers } from "./pages/ProjectMembers";
import { ProjectPermissions } from "./pages/ProjectPermissions";
import { ProjectModelPolicy } from "./pages/ProjectModelPolicy";
import { ProjectWorkers } from "./pages/ProjectWorkers";
import { Accounts, Drafts } from "./pages/Publishing";
import { Schedules } from "./pages/Schedules";
import { Tasks } from "./pages/Tasks";
import {
  AppContext,
  Badge,
  Button,
  Dialog,
  Empty,
  FeedbackProvider,
  Icon,
  Notice,
  cx,
  useApp,
  useFeedback,
  type IconName,
} from "./ui";

type Health = {
  status: "ready" | "stopped";
  admin: boolean;
  principal?: string;
};
type Session = { token: string; health: Health };

const NAV: { title: string; admin?: boolean; items: [string, string][] }[] = [
  {
    title: "工作",
    items: [
      ["tasks", "任务"],
      ["studio", "制作台"],
      ["schedules", "定时任务"],
      ["approvals", "审批"],
      ["desktops", "桌面"],
    ],
  },
  {
    title: "团队",
    items: [
      ["agents", "智能体"],
      ["skills", "项目技能"],
      ["sessions", "会话"],
      ["usage", "用量"],
    ],
  },
  {
    title: "发布",
    items: [
      ["accounts", "外部账号"],
      ["drafts", "草稿"],
      ["publications", "发布记录"],
    ],
  },
  {
    title: "项目设置",
    admin: true,
    items: [
      ["members", "项目成员"],
      ["workers", "项目 Worker"],
      ["model-policy", "模型与数据权限"],
      ["permissions", "项目权限"],
      ["limits", "项目限额"],
    ],
  },
  {
    title: "系统",
    items: [
      ["models", "模型"],
      ["events", "事件"],
    ],
  },
];
const TITLES: Record<string, string> = Object.fromEntries(
  NAV.flatMap((group) => group.items),
);
const ADMIN_PAGES = new Set(
  NAV.filter((group) => group.admin).flatMap((group) =>
    group.items.map(([key]) => key),
  ),
);
const THEMES: Record<Theme, [string, IconName, Theme]> = {
  system: ["跟随系统", "auto", "light"],
  light: ["浅色", "sun", "dark"],
  dark: ["深色", "moon", "system"],
};

function Login({
  notice,
  onSession,
}: {
  notice: string;
  onSession: (session: Session) => void;
}) {
  const [secret, setSecret] = useState("");
  const [error, setError] = useState(notice);
  const [busy, setBusy] = useState(false);
  return (
    <main className="grid min-h-screen place-items-center p-4">
      <form
        className="card grid w-full max-w-sm gap-4 p-7"
        onSubmit={(e) => {
          e.preventDefault();
          setBusy(true);
          setError("");
          createApi(
            secret,
            () => undefined,
          )<Health>("/health")
            .then((health) => onSession({ token: secret, health }))
            .catch((err) => setError(message(err)))
            .finally(() => setBusy(false));
        }}
      >
        <div>
          <p className="text-[13px] font-semibold text-ink-3">Personal AI OS</p>
          <h1 className="text-xl font-semibold">控制台登录</h1>
        </div>
        <label className="field">
          访问令牌
          <input
            autoComplete="off"
            autoFocus
            type="password"
            value={secret}
            onChange={(e) => setSecret(e.target.value)}
            required
          />
        </label>
        <Button type="submit" variant="primary" busy={busy}>
          登录
        </Button>
        {error && (
          <p role="alert" className="text-danger-ink">
            {error}
          </p>
        )}
        <p className="hint">
          令牌只保存在本页内存中，刷新或关闭页面后需要重新登录。
        </p>
      </form>
    </main>
  );
}

function CreateProject({
  open,
  onClose,
  onCreated,
}: {
  open: boolean;
  onClose: () => void;
  onCreated: (name: string, directory: string) => void;
}) {
  const { api } = useApp();
  const [name, setName] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  return (
    <Dialog open={open} title="创建项目" onClose={onClose}>
      <form
        className="grid gap-4"
        onSubmit={(e) => {
          e.preventDefault();
          setBusy(true);
          setError("");
          api<{ directory?: string }>("/projects", "POST", { name })
            .then((result) => {
              onCreated(name, result.directory ?? "");
              setName("");
            })
            .catch((err) => setError(message(err)))
            .finally(() => setBusy(false));
        }}
      >
        <label className="field">
          项目 ID
          <input
            autoFocus
            required
            maxLength={128}
            placeholder="例如 market-research"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </label>
        <p className="hint">
          可使用字母、数字、点、下划线和连字符。创建后会显示项目目录的实际路径。
        </p>
        {error && (
          <p role="alert" className="text-danger-ink">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button onClick={onClose}>返回</Button>
          <Button type="submit" variant="primary" busy={busy}>
            创建
          </Button>
        </div>
      </form>
    </Dialog>
  );
}

function Console({
  session,
  signout,
  theme,
  setTheme,
}: {
  session: Session;
  signout: (ended: Session, reason?: string) => void;
  theme: Theme;
  setTheme: (theme: Theme) => void;
}) {
  const api = useMemo(
    () =>
      createApi(session.token, () =>
        signout(session, "身份令牌已失效，请重新登录"),
      ),
    [session, signout],
  );
  const { route, navigate } = useRoute();
  const { confirm, toast } = useFeedback();
  const [menu, setMenu] = useState(false);
  const [creating, setCreating] = useState(false);
  const [added, setAdded] = useState<string[]>([]);
  const [created, setCreated] = useState<{
    name: string;
    directory: string;
  } | null>(null);
  const health = usePoll(
    "health",
    (signal) => api<Health>("/health", "GET", undefined, signal),
    10000,
  );
  const known = usePoll(
    "projects",
    (signal) => api<string[]>("/projects", "GET", undefined, signal),
    30000,
  );
  const state = health.data ?? session.health;
  const admin = state.admin;
  const stopped = state.status === "stopped";
  const production = usePoll(
    admin ? "production" : "",
    (signal) =>
      api<{ status: string; stale: string[]; issues: Record<string, number> }>(
        "/health/production",
        "GET",
        undefined,
        signal,
      ),
    60000,
  );
  const labels: Record<string, string> = {
    overdue_schedules: "定时计划逾期",
    expired_leases: "执行租约过期",
    drive_blocked: "Drive 交付受阻",
    drive_delayed: "Drive 交付延迟",
    video_quarantine: "视频算力待核对",
    model_cooldown: "模型暂不可用",
    telegram_delayed: "Telegram 回执延迟",
    probe_failures: "探测未通过",
  };
  const projects = useMemo(
    () =>
      known.data
        ? admin
          ? [...new Set([...known.data, ...added])]
          : known.data
        : null,
    [known.data, added, admin],
  );
  const project = projects?.includes(route.project) ? route.project : "";
  const page =
    Object.hasOwn(TITLES, route.page) && (admin || !ADMIN_PAGES.has(route.page))
      ? route.page
      : "tasks";
  useEffect(() => {
    if (!projects) return;
    // A choice made after this render (picking a project as the list arrives) has already
    // moved the address. Its own render runs this again, so it must not be overridden here.
    const live = currentRoute();
    if (
      live.project !== route.project ||
      live.page !== route.page ||
      live.id !== route.id
    )
      return;
    const target = projects.includes(route.project)
      ? route.project
      : (projects[0] ?? "");
    if (target !== route.project || page !== route.page)
      navigate(
        { project: target, page, id: target === route.project ? route.id : "" },
        true,
      );
  }, [projects, route.project, route.page, route.id, page, navigate]);
  const approvals = usePoll(
    project ? "approvals:" + project : "",
    (signal) =>
      api<{ count: number; has_more: boolean }>(
        scoped("/approvals/count", project),
        "GET",
        undefined,
        signal,
      ),
    5000,
  );
  const waiting = approvals.data?.count ?? 0;
  const waitingLabel = approvals.data?.has_more
    ? waiting + "+"
    : String(waiting);
  const principal = state.principal ?? "";
  const app = useMemo(
    () => ({
      api,
      principal,
      projects: projects ?? [],
      project,
      admin,
      stopped,
      route: { ...route, project, page },
      navigate,
    }),
    [api, principal, projects, project, admin, stopped, route, page, navigate],
  );

  async function toggleStop() {
    const stop = !stopped;
    const agreed = await confirm(
      stop
        ? {
            title: "紧急停止所有项目？",
            body: "所有项目立即停止：排队、暂停和等待中的任务会被取消，运行中的任务收到取消请求，待审批的动作失效，桌面接管结束。已取消的任务不会随恢复调度自动回来。",
            action: "紧急停止",
            danger: true,
          }
        : {
            title: "恢复调度？",
            body: "请先核对仍在运行的任务和已领取的发布动作，确认对账完毕后再恢复。",
            action: "恢复调度",
          },
    );
    if (!agreed) return;
    try {
      await api("/admin/" + (stop ? "stop" : "resume"), "POST");
      toast(stop ? "已全局停止" : "已恢复调度", stop ? "warning" : "good");
      health.reload();
    } catch (e) {
      toast(message(e), "critical");
    }
  }

  const pages: Record<string, () => ReactNode> = {
    tasks: () => <Tasks />,
    schedules: () => <Schedules />,
    approvals: () => <Approvals key={project} refreshCount={approvals.reload} />,
    desktops: () => <Desktops />,
    agents: () => <Agents />,
    sessions: () => <Sessions />,
    usage: () => <Usage />,
    accounts: () => <Accounts />,
    drafts: () => <Drafts />,
    publications: () => <Publications />,
    "model-policy": () => <ProjectModelPolicy />,
    workers: () => <ProjectWorkers project={project} api={api} />,
    members: () => <ProjectMembers />,
    studio: () => <Studio />,
    skills: () => <ProjectSkills />,
    permissions: () => <ProjectPermissions project={project} api={api} />,
    limits: () => <ProjectLimits project={project} api={api} />,
    models: () => <Models />,
    events: () => <Events token={session.token} />,
  };
  const [themeLabel, themeIcon, nextTheme] = THEMES[theme];

  return (
    <AppContext.Provider value={app}>
      <div className="shell">
        <div className="topbar">
          <Button
            variant="ghost"
            className="btn-icon"
            aria-label="打开导航"
            onClick={() => setMenu(true)}
          >
            <Icon name="menu" size={16} />
          </Button>
          <span className="min-w-0 flex-1 truncate font-semibold">
            {project || "Personal AI OS"}
          </span>
          {waiting > 0 && (
            <Button small onClick={() => navigate({ page: "approvals" })}>
              待审批 <span className="count count-alert">{waitingLabel}</span>
            </Button>
          )}
        </div>
        {menu && <div className="scrim" onClick={() => setMenu(false)} />}
        <aside className={cx("sidebar", menu && "open")}>
          <strong className="px-2 text-[15px] font-semibold tracking-tight">
            Personal AI OS
          </strong>
          <div className="grid gap-2 px-1">
            <label className="field">
              当前项目
              <select
                value={project}
                onChange={(e) => navigate({ project: e.target.value, page })}
              >
                {(projects ?? []).map((name) => (
                  <option key={name}>{name}</option>
                ))}
              </select>
            </label>
            {admin && (
              <Button small onClick={() => setCreating(true)}>
                <Icon name="plus" size={12} />
                创建项目
              </Button>
            )}
          </div>
          <nav className="grid gap-3" aria-label="主导航">
            {NAV.filter((group) => admin || !group.admin).map((group) => (
              <div key={group.title} className="grid gap-0.5">
                <p className="nav-title">{group.title}</p>
                {group.items.map(([key, title]) => (
                  <button
                    key={key}
                    type="button"
                    className="nav-item"
                    aria-current={page === key ? "page" : undefined}
                    title={
                      key === "approvals" && waiting
                        ? `${waitingLabel} 项待审批`
                        : undefined
                    }
                    onClick={() => {
                      navigate({ page: key });
                      setMenu(false);
                    }}
                  >
                    {title}
                    {key === "approvals" && waiting > 0 && (
                      <span className="count count-alert" aria-hidden="true">
                        {waitingLabel}
                      </span>
                    )}
                  </button>
                ))}
              </div>
            ))}
          </nav>
          <div className="mt-auto grid gap-1 pt-2">
            <button
              type="button"
              className="nav-item justify-start"
              onClick={() => setTheme(nextTheme)}
            >
              <Icon name={themeIcon} />
              主题：{themeLabel}
            </button>
            <button
              type="button"
              className="nav-item"
              onClick={() => signout(session)}
            >
              退出登录
            </button>
          </div>
        </aside>
        <main className="page">
          <header className="mb-4 flex flex-wrap items-center justify-between gap-3">
            <div className="min-w-0">
              <p className="hint">项目 / {project || "暂无可用项目"}</p>
              <h1 className="text-xl font-semibold">{TITLES[page]}</h1>
            </div>
            <div className="flex items-center gap-2">
              <Badge
                tone={stopped ? "critical" : health.error ? "serious" : "good"}
              >
                {stopped
                  ? "全局已停止"
                  : health.error
                    ? "连接中断"
                    : "控制器在线"}
              </Badge>
              {admin && (
                <Button
                  variant={stopped ? "primary" : "danger"}
                  onClick={() => void toggleStop()}
                >
                  {!stopped && <Icon name="stop" />}
                  {stopped ? "恢复调度" : "紧急停止"}
                </Button>
              )}
            </div>
          </header>
          <div className="grid gap-4">
            {admin && !stopped && production.error && (
              <Notice tone="serious">暂时无法核对后台服务状态。</Notice>
            )}
            {admin &&
              !stopped &&
              !production.error &&
              production.data?.status === "degraded" && (
                <Notice tone="serious">
                  后台需要检查。
                  {[
                    ...production.data.stale.map((name) => name + " 心跳中断"),
                    ...Object.entries(production.data.issues)
                      .filter(([, count]) => count > 0)
                      .map(
                        ([key, count]) => (labels[key] ?? key) + " " + count,
                      ),
                  ].join("，")}
                </Notice>
              )}
            {stopped && (
              <Notice tone="critical">
                全局已停止。新任务和外部操作不会执行；恢复调度前请核对仍在运行的任务和已领取的发布动作。
              </Notice>
            )}
            {created && (
              <Notice
                tone="good"
                action={
                  <Button
                    small
                    variant="ghost"
                    onClick={() => setCreated(null)}
                  >
                    知道了
                  </Button>
                }
              >
                <div role="group" aria-label="项目已创建">
                  已创建项目 <strong>{created.name}</strong>
                  {created.directory && (
                    <>
                      ，项目目录 <code>{created.directory}</code>
                    </>
                  )}
                </div>
              </Notice>
            )}
            {known.error && !projects ? (
              <Notice tone="critical">{known.error}</Notice>
            ) : !projects ? null : !project ? (
              <div className="card">
                <Empty
                  title={admin ? "还没有项目" : "暂无已分配项目"}
                  hint={
                    admin
                      ? "创建项目后可在「项目成员」中分配给用户。"
                      : "请联系超级用户分配项目。"
                  }
                  action={
                    admin && (
                      <Button
                        variant="primary"
                        onClick={() => setCreating(true)}
                      >
                        创建项目
                      </Button>
                    )
                  }
                />
              </div>
            ) : (
              <div key={project + ":" + page} className="grid gap-4">
                {pages[page]()}
              </div>
            )}
          </div>
        </main>
      </div>
      {admin && (
        <CreateProject
          open={creating}
          onClose={() => setCreating(false)}
          onCreated={(name, directory) => {
            setCreating(false);
            setAdded((list) => [...list, name]);
            setCreated({ name, directory });
            known.reload();
            navigate({ project: name, page });
          }}
        />
      )}
    </AppContext.Provider>
  );
}

export function App() {
  const { theme, setTheme } = useTheme();
  const [session, setSession] = useState<Session | null>(null);
  const [notice, setNotice] = useState("");
  // The session on screen. Only it can be ended: a refusal that reaches an earlier session's
  // request says nothing about the identity that has signed in since.
  const current = useRef<Session | null>(null);
  const signout = useCallback((ended: Session, reason = "") => {
    if (current.current !== ended) return;
    current.current = null;
    // A deliberate sign-out also forgets where the previous identity was working.
    if (!reason) history.replaceState(null, "", "#/");
    setNotice(reason);
    setSession(null);
  }, []);
  if (!session)
    return (
      <Login
        key={notice}
        notice={notice}
        onSession={(next) => {
          current.current = next;
          setNotice("");
          setSession(next);
        }}
      />
    );
  return (
    <FeedbackProvider>
      <Console
        key={session.token}
        session={session}
        signout={signout}
        theme={theme}
        setTheme={setTheme}
      />
    </FeedbackProvider>
  );
}
