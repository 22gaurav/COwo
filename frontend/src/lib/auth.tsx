"use client";

import { ClerkProvider, SignIn, useAuth, useClerk } from "@clerk/react";
import { createContext, useContext, useMemo, useState, useSyncExternalStore } from "react";
import { createApi, type Api } from "./api";

const CLERK_KEY = process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY || "";
export const DEV_USERS = [
  { email: "alice@demo.local", name: "Alice", role: "owner, frontend" },
  { email: "bob@demo.local", name: "Bob", role: "editor, backend" },
  { email: "priya@demo.local", name: "Priya", role: "admin, security" },
  { email: "sam@demo.local", name: "Sam", role: "viewer" },
];

interface Session {
  api: Api;
  /** Set only with the local demo sign-in. */
  devUser: string | null;
  switchDevUser: (email: string) => void;
  signOut: () => void;
}

const SessionContext = createContext<Session | null>(null);

export function useSession(): Session {
  const session = useContext(SessionContext);
  if (!session) throw new Error("useSession needs an AuthProvider");
  return session;
}

const noop = () => {};
const STORAGE = "cowo.devUser";
// sessionStorage is per tab, so two tabs can be two teammates.
const readDevUser = () => sessionStorage.getItem(STORAGE);
const subscribeNever = () => noop;

function DevAuth({ children }: { children: React.ReactNode }) {
  const stored = useSyncExternalStore(subscribeNever, readDevUser, () => undefined);
  const [chosen, setChosen] = useState<string | null>(null);
  const user = chosen ?? stored;
  const api = useMemo(() => (user ? createApi(async () => ({ dev_user: user })) : null), [user]);
  const choose = (email: string) => {
    sessionStorage.setItem(STORAGE, email);
    setChosen(email);
  };
  if (user === undefined) return null; // static HTML, before the browser takes over
  if (!api || !user) return <DevSignIn onChoose={choose} />;
  return (
    <SessionContext.Provider
      value={{ api, devUser: user, switchDevUser: choose, signOut: () => { sessionStorage.removeItem(STORAGE); location.reload(); } }}
    >
      {/* A new key drops every piece of the previous person's state. */}
      <div key={user} className="contents">{children}</div>
    </SessionContext.Provider>
  );
}

function DevSignIn({ onChoose }: { onChoose: (email: string) => void }) {
  return (
    <main className="mx-auto flex min-h-dvh max-w-md flex-col justify-center gap-6 p-6">
      <div>
        <h1 className="text-2xl font-semibold">COwo</h1>
        <p className="mt-1 text-muted">Choose who to be. Open a second tab as someone else to see changes arrive live.</p>
      </div>
      <ul className="divide-y divide-line rounded-xl border border-line bg-panel">
        {DEV_USERS.map((user) => (
          <li key={user.email}>
            <button onClick={() => onChoose(user.email)} className="flex w-full items-center justify-between px-4 py-3 text-left hover:bg-sunken">
              <span className="font-medium">{user.name}</span>
              <span className="text-sm text-muted">{user.role}</span>
            </button>
          </li>
        ))}
      </ul>
      <p className="text-sm text-muted">Local demo sign-in. It has no passwords and only works with ENV=local.</p>
    </main>
  );
}

function ClerkSession({ children }: { children: React.ReactNode }) {
  const { isLoaded, isSignedIn, userId, getToken } = useAuth();
  const clerk = useClerk();
  const api = useMemo(
    () =>
      createApi(async (fresh = false) => {
        const token = await getToken({ skipCache: fresh });
        if (!token) throw new Error("Your session has ended. Sign in again.");
        return { token };
      }),
    [getToken],
  );
  if (!isLoaded) return <p className="p-8 text-muted">Loading…</p>;
  if (!isSignedIn) {
    return <main className="grid min-h-dvh place-items-center p-6"><SignIn routing="hash" /></main>;
  }
  return (
    <SessionContext.Provider value={{ api, devUser: null, switchDevUser: noop, signOut: () => void clerk.signOut() }}>
      <div key={userId} className="contents">{children}</div>
    </SessionContext.Provider>
  );
}

export function AuthProvider({ children }: { children: React.ReactNode }) {
  if (!CLERK_KEY) return <DevAuth>{children}</DevAuth>;
  return (
    <ClerkProvider publishableKey={CLERK_KEY}>
      <ClerkSession>{children}</ClerkSession>
    </ClerkProvider>
  );
}
