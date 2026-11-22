# Unlock

Vos sorties Strava transformées en blocs débloqués sur la carte, commune par commune.

## Structure

```
app.py                  Flask (routes, API, conformité Strava)
icons.py                Jeu d'icônes au trait (une seule source pour les pages et le JavaScript)
templates/
  base.html, _ui.html   Gabarit commun (barre du haut, navigation mobile, menu, chargement, PWA)
  index.html            Carte (tracés / blocs / communes)
  stats.html            Statistiques
  timelapse.html        Animation mois par mois
  story.html            Générateur d'image story
  login.html            Connexion
  legal/                CGU, confidentialité, mentions légales
  deleted.html          Confirmation écrite de suppression des données
  offline.html, error.html
  lieux.html            Lieux à collectionner
  annee.html            Bilan de l'année (« Votre année Unlock »)
  admin_usage.html      Comportement des utilisateurs (admin, /admin/usage)
  leaderboard.html      Classement (DÉSACTIVÉ, voir plus bas)
acces.py               Grille des blocs, marge GPS de 20 m, blocs sans chemin
lieux.py               Lieux historiques et culturels : déblocage à moins de 60 m (page /lieux)
data/acces/            Blocs sans chemin par département (calcul mensuel, voir tools/acces)
data/lieux/            Lieux à collectionner par département (calcul mensuel, voir tools/acces)
tools/acces/           Calcul OpenStreetMap + .github/workflows/blocs-inaccessibles.yml
static/
  css/app.css           Design system
  js/app.js             Chargement, menus, installation PWA, toasts
  js/track.js           Mesure d'usage (jamais chargée pour l'admin ni après un refus)
  img/logo.svg          Logo (+ variantes maskable / carrée)
  icons/                Icônes PNG de l'app
  manifest.webmanifest, sw.js
  vendor/               Leaflet, Chart.js, dom-to-image-more (servis en local)
  fonts/                Sora (servie en local, pas de Google Fonts)
```

Les anciens fichiers HTML à la racine (versions plus récentes que celles de `templates/`) ont été fusionnés dans `templates/`. `leaderboard.html` n'existait qu'à la racine : `/leaderboard` plantait en production.

## Variables d'environnement

Voir `.env.example`. Nouvelles : `SITE_OWNER`, `ENABLE_LEADERBOARD` (false par défaut).

`SUPABASE_DB_LIMIT_MB` (facultatif, 500 par défaut) : taille de la base permise par l'offre Supabase, pour le suivi du stockage dans `/admin`. À passer à 8000 avec l'offre Pro.

`SECRET_KEY` est obligatoire en ligne : sur Vercel, l'appli refuse de démarrer si elle manque, fait moins de 16 caractères ou vaut la clé de développement. `CRON_SECRET` doit être défini, sinon le nettoyage quotidien répond 401.

## Conformité Strava (API Policy du 1er juin 2026)

- **Classement désactivé** : il affichait les noms et scores d'autres athlètes (§2.3), agrégeait les données de plusieurs utilisateurs (§5.4) et stockait durablement des données géographiques dérivées (§5.7, §6.2). Les routes `/leaderboard` et `/api/*leaderboard` renvoient 404 et la table `city_scores` n'est plus alimentée. Le nom de l'athlète n'est plus enregistré.
- **Cache d'activités en base (table `activities`) : 47 h maximum.** Au-delà, rechargement complet ; entre-temps, seules les nouvelles activités sont demandées à Strava (paramètre `after`, avec 3 jours de chevauchement pour les synchros tardives). Une activité supprimée sur Strava disparaît donc en moins de 48 h (§6.3). Le cron quotidien efface le cache expiré.
- **Comptes inactifs** : sans connexion pendant `INACTIVE_DAYS` (31 j par défaut), le cron renouvelle le jeton (refresh token), révoque l'accès Strava (place libérée sur le quota) et efface les données.
- **Compteur d'utilisateurs actifs** (≥ 1 connexion sur 31 jours) sur la page de connexion, masqué sous `MIN_ACTIVE_DISPLAY`.
- **Tableau de bord admin** (`/admin`, Menu) : places occupées sur le quota, actifs, arrivées/départs, dernière visite, santé (cron, quota de requêtes Strava, configuration). Accès réservé aux identifiants Strava de `ADMIN_ATHLETE_IDS`. Données 100 % anonymes (tables `app_events`, `app_daily_stats`, `app_kv`).
- **Jetons renouvelés automatiquement** (ils expirent après 6 h) : plus de carte vide après quelques heures.
- **Suppression** : « Se déconnecter » et « Supprimer mes données » révoquent l'accès et effacent `strava_users` + `city_scores` ; une confirmation écrite s'affiche (§2.5, §7.4).
- **Consentement** affiché sur la page de connexion (§2.1), politique de confidentialité RGPD (§7.3), clause d'exonération des prestataires tiers dans les CGU (§9.2).
- **OAuth** : paramètre `state` (anti-CSRF), vérification du scope accordé.
- **Marque Strava** : aucun logo officiel, uniquement des mentions texte (« Se connecter avec Strava », « Powered by Strava »), ce qui est permis par les Brand Guidelines.
- À prévoir : `/oauth/deauthorize` sera remplacé par `/oauth/revoke` le 1er juin 2027.

## Base de données

Dans Supabase (SQL Editor), **avant** de déployer :
- première fois : `migrations/2026-10-29_tout_en_un.sql` (nettoyage, cache d'activités, sécurité, tableau de bord) ;
- mode « Communes » : `migrations/2026-10-30_departements.sql` (un index, sans risque, relançable) ;
- utilisateurs depuis le lancement : `migrations/2026-10-30_utilisateurs_uniques.sql` (une colonne, sans risque, relançable) ;
- si `tout_en_un.sql` a déjà été lancé avant le tableau de bord : `migrations/2026-10-29_admin.sql`.
- « Devine la commune » : `migrations/2026-11-06_devine.sql` (une table, sans risque, relançable).
- Mesure d'usage : `migrations/2026-11-14_usage.sql` (cinq tables `usage_*`, sans risque, relançable). Sans elle, rien n'est enregistré et l'appli marche normalement.
- Historique long : `migrations/2026-11-19_historique.sql` (une colonne, relançable).
- Stockage et communes précalculées : `migrations/2026-11-21_stockage.sql` (compression lz4 des tracés, table `commune_blocs`, un index ; relançable). Ensuite, dans `/admin`, bouton « Préparer les communes » (page ouverte jusqu'à la fin, elle reprend si on la ferme).

Tables utilisées : `strava_users`, `activities` (cache 47 h), `communes`, `commune_blocs` (donnée publique précalculée), `app_events`, `app_daily_stats`, `app_kv`, `devine_parties`, `usage_*`.

## Prochaines étapes

### Avant / pendant la mise en ligne
- [ ] Supabase : exécuter `migrations/2026-10-29_tout_en_un.sql`.
- [ ] Vercel : `SECRET_KEY`, `CRON_SECRET`, `CARTO_API_KEY` (clé gratuite : carto.com/basemaps/apikey), puis `ADMIN_ATHLETE_IDS` une fois l'identifiant Strava connu (+ redéploiement). Optionnel : `MIN_ACTIVE_DISPLAY=1`.
- [ ] Pousser sur GitHub (supprimer les anciens HTML de la racine).
- [ ] Blocs sans chemin : après avoir poussé, lancer une fois la tâche GitHub « Blocs inaccessibles » (onglet Actions > Run workflow) pour calculer toute la France. Le Morbihan est déjà inclus.
- [ ] Vérifier sur le site : fond de carte, pourcentages des communes, tableau de bord admin (« Santé de l'app »).
- [ ] Demande en cours chez Strava : confirmer qu'une révocation libère une place sur le quota, et l'attribution Garmin (§4.4).

### Prochaines fonctionnalités (dans l'ordre)
1. **Améliorations de l'interface** : à préciser à partir des retours d'usage.
2. **Unlock Rewind** (bilan de l'année) : à préparer vers mi-novembre pour décembre.
3. **Lieux à collectionner** : châteaux et monuments « débloqués » quand une trace passe à proximité. Source : base Mérimée (data.culture.gouv.fr) et/ou OpenStreetMap. Recalcul à la volée, sans stockage durable (Strava §5.7 / §6.2).

### Fait récemment
- **Stockage et communes sans plafond (v60)** :
  - Tracés allégés à l'enregistrement : simplifiés à 5 m près au lieu de ~1 m (`POLY_SIMPLIFY_M`), environ 80 % de place en moins, moins de 1 % des blocs de 100 m changent (autant gagnés que perdus). Colonne `polyline` compressée en lz4.
  - Suivi du stockage dans `/admin` : Mo utilisés sur la limite (`SUPABASE_DB_LIMIT_MB`), plus grosses tables, tendance (une mesure par jour au nettoyage, 60 jours gardés dans `app_kv` `db_taille`).
  - Rotation automatique par paliers : à 70 % une alerte ; à 80 % historique limité à 5 000 sorties par personne et événements bruts d'usage gardés 30 jours ; à 90 % lecture de l'historique ancien en pause et événements bruts gardés 7 jours.
  - Communes précalculées (`commune_blocs`, bouton dans `/admin`) : nombre de blocs et de blocs sans chemin de chaque commune, pour les deux tailles de blocs. Chaque bloc visité est rattaché à sa commune en une requête spatiale (cases de ~1 km entièrement dans une commune d'abord, puis bloc par bloc) : toutes les communes visitées sont analysées, sans plafond (avant : 1 000 au plus). Distance par commune calculée à partir des blocs. Contours des 150 premières lus simplifiés directement en base. Tant que le précalcul n'est pas fini, l'ancienne méthode reste utilisée. Résultats identiques à l'ancienne méthode sur le jeu de test (2 écarts minimes sur 46 communes : un bloc en bordure, 0,4 km).
- **Revue de bugs (v59.2)** :
  - Réponse de la carte trop lourde : chaque commune envoyait son contour en pleine précision (~33 Ko, 1 Mo pour 21 communes, plus de 10 Mo pour 300, au-delà de la limite de 4,5 Mo de Vercel). Contours simplifiés à ~20 m et envoyés pour les 150 premières communes seulement (`OUTLINES_SENT`) ; les autres sont chargés à la demande (`Unlock.ensureOutline`, carte, story, timelapse).
  - Bilan de l'année : si l'historique ancien est encore en cours de chargement, `/api/annee` répond `history_pending` et la page attend la fin (sinon des blocs déjà visités les années passées comptaient comme nouveaux).
  - Compte sans sortie GPS : la story ne propose plus d'enregistrer une image vide et le timelapse désactive la lecture, avec un message dans les deux cas.
- **Communes manquantes (v59.1)** : des communes traversées (souvent à vélo, une seule fois) manquaient dans la vue Communes alors que leurs blocs apparaissaient. Deux causes corrigées : plafond relevé de 300 à 1 000 communes analysées (les moins fréquentées étaient écartées en premier), et recherche des communes à partir de vrais blocs visités au lieu de points arrondis à ~1 km, avec jusqu'à 3 passages pour rattacher les blocs visités encore sans commune. Test sur 60 petites communes du Morbihan traversées sur leur bord : 58 trouvées au lieu de 45 (les 2 autres n'ont aucun bloc dont le centre est dans la commune).
- **Bilan de l'année, France et partage (v59)** :
  - Deux écrans après « Vos départements » : « Votre France en 2026 » (carte des départements parcourus dans l'année, nouveaux cerclés de blanc, nombre de départements et « dont N nouveaux ») et « Votre part de la France » (% des communes de France explorées, « 87 communes explorées sur les 34 935 de France », communes découvertes dans l'année). Données dans `/api/annee` → `france` ; contours de `/api/france/geo`.
  - Chaque écran (sauf le dernier, qui a sa story) se partage : bouton en haut à droite, image 1080 × 1920 avec « Mon année 2026 » en haut et « unlock · unlock-app.fr » en bas, écran agrandi jusqu'à 1,3 fois (textes repliés avant l'agrandissement). Partage du téléphone ou téléchargement sur ordinateur ; si le navigateur refuse le partage (délai), une fenêtre le repropose d'un toucher. Fichiers `unlock-annee-2026-<écran>.png`, mesure `annee_partage` et `annee_telecharge` avec le nom de l'écran.
- **Vue France (v58)** :
  - Carte : 4e mode « France ». Les départements de métropole sont coloriés selon leur % de communes explorées (paliers 2, 5, 15, 40 %), la carte se cadre sur vos départements. Panneau : communes explorées sur le total national (« 87 / 34 935 »), départements touchés (« 6/101 »), communes à 100 %, top 5 des départements, top 5 des communes en France.
  - Clic sur un département : infobulle sur PC, fiche en bas sur téléphone (comme pour une commune), bouton « Voir les communes » qui ouvre le mode Communes sur ce département. Retour par « ‹ France » (PC), le bouton France ou « Toute la France » en tête de la liste « Changer ».
  - Story : 3e format « France » (« Ma France », « 87/34 935 communes explorées », « 6/101 départements », sous-ligne « dont N communes à 100 % » seulement si N ≥ 1), mêmes thèmes, fond transparent ou coloré.
  - `GET /api/france/geo` : contours simplifiés des 96 départements de métropole, calculés par paquets (3,5 s par appel) à partir de la table `communes` puis gardés dans `app_kv` (`geo_dep:<code>`). La page redemande tant que tout n'est pas calculé ; une fois complet, réponse mise en cache par le CDN. Aucune donnée Strava.
  - `/api/activities` renvoie `france` (`communes`, `departements`, `at100`) pour les totaux nationaux.
  - Barre des modes à 4 boutons : marges resserrées sous 430 px (police 12 px sous 360 px) pour garder le bouton des filtres sur la même ligne. Interrupteurs pleine largeur (`seg--block`) en parts égales.
- **Historique long, lieux en bulles, départements par numéro (v57)** :
  - La carte s'affiche avec les 2 000 activités les plus récentes (10 pages Strava), puis le reste de l'historique est lu en arrière-plan par `POST /api/historique`, 3 pages par appel (environ 3 s, sous la limite de temps de Vercel). Progression dans un message en bas d'écran, recalcul de la carte et des stats à la fin (`Unlock.onHistory`).
  - Le quota Strava est ménagé : pause au-delà de 60 % du quota du quart d'heure ou de 70 % de celui du jour (derniers en-têtes `X-ReadRateLimit`), reprise à la page suivante. Les synchros récentes passent toujours avant. Plafond de 10 000 activités par personne (stockage).
  - Règle des 47 h inchangée : à chaque relecture complète, l'ancien historique est effacé puis relu de la même façon. Il n'est jamais gardé plus de 47 h.
  - Nouvelle colonne `strava_users.hist_before` (migration `2026-11-19_historique.sql`). Sans elle, l'appli fonctionne comme avant (2 000 activités).
  - Lieux : les lieux proches se regroupent en bulles (nombre au centre, anneau bordeaux = part débloquée). Deux bulles ou points qui se toucheraient fusionnent : aucune superposition. Chaque lieu est seul à partir du zoom 17. Un clic sur une bulle zoome dessus.
  - Stats (v57.3) : la case « Commune » de la progression s'élargit selon le nom choisi (220 à 520 px sur PC), « Montrichard Val de Cher » n'est plus coupé. Écart de 14 px rétabli entre « Mes communes » et « Progression dans une commune ».
  - Contour des départements (v57.2) : l'union des communes laissait des centaines de minuscules fentes (192 morceaux pour le Morbihan au lieu de 20) dessinées en petits traits gris à l'intérieur du département. `_clean_outline` les referme (dilatation puis érosion de 30 m) et ne garde que les vrais trous et les vraies îles. URL des contours versionnée (`?v=2`) pour ne pas resservir l'ancien contour en cache.
  - Page Lieux (v57.1) : la liste des départements n'affiche plus le compteur (déjà visible dessous) et la case passe à 300 px sur PC, pour que le nom ne soit plus coupé (« 41 · Loir-et-Cher »).
  - Liste « Changer » des départements (carte et lieux) rangée par numéro (2A et 2B entre 19 et 21, outre-mer à la fin), avec le %. Le top 5 reste classé par %.
  - Messages en bas d'écran : largeur adaptée au texte (ils ne se tassaient plus en colonne étroite) et jamais sous les boutons de zoom de la carte.
- **Sécurité (v56)** : déconnexion uniquement par formulaire avec jeton CSRF (un lien vers `/logout` posé sur un autre site ne fait plus rien), `state` Strava obligatoire au retour de connexion, redirections `next=` limitées aux adresses internes (`_safe_next`, refuse `//`, `\` et les caractères de contrôle), jeton CSRF jamais vide (`_csrf_ok`, comparaison à temps constant), cron refusé si `CRON_SECRET` manque, en-têtes de sécurité sur toutes les réponses (CSP, `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy`, `Permissions-Policy`, HSTS), démarrage bloqué sur Vercel sans vraie `SECRET_KEY`.
- **Mesure d'usage** (section 21 de `app.py`, `static/js/track.js`, page `/admin/usage`) : pages vues, temps actif (onglet visible, interaction dans la dernière minute), sessions (30 min sans activité), appareil, système, navigateur, PWA ou site, temps d'affichage, erreurs, site d'origine à la première visite, actions clés (story téléchargée ou partagée, installation, export, timelapse, jeu…). Aucune donnée Strava. L'admin (`ADMIN_ATHLETE_IDS`) n'est jamais mesuré et il est aussi retiré des chiffres du tableau de bord existant (sauf des places Strava occupées). Envoi groupé toutes les 15 s, au clic sur un lien interne et à la fermeture (`/api/u`). Stockage : événements bruts 90 jours, résumés par session, par jour et par personne 25 mois, premières fois. À la déconnexion, la suppression ou l'inactivité, l'historique est détaché du compte (identifiant aléatoire négatif) pour garder les courbes de rétention. Refus possible sur la page Confidentialité (tout est effacé). Inclus dans « Télécharger mes chiffres » (`mon_usage.csv`). Désactivable en entier avec `USAGE_TRACKING=false`.
- **Story : bouton « Partager »** (feuille de partage du téléphone ou de l'ordinateur, avec l'image), affiché seulement si le navigateur sait partager un fichier. « Télécharger » reste à côté.
- **Navigation PC refaite** (≥ 1024 px, `app.css`) : onglets soulignés centrés dans la barre du haut, page active en bordeaux avec un trait en bas, logo à gauche et menu à droite sans chevauchement. Téléphone et tablette inchangés.
- **Devine la commune** (Menu, `/devine`, section 20 de `app.py`) : une commune par jour (heure de Paris), choisie parmi les communes explorées à 5 % ou plus (`DEVINE_PCT`), à reconnaître à sa forme, un seul essai. Contour seul au départ, bouton « Indice, voir mes blocs » qui affiche ses blocs sur la forme (le résultat précise « Avec l'indice » ou « Sans indice », la série compte pareil). Suggestions limitées aux communes du joueur (à 5 % ou plus), calculées dans le navigateur, sans tenir compte des majuscules, accents, tirets et apostrophes, « st » = « saint ». Toutes les communes explorées passent une fois avant de revenir, puis les ratées reviennent en premier (« Seconde chance »), une commune explorée après la 1re partie passe en priorité (« Nouvelle commune »). Série, communes trouvées, semaine, meilleure série et réussite. Bloqué sous 5 communes à 5 %. Réponse immédiate : la page reçoit d'avance les chiffres de chaque commune possible, « Valider » ne fait qu'une mise à jour en base qui renvoie la bonne commune. Point dans le menu tant que le défi du jour n'est pas joué. Parties enregistrées dans `devine_parties` (migration `2026-11-06_devine.sql`), effacées avec le compte. Page Confidentialité mise à jour.
- **Télécharger mes chiffres** (Menu, `/api/export`, section 19 de `app.py`) : un zip daté avec `mon_compte.csv` (droit d'accès RGPD), communes, départements, lieux, sports, records, évolution mensuelle (globale, par sport, par département, % par commune à partir de 5 %), résumé annuel avec écarts, habitudes, détail par sortie, cartes `blocs.geojson` et `communes.geojson`, et un `lisez-moi.txt`. CSV au format Excel français (point-virgule, virgule décimale, UTF-8 avec BOM). Calculé à la demande, rien n'est stocké. Pas de traces GPS (Strava a son propre export).
- **Bilan de l'année** (`/annee`, `/api/annee`, section 18 de `app.py`) : 8 écrans animés façon story (ouverture, chiffres clés, sortie la plus marquante, habitudes horaires, sports et mois record, top 5 des communes, départements, story à télécharger ou partager en PNG 1080 × 1920, trois couleurs). Calendrier (heure de Paris) : 1er-15 décembre carte d'annonce sur la carte + menu avec « Nouveau », 16-31 décembre carte + menu, janvier menu seul (« Votre bilan AAAA complet »), retiré au 1er février. L'admin le voit toute l'année (badge « Aperçu ») et choisit la période simulée avec le bouton « Aperçu admin » de la page. Tout est calculé à la demande pour l'utilisateur seul, rien n'est enregistré.
- **Interface sobre, sans emoji** : un seul jeu d'icônes au trait (`icons.py`, fonction Jinja `icon('nom')`, en JavaScript `Unlock.icon('nom')`, toasts `Unlock.toast(texte, 'nom')`). Titres et libellés sans emoji, petits titres gris en capitales sur les cartes de chiffres, évolutions en pastilles colorées (verte, rouge, grise « stable »), indicateurs des Stats en grille 2 × 2 sur téléphone, sélection en noir (modes de la carte, catégories), onglets soulignés dans la liste des lieux, menu neutre (seule la suppression en rouge), barre du bas avec un trait sur l'onglet actif. Aucune fonctionnalité retirée.
- **Accord explicite des CGU** : case à cocher obligatoire avant « Se connecter avec Strava » (vérifiée aussi par le serveur sur `/auth`). Comptes existants : fenêtre d'accord à la prochaine visite (`/conditions/accepter`), impossible à fermer sans accepter ou se déconnecter. Version et date enregistrées (`strava_users.cgu_version`, `cgu_accepted_at`, migration `2026-11-02_cgu.sql`). Changer `CGU_VERSION` dans `app.py` redemande l'accord à tous.
- **Connexion gardée 30 jours** : le cookie de session est durable (30 jours après la dernière visite, prolongé à chaque visite) au lieu de disparaître à la fermeture du navigateur. Page Confidentialité mise à jour.
- **Lieux à collectionner** (page `/lieux`, onglet « Lieux ») : châteaux, églises et abbayes, mégalithes, forts et remparts, musées, monuments, et côté nature points de vue et cascades nommés, parcs et jardins à visiter (botaniques, arboretums, protégés ou décrits sur Wikipédia), sommets décrits sur Wikipédia. Recherche de commune sur toute la France (`/api/lieux/communes`, index `data/lieux/communes.json`) : la carte se centre sur la commune avec son contour. Compteur à trois niveaux : commune, département, France. Un lieu est débloqué quand une sortie passe à moins de 60 m (ou de l'emprise d'un grand site). Compteur par département, filtres par catégorie, carte, liste « Débloqués » (date de 1re visite) / « À découvrir » (les plus proches d'abord), lien Wikipédia. Lieux extraits d'OpenStreetMap par la tâche mensuelle (`tools/acces/lieux_osm.py`, `data/lieux`, rien dans Supabase) ; calcul à la demande pour l'utilisateur seul, rien d'enregistré. Lieux retenus : nommés et protégés (monument historique), décrits sur Wikipédia, ou d'un type marquant.
- **Écran de lancement de l'app installée** : fond blanc cassé (#F4F3F5, comme le fond de l'app) avec le logo au centre. Android : `background_color` du manifeste et icônes « any » aux coins arrondis sur fond transparent. iPhone / iPad : 44 images `static/splash` (portrait et paysage, de l'iPhone SE à l'iPad Pro 13"), générées depuis `static/img/logo.svg`. Prise en compte après réinstallation de l'app sur l'écran d'accueil.
- **Admin : personnes connectées ces 7 derniers jours** : nom, prénom, dernière connexion et ID Strava (lien vers le profil, bouton copier, recherche). Visible seulement dans `/admin`. Nom relu sur Strava à la connexion puis au plus une fois par jour, effacé par le nettoyage quotidien 7 jours après sa dernière lecture (Strava API Policy §6.2). Migration `2026-11-01_noms_admin.sql`. Page Confidentialité mise à jour.
- **Stats : progression dans une commune** : courbe du % exploré mois après mois, commune choisie dans l'encart (les plus parcourues en premier, choix mémorisé). Mêmes filtres et même calcul que la carte (blocs sans chemin exclus), gain sur 12 mois affiché. Route `/api/commune_history`.
- **Story** : choix du sport (ou tous), à côté de la taille des blocs ; zoom fluide (molette plus douce, zoom continu, inertie) et boutons + / recentrer / − par crans de 0,25 ; noms longs (« Loir-et-Cher ») sur une ligne tant que possible, sinon deux lignes au plus. **Écran de chargement** adapté : 1re connexion (quelques minutes), retour après plus de 47 h (relecture, une à deux minutes), sinon simple chargement.
- **Blocs sans chemin et marge GPS** : un bloc sans aucune voie praticable à moins de 20 m (champ, marais, terrain militaire, aérodrome…) n'est plus compté dans le % de la commune, sauf s'il a été visité. Hachures grises sur la commune choisie (mode Blocs). Dans la Story Commune, ces blocs sont dessinés en gris légèrement teinté (voile clair sur fond transparent, plus sombre sur fond coloré) pour que l'image corresponde au %. La même marge de 20 m s'applique aux traces (imprécision du GPS) : 100 % devient atteignable partout. Profils à pied / vélo selon les sports affichés. Données OpenStreetMap calculées chaque mois par une tâche GitHub (`tools/acces`, environ 10 Mo pour la France dans `data/acces`, rien dans Supabase). Ski, natation et sports virtuels ne sont plus suivis.
- **Story « Département »** : choix Commune / Département dans l'éditeur Story. Carte de toutes les communes du département (dessinée en SVG, sans fond de carte), communes explorées colorées selon leur %, nom du département, % du département et communes explorées / total. Couleurs, fond transparent ou coloré, nom et chiffres masquables, « unlock » toujours en bas.
- **Utilisateurs depuis le lancement** (`/admin`) : total d'utilisateurs uniques et courbe cumulée jour par jour (nouveaux du jour au survol). Le total ne redescend jamais : il continue de monter quand des comptes inactifs sont révoqués, et survit à la purge du journal (400 jours) grâce à un relevé quotidien `app_daily_stats.new_users` (un nombre par jour, jamais revu à la baisse). Point de départ figé une fois (`app_kv.unique_baseline`) pour les comptes antérieurs au suivi. Limite assumée : une personne qui supprime ses données puis revient est comptée deux fois.
- **Dons Ko-fi** : « Soutenir Unlock » dans le Menu et en pied de page, fenêtre d'explication dans l'app puis page Ko-fi dans un nouvel onglet (via `/soutenir/go`, qui compte les clics de façon anonyme, visibles dans `/admin`). Activé uniquement si `KOFI_URL` est renseignée dans Vercel. Dons libres, sans contrepartie (Strava §5.8), minimum 2 € réglé côté Ko-fi. Paragraphes ajoutés aux CGU et à la politique de confidentialité.
- **Mode « Communes » de la carte** (3e mode après Tracés et Blocs) : toutes les communes d'un département, colorées selon le % exploré (0 % en gris clair), contours de toutes les communes et du département. Panneau : communes explorées / total, à 100 %, plus de 50 %, top 5 départements, top 5 communes, légende. Infobulle au clic (ordinateur, placée à droite / gauche / au-dessus / en dessous selon la place, jamais sous le panneau) ; fiche dans le panneau du bas (mobile). Département par défaut : meilleur % de communes visitées parmi ceux où au moins 5 communes sont visitées (`DEP_MIN_COMMUNES`), sinon le plus de communes visitées. Contours servis par `/api/departement/<code>/geo` (donnée publique, cache CDN 7 jours). Communes identifiées par code INSEE (homonymes distingués), jusqu'à 300 communes analysées.
- **Mes communes** (Stats, `/api/communes`) : km parcourus *dans* chaque commune, sorties, % exploré, blocs, 1re et dernière visite ; tri par colonne (ordinateur) ou menu « Trier par » (mobile, en cartes) ; recherche ; 10 premières puis « Voir tout ». Filtres année/sport/taille appliqués. Jusqu'à 100 communes, les plus fréquentées d'abord (`MAX_COMMUNES`).
- **Vos habitudes** (Stats) : sorties par semaine (comparées aux 4 dernières semaines), km par semaine, créneau horaire favori, jour favori, deux graphiques. Les filtres année/sport s'appliquent.

### Boîte à idées (à trancher)
Pas de champ libre public (risque de contenu n'importe quoi). Deux options sans modération :
- **Vote fermé** : l'admin propose 3 à 5 idées, les utilisateurs votent seulement (1 vote par compte, résultats dans `/admin`).
- **Retour privé** : message court (280 caractères) visible uniquement dans `/admin`, jamais affiché publiquement, limité à 1 envoi par jour et par compte.

### Idées en réserve
Séries de semaines avec nouveaux blocs, « ville de cœur » déclarée (compteur d'explorateurs par ville, affiché à partir de 5), trous à combler, plus grand carré exploré, communes voisines jamais visitées, journal des premières fois, calendrier d'exploration, exploration par sport, bilan hebdo en notification, « Où aller pour débloquer ? », objectifs par commune, badges, toi contre l'an dernier, timelapse en vidéo, carte de France des communes, poster HD, import GPX/FIT, masquer le domicile dans la Story, tests automatiques sur GitHub, contours de communes simplifiés (performance).

### Écarté
- **Météo** : absente de l'API Strava ; un service externe impliquerait de partager lieu et heure des sorties avec un tiers (Strava §6.2).
- **Statistiques globales entre utilisateurs** : interdites par la Strava API Policy (§5.4, §5.7).

### En attente d'un accord de Strava
- **Multijoueur / classement entre amis** : à demander à Strava (developers@strava.com) sous forme de dérogation écrite : opt-in explicite de chaque participant, amis uniquement, aucune donnée stockée au-delà du cache. Le code du classement est conservé (désactivé, `ENABLE_LEADERBOARD=false`).
