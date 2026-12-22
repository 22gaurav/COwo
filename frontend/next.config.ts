import path from "node:path";
import type { NextConfig } from "next";

// Local development reads the repository's single .env file.
try {
  process.loadEnvFile(path.join(__dirname, "..", ".env"));
} catch {
  // Docker and CI pass real environment variables instead.
}

const config: NextConfig = {
  // The app is a client of the API, so it exports to plain files: free on Azure Static Web Apps.
  output: "export",
  env: {
    NEXT_PUBLIC_API_URL: process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000",
    NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY: process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY || "",
    NEXT_PUBLIC_SENTRY_DSN: process.env.NEXT_PUBLIC_SENTRY_DSN || "",
  },
  // Codespaces serves `next dev` from its own domain, which Next.js blocks unless it is named here.
  allowedDevOrigins: process.env.APP_PUBLIC_URL ? [new URL(process.env.APP_PUBLIC_URL).hostname] : [],
  turbopack: { root: __dirname },
};

export default config;
