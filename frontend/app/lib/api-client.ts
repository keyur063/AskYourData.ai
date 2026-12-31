/**
 * Typed fetch wrapper for the FastAPI backend.
 *
 * All backend calls go through this module so that:
 *  - The base URL comes from validated NEXT_PUBLIC_API_URL (no silent localhost
 *    fallback in production)
 *  - The Supabase JWT is attached automatically from the active session
 *  - Missing or expired authentication (HTTP 401) consistently signs out the
 *    stale session and redirects to /login (without forcing logout on 404/5xx
 *    or backend network errors)
 */
import { publicEnv } from "./env";
import { supabase } from "./supabase-client";

const API_URL = publicEnv.apiUrl;

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function handleExpiredAuth(): Promise<never> {
  await supabase.auth.signOut().catch(() => {});
  if (typeof window !== "undefined" && window.location.pathname !== "/login") {
    window.location.replace("/login");
  }
  throw new ApiError(401, "Your session has expired. Please sign in again.");
}

async function requireAccessToken(): Promise<string> {
  const {
    data: { session },
  } = await supabase.auth.getSession();
  const token = session?.access_token ?? null;
  if (!token) {
    return handleExpiredAuth();
  }
  return token;
}

async function extractErrorMessage(res: Response): Promise<string> {
  const text = await res.text().catch(() => "");
  if (!text) {
    return res.statusText || `Request failed (${res.status})`;
  }
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed && typeof parsed === "object" && "detail" in parsed) {
      const detail = (parsed as { detail?: unknown }).detail;
      if (typeof detail === "string" && detail.trim()) {
        return detail;
      }
    }
  } catch {
    // Fall back to raw text when response is not JSON
  }
  return text;
}

async function request<T>(
  method: string,
  path: string,
  body?: unknown
): Promise<T> {
  const token = await requireAccessToken();
  const headers: HeadersInit = {
    Authorization: `Bearer ${token}`,
  };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }

  const res = await fetch(`${API_URL}${path}`, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

  if (res.status === 401) {
    return handleExpiredAuth();
  }

  if (!res.ok) {
    const detail = await extractErrorMessage(res);
    throw new ApiError(res.status, detail);
  }

  if (res.status === 204) return null as T;
  return res.json() as Promise<T>;
}

async function uploadFile<T>(path: string, file: File): Promise<T> {
  const token = await requireAccessToken();
  const headers: HeadersInit = {
    Authorization: `Bearer ${token}`,
  };

  const formData = new FormData();
  formData.append("file", file);

  const res = await fetch(`${API_URL}${path}`, {
    method: "POST",
    headers,
    body: formData,
  });

  if (res.status === 401) {
    return handleExpiredAuth();
  }

  if (!res.ok) {
    const detail = await extractErrorMessage(res);
    throw new ApiError(res.status, detail);
  }

  return res.json() as Promise<T>;
}

export const apiClient = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body: unknown) => request<T>("POST", path, body),
  delete: <T>(path: string) => request<T>("DELETE", path),
  uploadFile: <T>(path: string, file: File) => uploadFile<T>(path, file),
};
