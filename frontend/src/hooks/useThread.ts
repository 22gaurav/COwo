import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, errorText, type Api } from "@/lib/api";
import { readEvents } from "@/lib/sse";
import type { Message } from "@/lib/types";

export interface TurnError {
  code: string;
  message: string;
}

interface Live {
  /** The prompt, shown at once while the server works. Null when retrying a saved message. */
  prompt: string | null;
  text: string;
}

/** Messages of one branch, plus the reply being streamed. Mount with key={branchId}. */
export function useThread(api: Api, branchId: string, onTurnEnd: () => void) {
  const [messages, setMessages] = useState<Message[] | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [live, setLive] = useState<Live | null>(null);
  const [error, setError] = useState<TurnError | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const abort = useRef<AbortController | null>(null);
  const alive = useRef(true);
  const latest = useRef(0);

  const reload = useCallback(async () => {
    const ticket = ++latest.current;
    try {
      const page = await api.messages(branchId);
      if (!alive.current || ticket !== latest.current) return; // a newer request has answered
      setMessages((old) => {
        // Keep older pages the reader already opened, as long as they still connect.
        const start = old?.findIndex((m) => m.id === page.items[0]?.id) ?? -1;
        if (old && start > 0) return [...old.slice(0, start), ...page.items];
        setCursor(page.next_cursor);
        return page.items;
      });
      setLoadError(null);
    } catch (problem) {
      if (alive.current) setLoadError(errorText(problem));
    }
  }, [api, branchId]);

  useEffect(() => {
    alive.current = true;
    // eslint-disable-next-line react-hooks/set-state-in-effect -- state changes only after the fetch resolves
    void reload();
    return () => {
      alive.current = false;
      abort.current?.abort(); // leaving the thread stops the reply; the server keeps what arrived
    };
  }, [reload]);

  const loadOlder = useCallback(async () => {
    if (!cursor) return;
    try {
      const page = await api.messages(branchId, cursor);
      setMessages((old) => [...page.items, ...(old ?? [])]);
      setCursor(page.next_cursor);
    } catch (problem) {
      setLoadError(errorText(problem));
    }
  }, [api, branchId, cursor]);

  const run = useCallback(
    async (body: { content?: string; retry_message_id?: string }): Promise<boolean> => {
      const controller = new AbortController();
      abort.current = controller;
      setError(null);
      setLive({ prompt: body.content ?? null, text: "" });
      let accepted = false;
      let settled = false;
      try {
        const response = await api.stream(branchId, body, controller.signal);
        accepted = true;
        for await (const { event, data } of readEvents(response.body!)) {
          if (event === "token") setLive((old) => old && { ...old, text: old.text + (data.text as string) });
          if (event === "done" || event === "error") settled = true;
          if (event === "error") {
            setError({ code: data.code as string, message: data.message as string });
          }
        }
        if (!settled) throw new TypeError("connection lost");
      } catch (problem) {
        if (!controller.signal.aborted && alive.current) {
          const code = problem instanceof ApiError ? problem.code : "CONNECTION_LOST";
          setError({ code, message: errorText(problem) });
        }
      }
      if (controller.signal.aborted) await new Promise((done) => setTimeout(done, 500)); // let the server save the partial reply
      if (alive.current) {
        await reload();
        setLive(null);
      }
      abort.current = null;
      onTurnEnd();
      return accepted;
    },
    [api, branchId, reload, onTurnEnd],
  );

  return {
    messages, live, error, loadError, reload, loadOlder,
    hasOlder: cursor !== null,
    send: (content: string) => run({ content }),
    retry: (id: string) => run({ retry_message_id: id }),
    stop: () => abort.current?.abort(),
    dismissError: () => setError(null),
  };
}
