"use client";

import { Fragment, useEffect, useRef, useState } from "react";
import { useAction } from "@/hooks/useAction";
import { isOpen, useRun } from "@/hooks/useRun";
import { useThread } from "@/hooks/useThread";
import { DOMAINS, splitPaths } from "@/lib/domains";
import type { Message } from "@/lib/types";
import { Badge, Button, DomainChip, Field, inputClass, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";
import { Composer, SteerBox } from "./Composer";
import { Markdown } from "./Markdown";
import { MessageItem } from "./MessageItem";
import { RunBar } from "./RunBar";
import { RunCard } from "./RunCard";

const NEEDS_BILLING = new Set(["POOL_EXHAUSTED", "MEMBER_CAP_REACHED", "BRANCH_CAP_REACHED", "BYOK_KEY_MISSING", "BYOK_INVALID_KEY_401", "BYOK_OUT_OF_CREDIT"]);

/** Mount with key={branch.id}: drafts, scroll position and streaming belong to one branch. */
export function ChatPane({ focus, onBilling, onReview }: { focus: string | null; onBilling: () => void; onReview: () => void }) {
  const { api, selected: branch, billing, canEdit, me, isAdmin, refresh, startFork, open, nameOf } = useWs();
  const thread = useThread(api, branch.id, refresh);
  const session = useRun();
  const { run } = session;
  const driving = isOpen(run);
  const { messages, live, reload, hasOlder, loadOlder } = thread;
  const scroller = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const seenHead = useRef(branch.head_message_id);

  // A teammate's message, a merge or a missed event all show up as a new head.
  useEffect(() => {
    if (live || seenHead.current === branch.head_message_id) return;
    seenHead.current = branch.head_message_id;
    void reload();
  }, [branch.head_message_id, live, reload]);

  useEffect(() => {
    const box = scroller.current;
    if (box && pinned.current && !focus) box.scrollTop = box.scrollHeight;
  }, [messages, live, run, focus]);

  useEffect(() => {
    if (!focus || !messages) return;
    const target = document.getElementById(`m-${focus}`);
    if (target) target.scrollIntoView({ block: "center" });
    else if (hasOlder) void loadOlder();
  }, [focus, messages, hasOlder, loadOlder]);

  const last = messages?.at(-1);
  const lastModel = messages?.findLast((m) => m.role === "assistant")?.metadata.model ?? null;
  const closed = branch.status === "merged" || branch.status === "archived";
  const canWrite = canEdit && !closed;
  const unanswered = last?.role === "user" && !live && !branch.is_streaming && canWrite && !last.metadata.run_id;
  const freeTier = billing.billing_mode === "workspace_subscription" && billing.platform_inference === "free_chain";
  const simulated = billing.billing_mode === "workspace_subscription" && billing.platform_inference === "mock";
  // The card shows the newest run where it happened: after its last message, before anything said later.
  const cardAfter = run && messages ? messages.findLast((m) => m.metadata.run_id === run.id)?.id : undefined;
  const inCard = (m: Message) => run !== null && m.metadata.run_id === run.id && m.metadata.step_type !== undefined;
  const canPropose = canWrite && !branch.is_main && branch.status === "active" && (branch.owner_id === me.id || branch.assigned_to_user_id === me.id || isAdmin);

  return (
    <section aria-label={`Conversation on ${branch.title}`} className="flex h-full min-w-0 flex-col">
      <header className="flex flex-wrap items-center gap-2 border-b border-line bg-panel px-4 py-2">
        <h1 className="min-w-0 truncate text-lg font-semibold">{branch.title}</h1>
        {branch.is_main ? <Badge tone="accent">shared with the team</Badge> : <><DomainChip id={branch.domain_role} /><BranchControls /></>}
        <span className="flex-1" />
        {canPropose && <Button small onClick={onReview} className="lg:hidden">Review and merge</Button>}
      </header>

      {freeTier && (
        <div role="note" className="bg-warn-soft px-4 py-2 text-sm text-warn">
          Free demo mode: do not paste confidential or sensitive data — switch to your own private key before inviting external teams.
        </div>
      )}
      {simulated && (
        <div role="note" className="bg-info-soft px-4 py-2 text-sm text-info">
          Replies here are simulated and nobody is billed. Add a free or private AI key to get real ones.
        </div>
      )}
      {!closed && branch.behind_main_by > 0 && <SyncBar busy={live !== null} onSynced={reload} />}
      {driving && <RunBar run={run} reload={session.reload} onBilling={onBilling} />}

      <div
        ref={scroller}
        onScroll={(e) => { const b = e.currentTarget; pinned.current = b.scrollHeight - b.scrollTop - b.clientHeight < 80; }}
        className="flex-1 overflow-y-auto"
      >
        <div className="mx-auto max-w-3xl space-y-4 px-4 py-4">
          {hasOlder && <div className="text-center"><Button variant="quiet" small onClick={() => { pinned.current = false; void loadOlder(); }}>Load earlier messages</Button></div>}
          {thread.loadError && (
            <Notice tone="danger">{thread.loadError} <button className="underline" onClick={() => void reload()}>Try again</button></Notice>
          )}
          {!messages && !thread.loadError && <p className="text-muted">Loading messages…</p>}
          {messages?.length === 0 && !live && (
            <div className="py-16 text-center text-muted">
              <p className="font-medium text-ink">Nothing here yet</p>
              <p>{canWrite ? "Ask the first question. Your team sees this thread, and anyone can fork from it." : "Messages will appear here."}</p>
            </div>
          )}
          {messages?.map((message) => (
            <Fragment key={message.id}>
              {(focus === message.id || !inCard(message)) && (
                <MessageItem
                  message={message} author={nameOf(message.author_id)} focused={focus === message.id}
                  onFork={canEdit ? (id) => startFork(branch, id) : undefined}
                  onOpenBranch={open}
                />
              )}
              {message.id === cardAfter && <RunCard run={run!} />}
            </Fragment>
          ))}
          {session.error && <Notice tone="danger">{session.error} <button className="underline" onClick={() => void session.reload()}>Try again</button></Notice>}
          {live && (
            <>
              {live.prompt !== null && (
                <article className="px-1 py-1">
                  <p className="mb-1 text-sm font-semibold">{nameOf(me.id)}</p>
                  <div className="rounded-xl bg-accent-soft px-4 py-2.5 break-words whitespace-pre-wrap">{live.prompt}</div>
                </article>
              )}
              <article className="px-1 py-1" aria-busy="true">
                <p className="mb-1 text-sm font-semibold">Assistant</p>
                {live.text ? <Markdown>{live.text}</Markdown> : <p className="animate-pulse text-muted">Thinking…</p>}
              </article>
            </>
          )}
          {!live && !driving && branch.is_streaming && <p className="animate-pulse text-muted">A reply is being written for a teammate…</p>}
          {thread.error && (
            <div role="alert"><Notice tone="danger">
              {thread.error.message}{" "}
              {NEEDS_BILLING.has(thread.error.code) && <button className="underline" onClick={onBilling}>Open usage and billing</button>}
            </Notice></div>
          )}
          {unanswered && (
            <div className="flex items-center gap-3 text-sm text-muted">
              This message has no reply yet.
              <Button small onClick={() => void thread.retry(last.id)}>Get a reply</Button>
            </div>
          )}
        </div>
      </div>

      {canWrite && driving ? <SteerBox run={run} reload={session.reload} /> : canWrite ? (
        <Composer
          onRunStarted={async () => { pinned.current = true; await session.restart(); await refresh(); }}
          streaming={live !== null} blocked={branch.is_streaming && !live} lastModel={lastModel} onStop={thread.stop}
          onSend={(text) => { pinned.current = true; return thread.send(text); }}
        />
      ) : (
        <footer className="flex flex-wrap items-center gap-3 border-t border-line bg-panel px-4 py-3 text-sm text-muted">
          {closed ? `This branch is ${branch.status}, so it is read-only.` : "You have view-only access to this workspace."}
          {closed && canEdit && <Button small onClick={() => startFork(branch)}>Fork to continue</Button>}
        </footer>
      )}
    </section>
  );
}

function SyncBar({ busy, onSynced }: { busy: boolean; onSynced: () => Promise<void> }) {
  const { api, selected, refresh, canEdit } = useWs();
  const action = useAction();
  const n = selected.behind_main_by;
  return (
    <div className="flex flex-wrap items-center gap-3 border-b border-line bg-sunken px-4 py-1.5 text-sm">
      <span>Behind main by {n} {n === 1 ? "merge" : "merges"}</span>
      {canEdit && (
        <Button small disabled={busy || action.busy || selected.is_streaming}
          onClick={() => void action.run(async () => { await api.sync(selected.id); await Promise.all([refresh(), onSynced()]); })}>
          Sync
        </Button>
      )}
      {action.error && <span className="text-danger">{action.error}</span>}
    </div>
  );
}

function BranchControls() {
  const { api, selected: branch, detail, me, isAdmin, refresh } = useWs();
  const [confirmShare, setConfirmShare] = useState(false);
  const { busy, error, run } = useAction();
  const mine = branch.owner_id === me.id;
  const patch = (body: Record<string, unknown>) => run(async () => { await api.patchBranch(branch.id, body); await refresh(); });
  const isPrivate = branch.visibility === "private";
  const canManage = (mine || isAdmin) && branch.status !== "merged";

  return (
    <>
      <Badge>{isPrivate ? "private" : "team"}</Badge>
      {canManage && (
        <details className="relative">
          <summary className="list-none rounded-lg px-2 py-1 text-sm text-muted hover:bg-sunken hover:text-ink">Manage</summary>
          <div className="absolute top-full left-0 z-20 mt-1 w-72 space-y-3 rounded-xl border border-line bg-panel p-3 shadow-lg max-sm:fixed max-sm:inset-x-4 max-sm:top-28 max-sm:w-auto">
            <label className="block text-sm">
              <span className="mb-1 block font-medium">Assigned to</span>
              <select disabled={busy || isPrivate} value={branch.assigned_to_user_id ?? ""} className={inputClass}
                onChange={(e) => void patch({ assigned_to_user_id: e.target.value || null })}>
                <option value="">Nobody</option>
                {detail.members.filter((m) => m.status === "active" && m.role !== "viewer").map((m) => (
                  <option key={m.user_id} value={m.user_id}>{m.display_name}</option>
                ))}
              </select>
              {isPrivate && <span className="mt-1 block text-muted">Share the branch before assigning it.</span>}
            </label>
            <Ownership key={`${branch.domain_role} ${branch.owned_paths}`} busy={busy} patch={patch} />
            {mine && branch.status === "active" && (isPrivate ? (
              confirmShare ? (
                <div className="space-y-2 text-sm">
                  <p>Everyone in the workspace will see this branch and its full history.</p>
                  <div className="flex gap-2">
                    <Button small variant="primary" disabled={busy} onClick={() => void patch({ visibility: "team", confirm_visibility_change: true })}>Share it</Button>
                    <Button small onClick={() => setConfirmShare(false)}>Cancel</Button>
                  </div>
                </div>
              ) : <Button small onClick={() => setConfirmShare(true)}>Share with the team</Button>
            ) : <Button small disabled={busy || branch.assigned_to_user_id !== null} onClick={() => void patch({ visibility: "private" })}>Make private</Button>)}
            {branch.status === "active" && <Button small disabled={busy} onClick={() => void patch({ status: "archived" })}>Archive</Button>}
            {branch.status === "archived" && <Button small disabled={busy} onClick={() => void patch({ status: "active" })}>Reopen</Button>}
            {error && <Notice tone="danger">{error}</Notice>}
          </div>
        </details>
      )}
    </>
  );
}

function Ownership({ busy, patch }: { busy: boolean; patch: (body: Record<string, unknown>) => Promise<boolean> }) {
  const { selected: branch } = useWs();
  const saved = branch.owned_paths.join(", ");
  const [paths, setPaths] = useState(saved);
  return (
    <form className="space-y-3 text-sm" onSubmit={(e) => { e.preventDefault(); void patch({ owned_paths: splitPaths(paths) }); }}>
      <Field label="Team">
        <select disabled={busy} value={branch.domain_role} className={inputClass} onChange={(e) => void patch({ domain_role: e.target.value })}>
          {DOMAINS.map((d) => <option key={d.id} value={d.id}>{d.name}</option>)}
        </select>
      </Field>
      <Field label="Owned paths" hint="Other teams' branches cannot write here.">
        <input value={paths} disabled={busy} onChange={(e) => setPaths(e.target.value)} placeholder="frontend/**" className={inputClass} />
      </Field>
      {paths !== saved && <Button small type="submit" variant="primary" disabled={busy}>Save paths</Button>}
    </form>
  );
}
