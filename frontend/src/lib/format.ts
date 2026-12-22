export function usd(micro: number): string {
  const dollars = micro / 1_000_000;
  if (micro !== 0 && Math.abs(dollars) < 0.01) return `$${dollars.toFixed(4)}`;
  return `$${dollars.toFixed(2)}`;
}

/** "2.50" to 2500000. Empty means no limit (null). Returns undefined when it is not a valid amount. */
export function parseUsd(text: string): number | null | undefined {
  const clean = text.trim().replace(/^\$/, "");
  if (!clean) return null;
  return /^\d{1,7}(\.\d{1,6})?$/.test(clean) ? Math.round(Number(clean) * 1_000_000) : undefined;
}

export function initials(name: string): string {
  return name.split(/\s+/).map((part) => part[0]).join("").slice(0, 2).toUpperCase();
}

export function time(iso: string): string {
  const date = new Date(iso);
  const today = date.toDateString() === new Date().toDateString();
  return date.toLocaleString(undefined, today ? { timeStyle: "short" } : { dateStyle: "medium", timeStyle: "short" });
}
