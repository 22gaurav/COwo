"use client";

import { useCallback, useEffect, useState } from "react";
import { errorText } from "@/lib/api";
import { AuthProvider, useSession } from "@/lib/auth";
import type { User, Workspace } from "@/lib/types";
import { Onboarding } from "./onboarding/Onboarding";
import { Button, Notice } from "./ui";
import { WorkspaceView } from "./WorkspaceView";

export function App() {
  return <AuthProvider><Home /></AuthProvider>;
}

function Home() {
  const { api, devUser, signOut } = useSession();
  const [me, setMe] = useState<User | null>(null);
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [query] = useState(() => new URLSearchParams(location.search));
  const [chosen, setChosen] = useState<string | null>(query.get("w"));
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(
    () => Promise.all([api.me(), api.workspaces()]).then(
      ([user, list]) => { setMe(user); setWorkspaces(list); setError(null); },
      (problem) => setError(errorText(problem)),
    ),
    [api],
  );
  useEffect(() => { void load(); }, [load]);

  if (error) {
    return (
      <main className="mx-auto max-w-lg space-y-3 p-8">
        <Notice tone="danger">{error}</Notice>
        <div className="flex gap-2"><Button onClick={() => void load()}>Try again</Button>{devUser && <Button variant="quiet" onClick={signOut}>Choose another person</Button>}</div>
      </main>
    );
  }
  if (!me) return <main className="p-8 text-muted">Loading…</main>;
  if (creating || workspaces.length === 0) {
    return (
      <Onboarding
        api={api} onCancel={workspaces.length ? () => setCreating(false) : undefined}
        onDone={async (id) => { await load(); setChosen(id); setCreating(false); }}
      />
    );
  }
  const current = workspaces.find((w) => w.id === chosen) ?? workspaces[0]!;
  return (
    <WorkspaceView
      key={current.id} me={me} workspaces={workspaces} workspaceId={current.id}
      initialBranch={current.id === query.get("w") ? query.get("b") : null}
      onSwitch={setChosen} onNew={() => setCreating(true)}
    />
  );
}
