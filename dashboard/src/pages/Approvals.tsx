import { useState } from "react";
import { ApiError, message, scoped, type Api } from "../lib/api";
import { here, useNow, usePoll } from "../lib/hooks";
import { bytes, clock, relative, stageLabel, toDate } from "../lib/text";
import {
  Button,
  Card,
  Copy,
  Empty,
  Icon,
  KeyValue,
  Loaded,
  Notice,
  Panel,
  RawData,
  Split,
  Status,
  TaskLink,
  useApp,
  useFeedback,
  type IconName,
} from "../ui";

type Doc = Record<string, unknown>;
type ApprovalSummary = {
  reference: string;
  status: string;
  action_hash: string;
  capacity_full?: boolean;
  expires_at?: string;
  snapshot?: Doc;
};
type Approval = ApprovalSummary & {
  request_id?: string;
};
type Media = { path?: string; size?: number; sha256?: string };

async function approvalPage(
  api: Api,
  project: string,
  after: string,
  signal: AbortSignal,
) {
  let next = "";
  const path =
    "/approvals?summary=true" +
    (after ? "&after=" + encodeURIComponent(after) : "");
  const items = await api<ApprovalSummary[]>(
    scoped(path, project),
    "GET",
    undefined,
    signal,
    (headers) => {
      next = headers.get("X-Next-Cursor") ?? "";
    },
  );
  return { items, next };
}

const text = (value: unknown) =>
  typeof value === "string"
    ? value
    : value == null
      ? ""
      : JSON.stringify(value);

function describe(item: ApprovalSummary): {
  icon: IconName;
  title: string;
  kind: string;
} {
  const snapshot = item.snapshot ?? {};
  if (item.reference.startsWith("site:"))
    return {
      icon: "globe",
      kind: "网站访问",
      title: `允许访问 ${text(snapshot.origin)}`,
    };
  if (snapshot.operation === "publish")
    return {
      icon: "send",
      kind: "对外发布",
      title: `发布到账号 ${text(snapshot.account_id)}`,
    };
  return {
    icon: "task",
    kind: "任务动作",
    title: `执行 ${text(snapshot.operation) || "任务动作"}`,
  };
}

function Attachments({ item }: { item: Approval }) {
  const { api, project } = useApp();
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<{ index: number; url: string } | null>(
    null,
  );
  const media = Array.isArray(item.snapshot?.media)
    ? (item.snapshot.media as (Media | string)[])
    : [];
  if (!media.length) return null;
  const load = (index: number) =>
    api<{ base64: string }>(
      scoped(
        `/approvals/${encodeURIComponent(item.reference)}/attachments/${index}`,
        project,
      ),
    );
  return (
    <div>
      <h3 className="section-title">附件（{media.length}）</h3>
      <ul className="grid gap-2">
        {media.map((entry, index) => {
          const file = typeof entry === "string" ? { path: entry } : entry;
          const name =
            String(file.path ?? "")
              .split("/")
              .pop() || "attachment";
          const image = /\.(png|jpe?g|gif|webp)$/i
            .exec(name)?.[1]
            .toLowerCase();
          return (
            <li key={index} className="grid gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="mono min-w-0 flex-1 break-all">{name}</span>
                <span className="hint">{bytes(file.size)}</span>
                {image && (
                  <Button
                    small
                    onClick={() =>
                      void load(index)
                        .then((v) =>
                          setPreview({
                            index,
                            url: `data:image/${image === "jpg" ? "jpeg" : image};base64,${v.base64}`,
                          }),
                        )
                        .catch((e) => setError(message(e)))
                    }
                  >
                    预览
                  </Button>
                )}
                <Button
                  small
                  aria-label={"下载 " + name}
                  onClick={() =>
                    void load(index)
                      .then((v) => {
                        const link = document.createElement("a");
                        link.download = name;
                        link.href =
                          "data:application/octet-stream;base64," + v.base64;
                        link.click();
                      })
                      .catch((e) => setError(message(e)))
                  }
                >
                  下载
                </Button>
              </div>
              {preview?.index === index && (
                <img
                  alt={"附件预览 " + name}
                  src={preview.url}
                  className="max-h-80 rounded-lg border border-line object-contain"
                />
              )}
            </li>
          );
        })}
      </ul>
      {error && <p className="mt-2 text-danger-ink">{error}</p>}
    </div>
  );
}

function ApprovalDetail({
  item,
  onDone,
  onClose,
}: {
  item: Approval;
  onDone: (stayed: boolean) => void;
  onClose: () => void;
}) {
  const { api, project } = useApp();
  const { confirm, toast } = useFeedback();
  const now = useNow();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const snapshot = item.snapshot ?? {};
  const site = item.reference.startsWith("site:");
  const publish = snapshot.operation === "publish";
  const expires = toDate(item.expires_at);
  const { title } = describe(item);
  const home = text(snapshot.project);

  async function decide(command: "approve" | "reject") {
    if (
      command === "reject" &&
      !(await confirm({
        title: site ? "拒绝访问这个网站？" : "拒绝这个版本？",
        body: site
          ? "发起请求的任务会随之结束。"
          : "被拒绝的版本不能再执行，需要重新提交新版本。",
        action: "拒绝",
        danger: true,
      }))
    )
      return;
    setBusy(command);
    setError("");
    const stayed = here();
    try {
      await api(
        scoped(
          `/approvals/${encodeURIComponent(item.reference)}/${command}`,
          project,
        ),
        "POST",
        { action_hash: item.action_hash },
      );
      toast(
        command === "approve" ? (site ? "已允许此网站" : "已批准") : "已拒绝",
      );
      onDone(stayed());
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy("");
    }
  }

  return (
    <Panel
      label="审批详情"
      title={title}
      badge={<Status value={item.status} />}
      onClose={onClose}
      footer={
        item.status === "WAITING_APPROVAL" && (
          <>
            <Button
              variant="primary"
              busy={busy === "approve"}
              disabled={!!busy}
              onClick={() => void decide("approve")}
            >
              {site ? "允许此网站" : "批准此版本"}
            </Button>
            <Button
              variant="danger"
              busy={busy === "reject"}
              disabled={!!busy}
              onClick={() => void decide("reject")}
            >
              拒绝
            </Button>
          </>
        )
      }
    >
      {error && (
        <Notice tone="critical" role="alert">
          {error}
        </Notice>
      )}
      {site && (
        <Notice>
          批准后，{home ? `项目 ${home} ` : "该项目"}
          的浏览器可在以后的任务中访问此网站。管理员可在项目权限中撤销授权。
        </Notice>
      )}
      {site ? (
        <KeyValue
          items={[
            [
              "网站",
              <strong className="break-all">{text(snapshot.origin)}</strong>,
            ],
            ["项目", home],
            ...(snapshot.at_capacity || item.capacity_full ? [["容量", "来源已满，请管理员先腾出名额。"] as [string, string]] : []),
            ["浏览器", <span className="mono">{text(snapshot.resource)}</span>],
            [
              "发起任务",
              // An administrator also reviews requests from projects they cannot open.
              <TaskLink
                run={snapshot.run_id}
                project={snapshot.project}
                owner={snapshot.principal}
              />,
            ],
            [
              "所在阶段",
              snapshot.stage ? stageLabel(text(snapshot.stage)) : "",
            ],
          ]}
        />
      ) : publish ? (
        <>
          <KeyValue
            items={[
              [
                "发布账号",
                <span className="mono">{text(snapshot.account_id)}</span>,
              ],
              ["外部用户", text(snapshot.external_user_id)],
              [
                "草稿",
                `${text(snapshot.draft_id)} · 第 ${text(snapshot.draft_version)} 版`,
              ],
              ["来源任务", text(snapshot.task_id)],
            ]}
          />
          <div>
            <h3 className="section-title">将要发布的内容</h3>
            <p className="prose rounded-lg border border-line p-3">
              {text(snapshot.text)}
            </p>
          </div>
          <Attachments item={item} />
        </>
      ) : (
        <>
          <KeyValue
            items={[
              [
                "操作",
                <span className="mono">{text(snapshot.operation)}</span>,
              ],
              ["任务", text(snapshot.task_id)],
            ]}
          />
          {snapshot.parameters != null && (
            <div>
              <h3 className="section-title">参数</h3>
              <KeyValue
                items={Object.entries(snapshot.parameters as Doc).map(
                  ([key, value]) => [
                    key,
                    <span className="mono break-all">{text(value)}</span>,
                  ],
                )}
              />
            </div>
          )}
          <Attachments item={item} />
        </>
      )}
      <KeyValue
        items={[
          ["审批编号", <Copy value={item.reference} full />],
          [
            "有效期至",
            expires ? `${clock(expires)}（${relative(expires, now)}）` : "",
          ],
          ["动作指纹", <Copy value={item.action_hash} />],
        ]}
      />
      <p className="hint">
        批准只对这一版内容有效。内容发生任何变化都会生成新的指纹，需要重新审批。
      </p>
      <RawData value={item} />
    </Panel>
  );
}

export function Approvals({ refreshCount }: { refreshCount: () => void }) {
  const { api, project, principal, route, navigate } = useApp();
  const [cursors, setCursors] = useState<string[]>([]);
  const after = cursors.at(-1) ?? "";
  const feed = usePoll(project && project + "/" + after, (signal) =>
    approvalPage(api, project, after, signal),
  );
  const now = useNow();
  const items = feed.data?.items ?? [];
  const listed = feed.error
    ? undefined
    : items.find((item) => item.reference === route.id);
  const lookup = usePoll(
    route.id && !feed.loading
      ? JSON.stringify([
          project,
          route.id,
          listed?.action_hash,
          listed?.capacity_full,
        ])
      : "",
    async (signal) => {
      try {
        return await api<Approval>(
          scoped("/approvals/" + encodeURIComponent(route.id), project),
          "GET",
          undefined,
          signal,
        );
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) return null;
        throw e;
      }
    },
    // The list polls the current snapshot fingerprint. A deep link outside this page
    // needs its own refresh to notice when someone else decides the request.
    listed ? 0 : 5000,
  );
  const selected =
    !lookup.error && lookup.data?.status === "WAITING_APPROVAL"
      ? lookup.data
      : undefined;
  const close = () => navigate({ page: "approvals", id: "" });
  return (
    <Split
      detail={
        selected ? (
          <ApprovalDetail
            key={selected.reference + selected.action_hash}
            item={selected}
            onClose={close}
            onDone={(stayed) => {
              feed.reload();
              refreshCount();
              lookup.reload();
              // The reader may have opened something else while the decision was being saved.
              if (stayed) close();
            }}
          />
        ) : null
      }
    >
      <Card>
        <Loaded loading={feed.loading} error={feed.error} reload={feed.reload}>
          {route.id && !selected && !lookup.loading && (
            <div className="p-3">
              <Notice
                action={
                  lookup.error && (
                    <Button small onClick={lookup.reload}>
                      重试
                    </Button>
                  )
                }
              >
                {lookup.error || "这项审批已经处理完毕、已过期或无法访问。"}
              </Notice>
            </div>
          )}
          {items.length === 0 && !feed.error && (
            <Empty
              title={after ? "本页没有待审批的动作" : "没有待审批的动作"}
              hint="任务需要访问新网站、对外发布或执行受控动作时，会在这里等待你的决定。"
            />
          )}
          {items.map((item) => {
            const { icon, kind, title } = describe(item);
            const expires = toDate(item.expires_at);
            const home = text(item.snapshot?.project);
            const owner = text(item.snapshot?.principal);
            // An administrator's list also holds requests from other projects and other users.
            const origin = [
              home && home !== project ? `项目 ${home}` : "",
              owner && principal && owner !== principal ? `用户 ${owner}` : "",
            ].filter(Boolean);
            return (
              <button
                key={item.reference}
                type="button"
                className="row grid-cols-[auto_minmax(0,1fr)] sm:grid-cols-[auto_minmax(0,1fr)_auto]"
                aria-current={item.reference === route.id ? "true" : undefined}
                onClick={() =>
                  navigate({ page: "approvals", id: item.reference })
                }
              >
                <span className="grid h-8 w-8 place-items-center rounded-lg bg-sunken text-ink-2">
                  <Icon name={icon} size={16} />
                </span>
                <span className="grid min-w-0 gap-0.5">
                  <span className="truncate font-medium">{title}</span>
                  <span className="hint truncate">
                    {[kind, ...origin].join(" · ")} ·{" "}
                    <span className="mono">{item.reference}</span>
                  </span>
                </span>
                <span className="hint hidden whitespace-nowrap sm:block">
                  {expires ? relative(expires, now) + "过期" : ""}
                </span>
              </button>
            );
          })}
        </Loaded>
        {(after || feed.data?.next) && (
          <div className="flex items-center justify-between gap-2 p-3">
            <Button
              small
              disabled={!after}
              onClick={() => {
                setCursors((pages) => pages.slice(0, -1));
                close();
              }}
            >
              上一页
            </Button>
            <span className="hint">第 {cursors.length + 1} 页</span>
            <Button
              small
              disabled={!feed.data?.next}
              onClick={() => {
                const next = feed.data?.next;
                if (next) setCursors((pages) => [...pages, next]);
                close();
              }}
            >
              下一页
            </Button>
          </div>
        )}
      </Card>
    </Split>
  );
}
