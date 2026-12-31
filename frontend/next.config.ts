import type { NextConfig } from "next";

const FORBIDDEN_PUBLIC_SECRET_VARS = [
  "NEXT_PUBLIC_SUPABASE_SERVICE_ROLE_KEY",
  "NEXT_PUBLIC_SERVICE_ROLE_KEY",
  "NEXT_PUBLIC_ENCRYPTION_KEY",
  "NEXT_PUBLIC_DATABASE_URL",
  "NEXT_PUBLIC_GROQ_API_KEY",
] as const;

function decodeJwtRoleUnverified(token: string): string | null {
  const parts = token.trim().split(".");
  if (parts.length !== 3 || !parts[1]) return null;
  try {
    const json = Buffer.from(parts[1], "base64url").toString("utf8");
    const parsed: unknown = JSON.parse(json);
    if (parsed && typeof parsed === "object" && "role" in parsed) {
      const role = (parsed as { role?: unknown }).role;
      return typeof role === "string" ? role : null;
    }
  } catch {
    return null;
  }
  return null;
}

function validateHttpUrl(rawValue: string | undefined, varName: string): void {
  const trimmed = rawValue?.trim() ?? "";
  if (!trimmed) {
    throw new Error(
      `Missing required frontend environment variable: ${varName}`
    );
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(
      `Invalid URL in frontend environment variable: ${varName}`
    );
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(
      `${varName} must use http:// or https://.`
    );
  }
  if (parsed.username || parsed.password) {
    throw new Error(`${varName} must not contain embedded credentials.`);
  }
}

function validateFrontendBuildEnv(): void {
  // 1. Block backend secrets from ever entering the client bundle.
  for (const forbidden of FORBIDDEN_PUBLIC_SECRET_VARS) {
    if (process.env[forbidden]?.trim()) {
      throw new Error(
        `Security error: ${forbidden} must never be exposed as a NEXT_PUBLIC_ frontend variable.`
      );
    }
  }

  const anonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY?.trim() ?? "";
  if (anonKey) {
    if (
      process.env.SUPABASE_SERVICE_ROLE_KEY?.trim() &&
      anonKey === process.env.SUPABASE_SERVICE_ROLE_KEY.trim()
    ) {
      throw new Error(
        "Security error: NEXT_PUBLIC_SUPABASE_ANON_KEY matches SUPABASE_SERVICE_ROLE_KEY."
      );
    }
    if (decodeJwtRoleUnverified(anonKey) === "service_role") {
      throw new Error(
        "Security error: NEXT_PUBLIC_SUPABASE_ANON_KEY contains a service_role JWT; use the public anon key only."
      );
    }
  }

  // 2. In production builds, require all three public variables explicitly
  //    (no silent localhost fallback).
  if (process.env.NODE_ENV === "production") {
    validateHttpUrl(
      process.env.NEXT_PUBLIC_SUPABASE_URL,
      "NEXT_PUBLIC_SUPABASE_URL"
    );
    if (!anonKey) {
      throw new Error(
        "Missing required frontend environment variable: NEXT_PUBLIC_SUPABASE_ANON_KEY"
      );
    }
    validateHttpUrl(
      process.env.NEXT_PUBLIC_API_URL,
      "NEXT_PUBLIC_API_URL"
    );
  }
}

validateFrontendBuildEnv();

const nextConfig: NextConfig = {
  poweredByHeader: false,
};

export default nextConfig;
