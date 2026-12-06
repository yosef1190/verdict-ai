"use client";

import { supabase } from "./supabase";

const NETWORK_ERROR = "The server is unreachable. Check your connection and try again.";

function messageForStatus(status: number): string {
  if (status === 401 || status === 403) {
    return "Your session is no longer valid. Please log in again.";
  }
  if (status === 404) return "This resource was not found.";
  if (status === 429) return "Too many requests. Please wait a moment and try again.";
  if (status >= 500) {
    return `The server could not complete this request (HTTP ${status}). Please try again in a moment.`;
  }
  return `Unexpected response from the server (HTTP ${status}). Please try again.`;
}

/**
 * Read a response body without ever throwing.
 *
 * Proxies and crashes can return HTML or empty bodies. In that case synthesize
 * a status-based message so the UI can show something useful instead of a
 * JSON parse error.
 */
async function readBody(res: Response): Promise<any> {
  const raw = await res.text().catch(() => "");
  if (!raw) return res.ok ? {} : { error: messageForStatus(res.status) };
  try {
    return JSON.parse(raw);
  } catch {
    return { error: messageForStatus(res.status) };
  }
}

/**
 * Authenticated fetch helper that:
 * 1. Gets the current session from Supabase
 * 2. Attaches Authorization: Bearer <access_token> to every request
 * 3. On 401, tries one session refresh and retry
 * 4. Returns "session_expired" if refresh fails, "unauthorized" if the retry fails
 * 5. Distinguishes network failures ("network") from server failures
 * 6. Returns { res, body, error } for consistent handling across the app
 */
export async function authFetch(
  path: string,
  init: RequestInit = {}
): Promise<{ res: Response | null; body: any; error?: string }> {
  // Step 1: Get the current session
  const { data: sessionData, error: sessionError } = await supabase.auth.getSession();
  let session = sessionData?.session;

  if (sessionError || !session?.access_token) {
    const { data: refreshed, error: refreshError } = await supabase.auth.refreshSession();
    if (!refreshError && refreshed?.session?.access_token) session = refreshed.session;
  }

  if (!session?.access_token) {
    return { res: null, body: { error: "Please log in to continue." }, error: "no_session" };
  }

  const token = session.access_token;
  const headers = new Headers(init.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);

  // Step 2: Make the request with the Bearer token
  let res: Response;
  try {
    res = await fetch(path, {
      ...init,
      headers,
      // Include credentials if needed for cookie-based auth
      credentials: "include",
    });
  } catch {
    return { res: null, body: { error: NETWORK_ERROR }, error: "network" };
  }

  const body = await readBody(res);

  // Step 3: If 401, try to refresh the session and retry once
  if (res.status === 401) {
    const { data: refreshed, error: refreshError } = await supabase.auth.refreshSession();

    if (refreshError || !refreshed?.session?.access_token) {
      return { res: null, body: { error: "Session expired. Please log in again." }, error: "session_expired" };
    }

    const newToken = refreshed.session.access_token;
    const retryHeaders = new Headers(init.headers);
    retryHeaders.set("Authorization", `Bearer ${newToken}`);
    let res2: Response;
    try {
      res2 = await fetch(path, {
        ...init,
        headers: retryHeaders,
        credentials: "include",
      });
    } catch {
      return { res: null, body: { error: NETWORK_ERROR }, error: "network" };
    }
    const body2 = await readBody(res2);

    if (res2.status === 401) {
      return {
        res: res2,
        body: { ...body2, error: body2.error || "You are not authorized for this request." },
        error: "unauthorized",
      };
    }

    return { res: res2, body: body2 };
  }

  // Step 4: Successful response
  return { res, body };
}
