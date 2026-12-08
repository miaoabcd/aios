import { useState } from "react";
import { message, scoped } from "../lib/api";
import { usePoll } from "../lib/hooks";
import { own, roleLabel } from "../lib/text";
import {
  Button,
  Card,
  Copy,
  Dialog,
  Empty,
  KeyValue,
  Loaded,
  Notice,
  Panel,
  RawData,
  Split,
  Status,
  useApp,
  useFeedback,
} from "../ui";

type Doc = Record<string, unknown>;
const text = (value: unknown) => (value == null ? "" : String(value));

/** Structured entry is not built yet, so records are entered as checked JSON. */
function JsonEntry({
  open,
  title,
  label,
  help,
  template,
  onClose,
  onSave,
}: {
  open: boolean;
  title: string;
  label: string;
  help: string;
  template: () => unknown;
  onClose: () => void;
  onSave: (value: unknown) => Promise<unknown>;
}) {
  const [draft, setDraft] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  let invalid = "";
  if (draft.trim())
    try {
      JSON.parse(draft);
    } catch (e) {
      invalid = "JSON 格式有误：" + (e as Error).message;
    }
  return (
    <Dialog open={open} title={title} wide onClose={onClose}>
      <form
        className="grid gap-3"
        onSubmit={(e) => {
          e.preventDefault();
          setBusy(true);
          setError("");
          onSave(JSON.parse(draft))
            .then(() => {
              setDraft("");
              onClose();
            })
            .catch((err) => setError(message(err)))
            .finally(() => setBusy(false));
        }}
      >
        <label className="field">
          {label}
          <textarea
            className="mono"
            rows={14}
            required
            spellCheck={false}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
          />
        </label>
        <p className="hint">{help}</p>
        {(invalid || error) && (
          <p role="alert" className="text-danger-ink">
            {invalid || error}
          </p>
        )}
        <div className="flex flex-wrap justify-between gap-2">
          <Button onClick={() => setDraft(JSON.stringify(template(), null, 2))}>
            填入模板
          </Button>
          <div className="flex gap-2">
            <Button onClick={onClose}>返回</Button>
            <Button
              type="submit"
              variant="primary"
              busy={busy}
              disabled={!!invalid}
            >
              保存
            </Button>
          </div>
        </div>
      </form>
    </Dialog>
  );
}

type Account = {
  account_id: string;
  platform?: string;
  origin?: string;
  status?: string;
  handle?: string;
  external_user_id?: string;
  grants?: Record<string, string[]>;
};
const PLATFORMS: Record<string, string> = {
  generic_api: "通用 API",
  generic_website: "通用网站",
  x: "X",
};
const OPERATIONS: Record<string, string> = {
  read: "读取",
  draft: "起草",
  publish: "发布",
};

export function Accounts() {
  const { api, project, admin } = useApp();
  const { confirm, toast } = useFeedback();
  const [adding, setAdding] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const list = usePoll(
    "accounts:" + project,
    (signal) =>
      api<Account[]>(scoped("/accounts", project), "GET", undefined, signal),
    10000,
  );
  const rows = list.data ?? [];

  async function act(account: Account, command: string) {
    if (
      command === "revoke" &&
      !(await confirm({
        title: "撤销这个账号？",
        body: `撤销后，任务不能再使用 ${account.account_id} 读取、起草或发布。`,
        action: "撤销账号",
        danger: true,
      }))
    )
      return;
    setBusy(account.account_id + ":" + command);
    setError("");
    try {
      const result = await api<{ authorization_url?: string; status?: string }>(
        scoped(
          `/accounts/${encodeURIComponent(account.account_id)}/${command}`,
          project,
        ),
        "POST",
      );
      if (result.authorization_url)
        window.location.assign(result.authorization_url);
      else if (result.status === "WAITING_HUMAN_LOGIN")
        toast("请在专用浏览器完成登录，然后点击「完成登录」。");
      else if (result.status === "VERIFYING_LOGIN")
        toast("网站仍在核验身份，稍后再点「完成登录」查看结果。");
      else toast(command === "revoke" ? "账号已撤销" : "操作已完成");
      list.reload();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy("");
    }
  }

  return (
    <>
      {admin && (
        <div className="flex justify-end">
          <Button variant="primary" onClick={() => setAdding(true)}>
            登记账号
          </Button>
        </div>
      )}
      {error && (
        <Notice tone="critical" role="alert">
          {error}
        </Notice>
      )}
      <Loaded loading={list.loading} error={list.error} reload={list.reload}>
        {rows.length === 0 && !list.error ? (
          <Card>
            <Empty
              title="还没有外部账号"
              hint="登记账号并完成授权后，任务才能以这个账号读取、起草或发布内容。"
            />
          </Card>
        ) : (
          rows.map((account) => (
            <section
              key={account.account_id}
              className="card grid gap-3 p-4"
              aria-label={account.account_id}
            >
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="mono font-semibold">{account.account_id}</h2>
                {account.handle && (
                  <span className="hint">{account.handle}</span>
                )}
                <span className="chip">
                  {own(PLATFORMS, account.platform ?? "") ?? account.platform}
                </span>
                <span className="ml-auto">
                  <Status value={account.status} />
                </span>
              </div>
              <KeyValue
                items={[
                  ["来源", <span className="mono">{account.origin}</span>],
                  ["外部用户", account.external_user_id],
                  [
                    "授权范围",
                    <div className="grid gap-1">
                      {Object.entries(account.grants ?? {}).map(
                        ([role, ops]) => (
                          <div
                            key={role}
                            className="flex flex-wrap items-center gap-1.5"
                          >
                            <span>{roleLabel(role)}</span>
                            {ops.map((op) => (
                              <span key={op} className="chip">
                                {own(OPERATIONS, op) ?? op}
                              </span>
                            ))}
                          </div>
                        ),
                      )}
                    </div>,
                  ],
                ]}
              />
              {admin && (
                <div className="flex flex-wrap gap-2">
                  {(account.platform === "generic_website"
                    ? ["authorize", "finish-login", "revoke"]
                    : ["authorize", "revoke"]
                  ).map((command) => (
                    <Button
                      key={command}
                      small
                      variant={command === "revoke" ? "danger" : "default"}
                      busy={busy === account.account_id + ":" + command}
                      disabled={!!busy}
                      onClick={() => void act(account, command)}
                    >
                      {command === "authorize"
                        ? "核验身份 / 授权"
                        : command === "finish-login"
                          ? "完成登录"
                          : "撤销账号"}
                    </Button>
                  ))}
                </div>
              )}
            </section>
          ))
        )}
      </Loaded>
      <JsonEntry
        open={adding}
        title="登记账号"
        label="账号配置 JSON"
        help="凭据只填引用名（credential_ref），不要把密钥写在这里。"
        template={() => ({
          id: "account-id",
          platform: "generic_website",
          origin: "https://example.org",
          external_user_id: "user-id",
          policy_version: "",
          grants: { researcher: ["read"] },
        })}
        onClose={() => setAdding(false)}
        onSave={(value) =>
          api(scoped("/accounts", project), "POST", value).then(() => {
            toast("账号已登记");
            list.reload();
          })
        }
      />
    </>
  );
}

type Draft = {
  _id: string;
  request_id?: string;
  status?: string;
  draft_hash?: string;
  snapshot?: Doc;
  sources?: string[];
};

function DraftDetail({
  draft,
  onChanged,
}: {
  draft: Draft;
  onChanged: () => void;
}) {
  const { api, project, navigate } = useApp();
  const { confirm, toast } = useFeedback();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const snapshot = draft.snapshot ?? {};

  async function act(command: "review" | "request-approval" | "publish") {
    if (
      command === "publish" &&
      !(await confirm({
        title: "发布已批准的版本？",
        body: `内容会以账号 ${text(snapshot.account_id)} 对外发布，发布后无法在这里撤回。`,
        action: "发布",
        danger: true,
      }))
    )
      return;
    setBusy(command);
    setError("");
    try {
      await api(
        scoped(
          `${command === "publish" ? "/platform-actions/" : "/drafts/"}${encodeURIComponent(draft._id)}/${command}?request=${encodeURIComponent(text(draft.request_id))}`,
          project,
        ),
        "POST",
        command === "review"
          ? { accept: true, draft_hash: draft.draft_hash }
          : undefined,
      );
      toast(
        command === "review"
          ? "已复核"
          : command === "publish"
            ? "已发布"
            : "已提交审批",
      );
      onChanged();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy("");
    }
  }

  const steps = [
    ["review", "复核此稿"],
    ["request-approval", "请求审批"],
    ["publish", "发布已批准版本"],
  ] as const;
  const next =
    draft.status === "DRAFT"
      ? "review"
      : draft.status === "REVIEWED"
        ? "request-approval"
        : "";
  return (
    <Panel
      label="草稿详情"
      title={text(snapshot.draft_id) || draft._id}
      badge={<Status value={draft.status} />}
      onClose={() => navigate({ page: "drafts", id: "" })}
      footer={steps.map(([command, label]) => (
        <Button
          key={command}
          variant={command === next ? "primary" : "default"}
          busy={busy === command}
          disabled={!!busy}
          onClick={() => void act(command)}
        >
          {label}
        </Button>
      ))}
    >
      {error && (
        <Notice tone="critical" role="alert">
          {error}
        </Notice>
      )}
      <p className="hint">
        发布流程：复核此稿 → 请求审批 → 在“审批”中批准 → 发布已批准版本。
      </p>
      <KeyValue
        items={[
          [
            "发布账号",
            <span className="mono">{text(snapshot.account_id)}</span>,
          ],
          [
            "版本",
            snapshot.draft_version
              ? `第 ${text(snapshot.draft_version)} 版`
              : "",
          ],
          ["来源任务", text(snapshot.task_id)],
          [
            "请求 ID",
            draft.request_id ? <Copy value={draft.request_id} /> : "",
          ],
          [
            "内容指纹",
            draft.draft_hash ? <Copy value={draft.draft_hash} /> : "",
          ],
        ]}
      />
      <div>
        <h3 className="section-title">正文</h3>
        <p className="prose rounded-lg border border-line p-3">
          {text(snapshot.text)}
        </p>
      </div>
      {!!draft.sources?.length && (
        <div>
          <h3 className="section-title">来源（{draft.sources.length}）</h3>
          <ul className="grid list-disc gap-1 pl-5">
            {draft.sources.map((source) => (
              <li key={source} className="break-all">
                {source}
              </li>
            ))}
          </ul>
        </div>
      )}
      <RawData value={draft} />
    </Panel>
  );
}

export function Drafts() {
  const { api, project, route, navigate } = useApp();
  const { toast } = useFeedback();
  const [adding, setAdding] = useState(false);
  const list = usePoll(
    "drafts:" + project,
    (signal) =>
      api<Draft[]>(scoped("/drafts", project), "GET", undefined, signal),
    8000,
  );
  const rows = list.data ?? [];
  const selected = rows.find((row) => row._id === route.id);
  return (
    <Split
      detail={
        selected ? (
          <DraftDetail
            key={selected._id}
            draft={selected}
            onChanged={list.reload}
          />
        ) : null
      }
    >
      <div className="flex justify-end">
        <Button variant="primary" onClick={() => setAdding(true)}>
          录入草稿
        </Button>
      </div>
      <Card>
        <Loaded loading={list.loading} error={list.error} reload={list.reload}>
          {rows.length === 0 && !list.error && (
            <Empty
              title="还没有草稿"
              hint="任务起草的对外内容会出现在这里，复核和审批通过后才能发布。"
            />
          )}
          {rows.map((row) => (
            <button
              key={row._id}
              type="button"
              className="row grid-cols-[auto_minmax(0,1fr)]"
              aria-current={row._id === route.id ? "true" : undefined}
              onClick={() => navigate({ page: "drafts", id: row._id })}
            >
              <Status value={row.status} />
              <span className="grid min-w-0 gap-0.5">
                <span className="truncate font-medium">
                  {text(row.snapshot?.text) || row._id}
                </span>
                <span className="hint truncate">
                  {text(row.snapshot?.account_id)} ·{" "}
                  <span className="mono">{row._id}</span>
                </span>
              </span>
            </button>
          ))}
        </Loaded>
      </Card>
      <JsonEntry
        open={adding}
        title="录入草稿"
        label="草稿、来源与请求 ID（JSON）"
        help="request 是这次录入的唯一编号，重复提交同一编号不会产生第二份草稿。"
        template={() => ({
          request: crypto.randomUUID(),
          reference: "draft-id",
          draft: {
            operation: "publish",
            task_id: "task-id",
            account_id: "account-id",
            external_user_id: "user-id",
            draft_id: "draft-id",
            draft_version: 1,
            text: "",
            media: [],
          },
          sources: [],
        })}
        onClose={() => setAdding(false)}
        onSave={(value) =>
          api(scoped("/drafts", project), "POST", value).then(() => {
            toast("草稿已录入");
            list.reload();
          })
        }
      />
    </Split>
  );
}
