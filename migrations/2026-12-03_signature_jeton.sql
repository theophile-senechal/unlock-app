-- ============================================================
-- Signature Strava : jeton à part (v61b)
-- Le droit d'écriture est gardé dans son propre jeton, pour qu'une connexion sur un autre appareil
-- (ou dans l'appli installée, qui a sa propre session) ne coupe plus la signature.
-- À lancer une fois dans Supabase (SQL Editor). Sans danger si relancé.
-- ============================================================
ALTER TABLE public.strava_users ADD COLUMN IF NOT EXISTS sig_token   text;
ALTER TABLE public.strava_users ADD COLUMN IF NOT EXISTS sig_refresh text;
ALTER TABLE public.strava_users ADD COLUMN IF NOT EXISTS sig_expires bigint;
