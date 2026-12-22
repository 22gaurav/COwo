import { useEffect, useEffectEvent, useState } from "react";
import { API_URL, type Api } from "@/lib/api";
import type { WsEvent } from "@/lib/types";

const FORBIDDEN = 4403;
const RENEW_MS = 30_000; // Clerk tokens last 60 seconds, and the server closes the socket when one expires

/** Workspace events over one WebSocket. `onEvent` also gets a "connected" event, the cue to refetch. */
export function useRealtime(api: Api, workspaceId: string, onEvent: (event: WsEvent) => void) {
  const [online, setOnline] = useState<string[]>([]);
  const [connected, setConnected] = useState(false);
  const deliver = useEffectEvent(onEvent);

  useEffect(() => {
    let socket: WebSocket | null = null;
    let timer: ReturnType<typeof setTimeout>;
    let attempt = 0;
    let stopped = false;

    const retry = () => {
      if (stopped) return;
      const delay = Math.min(30_000, 1000 * 2 ** attempt++) * (0.5 + Math.random() / 2);
      timer = setTimeout(connect, delay);
    };

    async function connect() {
      let who;
      try {
        who = await api.credentials();
      } catch {
        return retry();
      }
      if (stopped) return;
      socket = new WebSocket(`${API_URL.replace(/^http/, "ws")}/api/v1/ws/workspaces/${workspaceId}`);
      // The token goes in the first message: a URL would end up in server logs.
      socket.onopen = () => socket?.send(JSON.stringify({ type: "auth", ...who }));
      socket.onmessage = (message) => {
        const event: WsEvent = JSON.parse(message.data);
        if (event.type === "ready") {
          attempt = 0;
          setConnected(true);
          deliver({ type: "connected", data: {} });
        }
        if (event.type === "ready" || event.type === "presence") setOnline(event.data.online as string[]);
        else deliver(event);
      };
      socket.onclose = (event) => {
        setConnected(false);
        if (stopped) return;
        if (event.code === FORBIDDEN) deliver({ type: "access_revoked", data: {} });
        else retry();
      };
    }

    async function renew() {
      if (socket?.readyState !== WebSocket.OPEN) return;
      try {
        const who = await api.credentials(true);
        if ("token" in who && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "auth", ...who }));
      } catch {
        // The server closes the socket when the token runs out, and the normal reconnect takes over.
      }
    }

    void connect();
    const renewal = setInterval(() => void renew(), RENEW_MS);
    return () => {
      stopped = true;
      clearInterval(renewal);
      clearTimeout(timer);
      socket?.close();
    };
  }, [api, workspaceId]);

  return { online, connected };
}
