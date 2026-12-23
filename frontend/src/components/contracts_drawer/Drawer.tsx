"use client";

import { useWs, type DrawerTab } from "../WorkspaceContext";
import { MergeDrawer } from "../merge_drawer/MergeDrawer";
import { ContractsPanel } from "./ContractsPanel";
import { DriftPanel } from "./DriftPanel";

export function Drawer({ tab }: { tab: DrawerTab }) {
  const { alerts, showDrawer } = useWs();
  const tabs: [DrawerTab, string][] = [["contracts", "Contracts & Rules"], ["drift", "Drift Alerts"], ["merge", "Merge / PR"]];
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div role="tablist" aria-label="Contracts, drift and merging" className="flex border-b border-line px-1">
        {tabs.map(([id, label]) => (
          <button
            key={id} role="tab" aria-selected={tab === id} onClick={() => showDrawer(id)}
            className={`flex flex-1 items-center justify-center gap-1.5 border-b-2 px-1 py-2.5 text-sm font-medium whitespace-nowrap ${tab === id ? "border-accent" : "border-transparent text-muted hover:text-ink"}`}
          >
            {label}
            {id === "drift" && alerts.length > 0 && (
              <span className="rounded-full bg-danger-soft px-1.5 text-xs text-danger tabular-nums">{alerts.length}<span className="sr-only"> open</span></span>
            )}
          </button>
        ))}
      </div>
      <div role="tabpanel" className="min-h-0 flex-1 overflow-y-auto">
        {tab === "contracts" && <ContractsPanel />}
        {tab === "drift" && <DriftPanel />}
        {tab === "merge" && <MergeDrawer />}
      </div>
    </div>
  );
}
