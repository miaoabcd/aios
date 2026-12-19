import { parse, parseNumberAndBigInt, stringify } from "lossless-json";
import { own } from "./text";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    /** The controller's own name for the refusal, when it gives one. */
    readonly code = "",
  ) {
    super(message);
  }
}

export type Api = <T = unknown>(
  path: string,
  method?: string,
  body?: unknown,
  signal?: AbortSignal,
  /** Receives the headers of a successful reply, for what the controller says beside the body. */
  headers?: (headers: Headers) => void,
) => Promise<T>;

const LIMITS: Record<string, string> = {
  daily_calls: "每日调用",
  daily_events: "每日事件",
  disk_bytes: "磁盘",
};

export function limitLabel(limit: unknown): string {
  return own(LIMITS, String(limit)) ?? String(limit ?? "项目限额");
}

type Refusal = { limit?: unknown; code?: unknown; detail?: unknown };

function failure(path: string, method: string, status: number, body: Refusal) {
  const quota = /^\/projects\/[^/]+\/limits$/.test(path);
  if (quota && method === "PUT" && status === 429)
    return "磁盘上限无法启用，请核对项目专用卷的挂载、容量和资源目录";
  if (quota && method === "PUT" && status === 409)
    return "无法保存限额，请检查该挂载卷是否已分配给其他项目";
  if (/\/(claude|codex)-model\?/.test(path) && status === 409)
    return "模型验证未通过，请核对模型 ID、本机 CLI 登录和可用额度";
  if (status === 422 && path.split("?")[0].endsWith("/permissions"))
    return "请填写有效的公网 HTTPS 来源，每行一个，仅包含主机和可选端口";
  if (status === 429)
    return `已达项目限额（${limitLabel(body.limit)}），额度恢复或调整限额后可继续`;
  if (body.code === "studio_error" && typeof body.detail === "string") return body.detail;
  if (body.code === "usage_upgrade_pending")
    return "正在补齐历史用量记录，升级完成后请刷新";
  if ((body.code === "site_capacity" || body.code === "site_permissions_busy" || body.code === "invalid_skill" || body.code === "schedule_conflict" || body.code === "project_data_denied") && typeof body.detail === "string")
    return body.detail;
  const fixed: Record<number, string> = {
    401: "身份令牌无效",
    403: "当前身份无权执行此操作",
    412: "权限已被修改，请重新加载后再编辑",
    422: "提交的内容格式不正确，请核对后重试",
    423: "项目权限正在使用，请结束本项目的浏览器、桌面会话或接管后再保存",
    503: "控制数据库暂时不可用，请稍后重试",
  };
  return fixed[status] ?? "操作未完成，请核对参数和当前状态";
}

export function createApi(token: string, expired: () => void): Api {
  return async <T>(
    path: string,
    method = "GET",
    body?: unknown,
    signal?: AbortSignal,
    headers?: (headers: Headers) => void,
  ) => {
    // Limits can exceed 2^53, so that endpoint keeps integers exact in both directions.
    const quota = /^\/projects\/[^/]+\/limits$/.test(path);
    let res: Response;
    try {
      res = await fetch(path, {
        method,
        signal,
        headers: {
          Authorization: "Bearer " + token,
          ...(body === undefined || body instanceof Blob
            ? {}
            : { "Content-Type": "application/json" }),
        },
        body:
          body instanceof Blob
            ? body
            : body === undefined
              ? undefined
              : quota
                ? stringify(body)
                : JSON.stringify(body),
      });
    } catch (e) {
      if (signal?.aborted) throw e;
      throw new ApiError(0, "无法连接控制器，请检查网络或 SSH 隧道");
    }
    if (!res.ok) {
      if (res.status === 401) expired();
      const raw: unknown = await res.json().catch(() => null);
      const body: Refusal = typeof raw === "object" && raw !== null ? raw : {};
      throw new ApiError(
        res.status,
        failure(path, method, res.status, body),
        typeof body.code === "string" ? body.code : "",
      );
    }
    headers?.(res.headers);
    return (
      quota
        ? parse(await res.text(), null, parseNumberAndBigInt)
        : await res.json()
    ) as T;
  };
}

export function scoped(path: string, project: string) {
  return (
    path +
    (path.includes("?") ? "&" : "?") +
    "project=" +
    encodeURIComponent(project)
  );
}

export const message = (e: unknown) =>
  e instanceof Error ? e.message : "操作未完成";
