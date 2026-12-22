"use client";

import { createContext, useContext } from "react";
import type { WorkspaceData } from "@/hooks/useWorkspace";
import type { Api } from "@/lib/api";
import type { Branch, ModelInfo, User } from "@/lib/types";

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
  nameOf: (userId: string | null) => string;
}

const Context = createContext<WorkspaceContextValue | null>(null);
export const WorkspaceProvider = Context.Provider;

export function useWs(): WorkspaceContextValue {
  const value = useContext(Context);
  if (!value) throw new Error("useWs needs a WorkspaceProvider");
  return value;
}
