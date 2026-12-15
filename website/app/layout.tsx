import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "ModelGuard — ML reliability, with evidence",
  description:
    "A model-agnostic reliability and lifecycle control plane for monitoring, investigation, validation and safe model operations.",
  applicationName: "ModelGuard",
  robots: { index: true, follow: true },
  openGraph: {
    title: "ModelGuard — ML reliability, with evidence",
    description:
      "Observe model behavior. Investigate with evidence. Validate before action.",
    type: "website",
  },
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
