# Verdict

Next.js frontend (repo root) and Flask research API (`backend/`).

## Environment variables

### Vercel (Next.js)

```env
NEXT_PUBLIC_SUPABASE_URL=https://your-project.supabase.co
NEXT_PUBLIC_SUPABASE_ANON_KEY=your-supabase-anon-key
RESEARCH_API_URL=https://your-render-service.onrender.com
VERDICT_RELAY_SECRET=your-random-relay-secret
```

### Render (Flask)

```env
SUPABASE_URL=https://your-project.supabase.co
SUPABASE_SERVICE_ROLE_KEY=your-supabase-service-role-key
VERDICT_RELAY_SECRET=your-random-relay-secret
OXYLABS_API_KEY=your-oxylabs-api-key
NVIDIA_API_KEY=your-nvidia-api-key
GEMINI_API_KEY=your-gemini-api-key
OPENROUTER_API_KEY=your-openrouter-api-key
```

`VERDICT_RELAY_SECRET` must be identical on Vercel and Render. Any authenticated Supabase user can run Light, Medium, and Deep research without credit or subscription limits.
