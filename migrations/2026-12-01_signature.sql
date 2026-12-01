-- ============================================================
-- Signature Strava (v61)
-- À lancer une fois dans Supabase (SQL Editor). Sans danger si relancé.
-- ============================================================

-- 1. Réglages de chaque utilisateur (tout est désactivé par défaut)
ALTER TABLE public.strava_users ADD COLUMN IF NOT EXISTS sig_on    boolean NOT NULL DEFAULT false;  -- ligne ajoutée aux nouvelles sorties
ALTER TABLE public.strava_users ADD COLUMN IF NOT EXISTS sig_all   boolean NOT NULL DEFAULT false;  -- aussi sur les sorties sans nouveau bloc
ALTER TABLE public.strava_users ADD COLUMN IF NOT EXISTS sig_write boolean NOT NULL DEFAULT false;  -- Strava a accordé l'écriture (activity:write)
ALTER TABLE public.strava_users ADD COLUMN IF NOT EXISTS sig_since timestamptz;                     -- activation : seules les sorties après comptent

-- 2. Sorties déjà traitées : la ligne n'est jamais ajoutée deux fois, ni remise si elle a été effacée.
--    Seulement l'identifiant de la sortie et la date. Effacé après 30 jours, et avec le compte.
CREATE TABLE IF NOT EXISTS public.signature_sorties (
  activity_id text        PRIMARY KEY,
  athlete_id  bigint      NOT NULL,
  statut      text        NOT NULL,   -- ok, rien, deja, privee, absente, droits, en_cours
  created_at  timestamptz NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS signature_sorties_athlete_idx ON public.signature_sorties (athlete_id, created_at);
ALTER TABLE public.signature_sorties ENABLE ROW LEVEL SECURITY;
