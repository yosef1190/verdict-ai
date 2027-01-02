-- Store the same versioned assessment returned by the research API.
-- Existing reports remain readable with a NULL assessment.
DO $$
BEGIN
    IF to_regclass('public.research_jobs') IS NOT NULL THEN
        ALTER TABLE public.research_jobs ADD COLUMN IF NOT EXISTS assessment jsonb;
    END IF;
    IF to_regclass('public.investigations') IS NOT NULL THEN
        ALTER TABLE public.investigations ADD COLUMN IF NOT EXISTS assessment jsonb;
    END IF;
END $$;
