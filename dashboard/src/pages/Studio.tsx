import { useState } from "react";
import { message } from "../lib/api";
import { usePoll } from "../lib/hooks";
import { Button, Card, Loaded, useApp, useFeedback } from "../ui";

type Job = {
  id: string;
  action: string;
  state: string;
  label: string;
  detail: string;
  text: string;
  production?: string;
  kind?: string;
  choices?: { id: string; title: string }[];
};
type Board = {
  enabled: boolean;
  can_render: boolean;
  library?: boolean;
  help: string;
  items: Job[];
};
const names: Record<string, string> = {
  plan: "原创分镜",
  asset: "制作素材",
  library: "素材库",
  first: "首帧分镜",
  reference: "参考分镜",
  analyze: "参考分析",
  remix: "改编分镜",
  render: "制作",
};
export function Studio() {
  const { api, project, stopped } = useApp();
  const { confirm, toast } = useFeedback();
  const path = "/projects/" + encodeURIComponent(project) + "/studio";
  const board = usePoll(path, (signal) =>
    api<Board>(path, "GET", undefined, signal),
  );
  const [brief, setBrief] = useState("");
  const [search, setSearch] = useState("");
  const [mode, setMode] = useState("plan");
  const [ids, setIds] = useState<string[]>([]);
  const [file, setFile] = useState<File>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [version, setVersion] = useState(0);
  const blocked = busy || stopped;
  async function send(command: string, attachment?: File) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const job = await api<Job>(
        path +
          "/" +
          crypto.randomUUID() +
          (attachment ? "?upload=true&upload_kind=" + command : ""),
        "POST",
        attachment ?? new Blob([command], { type: "text/plain" }),
      );
      toast(job.label + " · " + job.id);
      if (attachment) {
        setFile(undefined);
        setVersion((n) => n + 1);
      }
      if (/^(plan|first|reference) /.test(command)) {
        setBrief("");
        setIds([]);
      }
      board.reload();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  const data = board.data;
  const assets =
    data?.items.filter(
      (j) =>
        (j.action === "asset" ||
          (data.library && j.action === "library" && !!j.kind)) &&
        j.state === "done" &&
        (mode !== "first" || j.kind === "image"),
    ) ?? [];
  const valid =
    mode === "plan" ||
    (ids.length > 0 && ids.every((id) => assets.some((j) => j.id === id)));
  const input =
    mode === "plan" ? brief.trim() : ids.join(",") + " " + brief.trim();
  return (
    <Loaded loading={board.loading} error={board.error} reload={board.reload}>
      {data &&
        (!data.enabled ? (
          <Card title="项目制作台">
            <p className="p-4">{data.help}</p>
          </Card>
        ) : (
          <>
            <Card title="准备分镜">
              <div className="grid gap-4 p-4">
                <p className="hint whitespace-pre-wrap">
                  {data.help
                    .split("\n")
                    .filter(
                      (x) =>
                        !x.startsWith("/studio") &&
                        !x.includes("说明填") &&
                        x !== "项目制作台",
                    )
                    .join("\n")}
                </p>
                <div className="flex flex-wrap items-end gap-3">
                  <label className="grid gap-1">
                    图片或视频（最多 20 MiB）
                    <input
                      key={version}
                      type="file"
                      accept="image/jpeg,image/png,video/mp4,video/quicktime,video/webm,.mkv"
                      onChange={(e) => setFile(e.target.files?.[0])}
                    />
                  </label>
                  <Button
                    disabled={blocked || !file || file.size > 20971520}
                    onClick={() => void send("asset", file)}
                  >
                    保存制作素材
                  </Button>
                  <Button
                    disabled={
                      blocked ||
                      !file ||
                      file.type.startsWith("image/") ||
                      file.size > 20971520
                    }
                    onClick={() => void send("analyze", file)}
                  >
                    分析并提出三个方向
                  </Button>
                </div>
                {file && file.size > 20971520 && (
                  <p role="alert">请将素材缩小到 20 MiB 以内。</p>
                )}
                {data.library && (
                  <fieldset className="grid gap-2">
                    <legend>项目素材库</legend>
                    <div className="flex flex-wrap gap-2">
                      <input
                        className="input flex-1"
                        aria-label="素材库查询"
                        placeholder="留空查看馆藏和来源，或输入来源及关键词"
                        maxLength={160}
                        value={search}
                        onChange={(e) => setSearch(e.target.value)}
                      />
                      <Button
                        disabled={blocked}
                        onClick={() =>
                          void send(("library " + search.trim()).trim())
                        }
                      >
                        浏览素材库
                      </Button>
                    </div>
                    <p className="hint">
                      在近期记录里选取素材，登记完成后可用于分镜。只使用允许交给模型和制作服务的素材。
                    </p>
                  </fieldset>
                )}
                <label className="grid gap-1">
                  分镜方式
                  <select
                    className="input"
                    value={mode}
                    onChange={(e) => {
                      setMode(e.target.value);
                      setIds([]);
                    }}
                  >
                    <option value="plan">文字创意</option>
                    <option value="first">
                      从一张首帧图片开始（居中裁切）
                    </option>
                    <option value="reference">参考外观或动作</option>
                  </select>
                </label>
                {mode !== "plan" && (
                  <fieldset className="grid gap-2">
                    <legend>选择已登记的素材</legend>
                    {!assets.length && (
                      <p>
                        请先保存{mode === "first" ? "图片" : "图片或视频"}
                        ，等待登记完成。
                      </p>
                    )}
                    {assets.map((asset) => (
                      <label key={asset.id} className="flex gap-2">
                        <input
                          type={mode === "first" ? "radio" : "checkbox"}
                          name="materials"
                          checked={ids.includes(asset.id)}
                          onChange={(e) =>
                            setIds(
                              mode === "first"
                                ? [asset.id]
                                : e.target.checked
                                  ? [...ids, asset.id]
                                  : ids.filter((id) => id !== asset.id),
                            )
                          }
                        />
                        {asset.detail} · {asset.id}
                      </label>
                    ))}
                  </fieldset>
                )}
                <label className="grid gap-1">
                  创意简报
                  <textarea
                    className="input"
                    placeholder="描述主角、动作和想要的效果"
                    rows={3}
                    value={brief}
                    maxLength={4000}
                    onChange={(e) => setBrief(e.target.value)}
                  />
                </label>
                <div>
                  <Button
                    disabled={
                      blocked || !brief.trim() || !valid || input.length > 4000
                    }
                    onClick={() => void send(mode + " " + input)}
                  >
                    生成分镜和提示词
                  </Button>
                </div>
                {error && (
                  <p role="alert" className="text-danger-ink">
                    {error}
                  </p>
                )}
              </div>
            </Card>
            <Card title="近期记录">
              {!data.items.length && <p className="hint p-4">暂无制作记录</p>}
              {data.items.map((job) => (
                <article
                  className="grid gap-2 p-4 border-b border-line"
                  key={job.id}
                >
                  <div className="flex gap-3 flex-wrap">
                    <strong>
                      {job.kind === "preparation"
                        ? "角色定妆"
                        : names[job.action]}
                    </strong>
                    <code>{job.id}</code>
                    <span>{job.label}</span>
                  </div>
                  {job.detail && (
                    <p className="whitespace-pre-wrap break-words">
                      {job.detail}
                    </p>
                  )}
                  {job.text && (
                    <details open={job.action === "library" || undefined}>
                      <summary>查看完整结果</summary>
                      <p className="whitespace-pre-wrap break-words">
                        {job.text}
                      </p>
                    </details>
                  )}
                  {data.library &&
                    job.state === "done" &&
                    job.action === "library" &&
                    !!job.choices?.length && (
                      <div className="flex flex-wrap gap-2">
                        {job.choices.map((choice) => (
                          <Button
                            key={choice.id}
                            disabled={blocked}
                            onClick={() =>
                              void send("library use " + choice.id)
                            }
                          >
                            选用 {choice.title}
                          </Button>
                        ))}
                      </div>
                    )}
                  {data.library &&
                    job.state === "done" &&
                    ["library", "asset"].includes(job.action) &&
                    job.kind === "video" && (
                      <div>
                        <Button
                          disabled={blocked}
                          onClick={() => void send("analyze " + job.id)}
                        >
                          分析这段素材
                        </Button>
                      </div>
                    )}
                  {job.state === "done" && job.action === "analyze" && (
                    <div className="flex flex-wrap gap-2">
                      {[1, 2, 3].map((n) => (
                        <Button
                          key={n}
                          disabled={blocked}
                          onClick={() => void send("remix " + job.id + " " + n)}
                        >
                          用方案 {n} 写分镜
                        </Button>
                      ))}
                    </div>
                  )}
                  {job.state === "done" &&
                    ["plan", "remix", "first", "reference"].includes(
                      job.action,
                    ) &&
                    data.can_render &&
                    job.kind !== "awaiting_preparation" &&
                    !job.production && (
                      <div>
                        <Button
                          disabled={blocked}
                          onClick={async () => {
                            if (
                              await confirm({
                                title:
                                  (job.kind === "preparation"
                                    ? "确认定妆 "
                                    : "确认开拍 ") +
                                  job.id +
                                  "？",
                                body:
                                  (job.kind === "preparation"
                                    ? "只计费制作定妆图，通过后继续规划，视频需另行确认。\n"
                                    : "将按分镜所列方式计费。请先核对制作方案和费用。\n") +
                                  job.detail +
                                  "\n" +
                                  (job.action === "first" ||
                                  job.action === "reference"
                                    ? "将向云端制作服务提交处理后的素材。"
                                    : "") +
                                  data.help.split("\n").at(-1),
                                action:
                                  job.kind === "preparation"
                                    ? "确认定妆"
                                    : "确认开拍",
                                danger: true,
                              })
                            )
                              await send("render " + job.id + " CONFIRM");
                          }}
                        >
                          {job.kind === "preparation"
                            ? "确认定妆（计费）"
                            : "确认开拍（计费）"}
                        </Button>
                      </div>
                    )}
                  {job.production && <p>关联制作 · {job.production}</p>}
                  {job.action === "render" &&
                    [
                      "queued",
                      "waiting_gpu",
                      "requesting",
                      "rendering",
                      "releasing",
                    ].includes(job.state) && (
                      <div>
                        <Button
                          variant="danger"
                          disabled={busy}
                          onClick={() => void send("stop " + job.id)}
                        >
                          停止制作
                        </Button>
                      </div>
                    )}
                </article>
              ))}
            </Card>
          </>
        ))}
    </Loaded>
  );
}
