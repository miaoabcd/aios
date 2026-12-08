import { useState } from "react";
import { ApiError, message, scoped } from "../lib/api";
import { usePoll } from "../lib/hooks";
import {
  Button,
  Card,
  Empty,
  Loaded,
  Notice,
  useApp,
  useFeedback,
} from "../ui";

function Desktop({ name }: { name: string }) {
  const { api, project } = useApp();
  const { toast } = useFeedback();
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [image, setImage] = useState("");
  const path = (command: string) =>
    scoped(`/desktops/${encodeURIComponent(name)}/${command}`, project);

  async function act(command: string, action: () => Promise<void>) {
    setBusy(command);
    setError("");
    try {
      await action();
    } catch (e) {
      setError(
        command === "screenshot" && e instanceof ApiError && e.status === 409
          ? "截图需要有效的桌面操作授权。要直接查看桌面，请点击“接管桌面”。"
          : message(e),
      );
    } finally {
      setBusy("");
    }
  }

  return (
    <section className="card" aria-label={name}>
      <header className="card-head flex-wrap">
        <h2 className="card-title mono">{name}</h2>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            busy={busy === "screenshot"}
            disabled={!!busy}
            onClick={() =>
              void act("screenshot", async () => {
                setImage("");
                const shot = await api<{ png: string }>(
                  path("screenshot"),
                  "POST",
                );
                setImage(shot.png);
              })
            }
          >
            查看截图
          </Button>
          <Button
            variant="primary"
            disabled={!!busy}
            onClick={() => {
              // The window must open inside the click, before the request, or browsers block it.
              const viewer = window.open("about:blank", "_blank");
              if (!viewer) {
                setError("请允许此控制台打开桌面窗口");
                return;
              }
              viewer.opener = null;
              void act("takeover", async () => {
                try {
                  const grant = await api<{ viewer: string }>(
                    path("takeover"),
                    "POST",
                  );
                  viewer.location.replace(grant.viewer);
                } catch (e) {
                  viewer.close();
                  throw e;
                }
              });
            }}
          >
            接管桌面
          </Button>
          <Button
            busy={busy === "release"}
            disabled={!!busy}
            onClick={() =>
              void act("release", async () => {
                await api(path("release"), "POST");
                toast("已结束接管");
              })
            }
          >
            结束接管
          </Button>
        </div>
      </header>
      <div className="grid gap-3 p-4">
        {error && (
          <Notice tone="serious" role="alert">
            {error}
          </Notice>
        )}
        {image ? (
          <img
            alt="授权桌面截图"
            src={"data:image/png;base64," + image}
            className="w-full rounded-lg border border-line"
          />
        ) : (
          <p className="hint">
            截图仅在任务持有有效的桌面操作授权时可用。接管会在新窗口打开这个桌面，用完后请点击“结束接管”。
          </p>
        )}
      </div>
    </section>
  );
}

export function Desktops() {
  const { api, project } = useApp();
  const list = usePoll(
    "desktops:" + project,
    (signal) =>
      api<string[]>(scoped("/desktops", project), "GET", undefined, signal),
    15000,
  );
  const names = list.data ?? [];
  return (
    <Loaded loading={list.loading} error={list.error} reload={list.reload}>
      {names.length === 0 && !list.error ? (
        <Card>
          <Empty
            title="此项目没有登记桌面"
            hint="在部署配置中为项目登记桌面资源后，可以在这里查看截图或接管操作。"
          />
        </Card>
      ) : (
        names.map((name) => <Desktop key={name} name={name} />)
      )}
    </Loaded>
  );
}
