-- ============================================================
-- Stockage et communes précalculées (v60)
-- À lancer une fois dans Supabase (SQL Editor). Sans danger si relancé.
-- ============================================================

-- 1. Tracés compressés plus efficacement (lz4) et compressés dès 128 octets.
--    S'applique aux tracés enregistrés à partir de maintenant.
ALTER TABLE public.activities ALTER COLUMN polyline SET COMPRESSION lz4;
ALTER TABLE public.activities SET (toast_tuple_target = 128);

-- 2. Nombre de blocs de chaque commune (donnée publique : contours + chemins OpenStreetMap).
--    Rempli depuis /admin, bouton « Préparer les communes ». Environ 70 000 lignes, quelques Mo.
CREATE TABLE IF NOT EXISTS public.commune_blocs (
  code_insee  text     NOT NULL,
  grid        smallint NOT NULL,
  cells       integer  NOT NULL,
  inacc_pied  integer  NOT NULL DEFAULT 0,
  inacc_velo  integer  NOT NULL DEFAULT 0,
  inacc_tous  integer  NOT NULL DEFAULT 0,
  updated_at  timestamptz NOT NULL DEFAULT NOW(),
  PRIMARY KEY (code_insee, grid)
);
ALTER TABLE public.commune_blocs ENABLE ROW LEVEL SECURITY;

-- 3. Recherche rapide d'une commune par son code
CREATE INDEX IF NOT EXISTS communes_code_insee_idx ON public.communes (code_insee);
