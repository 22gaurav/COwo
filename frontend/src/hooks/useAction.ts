import { useCallback, useState } from "react";
import { errorText } from "@/lib/api";

/** Runs one request at a time and keeps its error for display next to the button. */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = useCallback(async (work: () => Promise<unknown>): Promise<boolean> => {
    setBusy(true);
    setError(null);
    try {
      await work();
      return true;
    } catch (problem) {
      setError(errorText(problem));
      return false;
    } finally {
      setBusy(false);
    }
  }, []);
  return { busy, error, run };
}
