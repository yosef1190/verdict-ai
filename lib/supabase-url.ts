/**
 * Supabase project base URL.
 *
 * The Supabase SDK appends `/rest/v1` (data) and `/auth/v1` (auth) itself. If
 * `NEXT_PUBLIC_SUPABASE_URL` already ends with one of those paths, requests go
 * to `/rest/v1/rest/v1/...` and PostgREST rejects them with PGRST125 ("Invalid
 * path specified in request URL"). Strip the suffix defensively so a stray
 * value in the deployment settings cannot break auth or the wallet.
 */
let warned = false;

export function supabaseBaseUrl(): string {
  const raw = (process.env.NEXT_PUBLIC_SUPABASE_URL || "").trim().replace(/\/+$/, "");
  const base = raw.replace(/\/(?:rest|auth|storage)\/v1$/i, "").replace(/\/+$/, "");
  if (base !== raw && !warned) {
    warned = true;
    console.warn(
      "[supabase] NEXT_PUBLIC_SUPABASE_URL includes a REST/auth path. " +
        "Set it to the project base URL (https://<project>.supabase.co).",
    );
  }
  return base;
}
