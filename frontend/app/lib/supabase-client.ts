/**
 * Browser-side Supabase client (uses the anon/public key).
 *
 * Reads validated NEXT_PUBLIC_SUPABASE_URL and NEXT_PUBLIC_SUPABASE_ANON_KEY
 * via `./env`. Never hardcode credentials or service-role keys in frontend code.
 */
import { createBrowserClient } from "@supabase/ssr";
import { publicEnv } from "./env";

/**
 * Browser Supabase client — singleton, safe to call at module level.
 * Uses RLS via the user's session token automatically.
 */
export const supabase = createBrowserClient(
  publicEnv.supabaseUrl,
  publicEnv.supabaseAnonKey
);
