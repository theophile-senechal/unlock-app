-- ============================================================
-- Signature Strava automatique (v62)
-- La ligne s'ajoute quelques minutes après l'arrivée de la sortie sur Strava, sans ouvrir Unlock.
-- À lancer une fois dans Supabase (SQL Editor). Sans danger si relancé.
-- ============================================================

-- 1. Taille de bloc regardée par l'utilisateur (100 ou 250 m) : la ligne donne les mêmes % que sa carte
ALTER TABLE public.strava_users ADD COLUMN IF NOT EXISTS sig_grid smallint;

-- 2. File des sorties à signer, remplie par Strava (webhook) et vidée chaque minute
CREATE TABLE IF NOT EXISTS public.signature_file (
  activity_id text        PRIMARY KEY,
  athlete_id  bigint      NOT NULL,
  recu_at     timestamptz NOT NULL DEFAULT NOW(),
  apres       timestamptz NOT NULL DEFAULT NOW(),   -- pas avant cette heure (attente, puis réessais)
  essais      smallint    NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS signature_file_apres_idx ON public.signature_file (apres);
ALTER TABLE public.signature_file ENABLE ROW LEVEL SECURITY;
