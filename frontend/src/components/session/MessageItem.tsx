"use client";

import { memo } from "react";
import { prose, STEP_NAME } from "@/lib/domains";
import { time, usd } from "@/lib/format";
import type { Message } from "@/lib/types";
import { Avatar, Badge, Button } from "../ui";
import { Markdown } from "./Markdown";

interface Props {
  message: Message;
  author: string;
  focused: boolean;
  onFork?: (messageId: string) => void;
  onOpenBranch?: (branchId: string) => void;
}

const RECORDS: Partial<Record<Message["role"], string>> = {
  squash_commit: "Merged into main",
  rebase_sync: "Synced from main",
  compaction: "Summary of earlier messages",
  system: "System",
  handoff: "Hand-off",
};

export const MessageItem = memo(function MessageItem({ message, author, focused, onFork, onOpenBranch }: Props) {
  const { role, content, metadata: meta } = message;
  const record = RECORDS[role];
  const fork = onFork && (
    <Button variant="quiet" small onClick={() => onFork(message.id)} className="lg:opacity-0 lg:group-hover:opacity-100 lg:group-focus-within:opacity-100">
      Fork from here
    </Button>
  );
  const frame = `group scroll-mt-4 rounded-xl ${focused ? "flash" : ""}`;

  if (record) {
    return (
      <article id={`m-${message.id}`} className={`${frame} border border-line bg-panel px-4 py-3`}>
        <header className="mb-1 flex flex-wrap items-center gap-2 text-sm">
          <span className="font-semibold">{record}</span>
          <span className="text-muted">{time(message.created_at)}</span>
          <span className="flex-1" />
          {meta.source_branch_id && onOpenBranch && (
            <Button variant="quiet" small onClick={() => onOpenBranch(meta.source_branch_id!)}>View branch</Button>
          )}
          {fork}
        </header>
        {role === "squash_commit" || role === "handoff" ? <Markdown>{content}</Markdown> : (
          <details><summary className="text-sm text-muted">Show what was added</summary><div className="mt-2"><Markdown>{content}</Markdown></div></details>
        )}
      </article>
    );
  }

  const isUser = role === "user" || role === "steer";
  const step = !isUser && meta.run_id && meta.step_type;
  if (step) {
    const text = prose(content);
    return (
      <article id={`m-${message.id}`} className={`${frame} px-1`}>
        <details open={focused || undefined} className="text-sm">
          <summary className="text-muted">
            Agent, {STEP_NAME[step].toLowerCase()} step{meta.aborted ? " (stopped)" : ""} {time(message.created_at)}
            {meta.cost_micro_usd !== undefined && ` ${usd(meta.cost_micro_usd)}`}
          </summary>
          <div className="mt-2 text-base">{text ? <Markdown>{text}</Markdown> : <p className="text-muted">No text. See Contracts &amp; Rules for what it changed.</p>}</div>
        </details>
      </article>
    );
  }
  return (
    <article id={`m-${message.id}`} className={`${frame} px-1 py-1`}>
      <header className="mb-1 flex min-h-8 flex-wrap items-center gap-2 text-sm">
        {isUser && <Avatar name={author} />}
        <span className="font-semibold">{isUser ? author : "Assistant"}</span>
        {role === "steer" && <Badge tone="info">steered the agent</Badge>}
        {role === "user" && meta.run_id && <Badge tone="accent">started an agent run</Badge>}
        <span className="text-muted">{time(message.created_at)}</span>
        {!isUser && meta.model && <span className="text-muted">{meta.model}</span>}
        {!isUser && meta.cost_micro_usd !== undefined && (
          <span className="text-muted" title={meta.simulated ? "Simulated cost. Nobody is billed." : undefined}>{usd(meta.cost_micro_usd)}</span>
        )}
        {meta.aborted && <Badge tone="warn">stopped</Badge>}
        {meta.finish_reason === "length" && <Badge tone="warn">cut off at the length limit</Badge>}
        {meta.downgraded && <Badge title="The pool is running low, so a cheaper model answered">cheaper model</Badge>}
        <span className="flex-1" />
        {fork}
      </header>
      {isUser
        ? <div className="rounded-xl bg-accent-soft px-4 py-2.5 break-words whitespace-pre-wrap">{content}</div>
        : content ? <Markdown>{content}</Markdown> : <p className="text-muted">Stopped before any text arrived.</p>}
    </article>
  );
});
