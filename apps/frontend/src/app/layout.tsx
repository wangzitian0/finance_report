import type { Metadata } from "next";
import type { Viewport } from "next";
import { Analytics, AuthGuard } from "@/components/RootClients";
import { FrontendTelemetry } from "@/components/FrontendTelemetry";
import { analyticsClientIdMissingInDeployedEnv } from "@/lib/observability/analytics-env";
import { Inter } from "next/font/google";
import { Providers } from "./providers";
import "./globals.css";

const inter = Inter({
  subsets: ["latin"],
  variable: "--font-inter",
  display: "swap",
});

export const metadata: Metadata = {
  title: "Finance Report",
  description: "Personal financial management",
  manifest: "/site.webmanifest",
  icons: {
    icon: "/icon.svg",
    apple: "/apple-touch-icon.png",
  },
  appleWebApp: {
    capable: true,
    title: "Finance Report",
    statusBarStyle: "default",
  },
  other: {
    "mobile-web-app-capable": "yes",
  },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover",
  themeColor: "#7c3aed",
};

// Read OpenPanel config at request time (server-side), not build time. These are
// plain (non-NEXT_PUBLIC) vars so they are NOT inlined into the client bundle:
// staging and production share the same promoted image, and each environment
// supplies its own values via the container `environment:` block at runtime.
// `force-dynamic` opts the root segment out of static pre-render so the env is
// read per request rather than captured at build (the finance app is auth-gated
// and already effectively dynamic).
export const dynamic = "force-dynamic";

// `force-dynamic` runs RootLayout per request, so log the misconfig at most once
// per server process (mirrors the module-level guard in lib/api.ts) to avoid
// flooding container logs / the observability backend on every request.
let analyticsMisconfigWarned = false;

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  // Read container runtime config via bracket indexing so Next.js/SWC never
  // inlines `undefined` at image build time (#3428).
  const env = process.env;
  const openpanelClientId = env["OPENPANEL_CLIENT_ID"]?.trim();
  const appUrl = env["NEXT_PUBLIC_APP_URL"]?.trim();
  const openpanelEnvironment =
    env["OPENPANEL_ENVIRONMENT"]?.trim() ||
    env["NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT"]?.trim() ||
    env["ENVIRONMENT"]?.trim();
  const telemetryEnvironment =
    env["NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT"]?.trim() ||
    env["ENVIRONMENT"]?.trim();
  const gitSha =
    env["NEXT_PUBLIC_GIT_SHA"]?.trim() || env["GIT_COMMIT_SHA"]?.trim();
  const serviceVersion = env["SERVICE_VERSION"]?.trim() || gitSha;

  if (
    !analyticsMisconfigWarned &&
    analyticsClientIdMissingInDeployedEnv(openpanelClientId, appUrl, telemetryEnvironment)
  ) {
    analyticsMisconfigWarned = true;
    console.error(
      `[observability] OPENPANEL_CLIENT_ID is empty for ${appUrl}; ` +
        "page-view analytics is disabled. infra2 must issue the OpenPanel client id for this environment.",
    );
  }

  return (
    <html lang="en" suppressHydrationWarning>
      <body className={`${inter.variable} font-sans antialiased`}>
        {openpanelClientId ? (
          <Analytics
            clientId={openpanelClientId}
            apiUrl={env["OPENPANEL_API_URL"]?.trim()}
            scriptUrl={env["OPENPANEL_SCRIPT_URL"]?.trim()}
            environment={openpanelEnvironment}
          />
        ) : null}
        {/* Browser OTel → OTLP collector. Config is read HERE (server, at request time)
            and passed as props — same runtime-injection pattern as <Analytics>
            above — so one promoted image serves every env via its container
            `environment:` block (NEXT_PUBLIC_* would otherwise inline at build
            time and never pick up the per-env runtime value). No-op until the
            endpoint is set; mounts once, never blocks render. */}
        <FrontendTelemetry
          endpoint={env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"]?.trim()}
          environment={telemetryEnvironment}
          serviceVersion={serviceVersion}
          gitSha={gitSha}
        />
        <Providers>
          <AuthGuard>
            {children}
          </AuthGuard>
        </Providers>
      </body>
    </html>
  );
}
