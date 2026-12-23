"use client";

import { createContext, useContext } from "react";
import type { WorkspaceData } from "@/hooks/useWorkspace";
import type { Api } from "@/lib/api";
import type { Branch, ModelInfo, User, WsEvent } from "@/lib/types";

export type DrawerTab = "contracts" | "drift" | "merge";

export interface WorkspaceContextValue extends WorkspaceData {
  api: Api;
  me: User;
  models: ModelInfo[];
  online: string[];
  isAdmin: boolean;
  canEdit: boolean;
  selected: Branch;
  /** Opens a branch, optionally scrolled to one of its messages. */
  open: (branchId: string, messageId?: string) => void;
  startFork: (parent: Branch, messageId?: string) => void;
  refresh: () => Promise<void>;
  notify: (text: string, tone?: "info" | "danger") => void;
  /** Every realtime event, for views that follow one run closely. Returns the unsubscribe function. */
  subscribe: (listener: (event: WsEvent) => void) => () => void;
  showDrawer: (tab: DrawerTab) => void;
  loadLoginDemo?: () => Promise<void>;
  nameOf: (userId: string | null) => string;
}

const Context = createContext<WorkspaceContextValue | null>(null);
export const WorkspaceProvider = Context.Provider;

export function useWs(): WorkspaceContextValue {
  const value = useContext(Context);
  if (!value) throw new Error("useWs needs a WorkspaceProvider");
  return value;
}
