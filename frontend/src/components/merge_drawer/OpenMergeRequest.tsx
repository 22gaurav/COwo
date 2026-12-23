"use client";

import { useEffect, useState } from "react";
import { useAction } from "@/hooks/useAction";
import { errorText } from "@/lib/api";
import type { Message } from "@/lib/types";
import { Button, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";

export function OpenMergeRequest() {
  const { api, selected: branch, refresh, me, isAdmin, canEdit, nameOf } = useWs();
  const [mode, setMode] = useState<"squash" | "cherry_pick">("squash");
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [own, setOwn] = useState<Message[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const { busy, error, run } = useAction();

  useEffect(() => {
    let current = true;
    (async () => {
      const found: Message[] = [];
      let cursor: string | null = null;
      // This branch's own messages are the newest ones. Stop at the first inherited message.
      do {
        const page = await api.messages(branch.id, cursor);
        const mine = page.items.filter((m) => m.branch_id === branch.id);
        found.unshift(...mine);
        cursor = mine.length === page.items.length ? page.next_cursor : null;
      } while (cursor);
      if (current) setOwn(found.filter((m) => ["user", "assistant"].includes(m.role) && m.content.trim() !== ""));
    })().catch((problem) => current && setLoadError(errorText(problem)));
    return () => { current = false; };
  }, [api, branch.id, branch.head_message_id]);

  if (branch.status !== "active") return <p className="text-muted">This branch is {branch.status}.</p>;
  if (!canEdit || !(branch.owner_id === me.id || branch.assigned_to_user_id === me.id || isAdmin)) {
    return <p className="text-muted">Only the branch owner, its assignee or an admin can open a merge request.</p>;
  }

  const isPrivate = branch.visibility === "private";
  const ready = !!own?.length && (mode === "squash" || picked.size > 0) && (!isPrivate || confirmed) && !branch.is_streaming;
  const toggle = (id: string) => {
    const next = new Set(picked);
    if (!next.delete(id)) next.add(id);
    setPicked(next);
  };

  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault();
        void run(async () => {
          await api.openMergeRequest(branch.id, {
            mode, confirm_visibility_change: confirmed,
            selected_msg_ids: mode === "squash" ? [] : own!.filter((m) => picked.has(m.id)).map((m) => m.id),
          });
          await refresh();
        });
      }}
    >
      <div>
        <h2 className="font-semibold">Merge into main</h2>
        <p className="text-sm text-muted">The outcome is checked against main&apos;s contracts, security rules and decisions before anyone approves it.</p>
      </div>
      <fieldset className="space-y-2">
        <legend className="sr-only">What to merge</legend>
        {([["squash", "A summary", "Decisions, contracts, facts and open questions"], ["cherry_pick", "Chosen messages", "Copies the messages you tick, word for word"]] as const).map(
          ([value, label, hint]) => (
            <label key={value} className="flex gap-2">
              <input type="radio" name="mode" className="mt-1.5 accent-accent" checked={mode === value} onChange={() => setMode(value)} />
              <span>{label}<span className="block text-sm text-muted">{hint}</span></span>
            </label>
          ),
        )}
      </fieldset>
      {loadError && <Notice tone="danger">{loadError}</Notice>}
      {own?.length === 0 && <Notice tone="info">This branch has no messages of its own yet.</Notice>}
      {mode === "cherry_pick" && !!own?.length && (
        <ul className="max-h-72 divide-y divide-line overflow-y-auto rounded-xl border border-line">
          {own.map((m) => (
            <li key={m.id}>
              <label className="flex cursor-pointer gap-2 px-3 py-2 hover:bg-sunken">
                <input type="checkbox" className="mt-1 accent-accent" checked={picked.has(m.id)} onChange={() => toggle(m.id)} />
                <span className="min-w-0 text-sm">
                  <span className="font-medium">{m.role === "user" ? nameOf(m.author_id) : "Assistant"}</span>
                  <span className="line-clamp-2 break-words text-muted">{m.content}</span>
                </span>
              </label>
            </li>
          ))}
        </ul>
      )}
      {isPrivate && (
        <label className="flex gap-2 rounded-lg bg-warn-soft px-3 py-2 text-sm text-warn">
          <input type="checkbox" className="mt-1 accent-warn" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
          This branch is private. I agree to share it and its full history with my team.
        </label>
      )}
      {error && <Notice tone="danger">{error}</Notice>}
      <Button variant="primary" type="submit" disabled={!ready || busy} className="w-full">Open Merge Request</Button>
    </form>
  );
}
