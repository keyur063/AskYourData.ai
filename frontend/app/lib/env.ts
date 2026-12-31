/**
 * Validated public frontend environment configuration.
 *
 * Uses static `process.env.NEXT_PUBLIC_*` references so Next.js inlines them
 * safely into the client bundle, rejects accidental `service_role` keys, and
 * removes any silent `http://localhost:8000` fallback in production.
 */

function extractJwtRole(token: string): string | null {
  const parts = token.trim().split(".");
  if (parts.length !== 3 || !parts[1]) return null;
  try {
    const base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = base64.padEnd(Math.ceil(base64.length / 4) * 4, "=");
    const decoded =
      typeof atob === "function"
        ? atob(padded)
        : Buffer.from(padded, "base64").toString("utf8");
    const parsed: unknown = JSON.parse(decoded);
    if (parsed && typeof parsed === "object" && "role" in parsed) {
      const role = (parsed as { role?: unknown }).role;
      return typeof role === "string" ? role : null;
    }
  } catch {
    return null;
  }
  return null;
}

function normalizeUrl(raw: string, varName: string): string {
  let parsed: URL;
  try {
    parsed = new URL(raw);
  } catch {
    throw new Error(`Invalid URL configured for ${varName}.`);
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`${varName} must use http:// or https://.`);
  }
  if (parsed.username || parsed.password) {
    throw new Error(`${varName} must not embed credentials.`);
  }
  return raw.replace(/\/+$/, "");
}

const rawSupabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL?.trim() ?? "";
const rawSupabaseAnonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY?.trim() ?? "";
const rawApiUrl = process.env.NEXT_PUBLIC_API_URL?.trim() ?? "";
const isProduction = process.env.NODE_ENV === "production";

if (!rawSupabaseUrl || !rawSupabaseAnonKey) {
  throw new Error(
    "NEXT_PUBLIC_SUPABASE_URL and NEXT_PUBLIC_SUPABASE_ANON_KEY must be configured."
  );
}

if (extractJwtRole(rawSupabaseAnonKey) === "service_role") {
  throw new Error(
    "Security error: NEXT_PUBLIC_SUPABASE_ANON_KEY must not be a service_role key."
  );
}

if (!rawApiUrl && isProduction) {
  throw new Error(
    "NEXT_PUBLIC_API_URL must be explicitly configured in production."
  );
}

export const publicEnv = {
  supabaseUrl: normalizeUrl(rawSupabaseUrl, "NEXT_PUBLIC_SUPABASE_URL"),
  supabaseAnonKey: rawSupabaseAnonKey,
  apiUrl: normalizeUrl(
    rawApiUrl || "http://localhost:8000",
    "NEXT_PUBLIC_API_URL"
  ),
} as const;
