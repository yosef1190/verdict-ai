import { relay, requireUser, unauthorized } from "@/lib/research";

export const dynamic = "force-dynamic";

/** The signed-in user's credit balances and free-trial eligibility. */
export async function GET(req: Request) {
  let user;
  try {
    user = await requireUser(req);
  } catch {
    // Supabase could not verify the token (outage/misconfiguration). This is a
    // server failure, not a missing login, so do not answer 401.
    return Response.json(
      {
        error: "We could not verify your session right now. Please try again in a moment.",
        code: "auth_unavailable",
      },
      { status: 503 }
    );
  }
  if (!user) return unauthorized();
  return relay("/api/wallet", { user });
}
