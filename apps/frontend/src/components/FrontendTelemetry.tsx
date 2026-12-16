"use client";

import { useEffect } from "react";

import { initOtelConfig } from "@/lib/observability/otel";

export interface FrontendTelemetryProps {
  /** OTLP/HTTP endpoint, supplied at runtime by the server layout. */
  endpoint?: string;
  /** `deployment.environment` (e.g. staging / production / branch-main). */
  environment?: string;
  /** Service release version or fallback git sha for `service.version`. */
  serviceVersion?: string;
  /** Deployed git sha for `git.commit.sha`. */
  gitSha?: string;
}

/**
 * Mounts browser OpenTelemetry tracing exactly once on the client.
 *
 * Config arrives as props read server-side at request time (runtime injection,
 * mirroring `<Analytics>`) — NOT from client-inlined `NEXT_PUBLIC_*` — so a single
 * promoted image picks up each environment's values from its container env.
 * Renders nothing. `initOtelConfig` is a complete no-op when `endpoint` is empty, is
 * idempotent, and swallows its own errors — always safe to mount, never blocks
 * render. The heavy SDK stays behind the `"use client"` + `useEffect` boundary,
 * out of the server bundle.
 */
export function FrontendTelemetry({
  endpoint,
  environment,
  serviceVersion,
  gitSha,
}: FrontendTelemetryProps): null {
  useEffect(() => {
    initOtelConfig({
      endpoint,
      environment,
      serviceVersion,
      gitSha,
    });
  }, [endpoint, environment, serviceVersion, gitSha]);

  return null;
}
