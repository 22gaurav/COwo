import { useCallback, useEffect, useRef, useState } from "react";
import { errorText } from "@/lib/api";
import type { RunDetail, WsEvent } from "@/lib/types";
import { useWs } from "@/components/WorkspaceContext";

/** The newest run of the selected branch, live. Mount with key={branchId}. */
export function useRun() {
  const { api, detail, selected: branch, subscribe } = useWs();
  const workspaceId = detail.workspace.id;
  const [run, setRun] = useState<RunDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const latest = useRef(0);
  const known = useRef<string | null>(null);

  const reload = useCallback(async (runId?: string) => {
    const ticket = ++latest.current;
    try {
      const id = runId ?? known.current ?? (await api.latestRun(workspaceId, branch.id))?.id;
      const next = id ? await api.run(id) : null;
      if (ticket !== latest.current) return;
      known.current = next?.id ?? null;
      setRun(next);
      setError(null);
    } catch (problem) {
      if (ticket === latest.current) setError(errorText(problem));
    }
  }, [api, workspaceId, branch.id]);

  useEffect(() => {
    if (branch.is_main) return;
     
    void reload();
    const counter = latest;
    const unsubscribe = subscribe(({ type, data }: WsEvent) => {
      if (type === "connected") return void reload(); // events may have been missed
      if (data.branch_id !== branch.id || typeof data.run_id !== "string") return;
      if (type !== "run_step_delta") return void reload(data.run_id);
      const { step_id, offset, text } = data as { step_id: string; offset: number; text: string };
      setRun((old) => old && {
        ...old,
        steps: old.steps.map((s) =>
          // A gap means this tab joined late. The next refetch brings the whole text.
          s.id === step_id && s.status === "running" && offset <= s.output_content.length
            ? { ...s, output_content: s.output_content.slice(0, offset) + text }
            : s,
        ),
      });
    });
    return () => { counter.current++; unsubscribe(); };
  }, [reload, subscribe, branch.id, branch.is_main]);

  /** After starting a run: forget the one shown now and look for the newest. */
  const restart = useCallback(() => { known.current = null; return reload(); }, [reload]);
  return { run, error, restart, reload: useCallback(() => reload(), [reload]) };
}

export const isOpen = (run: RunDetail | null): run is RunDetail =>
  run !== null && !["completed", "failed", "canceled"].includes(run.status);
