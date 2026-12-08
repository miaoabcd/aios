import {
  createContext,
  Fragment,
  useCallback,
  useContext,
  useEffect,
  useId,
  useRef,
  useState,
  type ButtonHTMLAttributes,
  type ReactNode,
} from "react";
import type { Api } from "./lib/api";
import type { Route } from "./lib/hooks";
import { shortId, statusInfo, type Tone } from "./lib/text";

export const cx = (...names: (string | false | null | undefined)[]) =>
  names.filter(Boolean).join(" ");

export type AppState = {
  api: Api;
  /** The signed-in identity, or "" when the controller does not report it. */
  principal: string;
  /** Every project this identity can open. */
  projects: string[];
  project: string;
  admin: boolean;
  stopped: boolean;
  route: Route;
  navigate: (next: Partial<Route>, replace?: boolean) => void;
};
export const AppContext = createContext<AppState>(null as unknown as AppState);
export const useApp = () => useContext(AppContext);

const PATHS = {
  check: "M3.5 8.5l3 3 6-7",
  x: "M4 4l8 8M12 4l-8 8",
  alert: "M8 2.6l6 10.4H2L8 2.6zM8 6.6v3M8 11.3v.2",
  clock: "M8 4.6V8l2.2 1.5M14 8A6 6 0 1 1 2 8a6 6 0 0 1 12 0z",
  dot: "M5.6 8a2.4 2.4 0 1 0 4.8 0a2.4 2.4 0 1 0-4.8 0",
  spinner: "M8 2a6 6 0 1 0 6 6",
  copy: "M6 6V3.5h6.5V10H10M3.5 6H10v6.5H3.5z",
  refresh:
    "M13 3.5v3.2H9.8M3 12.5V9.3h3.2M4 6.4a4.6 4.6 0 0 1 8.5-.9M12 9.6a4.6 4.6 0 0 1-8.5.9",
  menu: "M2.5 4.5h11M2.5 8h11M2.5 11.5h11",
  plus: "M8 3v10M3 8h10",
  sun: "M8 5.2a2.8 2.8 0 1 0 0 5.6a2.8 2.8 0 0 0 0-5.6zM8 1.5v1.4M8 13.1v1.4M1.5 8h1.4M13.1 8h1.4M3.4 3.4l1 1M11.6 11.6l1 1M3.4 12.6l1-1M11.6 4.4l1-1",
  moon: "M13 9.6A5.4 5.4 0 0 1 6.4 3a5.4 5.4 0 1 0 6.6 6.6z",
  auto: "M8 2.5a5.5 5.5 0 1 0 0 11zM8 2.5a5.5 5.5 0 0 1 0 11",
  stop: "M5.4 2.5h5.2l2.9 2.9v5.2l-2.9 2.9H5.4l-2.9-2.9V5.4zM8 5.5v3M8 10.6v.2",
  globe:
    "M2 8h12M8 2c2 2 2 10 0 12M8 2c-2 2-2 10 0 12M14 8A6 6 0 1 1 2 8a6 6 0 0 1 12 0z",
  send: "M14 2L7.2 8.8M14 2l-4.3 12-2.5-5.2L2 6.3z",
  task: "M5.5 4h7M5.5 8h7M5.5 12h7M2.8 4h.2M2.8 8h.2M2.8 12h.2",
  arrow: "M3 8h10M9 4l4 4-4 4",
  info: "M8 7.2v4M8 4.8v.2M14 8A6 6 0 1 1 2 8a6 6 0 0 1 12 0z",
} as const;

export type IconName = keyof typeof PATHS;

export function Icon({
  name,
  size = 14,
  className,
}: {
  name: IconName;
  size?: number;
  className?: string;
}) {
  return (
    <svg
      viewBox="0 0 16 16"
      width={size}
      height={size}
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={cx(name === "spinner" && "spin", className)}
    >
      <path d={PATHS[name]} />
    </svg>
  );
}

export const TONE_ICON: Record<Tone, IconName> = {
  neutral: "dot",
  active: "spinner",
  good: "check",
  warning: "clock",
  serious: "alert",
  critical: "x",
};
export const toneClass = (tone: Tone) =>
  tone === "neutral" ? "" : "tone-" + tone;

/** A state is always an icon plus a label, never colour alone. */
export function Badge({
  tone = "neutral",
  title,
  children,
}: {
  tone?: Tone;
  title?: string;
  children: ReactNode;
}) {
  return (
    <span className={cx("badge", toneClass(tone))} title={title}>
      <Icon name={TONE_ICON[tone]} size={12} />
      {children}
    </span>
  );
}

export function Status({ value }: { value: unknown }) {
  const { label, tone } = statusInfo(value);
  return (
    <Badge tone={tone} title={String(value ?? "")}>
      {label}
    </Badge>
  );
}

type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: "default" | "primary" | "danger" | "danger-solid" | "ghost";
  small?: boolean;
  busy?: boolean;
};

export function Button({
  variant = "default",
  small,
  busy,
  className,
  children,
  disabled,
  type = "button",
  ...rest
}: ButtonProps) {
  return (
    <button
      type={type}
      className={cx(
        "btn",
        variant !== "default" && "btn-" + variant,
        small && "btn-sm",
        className,
      )}
      disabled={disabled || busy}
      {...rest}
    >
      {busy && <Icon name="spinner" />}
      {children}
    </button>
  );
}

export function Card({
  title,
  actions,
  children,
  className,
}: {
  title?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={cx("card", className)}>
      {(title || actions) && (
        <header className="card-head">
          <h2 className="card-title">{title}</h2>
          <div className="flex items-center gap-2">{actions}</div>
        </header>
      )}
      {children}
    </section>
  );
}

export function Notice({
  tone = "neutral",
  role,
  children,
  action,
}: {
  tone?: Tone;
  role?: "alert" | "status";
  children: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className={cx("alert", toneClass(tone))} role={role}>
      <Icon name={tone === "neutral" ? "info" : TONE_ICON[tone]} />
      <div className="min-w-0 flex-1">{children}</div>
      {action}
    </div>
  );
}

export function Loading({ label = "正在加载…" }: { label?: string }) {
  return (
    <p className="flex items-center gap-2 px-4 py-8 text-ink-3">
      <Icon name="spinner" />
      {label}
    </p>
  );
}

export function Empty({
  title,
  hint,
  action,
}: {
  title: string;
  hint?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="grid justify-items-center gap-1 px-4 py-10 text-center">
      <p className="font-medium text-ink-2">{title}</p>
      {hint && <p className="hint max-w-md">{hint}</p>}
      {action && <div className="mt-2">{action}</div>}
    </div>
  );
}

/** Shared loading, failure and empty states for a polled list. */
export function Loaded({
  loading,
  error,
  reload,
  children,
}: {
  loading: boolean;
  error: string;
  reload: () => void;
  children: ReactNode;
}) {
  if (loading) return <Loading />;
  return (
    <>
      {error && (
        <div className="p-3">
          <Notice
            tone="critical"
            action={
              <Button small onClick={reload}>
                重试
              </Button>
            }
          >
            {error}
          </Notice>
        </div>
      )}
      {children}
    </>
  );
}

export function KeyValue({ items }: { items: [string, ReactNode][] }) {
  return (
    <dl className="kv">
      {items
        .filter(([, value]) => value != null && value !== "" && value !== false)
        .map(([key, value]) => (
          <Fragment key={key}>
            <dt>{key}</dt>
            <dd>{value}</dd>
          </Fragment>
        ))}
    </dl>
  );
}

export function RawData({
  value,
  label = "原始数据",
}: {
  value: unknown;
  label?: string;
}) {
  return (
    <details>
      <summary className="hint">{label}</summary>
      <pre className="code-block mt-2">{JSON.stringify(value, null, 2)}</pre>
    </details>
  );
}

export function Copy({ value, full }: { value: string; full?: boolean }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      className="mono inline-flex max-w-full items-center gap-1.5 text-left hover:text-accent-ink"
      title={"复制 " + value}
      onClick={() =>
        void navigator.clipboard?.writeText(value).then(
          () => {
            setDone(true);
            window.setTimeout(() => setDone(false), 1200);
          },
          () => undefined,
        )
      }
    >
      <span className="min-w-0 break-all">{full ? value : shortId(value)}</span>
      <Icon name={done ? "check" : "copy"} size={12} />
    </button>
  );
}

/** A ratio against a limit. The track is a lighter step of the fill's own colour. */
export function Meter({
  value,
  max,
  label,
}: {
  value: number;
  max: number;
  label: string;
}) {
  const ratio = max > 0 ? Math.min(1, value / max) : 1;
  return (
    <div
      className={cx(
        "meter",
        ratio >= 1 ? "tone-critical" : ratio >= 0.8 && "tone-warning",
      )}
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={max}
      aria-valuenow={value}
    >
      <span style={{ width: `${ratio * 100}%` }} />
    </div>
  );
}

export function Segmented<T extends string>({
  label,
  options,
  value,
  onChange,
}: {
  label: string;
  options: { value: T; label: string; count?: number }[];
  value: T;
  onChange: (value: T) => void;
}) {
  return (
    <div className="segmented" role="group" aria-label={label}>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          aria-pressed={option.value === value}
          onClick={() => onChange(option.value)}
        >
          {option.label}
          {option.count !== undefined && (
            <span className="count">{option.count}</span>
          )}
        </button>
      ))}
    </div>
  );
}

export type Column<T> = {
  title: string;
  cell: (row: T) => ReactNode;
  className?: string;
};

export function DataTable<T>({
  label,
  columns,
  rows,
  onRow,
}: {
  label: string;
  columns: Column<T>[];
  rows: T[];
  onRow?: (row: T) => void;
}) {
  return (
    <div className="overflow-x-auto">
      <table className="table" aria-label={label}>
        <thead>
          <tr>
            {columns.map((column) => (
              <th key={column.title} scope="col">
                {column.title}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, index) => (
            <tr
              key={index}
              className={onRow ? "clickable" : undefined}
              onClick={onRow ? () => onRow(row) : undefined}
            >
              {columns.map((column) => (
                <td key={column.title} className={column.className}>
                  {column.cell(row)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** A link to a task in the project it belongs to, or its ID when this identity cannot open it. */
export function TaskLink({
  run,
  project,
  owner,
}: {
  run: unknown;
  project?: unknown;
  owner?: unknown;
}) {
  const app = useApp();
  if (!run) return null;
  const home = typeof project === "string" && project ? project : app.project;
  const foreign =
    typeof owner === "string" &&
    !!owner &&
    !!app.principal &&
    owner !== app.principal;
  if (foreign || !app.projects.includes(home))
    return (
      <span className="grid gap-0.5">
        <Copy value={String(run)} />
        <span className="hint">
          属于{foreign ? `用户 ${String(owner)} 的` : ""}项目 {home}
          ，当前身份不能查看这个任务。
        </span>
      </span>
    );
  return (
    <button
      type="button"
      className="mono text-accent-ink hover:underline"
      title={"打开任务 " + String(run)}
      onClick={(e) => {
        e.stopPropagation();
        app.navigate({ project: home, page: "tasks", id: String(run) });
      }}
    >
      {shortId(run, 12, 4)}
    </button>
  );
}

export function Split({
  detail,
  children,
}: {
  detail: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className={cx("split", !!detail && "open")}>
      <div className="grid min-w-0 gap-4">{children}</div>
      {detail}
    </div>
  );
}

export function Panel({
  label,
  title,
  badge,
  onClose,
  children,
  footer,
}: {
  label: string;
  title: ReactNode;
  badge?: ReactNode;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
}) {
  useEffect(() => {
    const escape = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !document.querySelector("dialog[open]"))
        onClose();
    };
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, [onClose]);
  return (
    <section className="panel" aria-label={label}>
      <header className="card-head items-start py-3">
        <div className="grid min-w-0 gap-1.5">
          <h2 className="card-title break-words">{title}</h2>
          {badge && (
            <div className="flex flex-wrap items-center gap-2">{badge}</div>
          )}
        </div>
        <Button
          variant="ghost"
          className="btn-icon"
          aria-label="关闭详情"
          title="关闭（Esc）"
          onClick={onClose}
        >
          <Icon name="x" />
        </Button>
      </header>
      <div className="panel-body">{children}</div>
      {footer && (
        <footer className="flex flex-wrap items-center gap-2 border-t border-line p-3">
          {footer}
        </footer>
      )}
    </section>
  );
}

export function Dialog({
  open,
  title,
  wide,
  onClose,
  children,
}: {
  open: boolean;
  title: string;
  wide?: boolean;
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const heading = useId();
  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open && !dialog.open) dialog.showModal();
    if (!open && dialog.open) dialog.close();
  }, [open]);
  return (
    <dialog
      ref={ref}
      className={wide ? "wide" : undefined}
      aria-labelledby={heading}
      onClose={onClose}
      onClick={(e) => {
        if (e.target === ref.current) onClose();
      }}
    >
      {open && (
        <>
          <header className="card-head">
            <h2 className="card-title" id={heading}>
              {title}
            </h2>
            <Button
              variant="ghost"
              className="btn-icon"
              aria-label="关闭"
              onClick={onClose}
            >
              <Icon name="x" />
            </Button>
          </header>
          <div className="grid gap-4 p-4">{children}</div>
        </>
      )}
    </dialog>
  );
}

type Confirmation = {
  title: string;
  body?: ReactNode;
  action: string;
  danger?: boolean;
};
type Toast = { id: number; text: string; tone: Tone };
type FeedbackState = {
  toast: (text: string, tone?: Tone) => void;
  confirm: (request: Confirmation) => Promise<boolean>;
};
const Feedback = createContext<FeedbackState>(null as unknown as FeedbackState);
export const useFeedback = () => useContext(Feedback);

export function FeedbackProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [asking, setAsking] = useState<Confirmation | null>(null);
  const answer = useRef<(ok: boolean) => void>(undefined);
  const toast = useCallback((text: string, tone: Tone = "good") => {
    const id = Date.now() + Math.random();
    setToasts((list) => [...list.slice(-3), { id, text, tone }]);
    window.setTimeout(
      () => setToasts((list) => list.filter((item) => item.id !== id)),
      tone === "good" ? 4000 : 8000,
    );
  }, []);
  const confirm = useCallback(
    (request: Confirmation) =>
      new Promise<boolean>((resolve) => {
        answer.current = resolve;
        setAsking(request);
      }),
    [],
  );
  const settle = (ok: boolean) => {
    answer.current?.(ok);
    answer.current = undefined;
    setAsking(null);
  };
  return (
    <Feedback.Provider value={{ toast, confirm }}>
      {children}
      <Dialog
        open={asking !== null}
        title={asking?.title ?? ""}
        onClose={() => settle(false)}
      >
        {asking?.body && <div className="text-ink-2">{asking.body}</div>}
        <div className="flex justify-end gap-2">
          <Button onClick={() => settle(false)}>返回</Button>
          <Button
            variant={asking?.danger ? "danger-solid" : "primary"}
            onClick={() => settle(true)}
          >
            {asking?.action}
          </Button>
        </div>
      </Dialog>
      {/* A live region without a role keeps page-level status and alert messages unique. */}
      <div className="toasts" aria-live="polite">
        {toasts.map((item) => (
          <div key={item.id} className={cx("toast", toneClass(item.tone))}>
            <Icon name={TONE_ICON[item.tone]} />
            <p className="min-w-0 flex-1">{item.text}</p>
            <button
              type="button"
              aria-label="关闭提示"
              className="text-ink-3"
              onClick={() =>
                setToasts((list) =>
                  list.filter((entry) => entry.id !== item.id),
                )
              }
            >
              <Icon name="x" size={12} />
            </button>
          </div>
        ))}
      </div>
    </Feedback.Provider>
  );
}

/** Run one action at a time per key and expose which ones are in flight. */
export function useActions() {
  const [pending, setPending] = useState<Record<string, boolean>>({});
  const [error, setError] = useState("");
  const run = useCallback(
    async (key: string, action: () => Promise<unknown>) => {
      setError("");
      setPending((p) => ({ ...p, [key]: true }));
      try {
        await action();
        return true;
      } catch (e) {
        setError(e instanceof Error ? e.message : "操作未完成");
        return false;
      } finally {
        setPending((p) => ({ ...p, [key]: false }));
      }
    },
    [],
  );
  return { pending, error, setError, run };
}
