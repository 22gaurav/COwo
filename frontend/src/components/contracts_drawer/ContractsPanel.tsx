"use client";

import { useEffect, useState } from "react";
import { useAction } from "@/hooks/useAction";
import { errorText } from "@/lib/api";
import type { Artifact, Contract, ContractSchema, ContractType, FieldSpec, Invariant, Proposal } from "@/lib/types";
import { Badge, Button, DomainChip, Notice } from "../ui";
import { useWs } from "../WorkspaceContext";
import { Decisions } from "./Decisions";

const GROUPS: [ContractType, string][] = [
  ["api_route", "API routes"], ["db_table", "Database tables"], ["env_var", "Environment variables"], ["shared_type", "Shared types"],
];

/** What main has agreed, and what the open branch would change about it. */
export function ContractsPanel() {
  const { contracts, invariants, selected } = useWs();
  return (
    <div className="space-y-6 p-4">
      {!selected.is_main && <OnThisBranch key={selected.id} />}
      <section className="space-y-3">
        <h2 className="font-semibold">Contracts on main</h2>
        {contracts.length === 0 && <p className="text-sm text-muted">No contracts yet. They are recorded when a branch that defines a route, table or variable is merged.</p>}
        {GROUPS.map(([type, title]) => {
          const items = contracts.filter((c) => c.contract_type === type).sort((a, b) => a.contract_key.localeCompare(b.contract_key));
          return items.length > 0 && (
            <div key={type}>
              <h3 className="mb-1.5 text-sm text-muted">{title}</h3>
              <ul className="space-y-1.5">{items.map((c) => <ContractRow key={c.id} contract={c} />)}</ul>
            </div>
          );
        })}
      </section>
      <section className="space-y-2">
        <h2 className="font-semibold">Security rules</h2>
        {invariants.length === 0 && <p className="text-sm text-muted">No security rules yet.</p>}
        <ul className="space-y-1.5">{invariants.map((rule) => <Rule key={rule.id} rule={rule} />)}</ul>
      </section>
      <Decisions />
    </div>
  );
}

function ContractRow({ contract }: { contract: Contract }) {
  return (
    <li>
      <details className="rounded-lg border border-line">
        <summary className="flex flex-wrap items-center gap-2 px-3 py-2">
          <Key text={contract.contract_key} />
          <DomainChip id={contract.owner_domain} />
          <Badge title={`Version ${contract.version}`}>v{contract.version}</Badge>
        </summary>
        <div className="border-t border-line px-3 py-2"><Schema schema={contract.schema_json} /></div>
      </details>
    </li>
  );
}

const Key = ({ text }: { text: string }) => <span className="min-w-0 flex-1 font-mono text-sm break-all">{text}</span>;

function Schema({ schema }: { schema: ContractSchema }) {
  const groups: [string, Record<string, FieldSpec> | undefined][] = [
    ["Request", schema.request], ["Response", schema.response], ["Columns", schema.columns], ["Fields", schema.fields],
  ];
  const facts = [
    schema.description, schema.auth && `Auth: ${schema.auth.replace("_", " ")}`,
    ...(schema.cookies ?? []).map((c) => `Cookie ${c.name}${c.flags.length ? ` (${c.flags.join(", ")})` : ""}`),
    schema.status_codes?.length && `Status codes: ${schema.status_codes.join(", ")}`,
    schema.env?.length && `Needs ${schema.env.join(", ")}`, schema.secret && "Holds a secret. Only the name is kept here.",
  ].filter(Boolean);
  return (
    <div className="space-y-2 text-sm">
      {groups.map(([title, fields]) => fields && Object.keys(fields).length > 0 && (
        <div key={title}><p className="text-muted">{title}</p><Fields fields={fields} /></div>
      ))}
      {facts.map((fact) => <p key={String(fact)} className="break-words">{fact}</p>)}
    </div>
  );
}

function Fields({ fields }: { fields: Record<string, FieldSpec> }) {
  return (
    <ul className="space-y-0.5 pl-3">
      {Object.entries(fields).map(([name, spec]) => (
        <li key={name}>
          <span className="font-mono break-all">{name}</span>{" "}
          <span className="text-muted">{spec.items ? `${spec.items.type} list` : spec.type}{!spec.required && ", optional"}{spec.nullable && ", can be null"}</span>
          {(spec.fields ?? spec.items?.fields) && <Fields fields={(spec.fields ?? spec.items?.fields)!} />}
        </li>
      ))}
    </ul>
  );
}

function Rule({ rule }: { rule: Invariant }) {
  return (
    <li className={`rounded-lg border border-line px-3 py-2 text-sm ${rule.status === "disabled" ? "text-muted" : ""}`}>
      <div className="flex flex-wrap items-center gap-2">
        <Key text={rule.rule_key} />
        {rule.status === "disabled" ? <Badge>off</Badge> : <Badge tone={rule.severity === "blocker" ? "danger" : "warn"}>{rule.severity}</Badge>}
      </div>
      <p className="mt-1 break-words">{rule.statement}</p>
    </li>
  );
}

const ACTION = { define: "defines", use: "relies on", remove: "removes" } as const;

function OnThisBranch() {
  const { api, selected: branch, canEdit, alerts, contracts, refresh } = useWs();
  const [data, setData] = useState<{ proposals: Proposal[]; files: Artifact[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const action = useAction();

  // `alerts` and `contracts` are replaced on every realtime event, which is the cue to look again.
  useEffect(() => {
    let current = true;
    Promise.all([api.proposals(branch.id), api.artifacts(branch.id)]).then(
      ([proposals, files]) => { if (current) { setData({ proposals, files }); setError(null); } },
      (problem) => { if (current) setError(errorText(problem)); },
    );
    return () => { current = false; };
  }, [api, branch.id, alerts, contracts]);

  if (error) return <Notice tone="danger">{error}</Notice>;
  if (!data || (!data.proposals.length && !data.files.length)) return null;
  const writable = canEdit && (branch.status === "active" || branch.status === "open_pr");
  return (
    <section className="space-y-2">
      <h2 className="font-semibold">On this branch</h2>
      <ul className="space-y-1.5">
        {data.proposals.map((p) => (
          <li key={p.contract_type + p.contract_key}>
            <details className="rounded-lg border border-line">
              <summary className="flex flex-wrap items-center gap-2 px-3 py-2">
                <Key text={p.contract_key} /><Badge tone={p.action === "use" ? "neutral" : "info"}>{ACTION[p.action]}</Badge>
              </summary>
              <div className="space-y-2 border-t border-line px-3 py-2">
                {p.action !== "remove" && <Schema schema={p.schema_json} />}
                {writable && (
                  <Button small disabled={action.busy} onClick={() => void action.run(async () => { await api.withdraw(branch.id, p); await refresh(); })}>
                    {p.action === "use" ? "Stop tracking this" : "Go back to main's version"}
                  </Button>
                )}
              </div>
            </details>
          </li>
        ))}
        {data.files.map((file) => (
          <li key={file.id}>
            <details className="rounded-lg border border-line">
              <summary className="flex flex-wrap items-center gap-2 px-3 py-2"><Key text={file.file_path} /><Badge>file</Badge></summary>
              <pre className="max-h-72 overflow-auto border-t border-line px-3 py-2 text-xs">{file.content}</pre>
            </details>
          </li>
        ))}
      </ul>
      {action.error && <Notice tone="danger">{action.error}</Notice>}
    </section>
  );
}
