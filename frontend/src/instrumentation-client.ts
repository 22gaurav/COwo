import type { ErrorEvent } from "@sentry/nextjs";

const DSN = process.env.NEXT_PUBLIC_SENTRY_DSN;
const SECRET = /\b(?:sk-|ant-|gsk_|AIza|AQ\.)[\w.-]{6,}|\beyJ[\w-]{8,}\.[\w-]+\.[\w-]*|bearer\s+[\w.~+/=-]{8,}/gi;
const SENSITIVE_FIELD = /authorization|cookie|x-admin-secret|x-dev-user|api[_-]?key|token|secret|password/i;

function scrub(value: unknown): unknown {
  if (typeof value === "string") return value.replace(SECRET, "[REDACTED]");
  if (Array.isArray(value)) return value.map(scrub);
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, SENSITIVE_FIELD.test(key) ? "[REDACTED]" : scrub(item)]),
    );
  }
  return value;
}

// Off, and not even downloaded, unless a DSN was set at build time.
if (DSN) {
  void import("@sentry/nextjs").then((Sentry) =>
    Sentry.init({
      dsn: DSN,
      // Chat text and keys travel in request bodies, so nothing about requests or people is collected.
      dataCollection: {
        userInfo: false, cookies: false, httpHeaders: false, httpBodies: [], urlQueryParams: false,
        genAI: { inputs: false, outputs: false }, stackFrameVariables: false,
      },
      tracesSampleRate: 0,
      beforeSend: (event) => {
        delete event.request?.data;
        return scrub(event) as ErrorEvent;
      },
      beforeBreadcrumb: (crumb) => (crumb.category?.startsWith("ui.") ? null : (scrub(crumb) as typeof crumb)),
    }),
  );
}
