import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "COwo",
  description: "Branch, discuss and merge AI conversations as a team",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
