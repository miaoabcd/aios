import { useState } from "react";
import { message } from "../lib/api";
import { usePoll } from "../lib/hooks";
import { Button, Card, Empty, Loaded, useApp, useFeedback } from "../ui";

type Member = { principal: string; telegram_ids: string[]; assigned: boolean };

export function ProjectMembers() {
  const { api, project } = useApp();
  const { toast } = useFeedback();
  const [saving, setSaving] = useState("");
  const path = "/projects/" + encodeURIComponent(project) + "/members";
  const members = usePoll(path, (signal) =>
    api<Member[]>(path, "GET", undefined, signal),
  );

  async function change(member: Member) {
    setSaving(member.principal);
    try {
      await api(path + "/" + encodeURIComponent(member.principal), "PUT", {
        assigned: !member.assigned,
      });
      toast(member.assigned ? "已收回项目" : "已分配项目");
    } catch (err) {
      toast(message(err), "critical");
    } finally {
      members.reload();
      setSaving("");
    }
  }

  return (
    <Card title="项目成员">
      <Loaded
        loading={members.loading}
        error={members.error}
        reload={members.reload}
      >
        {members.data?.length === 0 && <Empty title="还没有登记的普通用户" />}
        <ul className="divide-y divide-line">
          {members.data?.map((member) => (
            <li
              className="flex items-center justify-between gap-3 p-4"
              key={member.principal}
            >
              <div>
                <strong>{member.principal}</strong>
                {member.telegram_ids.length > 0 && (
                  <p className="hint">
                    Telegram ID {member.telegram_ids.join("、")}
                  </p>
                )}
              </div>
              <Button
                small
                busy={saving === member.principal}
                disabled={!!saving}
                aria-label={
                  (member.assigned ? "收回 " : "分配给 ") + member.principal
                }
                onClick={() => void change(member)}
              >
                {member.assigned ? "收回项目" : "分配项目"}
              </Button>
            </li>
          ))}
        </ul>
      </Loaded>
    </Card>
  );
}
