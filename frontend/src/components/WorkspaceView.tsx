"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useWorkspace } from "@/hooks/useWorkspace";
import { DEV_USERS, useSession } from "@/lib/auth";
import { errorText } from "@/lib/api";
import type { Branch, User, Workspace, WsEvent } from "@/lib/types";
import { BillingDialog } from "./billing/BillingDialog";
import { Drawer } from "./contracts_drawer/Drawer";
import { ChatPane } from "./session/ChatPane";
import { SettingsDialog } from "./settings/SettingsDialog";
import { ForkDialog } from "./sidebar/ForkDialog";
import { Sidebar } from "./sidebar/Sidebar";
import { Avatar, Button, Notice } from "./ui";
import { WorkspaceProvider, type DrawerTab, type WorkspaceContextValue } from "./WorkspaceContext";

type Tab = "branches" | "chat" | "review";
const TABS: [Tab, string][] = [["branches", "Branches"], ["chat", "Session"], ["review", "Contracts & PR"]];
const QUOTA_NAME: Record<string, string> = { pool: "The team pool", member: "Your monthly limit", branch: "This branch's budget" };

interface Props {
  me: User;
  workspaces: Workspace[];
  workspaceId: string;
  initialBranch: string | null;
  onSwitch: (workspaceId: string) => void;
  onNew: () => void;
}

export function WorkspaceView({ me, workspaces, workspaceId, initialBranch, onSwitch, onNew }: Props) {
  const { api, devUser, switchDevUser, signOut } = useSession();
  const [branchId, setBranchId] = useState(initialBranch);
  const [focus, setFocus] = useState<string | null>(null);
  const [tab, setTab] = useState<Tab>("chat");
  const [drawer, setDrawer] = useState<DrawerTab>("contracts");
  const listeners = useRef(new Set<(event: WsEvent) => void>());
  const [dialog, setDialog] = useState<"billing" | "settings" | null>(null);
  const [fork, setFork] = useState<{ parent: Branch; messageId?: string } | null>(null);
  const [toasts, setToasts] = useState<{ id: number; text: string; tone: "info" | "danger" }[]>([]);
  const [loadingDemo, setLoadingDemo] = useState(false);
  const [revoked, setRevoked] = useState(false);
  const toastId = useRef(0);

  const notify = useCallback((text: string, tone: "info" | "danger" = "info") => {
    const id = ++toastId.current;
    setToasts((old) => [...old.filter((t) => t.text !== text).slice(-2), { id, text, tone }]);
    setTimeout(() => setToasts((old) => old.filter((t) => t.id !== id)), 6000);
  }, []);

  const subscribe = useCallback((listener: (event: WsEvent) => void) => {
    listeners.current.add(listener);
    return () => { listeners.current.delete(listener); };
  }, []);
  const showDrawer = useCallback((next: DrawerTab) => { setDrawer(next); setTab("review"); }, []);

  const onEvent = (event: WsEvent) => {
    const { type, data: d } = event;
    listeners.current.forEach((listener) => listener(event));
    if (type === "drift_alert_created" && d.severity === "blocker") notify("Drift found: a branch breaks a contract or a security rule", "danger");
    if (type === "access_revoked") setRevoked(true);
    if (type === "quota_warning") notify(`${QUOTA_NAME[d.scope as string] ?? "A budget"} is ${d.percent}% used`);
  };
  const { data, models, error, refresh, online, connected } = useWorkspace(api, workspaceId, onEvent);
  const selected = data && (data.branches.find((b) => b.id === branchId) ?? data.branches.find((b) => b.is_main));

  useEffect(() => {
    if (!selected) return;
    const query = new URLSearchParams({ w: workspaceId, b: selected.id });
    history.replaceState(null, "", `?${query}`);
  }, [workspaceId, selected]);

  const open = useCallback((id: string, messageId?: string) => {
    setBranchId(id);
    setFocus(messageId ?? null);
    setTab("chat");
  }, []);

  if (revoked) {
    return (
      <main className="grid min-h-dvh place-items-center p-6 text-center">
        <div><h1 className="text-xl font-semibold">You no longer have access to this workspace</h1><p className="mt-1 mb-4 text-muted">Ask an owner or admin to add you again.</p><Button onClick={() => location.assign(location.pathname)}>Go back</Button></div>
      </main>
    );
  }
  if (!data || !selected) {
    return <main className="p-8">{error ? <Notice tone="danger">{error} <button className="underline" onClick={() => void refresh()}>Try again</button></Notice> : <p className="text-muted">Loading workspace…</p>}</main>;
  }

  const { detail, billing } = data;
  const names = new Map(detail.members.map((m) => [m.user_id, m.display_name]));
  const nameOf = (id: string | null) => (id && names.get(id)) || "Teammate";
  const isAdmin = detail.my_role === "owner" || detail.my_role === "admin";
  const canLoadDemo = devUser !== null && isAdmin;
  const loadLoginDemo = async () => {
    setLoadingDemo(true);
    try {
      const demo = await api.loadLoginDemo(workspaceId);
      await refresh();
      open(demo.backend_branch_id);
      setDrawer("drift");
    } catch (problem) {
      notify(errorText(problem), "danger");
    } finally {
      setLoadingDemo(false);
    }
  };
  const context: WorkspaceContextValue = {
    ...data, api, me, models, online, selected, open, refresh, notify,
    isAdmin,
    canEdit: detail.my_role !== "viewer",
    startFork: (parent, messageId) => setFork({ parent, messageId }),
    nameOf, subscribe, showDrawer, loadLoginDemo: canLoadDemo ? loadLoginDemo : undefined,
  };
  const pane = (name: Tab) => `${tab === name ? "flex" : "hidden"} min-h-0 min-w-0 flex-col lg:flex`;

  return (
    <WorkspaceProvider value={context}>
      <div className="flex h-dvh flex-col">
        <header className="flex items-center gap-2 border-b border-line bg-panel px-3 py-2">
          <select
            aria-label="Workspace" value={workspaceId} className="min-w-0 rounded-lg bg-panel py-1 font-semibold"
            onChange={(e) => (e.target.value === "new" ? onNew() : onSwitch(e.target.value))}
          >
            {workspaces.map((w) => <option key={w.id} value={w.id}>{w.id === workspaceId ? detail.workspace.name : w.name}</option>)}
            <option value="new">New workspace…</option>
          </select>
          {!connected && <span role="status" className="text-sm text-warn">Reconnecting…</span>}
          <span className="flex-1" />
          <span className="hidden items-center gap-1 sm:flex" aria-label="People online">
            {online.filter((id) => id !== me.id).map((id) => <Avatar key={id} name={nameOf(id)} online />)}
          </span>
          {canLoadDemo && <Button small disabled={loadingDemo} onClick={() => void loadLoginDemo()} className="max-md:hidden">Load Login Drift Demo</Button>}
          <Button variant="quiet" small onClick={() => setDialog("settings")}>Team</Button>
          <Button variant="quiet" small onClick={() => setDialog("billing")}>
            Usage<span className="sr-only"> and billing</span>
          </Button>
          {devUser ? (
            <select aria-label="Signed in as" value={devUser} onChange={(e) => (e.target.value === "out" ? signOut() : switchDevUser(e.target.value))} className="rounded-lg border border-line bg-panel px-2 py-1 text-sm">
              {DEV_USERS.map((u) => <option key={u.email} value={u.email}>{u.name}</option>)}
              {!DEV_USERS.some((u) => u.email === devUser) && <option value={devUser}>{devUser}</option>}
              <option value="out">Sign out</option>
            </select>
          ) : <Button variant="quiet" small onClick={signOut}>Sign out</Button>}
        </header>

        <div role="tablist" aria-label="Panes" className="flex border-b border-line bg-panel lg:hidden">
          {TABS.map(([id, label]) => (
            <button key={id} role="tab" aria-selected={tab === id} onClick={() => setTab(id)} className={`flex-1 border-b-2 py-2 font-medium ${tab === id ? "border-accent" : "border-transparent text-muted"}`}>{label}</button>
          ))}
        </div>

        <div className="grid min-h-0 flex-1 grid-cols-1 lg:grid-cols-[15rem_minmax(0,1fr)_22rem] xl:grid-cols-[17rem_minmax(0,1fr)_26rem]">
          <aside className={`${pane("branches")} bg-panel lg:border-r lg:border-line`}><Sidebar /></aside>
          <main className={pane("chat")}>
            <ChatPane key={selected.id} focus={focus} onBilling={() => setDialog("billing")} onReview={() => showDrawer("merge")} />
          </main>
          <aside aria-label="Contracts, drift and merging" className={`${pane("review")} bg-panel lg:border-l lg:border-line`}><Drawer tab={drawer} /></aside>
        </div>
      </div>

      {dialog === "billing" && billing && <BillingDialog onClose={() => setDialog(null)} />}
      {dialog === "settings" && <SettingsDialog onClose={() => setDialog(null)} />}
      {fork && <ForkDialog {...fork} onClose={() => setFork(null)} />}
      <div aria-live="polite" className="pointer-events-none fixed inset-x-4 top-14 z-30 flex flex-col items-center gap-2">
        {error && <div className="rounded-lg shadow-lg"><Notice tone="danger">{error}</Notice></div>}
        {toasts.map((t) => <div key={t.id} className="rounded-lg shadow-lg"><Notice tone={t.tone}>{t.text}</Notice></div>)}
      </div>
    </WorkspaceProvider>
  );
}
