import { useCallback, useEffect, useRef, useState } from "react";
import { errorText, type Api } from "@/lib/api";
import type {
  ApiKey, Billing, Branch, Contract, DriftAlert, Invariant, LiveSession, MergeRequest, ModelInfo, WorkspaceDetail, WsEvent,
} from "@/lib/types";
import { useRealtime } from "./useRealtime";

export interface WorkspaceData {
  detail: WorkspaceDetail;
  branches: Branch[];
  billing: Billing;
  mergeRequests: MergeRequest[];
  keys: ApiKey[];
  sessions: LiveSession[];
  alerts: DriftAlert[];
  contracts: Contract[];
  invariants: Invariant[];
}

/** These carry their own data, so nothing needs refetching. */
const SELF_CONTAINED = new Set(["access_revoked", "quota_warning", "run_step_delta"]);

/** Everything around the chat. Events only say what changed; the data itself is always refetched. */
export function useWorkspace(api: Api, workspaceId: string, onEvent: (event: WsEvent) => void) {
  const [data, setData] = useState<WorkspaceData | null>(null);
  const [models, setModels] = useState<ModelInfo[]>([]);
  const [error, setError] = useState<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const latest = useRef(0);

  const refresh = useCallback(async () => {
    const ticket = ++latest.current;
    try {
      const [detail, branches, billing, mergeRequests, keys, sessions, alerts, contracts, invariants] = await Promise.all([
        api.workspace(workspaceId), api.branches(workspaceId), api.billing(workspaceId),
        api.mergeRequests(workspaceId), api.keys(workspaceId), api.liveSessions(workspaceId),
        api.openAlerts(workspaceId), api.contracts(workspaceId), api.invariants(workspaceId),
      ]);
      if (ticket !== latest.current) return;
      setData({ detail, branches, billing, mergeRequests, keys, sessions, alerts, contracts, invariants });
      setError(null);
    } catch (problem) {
      if (ticket === latest.current) setError(errorText(problem));
    }
  }, [api, workspaceId]);

  /** Several events often arrive together, so they share one refetch. */
  const refreshSoon = useCallback(() => {
    if (timer.current !== undefined) return; // not restarted: a busy agent sends events without a break
    timer.current = setTimeout(() => {
      timer.current = undefined;
      void refresh();
    }, 150);
  }, [refresh]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- state changes only after the fetch resolves
    void refresh();
    api.models().then(setModels, () => {});
    return () => { clearTimeout(timer.current); timer.current = undefined; };
  }, [api, refresh]);

  const realtime = useRealtime(api, workspaceId, (event) => {
    if (!SELF_CONTAINED.has(event.type)) refreshSoon();
    onEvent(event);
  });

  return { data, models, error, refresh, ...realtime };
}
