-- ============================================================
-- Signature Strava automatique : appel d'Unlock chaque minute (Supabase pg_cron + pg_net)
-- À lancer APRÈS 2026-12-12_signature_auto.sql, une seule fois.
--
-- Avant : Supabase > Database > Extensions, activer « pg_cron » et « pg_net ».
-- Remplacer les deux valeurs entre chevrons, sans laisser les chevrons :
--   <CRON_SECRET>  la même valeur que la variable CRON_SECRET dans Vercel
--   <ADRESSE>      l'adresse exacte du site, par exemple https://unlock-app.fr (sans / final)
-- Le secret reste dans le coffre chiffré de Supabase (Vault), il n'apparaît pas dans la tâche.
-- ============================================================

SELECT vault.create_secret('<CRON_SECRET>', 'unlock_cron_secret');

-- Toutes les minutes, mais Unlock n'est appelé que si des sorties attendent leur ligne
SELECT cron.schedule('unlock-signature', '* * * * *', $$
  SELECT net.http_post(
    url := '<ADRESSE>/api/cron/signature',
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || (SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name = 'unlock_cron_secret'),
      'Content-Type', 'application/json'),
    body := '{}'::jsonb,
    timeout_milliseconds := 15000)
  WHERE EXISTS (SELECT 1 FROM public.signature_file WHERE apres <= NOW());
$$);

-- Pour vérifier :   SELECT * FROM cron.job_run_details ORDER BY start_time DESC LIMIT 10;
-- Pour arrêter :    SELECT cron.unschedule('unlock-signature');
