import { NextResponse } from "next/server"

export const dynamic = "force-dynamic"

export function GET() {
  const env = process.env
  const gitSha = env["GIT_COMMIT_SHA"]?.trim() || "unknown"
  const version = env["SERVICE_VERSION"]?.trim() || gitSha

  return NextResponse.json(
    {
      git_sha: gitSha,
      version,
    },
    {
      headers: {
        "Cache-Control": "no-store",
      },
    },
  )
}
