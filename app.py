import os
import re
import time
import secrets
import hmac
import hashlib
import requests
from urllib.parse import urlencode
import polyline
import json
from flask import Flask, redirect, request, jsonify, session, render_template, url_for, send_from_directory, abort, make_response, has_request_context, g
from dotenv import load_dotenv
from datetime import datetime, timedelta
import math
import numpy as np
import acces   # grille des blocs, marge GPS, blocs inaccessibles (données OpenStreetMap)
import lieux   # lieux historiques et culturels à collectionner (données OpenStreetMap)
import icons   # icônes au trait (pages et JavaScript)
import shapely
from shapely.geometry import Point, Polygon, shape as shp_shape
from shapely.ops import transform as shp_transform
from shapely.prepared import prep
from collections import defaultdict
from sqlalchemy import create_engine, text, table as sa_table, column as sa_column
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.pool import NullPool

# ============================================================
# 1. CONFIGURATION INITIALE
# ============================================================
load_dotenv()
app = Flask(__name__)
app.jinja_env.globals['icon'] = icons.icon
ICONS_JSON = json.dumps(icons.ICONS, separators=(',', ':'))
# Clé de signature des cookies de session. En ligne (Vercel), l'appli refuse de démarrer sans une vraie clé :
# avec la clé par défaut, n'importe qui pourrait fabriquer un cookie (et se faire passer pour l'admin).
_SECRET = os.getenv('SECRET_KEY', '').strip()
if os.getenv('VERCEL') and (len(_SECRET) < 16 or _SECRET == 'dev_secret_key_123'):
    raise RuntimeError("SECRET_KEY manquante ou trop courte (16 caractères minimum) : définir dans Vercel une longue chaîne aléatoire.")
app.secret_key = _SECRET or 'dev_secret_key_123'
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.getenv('VERCEL') is not None or os.getenv('SESSION_COOKIE_SECURE') == '1',
    # Connexion gardée 30 jours après la dernière visite (le délai est prolongé à chaque visite).
    # Sans cela, le cookie disparaît à la fermeture du navigateur et il faut repasser par Strava.
    # 30 jours < 31 jours : un compte inactif est révoqué après la fin de sa session (INACTIVE_DAYS).
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    SESSION_REFRESH_EACH_REQUEST=True,
)

# ------------------------------------------------------------
# Fonctionnalités / infos légales
# ------------------------------------------------------------
# Classement désactivé par défaut : il affiche les données Strava d'autres
# utilisateurs et les agrège par commune, ce que la Strava API Policy (juin 2026)
# interdit (§2.3, §5.4, §5.7, §6.2). Ne le réactiver qu'après accord écrit de Strava.
ENABLE_LEADERBOARD = os.getenv('ENABLE_LEADERBOARD', 'false').lower() == 'true'

SITE_OWNER = os.getenv('SITE_OWNER', 'Théophile Sénéchal')
LINKEDIN_URL = 'https://www.linkedin.com/in/th%C3%A9ophile-s%C3%A9n%C3%A9chal-5119181a9/'
# Dons (facultatif) : lien de la page Ko-fi. Vide = rien ne s'affiche dans l'app.
KOFI_URL = os.getenv('KOFI_URL', '').strip()
if KOFI_URL and not KOFI_URL.startswith('https://'): KOFI_URL = ''
ASSET_VERSION = '2026.12.13a'

# Utilisateurs actifs = au moins une connexion sur cette période (affiché sur la page de connexion)
ACTIVE_WINDOW_DAYS = 31
# Sans connexion pendant ce délai, l'accès Strava est révoqué et les données effacées :
# ça libère une place sur le quota d'athlètes autorisé par Strava.
INACTIVE_DAYS = int(os.getenv('INACTIVE_DAYS', '31'))
# En dessous de ce nombre, le compteur n'est pas affiché (évite « 2 explorateurs actifs »)
MIN_ACTIVE_DISPLAY = int(os.getenv('MIN_ACTIVE_DISPLAY', '5'))
# Quota d'athlètes accordé par Strava, et identifiants Strava des admins (séparés par des virgules)
STRAVA_ATHLETE_CAPACITY = int(os.getenv('STRAVA_ATHLETE_CAPACITY', '999'))
ADMIN_ATHLETE_IDS = {x.strip() for x in os.getenv('ADMIN_ATHLETE_IDS', '').split(',') if x.strip()}

def is_admin():
    return bool(ADMIN_ATHLETE_IDS) and str(session.get('athlete_id')) in ADMIN_ATHLETE_IDS

def _admin_ids():
    """Identifiants des admins, exclus de toutes les statistiques."""
    return [int(x) for x in ADMIN_ATHLETE_IDS if x.isdigit()]
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')

ALLOWED_GRID_SIZES = (100, 250)

def _grid_size(default=250):
    """Taille de bloc demandée, limitée à 100 m ou 250 m."""
    value = request.args.get('grid_size', default, type=int)
    return value if value in ALLOWED_GRID_SIZES else default

NAV_ITEMS = [
    ('map', '/', 'map', 'Carte'),
    ('lieux', '/lieux', 'landmark', 'Lieux'),
    ('timelapse', '/timelapse', 'play', 'Timelapse'),
    ('story', '/story', 'story', 'Story'),
    ('stats', '/stats', 'stats', 'Stats'),
]

# Version des CGU et de la politique de confidentialité : la changer redemande l'accord de chacun
CGU_VERSION = '2026-12-07'
_LEGAL_PATHS = ('/cgu', '/confidentialite', '/mentions-legales', '/conditions/accepter', '/logout', '/delete-account')

def _save_cgu(athlete_id):
    """Garde la preuve de l'accord (version et date) avec le compte. Sans la migration, l'accord reste dans la session."""
    if not (DB_URL and athlete_id): return
    try:
        with _engine().begin() as conn:
            conn.execute(text("UPDATE strava_users SET cgu_version = :v, cgu_accepted_at = NOW() WHERE athlete_id = :a"),
                         {"v": CGU_VERSION, "a": athlete_id})
    except Exception as e:
        print(f"Accord CGU (migration 2026-11-02_cgu.sql faite ?) : {e}")

def _safe_next(nxt, default='/'):
    """Redirection interne seulement : refuse //site, /\\site, les schémas et les caractères de contrôle."""
    nxt = (nxt or '').strip()
    if (not nxt.startswith('/') or nxt.startswith('//') or '\\' in nxt
            or any(ord(c) < 32 or ord(c) == 127 for c in nxt) or len(nxt) > 300):
        return default
    return nxt

def _csrf_ok(value):
    """Jeton du formulaire identique au jeton de la session (jamais vide)."""
    t = session.get('csrf')
    return bool(t) and isinstance(value, str) and secrets.compare_digest(value.encode(), t.encode())

# En-têtes de sécurité sur toutes les réponses
_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https:; connect-src 'self' https:; font-src 'self' data:; "
        "worker-src 'self'; manifest-src 'self'; object-src 'none'; base-uri 'self'; "
        "frame-ancestors 'none'; form-action 'self' https://www.strava.com")

@app.after_request
def security_headers(resp):
    h = resp.headers
    h.setdefault('Content-Security-Policy', _CSP)
    h.setdefault('X-Frame-Options', 'DENY')
    h.setdefault('X-Content-Type-Options', 'nosniff')
    h.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    h.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), payment=(), usb=()')
    h.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
    if app.config.get('SESSION_COOKIE_SECURE'):
        h.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
    if g.get('hist_more'):
        h['X-Unlock-Historique'] = '1'
    return resp

@app.before_request
def keep_session():
    """Sessions ouvertes avant cette mise à jour : elles deviennent durables à la visite suivante."""
    if 'access_token' in session and not session.permanent:
        session.permanent = True

@app.before_request
def backfill_athlete_id():
    """Sessions ouvertes avant la mise à jour : elles n'ont pas l'identifiant Strava.
    On le retrouve (base, sinon API Strava) une seule fois, pour l'afficher et activer le cache."""
    if 'access_token' not in session or session.get('athlete_id') or session.get('aid_checked'):
        return
    if request.path.startswith('/static') or request.path in ('/sw.js', '/manifest.webmanifest', '/favicon.ico'):
        return
    session['aid_checked'] = True
    token, aid = session['access_token'], None
    if DB_URL:
        try:
            with _engine().begin() as conn:
                row = conn.execute(text("SELECT athlete_id FROM strava_users WHERE access_token = :t"), {"t": token}).fetchone()
            aid = row[0] if row else None
        except Exception as e:
            print(f"Recherche de l'identifiant : {e}")
    if not aid:
        try:
            r = requests.get("https://www.strava.com/api/v3/athlete",
                             headers={'Authorization': f'Bearer {token}'}, timeout=5)
            if r.status_code == 200:
                aid = r.json().get('id')
        except Exception as e:
            print(f"Identifiant via Strava : {e}")
    if aid:
        session['athlete_id'] = aid

@app.context_processor
def inject_globals():
    if 'csrf' not in session:
        session['csrf'] = secrets.token_urlsafe(24)
    return {
        'nav_items': NAV_ITEMS,
        'linkedin_url': LINKEDIN_URL,
        'donations_enabled': bool(KOFI_URL),
        'asset_v': ASSET_VERSION,
        'leaderboard_enabled': ENABLE_LEADERBOARD,
        'session_user': 'access_token' in session,
        'csrf_token': session['csrf'],
        'site_owner': SITE_OWNER,
        'legal_updated': '7 décembre 2026',
        'inactive_days': INACTIVE_DAYS,
        'is_admin': is_admin(),
        'carto_key': os.getenv('CARTO_API_KEY', ''),
        'my_athlete_id': session.get('athlete_id'),
        'sync_state': sync_state(),
        'hist_pending': bool(_hist_pending()) if request.endpoint not in ('static', None) else False,
        # Utilisateur connecté qui n'a pas encore accepté cette version des CGU : fenêtre d'accord (sauf pages légales)
        'cgu_needed': 'access_token' in session and session.get('cgu') != CGU_VERSION and request.path not in _LEGAL_PATHS,
        'cgu_version': CGU_VERSION,
        'icons_json': ICONS_JSON,
        # Bilan de l'année : entrée du menu et carte d'annonce selon le calendrier (aperçu pour l'admin)
        'annee': annee_context(),
        # Devine la commune : ligne du menu (prêt, fait ou bloqué), sans requête à la base
        'devine': devine_menu(),
        # Mesure d'usage : chargée pour les personnes connectées, jamais pour l'admin ni après un refus
        'suivi': _usage_on(),
        'suivi_off': bool(session.get('suivi_off')),
        # Signature Strava : ligne du menu (None si la fonction est coupée ou réservée à l'admin)
        'sig': sig_menu() if request.endpoint not in ('static', None) else None,
    }

def sync_state():
    """Durée probable du prochain chargement, pour adapter les messages d'attente :
    'first' (jamais synchronisé : tout l'historique Strava est lu, quelques minutes),
    'refresh' (cache de 47 h expiré : relecture complète, une à deux minutes), 'fast' (quelques secondes)."""
    if 'access_token' not in session: return 'fast'
    if _raw_key() in RAW_DATA_CACHE: return 'fast'
    aid = session.get('athlete_id')
    if not (DB_URL and aid): return 'first'
    try:
        with _engine().connect() as conn:
            row = conn.execute(text("""SELECT full_sync_at IS NULL AS never,
                                              full_sync_at > NOW() - make_interval(hours => :h) AS fresh
                                       FROM strava_users WHERE athlete_id = :a"""),
                               {"h": DB_CACHE_MAX_AGE_HOURS, "a": aid}).fetchone()
    except Exception:
        return 'fast'
    if not row or row.never: return 'first'
    return 'fast' if row.fresh else 'refresh'

# ============================================================
# 2. CONFIGURATION DATABASE
# ============================================================
DB_URL = os.getenv('DATABASE_URL')

# ============================================================
# 3. CONFIGURATION STRAVA
# ============================================================
CLIENT_ID = os.getenv('STRAVA_CLIENT_ID')
CLIENT_SECRET = os.getenv('STRAVA_CLIENT_SECRET')
REDIRECT_URI = os.getenv('STRAVA_REDIRECT_URI', 'http://localhost:5000/callback')

# ============================================================
# 4. SPORTS
# ============================================================
# Sports suivis : à pied ou à vélo uniquement (ski, natation et sports virtuels ne débloquent rien)
SPORT_TRANSLATIONS = {
    'Run': 'Course à pied', 'TrailRun': 'Trail', 'Hike': 'Randonnée', 'Walk': 'Marche', 'Snowshoe': 'Raquettes',
    'Ride': 'Vélo', 'GravelRide': 'Gravel', 'E-BikeRide': 'Vélo Électrique', 'Velomobile': 'Vélomobile'
}
GPS_SPORTS = list(SPORT_TRANSLATIONS.keys())

# ============================================================
# 5. CACHES
# ============================================================
# Strava API Policy :
#   §6.2 : pas plus de 7 jours de cache ;
#   §6.3 : une activité supprimée sur Strava doit disparaître sous 48 h.
# → Les activités sont gardées en base (table `activities`) au maximum 47 h,
#   puis rechargées entièrement. Entre-temps, seules les nouvelles sont demandées.
DB_CACHE_MAX_AGE_HOURS = 47
MEMORY_TTL_SECONDS = 600          # petit cache mémoire (même instance serveur)
INCREMENTAL_OVERLAP_SECONDS = 3 * 86400   # rattrape les activités envoyées en retard

# Historique long : la carte s'affiche d'abord avec les 2 000 activités les plus récentes (10 pages de 200),
# puis le reste est lu en arrière-plan par paquets de 3 pages, seulement si le quota Strava le permet.
FIRST_PAGES = 10
HISTORY_PAGES_PER_CALL = 3        # environ 3 secondes par appel : bien en dessous de la limite de temps de Vercel
HISTORY_MAX_ACTIVITIES = 10000    # au-delà, on garde les plus récentes (stockage Supabase)
QUOTA_PAUSE_15MIN = 0.60          # pause de l'historique au-delà de 60 % du quota du quart d'heure
QUOTA_PAUSE_DAY = 0.70            # et au-delà de 70 % du quota du jour (les synchros récentes passent avant)

RAW_DATA_CACHE = {}     # user_key -> (timestamp, activities)
API_RESULT_CACHE = {}   # user_key -> {"_ts": timestamp, cache_key: data}

def _user_key():
    return str(session.get('athlete_id') or session.get('access_token'))

def _raw_key():
    """Clé du cache mémoire des activités. Elle change à chaque morceau d'historique ajouté (session['hist_v']) :
    une autre instance du serveur ne peut donc pas resservir une ancienne liste."""
    return _user_key() + ':' + str(session.get('hist_v', ''))

def _purge_expired_caches():
    now = time.time()
    for k in [k for k, (ts, _) in RAW_DATA_CACHE.items() if now - ts > MEMORY_TTL_SECONDS]:
        RAW_DATA_CACHE.pop(k, None)
    for k in [k for k, v in API_RESULT_CACHE.items() if now - v.get('_ts', 0) > MEMORY_TTL_SECONDS]:
        API_RESULT_CACHE.pop(k, None)

def _result_cache(user_key):
    _purge_expired_caches()
    if user_key not in API_RESULT_CACHE:
        API_RESULT_CACHE[user_key] = {'_ts': time.time()}
    return API_RESULT_CACHE[user_key]

def _data_version(activities):
    """Change dès qu'une activité arrive : invalide les résultats calculés."""
    if not activities: return "0"
    return f"{len(activities)}-{max(str(a['id']) for a in activities)}"

# ============================================================
# 6. FONCTIONS UTILITAIRES
# ============================================================
M_PER_DEG = 111320.0
MAX_COMMUNES = 1000  # communes analysées au maximum (les plus fréquentées d'abord)
OUTLINES_SENT = 150  # contours inclus dans la réponse de la carte (les autres à la demande)

def _dlon(lat_c, dlat):
    """Largeur d'un bloc en degrés de longitude à cette latitude, pour des blocs vraiment carrés
    (un degré de longitude rétrécit avec la latitude : ~76 km en Bretagne, contre 111 km pour la latitude)."""
    return dlat / max(0.05, math.cos(math.radians(lat_c)))

def cell_key(lat, lon, dlat):
    lat_c = round(lat / dlat) * dlat
    dl = _dlon(lat_c, dlat)
    return (round(lat_c, 6), round(round(lon / dl) * dl, 6))

def get_cells_from_polyline(pts, grid_size_deg):
    """Blocs carrés (côté = grid_size_deg × 111,32 km) traversés par une trace, ou longés à moins de
    20 m de leur bord : marge d'imprécision du GPS, la même que pour les chemins (voir acces.py)."""
    return acces.trace_cells(pts, grid_size_deg)

def commune_cells(geom, dlat):
    """Tous les blocs dont le centre est dans la commune (géométrie en (lat, lon), toutes ses parties)."""
    min_lat, min_lon, max_lat, max_lon = geom.bounds
    lats, lons = [], []
    for i in range(math.floor(min_lat / dlat), math.ceil(max_lat / dlat) + 1):
        lat_c = i * dlat
        dl = _dlon(lat_c, dlat)
        js = range(math.floor(min_lon / dl), math.ceil(max_lon / dl) + 1)
        lats.extend([lat_c] * len(js)); lons.extend(j * dl for j in js)
    if not lats: return set()
    la, lo = np.array(lats), np.array(lons)
    inside = shapely.contains_xy(geom, la, lo)
    return {(round(float(x), 6), round(float(y), 6)) for x, y in zip(la[inside], lo[inside])}

def commune_keys(geom, dlat):
    """Mêmes blocs que commune_cells, en clés entières (acces.ij_keys) : bien plus rapide pour le précalcul."""
    min_lat, min_lon, max_lat, max_lon = geom.bounds
    I_all, J_all = [], []
    for i in range(math.floor(min_lat / dlat), math.ceil(max_lat / dlat) + 1):
        dl = _dlon(i * dlat, dlat)
        js = np.arange(math.floor(min_lon / dl), math.ceil(max_lon / dl) + 1, dtype=np.int64)
        I_all.append(np.full(len(js), i, np.int64)); J_all.append(js)
    if not I_all: return np.empty(0, np.int64)
    I, J = np.concatenate(I_all), np.concatenate(J_all)
    lat = np.round(I * dlat, 6)
    lon = np.round(J * (dlat / np.maximum(0.05, np.cos(np.radians(I * dlat)))), 6)
    inside = shapely.contains_xy(geom, lat, lon)
    return acces.ij_keys(I[inside], J[inside])

def get_current_iso_period():
    year, week, _ = datetime.now().isocalendar()
    return f"{year}-W{week:02d}"

def get_current_week_display():
    today = datetime.now()
    iso_year, iso_week, _ = today.isocalendar()
    week_start = datetime.fromisocalendar(iso_year, iso_week, 1)
    week_end = datetime.fromisocalendar(iso_year, iso_week, 7)
    return f"{week_start:%d/%m/%Y} - {week_end:%d/%m/%Y}"

# ============================================================
# 7. ACTIVITÉS STRAVA
# ============================================================
class StravaAuthError(Exception):
    """Le jeton Strava n'est plus valide et n'a pas pu être renouvelé."""

def _valid_token():
    """Renvoie un jeton d'accès valide, en le renouvelant si besoin (ils expirent après 6 h)."""
    token = session.get('access_token')
    expires_at = session.get('expires_at') or 0
    refresh = session.get('refresh_token')
    if not refresh or expires_at > time.time() + 120:
        return token
    try:
        r = requests.post("https://www.strava.com/oauth/token", data={
            'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET,
            'grant_type': 'refresh_token', 'refresh_token': refresh}, timeout=10)
    except Exception:
        return token
    if r.status_code != 200:
        raise StravaAuthError()
    d = r.json()
    session['access_token'] = d['access_token']
    session['refresh_token'] = d.get('refresh_token', refresh)
    session['expires_at'] = d.get('expires_at', 0)
    if DB_URL and session.get('athlete_id'):
        try:
            with _engine().begin() as conn:
                conn.execute(text("UPDATE strava_users SET access_token = :t, refresh_token = :r WHERE athlete_id = :a"),
                             {"t": d['access_token'], "r": session['refresh_token'], "a": session['athlete_id']})
        except Exception as e:
            print(f"Mise à jour du jeton : {e}")
    return d['access_token']

POLY_SIMPLIFY_M = 5.0     # précision gardée : points retirés s'ils sont à moins de 5 m de la ligne (Strava : ~1 m)

def lighten_polyline(enc):
    """Tracé allégé pour le stockage : simplifié à 5 m près (environ 80 % de place en moins sur un tracé dense).
    Coordonnées non arrondies : l'arrondi faisait bouger des blocs pour presque aucun gain.
    Effet mesuré sur les blocs de 100 m : moins de 1 % basculent au bord de la marge de 20 m, autant gagnés que perdus.
    En cas de souci, le tracé d'origine est gardé."""
    try:
        pts = polyline.decode(enc)
        if len(pts) < 3: return enc
        kx = math.cos(math.radians(sum(p[0] for p in pts) / len(pts)))
        simp = shapely.LineString([(lo * kx, la) for la, lo in pts]).simplify(POLY_SIMPLIFY_M / 111320, preserve_topology=False)
        out = [(round(y, 5), round(x / kx, 5)) for x, y in simp.coords]
        if len(out) < 2: return enc
        light = polyline.encode(out)
        return light if len(light) < len(enc) else enc
    except Exception:
        return enc

def _clean_activity(act):
    start_utc = act.get('start_date') or act['start_date_local']
    return {
        'id': str(act.get('id')),
        'type': act['type'],
        'start_date_local': act['start_date_local'],
        'start_epoch': int(datetime.fromisoformat(start_utc.replace('Z', '+00:00')).timestamp()),
        'polyline': lighten_polyline(act['map']['summary_polyline']),
        'distance': act.get('distance', 0) or 0,
    }

def _fetch_strava(token, after=None, before=None, max_pages=FIRST_PAGES, info=None):
    """Activités GPS de Strava, des plus récentes aux plus anciennes (ou celles après `after` / avant `before`).
    None si Strava ne répond pas correctement : on ne veut jamais enregistrer un historique incomplet.
    `info` (dict) reçoit 'more' (le plafond de pages est atteint, il reste sans doute des activités plus anciennes)
    et 'oldest' (date de départ, en secondes, de l'activité la plus ancienne lue, tous sports confondus)."""
    out, page, more = [], 1, False
    while page <= max_pages:
        params = {'per_page': 200, 'page': page}
        if after: params['after'] = int(after)
        if before: params['before'] = int(before)
        try:
            r = requests.get("https://www.strava.com/api/v3/athlete/activities",
                             headers={'Authorization': f'Bearer {token}'}, params=params, timeout=15)
        except Exception:
            return None
        _record_rate_limit(r)
        if r.status_code == 401:
            raise StravaAuthError()
        if r.status_code != 200:
            return None
        data = r.json()
        if not data: break
        out.extend(data)
        if len(data) < 200: break
        if page == max_pages: more = True
        page += 1
    if info is not None:
        info['more'] = more
        info['oldest'] = None
        for a in out:
            try:
                ep = int(datetime.fromisoformat(str(a.get('start_date', '')).replace('Z', '+00:00')).timestamp())
            except (TypeError, ValueError):
                continue
            if info['oldest'] is None or ep < info['oldest']: info['oldest'] = ep
    return [_clean_activity(a) for a in out
            if a.get('type') in GPS_SPORTS and (a.get('map') or {}).get('summary_polyline')]

_ENGINE = None
def _engine():
    global _ENGINE
    if _ENGINE is None:
        # SQLAlchemy ≥ 2.1 choisit le pilote "psycopg" (v3) par défaut ; on force psycopg2 (requirements.txt)
        url = DB_URL
        for prefix in ('postgres://', 'postgresql://'):
            if url.startswith(prefix):
                url = 'postgresql+psycopg2://' + url[len(prefix):]
        _ENGINE = create_engine(url, poolclass=NullPool)
    return _ENGINE

# ---------- Journal anonyme pour le tableau de bord admin ----------
# Aucun identifiant d'utilisateur : seulement un type d'événement et une date.
EVENT_KINDS = ('signup', 'login', 'visit', 'logout', 'delete', 'revoke_inactive')

def log_event(kind, athlete_id=None):
    if not DB_URL: return
    # L'administrateur n'est jamais compté dans les statistiques
    aid = athlete_id if athlete_id is not None else (session.get('athlete_id') if has_request_context() else None)
    if aid is not None and str(aid) in ADMIN_ATHLETE_IDS: return
    try:
        with _engine().begin() as conn:
            conn.execute(text("INSERT INTO app_events (kind) VALUES (:k)"), {"k": kind})
    except Exception as e:
        print(f"Journal ({kind}) : {e}")

def kv_set(key, value):
    if not DB_URL: return
    try:
        with _engine().begin() as conn:
            conn.execute(text("""INSERT INTO app_kv (key, value, updated_at) VALUES (:k, CAST(:v AS jsonb), NOW())
                                 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()"""),
                         {"k": key, "v": json.dumps(value)})
    except Exception as e:
        print(f"app_kv ({key}) : {e}")

_RATE = {'ts': 0}
def _record_rate_limit(resp):
    """Mémorise l'utilisation des quotas Strava (en-têtes X-RateLimit / X-ReadRateLimit), au plus 1 fois/min."""
    h = resp.headers if hasattr(resp, 'headers') else {}
    if not h or 'X-RateLimit-Usage' not in h: return
    def pair(name):
        try: return [int(x) for x in h.get(name, '').split(',')[:2]]
        except ValueError: return None
    data = {'usage': pair('X-RateLimit-Usage'), 'limit': pair('X-RateLimit-Limit'),
            'read_usage': pair('X-ReadRateLimit-Usage'), 'read_limit': pair('X-ReadRateLimit-Limit'),
            'at': datetime.utcnow().isoformat() + 'Z'}
    _RATE.update(data)
    if time.time() - _RATE['ts'] > 60:
        _RATE['ts'] = time.time()
        kv_set('strava_rate_limit', data)

NAME_DAYS = 7   # nom et prénom gardés 7 jours au plus après leur lecture (Strava API Policy §6.2)

def _save_name(athlete_id, info):
    """Nom et prénom Strava, visibles uniquement dans /admin (§5.13 : le développeur seul)."""
    if not (DB_URL and athlete_id and info): return
    try:
        with _engine().begin() as conn:
            conn.execute(text("""UPDATE strava_users SET first_name = :f, last_name = :l, name_at = NOW()
                                 WHERE athlete_id = :a"""),
                         {"f": (info.get('firstname') or '').strip()[:80] or None,
                          "l": (info.get('lastname') or '').strip()[:80] or None, "a": athlete_id})
    except Exception as e:
        print(f"Nom de l'athlète (migration 2026-11-01_noms_admin.sql faite ?) : {e}")

def _refresh_name(token):
    """Relit le nom au plus une fois par jour et par session : il reste à jour et n'a jamais plus de 7 jours."""
    aid = session.get('athlete_id')
    if not (DB_URL and aid) or time.time() - (session.get('name_at') or 0) < 86400: return
    session['name_at'] = time.time()
    try:
        r = requests.get("https://www.strava.com/api/v3/athlete", headers={'Authorization': f'Bearer {token}'}, timeout=8)
        _record_rate_limit(r)
        if r.status_code == 200: _save_name(aid, r.json())
    except Exception as e:
        print(f"Lecture du nom : {e}")

def _touch_visit(old_last_login):
    """Compte une visite unique par utilisateur et par jour."""
    if old_last_login is None or old_last_login.date() < datetime.now().date():
        log_event('visit')

_ACT_TABLE = sa_table('activities', sa_column('activity_id'), sa_column('athlete_id'), sa_column('start_date_local'),
                      sa_column('type'), sa_column('distance'), sa_column('polyline'), sa_column('start_epoch'),
                      sa_column('fetched_at'))

def _db_sync(token, athlete_id):
    """Synchronise la table `activities` puis la renvoie. None si impossible (on passe alors sans base)."""
    with _engine().begin() as conn:
        row = conn.execute(text("""SELECT full_sync_at > NOW() - make_interval(hours => :h) AS fresh
                                   FROM strava_users WHERE athlete_id = :a"""),
                           {"h": DB_CACHE_MAX_AGE_HOURS, "a": athlete_id}).fetchone()
        fresh = bool(row and row.fresh)
        if fresh:
            last = conn.execute(text("SELECT COALESCE(MAX(start_epoch), 0) FROM activities WHERE athlete_id = :a"),
                                {"a": athlete_id}).scalar() or 0
            new = _fetch_strava(token, after=max(0, last - INCREMENTAL_OVERLAP_SECONDS)) if last else _fetch_strava(token)
            new = new or []          # Strava indisponible : on sert le cache, encore valide
        else:
            info = {}
            new = _fetch_strava(token, info=info)
            if new is None:
                return None
            conn.execute(text("DELETE FROM activities WHERE athlete_id = :a"), {"a": athlete_id})
            conn.execute(text("""INSERT INTO strava_users (athlete_id, access_token, full_sync_at)
                                 VALUES (:a, :t, NOW())
                                 ON CONFLICT (athlete_id) DO UPDATE SET full_sync_at = NOW()"""),
                         {"a": athlete_id, "t": token})
            # Plafond de pages atteint : le reste de l'historique sera lu en arrière-plan (/api/historique)
            if _hist_enabled():
                conn.execute(text("UPDATE strava_users SET hist_before = :b WHERE athlete_id = :a"),
                             {"b": info.get('oldest') if info.get('more') else None, "a": athlete_id})
                if info.get('more'): g.hist_more = True   # en-tête X-Unlock-Historique : la page lance la suite
        for i in range(0, len(new), 500):
            chunk = [{**{k: v for k, v in x.items() if k != 'id'}, 'activity_id': x['id'], 'athlete_id': athlete_id}
                     for x in new[i:i + 500]]
            stmt = pg_insert(_ACT_TABLE).values(chunk)
            stmt = stmt.on_conflict_do_update(index_elements=['activity_id'], set_={
                'type': stmt.excluded.type, 'distance': stmt.excluded.distance, 'polyline': stmt.excluded.polyline,
                'start_date_local': stmt.excluded.start_date_local, 'start_epoch': stmt.excluded.start_epoch,
                'athlete_id': stmt.excluded.athlete_id})
            conn.execute(stmt)
        rows = conn.execute(text("""SELECT activity_id, type, start_date_local, polyline, distance
                                    FROM activities WHERE athlete_id = :a ORDER BY start_epoch"""),
                            {"a": athlete_id}).fetchall()
    return [{'id': r.activity_id, 'type': r.type, 'start_date_local': r.start_date_local,
             'polyline': r.polyline, 'distance': r.distance or 0} for r in rows]

def get_strava_activities_cached(_token=None):
    """Activités GPS de l'utilisateur connecté : mémoire (10 min) → base (47 h, + nouveautés) → Strava."""
    _purge_expired_caches()
    key = _raw_key()
    if key in RAW_DATA_CACHE:
        return RAW_DATA_CACHE[key][1]
    token = _valid_token()
    athlete_id = session.get('athlete_id')
    acts = None
    if DB_URL and athlete_id:
        try:
            acts = _db_sync(token, athlete_id)
        except StravaAuthError:
            raise
        except Exception as e:
            print(f"Cache base indisponible, lecture directe Strava : {e}")
    if acts is None:
        acts = _fetch_strava(token) or []
        acts = [{k: v for k, v in a.items() if k != 'start_epoch'} for a in sorted(acts, key=lambda a: a['start_epoch'])]
    # Sports non suivis (le cache en base peut encore en contenir pendant 47 h)
    acts = [a for a in acts if a.get('type') in SPORT_TRANSLATIONS]
    RAW_DATA_CACHE[key] = (time.time(), acts)
    return acts

# ------------------------------------------------------------
# Historique long, lu par morceaux en arrière-plan
# ------------------------------------------------------------
# strava_users.hist_before : NULL = historique complet ; sinon, date (secondes) avant laquelle il reste à lire.
_HIST_COL = {'ok': None}
def _hist_enabled():
    """Vrai si la colonne hist_before existe (migration 2026-11-19_historique.sql lancée). Vérifié une fois."""
    if _HIST_COL['ok'] is None:
        if not DB_URL: _HIST_COL['ok'] = False
        else:
            try:
                with _engine().connect() as conn:
                    _HIST_COL['ok'] = bool(conn.execute(text("""SELECT 1 FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'strava_users' AND column_name = 'hist_before'""")).fetchone())
            except Exception:
                return False
    return _HIST_COL['ok']

def _quota_ok():
    """Assez de marge sur le quota Strava pour lire de l'historique ancien ?
    Lecture des derniers en-têtes connus (mémoire de l'instance, sinon app_kv). Sans information récente : oui."""
    d = _RATE if _RATE.get('usage') else None
    if d is None and DB_URL:
        try:
            with _engine().connect() as conn:
                d = conn.execute(text("SELECT value FROM app_kv WHERE key = 'strava_rate_limit'")).scalar()
        except Exception:
            d = None
    if not d: return True
    try:
        at = datetime.fromisoformat(str(d.get('at', '')).replace('Z', ''))
    except ValueError:
        return True
    age = (datetime.utcnow() - at).total_seconds()
    for u_key, l_key in (('read_usage', 'read_limit'), ('usage', 'limit')):
        u, l = d.get(u_key), d.get(l_key)
        if not (u and l and len(u) == 2 and len(l) == 2 and l[0] and l[1]): continue
        # Quart d'heure : compte seulement si la mesure date de moins de 15 min. Jour : si c'est le même jour (UTC).
        if age < 900 and u[0] > QUOTA_PAUSE_15MIN * l[0]: return False
        if at.date() == datetime.utcnow().date() and u[1] > QUOTA_PAUSE_DAY * l[1]: return False
        return True
    return True

def _hist_label(epoch):
    try:
        d = datetime.utcfromtimestamp(int(epoch))
        return f"{MOIS_FR[d.month - 1]} {d.year}"
    except (TypeError, ValueError, OverflowError):
        return None

def _hist_pending():
    """Date avant laquelle il reste de l'historique à lire pour la personne connectée (None si rien à faire)."""
    aid = session.get('athlete_id')
    if not (aid and 'access_token' in session and _hist_enabled()): return None
    try:
        with _engine().connect() as conn:
            return conn.execute(text("SELECT hist_before FROM strava_users WHERE athlete_id = :a"), {"a": aid}).scalar()
    except Exception:
        return None

@app.route('/api/historique', methods=['POST'])
def api_historique():
    """Lit un morceau de l'historique ancien (3 pages de 200 au plus) et l'ajoute au cache en base.
    Réponse : done (tout est lu), paused (quota Strava à ménager : on reprendra plus tard), jusqu_a (mois atteint)."""
    if 'access_token' not in session: return jsonify({"error": "Non connecté"}), 401
    if not _csrf_ok(request.headers.get('X-CSRF')): abort(400)
    return jsonify(_hist_chunk())

def _hist_chunk():
    """Un morceau d'historique ancien pour la personne de la session (route /api/historique, signature automatique)."""
    aid = session.get('athlete_id')
    before = _hist_pending()
    if not before:
        return {"done": True}
    if not _quota_ok():
        return {"done": False, "paused": True, "jusqu_a": _hist_label(before)}
    cap_max = _history_cap()
    if not cap_max:   # base presque pleine : on garde seulement les sorties récentes
        return {"done": False, "paused": True, "jusqu_a": _hist_label(before)}
    token = _valid_token()
    info = {}
    acts = _fetch_strava(token, before=before, max_pages=HISTORY_PAGES_PER_CALL, info=info)
    if acts is None:
        return {"done": False, "paused": True, "jusqu_a": _hist_label(before)}
    capped = False
    with _engine().begin() as conn:
        # Cache encore valide (47 h) : sinon, la prochaine synchro complète repartira du récent
        fresh = conn.execute(text("""SELECT full_sync_at > NOW() - make_interval(hours => :h) FROM strava_users
                                     WHERE athlete_id = :a"""), {"h": DB_CACHE_MAX_AGE_HOURS, "a": aid}).scalar()
        if not fresh:
            return {"done": False, "paused": True, "jusqu_a": _hist_label(before)}
        have = conn.execute(text("SELECT COUNT(*) FROM activities WHERE athlete_id = :a"), {"a": aid}).scalar() or 0
        room = max(0, cap_max - have)
        if len(acts) > room:
            acts.sort(key=lambda x: x['start_epoch'], reverse=True)
            acts, capped = acts[:room], True
        for i in range(0, len(acts), 500):
            chunk = [{**{k: v for k, v in x.items() if k != 'id'}, 'activity_id': x['id'], 'athlete_id': aid}
                     for x in acts[i:i + 500]]
            stmt = pg_insert(_ACT_TABLE).values(chunk).on_conflict_do_nothing(index_elements=['activity_id'])
            conn.execute(stmt)
        nxt = None if (capped or not info.get('more') or not info.get('oldest')) else min(info['oldest'], before - 1)
        # Comparer puis écrire : si un autre onglet a déjà avancé, on ne recule pas
        conn.execute(text("UPDATE strava_users SET hist_before = :n WHERE athlete_id = :a AND hist_before = :b"),
                     {"n": nxt, "a": aid, "b": before})
    if acts:
        session['hist_v'] = int(time.time() * 1000) % 10**9
        API_RESULT_CACHE.pop(_user_key(), None)
    return {"done": nxt is None, "paused": False, "added": len(acts), "capped": capped,
                    "jusqu_a": _hist_label(info.get('oldest') or before)}

@app.errorhandler(StravaAuthError)
def strava_auth_error(e):
    session.clear()
    if request.path.startswith('/api/'):
        return jsonify({"error": "Session Strava expirée"}), 401
    return redirect(url_for('login_page', error='expired'))

# ============================================================
# 8. ROUTES STANDARD
# ============================================================
def _require_login():
    return 'access_token' not in session

def _deauthorize(token):
    """Révoque l'accès d'Unlock au compte Strava (libère une place sur le quota d'athlètes).
    NB : Strava remplace /oauth/deauthorize par /oauth/revoke le 1er juin 2027."""
    if not token: return False
    try:
        r = requests.post("https://www.strava.com/oauth/deauthorize",
                          headers={'Authorization': f'Bearer {token}'}, timeout=5)
        return r.status_code == 200
    except Exception as e:
        print(f"Erreur lors de la révocation Strava : {e}")
        return False

def _deauthorize_stored(access_token, refresh_token):
    """Révocation depuis le cron : le jeton d'accès enregistré a expiré (6 h),
    on en redemande un avec le refresh token avant de révoquer."""
    if refresh_token:
        try:
            r = requests.post("https://www.strava.com/oauth/token", data={
                'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET,
                'grant_type': 'refresh_token', 'refresh_token': refresh_token}, timeout=10)
            if r.status_code == 200:
                return _deauthorize(r.json().get('access_token'))
            return False   # accès déjà retiré par l'utilisateur côté Strava : place déjà libérée
        except Exception as e:
            print(f"Renouvellement avant révocation : {e}")
    return _deauthorize(access_token)

_ACTIVE_CACHE = {'ts': 0, 'n': None}
def active_users_count():
    """Nombre d'utilisateurs connectés au moins une fois sur les 31 derniers jours (mis en cache 10 min)."""
    if not DB_URL: return None
    if time.time() - _ACTIVE_CACHE['ts'] < 600:
        return _ACTIVE_CACHE['n']
    try:
        with _engine().begin() as conn:
            n = conn.execute(text("SELECT COUNT(*) FROM strava_users WHERE last_login_date > NOW() - make_interval(days => :d)"),
                             {"d": ACTIVE_WINDOW_DAYS}).scalar()
        _ACTIVE_CACHE.update(ts=time.time(), n=int(n or 0))
    except Exception as e:
        print(f"Compteur d'utilisateurs actifs : {e}")
        _ACTIVE_CACHE.update(ts=time.time(), n=None)
    return _ACTIVE_CACHE['n']

# Tables contenant des données d'un utilisateur (ordre : dépendances d'abord)
USER_TABLES = (('usage_events', 'athlete_id'), ('usage_premieres', 'athlete_id'), ('usage_jours', 'athlete_id'),
               ('usage_sessions', 'athlete_id'), ('usage_profils', 'athlete_id'),
               ('devine_parties', 'athlete_id'), ('city_scores', 'athlete_id'), ('activities', 'athlete_id'), ('api_cache', 'athlete_id'),
               ('signature_sorties', 'athlete_id'), ('signature_file', 'athlete_id'),
               ('profiles', 'id'), ('strava_users', 'athlete_id'))

def _delete_user_rows(athlete_id, raison='suppression'):
    """Supprime l'utilisateur de chaque table, chaque suppression dans sa propre transaction.
    Renvoie False si une table existante n'a pas pu être vidée.
    Avant : l'historique d'usage est détaché du compte (_usage_close), puis tout ce qui porte encore l'identifiant est effacé."""
    _usage_close(athlete_id, raison)
    ok = True
    for table, col in USER_TABLES:
        try:
            with _engine().begin() as conn:
                conn.execute(text(f"DELETE FROM {table} WHERE {col} = :id"), {"id": athlete_id})
        except Exception as e:
            if 'does not exist' not in str(e):
                print(f"Suppression {table} : {e}")
                ok = False
    return ok

def _purge_user(token, athlete_id, raison='suppression'):
    """Efface toutes les données d'un utilisateur (caches + base). Strava API Policy §2.5 / §7.4."""
    for key in (str(athlete_id) if athlete_id else None, token):
        if key:
            for k in [k for k in list(RAW_DATA_CACHE) if k == key or k.startswith(key + ':')]:
                RAW_DATA_CACHE.pop(k, None)
            API_RESULT_CACHE.pop(key, None)
    if not DB_URL or not (athlete_id or token):
        return True
    try:
        if not athlete_id and token:
            with _engine().begin() as conn:
                row = conn.execute(text("SELECT athlete_id FROM strava_users WHERE access_token = :t"), {"t": token}).fetchone()
            athlete_id = row[0] if row else None
        return _delete_user_rows(athlete_id, raison) if athlete_id else True
    except Exception as e:
        print(f"Erreur purge utilisateur : {e}")
        return False

@app.route('/')
def index():
    if _require_login(): return redirect(url_for('login_page'))
    return render_template('index.html', active='map')

@app.route('/login')
def login_page():
    if 'access_token' in session: return redirect('/')
    n = active_users_count()
    return render_template('login.html', error=request.args.get('error'), bye=request.args.get('bye'),
                           active_users=n if n is not None and n >= MIN_ACTIVE_DISPLAY else None,
                           active_days=ACTIVE_WINDOW_DAYS)

@app.route('/auth')
def auth():
    # Accord explicite des CGU et de la politique de confidentialité avant toute connexion
    if request.args.get('cgu') != '1':
        return redirect(url_for('login_page', error='cgu'))
    session['cgu'] = CGU_VERSION
    state = secrets.token_urlsafe(16)
    session['oauth_state'] = state
    params = {
        'client_id': CLIENT_ID, 'response_type': 'code', 'redirect_uri': REDIRECT_URI,
        'approval_prompt': 'auto', 'scope': 'activity:read_all', 'state': state,
    }
    return redirect("https://www.strava.com/oauth/authorize?" + urlencode(params))

@app.route('/conditions/accepter', methods=['POST'])
def accepter_cgu():
    """Accord des CGU par un utilisateur déjà connecté (inscrit avant la case à cocher, ou CGU modifiées)."""
    if 'access_token' not in session: return redirect(url_for('login_page'))
    if not _csrf_ok(request.form.get('csrf')) or request.form.get('cgu') != '1':
        abort(400)
    session['cgu'] = CGU_VERSION
    _save_cgu(session.get('athlete_id'))
    return redirect(_safe_next(request.form.get('next')))

@app.route('/logout', methods=['GET', 'POST'])
def logout():
    # Se déconnecter révoque l'accès Strava : on efface donc aussi les données (Policy §7.4).
    # Seulement par le bouton du menu (formulaire avec jeton) : un lien posé sur un autre site ne déconnecte plus.
    if request.method != 'POST':
        return redirect('/' if 'access_token' in session else url_for('login_page'))
    if 'access_token' in session and not _csrf_ok(request.form.get('csrf')):
        abort(400)
    token = session.get('access_token')
    _deauthorize(token)
    if token: log_event('logout')
    _purge_user(token, session.get('athlete_id'), 'deconnexion')
    session.clear()
    return redirect(url_for('login_page', bye=1))

@app.route('/delete-account', methods=['POST'])
def delete_account():
    if not _csrf_ok(request.form.get('csrf')):
        abort(400)
    token = session.get('access_token')
    _deauthorize(token)
    log_event('delete')
    ok = _purge_user(token, session.get('athlete_id'), 'suppression')
    session.clear()
    # Confirmation écrite de la suppression (Policy §2.5)
    return render_template('deleted.html', ok=ok, deleted_at=datetime.now().strftime('%d/%m/%Y à %H:%M'))

@app.route('/callback')
def callback():
    # Retour d'une demande d'écriture pour la signature Strava (personne déjà connectée)
    sig_pending = session.pop('sig_pending', None) if 'access_token' in session else None
    if request.args.get('error'):
        if sig_pending is not None: return redirect('/?signature=refus')
        return redirect(url_for('login_page', error='denied'))
    # Le state est obligatoire : sans lui, un lien piégé pourrait connecter quelqu'un au compte d'un autre
    expected_state = session.pop('oauth_state', None)
    got_state = request.args.get('state') or ''
    if not expected_state or not secrets.compare_digest(got_state.encode(), expected_state.encode()):
        return redirect(url_for('login_page', error='state'))
    granted = request.args.get('scope', '')
    if granted and 'activity:read' not in granted:
        return redirect(url_for('login_page', error='scope'))

    code = request.args.get('code')
    try:
        res = requests.post(
            "https://www.strava.com/oauth/token",
            data={
                'client_id': CLIENT_ID,
                'client_secret': CLIENT_SECRET,
                'code': code,
                'grant_type': 'authorization_code'
            },
            timeout=10
        )
    except Exception:
        return redirect(url_for('login_page', error='network'))
    if res.status_code == 200:
        data = res.json()
        if sig_pending is not None:
            return _sig_callback(data, granted, sig_pending)
        token = data.get('access_token')
        athlete_info = data.get('athlete', {})
        athlete_id = athlete_info.get('id')
        # Le nom n'est conservé que si le classement est actif (minimisation des données).
        athlete_name = f"{athlete_info.get('firstname', '')} {athlete_info.get('lastname', '')}".strip() if ENABLE_LEADERBOARD else ''

        session.permanent = True          # reste connecté 30 jours, même après fermeture du navigateur
        session['access_token'] = token
        session['athlete_id'] = athlete_id
        session['refresh_token'] = data.get('refresh_token')
        session['expires_at'] = data.get('expires_at', 0)

        if athlete_id and token and DB_URL:
            try:
                engine = _engine()
                with engine.connect() as conn:
                    prev = conn.execute(text("SELECT last_login_date FROM strava_users WHERE athlete_id = :a"),
                                        {"a": athlete_id}).fetchone()
                    # Le nom n'est écrit que si le classement est actif (la colonne peut avoir été supprimée)
                    name_col = ", athlete_name" if ENABLE_LEADERBOARD else ""
                    name_val = ", :ath_name" if ENABLE_LEADERBOARD else ""
                    name_upd = ", athlete_name = EXCLUDED.athlete_name" if ENABLE_LEADERBOARD else ""
                    query = text(f"""
                        INSERT INTO strava_users (athlete_id, access_token, login_count, first_login_date, last_login_date{name_col})
                        VALUES (:ath_id, :token, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP{name_val})
                        ON CONFLICT (athlete_id) DO UPDATE SET
                            access_token = EXCLUDED.access_token,
                            login_count = strava_users.login_count + 1,
                            last_login_date = CURRENT_TIMESTAMP{name_upd};
                    """)
                    conn.execute(query, {"ath_id": athlete_id, "token": token, "ath_name": athlete_name})
                    conn.commit()
                log_event('login' if prev else 'signup')
                _touch_visit(prev[0] if prev else None)
                if not prev: _usage_signup(athlete_id)
            except Exception as e:
                print(f"Erreur d'enregistrement utilisateur: {e}")
            _save_name(athlete_id, athlete_info)
            session['suivi_off'] = _usage_refus(athlete_id)
            if session.get('cgu') == CGU_VERSION: _save_cgu(athlete_id)
            session['name_at'] = time.time()
            # La signature a son propre jeton (voir _sig_token) : une connexion ici ou sur un autre appareil ne la coupe pas
            session.pop('sig', None)
            try:
                with _engine().begin() as conn:
                    conn.execute(text("UPDATE strava_users SET refresh_token = :r WHERE athlete_id = :a"),
                                 {"r": data.get('refresh_token'), "a": athlete_id})
            except Exception as e:
                print(f"Enregistrement du refresh token (colonne manquante ?) : {e}")

        return redirect('/')
    return redirect(url_for('login_page', error='token'))

@app.route('/stats')
def stats_page():
    if _require_login(): return redirect(url_for('login_page'))
    return render_template('stats.html', active='stats')

@app.route('/story')
def story_page():
    if _require_login(): return redirect(url_for('login_page'))
    return render_template('story.html', active='story')

@app.route('/lieux')
def lieux_page():
    if _require_login(): return redirect(url_for('login_page'))
    return render_template('lieux.html', active='lieux', categories=lieux.CATEGORIES)

@app.route('/timelapse')
def timelapse_page():
    if _require_login(): return redirect(url_for('login_page'))
    return render_template('timelapse.html', active='timelapse')

# ---------- Pages légales ----------
@app.route('/soutenir/go')
def support_go():
    """Bouton « Faire un don » : compte le clic (anonyme) puis redirige vers Ko-fi.
    Le paiement se fait entièrement sur Ko-fi : Unlock ne voit aucune donnée de paiement."""
    if not KOFI_URL: return redirect('/')
    log_event('kofi_click')
    return redirect(KOFI_URL)

@app.route('/cgu')
def cgu_page():
    return render_template('legal/cgu.html', legal='cgu')

@app.route('/confidentialite')
def privacy_page():
    return render_template('legal/confidentialite.html', legal='privacy')

@app.route('/mentions-legales')
def mentions_page():
    return render_template('legal/mentions.html', legal='mentions')

# ---------- PWA ----------
@app.route('/manifest.webmanifest')
def manifest():
    resp = send_from_directory(STATIC_DIR, 'manifest.webmanifest', mimetype='application/manifest+json')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp

@app.route('/sw.js')
def service_worker():
    resp = send_from_directory(STATIC_DIR, 'sw.js', mimetype='application/javascript')
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp

@app.route('/offline')
def offline_page():
    return render_template('offline.html')

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(STATIC_DIR, 'icons'), 'favicon-32.png', mimetype='image/png')

# ============================================================
# 9. API HISTORIQUE
# ============================================================
@app.route('/api/stats_history')
def get_stats_history():
    token = session.get('access_token')
    if not token: return jsonify({"error": "Login required"}), 401

    grid_meters = _grid_size()
    sel_year = request.args.get('year', 'all')
    sel_sport = request.args.get('sport_type', 'all')

    activities = get_strava_activities_cached()
    cache_key = f"stats_{grid_meters}_{sel_year}_{sel_sport}_{_data_version(activities)}"
    cache = _result_cache(_user_key())
    if cache_key in cache: return jsonify(cache[cache_key])
    activities = list(activities)
    grid_size_deg = grid_meters / 111320
    activities.sort(key=lambda x: x['start_date_local'])

    monthly_data = {}
    global_seen = set()
    habit_times = []          # (date/heure locale, distance) des sorties filtrées
    available_years = set()
    available_sports = set()
    total_blocks = 0

    for act in activities:
        dt = datetime.strptime(act['start_date_local'], "%Y-%m-%dT%H:%M:%SZ")
        y_str = str(dt.year)
        m_key = dt.strftime("%Y-%m")
        sport = act['type']

        available_years.add(y_str)
        available_sports.add(sport)

        if sel_year != 'all' and y_str != sel_year: continue
        if sel_sport != 'all' and sport != sel_sport: continue

        if m_key not in monthly_data: monthly_data[m_key] = {'new': 0, 'routine': 0}
        habit_times.append((dt, act.get('distance', 0) or 0))

        pts = polyline.decode(act['polyline'])
        blocks = get_cells_from_polyline(pts, grid_size_deg)

        for b in blocks:
            if b not in global_seen:
                global_seen.add(b)
                monthly_data[m_key]['new'] += 1
                total_blocks += 1
            else:
                monthly_data[m_key]['routine'] += 1

    labels = sorted(monthly_data.keys())
    conquest, explore, routine = [], [], []
    running = 0

    for m in labels:
        running += monthly_data[m]['new']
        conquest.append(running)
        explore.append(monthly_data[m]['new'])
        routine.append(monthly_data[m]['routine'])

    result = {
        "labels": labels, "conquest": conquest, "exploration": explore, "routine": routine,
        "total_blocks": total_blocks,
        "available_years": sorted(list(available_years), reverse=True),
        "available_sports": sorted(list(available_sports)),
        "habits": compute_habits(habit_times, sel_year),
    }

    cache[cache_key] = result
    return jsonify(result)

# Créneaux horaires (heure locale de départ de la sortie)
HABIT_SLOTS = [
    ('Avant 8 h', 5, 8), ('8 h – 12 h', 8, 12), ('12 h – 14 h', 12, 14),
    ('14 h – 18 h', 14, 18), ('18 h – 21 h', 18, 21), ('Après 21 h', 21, 29),
]
WEEKDAYS_FR = ['Lundi', 'Mardi', 'Mercredi', 'Jeudi', 'Vendredi', 'Samedi', 'Dimanche']

def compute_habits(times, sel_year):
    """Habitudes de l'utilisateur (ses propres sorties) : créneau, jour, sorties par semaine."""
    if not times:
        return None
    slots = [0] * len(HABIT_SLOTS)
    days = [0] * 7
    for dt, _ in times:
        h = dt.hour if dt.hour >= 5 else dt.hour + 24          # 0 h – 5 h compte comme « après 21 h »
        for i, (_, a, b) in enumerate(HABIT_SLOTS):
            if a <= h < b:
                slots[i] += 1; break
        days[dt.weekday()] += 1
    # Moyennes calculées sur des SEMAINES COMPLÈTES (lundi → dimanche) : la semaine en cours,
    # pas encore finie, ferait baisser artificiellement la moyenne.
    today = datetime.now()
    this_monday = datetime(today.year, today.month, today.day) - timedelta(days=today.weekday())
    first = min(dt for dt, _ in times)
    if sel_year != 'all':
        y = int(sel_year)
        start = datetime(y, 1, 1)
        end = min(this_monday, datetime(y + 1, 1, 1))
    else:
        start = datetime(first.year, first.month, first.day) - timedelta(days=first.weekday())
        end = this_monday
    done = [(dt, d) for dt, d in times if start <= dt < end]
    weeks = (end - start).days / 7
    if weeks < 1 or not done:            # moins d'une semaine complète : on garde tout, sur 1 semaine
        done, weeks = list(times), 1.0
    is_current = sel_year == 'all' or int(sel_year) == today.year
    recent = [dt for dt, _ in times if this_monday - timedelta(days=28) <= dt < this_monday]
    total_km = sum(d for _, d in done) / 1000
    return {
        "count": len(times),
        "slots": [{"label": l, "count": c} for (l, _, _), c in zip(HABIT_SLOTS, slots)],
        "weekdays": [{"label": l, "count": c} for l, c in zip(WEEKDAYS_FR, days)],
        "per_week": round(len(done) / weeks, 2),
        "per_week_recent": round(len(recent) / 4, 2) if is_current else None,
        "km_per_week": round(total_km / weeks, 1),
        "full_weeks": int(round(weeks)),
    }

# ============================================================
# DÉPARTEMENTS (mode « Communes » de la carte)
# ============================================================
DEPARTEMENTS = {
    '01': 'Ain', '02': 'Aisne', '03': 'Allier', '04': 'Alpes-de-Haute-Provence', '05': 'Hautes-Alpes', '06': 'Alpes-Maritimes',
    '07': 'Ardèche', '08': 'Ardennes', '09': 'Ariège', '10': 'Aube', '11': 'Aude', '12': 'Aveyron', '13': 'Bouches-du-Rhône',
    '14': 'Calvados', '15': 'Cantal', '16': 'Charente', '17': 'Charente-Maritime', '18': 'Cher', '19': 'Corrèze',
    '2A': 'Corse-du-Sud', '2B': 'Haute-Corse', '21': "Côte-d'Or", '22': "Côtes-d'Armor", '23': 'Creuse', '24': 'Dordogne',
    '25': 'Doubs', '26': 'Drôme', '27': 'Eure', '28': 'Eure-et-Loir', '29': 'Finistère', '30': 'Gard', '31': 'Haute-Garonne',
    '32': 'Gers', '33': 'Gironde', '34': 'Hérault', '35': 'Ille-et-Vilaine', '36': 'Indre', '37': 'Indre-et-Loire', '38': 'Isère',
    '39': 'Jura', '40': 'Landes', '41': 'Loir-et-Cher', '42': 'Loire', '43': 'Haute-Loire', '44': 'Loire-Atlantique', '45': 'Loiret',
    '46': 'Lot', '47': 'Lot-et-Garonne', '48': 'Lozère', '49': 'Maine-et-Loire', '50': 'Manche', '51': 'Marne', '52': 'Haute-Marne',
    '53': 'Mayenne', '54': 'Meurthe-et-Moselle', '55': 'Meuse', '56': 'Morbihan', '57': 'Moselle', '58': 'Nièvre', '59': 'Nord',
    '60': 'Oise', '61': 'Orne', '62': 'Pas-de-Calais', '63': 'Puy-de-Dôme', '64': 'Pyrénées-Atlantiques', '65': 'Hautes-Pyrénées',
    '66': 'Pyrénées-Orientales', '67': 'Bas-Rhin', '68': 'Haut-Rhin', '69': 'Rhône', '70': 'Haute-Saône', '71': 'Saône-et-Loire',
    '72': 'Sarthe', '73': 'Savoie', '74': 'Haute-Savoie', '75': 'Paris', '76': 'Seine-Maritime', '77': 'Seine-et-Marne',
    '78': 'Yvelines', '79': 'Deux-Sèvres', '80': 'Somme', '81': 'Tarn', '82': 'Tarn-et-Garonne', '83': 'Var', '84': 'Vaucluse',
    '85': 'Vendée', '86': 'Vienne', '87': 'Haute-Vienne', '88': 'Vosges', '89': 'Yonne', '90': 'Territoire de Belfort',
    '91': 'Essonne', '92': 'Hauts-de-Seine', '93': 'Seine-Saint-Denis', '94': 'Val-de-Marne', '95': "Val-d'Oise",
    '971': 'Guadeloupe', '972': 'Martinique', '973': 'Guyane', '974': 'La Réunion', '976': 'Mayotte',
}
# Belgique : provinces et Région de Bruxelles-Capitale (codes d'après acces.zone_of, à partir du code INS)
PROVINCES = {
    'BEVAN': 'Anvers', 'BEVLI': 'Limbourg', 'BEVOV': 'Flandre-Orientale', 'BEVWV': 'Flandre-Occidentale',
    'BEVBR': 'Brabant flamand', 'BEWBR': 'Brabant wallon', 'BEWHT': 'Hainaut', 'BEWLG': 'Liège',
    'BEWLX': 'Luxembourg', 'BEWNA': 'Namur', 'BEBRU': 'Bruxelles-Capitale',
}
ZONES = {**DEPARTEMENTS, **PROVINCES}   # départements et provinces : nom d'après le code
PAYS = {'FR': 'France', 'BE': 'Belgique'}
COMMUNE_RE = r'(?:[0-9AB]{5}|BE\d{5})'   # code INSEE, ou « BE » + code INS belge
pays_of = acces.pays_of

def zones_of_pays(pays):
    """Zones affichées dans la vue Pays (départements de métropole, ou provinces)."""
    return [c for c in PROVINCES] if pays == 'BE' else [c for c in DEPARTEMENTS if not c.startswith('97')]

def zone_kind(code):
    """« département », « province » ou « région » (Bruxelles-Capitale)."""
    return 'région' if code == 'BEBRU' else 'province' if pays_of(code) == 'BE' else 'département'

DEP_MIN_COMMUNES = 5          # minimum de communes visitées pour être classé au % (évite « Paris = 100 % »)
_DEP_TOTALS = {}              # nombre de communes par département (donnée publique, gardée en mémoire)
_DEP_GEO = {}                 # contours simplifiés par département (donnée publique)

def dep_of(code):
    """Département (France) ou province (Belgique) d'une commune."""
    return acces.zone_of(code)

_DEP_TOTALS_AT = [0.0]
def dep_totals():
    if _DEP_TOTALS and time.time() - _DEP_TOTALS_AT[0] > 900:
        _DEP_TOTALS.clear()
    if not _DEP_TOTALS and DB_URL:
        _DEP_TOTALS_AT[0] = time.time()
        try:
            with _engine().connect() as conn:
                rows = conn.execute(text("""
                    SELECT CASE WHEN code_insee LIKE 'BE%' THEN left(code_insee, 4) WHEN code_insee LIKE '97%' THEN left(code_insee, 3)
                                ELSE left(code_insee, 2) END AS p, count(DISTINCT code_insee) AS n
                    FROM communes WHERE code_insee IS NOT NULL GROUP BY 1"""))
                for r in rows:   # Belgique : préfixes de 1 ou 2 chiffres regroupés en provinces
                    z = acces.zone_of(r.p + '000') if r.p.startswith('BE') else r.p
                    if z: _DEP_TOTALS[z] = _DEP_TOTALS.get(z, 0) + int(r.n)
        except Exception as e:
            print(f"Erreur comptage départements: {e}")
    return _DEP_TOTALS

def departements_summary(cities):
    """Vos départements : communes visitées / total. Classement : meilleur % parmi ceux où au moins
    DEP_MIN_COMMUNES communes sont visitées, puis les autres par nombre de communes visitées."""
    totals = dep_totals()
    by_dep = defaultdict(list)
    for c in cities:
        if c.get('dep'): by_dep[c['dep']].append(c)
    out = []
    for dep, cs in by_dep.items():
        total = max(totals.get(dep, 0), len(cs))
        out.append({"code": dep, "name": ZONES.get(dep, dep), "pays": pays_of(dep), "kind": zone_kind(dep), "visited": len(cs), "total": total,
                    "percent": round(len(cs) / total * 100, 1),
                    "at100": sum(1 for c in cs if c['stats']['percent'] >= 100),
                    "over50": sum(1 for c in cs if c['stats']['percent'] >= 50)})
    out.sort(key=lambda d: (d['visited'] >= DEP_MIN_COMMUNES, d['percent'] if d['visited'] >= DEP_MIN_COMMUNES else d['visited'], d['visited']), reverse=True)
    return out

def _rings_latlon(geojson):
    """GeoJSON (lon, lat) -> liste de polygones [[anneau extérieur, trous...], ...] en (lat, lon) pour Leaflet."""
    g = json.loads(geojson) if isinstance(geojson, str) else geojson
    polys = g['coordinates'] if g['type'] == 'MultiPolygon' else [g['coordinates']] if g['type'] == 'Polygon' else []
    return [[[[round(y, 5), round(x, 5)] for x, y in ring] for ring in poly] for poly in polys]

def _outline_safe(geojson):
    if not geojson: return []
    try:
        clean = _clean_outline(geojson)
        return _rings_latlon(clean) if clean else _rings_latlon(geojson)
    except Exception as e:
        print(f"Nettoyage du contour impossible : {e}")
        return _rings_latlon(geojson)

def _clean_outline(geojson, eps=0.0003, simp=0.0004):
    """Contour du département sans les « fentes » entre communes.
    L'union des communes laisse de minuscules trous là où deux contours ne se touchent pas parfaitement :
    dessinés, ils faisaient des petits traits gris à l'intérieur du département. On referme ces fentes
    (dilatation puis érosion de 30 m), puis on ne garde que les vrais trous (> 0,8 km², enclaves) et les vraies îles."""
    g = shp_shape(json.loads(geojson) if isinstance(geojson, str) else geojson)
    g = g.buffer(eps, join_style=2).buffer(-eps, join_style=2)
    parts = list(g.geoms) if g.geom_type == 'MultiPolygon' else [g] if g.geom_type == 'Polygon' else []
    keep = []
    for p in parts:
        if p.is_empty or p.area < 1e-5: continue
        holes = [r for r in p.interiors if Polygon(r).area >= 1e-4]
        keep.append(Polygon(p.exterior, holes).simplify(simp, preserve_topology=True))
    return shapely.geometry.mapping(shapely.geometry.MultiPolygon(keep)) if keep else None

# ------------------------------------------------------------
# Vue France : contours simplifiés des départements de métropole (donnée publique)
# ------------------------------------------------------------
# Calcul long la première fois (union des communes de chaque département) : fait par petits paquets,
# à chaque appel, puis gardé dans app_kv (clé geo_dep:<code>). Une fois tout calculé, réponse mise en cache par le CDN.
_FRANCE_GEO = {}
FRANCE_GEO_BUDGET_S = 3.5   # reste sous la limite de temps de Vercel, même avec un gros département en cours
def _france_codes():
    return zones_of_pays('FR')

@app.route('/api/france/geo')
def france_geo():
    """Contours des départements de métropole, ou des provinces belges avec ?pays=BE."""
    pays = 'BE' if request.args.get('pays') == 'BE' else 'FR'
    codes = zones_of_pays(pays)
    if any(not _FRANCE_GEO.get(c) for c in codes) and DB_URL:
        try:
            with _engine().connect() as conn:
                for r in conn.execute(text("SELECT key, value FROM app_kv WHERE key LIKE 'geo_dep:%'")):
                    if r.value: _FRANCE_GEO[r.key.split(':', 1)[1]] = r.value
        except Exception as e:
            print(f"Contours France (lecture) : {e}")
        t0 = time.time()
        for code in [c for c in codes if not _FRANCE_GEO.get(c)]:
            if time.time() - t0 > FRANCE_GEO_BUDGET_S: break
            try:
                with _engine().connect() as conn:
                    g = conn.execute(text("""
                        SELECT ST_AsGeoJSON(ST_SimplifyPreserveTopology(ST_Union(ST_SimplifyPreserveTopology(geometry, 0.001)), 0.003), 4) AS g
                        FROM communes WHERE code_insee LIKE ANY(:p)"""), {"p": acces.zone_prefixes(code)}).scalar()
                if not g:
                    _FRANCE_GEO[code] = []   # aucune commune en base pour cette zone (pas encore importée) : on n'attend pas
                    continue
                clean = _clean_outline(g, eps=0.002, simp=0.004)
                rings = _rings_latlon(clean or g)
                _FRANCE_GEO[code] = rings
                kv_set('geo_dep:' + code, rings)
            except Exception as e:
                print(f"Contours France ({code}) : {e}")
                break
    done = all(c in _FRANCE_GEO for c in codes)
    deps = [{"code": c, "name": ZONES[c], "shape": _FRANCE_GEO[c]} for c in codes if _FRANCE_GEO.get(c)]
    resp = make_response(jsonify({"departements": deps, "complete": done}))
    # Cache long seulement si toutes les zones ont un contour (pas avant l'import des communes belges)
    full = done and len(deps) == len(codes)
    resp.headers['Cache-Control'] = ('public, max-age=86400, s-maxage=604800, stale-while-revalidate=86400' if full
                                     else 'no-store')
    return resp

@app.route('/api/departement/<dep>/geo')
def departement_geo(dep):
    """Contours simplifiés de toutes les communes d'un département. Donnée publique (geo.api.gouv.fr) :
    aucune donnée Strava, donc mise en cache longue durée par le CDN de Vercel."""
    dep = dep.upper()
    if dep not in ZONES: return jsonify({"error": "Département inconnu"}), 404
    if dep not in _DEP_GEO:
        if not DB_URL: return jsonify({"error": "Base indisponible"}), 503
        try:
            with _engine().connect() as conn:
                rows = conn.execute(text("""
                    SELECT code_insee, nom_commune, ST_AsGeoJSON(ST_SimplifyPreserveTopology(geometry, 0.0004), 5) AS g
                    FROM communes WHERE code_insee LIKE ANY(:p)"""), {"p": acces.zone_prefixes(dep)}).fetchall()
                outline = conn.execute(text("""
                    SELECT ST_AsGeoJSON(ST_SimplifyPreserveTopology(ST_Union(geometry), 0.0008), 5) AS g
                    FROM communes WHERE code_insee LIKE ANY(:p)"""), {"p": acces.zone_prefixes(dep)}).scalar()
        except Exception as e:
            print(f"Erreur contours département {dep}: {e}")
            return jsonify({"error": "Contours indisponibles"}), 500
        geo = {"code": dep, "name": ZONES[dep],
               "communes": [{"code": r.code_insee, "name": r.nom_commune, "shape": _rings_latlon(r.g)} for r in rows if r.g],
               "outline": _outline_safe(outline)}
        if not geo["communes"]:   # zone pas encore importée (Belgique) : ni gardée en mémoire ni mise en cache
            resp = make_response(jsonify(geo)); resp.headers['Cache-Control'] = 'no-store'
            return resp
        _DEP_GEO[dep] = geo
    resp = make_response(jsonify(_DEP_GEO[dep]))
    resp.headers['Cache-Control'] = 'public, max-age=86400, s-maxage=604800, stale-while-revalidate=86400'
    return resp

_INACC_CACHE = {}

@app.route('/api/commune/<code>/inaccessibles')
def commune_inaccessibles(code):
    """Blocs d'une commune sans aucun chemin à moins de 20 m (centres des blocs). Donnée publique
    calculée depuis OpenStreetMap, sans donnée Strava : mise en cache longue par le CDN."""
    grid = request.args.get('grid', type=int)
    profil = request.args.get('profil', 'tous')
    if grid not in ALLOWED_GRID_SIZES or profil not in ('pied', 'velo', 'tous') or not re.fullmatch(COMMUNE_RE, code or ''):
        return jsonify({"error": "Paramètres invalides"}), 400
    key = (code, grid, profil)
    if key not in _INACC_CACHE:
        dlat = grid / 111320
        cells = []
        if acces.inaccessibles(dep_of(code), grid) and DB_URL:
            try:
                with _engine().connect() as conn:
                    g = conn.execute(text("SELECT ST_AsGeoJSON(geometry) FROM communes WHERE code_insee = :c LIMIT 1"),
                                     {"c": code}).scalar()
                if g:
                    geom = shp_transform(lambda x, y, z=None: (y, x), shp_shape(json.loads(g))).buffer(0)
                    keys = acces.filtre_inaccessibles(acces.keys_of_cells(commune_cells(geom, dlat), dlat),
                                                      dep_of(code), grid, profil)
                    cells = [[a, b] for a, b in acces.cells_of_keys(keys, dlat)]
            except Exception as e:
                print(f"Erreur blocs inaccessibles {code}: {e}")
                return jsonify({"error": "Indisponible"}), 500
        if len(_INACC_CACHE) > 2000: _INACC_CACHE.clear()
        _INACC_CACHE[key] = {"code": code, "grid": grid, "profil": profil, "cells": cells,
                             "source": "© contributeurs OpenStreetMap"}
    resp = make_response(jsonify(_INACC_CACHE[key]))
    resp.headers['Cache-Control'] = 'public, max-age=86400, s-maxage=604800, stale-while-revalidate=86400'
    return resp

# ============================================================
# 10. API ACTIVITÉS / CARTE / COMMUNES
# ============================================================
@app.route('/api/activities')
def get_activities_route():
    token = session.get('access_token')
    if not token: return jsonify({"error": "Login required"}), 401

    athlete_id = session.get('athlete_id')

    if DB_URL:
        try:
            engine = _engine()
            with engine.connect() as conn:
                res = conn.execute(
                    text("""
                        WITH prev AS (SELECT athlete_id, last_login_date AS old FROM strava_users
                                      WHERE athlete_id = :aid OR access_token = :token LIMIT 1)
                        UPDATE strava_users u SET last_login_date = CURRENT_TIMESTAMP
                        FROM prev WHERE u.athlete_id = prev.athlete_id
                        RETURNING u.athlete_id, prev.old
                    """), {"token": token, "aid": athlete_id or -1}
                ).fetchone()
                if res and not athlete_id: athlete_id = res[0]
                conn.commit()
            if res: _touch_visit(res[1])
        except Exception as e:
            print(f"Erreur màj silencieuse: {e}")

    _refresh_name(token)
    sel_year = request.args.get('year', 'all')
    sel_sport = request.args.get('sport_type', 'all')
    return jsonify(_activities_data(sel_year, sel_sport, _grid_size()))

@app.route('/api/communes')
def get_communes_route():
    """Tableau « Mes communes » (Stats) : mêmes calculs que la carte, sans les contours."""
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    data = _activities_data(request.args.get('year', 'all'), request.args.get('sport_type', 'all'), _grid_size())
    rows = [{"name": c["name"], "code": c.get("code"), "dep": c.get("dep"), **c["stats"]} for c in data.get("top_municipalities", [])]
    return jsonify({"communes": rows, "departements": data.get("departements", []), "db": bool(DB_URL)})

_COMMUNE_GEOM = {}   # code INSEE -> géométrie (lat, lon). Donnée publique, gardée en mémoire

def _commune_geom(code):
    if code not in _COMMUNE_GEOM:
        with _engine().connect() as conn:
            row = conn.execute(text("SELECT nom_commune, ST_AsGeoJSON(geometry) AS g FROM communes WHERE code_insee = :c LIMIT 1"),
                               {"c": code}).fetchone()
        if not row or not row.g: return None, None
        if len(_COMMUNE_GEOM) > 500: _COMMUNE_GEOM.clear()
        _COMMUNE_GEOM[code] = (row.nom_commune, shp_transform(lambda x, y, z=None: (y, x), shp_shape(json.loads(row.g))).buffer(0))
    return _COMMUNE_GEOM[code]

@app.route('/api/commune_history')
def commune_history():
    """% exploré d'UNE commune, mois après mois (graphique de la page Stats). Même calcul que la carte :
    blocs de la commune traversés / blocs accessibles, avec les mêmes filtres."""
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    code = request.args.get('code', '')
    if not re.fullmatch(COMMUNE_RE, code): return jsonify({"error": "Commune invalide"}), 400
    if not DB_URL: return jsonify({"error": "Base indisponible"}), 503
    grid_meters = _grid_size()
    sel_year, sel_sport = request.args.get('year', 'all'), request.args.get('sport_type', 'all')
    activities = get_strava_activities_cached()
    cache_key = f"ch_{code}_{grid_meters}_{sel_year}_{sel_sport}_{_data_version(activities)}"
    cache = _result_cache(_user_key())
    if cache_key in cache: return jsonify(cache[cache_key])
    try:
        name, geom = _commune_geom(code)
    except Exception as e:
        print(f"Erreur contour commune {code}: {e}")
        return jsonify({"error": "Indisponible"}), 500
    if geom is None: return jsonify({"error": "Commune inconnue"}), 404

    dlat = grid_meters / 111320
    acts = [a for a in activities
            if (sel_year == 'all' or a['start_date_local'][:4] == sel_year) and (sel_sport == 'all' or a['type'] == sel_sport)]
    # Profil d'accès identique à la carte : celui de toutes les sorties affichées
    profils = {acces.profil_of(a['type']) for a in acts}
    profil = profils.pop() if len(profils) == 1 else 'tous'
    all_cells = commune_cells(geom, dlat)
    hors = set(acces.filtre_inaccessibles(acces.keys_of_cells(all_cells, dlat), dep_of(code), grid_meters, profil).tolist()) if all_cells else set()
    a0, b0, a1, b1 = geom.bounds
    m = 2 * dlat   # marge : un bloc touché peut déborder un peu de l'emprise
    par_mois = defaultdict(set)
    for a in sorted(acts, key=lambda a: a['start_date_local']):
        pts = polyline.decode(a['polyline'])
        if len(pts) < 2: continue
        arr = np.asarray(pts)
        if arr[:, 0].max() < a0 - m or arr[:, 0].min() > a1 + m or arr[:, 1].max() < b0 - m * 2 or arr[:, 1].min() > b1 + m * 2:
            continue
        dedans = get_cells_from_polyline(pts, dlat) & all_cells
        if dedans: par_mois[a['start_date_local'][:7]] |= dedans
    if not par_mois:
        res = {"code": code, "name": name, "labels": [], "percent": [], "blocks": [], "new": [], "total_blocks": 0}
        cache[cache_key] = res
        return jsonify(res)

    # Mois continus, de la 1re visite jusqu'à aujourd'hui (ou fin de l'année choisie)
    now = datetime.now()
    fin = f"{now:%Y-%m}" if sel_year == 'all' or int(sel_year) >= now.year else f"{sel_year}-12"
    mois, k = [], min(par_mois)
    while k <= fin:
        mois.append(k)
        y, mo = int(k[:4]), int(k[5:]) + 1
        k = f"{y + (mo > 12)}-{(mo - 1) % 12 + 1:02d}"
    vus, n_hors_vus = set(), 0
    pct, blocs, nouveaux, totaux = [], [], [], []
    for k in mois:
        neufs = par_mois.get(k, set()) - vus
        if neufs:
            cles = acces.keys_of_cells(neufs, dlat).tolist()
            n_hors_vus += sum(1 for c in cles if c in hors)
            vus |= neufs
        total = max(len(vus), len(all_cells) - (len(hors) - n_hors_vus))
        pct.append(round(min(100.0, len(vus) / max(1, total) * 100), 2))
        blocs.append(len(vus)); nouveaux.append(len(neufs)); totaux.append(total)
    res = {"code": code, "name": name, "labels": mois, "percent": pct, "blocks": blocs, "new": nouveaux,
           "totals": totaux, "total_blocks": totaux[-1]}
    cache[cache_key] = res
    return jsonify(res)

def _lieux_base():
    """Sorties décodées de l'utilisateur et départements où il a des communes explorées (cache 10 min)."""
    activities = get_strava_activities_cached()
    cache = _result_cache(_user_key())
    key = f"lieux_{_data_version(activities)}"
    if key not in cache:
        deps = [d['code'] for d in _activities_data('all', 'all', 250).get('departements', [])]
        traces = []
        for a in sorted(activities, key=lambda a: a['start_date_local']):
            pts = polyline.decode(a['polyline'])
            if pts: traces.append((a['start_date_local'][:10], pts))
        cache[key] = {"deps": deps, "traces": traces, "pris": {}}
    return cache[key]

def _lieux_pris(base, dep):
    """{indice du lieu: date de 1re visite} pour un département (calculé une fois, puis gardé 10 min)."""
    if dep not in base['pris']:
        base['pris'][dep] = lieux.collecter(base['traces'], [dep]).get(dep, {}) if lieux.departement(dep) else {}
    return base['pris'][dep]

@app.route('/api/lieux')
def api_lieux():
    """Lieux d'un département (n'importe lequel en France), avec ceux que l'utilisateur a débloqués.
    Toutes ses sorties comptent (sans filtre d'année ni de sport : c'est une collection).
    ?commune=<code INSEE> : centre la vue sur cette commune (son département est chargé)."""
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    base = _lieux_base()
    resume = []
    for dep in base['deps']:
        d = lieux.departement(dep)
        if d: resume.append({"code": dep, "name": ZONES.get(dep, dep), "pays": pays_of(dep), "kind": zone_kind(dep),
                             "total": len(d['lieux']), "collected": len(_lieux_pris(base, dep))})
    resume.sort(key=lambda r: (r['collected'], r['total']), reverse=True)

    com = lieux.commune(request.args.get('commune', ''))
    dep = com[2] if com else request.args.get('dep')
    absent = None
    if dep not in ZONES or not lieux.departement(dep):
        if dep in ZONES: absent = {"code": dep, "name": ZONES[dep], "kind": zone_kind(dep)}   # pas encore calculé
        dep, com = (resume[0]['code'] if resume else None), None
    out = {"departements": resume,
           "sans_donnees": [{"code": c, "name": ZONES.get(c, c), "kind": zone_kind(c)} for c in base['deps'] if not lieux.departement(c)],
           "categories": {k: {"label": v[0], "short": v[1], "icon": k} for k, v in lieux.CATEGORIES.items()},
           "ordre": list(lieux.CATEGORIES),    # ordre d'affichage (les clés d'un objet JSON sont triées)
           "rayon_m": lieux.RAYON_M, "source": "© contributeurs OpenStreetMap (ODbL)", "dep": None, "commune": None}
    out["absent"] = absent
    # Tous les départements déjà calculés, pour le menu (y compris ceux sans sortie)
    dispo = lieux.disponibles()
    out["tous"] = [{"code": c, "name": ZONES[c], "pays": pays_of(c), "kind": zone_kind(c), "total": dispo[c]} for c in ZONES if c in dispo]
    vus = set(base['deps']) | ({dep} if dep else set())
    # Compteur par pays (France, Belgique) : lieux du pays, et ceux débloqués
    out["pays"] = {p: {"name": n, "total": sum(v for c, v in dispo.items() if pays_of(c) == p),
                       "collected": sum(len(_lieux_pris(base, x)) for x in vus if pays_of(x) == p)} for p, n in PAYS.items()}
    out["france"] = out["pays"]["FR"]
    if dep:
        d, pris = lieux.departement(dep), _lieux_pris(base, dep)
        out["dep"] = {"code": dep, "name": ZONES.get(dep, dep), "pays": pays_of(dep), "kind": zone_kind(dep), "communes": d['communes'],
                      "lieux": [[r[0], r[1], r[2], r[4], r[5], r[6], r[7], r[8], pris.get(i)] for i, r in enumerate(d['lieux'])]}
        if com: out["commune"] = {"code": com[0], "name": com[1], "bbox": com[3]}
    return jsonify(out)

@app.route('/api/lieux/communes')
def api_lieux_communes():
    """Recherche de commune sur toute la France (donnée publique OpenStreetMap, sans donnée Strava)."""
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    res = [{"code": c, "name": n, "dep": d, "dep_name": ZONES.get(d, d), "pays": pays_of(c), "lieux": nb}
           for c, n, d, _, nb, _n in lieux.chercher(request.args.get('q', ''))]
    return jsonify({"communes": res})

@app.route('/api/commune/<code>/contour')
def commune_contour(code):
    """Contour simplifié d'une commune (donnée publique) : mis en cache longue durée par le CDN."""
    if not re.fullmatch(COMMUNE_RE, code or ''): return jsonify({"error": "Paramètres invalides"}), 400
    if not DB_URL: return jsonify({"code": code, "shape": []})
    try:
        with _engine().connect() as conn:
            g = conn.execute(text("""SELECT ST_AsGeoJSON(ST_SimplifyPreserveTopology(geometry, 0.0002), 5)
                                     FROM communes WHERE code_insee = :c LIMIT 1"""), {"c": code}).scalar()
    except Exception as e:
        print(f"Contour {code}: {e}")
        return jsonify({"error": "Indisponible"}), 500
    resp = make_response(jsonify({"code": code, "shape": _rings_latlon(g) if g else []}))
    resp.headers['Cache-Control'] = 'public, max-age=86400, s-maxage=604800, stale-while-revalidate=86400'
    return resp

def _activities_data(sel_year, sel_sport, grid_meters):
    activities = get_strava_activities_cached()
    cache_key = f"act_{grid_meters}_{sel_year}_{sel_sport}_{_data_version(activities)}"
    cache = _result_cache(_user_key())
    if cache_key in cache: return cache[cache_key]
    grid_size_deg = grid_meters / 111320

    data = {
        "coords": [], "grid_cells": [], "grid_size_used": grid_size_deg,
        "available_years": set(), "available_sports": {}, "top_municipalities": [], "departements": [],
        "stats": { "total_distance": 0, "activity_count": 0, "cells_conquered": 0 }
    }

    # Dictionnaire plutôt que liste
    # pour garder un index parfait avec grid_store_db
    activity_cache = {} 
    grid_store = {}
    grid_store_db = defaultdict(set)
    filtered_cell_acts = defaultdict(set)   # blocs des activités filtrées -> activités
    filtered_sports = set()
    seg_lat, seg_lon, seg_len, seg_act = [], [], [], []   # milieux des segments des traces filtrées
    
    current_year, current_week, _ = datetime.now().isocalendar()
    current_period = f"{current_year}-W{current_week:02d}"

    for idx, act in enumerate(activities):
        dt = datetime.strptime(act['start_date_local'], "%Y-%m-%dT%H:%M:%SZ")
        y_str = str(dt.year)
        sport = act['type']

        data["available_years"].add(y_str)
        if sport not in data["available_sports"]:
            data["available_sports"][sport] = SPORT_TRANSLATIONS.get(sport, sport)

        pts = polyline.decode(act['polyline'])
        if len(pts) < 2: continue

        blocks = get_cells_from_polyline(pts, grid_size_deg)
        act_ym = dt.strftime("%Y-%m")

        activity_cache[idx] = {
            "act": act, "dt": dt, "year": y_str, "sport": sport,
            "pts": pts, "blocks": blocks,
            "period": f"{dt.isocalendar().year}-W{dt.isocalendar().week:02d}"
        }

        # CARTE : uniquement selon les filtres
        if (sel_year == 'all' or sel_year == y_str) and (sel_sport == 'all' or sel_sport == sport):
            data["coords"].append(pts)
            for b in blocks:
                if b not in grid_store:
                    grid_store[b] = {'cnt': 0, 'first': act_ym, 'last': act_ym}
                
                grid_store[b]['cnt'] += 1
                if act_ym < grid_store[b]['first']: grid_store[b]['first'] = act_ym
                if act_ym > grid_store[b]['last']: grid_store[b]['last'] = act_ym
            
            filtered_sports.add(sport)
            data["stats"]["total_distance"] += act['distance'] / 1000
            data["stats"]["activity_count"] += 1
            for b in blocks:
                filtered_cell_acts[b].add(idx)
            arr = np.asarray(pts, dtype=float)
            mid = (arr[1:] + arr[:-1]) / 2
            d_lat = (arr[1:, 0] - arr[:-1, 0]) * M_PER_DEG
            d_lon = (arr[1:, 1] - arr[:-1, 1]) * M_PER_DEG * np.cos(np.radians(mid[:, 0]))
            seg_lat.append(mid[:, 0]); seg_lon.append(mid[:, 1])
            seg_len.append(np.hypot(d_lat, d_lon)); seg_act.append(np.full(len(mid), idx))
            
        # BASE DE DONNEES : on enregistre tous les blocks
        for b in blocks:
            grid_store_db[b].add(idx)

    data["grid_cells"] = [[k[0], k[1], v['cnt'], v['first'], v['last']] for k, v in grid_store.items()]
    profils = {acces.profil_of(sp) for sp in filtered_sports}
    data["acces_profil"] = profils.pop() if len(profils) == 1 else 'tous'
    data["stats"]["cells_conquered"] = len(grid_store)
    data["available_years"] = sorted(list(data["available_years"]), reverse=True)
    data["available_sports"] = dict(sorted(data["available_sports"].items(), key=lambda x: x[1]))

    # ========================================================
    # CALCUL DES VILLES
    # ========================================================
    if filtered_cell_acts and DB_URL:
        # v60 : communes précalculées (admin) -> toutes les communes, sans plafond, en une requête spatiale
        final_cities_list, precomputed, scores_to_save = None, False, []
        if _communes_ready(grid_meters):
            if seg_lat:
                _segs = (np.concatenate(seg_lat), np.concatenate(seg_lon), np.concatenate(seg_len))
            else:
                _segs = None
            final_cities_list = _cities_precomputed(filtered_cell_acts, grid_meters, grid_size_deg, data["acces_profil"],
                                                    _segs, lambda i: activity_cache[i]['dt'].strftime('%Y-%m-%d'))
            precomputed = final_cities_list is not None
        if final_cities_list is None:
            # Ancienne méthode (précalcul pas encore fait) : communes trouvées par points de recherche, 1000 au plus
            identified_cities = {}
            visited = set(filtered_cell_acts.keys())
            # Points de recherche : un VRAI bloc visité par case de ~1 km (le plus fréquenté), pas un point arrondi
            # (un point arrondi pouvait tomber à côté d'une petite commune traversée sur son bord).
            bucket = {}
            for cell, acts_in in filtered_cell_acts.items():
                k = (round(cell[0], 2), round(cell[1], 2))
                w = len(acts_in)
                if k not in bucket or w > bucket[k][1]: bucket[k] = (cell, w)
            weight = defaultdict(int)
            for cell, acts_in in filtered_cell_acts.items(): weight[(round(cell[0], 2), round(cell[1], 2))] += len(acts_in)
            probe_list = [bucket[k][0] for k in sorted(bucket, key=weight.get, reverse=True)]
            batch_size = 500
            swap = lambda x, y, z=None: (y, x)   # GeoJSON (lon, lat) -> (lat, lon), comme les blocs

            def _identify(probes):
                """Communes contenant ces points (par paquets de 500). Renvoie le nombre de communes ajoutées."""
                added = 0
                with _engine().connect() as conn:
                    for i in range(0, len(probes), batch_size):
                        if len(identified_cities) >= MAX_COMMUNES: break
                        batch = probes[i:i + batch_size]
                        wkt_multipoint = "MULTIPOINT(" + ", ".join(f"{lon} {lat}" for lat, lon in batch) + ")"
                        rows = conn.execute(text("""
                            SELECT DISTINCT nom_commune, code_insee, ST_AsGeoJSON(geometry) AS outline
                            FROM communes
                            WHERE ST_Intersects(geometry, ST_GeomFromText(:wkt, 4326))
                        """), {"wkt": wkt_multipoint})
                        for row in rows:
                            # Clé = code INSEE : des dizaines de communes portent le même nom en France
                            key = row.code_insee or row.nom_commune
                            if key in identified_cities: continue
                            try:
                                geom = shp_transform(swap, shp_shape(json.loads(row.outline))).buffer(0)
                                if geom.is_empty: continue
                                # Contour affiché : la plus grande partie de la commune
                                parts = list(geom.geoms) if geom.geom_type == 'MultiPolygon' else [geom]
                                main = max(parts, key=lambda g: g.area)
                                identified_cities[key] = {
                                    "name": row.nom_commune, "code": row.code_insee, "dep": dep_of(row.code_insee),
                                    "geom": geom,
                                    # Contour simplifié (~20 m) : 33 Ko par commune en pleine précision, 4 Ko ainsi
                                    "outline": [[round(y, 5), round(x, 5)] for y, x in main.simplify(0.0002, preserve_topology=True).exterior.coords],
                                    "cells": commune_cells(geom, grid_size_deg),
                                }
                                added += 1
                            except Exception as e:
                                print(f"Erreur traitement commune {row.nom_commune}: {e}")
                return added

            try:
                _identify(probe_list)
                # Passages suivants : blocs visités rattachés à aucune commune trouvée (petite commune traversée sur son bord,
                # ou commune dont aucun point de recherche n'est tombé dedans). Au plus 3 passages ; les blocs hors de France
                # (mer, étranger) ne trouvent pas de commune et arrêtent la boucle.
                for _ in range(3):
                    if len(identified_cities) >= MAX_COMMUNES: break
                    covered = set()
                    for c in identified_cities.values(): covered |= (c['cells'] & visited)
                    rest = visited - covered
                    if not rest: break
                    thin = {}
                    for cell in rest: thin.setdefault((round(cell[0] / 0.002), round(cell[1] / 0.002)), cell)
                    if not _identify(sorted(thin.values(), key=lambda c: len(filtered_cell_acts[c]), reverse=True)): break
            except Exception as e:
                print(f"Erreur Batch DB: {e}")

            profil = data["acces_profil"]   # à pied si toutes les sorties affichées le sont, vélo idem, sinon les deux
            if seg_lat:
                S_lat, S_lon = np.concatenate(seg_lat), np.concatenate(seg_lon)
                S_len, S_act = np.concatenate(seg_len), np.concatenate(seg_act)
            final_cities_list = []
            scores_to_save = []   # classement désactivé (non conforme Strava) : rien n'est enregistré
            for city_key, city in identified_cities.items():
                city_name = city['name']
                try:
                    all_cells = city['cells']
                    seen = all_cells & visited
                    if not seen: continue
                    acts = set()
                    for c in seen: acts |= filtered_cell_acts[c]
                    # Blocs sans aucun chemin à moins de 20 m : non comptés, sauf s'ils ont été visités
                    hors = acces.filtre_inaccessibles(acces.keys_of_cells(all_cells, grid_size_deg),
                                                      city['dep'], grid_meters, profil)
                    if len(hors):
                        hors = np.setdiff1d(hors, acces.keys_of_cells(seen, grid_size_deg))
                    total = max(len(seen), len(all_cells) - len(hors))
                    pct = round(min(100.0, len(seen) / max(1, total) * 100), 2)
                    # Distance parcourue DANS la commune : segments dont le milieu est à l'intérieur
                    km = 0.0
                    if seg_lat:
                        g = city['geom']; a0, b0, a1, b1 = g.bounds
                        box = (S_lat >= a0) & (S_lat <= a1) & (S_lon >= b0) & (S_lon <= b1)
                        if box.any():
                            inside = shapely.contains_xy(g, S_lat[box], S_lon[box])
                            km = float(S_len[box][inside].sum()) / 1000
                    days = sorted(activity_cache[i]['dt'].strftime('%Y-%m-%d') for i in acts)
                    final_cities_list.append({
                        "name": city_name, "code": city['code'], "dep": city['dep'],
                        "outline": city['outline'],
                        "stats": {"blocks": len(seen), "total_blocks": total, "inaccessible": int(len(hors)), "percent": pct, "activities": len(acts),
                                  "km": round(km, 1), "first": days[0] if days else None, "last": days[-1] if days else None},
                    })
                except Exception as e:
                    print(f"Erreur calcul stats ville {city_name}: {e}")

        # Homonymes (ex. plusieurs « Saint-Martin ») : on précise le département dans le nom affiché
        seen_names = defaultdict(int)
        for c in final_cities_list: seen_names[c['name']] += 1
        for c in final_cities_list:
            if seen_names[c['name']] > 1 and c['dep']:
                c['name'] = f"{c['name']} ({ZONES.get(c['dep'], c['dep']) if pays_of(c['dep']) == 'BE' else c['dep']})"
        data["top_municipalities"] = sorted(final_cities_list, key=lambda x: x['stats']['blocks'], reverse=True)
        if precomputed: _outlines_for(data["top_municipalities"][:OUTLINES_SENT])
        # Réponse légère (limite de 4,5 Mo de Vercel) : contours envoyés pour les 150 premières communes seulement,
        # les autres sont chargés à la demande (/api/commune/<code>/contour) quand on les choisit
        for c in data["top_municipalities"][OUTLINES_SENT:]: c["outline"] = None
        data["departements"] = departements_summary(final_cities_list)
        # Vue France : total de communes (donnée publique) et nombre de départements, pour « 87/34 935 » et « 6/101 »
        # Vue Pays : la même chose pour la Belgique (provinces). « pays » liste les pays où l'athlète a des communes.
        totals = dep_totals()
        data["pays"] = {}
        for p, nom in PAYS.items():
            mine = [c for c in final_cities_list if pays_of(c.get('code')) == p and c.get('code')]
            data["pays"][p] = {"name": nom, "communes": sum(v for z, v in totals.items() if pays_of(z) == p),
                               "zones": len(zones_of_pays(p)) if p == 'BE' else len(DEPARTEMENTS),
                               "visited": len(mine), "at100": sum(1 for c in mine if c['stats']['percent'] >= 100)}
        data["france"] = {"communes": data["pays"]["FR"]["communes"], "departements": len(DEPARTEMENTS),
                          "at100": data["pays"]["FR"]["at100"]}

        if scores_to_save and ENABLE_LEADERBOARD:
            try:
                engine = _engine()
                with engine.connect() as conn:
                    upsert_query = text("""
                        INSERT INTO city_scores (
                            athlete_id, city_name, grid_size, sport, period, blocks_count, percent, activities_count, last_updated
                        ) VALUES (
                            :ath_id, :c_name, :g_size, :sport, :period, :b_count, :pct, :act_count, CURRENT_TIMESTAMP
                        ) ON CONFLICT (athlete_id, city_name, grid_size, sport, period) DO UPDATE SET
                            blocks_count = EXCLUDED.blocks_count,
                            percent = EXCLUDED.percent,
                            activities_count = EXCLUDED.activities_count,
                            last_updated = CURRENT_TIMESTAMP;
                    """)
                    conn.execute(upsert_query, scores_to_save)
                    conn.commit()
            except Exception as e:
                print(f"Erreur sauvegarde scores: {e}")

    cache[cache_key] = data
    return data

# ============================================================
# 11. KEEP ALIVE
# ============================================================
@app.route('/api/keep-alive')
def keep_alive():
    if not DB_URL: return jsonify({"error": "Database URL non configurée"}), 500
    try:
        engine = _engine()
        with engine.connect() as conn: conn.execute(text("SELECT 1"))
        return jsonify({"status": "Supabase is awake!"}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ============================================================
# 12. NETTOYAGE UTILISATEURS
# ============================================================
@app.route('/api/cleanup-users')
def cleanup_users():
    cron_secret = (os.getenv('CRON_SECRET') or '').strip()
    auth_header = request.headers.get('Authorization') or ''
    if not cron_secret or not secrets.compare_digest(auth_header.encode(), f"Bearer {cron_secret}".encode()):
        return jsonify({"error": "Non autorisé"}), 401
    if not DB_URL: return jsonify({"error": "Database URL non configurée"}), 500

    try:
        revoked_count = 0
        with _engine().begin() as conn:
            inactive_users = conn.execute(text("""
                SELECT athlete_id, access_token, refresh_token FROM strava_users
                WHERE last_login_date < NOW() - make_interval(days => :d)
            """), {"d": INACTIVE_DAYS}).fetchall()
        for row in inactive_users:
            _deauthorize_stored(row.access_token, row.refresh_token)
            _delete_user_rows(row.athlete_id, 'inactivite')
            log_event('revoke_inactive', row.athlete_id)
            revoked_count += 1

        # Cache d'activités expiré (> 47 h) : effacé (Strava API Policy §6.2 / §6.3)
        expired = 0
        with _engine().begin() as conn:
            expired = conn.execute(text("""
                DELETE FROM activities a WHERE NOT EXISTS (
                    SELECT 1 FROM strava_users u WHERE u.athlete_id = a.athlete_id
                    AND u.full_sync_at > NOW() - make_interval(hours => :h))
            """), {"h": DB_CACHE_MAX_AGE_HOURS}).rowcount
        try:   # Noms lus il y a plus de 7 jours : effacés (relus à la prochaine visite)
            with _engine().begin() as conn:
                conn.execute(text("""UPDATE strava_users SET first_name = NULL, last_name = NULL, name_at = NULL
                                     WHERE name_at < NOW() - make_interval(days => :d)"""), {"d": NAME_DAYS})
        except Exception as e:
            print(f"Purge des noms : {e}")
        try:
            with _engine().begin() as conn:
                conn.execute(text("DELETE FROM api_cache WHERE created_at < NOW() - make_interval(hours => :h)"),
                             {"h": DB_CACHE_MAX_AGE_HOURS})
        except Exception:
            pass

        _STORAGE['at'] = 0          # mesure fraîche : la purge applique le palier du jour
        _usage_purge()
        _daily_snapshot()
        stock = _storage_measure()
        _storage_history_add(stock)
        result = {"status": "Nettoyage terminé", "comptes_supprimes": revoked_count, "activites_expirees": expired,
                  "stockage_pct": stock and stock['pct']}
        kv_set('last_cron', {**result, 'at': datetime.utcnow().isoformat() + 'Z'})
        return jsonify(result), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ============================================================
# 13. PAGE LEADERBOARD
# ============================================================
@app.route('/leaderboard')
def leaderboard_page():
    if not ENABLE_LEADERBOARD: abort(404)
    if 'access_token' not in session: return redirect(url_for('login_page'))
    return render_template('leaderboard.html', active='leaderboard')

# ============================================================
# 14. LEADERBOARD GLOBAL
# ============================================================
@app.route('/api/global_stats_leaderboard')
def get_global_stats_leaderboard():
    if not ENABLE_LEADERBOARD: return jsonify({"error": "Fonctionnalité désactivée"}), 404
    token = session.get('access_token')
    if not token: return jsonify({"error": "Login required"}), 401

    grid_size = _grid_size()
    sport_filter = request.args.get('sport', 'all')
    period_filter = request.args.get('period', 'all')
    period_display = None

    if period_filter == 'current_week':
        period_filter = get_current_iso_period()
        period_display = get_current_week_display()

    if not DB_URL: return jsonify({"error": "Base de données non configurée"}), 500

    try:
        engine = _engine()
        with engine.connect() as conn:
            query = text("""
                SELECT city_name, COUNT(DISTINCT athlete_id) AS users_count, SUM(blocks_count) AS total_blocks, SUM(activities_count) AS total_acts
                FROM city_scores
                WHERE grid_size = :grid_size AND sport = :sport AND period = :period
                GROUP BY city_name
                ORDER BY users_count DESC, total_blocks DESC, city_name ASC
            """)
            res = conn.execute(query, {"grid_size": grid_size, "sport": sport_filter, "period": period_filter}).fetchall()

            cities_data = [{
                "name": row.city_name,
                "users": int(row.users_count) if row.users_count else 0,
                "blocks": int(row.total_blocks) if row.total_blocks else 0,
                "activities": int(row.total_acts) if row.total_acts else 0
            } for row in res]

            sports_res = conn.execute(text("SELECT DISTINCT sport FROM city_scores WHERE sport != 'all' ORDER BY sport")).fetchall()
            available_sports = [r.sport for r in sports_res]

            return jsonify({"cities": cities_data, "available_sports": available_sports, "period_display": period_display}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ============================================================
# 15. LEADERBOARD D'UNE VILLE
# ============================================================
@app.route('/api/city_leaderboard')
def get_city_leaderboard():
    if not ENABLE_LEADERBOARD: return jsonify({"error": "Fonctionnalité désactivée"}), 404
    token = session.get('access_token')
    if not token: return jsonify({"error": "Login required"}), 401

    city = request.args.get('city')
    grid_size = _grid_size()
    sport_filter = request.args.get('sport', 'all')
    period_filter = request.args.get('period', 'all')
    period_display = None

    if period_filter == 'current_week':
        period_filter = get_current_iso_period()
        period_display = get_current_week_display()

    if not city: return jsonify({"error": "Nom de la ville manquant"}), 400
    if not DB_URL: return jsonify({"error": "Base de données non configurée"}), 500

    try:
        engine = _engine()
        with engine.connect() as conn:
            stats_res = conn.execute(text("""
                SELECT COUNT(DISTINCT athlete_id) AS total_users, SUM(activities_count) AS total_activities
                FROM city_scores
                WHERE city_name = :city AND grid_size = :grid_size AND sport = :sport AND period = :period
            """), {"city": city, "grid_size": grid_size, "sport": sport_filter, "period": period_filter}).fetchone()

            total_users = stats_res.total_users if stats_res and stats_res.total_users else 0
            total_activities = int(stats_res.total_activities) if stats_res and stats_res.total_activities else 0

            board_res = conn.execute(text("""
                SELECT u.athlete_name, c.percent, c.blocks_count, c.activities_count
                FROM city_scores c
                JOIN strava_users u ON c.athlete_id = u.athlete_id
                WHERE c.city_name = :city AND c.grid_size = :grid_size AND c.sport = :sport AND c.period = :period
                ORDER BY c.percent DESC, c.blocks_count DESC, u.athlete_name ASC
            """), {"city": city, "grid_size": grid_size, "sport": sport_filter, "period": period_filter}).fetchall()

            leaderboard = [{
                "name": row.athlete_name if row.athlete_name else "Explorateur Anonyme",
                "percent": row.percent,
                "blocks": row.blocks_count,
                "activities": row.activities_count
            } for row in board_res]

            return jsonify({
                "city": city, "grid_size": grid_size,
                "global_stats": {"total_explorers": int(total_users), "total_activities": total_activities},
                "period_display": period_display, "leaderboard": leaderboard
            }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ============================================================
# 16. LANCEMENT
# ============================================================
# ============================================================
# 17. TABLEAU DE BORD ADMIN
# ============================================================
def _unique_users(conn, series):
    """Utilisateurs uniques depuis le lancement = comptes présents avant le début du suivi (figé une fois)
    + nouvelles inscriptions jour par jour. Limite connue : quelqu'un qui supprime ses données puis revient
    est compté deux fois (on n'en garde aucune trace, c'est voulu)."""
    base = series("SELECT value FROM app_kv WHERE key = 'unique_baseline'")
    if base:
        baseline = int(base[0]["value"].get("count", 0)); base_day = base[0]["value"].get("day")
    else:
        first = series("SELECT MIN(created_at) AS t FROM app_events")
        t0 = first[0]["t"] if first and first[0]["t"] else None
        n = series("SELECT COUNT(*) AS n FROM strava_users WHERE first_login_date < COALESCE(:t, NOW())", t=t0)
        baseline = int(n[0]["n"]) if n else 0
        base_day = (t0 or datetime.utcnow()).strftime('%Y-%m-%d')
        kv_set('unique_baseline', {"count": baseline, "day": base_day})
    per_day = {}
    for r in series("SELECT day, new_users FROM app_daily_stats WHERE new_users IS NOT NULL"):
        per_day[str(r["day"])] = int(r["new_users"])
    ev = series("SELECT created_at::date AS day, COUNT(*) AS n FROM app_events WHERE kind = 'signup' GROUP BY 1")
    # Pour chaque jour : la plus grande des deux valeurs. Le relevé peut être en retard (jour en cours),
    # le journal peut être incomplet (jour à cheval sur la purge des 400 jours).
    for r in ev: per_day[str(r["day"])] = max(per_day.get(str(r["day"]), 0), int(r["n"]))
    today = datetime.utcnow().date()
    days = sorted(per_day)
    start = min([datetime.strptime(base_day, '%Y-%m-%d').date()] + [datetime.strptime(d, '%Y-%m-%d').date() for d in days])
    out, total, d = [], baseline, start
    while d <= today:
        k = d.strftime('%Y-%m-%d'); new = per_day.get(k, 0); total += new
        out.append({"day": k, "new": new, "total": total}); d += timedelta(days=1)
    last7 = sum(r["new"] for r in out[-7:]); prev7 = sum(r["new"] for r in out[-14:-7])
    return {"total": total, "baseline": baseline, "since": start.strftime('%Y-%m-%d'), "new_7": last7, "new_prev_7": prev7, "series": out}

def _daily_snapshot():
    """Relevé quotidien anonyme (comptes connectés, actifs 7 j / 31 j) + purge du journal > 400 jours."""
    try:
        with _engine().begin() as conn:
            conn.execute(text("""
                INSERT INTO app_daily_stats (day, connected, active_7, active_31)
                SELECT CURRENT_DATE, COUNT(*),
                       COUNT(*) FILTER (WHERE last_login_date > NOW() - INTERVAL '7 days' AND NOT (athlete_id = ANY(CAST(:adm AS bigint[])))),
                       COUNT(*) FILTER (WHERE last_login_date > NOW() - INTERVAL '31 days' AND NOT (athlete_id = ANY(CAST(:adm AS bigint[]))))
                FROM strava_users
                ON CONFLICT (day) DO UPDATE SET connected = EXCLUDED.connected,
                    active_7 = EXCLUDED.active_7, active_31 = EXCLUDED.active_31"""), {"adm": _admin_ids()})
            conn.execute(text("DELETE FROM app_events WHERE created_at < NOW() - INTERVAL '400 days'"))
    except Exception as e:
        print(f"Relevé quotidien : {e}")
    # Nouveaux utilisateurs par jour, recopiés dans app_daily_stats (conservé sans limite) : le total
    # « depuis le lancement » reste juste même après la purge du journal (400 jours). Un nombre par jour, rien d'autre.
    try:
        with _engine().begin() as conn:
            conn.execute(text("""
                INSERT INTO app_daily_stats (day, new_users)
                SELECT created_at::date, COUNT(*) FROM app_events WHERE kind = 'signup' GROUP BY 1
                ON CONFLICT (day) DO UPDATE SET new_users = GREATEST(COALESCE(app_daily_stats.new_users, 0), EXCLUDED.new_users)"""))
            # GREATEST : un jour ne peut que gagner des inscriptions ; après la purge du journal,
            # un recalcul partiel ne doit jamais écraser la valeur complète déjà relevée.
    except Exception as e:
        print(f"Relevé des nouveaux utilisateurs (migration 2026-10-30_utilisateurs_uniques.sql lancée ?) : {e}")

# ------------------------------------------------------------
# Stockage de la base (Supabase) : suivi et paliers de rotation
# ------------------------------------------------------------
DB_LIMIT_MB = float(os.getenv('SUPABASE_DB_LIMIT_MB', '500') or 500)   # offre gratuite Supabase : 500 Mo
STORAGE_LEVELS = (70, 80, 90)   # alerte, puis rotation renforcée, puis pause de l'historique ancien
_STORAGE = {'at': 0, 'level': 0, 'pct': 0.0}

def _storage_measure():
    """Taille de la base, détail des plus grosses tables. None si indisponible."""
    if not DB_URL: return None
    try:
        with _engine().connect() as conn:
            total = conn.execute(text("SELECT pg_database_size(current_database())")).scalar() or 0
            tables = conn.execute(text("""
                SELECT c.relname AS nom, pg_total_relation_size(c.oid) AS octets
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relkind = 'r'
                ORDER BY 2 DESC LIMIT 12""")).fetchall()
    except Exception as e:
        print(f"Stockage : {e}")
        return None
    mb = total / 1048576
    pct = mb / DB_LIMIT_MB * 100 if DB_LIMIT_MB else 0
    level = sum(1 for t in STORAGE_LEVELS if pct >= t)
    _STORAGE.update(at=time.time(), level=level, pct=pct)
    return {"mb": round(mb, 1), "limit_mb": DB_LIMIT_MB, "pct": round(pct, 1), "free_mb": round(max(0, DB_LIMIT_MB - mb), 1),
            "level": level, "levels": STORAGE_LEVELS,
            "tables": [{"name": t.nom, "mb": round(t.octets / 1048576, 2)} for t in tables]}

def _storage_level():
    """Palier de remplissage (0 à 3), relu au plus toutes les 10 minutes."""
    if time.time() - _STORAGE['at'] > 600: _storage_measure()
    return _STORAGE['level']

def _storage_history_add(m):
    """Cron quotidien : une mesure par jour, 60 jours gardés (app_kv)."""
    if not m: return
    try:
        with _engine().connect() as conn:
            hist = conn.execute(text("SELECT value FROM app_kv WHERE key = 'db_taille'")).scalar() or []
        today = _today_paris().isoformat()
        hist = [h for h in hist if h.get('d') != today] + [{"d": today, "mb": m['mb']}]
        kv_set('db_taille', hist[-60:])
    except Exception as e:
        print(f"Stockage, historique : {e}")

def _history_cap():
    """Plafond d'historique selon le remplissage : 10 000 sorties, 5 000 au-delà de 80 %, lecture ancienne en pause au-delà de 90 %."""
    lv = _storage_level()
    return 0 if lv >= 3 else 5000 if lv == 2 else HISTORY_MAX_ACTIVITIES

def _usage_raw_days():
    lv = _storage_level()
    return 7 if lv >= 3 else 30 if lv == 2 else USAGE_RAW_DAYS

@app.route('/api/admin/stockage')
def admin_stockage():
    if not is_admin(): return jsonify({"error": "Introuvable"}), 404
    m = _storage_measure()
    if not m: return jsonify({"error": "Mesure indisponible"}), 500
    try:
        with _engine().connect() as conn:
            m["history"] = conn.execute(text("SELECT value FROM app_kv WHERE key = 'db_taille'")).scalar() or []
    except Exception:
        m["history"] = []
    m["rules"] = {"history_cap": _history_cap(), "raw_days": _usage_raw_days()}
    return jsonify(m)

# ------------------------------------------------------------
# Communes précalculées : nombre de blocs et de blocs inaccessibles de chaque commune, une fois pour toutes.
# Donnée publique (contours IGN + OpenStreetMap), sans aucune donnée Strava. Permet de traiter toutes les
# communes d'un utilisateur, sans plafond, en une seule requête spatiale.
# ------------------------------------------------------------
PREP_BUDGET_S = 6.5          # durée d'un appel de préparation (limite Vercel : 10 s)
PREP_FETCH = 25              # communes lues à la fois
_PREP = {'at': 0, 'ready': {}}

def _communes_ready(grid):
    """Le précalcul est-il complet pour cette taille de blocs ? Relu au plus toutes les 10 minutes."""
    if not DB_URL: return False
    if time.time() - _PREP['at'] > 600:
        _PREP['at'] = time.time()
        try:
            with _engine().connect() as conn:
                v = conn.execute(text("SELECT value FROM app_kv WHERE key = 'communes_pretes'")).scalar() or {}
            _PREP['ready'] = v if isinstance(v, dict) else {}
        except Exception as e:
            print(f"Communes précalculées : {e}")
            _PREP['ready'] = {}
    return bool(_PREP['ready'].get(str(grid)))

def _prep_one(geom, code):
    """Lignes de commune_blocs pour une commune : une par taille de blocs."""
    dep = dep_of(code)
    out = []
    for grid in ALLOWED_GRID_SIZES:
        dlat = grid / M_PER_DEG
        keys = commune_keys(geom, dlat)
        row = {"c": code, "g": grid, "n": int(len(keys))}
        for p in ('pied', 'velo', 'tous'):
            row[p] = int(len(acces.filtre_inaccessibles(keys, dep, grid, p))) if len(keys) else 0
        out.append(row)
    return out

@app.route('/api/admin/communes', methods=['GET', 'POST'])
def admin_communes():
    """GET : avancement. POST : prépare des communes pendant ~6 s (reprend là où il s'était arrêté).
    POST avec {"reset": true} : vide la table pour tout recalculer (après une mise à jour des chemins)."""
    if not is_admin(): return jsonify({"error": "Introuvable"}), 404
    if not DB_URL: return jsonify({"error": "Base indisponible"}), 503
    if request.method == 'POST':
        if not _csrf_ok(request.headers.get('X-CSRF')): abort(400)
        t0 = time.time()
        try:
            if (request.get_json(silent=True) or {}).get('reset'):
                with _engine().begin() as conn:
                    conn.execute(text("TRUNCATE commune_blocs"))
                kv_set('communes_pretes', {})
                _PREP.update(at=0)
            swap = lambda x, y, z=None: (y, x)
            finished = False
            while time.time() - t0 < PREP_BUDGET_S:
                with _engine().connect() as conn:
                    rows = conn.execute(text("""
                        SELECT code_insee, ST_AsGeoJSON(geometry) AS g FROM communes
                        WHERE code_insee IS NOT NULL AND code_insee > COALESCE((SELECT max(code_insee) FROM commune_blocs), '')
                        ORDER BY code_insee LIMIT :n"""), {"n": PREP_FETCH}).fetchall()
                if not rows:
                    finished = True
                    break
                batch = []
                for r in rows:
                    try:
                        geom = shp_transform(swap, shp_shape(json.loads(r.g))).buffer(0) if r.g else None
                        if geom is None or geom.is_empty: raise ValueError("géométrie vide")
                        batch.extend(_prep_one(geom, r.code_insee))
                    except Exception as e:
                        print(f"Précalcul {r.code_insee} : {e}")
                        batch.extend({"c": r.code_insee, "g": g_, "n": 0, "pied": 0, "velo": 0, "tous": 0} for g_ in ALLOWED_GRID_SIZES)
                with _engine().begin() as conn:
                    conn.execute(text("""
                        INSERT INTO commune_blocs (code_insee, grid, cells, inacc_pied, inacc_velo, inacc_tous)
                        VALUES (:c, :g, :n, :pied, :velo, :tous)
                        ON CONFLICT (code_insee, grid) DO UPDATE SET cells = EXCLUDED.cells, inacc_pied = EXCLUDED.inacc_pied,
                          inacc_velo = EXCLUDED.inacc_velo, inacc_tous = EXCLUDED.inacc_tous, updated_at = NOW()"""), batch)
            if finished:
                kv_set('communes_pretes', {str(g_): True for g_ in ALLOWED_GRID_SIZES} | {"at": datetime.utcnow().isoformat() + 'Z'})
                _PREP.update(at=0)
        except Exception as e:
            print(f"Précalcul des communes : {e}")
            return jsonify({"error": "Préparation impossible. La migration 2026-11-21_stockage.sql est-elle faite ?"}), 500
    try:
        with _engine().connect() as conn:
            total = conn.execute(text("SELECT count(*) FROM communes WHERE code_insee IS NOT NULL")).scalar() or 0
            done = conn.execute(text("SELECT count(DISTINCT code_insee) FROM commune_blocs")).scalar() or 0
            pretes = conn.execute(text("SELECT value FROM app_kv WHERE key = 'communes_pretes'")).scalar() or {}
    except Exception:
        return jsonify({"missing": True, "total": 0, "done": 0, "ready": False})
    ready = all(pretes.get(str(g_)) for g_ in ALLOWED_GRID_SIZES) if isinstance(pretes, dict) else False
    return jsonify({"total": int(total), "done": int(done), "ready": ready,
                    "at": pretes.get('at') if isinstance(pretes, dict) else None})

# ------------------------------------------------------------
# Belgique : import des communes dans Supabase (contours calculés chaque mois depuis OpenStreetMap)
# ------------------------------------------------------------
# Le calcul mensuel (tools/acces) écrit data/acces/communes_be.json.gz : code (« BE » + INS), nom, contour.
# Le bouton « Belgique » de l'admin les ajoute à la table communes, par paquets (limite de 10 s de Vercel).
# Rien d'autre à faire : les blocs, le % et les provinces suivent. « Préparer les communes » accélère ensuite le calcul.
BE_FILE = os.path.join(acces.DATA_DIR, 'communes_be.json.gz')
BE_BATCH = 40
_BE_DATA = {}

def _be_data():
    if 'rows' not in _BE_DATA:
        import gzip
        try:
            with gzip.open(BE_FILE, 'rt', encoding='utf-8') as fh: d = json.load(fh)
            _BE_DATA.update(rows=d['communes'], maj=d.get('maj'))
        except (OSError, ValueError, KeyError):
            return {'rows': [], 'maj': None}
    return _BE_DATA

def _be_reset_caches():
    """Après un import : totaux et contours recalculés (communes ajoutées, fusionnées ou retirées)."""
    _DEP_TOTALS.clear()
    for z in PROVINCES:
        _DEP_GEO.pop(z, None); _FRANCE_GEO.pop(z, None)
    with _engine().begin() as conn:
        conn.execute(text("DELETE FROM app_kv WHERE key LIKE 'geo_dep:BE%'"))

@app.route('/api/admin/belgique', methods=['GET', 'POST'])
def admin_belgique():
    """GET : état (fichier du calcul mensuel, communes déjà en base). POST {"offset": n} : importe un paquet."""
    if not is_admin(): return jsonify({"error": "Introuvable"}), 404
    if not DB_URL: return jsonify({"error": "Base indisponible"}), 503
    d = _be_data()
    rows = d['rows']
    if request.method == 'POST':
        if not _csrf_ok(request.headers.get('X-CSRF')): abort(400)
        if not rows: return jsonify({"error": "Fichier des communes belges absent : lancez d'abord le calcul mensuel sur GitHub."}), 409
        off = max(0, int((request.get_json(silent=True) or {}).get('offset') or 0))
        part = rows[off:off + BE_BATCH]
        try:
            with _engine().begin() as conn:
                for code, nom, g in part:
                    conn.execute(text("DELETE FROM communes WHERE code_insee = :c"), {"c": code})
                    conn.execute(text("""INSERT INTO communes (code_insee, nom_commune, geometry)
                                         VALUES (:c, :n, ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(:g), 4326)), 3)))"""),
                                 {"c": code, "n": nom, "g": json.dumps(g)})
                    conn.execute(text("DELETE FROM commune_blocs WHERE code_insee = :c"), {"c": code})   # contour peut-être changé
                if off + BE_BATCH >= len(rows):
                    # Communes disparues (fusions) : retirées
                    codes = [r[0] for r in rows]
                    conn.execute(text("DELETE FROM commune_blocs WHERE code_insee LIKE 'BE%' AND NOT (code_insee = ANY(:c))"), {"c": codes})
                    conn.execute(text("DELETE FROM communes WHERE code_insee LIKE 'BE%' AND NOT (code_insee = ANY(:c))"), {"c": codes})
        except Exception as e:
            print(f"Import des communes belges : {e}")
            return jsonify({"error": f"Import impossible : {str(e)[:300]}"}), 500
        nxt = off + len(part)
        if nxt >= len(rows): _be_reset_caches()
        return jsonify({"done": nxt, "total": len(rows), "finished": nxt >= len(rows)})
    try:
        with _engine().connect() as conn:
            en_base = conn.execute(text("SELECT count(DISTINCT code_insee) FROM communes WHERE code_insee LIKE 'BE%'")).scalar() or 0
    except Exception:
        en_base = None
    return jsonify({"file": len(rows), "maj": d.get('maj'), "db": en_base,
                    "acces": sum(1 for z in PROVINCES if acces.inaccessibles(z, 250) is not None)})

def _cities_precomputed(cell_acts, grid_meters, dlat, profil, segs, act_dates):
    """Communes visitées, toutes, sans plafond. Chaque bloc visité est rattaché à la commune qui contient son
    centre (même règle que commune_cells). Totaux de blocs lus dans commune_blocs. None en cas de souci
    (on revient alors à l'ancienne méthode)."""
    cells = list(cell_acts.keys())
    keys = acces.keys_of_cells(cells, dlat)
    owner = {}   # index du bloc -> code INSEE
    # 1. Cases de ~1 km entièrement dans une commune : tous leurs blocs d'un coup
    B = 0.01
    bi = np.round(np.array([c[0] for c in cells]) / B).astype(np.int64)
    bj = np.round(np.array([c[1] for c in cells]) / B).astype(np.int64)
    buckets = defaultdict(list)
    for n, k in enumerate(zip(bi.tolist(), bj.tolist())): buckets[k].append(n)
    bk = list(buckets)
    try:
        with _engine().connect() as conn:
            for s in range(0, len(bk), 5000):
                part = bk[s:s + 5000]
                rows = conn.execute(text("""
                    SELECT p.n, c.code_insee FROM unnest(CAST(:bi AS bigint[]), CAST(:bj AS bigint[]), CAST(:n AS int[])) AS p(bi, bj, n)
                    JOIN communes c ON ST_Contains(c.geometry, ST_MakeEnvelope((p.bj - 0.5) * :b, (p.bi - 0.5) * :b,
                                                                                  (p.bj + 0.5) * :b, (p.bi + 0.5) * :b, 4326))
                    WHERE c.code_insee IS NOT NULL"""),
                    {"bi": [k[0] for k in part], "bj": [k[1] for k in part], "n": list(range(s, s + len(part))), "b": B})
                for r in rows:
                    for n in buckets[bk[r.n]]: owner[n] = r.code_insee
            # 2. Les autres blocs, un par un (point = centre du bloc)
            rest = [n for n in range(len(cells)) if n not in owner]
            for s in range(0, len(rest), 20000):
                part = rest[s:s + 20000]
                rows = conn.execute(text("""
                    SELECT p.n, min(c.code_insee) AS code FROM unnest(CAST(:la AS float8[]), CAST(:lo AS float8[]), CAST(:n AS int[])) AS p(la, lo, n)
                    JOIN communes c ON ST_Intersects(c.geometry, ST_SetSRID(ST_MakePoint(p.lo, p.la), 4326))
                    WHERE c.code_insee IS NOT NULL GROUP BY p.n"""),
                    {"la": [cells[n][0] for n in part], "lo": [cells[n][1] for n in part], "n": part})
                for r in rows: owner[r.n] = r.code
            codes = sorted(set(owner.values()))
            if not codes: return []
            meta = {r.code_insee: r for r in conn.execute(text("""
                SELECT c.code_insee, c.nom_commune, b.cells, b.inacc_pied, b.inacc_velo, b.inacc_tous
                FROM communes c LEFT JOIN commune_blocs b ON b.code_insee = c.code_insee AND b.grid = :g
                WHERE c.code_insee = ANY(:codes)"""), {"g": grid_meters, "codes": codes})}
    except Exception as e:
        print(f"Communes précalculées, rattachement : {e}")
        return None

    per = defaultdict(list)
    for n, code in owner.items(): per[code].append(n)
    # Distance dans la commune : segments dont le milieu tombe dans un bloc de la commune
    km_of = defaultdict(float)
    if segs is not None and len(keys):
        S_lat, S_lon, S_len = segs
        I = np.round(S_lat / dlat).astype(np.int64)
        J = np.round(S_lon / acces.dl_of(I * dlat, dlat)).astype(np.int64)
        sk = acces.ij_keys(I, J)
        order = np.argsort(keys)
        sorted_keys = keys[order]
        pos = np.clip(np.searchsorted(sorted_keys, sk), 0, len(sorted_keys) - 1)
        hit = sorted_keys[pos] == sk
        code_of_cell = np.array([owner.get(n, '') for n in range(len(cells))], dtype=object)[order]
        codes_hit = code_of_cell[pos[hit]]
        for code, ln in zip(codes_hit.tolist(), S_len[hit].tolist()):
            if code: km_of[code] += ln

    out = []
    for code, idx in per.items():
        m = meta.get(code)
        if m is None: continue
        dep = dep_of(code)
        seen_keys = keys[idx]
        inacc_seen = int(len(acces.filtre_inaccessibles(seen_keys, dep, grid_meters, profil)))
        if m.cells is None:
            # Commune absente du précalcul (ajoutée depuis) : calcul direct depuis son contour
            _, geom = _commune_geom(code)
            if geom is None: continue
            ck = commune_keys(geom, dlat)
            n_cells, inacc = len(ck), int(len(acces.filtre_inaccessibles(ck, dep, grid_meters, profil)))
        else:
            n_cells, inacc = int(m.cells), int(getattr(m, f'inacc_{profil}') or 0)
        hors = max(0, inacc - inacc_seen)
        seen = len(idx)
        total = max(seen, n_cells - hors)
        acts = set()
        for n in idx: acts |= cell_acts[cells[n]]
        days = sorted(act_dates(i) for i in acts)
        out.append({"name": m.nom_commune, "code": code, "dep": dep, "outline": None,
                    "stats": {"blocks": seen, "total_blocks": total, "inaccessible": hors,
                              "percent": round(min(100.0, seen / max(1, total) * 100), 2), "activities": len(acts),
                              "km": round(km_of.get(code, 0.0) / 1000, 1),
                              "first": days[0] if days else None, "last": days[-1] if days else None}})
    return out

def _outlines_for(cities):
    """Contours simplifiés (~20 m) des communes données, lus en une requête : la plus grande partie de chacune."""
    codes = [c['code'] for c in cities if c.get('code')]
    if not codes: return
    try:
        with _engine().connect() as conn:
            rows = conn.execute(text("""SELECT code_insee, ST_AsGeoJSON(ST_SimplifyPreserveTopology(geometry, 0.0002)) AS g
                                        FROM communes WHERE code_insee = ANY(:codes)"""), {"codes": codes}).fetchall()
    except Exception as e:
        print(f"Contours : {e}")
        return
    by = {}
    swap = lambda x, y, z=None: (y, x)
    for r in rows:
        try:
            geom = shp_transform(swap, shp_shape(json.loads(r.g))).buffer(0)
            parts = list(geom.geoms) if geom.geom_type == 'MultiPolygon' else [geom]
            main = max(parts, key=lambda g_: g_.area)
            by[r.code_insee] = [[round(y, 5), round(x, 5)] for y, x in main.exterior.coords]
        except Exception:
            pass
    for c in cities:
        if c.get('code') in by: c['outline'] = by[c['code']]

@app.route('/admin')
def admin_page():
    if not is_admin(): abort(404)
    return render_template('admin.html', active='admin')

@app.route('/api/admin/stats')
def admin_stats():
    if not is_admin(): return jsonify({"error": "Introuvable"}), 404
    if not DB_URL: return jsonify({"error": "Base de données non configurée"}), 500
    _daily_snapshot()   # garde la courbe à jour même si le cron n'est pas encore passé aujourd'hui
    out = {"capacity": STRAVA_ATHLETE_CAPACITY, "inactive_days": INACTIVE_DAYS, "generated_at": datetime.utcnow().isoformat() + 'Z'}
    with _engine().begin() as conn:
        u = conn.execute(text("""
            SELECT COUNT(*) AS connected,
              COUNT(*) FILTER (WHERE last_login_date > NOW() - INTERVAL '31 days') AS active_31_all,
              COUNT(*) FILTER (WHERE NOT adm AND last_login_date > NOW() - INTERVAL '1 day')   AS active_1,
              COUNT(*) FILTER (WHERE NOT adm AND last_login_date > NOW() - INTERVAL '7 days')  AS active_7,
              COUNT(*) FILTER (WHERE NOT adm AND last_login_date > NOW() - INTERVAL '31 days') AS active_31,
              COUNT(*) FILTER (WHERE NOT adm AND first_login_date > NOW() - INTERVAL '7 days') AS new_7,
              COUNT(*) FILTER (WHERE NOT adm AND first_login_date <= NOW() - INTERVAL '7 days'
                               AND first_login_date > NOW() - INTERVAL '14 days')  AS new_prev_7,
              COUNT(*) FILTER (WHERE NOT adm AND first_login_date < NOW() - INTERVAL '1 day')  AS older_than_1d,
              COUNT(*) FILTER (WHERE NOT adm AND first_login_date < NOW() - INTERVAL '1 day'
                               AND last_login_date::date > first_login_date::date) AS returned,
              COUNT(*) FILTER (WHERE NOT adm AND last_login_date::date = CURRENT_DATE)                         AS seen_today,
              COUNT(*) FILTER (WHERE NOT adm AND last_login_date::date < CURRENT_DATE
                               AND last_login_date > NOW() - INTERVAL '7 days')                    AS seen_week,
              COUNT(*) FILTER (WHERE NOT adm AND last_login_date <= NOW() - INTERVAL '7 days'
                               AND last_login_date > NOW() - make_interval(days => :d - 7))         AS seen_month,
              COUNT(*) FILTER (WHERE NOT adm AND last_login_date <= NOW() - make_interval(days => :d - 7))      AS at_risk
            FROM (SELECT *, athlete_id = ANY(CAST(:adm AS bigint[])) AS adm FROM strava_users) su"""),
                         {"d": INACTIVE_DAYS, "adm": _admin_ids()}).mappings().one()
        out["users"] = {k: int(v or 0) for k, v in u.items()}

        def series(sql, **kw):
            try: return [dict(r) for r in conn.execute(text(sql), kw).mappings().all()]
            except Exception as e:
                print(f"Admin : {e}"); conn.rollback(); return []
        out["daily"] = series("""
            SELECT d::date AS day,
                   COUNT(e.*) FILTER (WHERE e.kind = 'visit')  AS visits,
                   COUNT(e.*) FILTER (WHERE e.kind = 'signup') AS signups
            FROM generate_series(CURRENT_DATE - 59, CURRENT_DATE, INTERVAL '1 day') d
            LEFT JOIN app_events e ON e.created_at::date = d::date
            GROUP BY d ORDER BY d""")
        out["weekly"] = series("""
            SELECT w::date AS week,
                   COUNT(e.*) FILTER (WHERE e.kind = 'signup') AS arrivals,
                   COUNT(e.*) FILTER (WHERE e.kind IN ('revoke_inactive', 'delete', 'logout')) AS departures,
                   COUNT(e.*) FILTER (WHERE e.kind = 'revoke_inactive') AS auto_revoked
            FROM generate_series(date_trunc('week', CURRENT_DATE) - INTERVAL '11 weeks', date_trunc('week', CURRENT_DATE), INTERVAL '1 week') w
            LEFT JOIN app_events e ON date_trunc('week', e.created_at) = w
            GROUP BY w ORDER BY w""")
        out["snapshots"] = series("""SELECT day, connected, active_7, active_31 FROM app_daily_stats
                                     WHERE day > CURRENT_DATE - 90 AND connected IS NOT NULL ORDER BY day""")
        out["unique"] = _unique_users(conn, series)
        try:
            out["people"] = [dict(r) for r in conn.execute(text("""
                SELECT athlete_id, first_name, last_name, last_login_date FROM strava_users
                WHERE last_login_date > NOW() - make_interval(days => :d)
                ORDER BY last_login_date DESC LIMIT 500"""), {"d": NAME_DAYS}).mappings().all()]
            for r in out["people"]:   # dates enregistrées en UTC sans fuseau : on le précise pour le navigateur
                t = r["last_login_date"]
                if t is not None: r["last_login_date"] = t.isoformat() + ('Z' if t.tzinfo is None else '')
        except Exception as e:
            print(f"Admin, liste des personnes : {e}"); conn.rollback()
            out["people"] = None   # colonnes absentes : migration 2026-11-01_noms_admin.sql à lancer
        out["people_days"] = NAME_DAYS
        out["recent"] = series("""SELECT kind, created_at FROM app_events
                                  WHERE kind IN ('signup', 'logout', 'delete', 'revoke_inactive')
                                  ORDER BY created_at DESC LIMIT 10""")
        flow = series("""SELECT COUNT(*) FILTER (WHERE kind = 'signup') AS arrivals,
                                COUNT(*) FILTER (WHERE kind IN ('revoke_inactive','delete','logout')) AS departures,
                                MIN(created_at) AS since
                         FROM app_events WHERE created_at > NOW() - INTERVAL '30 days'""")
        out["flow_30"] = flow[0] if flow else {"arrivals": 0, "departures": 0, "since": None}
        kc = series("""SELECT COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '30 days') AS d30, COUNT(*) AS total
                       FROM app_events WHERE kind = 'kofi_click'""")
        out["kofi"] = {"enabled": bool(KOFI_URL), **(kc[0] if kc else {"d30": 0, "total": 0})}
        first = series("SELECT MIN(created_at) AS first_event FROM app_events")
        out["tracking_since"] = first[0]["first_event"] if first else None
        kv = {r["key"]: {"value": r["value"], "updated_at": r["updated_at"]} for r in series("SELECT key, value, updated_at FROM app_kv")}
        out["last_cron"] = kv.get("last_cron")
        out["rate_limit"] = kv.get("strava_rate_limit")

    out["health"] = [
        {"label": "Clé secrète Flask personnalisée", "ok": app.secret_key != 'dev_secret_key_123',
         "help": "Définir SECRET_KEY dans Vercel (longue chaîne aléatoire)."},
        {"label": "Secret du cron défini", "ok": bool(os.getenv('CRON_SECRET')),
         "help": "Définir CRON_SECRET dans Vercel, sinon le nettoyage quotidien ne tourne pas."},
        {"label": "Classement désactivé", "ok": not ENABLE_LEADERBOARD,
         "help": "ENABLE_LEADERBOARD doit rester à false (règles Strava)."},
    ]
    return app.response_class(json.dumps(out, default=str), mimetype='application/json')

# ============================================================
# 18. BILAN DE L'ANNÉE (« Votre année Unlock »)
# ============================================================
# Calendrier (heure de Paris) :
#   1er → 15 décembre  : carte d'annonce sur la carte + entrée du menu avec le badge « Nouveau »
#   16 → 31 décembre   : carte d'annonce + entrée du menu
#   1er → 31 janvier   : entrée du menu seulement (« Votre bilan AAAA complet »)
#   à partir du 1er février : retiré complètement.
# L'admin le voit toute l'année (aperçu), en choisissant la période simulée.
# Tout est calculé à la demande pour l'utilisateur seul, rien n'est enregistré (règles Strava).
try:
    from zoneinfo import ZoneInfo
    PARIS = ZoneInfo('Europe/Paris')
except Exception:   # serveur sans base des fuseaux : heure d'hiver de Paris (décembre et janvier)
    from datetime import timezone
    PARIS = timezone(timedelta(hours=1))
ANNEE_PHASES = ('new', 'card', 'menu')
MOIS_FR = ['janvier', 'février', 'mars', 'avril', 'mai', 'juin', 'juillet', 'août', 'septembre', 'octobre', 'novembre', 'décembre']

def _today_paris():
    return datetime.now(PARIS).date()

def annee_state():
    """{'year', 'phase', 'preview'} si le bilan est visible pour l'utilisateur connecté, sinon None.
    phase : 'new' (1er-15 déc.), 'card' (16-31 déc.), 'menu' (janvier)."""
    if 'access_token' not in session: return None
    d = _today_paris()
    if d.month == 12: state = {'year': d.year, 'phase': 'new' if d.day <= 15 else 'card', 'preview': False}
    elif d.month == 1: state = {'year': d.year - 1, 'phase': 'menu', 'preview': False}
    else: state = None
    if is_admin():
        forced = session.get('annee_apercu')
        if state is None:
            state = {'year': d.year, 'phase': forced if forced in ANNEE_PHASES else 'new', 'preview': True}
        elif forced in ANNEE_PHASES:
            state = {**state, 'phase': forced, 'preview': True}
    return state

def annee_context():
    st = annee_state()
    if not st: return None
    y, ph = st['year'], st['phase']
    return {**st,
            'title': f"Votre bilan {y} complet" if ph == 'menu' else f"Votre année {y}",
            'sub': "Disponible jusqu'au 31 janvier",
            'badge': ph == 'new', 'card': ph in ('new', 'card')}

def _fr_date(d):
    return f"{d.day}{'er' if d.day == 1 else ''} {MOIS_FR[d.month - 1]}"

SPORT_TITRES = {'Run': 'La course à pied', 'TrailRun': 'Le trail', 'Hike': 'La randonnée', 'Walk': 'La marche',
                'Snowshoe': 'Les raquettes', 'Ride': 'Le vélo', 'GravelRide': 'Le gravel', 'E-BikeRide': 'Le vélo électrique',
                'Velomobile': 'Le vélomobile'}
MOMENTS = [  # (début, fin, titre, libellé) : heure locale de départ
    (5, 11, 'Plutôt du matin', 'le matin, entre 5 h et 11 h'),
    (11, 14, 'Plutôt à midi', 'entre 11 h et 14 h'),
    (14, 18, "Plutôt l'après-midi", "l'après-midi, entre 14 h et 18 h"),
    (18, 22, 'Plutôt du soir', 'le soir, entre 18 h et 22 h'),
    (22, 29, 'Plutôt de nuit', 'la nuit, après 22 h'),
]

def _evol(cur, prev):
    """Évolution en % (None si pas de référence)."""
    if not prev: return None
    return round((cur - prev) / prev * 100)

ZONE_KM = 20          # taille des carrés utilisés pour regrouper les blocs en zones
ZONE_MIN_BLOCS = 8    # une zone plus petite ne compte pas comme « autre zone » (simple passage)

def _zones(cells, dlat):
    """Regroupe des blocs en zones : carrés de ~20 km voisins réunis. Renvoie une liste d'ensembles, la plus grande en premier."""
    q = ZONE_KM * 1000 / 111320
    buckets = defaultdict(set)
    for c in cells:
        buckets[(int(c[0] // q), int(c[1] // (q / max(.2, math.cos(math.radians(c[0]))))))].add(c)
    seen, zones = set(), []
    for start in buckets:
        if start in seen: continue
        stack, comp = [start], set()
        seen.add(start)
        while stack:
            b0 = stack.pop(); comp |= buckets[b0]
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    nb = (b0[0] + di, b0[1] + dj)
                    if nb in buckets and nb not in seen: seen.add(nb); stack.append(nb)
        zones.append(comp)
    zones.sort(key=len, reverse=True)
    return zones

def _carte_blocs(cells_upto, cells_new, cells_touched, dlat, max_cells=2600):
    """Mosaïque de la zone principale de l'année (celle où l'on a débloqué le plus de blocs), pour qu'elle
    reste lisible même quand on a exploré plusieurs villes éloignées.
    Renvoie des indices de grille relatifs [ligne, colonne, débloqué cette année] + le nombre d'autres zones."""
    ref = cells_new or cells_touched or cells_upto
    if not ref: return {"rows": 0, "cols": 0, "cells": [], "other_zones": 0, "zone": set()}
    zones = _zones(ref, dlat)
    main = zones[0]
    others = sum(1 for z in zones[1:] if len(z) >= ZONE_MIN_BLOCS)
    lats = np.array([c[0] for c in main]); lons = np.array([c[1] for c in main])
    lat0, lat1 = np.percentile(lats, [3, 97]); lon0, lon1 = np.percentile(lons, [3, 97])
    pad_lat = max(dlat * 3, (lat1 - lat0) * .1); pad_lon = max(dlat * 4, (lon1 - lon0) * .1)
    lat0, lat1, lon0, lon1 = lat0 - pad_lat, lat1 + pad_lat, lon0 - pad_lon, lon1 + pad_lon
    dl = _dlon((lat0 + lat1) / 2, dlat)
    rows = int(round((lat1 - lat0) / dlat)) + 1; cols = int(round((lon1 - lon0) / dl)) + 1
    # Zone encore très grande : on regroupe les blocs affichés pour rester lisible
    step = 1
    while rows * cols / (step * step) > 90 * 90: step += 1
    out = {}
    for c in cells_upto:
        if lat0 <= c[0] <= lat1 and lon0 <= c[1] <= lon1:
            # arrondi (et non troncature) : sinon des lignes de blocs se dédoublent ou disparaissent
            r = int(round((lat1 - c[0]) / dlat)) // step; k = int(round((c[1] - lon0) / dl)) // step
            out[(r, k)] = out.get((r, k), False) or (c in cells_new)
    cells = [[r, k, 1 if v else 0] for (r, k), v in out.items()]
    if len(cells) > max_cells: cells = cells[:max_cells]
    return {"rows": rows // step + 1, "cols": cols // step + 1, "cells": cells, "other_zones": others, "zone": main}

def compute_annee(year, as_of):
    """Bilan de l'année `year` pour l'utilisateur connecté (ses données seulement)."""
    grid_m = 250
    dlat = grid_m / 111320
    activities = sorted(get_strava_activities_cached(), key=lambda a: a['start_date_local'])
    ys, ye = f"{year}-01-01", f"{year + 1}-01-01"
    pys = f"{year - 1}-01-01"
    before_prev, before, seen = set(), set(), set()
    acts_y, acts_prev = [], []
    cells_y_all = set()
    month_new = [0] * 12
    best = None
    for a in activities:
        d = a['start_date_local']
        if d >= ye: break
        pts = polyline.decode(a['polyline'])
        if len(pts) < 2: continue
        cells = get_cells_from_polyline(pts, dlat)
        if d < ys:
            if d < pys: before_prev |= cells
            else: acts_prev.append(a)
            before |= cells
            continue
        new = cells - before - seen
        seen |= cells
        cells_y_all |= cells
        acts_y.append(a)
        month_new[int(d[5:7]) - 1] += len(new)
        if new and (best is None or len(new) > best[1]):
            best = (a, len(new), pts, new)
    new_y = len((before | seen)) - len(before)
    new_prev = len(before) - len(before_prev)
    upto = before | seen
    km_y = sum(a.get('distance', 0) or 0 for a in acts_y) / 1000
    km_prev = sum(a.get('distance', 0) or 0 for a in acts_prev) / 1000

    res = {"year": year, "as_of": _fr_date(as_of) if as_of.year == year else None,
           "complete": as_of.year > year, "empty": not acts_y}
    res["chiffres"] = {
        "new_blocks": new_y, "new_blocks_prev": new_prev, "new_blocks_evol": _evol(new_y, new_prev),
        "total_before": len(before), "total_after": len(upto),
        "outings": len(acts_y), "outings_prev": len(acts_prev), "outings_diff": len(acts_y) - len(acts_prev) if acts_prev else None,
        "km": round(km_y), "km_evol": _evol(km_y, km_prev),
        "first_year": not before,
    }
    # Mosaïque (couverture et story)
    res["mosaique"] = _carte_blocs(upto, seen - before, seen, dlat)
    zone_cells = res["mosaique"].pop("zone")
    res["mosaique"]["name"] = None

    # Sortie la plus marquante : la plus riche en blocs jamais traversés auparavant
    if best:
        a, n, pts, new = best
        step = max(1, len(pts) // 260)
        tr = pts[::step] + ([pts[-1]] if (len(pts) - 1) % step else [])
        dt = datetime.strptime(a['start_date_local'], "%Y-%m-%dT%H:%M:%SZ")
        res["sortie"] = {"new_blocks": n, "date": f"{['Lundi','Mardi','Mercredi','Jeudi','Vendredi','Samedi','Dimanche'][dt.weekday()]} {_fr_date(dt)}",
                         "sport": SPORT_TRANSLATIONS.get(a['type'], a['type']), "km": round((a.get('distance', 0) or 0) / 1000, 1),
                         "trace": [[round(p[0], 5), round(p[1], 5)] for p in tr],
                         "cells": [[round(c[0], 6), round(c[1], 6)] for c in list(new)[:400]], "dlat": dlat}
    else:
        res["sortie"] = None

    # Habitudes : heures et jours de départ, sports, nouveaux blocs par mois
    hours, days, sports = [0] * 24, [0] * 7, defaultdict(int)
    for a in acts_y:
        dt = datetime.strptime(a['start_date_local'], "%Y-%m-%dT%H:%M:%SZ")
        hours[dt.hour] += 1; days[dt.weekday()] += 1; sports[a['type']] += 1
    moment = None
    if acts_y:
        counts = [sum(hours[h % 24] for h in range(a0, b0)) for a0, b0, _, _ in MOMENTS]
        i = max(range(len(MOMENTS)), key=lambda k: counts[k])
        a0, b0, titre, lib = MOMENTS[i]
        moment = {"title": titre, "label": lib, "percent": round(counts[i] / len(acts_y) * 100), "from": a0, "to": b0}
    top_day = max(range(7), key=lambda k: days[k]) if acts_y else None
    sp = sorted(sports.items(), key=lambda kv: kv[1], reverse=True)
    split = [{"code": k, "label": SPORT_TRANSLATIONS.get(k, k), "percent": round(v / len(acts_y) * 100)} for k, v in sp[:3]] if acts_y else []
    autres = 100 - sum(s['percent'] for s in split)
    if len(sp) > 3 and autres > 0: split.append({"code": "autres", "label": "Autres", "percent": autres})
    elif split: split[0]['percent'] += autres   # arrondis : le total fait toujours 100 %
    if sp:
        main, share = sp[0][0], sp[0][1] / len(acts_y)
        sport_title = f"{SPORT_TITRES.get(main, SPORT_TRANSLATIONS.get(main, main))} avant tout" if share >= .5 else "Plusieurs sports au programme"
    else:
        sport_title = None
    last_month = 12 if as_of.year > year else as_of.month
    rec = max(range(last_month), key=lambda k: month_new[k]) if any(month_new) else None
    res["habitudes"] = {"hours": hours, "days": days, "moment": moment,
                        "top_day": WEEKDAYS_FR[top_day] if top_day is not None else None, "top_day_index": top_day,
                        "sports": split, "sport_title": sport_title,
                        "months": month_new, "last_month": last_month,
                        "record": {"month": MOIS_FR[rec], "index": rec, "blocks": month_new[rec]} if rec is not None and month_new[rec] else None}

    # Communes et départements de l'année
    res["communes"], res["departements"], res["chiffres"]["new_communes"] = [], [], 0
    if DB_URL and acts_y:
        try:
            _annee_territoires(res, year, before, upto, seen, dlat, grid_m, zone_cells)
        except Exception as e:
            print(f"Bilan : communes indisponibles ({e})")
    return res

def _annee_territoires(res, year, before, upto, cells_y, dlat, grid_m, zone_cells=frozenset()):
    """Top 5 des communes (points gagnés dans l'année) et départements explorés dans l'année."""
    data = _activities_data('all', 'all', grid_m)
    ys, ye = f"{year}-01-01", f"{year}-12-31"
    cities = data.get('top_municipalities', [])
    # Nouvelles communes de l'année : 1re sortie dans la commune pendant l'année
    res["chiffres"]["new_communes"] = sum(1 for c in cities if c['stats'].get('first') and ys <= c['stats']['first'] <= ye)
    cand = [c for c in cities if c.get('code') and c['stats'].get('first') and c['stats']['first'] <= ye and c['stats'].get('last', '') >= ys]
    if not cand: return
    with _engine().connect() as conn:
        rows = conn.execute(text("SELECT code_insee, ST_AsGeoJSON(geometry) AS g FROM communes WHERE code_insee = ANY(:c)"),
                            {"c": [c['code'] for c in cand]}).fetchall()
    geoms = {}
    for r in rows:
        if r.g and r.code_insee not in geoms:
            geoms[r.code_insee] = shp_transform(lambda x, y, z=None: (y, x), shp_shape(json.loads(r.g))).buffer(0)
    profil = data.get('acces_profil', 'tous')
    communes, active_deps = [], set()
    best_zone = [0, None]   # commune qui concentre le plus de blocs de l'année dans la zone de la mosaïque
    zb = (min(k[0] for k in zone_cells), max(k[0] for k in zone_cells), min(k[1] for k in zone_cells), max(k[1] for k in zone_cells)) if zone_cells else None
    for c in cand:
        g = geoms.get(c['code'])
        if g is None or g.is_empty: continue
        all_cells = commune_cells(g, dlat)
        if not all_cells or not (all_cells & cells_y): continue
        active_deps.add(c['dep'])
        dans_zone = sum(1 for k in (all_cells & cells_y) if zb and zb[0] <= k[0] <= zb[1] and zb[2] <= k[1] <= zb[3])
        if dans_zone and dans_zone > best_zone[0]: best_zone[0], best_zone[1] = dans_zone, c['name']
        hors = acces.filtre_inaccessibles(acces.keys_of_cells(all_cells, dlat), c['dep'], grid_m, profil)
        hors = set(hors.tolist()) if len(hors) else set()
        def pct(vus):
            vus = all_cells & vus
            n_hors_vus = sum(1 for k in acces.keys_of_cells(vus, dlat).tolist() if k in hors) if vus and hors else 0
            total = max(len(vus), len(all_cells) - (len(hors) - n_hors_vus))
            return min(100.0, len(vus) / max(1, total) * 100)
        p1, p0 = pct(upto), pct(before)
        communes.append({"name": c['name'], "code": c['code'], "percent": round(p1), "points": round(p1 - p0),
                         "new": not (all_cells & before)})
    res["mosaique"]["name"] = best_zone[1]
    communes.sort(key=lambda x: (x['points'], x['percent']), reverse=True)
    res["communes"] = [c for c in communes if c['points'] > 0][:5] or communes[:5]
    totals = dep_totals()
    deps, nouveaux = [], set()
    for dep in active_deps:
        cs = [c for c in cities if c.get('dep') == dep and c['stats'].get('first')]
        n1 = sum(1 for c in cs if c['stats']['first'] <= ye)
        n0 = sum(1 for c in cs if c['stats']['first'] < ys)
        total = max(totals.get(dep, 0), n1, 1)
        if n0 == 0: nouveaux.add(dep)   # aucune commune de ce département explorée avant l'année
        deps.append({"code": dep, "name": ZONES.get(dep, dep), "pays": pays_of(dep), "kind": zone_kind(dep),
                     "percent": round(n1 / total * 100, 1), "points": round((n1 - n0) / total * 100, 1), "communes": n1})
    deps.sort(key=lambda d: (d['percent'], d['communes']), reverse=True)
    res["departements_total"] = len(deps)
    res["departements"] = deps[:4]
    # Vue France de l'année : départements parcourus pendant l'année (nouveaux = aucune commune explorée avant),
    # et communes explorées à la fin de l'année sur le total national (donnée publique)
    def vue_pays(p):
        dp = [d for d in deps if d['pays'] == p]
        cs = [c for c in cities if pays_of(c.get('code')) == p and c['stats'].get('first')]
        firsts = sorted(c['stats']['first'] for c in cs)
        return {
            "deps": [{"code": d['code'], "percent": d['percent'], "new": d['code'] in nouveaux} for d in dp],
            "deps_year": len(dp), "deps_new": sum(1 for d in dp if d['code'] in nouveaux),
            "deps_total": len(zones_of_pays(p)) if p == 'BE' else len(DEPARTEMENTS),
            "communes": sum(1 for f in firsts if f <= ye),
            "communes_new": sum(1 for f in firsts if ys <= f <= ye),
            "total": sum(v for z, v in totals.items() if pays_of(z) == p),
            # Tout premier passage dans le pays pendant l'année (« Premier passage en Belgique en mars »)
            "premier": firsts[0] if firsts and ys <= firsts[0] <= ye else None,
        }
    res["france"] = vue_pays('FR')
    # Belgique : seulement si l'athlète y a couru pendant l'année
    res["belgique"] = vue_pays('BE') if any(d['pays'] == 'BE' for d in deps) else None

@app.route('/annee')
def annee_page():
    if not session.get('access_token'): return redirect(url_for('login_page'))
    st = annee_context()
    if not st: abort(404)
    return render_template('annee.html', active=None, annee=st)

@app.route('/annee/apercu', methods=['POST'])
def annee_apercu():
    """Admin : choisir la période simulée du bilan (pour vérifier la carte, le menu et les textes)."""
    if not is_admin() or not _csrf_ok(request.form.get('csrf')): abort(404)
    ph = request.form.get('phase')
    if ph in ANNEE_PHASES: session['annee_apercu'] = ph
    else: session.pop('annee_apercu', None)
    return redirect(_safe_next(request.form.get('next'), '/annee'))

@app.route('/api/annee')
def api_annee():
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    st = annee_state()
    if not st: return jsonify({"error": "Introuvable"}), 404
    activities = get_strava_activities_cached()
    # Historique ancien encore en cours de lecture : les blocs des années passées manquent, le bilan compterait
    # comme « nouveaux » des blocs déjà visités. La page attend la fin du chargement (Unlock.history).
    if _hist_pending():
        return jsonify({"history_pending": True, "year": st['year']})
    as_of = _today_paris()
    key = f"annee_{st['year']}_{as_of}_{_data_version(activities)}"
    cache = _result_cache(_user_key())
    if key not in cache:
        cache[key] = compute_annee(st['year'], as_of)
    return jsonify(cache[key])


# ============================================================
# 19. EXPORT DE MES CHIFFRES (zip de fichiers CSV + GeoJSON)
# ============================================================
# Uniquement les chiffres de l'utilisateur connecté, calculés à la demande par Unlock (rien n'est stocké en plus).
# Pas de traces GPS ni de données brutes Strava (Strava a déjà son propre export).
import io, csv, zipfile
EXPORT_MIN_PCT = 5            # évolution par commune : communes explorées à 5 % ou plus
JOURS_FR = ['lundi', 'mardi', 'mercredi', 'jeudi', 'vendredi', 'samedi', 'dimanche']

def _fr(x, nd=1):
    """Nombre au format français (virgule décimale) pour Excel."""
    if x is None or x == '': return ''
    if isinstance(x, int): return str(x)
    return f"{x:.{nd}f}".replace('.', ',')

def _csv(rows, header):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=';', lineterminator='\r\n')
    w.writerow(header); w.writerows(rows)
    return '﻿' + buf.getvalue()          # BOM : Excel ouvre les accents correctement

def _mois_suivant(k):
    y, m = int(k[:4]), int(k[5:]) + 1
    return f"{y + (m > 12)}-{(m - 1) % 12 + 1:02d}"

def _dt_fr(v):
    if not v: return ''
    try:
        from datetime import timezone
        if not getattr(v, 'tzinfo', None): v = v.replace(tzinfo=timezone.utc)   # colonnes sans fuseau : enregistrées en UTC
        return v.astimezone(PARIS).strftime('%d/%m/%Y %H:%M')
    except Exception: return str(v)

def _d_fr(iso):
    return f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}" if iso else ''

def _wiki_url(w):
    """Même lien que la fiche lieu : article Wikipédia en français, sinon fiche Wikidata."""
    if not w: return ''
    if w.startswith('fr:'):
        from urllib.parse import quote
        return 'https://fr.wikipedia.org/wiki/' + quote(w[3:].replace(' ', '_'))
    return 'https://www.wikidata.org/wiki/' + w

def compute_export():
    grid_m = 250
    dlat = grid_m / 111320
    today = _today_paris()
    activities = sorted(get_strava_activities_cached(), key=lambda a: a['start_date_local'])
    files = {}

    # --- Sorties décodées, blocs nouveaux par sortie (global et par sport) ---
    first_cell, cell_sports = {}, defaultdict(set)
    sport_seen = defaultdict(set)
    acts = []
    for a in activities:
        pts = polyline.decode(a['polyline']) if a.get('polyline') else []
        cells = get_cells_from_polyline(pts, dlat) if len(pts) >= 2 else set()
        d = a['start_date_local']
        new = {c for c in cells if c not in first_cell}
        for c in new: first_cell[c] = d[:10]
        for c in cells: cell_sports[c].add(a['type'])
        new_sport = cells - sport_seen[a['type']]; sport_seen[a['type']] |= cells
        acts.append({"a": a, "d": d, "dt": datetime.strptime(d, "%Y-%m-%dT%H:%M:%SZ"), "cells": cells,
                     "new": len(new), "new_sport": len(new_sport), "km": (a.get('distance', 0) or 0) / 1000})

    data = _activities_data('all', 'all', grid_m) if activities else {}
    cities = [c for c in data.get('top_municipalities', []) if c.get('code')]
    profil = data.get('acces_profil', 'tous')

    # --- Contours des communes visitées (une seule requête) ---
    geoms = {}
    if DB_URL and cities:
        try:
            with _engine().connect() as conn:
                for r in conn.execute(text("SELECT code_insee, ST_AsGeoJSON(geometry) AS g FROM communes WHERE code_insee = ANY(:c)"),
                                      {"c": [c['code'] for c in cities]}):
                    if r.g and r.code_insee not in geoms:
                        geoms[r.code_insee] = shp_transform(lambda x, y, z=None: (y, x), shp_shape(json.loads(r.g))).buffer(0)
        except Exception as e:
            print(f"Export : contours indisponibles ({e})")
    com_cells, cell_com = {}, {}
    for c in cities:
        g = geoms.get(c['code'])
        if g is None or g.is_empty: continue
        cc = commune_cells(g, dlat); com_cells[c['code']] = cc
        for cell in cc:
            if cell in first_cell and cell not in cell_com: cell_com[cell] = c['code']
    name_of = {c['code']: c['name'] for c in cities}
    first_com = {c['code']: c['stats'].get('first') for c in cities}

    # --- Lieux débloqués ---
    lieux_rows, lieux_par_jour = [], defaultdict(list)
    try:
        base = _lieux_base() if activities else {'deps': []}
        for dep in base['deps']:
            d = lieux.departement(dep)
            if not d: continue
            pris = _lieux_pris(base, dep)
            for i, date in pris.items():
                r = d['lieux'][i]
                lieux_rows.append([r[6], lieux.CATEGORIES.get(r[4], (r[4],))[0], 'oui' if r[5] else 'non',
                                   d['communes'].get(r[7], ''), ZONES.get(dep, dep), _d_fr(date),
                                   _fr(r[1], 5), _fr(r[2], 5), _wiki_url(r[8])])
                lieux_par_jour[date].append(r[6])
    except Exception as e:
        print(f"Export : lieux indisponibles ({e})")
    lieux_rows.sort(key=lambda r: (r[5][6:] + r[5][3:5] + r[5][:2], r[0]))

    # ============ Photos du jour ============
    files['communes.csv'] = _csv([[c['name'], c['code'], ZONES.get(c['dep'], c['dep']), _fr(c['stats']['percent'], 1),
                                   c['stats']['blocks'], c['stats']['total_blocks'], _fr(c['stats'].get('km', 0), 1),
                                   c['stats'].get('activities', 0), _d_fr(c['stats'].get('first')), _d_fr(c['stats'].get('last'))]
                                  for c in sorted(cities, key=lambda c: c['stats']['percent'], reverse=True)],
                                 ['Commune', 'Code', 'Département ou province', '% exploré', 'Blocs explorés', 'Blocs au total',
                                  'Km dans la commune', 'Sorties', 'Première sortie', 'Dernière sortie'])
    files['departements.csv'] = _csv([[d['name'], d['code'], d['visited'], d['total'], _fr(d['percent'], 1), d['at100'], d['over50']]
                                      for d in data.get('departements', [])],
                                     ['Département ou province', 'Code', 'Communes visitées', 'Communes au total', '% des communes visitées',
                                      'Communes à 100 %', 'Communes à 50 % ou plus'])
    files['lieux.csv'] = _csv(lieux_rows, ['Lieu', 'Catégorie', 'Monument historique', 'Commune', 'Département ou province',
                                           'Date de déblocage', 'Latitude', 'Longitude', 'Wikipédia ou Wikidata'])
    sp = defaultdict(lambda: {"n": 0, "km": 0.0})
    for x in acts: sp[x['a']['type']]['n'] += 1; sp[x['a']['type']]['km'] += x['km']
    files['sports.csv'] = _csv([[SPORT_TRANSLATIONS.get(k, k), v['n'], _fr(v['km'], 1), len(sport_seen[k]),
                                 len({cell_com[c] for c in sport_seen[k] if c in cell_com})]
                                for k, v in sorted(sp.items(), key=lambda kv: kv[1]['n'], reverse=True)],
                               ['Sport', 'Sorties', 'Km', 'Blocs parcourus', 'Communes visitées'])

    # ============ Évolution ============
    mois = []
    if acts:
        k, fin = acts[0]['d'][:7], f"{today:%Y-%m}"
        while k <= fin: mois.append(k); k = _mois_suivant(k)
    par_mois = defaultdict(lambda: {"n": 0, "km": 0.0, "new": 0})
    par_mois_sport = defaultdict(lambda: {"n": 0, "km": 0.0, "new": 0})
    for x in acts:
        m = x['d'][:7]; s = x['a']['type']
        par_mois[m]['n'] += 1; par_mois[m]['km'] += x['km']; par_mois[m]['new'] += x['new']
        ms = par_mois_sport[(m, s)]; ms['n'] += 1; ms['km'] += x['km']; ms['new'] += x['new_sport']
    com_mois = defaultdict(int)
    for code, f in first_com.items():
        if f: com_mois[f[:7]] += 1
    lieux_mois = defaultdict(int)
    for date, noms in lieux_par_jour.items(): lieux_mois[date[:7]] += len(noms)
    rows, cb, cc, cl = [], 0, 0, 0
    for m in mois:
        p = par_mois[m]; cb += p['new']; cc += com_mois[m]; cl += lieux_mois[m]
        rows.append([m, p['n'], _fr(p['km'], 1), p['new'], cb, com_mois[m], cc, lieux_mois[m], cl])
    files['evolution_mensuelle.csv'] = _csv(rows, ['Mois', 'Sorties', 'Km', 'Nouveaux blocs', 'Blocs cumulés',
                                                   'Nouvelles communes', 'Communes cumulées', 'Lieux débloqués', 'Lieux cumulés'])
    files['evolution_par_sport.csv'] = _csv([[m, SPORT_TRANSLATIONS.get(s, s), v['n'], _fr(v['km'], 1), v['new']]
                                             for (m, s), v in sorted(par_mois_sport.items())],
                                            ['Mois', 'Sport', 'Sorties', 'Km', 'Nouveaux blocs pour ce sport'])
    totals = dep_totals()
    rows = []
    for dep in sorted({c['dep'] for c in cities if c.get('dep')}):
        firsts = sorted(f[:7] for code, f in first_com.items() if f and dep_of(code) == dep)
        if not firsts: continue
        total = max(totals.get(dep, 0), len(firsts))
        n = 0
        for m in mois:
            if m < firsts[0]: continue
            n = sum(1 for f in firsts if f <= m)
            rows.append([m, ZONES.get(dep, dep), dep, n, total, _fr(n / total * 100, 1)])
    files['evolution_departements.csv'] = _csv(rows, ['Mois', 'Département ou province', 'Code', 'Communes visitées (cumul)',
                                                      'Communes au total', '% des communes visitées'])

    # % par commune, fin de chaque mois (communes explorées à 5 % ou plus)
    cell_mois = {c: d[:7] for c, d in first_cell.items()}
    rows, cent_pour_cent = [], []
    for c in sorted(cities, key=lambda c: c['stats']['percent'], reverse=True):
        if c['stats']['percent'] < EXPORT_MIN_PCT or c['code'] not in com_cells: continue
        allc = com_cells[c['code']]
        try:
            hors = set(acces.filtre_inaccessibles(acces.keys_of_cells(allc, dlat), c['dep'], grid_m, profil).tolist()) if allc else set()
        except Exception:
            hors = set()
        vus_par_mois = defaultdict(set)
        for cell in allc:
            if cell in cell_mois: vus_par_mois[cell_mois[cell]].add(cell)
        if not vus_par_mois: continue
        vus, n_hors_vus, atteint = set(), 0, None
        for m in mois:
            if m < min(vus_par_mois): continue
            neufs = vus_par_mois.get(m, set())
            if neufs and hors:
                n_hors_vus += sum(1 for k in acces.keys_of_cells(neufs, dlat).tolist() if k in hors)
            vus |= neufs
            total = max(len(vus), len(allc) - (len(hors) - n_hors_vus))
            pct = min(100.0, len(vus) / max(1, total) * 100)
            rows.append([m, c['name'], c['code'], _fr(pct, 1), len(vus), total])
            if pct >= 100 and not atteint: atteint = m
        if atteint: cent_pour_cent.append((atteint, c['name']))
    files['evolution_communes.csv'] = _csv(rows, ['Mois', 'Commune', 'Code INSEE', '% exploré en fin de mois', 'Blocs explorés', 'Blocs au total'])

    # Résumé annuel : global puis par sport, écart avec l'année précédente
    annees = sorted({x['d'][:4] for x in acts})
    def bilan(sel):
        out = {}
        for y in annees:
            xs = [x for x in acts if x['d'][:4] == y and (sel is None or x['a']['type'] == sel)]
            out[y] = {"n": len(xs), "km": sum(x['km'] for x in xs),
                      "new": sum(x['new'] if sel is None else x['new_sport'] for x in xs)}
        return out
    def ecart(cur, prev):
        return '' if not prev else _fr((cur - prev) / prev * 100, 0)
    rows = []
    g = bilan(None)
    for i, y in enumerate(annees):
        p = g[annees[i - 1]] if i else None
        nc = sum(1 for f in first_com.values() if f and f[:4] == y)
        nl = sum(len(v) for k, v in lieux_par_jour.items() if k[:4] == y)
        rows.append([y, 'Tous', g[y]['n'], _fr(g[y]['km'], 1), g[y]['new'], nc, nl,
                     '' if not p else g[y]['n'] - p['n'], ecart(g[y]['km'], p and p['km']), ecart(g[y]['new'], p and p['new'])])
    for s in sorted(sp, key=lambda k: sp[k]['n'], reverse=True):
        b = bilan(s)
        for i, y in enumerate(annees):
            if not b[y]['n']: continue
            p = b[annees[i - 1]] if i else None
            rows.append([y, SPORT_TRANSLATIONS.get(s, s), b[y]['n'], _fr(b[y]['km'], 1), b[y]['new'], '', '',
                         '' if not p or not p['n'] else b[y]['n'] - p['n'], ecart(b[y]['km'], p and p['km']), ecart(b[y]['new'], p and p['new'])])
    files['resume_annuel.csv'] = _csv(rows, ['Année', 'Sport', 'Sorties', 'Km', 'Nouveaux blocs', 'Nouvelles communes',
                                             'Lieux débloqués', 'Écart sorties', 'Écart km (%)', 'Écart nouveaux blocs (%)'])

    # ============ Détail par sortie ============
    files['sorties.csv'] = _csv([[_d_fr(x['d'][:10]), x['d'][11:16], SPORT_TRANSLATIONS.get(x['a']['type'], x['a']['type']), _fr(x['km'], 2),
                                  x['new'], ' | '.join(sorted({name_of[cell_com[c]] for c in x['cells'] if c in cell_com})),
                                  ' | '.join(lieux_par_jour.get(x['d'][:10], []))] for x in reversed(acts)],
                                ['Date', 'Heure', 'Sport', 'Km', 'Nouveaux blocs', 'Communes traversées', 'Lieux débloqués ce jour-là'])

    # ============ Records ============
    rec = []
    if acts:
        b = max(acts, key=lambda x: x['new'])
        rec.append(['Sortie avec le plus de nouveaux blocs', b['new'], _d_fr(b['d'][:10]), f"{SPORT_TRANSLATIONS.get(b['a']['type'], b['a']['type'])}, {_fr(b['km'], 1)} km"])
        l = max(acts, key=lambda x: x['km'])
        rec.append(['Plus longue sortie (km)', _fr(l['km'], 1), _d_fr(l['d'][:10]), SPORT_TRANSLATIONS.get(l['a']['type'], l['a']['type'])])
        mm = max(mois, key=lambda m: par_mois[m]['new'])
        rec.append(['Mois avec le plus de nouveaux blocs', par_mois[mm]['new'], mm, ''])
        yy = max(annees, key=lambda y: g[y]['n'])
        rec.append(["Année avec le plus de sorties", g[yy]['n'], yy, ''])
        semaines = sorted({x['dt'].isocalendar()[:2] for x in acts})
        best, run, start, best_start = 0, 0, None, None
        prev = None
        for wk in semaines:
            d0 = datetime.fromisocalendar(wk[0], wk[1], 1)
            run = run + 1 if prev and (d0 - prev).days == 7 else 1
            if run == 1: start = d0
            if run > best: best, best_start = run, start
            prev = d0
        rec.append(['Plus longue série de semaines avec au moins une sortie', best, f"à partir du {best_start:%d/%m/%Y}" if best_start else '', ''])
        if cent_pour_cent:
            m, n = min(cent_pour_cent)
            rec.append(['Première commune explorée à 100 %', n, m, ''])
        zones = _zones(set(first_cell), dlat)
        if zones and geoms:
            z = zones[0]; zlat = sum(c[0] for c in z) / len(z); zlon = sum(c[1] for c in z) / len(z)
            def dist(code):
                ct = geoms[code].centroid
                return math.hypot((ct.x - zlat) * 111.32, (ct.y - zlon) * 111.32 * math.cos(math.radians(zlat)))
            far = max(geoms, key=dist)
            rec.append(['Commune explorée la plus éloignée de votre zone principale', name_of.get(far, far), '', f"{_fr(dist(far), 0)} km"])
    files['records.csv'] = _csv(rec, ['Record', 'Valeur', 'Date', 'Détail'])

    # ============ Habitudes ============
    rows = []
    for y in annees:
        xs = [x for x in acts if x['d'][:4] == y]
        for h in range(24):
            n = sum(1 for x in xs if x['dt'].hour == h)
            if n: rows.append([y, 'Heure de départ', f"{h} h", n])
        for j in range(7):
            n = sum(1 for x in xs if x['dt'].weekday() == j)
            if n: rows.append([y, 'Jour de la semaine', JOURS_FR[j], n])
    files['habitudes.csv'] = _csv(rows, ['Année', 'Type', 'Valeur', 'Sorties'])

    # ============ Cartes (GeoJSON) ============
    feats = []
    for (la, lo), d in sorted(first_cell.items(), key=lambda kv: kv[1]):
        dl = _dlon(la, dlat); h, w = dlat / 2, dl / 2
        ring = [[round(lo - w, 6), round(la - h, 6)], [round(lo + w, 6), round(la - h, 6)], [round(lo + w, 6), round(la + h, 6)],
                [round(lo - w, 6), round(la + h, 6)], [round(lo - w, 6), round(la - h, 6)]]
        feats.append({"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [ring]},
                      "properties": {"premier_passage": d, "sports": ', '.join(sorted(SPORT_TRANSLATIONS.get(s, s) for s in cell_sports[(la, lo)]))}})
    files['blocs.geojson'] = json.dumps({"type": "FeatureCollection", "features": feats}, ensure_ascii=False, separators=(',', ':'))
    feats = []
    for c in cities:
        gg = geoms.get(c['code'])
        if gg is None: continue
        simp = shp_transform(lambda x, y, z=None: (round(y, 5), round(x, 5)), gg.simplify(0.0002, preserve_topology=True))
        feats.append({"type": "Feature", "geometry": simp.__geo_interface__,
                      "properties": {"nom": c['name'], "code_insee": c['code'], "departement": ZONES.get(c['dep'], c['dep']),
                                     "pourcentage": c['stats']['percent'], "blocs": c['stats']['blocks'], "blocs_total": c['stats']['total_blocks']}})
    files['communes.geojson'] = json.dumps({"type": "FeatureCollection", "features": feats}, ensure_ascii=False, separators=(',', ':'))

    # ============ Mon compte (droit d'accès RGPD) ============
    rows = [['Identifiant Strava', session.get('athlete_id', '')]]
    if DB_URL and session.get('athlete_id'):
        try:
            with _engine().connect() as conn:
                u = conn.execute(text("""SELECT first_name, last_name, name_at, first_login_date, last_login_date, login_count,
                                                cgu_version, cgu_accepted_at, full_sync_at
                                         FROM strava_users WHERE athlete_id = :a"""), {"a": session['athlete_id']}).mappings().first()
                n_cache = conn.execute(text("SELECT COUNT(*) FROM activities WHERE athlete_id = :a"), {"a": session['athlete_id']}).scalar()
            if u:
                rows += [['Prénom (copie Strava, 7 jours au plus)', u['first_name'] or ''], ['Nom (copie Strava, 7 jours au plus)', u['last_name'] or ''],
                         ['Nom mis à jour le', _dt_fr(u['name_at'])], ['Première connexion', _dt_fr(u['first_login_date'])],
                         ['Dernière connexion', _dt_fr(u['last_login_date'])], ['Nombre de connexions', u['login_count'] or 0],
                         ['Version des CGU acceptée', u['cgu_version'] or ''], ['CGU acceptées le', _dt_fr(u['cgu_accepted_at'])],
                         ['Dernière synchronisation complète avec Strava', _dt_fr(u['full_sync_at'])],
                         ['Sorties gardées en cache (47 heures au plus)', n_cache or 0]]
        except Exception as e:
            print(f"Export : compte indisponible ({e})")
    rows.append(["Jetons d'accès Strava", 'Enregistrés pour la connexion, non exportés (ce sont des secrets)'])
    # Mesure d'usage (droit d'accès) : le résumé du compte et une ligne par jour d'usage
    usage_rows = []
    if DB_URL and session.get('athlete_id'):
        try:
            with _engine().connect() as conn:
                pu = conn.execute(text("""SELECT refus, premiere_visite, sessions, jours_actifs, actif_s, referent, appareil, os, pwa
                                          FROM usage_profils WHERE athlete_id = :a"""), {"a": session['athlete_id']}).mappings().first()
                jd = conn.execute(text("""SELECT jour, sessions, actif_s, pages, compteurs FROM usage_jours
                                          WHERE athlete_id = :a ORDER BY jour"""), {"a": session['athlete_id']}).mappings().all()
            if (pu and pu['refus']) or session.get('suivi_off'):
                rows.append(["Mesure d'usage", 'Désactivée'])
            else:
                rows.append(["Mesure d'usage", 'Activée (désactivable sur la page Confidentialité)'])
                if pu:
                    rows += [["Première visite mesurée", _dt_fr(pu['premiere_visite'])], ['Sessions mesurées', pu['sessions'] or 0],
                             ["Jours d'usage", pu['jours_actifs'] or 0], ['Temps actif total (minutes)', round((pu['actif_s'] or 0) / 60)],
                             ["Site d'où vous venez (première visite)", pu['referent'] or 'direct ou inconnu'],
                             ['Dernier appareil', ' · '.join(_USAGE_LBL.get(x, x) for x in (pu['appareil'], pu['os']) if x)],
                             ["Appli installée utilisée", 'oui' if pu['pwa'] else 'non']]
            for r in jd:
                c = r['compteurs'] or {}
                usage_rows.append([r['jour'].strftime('%d/%m/%Y'), r['sessions'], str(round((r['actif_s'] or 0) / 60, 1)).replace('.', ','), r['pages'],
                                   ', '.join(f"{k} {v}" for k, v in sorted(c.items()) if not k.startswith('temps_'))])
        except Exception as e:
            if 'does not exist' not in str(e): print(f"Export : mesure d'usage indisponible ({e})")
    files['mon_compte.csv'] = _csv(rows, ['Information', 'Valeur'])
    if usage_rows:
        files['mon_usage.csv'] = _csv(usage_rows, ['Jour', 'Sessions', 'Temps actif (minutes)', 'Pages vues', 'Actions du jour'])

    files['lisez-moi.txt'] = EXPORT_LISEZ_MOI.format(date=today.strftime('%d/%m/%Y'), pct=EXPORT_MIN_PCT,
                                                        maxc='' if _communes_ready(250) else f'\n  ({MAX_COMMUNES} communes au plus)')
    return files

EXPORT_LISEZ_MOI = """Unlock · vos chiffres au {date}
==============================

Ce dossier contient uniquement vos chiffres, calculés par Unlock à partir de vos sorties Strava.
Les traces GPS et le détail Strava de vos activités n'y sont pas. Strava propose son propre export
(Paramètres du compte > Mon compte > Télécharger ou supprimer votre compte).

Fichiers CSV : séparateur point-virgule, virgule décimale, encodage UTF-8. Ils s'ouvrent dans Excel,
LibreOffice ou Numbers. Blocs de 250 m, comme la carte par défaut.

À la date du téléchargement
- mon_compte.csv : ce qu'Unlock enregistre sur vous (droit d'accès RGPD).
- mon_usage.csv : votre utilisation de l'appli jour par jour (mesure d'usage, si elle est activée).
- communes.csv : chaque commune visitée, % exploré, blocs, km dans la commune, première et dernière sortie{maxc}.
- departements.csv : part des communes visitées par département.
- lieux.csv : lieux débloqués (monuments, points de vue...), avec la date de déblocage.
- sports.csv : sorties, km, blocs parcourus et communes visitées par sport.
- records.csv : vos records personnels.

Dans le temps
- evolution_mensuelle.csv : chaque mois, sorties, km, nouveaux blocs, communes et lieux, avec les cumuls.
- evolution_par_sport.csv : la même chose par sport. Un bloc parcouru en course puis à vélo compte comme
  nouveau pour chacun des deux sports. L'addition des sports dépasse donc le total.
- evolution_departements.csv : communes visitées par département, mois après mois.
- evolution_communes.csv : % exploré en fin de mois, pour les communes explorées à {pct} % ou plus.
- resume_annuel.csv : chaque année, au total puis par sport, avec l'écart sur l'année précédente.
- habitudes.csv : heures et jours de départ de vos sorties, année par année.

Détail
- sorties.csv : chaque sortie avec ses nouveaux blocs, les communes traversées et les lieux débloqués ce jour-là.

Cartes (GeoJSON, à ouvrir dans uMap, QGIS ou Google My Maps)
- blocs.geojson : vos blocs explorés, avec la date du premier passage et les sports.
- communes.geojson : le contour de vos communes avec leur pourcentage.
Ces deux cartes montrent précisément où vous vous déplacez, notamment autour de chez vous.
Réfléchissez avant de les partager.

Sources. Vos sorties Strava (via l'API Strava). Contours des communes et lieux © contributeurs OpenStreetMap (ODbL).
"""

@app.route('/api/export')
def api_export():
    """Télécharge un zip avec tous les chiffres de l'utilisateur connecté (et seulement les siens)."""
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    try:
        files = compute_export()
    except Exception as e:
        print(f"Export impossible : {e}")
        return jsonify({"error": "Export indisponible"}), 500
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for name, content in files.items():
            z.writestr(name, content.encode('utf-8'))
    name = f"unlock-chiffres-{_today_paris():%Y-%m-%d}.zip"
    resp = make_response(buf.getvalue())
    resp.headers['Content-Type'] = 'application/zip'
    resp.headers['Content-Disposition'] = f'attachment; filename="{name}"'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


# ============================================================
# 20. DEVINE LA COMMUNE (défi du jour)
# ============================================================
# Une des communes de l'utilisateur chaque jour, à reconnaître à sa forme. Un seul essai.
# Seules les communes explorées à 5 % ou plus jouent (forme, suggestions de réponse).
# Le contour seul s'affiche ; l'indice ajoute les blocs de l'utilisateur sur la forme.
# Toutes les communes passent une fois avant de revenir, puis les ratées reviennent en premier.
# Une commune qui atteint 5 % après la première partie passe en priorité.
# Pour une réponse immédiate, la page reçoit d'avance tout ce qu'il faut pour afficher le résultat,
# sauf la commune à trouver : la réponse du serveur ne fait qu'une mise à jour en base.
# Enregistré (table devine_parties, migrations/2026-11-06_devine.sql), pour l'utilisateur seul :
# la commune du jour, la réponse et le résultat. Effacé avec son compte.
import random as _random
DEVINE_MIN = 5                      # communes nécessaires pour jouer
DEVINE_PCT = 5                      # % exploré minimum d'une commune pour jouer
JOURS_COURTS = ['L', 'M', 'M', 'J', 'V', 'S', 'D']

def _devine_dep(code):
    d = dep_of(code)
    return {"dep": d, "dep_name": ZONES.get(d, d), "kind": zone_kind(d), "pays": pays_of(d)}

def _devine_pool():
    """Communes de l'utilisateur explorées à 5 % ou plus : {code: stats + nom}."""
    data = _activities_data('all', 'all', 250)
    return {c['code']: {**c['stats'], 'name': c['name']} for c in data.get('top_municipalities', [])
            if c.get('code') and c['stats'].get('blocks') and float(c['stats'].get('percent') or 0) >= DEVINE_PCT}

def _devine_nom(code, pool):
    if code in pool: return pool[code]['name']
    try:
        nom, _ = _commune_geom(code)
        return nom or code
    except Exception:
        return code

def _devine_parties(aid):
    with _engine().connect() as conn:
        rows = conn.execute(text("""SELECT jour, code_insee, raison, indice, reponse, trouve
                                    FROM devine_parties WHERE athlete_id = :a ORDER BY jour"""), {"a": aid}).fetchall()
    return [{"jour": r.jour, "code": r.code_insee, "raison": r.raison, "indice": bool(r.indice),
             "reponse": r.reponse, "trouve": r.trouve} for r in rows]

def _devine_cycles(rows, pool):
    """Parcourt l'historique dans l'ordre. Renvoie les communes déjà passées depuis le dernier passage complet,
    les parties de ce passage en cours, la dernière erreur de chaque commune (jour, réponse)
    et le dernier passage complet (jour de fin, parties)."""
    vues, cycle, fin, rates = set(), [], None, {}
    for r in rows:
        if r['trouve']: rates.pop(r['code'], None)
        else: rates[r['code']] = (r['jour'], r['reponse'])   # pas de réponse ce jour-là = ratée
        vues.add(r['code']); cycle.append(r)
        if pool and set(pool) <= vues:
            fin = (r['jour'], cycle); vues, cycle = set(), []
    return vues, cycle, rates, fin

def _devine_choisir(aid, today, rows, pool):
    """Commune du jour : nouvelle commune, sinon ratée au passage précédent, sinon au hasard parmi celles pas encore passées."""
    vues, _, rates, _ = _devine_cycles(rows, pool)
    restantes = sorted(c for c in pool if c not in vues) or sorted(pool)
    jouees = {r['code'] for r in rows}
    if rows:
        debut = rows[0]['jour'].isoformat()
        nouvelles = [c for c in restantes if c not in jouees and (pool[c].get('first') or '') >= debut]
        if nouvelles:
            return max(nouvelles, key=lambda c: (pool[c].get('first') or '', c)), 'nouvelle'
    ratees = [c for c in restantes if c in rates]
    if ratees:
        return min(ratees, key=lambda c: (rates[c][0], c)), 'seconde'
    return _random.Random(f"{aid}-{today.isoformat()}").choice(restantes), None

def _date_fr(d, today=None):
    if today is not None:
        if d == today: return "aujourd'hui"
        if d == today - timedelta(days=1): return 'hier'
    return f"le {d.day}{'er' if d.day == 1 else ''} {MOIS_FR[d.month - 1]}"

def _devine_forme(code):
    """Contour simplifié de la commune (toutes ses parties), en (lat, lon)."""
    with _engine().connect() as conn:
        g = conn.execute(text("""SELECT ST_AsGeoJSON(ST_SimplifyPreserveTopology(geometry, 0.0002), 5)
                                 FROM communes WHERE code_insee = :c LIMIT 1"""), {"c": code}).scalar()
    return _rings_latlon(g) if g else []

def _devine_blocs(code):
    """Blocs de 250 m explorés par l'utilisateur dans la commune (centres en lat, lon)."""
    _, geom = _commune_geom(code)
    if geom is None: return []
    dlat = 250 / 111320
    mine = {(round(c[0], 6), round(c[1], 6)) for c in _activities_data('all', 'all', 250).get('grid_cells', [])}
    return sorted([la, lo] for la, lo in commune_cells(geom, dlat) & mine)

def _pct_fr(p):
    p = float(p or 0)
    return (f"{p:.1f}".replace('.', ',') if 0 < p < 10 and round(p) != p else str(int(round(p)))) + ' %'

def _devine_series(rows):
    """Plus longue suite de jours consécutifs réussis."""
    best, cur, prev = 0, 0, None
    for r in rows:
        if r['trouve']:
            cur = cur + 1 if (prev is not None and cur and r['jour'] - prev == timedelta(days=1)) else 1
        else:
            cur = 0
        prev = r['jour']; best = max(best, cur)
    return best

def devine_etat():
    """État complet du défi du jour pour l'utilisateur connecté (crée la partie du jour si besoin)."""
    indispo = {"state": "error", "message": "Le défi n'est pas disponible pour le moment."}
    aid = session.get('athlete_id')
    if not (DB_URL and aid): return indispo
    today = _today_paris()
    pool = _devine_pool()
    try:
        rows = _devine_parties(aid)
    except Exception as e:
        print(f"Devine (migration 2026-11-06_devine.sql faite ?) : {e}")
        return indispo
    du_jour = next((r for r in rows if r['jour'] == today), None)
    if du_jour is None:
        if len(pool) < DEVINE_MIN:
            session['devine_lock'] = [len(pool), today.isoformat()]
            return {"state": "locked", "explored": len(pool), "needed": DEVINE_MIN, "pct": DEVINE_PCT}
        code, raison = _devine_choisir(aid, today, rows, pool)
        with _engine().begin() as conn:
            conn.execute(text("""INSERT INTO devine_parties (athlete_id, jour, code_insee, raison)
                                 VALUES (:a, :j, :c, :r) ON CONFLICT (athlete_id, jour) DO NOTHING"""),
                         {"a": aid, "j": today, "c": code, "r": raison})
        rows = _devine_parties(aid)
        du_jour = next((r for r in rows if r['jour'] == today), None)
        if du_jour is None: return indispo
    session.pop('devine_lock', None)
    repondu = du_jour['trouve'] is not None
    if repondu: session['devine_fait'] = today.isoformat()
    avant = [r for r in rows if r['jour'] < today]

    # Série : jours consécutifs réussis jusqu'à aujourd'hui (ou hier tant que la partie du jour n'est pas jouée)
    res = {r['jour']: r['trouve'] for r in rows}
    def serie_depuis(d):
        n = 0
        while res.get(d) is True: n += 1; d -= timedelta(days=1)
        return n
    serie = serie_depuis(today) if repondu else serie_depuis(today - timedelta(days=1))
    jouees = rows if repondu else avant
    reussies = sum(1 for r in jouees if r['trouve'])
    trouvees_set = {r['code'] for r in rows if r['trouve']}
    lundi = today - timedelta(days=today.weekday())
    semaine = []
    for i in range(7):
        d = lundi + timedelta(days=i)
        if d > today: s = 'futur'
        elif d in res and res[d] is not None: s = 'ok' if res[d] else 'ko'
        elif d == today: s = 'jour'
        elif d in res: s = 'ko'
        else: s = ''
        semaine.append({"d": JOURS_COURTS[i], "s": s, "today": d == today})
    now = datetime.now(PARIS)
    minuit = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=PARIS)

    code = du_jour['code']
    out = {"state": "result" if repondu else "question", "pct_min": DEVINE_PCT,
           "date_label": f"Défi du {today.day}{'er' if today.day == 1 else ''} {MOIS_FR[today.month - 1]}",
           "serie": serie, "serie_best": max(_devine_series(rows), serie),
           "trouvees": len(trouvees_set & set(pool)), "total": len(pool),
           "reussite": round(100 * reussies / len(jouees)) if jouees else None,
           "week": semaine, "seconds_left": max(60, int((minuit - now).total_seconds())),
           "shape": _devine_forme(code), "blocks": _devine_blocs(code), "indice": du_jour['indice'],
           "raison": None, "note": None}
    if not repondu:
        # De quoi afficher le résultat sans attendre : les communes possibles (suggestions et chiffres)
        # et ce qui change selon la réponse. La commune à trouver n'y est pas désignée.
        out["choices"] = sorted(({"code": c, "name": s['name'], **_devine_dep(c), "pct": _pct_fr(s.get('percent')),
                                  "b": s.get('blocks'), "t": s.get('total_blocks')} for c, s in pool.items()),
                                key=lambda x: lieux._norm(x['name']))
        vues, cycle, _, _ = _devine_cycles(avant, pool)
        fin = bool(pool) and set(pool) <= (vues | {code})
        out["after"] = {"deja": code in trouvees_set, "reussies": reussies, "jouees": len(avant),
                        "best_avant": _devine_series(avant),
                        "cycle": {"trouvees": sum(1 for r in cycle if r['trouve']),
                                  "ratees": sum(1 for r in cycle if not r['trouve'])} if fin else None}
        if du_jour['raison'] == 'nouvelle':
            first = (pool.get(code) or {}).get('first')
            try: quand = _date_fr(datetime.strptime(first, '%Y-%m-%d').date(), today)
            except Exception: quand = None
            out["raison"] = {"kind": "nouvelle", "text": "Nouvelle commune" + (f", explorée {quand}" if quand else "")}
        elif du_jour['raison'] == 'seconde':
            _, _, rates, _ = _devine_cycles(avant, pool)
            jr, rep = rates.get(code, (None, None))
            out["raison"] = {"kind": "seconde", "text": "Seconde chance" + (f", ratée {_date_fr(jr, today)}" if jr else "")}
            if rep and rep != code: out["note"] = f"Vous l'aviez confondue avec {_devine_nom(rep, pool)}."
    else:
        st = pool.get(code) or {}
        rep = du_jour['reponse']
        out["result"] = {"trouve": bool(du_jour['trouve']), "code": code, "name": _devine_nom(code, pool), **_devine_dep(code),
                         "reponse": _devine_nom(rep, pool) if rep else None,
                         "pct": _pct_fr(st.get('percent')) if st else None,
                         "blocks_n": st.get('blocks'), "blocks_total": st.get('total_blocks')}
        # Ce jour-là, toutes les communes sont passées : bilan du passage
        _, _, _, fin = _devine_cycles(rows, pool)
        if fin and fin[0] == today:
            ok = sum(1 for r in fin[1] if r['trouve'])
            out["cycle"] = {"trouvees": ok, "ratees": len(fin[1]) - ok}
    return out

def _devine_csrf_ok():
    return bool(session.get('csrf')) and request.headers.get('X-CSRF-Token') == session.get('csrf')

@app.route('/devine')
def devine_page():
    if _require_login(): return redirect(url_for('login_page'))
    return render_template('devine.html', active='devine', devine_pct=DEVINE_PCT, devine_min=DEVINE_MIN)

@app.route('/api/devine')
def api_devine():
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    try:
        resp = jsonify(devine_etat())
    except Exception as e:
        print(f"Devine : {e}")
        return jsonify({"state": "error", "message": "Le défi n'est pas disponible pour le moment."}), 500
    resp.headers['Cache-Control'] = 'no-store'
    return resp

@app.route('/api/devine/indice', methods=['POST'])
def api_devine_indice():
    """Note l'usage de l'indice (les blocs sont déjà sur la page)."""
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    if not _devine_csrf_ok(): return jsonify({"error": "Session expirée, rechargez la page."}), 400
    aid = session.get('athlete_id')
    if not (DB_URL and aid): return jsonify({"error": "Indice indisponible, réessayez."}), 503
    try:
        with _engine().begin() as conn:
            conn.execute(text("UPDATE devine_parties SET indice = true WHERE athlete_id = :a AND jour = :j AND trouve IS NULL"),
                         {"a": aid, "j": _today_paris()})
        return jsonify({"ok": True})
    except Exception as e:
        print(f"Devine indice : {e}")
        return jsonify({"error": "Indice indisponible, réessayez."}), 500

@app.route('/api/devine/repondre', methods=['POST'])
def api_devine_repondre():
    """Enregistre la réponse du jour en une requête et renvoie la commune à trouver. Un seul essai."""
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    if not _devine_csrf_ok(): return jsonify({"error": "Session expirée, rechargez la page."}), 400
    code = str((request.get_json(silent=True) or {}).get('code') or '')
    if not re.fullmatch(COMMUNE_RE, code): return jsonify({"error": "Choisissez une commune dans la liste."}), 400
    aid, today = session.get('athlete_id'), _today_paris()
    if not (DB_URL and aid): return jsonify({"error": "Réponse non enregistrée, réessayez."}), 503
    try:
        with _engine().begin() as conn:
            r = conn.execute(text("""UPDATE devine_parties SET reponse = :c, trouve = (code_insee = :c), answered_at = NOW()
                                     WHERE athlete_id = :a AND jour = :j AND trouve IS NULL
                                     RETURNING code_insee, trouve"""), {"c": code, "a": aid, "j": today}).fetchone()
        if r is None:   # déjà répondu (autre onglet) ou défi d'un autre jour : la page se recharge
            return jsonify({"reload": True})
        session['devine_fait'] = today.isoformat()
        return jsonify({"code": r.code_insee, "trouve": bool(r.trouve)})
    except Exception as e:
        print(f"Devine réponse : {e}")
        return jsonify({"error": "Réponse non enregistrée, réessayez."}), 500

def devine_menu():
    """Ligne du menu : défi prêt (avec un point), déjà joué aujourd'hui, ou bloqué (moins de 5 communes)."""
    if 'access_token' not in session: return None
    today = _today_paris().isoformat()
    lock = session.get('devine_lock')   # [communes, jour] : revérifié chaque jour sur la page du jeu
    if isinstance(lock, list) and len(lock) == 2 and lock[1] == today:
        return {"lock": True, "sub": f"Dès {DEVINE_MIN} communes à {DEVINE_PCT} % ({lock[0]} sur {DEVINE_MIN})"}
    if session.get('devine_fait') == today:
        return {"done": True, "sub": "Défi du jour terminé, à demain"}
    return {"ready": True, "sub": "Le défi du jour est prêt"}


# ============================================================
# 21. MESURE D'USAGE (comportement dans l'appli)
# ============================================================
# Ce que les gens font dans Unlock : pages vues, temps actif, appareil, PWA ou site, actions clés.
# Jamais de donnée Strava (ni km, ni commune, ni activité) : les analyses entre utilisateurs
# ne portent que sur l'usage de l'appli. L'administrateur n'est jamais enregistré.
# Migration : migrations/2026-11-14_usage.sql. Sans elle, rien n'est enregistré et l'appli marche normalement.
USAGE_ENABLED = os.getenv('USAGE_TRACKING', 'true').lower() != 'false'
USAGE_RAW_DAYS = 90        # événements bruts
USAGE_KEEP_DAYS = 760      # sessions, jours et profils détachés : 25 mois (recommandation CNIL)
USAGE_PAGES = {'carte', 'lieux', 'timelapse', 'story', 'stats', 'devine', 'annee', 'cgu', 'confidentialite', 'mentions', 'autre'}
USAGE_EVENTS = {
    'vue', 'fenetre', 'synchro', 'historique',
    'pwa_propose', 'pwa_clic', 'pwa_installee', 'pwa_refusee', 'pwa_guide_ios',
    'export_csv', 'export_echec', 'soutenir_clic', 'contact_clic', 'copier_id', 'deconnexion_clic',
    'story_format', 'story_theme', 'story_fond', 'story_affichage', 'story_sport', 'story_blocs', 'story_commune', 'story_zoom',
    'story_telecharge', 'story_partage', 'story_partage_annule', 'story_partage_echec',
    'carte_commune', 'carte_departement', 'carte_filtre', 'carte_mode', 'carte_recherche', 'carte_tri', 'carte_panneau',
    'timelapse_lance', 'timelapse_progression', 'timelapse_vitesse', 'timelapse_commune',
    'stats_filtre', 'stats_tri', 'stats_progression', 'stats_plus', 'stats_unite',
    'lieux_recherche', 'lieux_fiche', 'lieux_onglet', 'lieux_departement', 'lieux_filtre', 'lieux_bulle',
    'annee_ecran', 'annee_telecharge', 'annee_partage', 'annee_theme',
    'devine_indice', 'devine_reponse',
    'signature_carte', 'signature_reglage',
    'erreur_js', 'erreur_api', 'api_lente',
}
# Pas de « première fois » pour ces événements (bruit technique)
USAGE_NO_FIRST = {'fenetre', 'synchro', 'story_zoom', 'erreur_js', 'erreur_api', 'api_lente', 'timelapse_progression', 'annee_ecran'}
USAGE_DEVICES = {'telephone', 'tablette', 'ordinateur'}
USAGE_OS = {'ios', 'android', 'windows', 'macos', 'linux', 'chromeos', 'autre'}
USAGE_BROWSERS = {'safari', 'chrome', 'firefox', 'edge', 'samsung', 'opera', 'instagram', 'facebook', 'autre'}
_USAGE_LBL = {'telephone': 'Téléphone', 'tablette': 'Tablette', 'ordinateur': 'Ordinateur', 'ios': 'iOS', 'android': 'Android',
              'windows': 'Windows', 'macos': 'macOS', 'linux': 'Linux', 'chromeos': 'ChromeOS', 'autre': 'Autre'}
_RE_USAGE_D = re.compile(r'^[a-z0-9_-]{1,24}$')
_RE_HOST = re.compile(r'^[a-z0-9.-]{3,80}$')
_USAGE_DOWN = {'until': 0}   # table absente : on réessaie dans 10 minutes, sans saturer les journaux

def _usage_on():
    """Mesure active pour la personne connectée (jamais pour l'admin, jamais après un refus)."""
    return (USAGE_ENABLED and bool(DB_URL) and 'access_token' in session and bool(session.get('athlete_id'))
            and not is_admin() and not session.get('suivi_off') and time.time() > _USAGE_DOWN['until'])

def _usage_fail(where, e):
    print(f"Mesure d'usage, {where} (migration 2026-11-14_usage.sql lancée ?) : {e}")
    if 'does not exist' in str(e): _USAGE_DOWN['until'] = time.time() + 600

_SQL_MERGE = lambda t: f"""(SELECT COALESCE(jsonb_object_agg(k, s), '{{}}'::jsonb) FROM (
    SELECT k, SUM(v::bigint) AS s FROM (
      SELECT key AS k, value AS v FROM jsonb_each_text({t}.compteurs)
      UNION ALL SELECT key, value FROM jsonb_each_text(EXCLUDED.compteurs)) x GROUP BY k) y)"""

def _clip(v, lo, hi, default=None):
    try: v = int(v)
    except (TypeError, ValueError): return default
    return max(lo, min(hi, v))

@app.route('/api/u', methods=['POST'])
def usage_ingest():
    """Lot d'événements envoyé par static/js/track.js (toutes les 15 s, au clic sur un lien interne et à la fermeture de la page)."""
    if not _usage_on() or (request.content_length or 0) > 24000: return ('', 204)
    j = request.get_json(force=True, silent=True)
    if not isinstance(j, dict): return ('', 204)
    # Anti-CSRF : jeton de la page, ou à défaut en-tête Origin de ce site (le jeton peut changer entre deux onglets)
    origin = request.headers.get('Origin') or ''
    origin_ok = bool(origin) and origin.split('://', 1)[-1].rstrip('/') == request.host
    if not ((session.get('csrf') and j.get('c') == session.get('csrf')) or origin_ok): return ('', 204)
    sid = _clip(j.get('s'), 1, 2 ** 53)
    if not sid: return ('', 204)
    aid = int(session['athlete_id'])
    page = j.get('p') if j.get('p') in USAGE_PAGES else 'autre'
    act = _clip(j.get('a'), 0, 900, 0)
    evs = []
    for e in (j.get('e') or [])[:80]:
        if not (isinstance(e, list) and len(e) == 4 and e[0] in USAGE_EVENTS): continue
        d = e[1] if isinstance(e[1], str) and _RE_USAGE_D.match(e[1]) else None
        evs.append({"ev": e[0], "d": d, "v": _clip(e[2], -1, 2 ** 31 - 1), "ago": _clip(e[3], 0, 3_600_000, 0)})
    x = j.get('x') if isinstance(j.get('x'), dict) else {}
    ref = str(x.get('ref') or '').lower()[:80]
    ctx = {"dev": x.get('dev') if x.get('dev') in USAGE_DEVICES else None,
           "os": x.get('os') if x.get('os') in USAGE_OS else None,
           "nav": x.get('nav') if x.get('nav') in USAGE_BROWSERS else None,
           "pwa": x.get('pwa') if isinstance(x.get('pwa'), bool) else None,
           "w": _clip(x.get('w'), 200, 8000), "ref": ref if _RE_HOST.match(ref) else None}
    if not evs and not act: return ('', 204)
    pv = sum(1 for e in evs if e['ev'] == 'vue')
    load = next((e['v'] for e in evs if e['ev'] == 'vue' and e['v'] and e['v'] > 0), None)
    counts = defaultdict(int)
    for e in evs: counts[f"vue_{page}" if e['ev'] == 'vue' else e['ev']] += 1
    if act: counts[f"temps_{page}"] += act
    cj = json.dumps(counts)
    try:
        with _engine().begin() as conn:
            if conn.execute(text("SELECT refus FROM usage_profils WHERE athlete_id = :a"), {"a": aid}).scalar():
                session['suivi_off'] = True; return ('', 204)
            s = conn.execute(text("""
                INSERT INTO usage_sessions (sid, athlete_id, debut, fin, actif_s, pages, nb_events, entree, sortie,
                                            appareil, os, navigateur, pwa, largeur, chargement_ms)
                VALUES (:sid, :a, NOW(), NOW(), :act, :pv, :n, :page, :page, :dev, :os, :nav, :pwa, :w, :load)
                ON CONFLICT (sid) DO UPDATE SET fin = NOW(),
                  actif_s = usage_sessions.actif_s + EXCLUDED.actif_s,
                  pages = LEAST(32000, usage_sessions.pages + EXCLUDED.pages),
                  nb_events = LEAST(32000, usage_sessions.nb_events + EXCLUDED.nb_events),
                  sortie = CASE WHEN EXCLUDED.pages > 0 THEN EXCLUDED.sortie ELSE usage_sessions.sortie END,
                  appareil = COALESCE(usage_sessions.appareil, EXCLUDED.appareil), os = COALESCE(usage_sessions.os, EXCLUDED.os),
                  navigateur = COALESCE(usage_sessions.navigateur, EXCLUDED.navigateur), pwa = COALESCE(usage_sessions.pwa, EXCLUDED.pwa),
                  largeur = COALESCE(usage_sessions.largeur, EXCLUDED.largeur),
                  chargement_ms = COALESCE(usage_sessions.chargement_ms, EXCLUDED.chargement_ms)
                WHERE usage_sessions.athlete_id = EXCLUDED.athlete_id
                RETURNING (xmax = 0) AS nouvelle"""),
                {"sid": sid, "a": aid, "act": act, "pv": pv, "n": len(evs), "page": page, "dev": ctx['dev'], "os": ctx['os'],
                 "nav": ctx['nav'], "pwa": ctx['pwa'], "w": ctx['w'], "load": load}).fetchone()
            if s is None: return ('', 204)            # identifiant de session d'un autre compte : ignoré
            new_s = 1 if s.nouvelle else 0
            if evs:
                conn.execute(text("""INSERT INTO usage_events (athlete_id, sid, ts, ev, page, d, v)
                                     VALUES (:a, :sid, NOW() - (:ago * INTERVAL '1 millisecond'), :ev, :page, :d, :v)"""),
                             [{**e, "a": aid, "sid": sid, "page": page} for e in evs])
            dj = conn.execute(text(f"""
                INSERT INTO usage_jours (athlete_id, jour, sessions, actif_s, pages, compteurs)
                VALUES (:a, :jour, :ns, :act, :pv, CAST(:c AS jsonb))
                ON CONFLICT (athlete_id, jour) DO UPDATE SET
                  sessions = LEAST(32000, usage_jours.sessions + EXCLUDED.sessions), actif_s = usage_jours.actif_s + EXCLUDED.actif_s,
                  pages = LEAST(32000, usage_jours.pages + EXCLUDED.pages), compteurs = {_SQL_MERGE('usage_jours')}
                RETURNING (xmax = 0) AS nouveau"""),
                {"a": aid, "jour": _today_paris(), "ns": new_s, "act": act, "pv": pv, "c": cj}).fetchone()
            p = conn.execute(text(f"""
                INSERT INTO usage_profils (athlete_id, inscription, premiere_visite, derniere_visite, sessions, jours_actifs,
                                           actif_s, compteurs, referent, appareil, os, pwa)
                VALUES (:a, (SELECT first_login_date FROM strava_users WHERE athlete_id = :a), NOW(), NOW(), :ns, :nj,
                        :act, CAST(:c AS jsonb), :ref, :dev, :os, COALESCE(:pwa, false))
                ON CONFLICT (athlete_id) DO UPDATE SET derniere_visite = NOW(),
                  inscription = COALESCE(usage_profils.inscription, EXCLUDED.inscription),
                  premiere_visite = COALESCE(usage_profils.premiere_visite, EXCLUDED.premiere_visite),
                  sessions = usage_profils.sessions + EXCLUDED.sessions, jours_actifs = usage_profils.jours_actifs + EXCLUDED.jours_actifs,
                  actif_s = usage_profils.actif_s + EXCLUDED.actif_s, compteurs = {_SQL_MERGE('usage_profils')},
                  referent = COALESCE(usage_profils.referent, EXCLUDED.referent),
                  appareil = COALESCE(EXCLUDED.appareil, usage_profils.appareil), os = COALESCE(EXCLUDED.os, usage_profils.os),
                  pwa = usage_profils.pwa OR EXCLUDED.pwa
                RETURNING compteurs, sessions,
                  GREATEST(0, (CURRENT_DATE - COALESCE(inscription, premiere_visite)::date)) AS jours"""),
                {"a": aid, "ns": new_s, "nj": 1 if dj.nouveau else 0, "act": act, "c": cj, "ref": ctx['ref'],
                 "dev": ctx['dev'], "os": ctx['os'], "pwa": ctx['pwa']}).fetchone()
            firsts = {f"vue_{page}" if e['ev'] == 'vue' else e['ev'] for e in evs if e['ev'] not in USAGE_NO_FIRST}
            if firsts:
                cp = p.compteurs or {}
                conn.execute(text("""INSERT INTO usage_premieres (athlete_id, ev, ts, jours_inscrit, sessions_avant, vues_page)
                                     VALUES (:a, :ev, NOW(), :j, :s, :vp) ON CONFLICT DO NOTHING"""),
                             [{"a": aid, "ev": k, "j": p.jours, "s": p.sessions, "vp": int(cp.get(f"vue_{page}", 0) or 0)} for k in sorted(firsts)])
    except Exception as e:
        _usage_fail('envoi', e)
    return ('', 204)

def _usage_signup(aid):
    """Première connexion : date d'inscription exacte (pour les cohortes)."""
    if not (USAGE_ENABLED and DB_URL and aid) or str(aid) in ADMIN_ATHLETE_IDS: return
    try:
        with _engine().begin() as conn:
            conn.execute(text("""INSERT INTO usage_profils (athlete_id, inscription) VALUES (:a, NOW())
                                 ON CONFLICT (athlete_id) DO UPDATE SET inscription = COALESCE(usage_profils.inscription, NOW())"""), {"a": aid})
    except Exception as e:
        _usage_fail('inscription', e)

def _usage_refus(aid):
    """True si la personne a désactivé la mesure (relu à la connexion)."""
    if not (DB_URL and aid): return False
    try:
        with _engine().connect() as conn:
            return bool(conn.execute(text("SELECT refus FROM usage_profils WHERE athlete_id = :a"), {"a": aid}).scalar())
    except Exception:
        return False

def _usage_close(aid, raison):
    """Fin du compte (déconnexion, suppression, inactivité) : l'historique d'usage est détaché du compte
    (identifiant remplacé par un numéro aléatoire, sans lien possible), les événements bruts sont effacés.
    Il sert encore aux courbes de rétention, sans pouvoir être relié à la personne."""
    if not (DB_URL and aid): return
    try:
        with _engine().begin() as conn:
            conn.execute(text("DELETE FROM usage_events WHERE athlete_id = :a"), {"a": aid})
            r = conn.execute(text("SELECT refus FROM usage_profils WHERE athlete_id = :a"), {"a": aid}).fetchone()
            if r is None or r.refus:
                for t in ('usage_premieres', 'usage_jours', 'usage_sessions', 'usage_profils'):
                    conn.execute(text(f"DELETE FROM {t} WHERE athlete_id = :a"), {"a": aid})
                return
            anon = -(secrets.randbelow(2 ** 62) + 1)
            conn.execute(text("UPDATE usage_profils SET athlete_id = :n, fin = NOW(), fin_raison = :r WHERE athlete_id = :a"),
                         {"n": anon, "r": raison, "a": aid})
            for t in ('usage_premieres', 'usage_jours', 'usage_sessions'):
                conn.execute(text(f"UPDATE {t} SET athlete_id = :n WHERE athlete_id = :a"), {"n": anon, "a": aid})
    except Exception as e:
        if 'does not exist' not in str(e): print(f"Mesure d'usage, fin du compte : {e}")

def _usage_purge():
    """Cron quotidien : événements bruts > 90 jours, le reste > 25 mois."""
    try:
        with _engine().begin() as conn:
            conn.execute(text("DELETE FROM usage_events WHERE ts < NOW() - make_interval(days => :d)"), {"d": _usage_raw_days()})
            conn.execute(text("DELETE FROM usage_sessions WHERE debut < NOW() - make_interval(days => :d)"), {"d": USAGE_KEEP_DAYS})
            conn.execute(text("DELETE FROM usage_jours WHERE jour < CURRENT_DATE - :d"), {"d": USAGE_KEEP_DAYS})
            old = "SELECT athlete_id FROM usage_profils WHERE athlete_id < 0 AND fin < NOW() - make_interval(days => :d)"
            conn.execute(text(f"DELETE FROM usage_premieres WHERE athlete_id IN ({old})"), {"d": USAGE_KEEP_DAYS})
            conn.execute(text(f"DELETE FROM usage_profils WHERE athlete_id IN ({old})"), {"d": USAGE_KEEP_DAYS})
    except Exception as e:
        if 'does not exist' not in str(e): print(f"Mesure d'usage, purge : {e}")

@app.route('/mes-donnees/mesure', methods=['POST'])
def usage_choice():
    """Désactiver ou réactiver la mesure d'usage (page Confidentialité)."""
    if 'access_token' not in session: return redirect(url_for('login_page'))
    if not _csrf_ok(request.form.get('csrf')): abort(400)
    aid, off = session.get('athlete_id'), request.form.get('mesure') == 'off'
    session['suivi_off'] = off
    if DB_URL and aid:
        try:
            with _engine().begin() as conn:
                for t in ('usage_events', 'usage_premieres', 'usage_jours', 'usage_sessions', 'usage_profils'):
                    conn.execute(text(f"DELETE FROM {t} WHERE athlete_id = :a"), {"a": aid})
                if off:
                    conn.execute(text("INSERT INTO usage_profils (athlete_id, refus) VALUES (:a, true)"), {"a": aid})
        except Exception as e:
            _usage_fail('choix', e)
    return redirect('/confidentialite?mesure=' + ('off' if off else 'on') + '#mesure')

@app.route('/admin/usage')
def admin_usage_page():
    if not is_admin(): abort(404)
    return render_template('admin_usage.html', active='admin')

@app.route('/api/admin/usage')
def admin_usage():
    if not is_admin(): return jsonify({"error": "Introuvable"}), 404
    if not DB_URL: return jsonify({"error": "Base de données non configurée"}), 500
    out = {"generated_at": datetime.utcnow().isoformat() + 'Z', "raw_days": USAGE_RAW_DAYS}
    try:
        with _engine().connect() as conn:
            def q(sql, **kw):
                return [dict(r) for r in conn.execute(text(sql), kw).mappings().all()]
            since = conn.execute(text("SELECT MIN(jour) FROM usage_jours")).scalar()
            out["since"] = since
            if not since:
                out["empty"] = True
                return app.response_class(json.dumps(out, default=str), mimetype='application/json')
            out["resume"] = q("""
                WITH j AS (SELECT * FROM usage_jours WHERE jour > CURRENT_DATE - 30),
                     s AS (SELECT * FROM usage_sessions WHERE debut > NOW() - INTERVAL '30 days')
                SELECT (SELECT COUNT(DISTINCT athlete_id) FROM j) AS mau,
                       (SELECT COUNT(DISTINCT athlete_id) FROM usage_jours WHERE jour > CURRENT_DATE - 7) AS wau,
                       (SELECT COUNT(*) FROM usage_jours WHERE jour = CURRENT_DATE) AS dau,
                       (SELECT COALESCE(AVG(n), 0) FROM (SELECT COUNT(*) AS n FROM j GROUP BY jour) x) AS dau_moyen,
                       (SELECT COUNT(*) FROM s) AS sessions,
                       (SELECT percentile_cont(.5) WITHIN GROUP (ORDER BY actif_s) FROM s) AS actif_median,
                       (SELECT percentile_cont(.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM fin - debut)) FROM s) AS duree_mediane,
                       (SELECT COALESCE(AVG(pages), 0) FROM s) AS pages_moy,
                       (SELECT COUNT(*) FILTER (WHERE pwa) FROM s) AS sessions_pwa""")[0]
            out["daily"] = q("""
                SELECT d::date AS jour, COUNT(j.athlete_id) AS actifs, COALESCE(SUM(j.sessions), 0) AS sessions,
                       COALESCE(SUM(j.actif_s), 0) AS actif_s
                FROM generate_series(CURRENT_DATE - 59, CURRENT_DATE, INTERVAL '1 day') d
                LEFT JOIN usage_jours j ON j.jour = d::date GROUP BY d ORDER BY d""")
            # Cohortes par semaine d'inscription (inscrits depuis le début de la mesure) : % revenus chaque semaine
            out["cohortes"] = q("""
                WITH c AS (SELECT athlete_id, date_trunc('week', COALESCE(inscription, premiere_visite))::date AS sem
                           FROM usage_profils WHERE NOT refus AND COALESCE(inscription, premiere_visite) >= CAST(:since AS date)),
                     a AS (SELECT DISTINCT c.athlete_id, c.sem, ((date_trunc('week', j.jour)::date - c.sem) / 7) AS k
                           FROM c JOIN usage_jours j ON j.athlete_id = c.athlete_id)
                SELECT c.sem, COUNT(DISTINCT c.athlete_id) AS n,
                       ARRAY(SELECT COUNT(DISTINCT a.athlete_id) FROM generate_series(0, 8) g LEFT JOIN a ON a.sem = c.sem AND a.k = g
                             GROUP BY g ORDER BY g) AS semaines
                FROM c WHERE c.sem > CURRENT_DATE - 84 GROUP BY c.sem ORDER BY c.sem""", since=since)
            # Rétention « revenu dans les N jours » (un autre jour que l'inscription)
            out["retour"] = q("""
                WITH c AS (SELECT athlete_id, COALESCE(inscription, premiere_visite)::date AS j0 FROM usage_profils
                           WHERE NOT refus AND COALESCE(inscription, premiere_visite) >= CAST(:since AS date))
                SELECT n, COUNT(*) FILTER (WHERE c.j0 <= CURRENT_DATE - n) AS eligibles,
                       COUNT(*) FILTER (WHERE c.j0 <= CURRENT_DATE - n AND EXISTS (SELECT 1 FROM usage_jours j
                           WHERE j.athlete_id = c.athlete_id AND j.jour > c.j0 AND j.jour <= c.j0 + n)) AS revenus
                FROM c CROSS JOIN (VALUES (1), (7), (30)) v(n) GROUP BY n ORDER BY n""", since=since)
            out["pages"] = q("""
                SELECT p AS page, COUNT(DISTINCT j.athlete_id) FILTER (WHERE (j.compteurs ->> ('vue_' || p)) IS NOT NULL) AS utilisateurs,
                       COALESCE(SUM((j.compteurs ->> ('vue_' || p))::bigint), 0) AS vues,
                       COALESCE(SUM((j.compteurs ->> ('temps_' || p))::bigint), 0) AS temps_s
                FROM usage_jours j CROSS JOIN unnest(ARRAY['carte','lieux','timelapse','story','stats','devine','annee']) p
                WHERE j.jour > CURRENT_DATE - 30 GROUP BY p ORDER BY vues DESC""")
            keys = ['vue_story', 'story_telecharge', 'story_partage', 'story_partage_annule', 'export_csv', 'pwa_installee', 'pwa_clic',
                    'pwa_refusee', 'pwa_guide_ios', 'timelapse_lance', 'carte_commune', 'lieux_fiche', 'devine_reponse', 'devine_indice',
                    'annee_telecharge', 'annee_partage', 'soutenir_clic', 'contact_clic', 'stats_progression', 'lieux_recherche']
            out["actions"] = q("""
                SELECT k AS ev, COUNT(DISTINCT j.athlete_id) FILTER (WHERE j.compteurs ? k) AS utilisateurs,
                       COALESCE(SUM((j.compteurs ->> k)::bigint), 0) AS fois
                FROM usage_jours j CROSS JOIN unnest(CAST(:keys AS text[])) k WHERE j.jour > CURRENT_DATE - 30 GROUP BY k""", keys=keys)
            out["premieres"] = q("""
                SELECT ev, COUNT(*) AS n,
                       percentile_cont(.5) WITHIN GROUP (ORDER BY vues_page) AS vues_med,
                       percentile_cont(.5) WITHIN GROUP (ORDER BY sessions_avant) AS sessions_med,
                       percentile_cont(.5) WITHIN GROUP (ORDER BY jours_inscrit) AS jours_med,
                       COUNT(*) FILTER (WHERE vues_page <= 1) AS des_la_premiere
                FROM usage_premieres WHERE ev IN ('story_telecharge', 'story_partage', 'export_csv', 'pwa_installee', 'timelapse_lance', 'devine_reponse', 'annee_partage', 'annee_telecharge')
                GROUP BY ev""")
            out["supports"] = q("""
                SELECT 'appareil' AS dim, COALESCE(appareil, 'inconnu') AS val, COUNT(*) AS n FROM usage_sessions WHERE debut > NOW() - INTERVAL '30 days' GROUP BY 2
                UNION ALL SELECT 'os', COALESCE(os, 'inconnu'), COUNT(*) FROM usage_sessions WHERE debut > NOW() - INTERVAL '30 days' GROUP BY 2
                UNION ALL SELECT 'navigateur', COALESCE(navigateur, 'inconnu'), COUNT(*) FROM usage_sessions WHERE debut > NOW() - INTERVAL '30 days' GROUP BY 2
                UNION ALL SELECT 'mode', CASE WHEN pwa THEN 'pwa' ELSE 'site' END, COUNT(*) FROM usage_sessions WHERE debut > NOW() - INTERVAL '30 days' GROUP BY 2
                ORDER BY 1, 3 DESC""")
            out["entrees"] = q("""SELECT entree AS page, COUNT(*) AS n FROM usage_sessions WHERE debut > NOW() - INTERVAL '30 days' AND entree IS NOT NULL
                                  GROUP BY 1 ORDER BY 2 DESC LIMIT 8""")
            out["sorties"] = q("""SELECT sortie AS page, COUNT(*) AS n FROM usage_sessions WHERE debut > NOW() - INTERVAL '30 days' AND sortie IS NOT NULL
                                  GROUP BY 1 ORDER BY 2 DESC LIMIT 8""")
            out["heures"] = q("""SELECT EXTRACT(HOUR FROM debut AT TIME ZONE 'Europe/Paris')::int AS h, COUNT(*) AS n
                                 FROM usage_sessions WHERE debut > NOW() - INTERVAL '30 days' GROUP BY 1 ORDER BY 1""")
            out["jours_semaine"] = q("""SELECT EXTRACT(ISODOW FROM debut AT TIME ZONE 'Europe/Paris')::int AS d, COUNT(*) AS n
                                        FROM usage_sessions WHERE debut > NOW() - INTERVAL '30 days' GROUP BY 1 ORDER BY 1""")
            out["departs"] = q("""
                SELECT fin_raison AS raison, COUNT(*) AS n,
                       percentile_cont(.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM fin - COALESCE(inscription, premiere_visite)) / 86400) AS vie_jours,
                       percentile_cont(.5) WITHIN GROUP (ORDER BY jours_actifs) AS jours_actifs
                FROM usage_profils WHERE fin > NOW() - INTERVAL '90 days' GROUP BY 1 ORDER BY 2 DESC""")
            out["risque"] = q("""
                SELECT COUNT(*) FILTER (WHERE derniere_visite > NOW() - INTERVAL '7 days') AS actifs_7,
                       COUNT(*) FILTER (WHERE derniere_visite <= NOW() - INTERVAL '7 days' AND derniere_visite > NOW() - INTERVAL '14 days') AS calmes,
                       COUNT(*) FILTER (WHERE derniere_visite <= NOW() - INTERVAL '14 days') AS a_risque,
                       COUNT(*) FILTER (WHERE refus) AS refus
                FROM usage_profils WHERE athlete_id > 0""")[0]
            out["referents"] = q("""SELECT COALESCE(referent, 'direct') AS ref, COUNT(*) AS n FROM usage_profils
                                    WHERE NOT refus GROUP BY 1 ORDER BY 2 DESC LIMIT 8""")
            out["qualite"] = q("""
                SELECT page, COUNT(*) AS vues, percentile_cont(.5) WITHIN GROUP (ORDER BY v) AS chargement_med,
                       percentile_cont(.9) WITHIN GROUP (ORDER BY v) AS chargement_p90
                FROM usage_events WHERE ev = 'vue' AND v > 0 AND ts > NOW() - INTERVAL '7 days' GROUP BY page ORDER BY vues DESC""")
            out["erreurs"] = q("""SELECT ev, COALESCE(d, '-') AS d, COUNT(*) AS n, COUNT(DISTINCT athlete_id) AS utilisateurs
                                  FROM usage_events WHERE ev IN ('erreur_js', 'erreur_api', 'api_lente') AND ts > NOW() - INTERVAL '7 days'
                                  GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 10""")
            out["stockage"] = q("""SELECT relname AS t, pg_total_relation_size(relid) AS octets, n_live_tup AS lignes
                                   FROM pg_stat_user_tables WHERE relname LIKE 'usage\\_%' ORDER BY 1""")
    except Exception as e:
        print(f"Admin usage : {e}")
        missing = 'does not exist' in str(e)
        return jsonify({"error": "Lancez la migration 2026-11-14_usage.sql dans Supabase." if missing else "Calcul impossible pour le moment.",
                        "migration": missing}), 200 if missing else 500
    return app.response_class(json.dumps(out, default=str), mimetype='application/json')


# ============================================================
# SIGNATURE STRAVA (v61)
# ============================================================
# À la demande de l'utilisateur seulement, une ligne Unlock est ajoutée sous la description de ses NOUVELLES sorties :
#   🔓 Nouvelle commune explorée : Bouguenais · unlock-app.fr
# Règles :
#   - accord explicite : l'écriture (scope activity:write) est demandée à part, depuis le menu ou la carte (API Policy §7.2) ;
#   - seulement les sorties commencées après l'activation, et de moins de 14 jours ;
#   - une seule fois par sortie : jamais remise si l'utilisateur l'a effacée, jamais sur une sortie « Moi uniquement » ;
#   - le texte d'origine n'est jamais modifié, la ligne est ajoutée en dessous ;
#   - la ligne ne parle que des chiffres de l'utilisateur, sur sa propre sortie (aucune donnée d'un autre athlète).
# Mémoire gardée : identifiant de la sortie traitée et date, effacés après 30 jours (table signature_sorties).
# Variable SIGNATURE : 'admin' (par défaut, visible par l'admin seulement), 'on' (tout le monde), 'off' (coupé).
# Migration : migrations/2026-12-01_signature.sql.
SIGNATURE_MODE = os.getenv('SIGNATURE', 'admin').strip().lower()
SIG_SITE = 'unlock-app.fr'
SIG_SCOPE = 'activity:read_all,activity:write'
SIG_CAPS = (10, 25, 50, 75, 100)
SIG_MAX_AGE_DAYS = 14        # une sortie plus ancienne n'est jamais signée
SIG_KEEP_DAYS = 30           # mémoire des sorties traitées
SIG_PER_CALL = 2             # sorties traitées par appel : 2 requêtes Strava chacune (limite de 10 s de Vercel)
SIG_CARD_DAYS = 3            # la carte de découverte ne parle que d'une sortie récente

# « 1er passage dans le Morbihan », « en Ardèche », « à Paris »
_DEP_DANS = {
    '01': "dans l'", '02': "dans l'", '03': "dans l'", '04': 'dans les ', '05': 'dans les ', '06': 'dans les ', '07': 'en ',
    '08': 'dans les ', '09': 'en ', '10': "dans l'", '11': "dans l'", '12': 'en ', '13': 'dans les ', '14': 'dans le ',
    '15': 'dans le ', '16': 'en ', '17': 'en ', '18': 'dans le ', '19': 'en ', '2A': 'en ', '2B': 'en ', '21': 'en ',
    '22': 'dans les ', '23': 'dans la ', '24': 'en ', '25': 'dans le ', '26': 'dans la ', '27': "dans l'", '28': 'en ',
    '29': 'dans le ', '30': 'dans le ', '31': 'en ', '32': 'dans le ', '33': 'en ', '34': "dans l'", '35': 'en ',
    '36': "dans l'", '37': 'en ', '38': 'en ', '39': 'dans le ', '40': 'dans les ', '41': 'en ', '42': 'dans la ',
    '43': 'en ', '44': 'en ', '45': 'dans le ', '46': 'dans le ', '47': 'en ', '48': 'en ', '49': 'en ', '50': 'dans la ',
    '51': 'dans la ', '52': 'en ', '53': 'en ', '54': 'en ', '55': 'dans la ', '56': 'dans le ', '57': 'en ', '58': 'dans la ',
    '59': 'dans le ', '60': "dans l'", '61': "dans l'", '62': 'dans le ', '63': 'dans le ', '64': 'dans les ', '65': 'dans les ',
    '66': 'dans les ', '67': 'dans le ', '68': 'dans le ', '69': 'dans le ', '70': 'en ', '71': 'en ', '72': 'dans la ',
    '73': 'en ', '74': 'en ', '75': 'à ', '76': 'en ', '77': 'en ', '78': 'dans les ', '79': 'dans les ', '80': 'dans la ',
    '81': 'dans le ', '82': 'en ', '83': 'dans le ', '84': 'dans le ', '85': 'en ', '86': 'dans la ', '87': 'en ',
    '88': 'dans les ', '89': "dans l'", '90': 'dans le ', '91': "dans l'", '92': 'dans les ', '93': 'en ', '94': 'dans le ',
    '95': 'dans le ', '971': 'en ', '972': 'en ', '973': 'en ', '974': 'à ', '976': 'à ',
}

# Belgique : « province de » quand le nom est aussi celui d'une ville (Liège, Namur, Anvers) ou d'un pays (Luxembourg)
_PROV_DANS = {
    'BEVAN': "dans la province d'Anvers", 'BEVLI': 'dans le Limbourg', 'BEVOV': 'en Flandre-Orientale',
    'BEVWV': 'en Flandre-Occidentale', 'BEVBR': 'dans le Brabant flamand', 'BEWBR': 'dans le Brabant wallon',
    'BEWHT': 'dans le Hainaut', 'BEWLG': 'dans la province de Liège', 'BEWLX': 'dans la province de Luxembourg',
    'BEWNA': 'dans la province de Namur', 'BEBRU': 'à Bruxelles',
}

def _dep_dans(dep):
    if dep in _PROV_DANS: return _PROV_DANS[dep]
    nom = ZONES.get(dep)
    if not nom: return None
    return _DEP_DANS.get(dep, 'dans le département ') + nom

def _sig_round(x, nd):
    """Arrondi comme l'app (toLocaleString : demi vers le haut), virgule décimale."""
    v = math.floor(x * 10 ** nd + 0.5) / 10 ** nd
    return f"{v:.{nd}f}".replace('.', ',')

def _sig_pct(p):
    """Même affichage que la carte : 1 décimale sous 10 %, entier au-dessus."""
    return _sig_round(p, 1 if 0 < p < 10 else 0) + ' %'

def _sig_gain(g, n_new):
    if g >= 0.05:
        s = _sig_round(g, 1 if g < 10 else 0)
        return f"+{s} {'pt' if float(s.replace(',', '.')) < 2 else 'pts'}"
    return f"+{n_new} bloc{'s' if n_new > 1 else ''}"

def _de(nom):
    """« de Lyon », « du Mans », « des Sables-d'Olonne », « d'Angers »."""
    if nom.startswith('Le '): return 'du ' + nom[3:]
    if nom.startswith('Les '): return 'des ' + nom[4:]
    if nom[:1] in 'AEIOUYÉÈÊÂÎÔ': return 'd’' + nom
    return 'de ' + nom

def _sig_pick(run_cells, new_cells, later_new, code_of, names, stats, dep_codes, today, all_too):
    """Choisit LA phrase de la sortie (une seule, la plus forte). Fonction pure, testée à part.
    run_cells : blocs de la sortie ; new_cells : ceux qu'elle a débloqués (jamais vus avant) ;
    later_new : blocs débloqués par des sorties plus récentes (retirés du « total » pour être exact à la date de la sortie) ;
    code_of : bloc -> code INSEE ; names : code -> nom ; stats : code -> (blocs vus aujourd'hui, total de blocs) ;
    dep_codes : département -> codes des communes visitées. Renvoie {'kind', 'text'} ou None."""
    run_n, new_n, later_n = defaultdict(int), defaultdict(int), defaultdict(int)
    for c in run_cells:
        if c in code_of: run_n[code_of[c]] += 1
    for c in new_cells:
        if c in code_of: new_n[code_of[c]] += 1
    for c in later_new:
        if c in code_of: later_n[code_of[c]] += 1

    def before(code):
        b = stats.get(code, (0, 0))[0]
        return b - later_n.get(code, 0) - new_n.get(code, 0)

    def after(code):
        return stats[code][0] - later_n.get(code, 0)

    known = [c for c in run_n if c in stats and stats[c][1] > 0 and c in names]
    if not known:
        n = len(new_cells)
        if not n: return None
        return {'kind': 'blocs', 'text': f"{n} nouveaux blocs explorés" if n > 1 else "1 nouveau bloc exploré"}

    gained = sorted((c for c in known if new_n.get(c)), key=lambda c: (-new_n[c], -run_n[c], c))
    fresh = [c for c in gained if before(c) <= 0]
    # 0. Premier passage dans un pays (Belgique, ou France pour un athlète belge), s'il avait déjà exploré ailleurs
    for c in fresh:
        p = pays_of(c)
        du_pays = [x for x in stats if pays_of(x) == p]
        if all(before(x) <= 0 for x in du_pays) and any(before(x) > 0 for x in stats if pays_of(x) != p):
            return {'kind': 'pays', 'text': f"1er passage en {PAYS[p]}"}
    # 1. Premier passage dans un département (toutes ses communes visitées le sont pour la première fois)
    deps = []
    for c in fresh:
        d = dep_of(c)
        if d in deps or not _dep_dans(d): continue
        if all(before(x) <= 0 for x in dep_codes.get(d, {c})): deps.append(d)
    if deps:
        return {'kind': 'dep', 'text': f"1er passage {_dep_dans(deps[0])}"}
    # 2. Nouvelles communes
    if fresh:
        k = len(fresh)
        if k == 1: t = f"Nouvelle commune explorée : {names[fresh[0]]}"
        elif k == 2: t = f"2 nouvelles communes explorées : {names[fresh[0]]} et {names[fresh[1]]}"
        else: t = f"{k} nouvelles communes explorées, dont {names[fresh[0]]}"
        return {'kind': 'commune', 'text': t}
    # 3. Cap franchi (10, 25, 50, 75, 100 %)
    best = None
    for c in gained:
        tot = stats[c][1]
        pb, pa = before(c) / tot * 100, after(c) / tot * 100
        for cap in SIG_CAPS:
            if pb < cap <= pa and (best is None or cap > best[0]): best = (cap, c)
    if best:
        cap, c = best
        return {'kind': 'cap', 'text': f"Cap des {cap} % {_de(names[c])} franchi"}
    # 4. Progression dans la commune où la sortie a le plus débloqué
    if gained:
        c = gained[0]
        tot = stats[c][1]
        g = new_n[c] / tot * 100
        when = "aujourd'hui" if today else 'sur cette sortie'
        return {'kind': 'progres', 'text': f"{names[c]} : {_sig_pct(after(c) / tot * 100)} au total, {_sig_gain(g, new_n[c])} {when}"}
    # 5. Rien de nouveau : seulement si l'utilisateur l'a demandé
    if all_too:
        c = sorted(known, key=lambda c: (-run_n[c], c))[0]
        return {'kind': 'total', 'text': f"{names[c]} : {_sig_pct(after(c) / stats[c][1] * 100)} exploré au total"}
    return None

def _sig_line(acts, data, grid, act_id, all_too):
    """Phrase de la sortie act_id, avec les chiffres de la carte (« Tous les sports », « toutes les années »)."""
    ids = [str(a['id']) for a in acts]
    if str(act_id) not in ids: return None
    i0 = ids.index(str(act_id))
    dlat = grid / M_PER_DEG
    later = []   # la sortie puis les plus récentes, dans l'ordre
    for a in acts[i0:]:
        try:
            pts = polyline.decode(a['polyline'])
        except Exception:
            pts = []
        later.append(set(get_cells_from_polyline(pts, dlat)) if len(pts) >= 2 else set())
    run_cells = later[0]
    if not run_cells: return None
    union = set().union(*later)
    cnt = {}
    for row in data.get('grid_cells') or []:
        k = (row[0], row[1])
        if k in union: cnt[k] = row[2]
    # Premier passage : nombre de sorties sur le bloc = celles de cette liste uniquement
    first_by = {}
    for c in union:
        n_here = sum(1 for s in later if c in s)
        if cnt.get(c, n_here + 1) - n_here <= 0:   # bloc absent de la carte : compté comme déjà vu (prudence)
            first_by[c] = next(j for j, s in enumerate(later) if c in s)
    new_cells = {c for c, j in first_by.items() if j == 0}
    later_new = {c for c, j in first_by.items() if j > 0}
    code_of, names = {}, {}
    cells = sorted(union)
    if DB_URL and cells:
        with _engine().connect() as conn:
            rows = conn.execute(text("""
                SELECT p.n, min(c.code_insee) AS code FROM unnest(CAST(:la AS float8[]), CAST(:lo AS float8[]), CAST(:n AS int[])) AS p(la, lo, n)
                JOIN communes c ON ST_Intersects(c.geometry, ST_SetSRID(ST_MakePoint(p.lo, p.la), 4326))
                WHERE c.code_insee IS NOT NULL GROUP BY p.n"""),
                {"la": [c[0] for c in cells], "lo": [c[1] for c in cells], "n": list(range(len(cells)))}).fetchall()
            for r in rows: code_of[cells[r.n]] = r.code
            codes = sorted(set(code_of.values()))
            if codes:
                for r in conn.execute(text("SELECT code_insee, min(nom_commune) AS nom FROM communes WHERE code_insee = ANY(:c) GROUP BY 1"),
                                      {"c": codes}):
                    names[r.code_insee] = r.nom
    stats, dep_codes = {}, defaultdict(set)
    for c in data.get('top_municipalities') or []:
        if not c.get('code'): continue
        stats[c['code']] = (c['stats']['blocks'], c['stats']['total_blocks'])
        dep_codes[c.get('dep') or dep_of(c['code'])].add(c['code'])
    try:
        today = acts[i0]['start_date_local'][:10] == _today_paris().isoformat()
    except Exception:
        today = False
    pick = _sig_pick(run_cells, new_cells, later_new, code_of, names, stats, dep_codes, today, all_too)
    if not pick: return None
    return {**pick, 'line': f"\U0001F513 {pick['text']} · {SIG_SITE}"}

def sig_available():
    if not (DB_URL and 'access_token' in session): return False
    return SIGNATURE_MODE == 'on' or (SIGNATURE_MODE == 'admin' and is_admin())

def _sig_prefs(aid):
    """Réglages enregistrés. None si la migration n'est pas faite."""
    try:
        with _engine().connect() as conn:
            r = conn.execute(text("""SELECT sig_on, sig_all, sig_write AND sig_refresh IS NOT NULL AS sig_write, sig_since
                                     FROM strava_users WHERE athlete_id = :a"""), {"a": aid}).fetchone()
            try:
                grid = conn.execute(text("SELECT sig_grid FROM strava_users WHERE athlete_id = :a"), {"a": aid}).scalar()
            except Exception:
                grid = None   # migration 2026-12-12 pas encore faite
    except Exception as e:
        print(f"Signature (migration 2026-12-01_signature.sql faite ?) : {e}")
        return None
    if not r: return {'on': False, 'all': False, 'write': False, 'since': None, 'grid': None}
    return {'on': bool(r.sig_on), 'all': bool(r.sig_all), 'write': bool(r.sig_write), 'since': r.sig_since,
            'grid': grid if grid in ALLOWED_GRID_SIZES else None}

def _sig_session(p):
    session['sig'] = {'on': bool(p and p['on']), 'write': bool(p and p['write']), 'missing': p is None, 't': int(time.time())}
    return session['sig']

def sig_menu():
    """Ligne « Signature Strava » du menu (lue une fois par session, puis à chaque réglage)."""
    if not sig_available(): return None
    s = session.get('sig')
    if not (s and time.time() - s.get('t', 0) < 60):   # relu au plus toutes les minutes (réglage changé sur un autre appareil)
        s = _sig_session(_sig_prefs(session.get('athlete_id')))
    return {**s, 'auto': sig_auto()}

class _SigNetwork(Exception):
    pass

def _sig_token(aid):
    """Jeton propre à la signature, obtenu quand l'utilisateur a accordé l'écriture.
    Indépendant des jetons de connexion : se connecter sur un autre appareil (ou l'appli installée, qui a sa propre session)
    donne un jeton en lecture seule, qui ne doit pas couper la signature. None si Strava a retiré l'accès."""
    with _engine().connect() as conn:
        r = conn.execute(text("SELECT sig_token, sig_refresh, sig_expires FROM strava_users WHERE athlete_id = :a"), {"a": aid}).fetchone()
    if not r or not r.sig_refresh: return None
    if r.sig_token and (r.sig_expires or 0) > time.time() + 300: return r.sig_token
    try:
        res = requests.post("https://www.strava.com/oauth/token", data={
            'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET, 'grant_type': 'refresh_token', 'refresh_token': r.sig_refresh}, timeout=8)
    except Exception:
        raise _SigNetwork()
    if res.status_code in (400, 401): return None
    if res.status_code != 200: raise _SigNetwork()
    d = res.json()
    with _engine().begin() as conn:
        conn.execute(text("UPDATE strava_users SET sig_token = :t, sig_refresh = :r, sig_expires = :e WHERE athlete_id = :a"),
                     {"t": d['access_token'], "r": d.get('refresh_token', r.sig_refresh), "e": int(d.get('expires_at', 0)), "a": aid})
    return d['access_token']

def _sig_write(token, act_id, line):
    """Ajoute la ligne sous la description. Renvoie 'ok', 'deja', 'privee', 'absente', 'droits', 'auth' ou 'erreur'."""
    h = {'Authorization': f'Bearer {token}'}
    url = f"https://www.strava.com/api/v3/activities/{int(act_id)}"
    try:
        r = requests.get(url, headers=h, timeout=8)
    except Exception:
        return 'erreur'
    _record_rate_limit(r)
    if r.status_code == 401: return 'auth'
    if r.status_code == 404: return 'absente'
    if r.status_code != 200: return 'erreur'
    a = r.json()
    if a.get('private') or a.get('visibility') == 'only_me': return 'privee'
    desc = (a.get('description') or '').rstrip()
    if SIG_SITE in desc: return 'deja'
    try:
        r = requests.put(url, headers=h, json={'description': f"{desc}\n\n{line}" if desc else line}, timeout=8)
    except Exception:
        return 'erreur'
    _record_rate_limit(r)
    if r.status_code == 200: return 'ok'
    if r.status_code in (401, 403): return 'droits'
    if r.status_code == 404: return 'absente'
    return 'erreur'

def _sig_grid():
    v = request.args.get('grid', type=int) or (request.get_json(silent=True) or {}).get('grid')
    return v if v in ALLOWED_GRID_SIZES else 250

def _sig_preview(grid):
    """Phrase de la dernière sortie, avec et sans l'option « sans nouveau bloc »."""
    acts = get_strava_activities_cached()
    if not acts: return None
    last = acts[-1]
    data = _activities_data('all', 'all', grid)
    a = _sig_line(acts, data, grid, last['id'], False)
    b = a or _sig_line(acts, data, grid, last['id'], True)
    try:
        age = (_today_paris() - datetime.strptime(last['start_date_local'][:10], '%Y-%m-%d').date()).days
    except ValueError:
        age = 99
    return {'line': a and a['line'], 'line_all': b and b['line'], 'kind': a and a['kind'], 'text': a and a['text'],
            'recent': age <= SIG_CARD_DAYS}

@app.route('/api/signature', methods=['GET', 'POST'])
def api_signature():
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    if not sig_available(): return jsonify({"error": "Introuvable"}), 404
    aid = session.get('athlete_id')
    if request.method == 'POST':
        if not _csrf_ok(request.headers.get('X-CSRF')): abort(400)
        body = request.get_json(silent=True) or {}
        p = _sig_prefs(aid)
        if p is None: return jsonify({"error": "Signature indisponible pour le moment."}), 503
        on = p['on'] if body.get('on') is None else bool(body.get('on'))
        all_too = p['all'] if body.get('all') is None else bool(body.get('all'))
        if on and not p['write']:
            # Écriture pas encore accordée : passage par Strava (le choix « sans nouveau bloc » est gardé pour le retour)
            return jsonify({"autoriser": "/signature/autoriser?" + urlencode({'csrf': session['csrf'], 'all': int(all_too)})})
        try:
            with _engine().begin() as conn:
                conn.execute(text("""UPDATE strava_users SET sig_all = :al,
                                       sig_since = CASE WHEN :on AND NOT sig_on THEN NOW() ELSE sig_since END, sig_on = :on
                                     WHERE athlete_id = :a"""), {"on": on, "al": all_too, "a": aid})
                # Option « sans nouveau bloc » activée après coup : les sorties des 2 derniers jours laissées sans ligne
                # (parce que l'option était coupée) sont reprises au prochain chargement de la carte
                if all_too and not p['all']:
                    conn.execute(text("""DELETE FROM signature_sorties WHERE athlete_id = :a AND statut = 'rien'
                                          AND created_at > NOW() - INTERVAL '2 days'"""), {"a": aid})
        except Exception as e:
            print(f"Signature, réglage : {e}")
            return jsonify({"error": "Réglage impossible pour le moment."}), 500
        p.update(on=on, all=all_too)
        _sig_session(p)
        return jsonify({"on": on, "all": all_too, "write": p['write']})
    p = _sig_prefs(aid)
    _sig_session(p)
    out = {"on": bool(p and p['on']), "all": bool(p and p['all']), "write": bool(p and p['write']), "missing": p is None}
    if request.args.get('apercu') and p is not None:
        try:
            out["preview"] = _sig_preview(_sig_grid())
        except StravaAuthError:
            raise
        except Exception as e:
            print(f"Signature, aperçu : {e}")
            out["preview"] = None
    return jsonify(out)

@app.route('/signature/autoriser')
def signature_autoriser():
    """Demande à Strava le droit d'écrire la ligne (en plus de la lecture). Lien venant du menu ou de la carte."""
    if 'access_token' not in session: return redirect(url_for('login_page'))
    if not sig_available() or not _csrf_ok(request.args.get('csrf')): abort(400)
    session['sig_pending'] = {'all': request.args.get('all') == '1'}
    state = secrets.token_urlsafe(16)
    session['oauth_state'] = state
    params = {'client_id': CLIENT_ID, 'response_type': 'code', 'redirect_uri': REDIRECT_URI,
              'approval_prompt': 'auto', 'scope': SIG_SCOPE, 'state': state}
    return redirect("https://www.strava.com/oauth/authorize?" + urlencode(params))

def _sig_callback(data, granted, pending):
    """Retour de Strava après la demande d'écriture."""
    aid = (data.get('athlete') or {}).get('id')
    if not aid or str(aid) != str(session.get('athlete_id')):
        return redirect('/?signature=compte')   # autre compte Strava que celui connecté : rien n'est changé
    if 'activity:write' not in granted:
        return redirect('/?signature=refus')
    try:
        with _engine().begin() as conn:
            conn.execute(text("""UPDATE strava_users SET sig_token = :t, sig_refresh = :r, sig_expires = :e, sig_write = TRUE,
                                   sig_since = CASE WHEN sig_on THEN sig_since ELSE NOW() END, sig_on = TRUE, sig_all = :al
                                 WHERE athlete_id = :a"""),
                         {"t": data.get('access_token'), "r": data.get('refresh_token'), "e": int(data.get('expires_at') or 0),
                          "al": bool(pending.get('all')), "a": aid})
    except Exception as e:
        print(f"Signature, activation : {e}")
        return redirect('/?signature=erreur')
    session.pop('sig', None)
    return redirect('/?signature=ok')

def _sig_todo(aid, since, n):
    """Sorties à signer : commencées après l'activation, pas encore traitées, les plus anciennes d'abord."""
    with _engine().begin() as conn:
        conn.execute(text("DELETE FROM signature_sorties WHERE athlete_id = :a AND created_at < NOW() - make_interval(days => :d)"),
                     {"a": aid, "d": SIG_KEEP_DAYS})
        return [r.activity_id for r in conn.execute(text("""
            SELECT a.activity_id FROM activities a
            WHERE a.athlete_id = :a AND a.start_epoch >= :s
              AND NOT EXISTS (SELECT 1 FROM signature_sorties s WHERE s.activity_id = a.activity_id)
            ORDER BY a.start_epoch LIMIT :n"""), {"a": aid, "s": since, "n": n})]

def _sig_since(p):
    return max(int(p['since'].timestamp()), int(time.time()) - SIG_MAX_AGE_DAYS * 86400)

def _sig_one(aid, act_id, acts, data, grid, token, all_too):
    """Traite une sortie : réservation (jamais deux fois), phrase, écriture sur Strava, trace du résultat.
    Renvoie (statut, phrase) ; statut parmi ok, rien, deja, privee, absente, droits, erreur, pris (déjà traitée ailleurs)."""
    with _engine().begin() as conn:
        got = conn.execute(text("""INSERT INTO signature_sorties (activity_id, athlete_id, statut) VALUES (:i, :a, 'en_cours')
                                   ON CONFLICT (activity_id) DO NOTHING RETURNING activity_id"""), {"i": str(act_id), "a": aid}).fetchone()
    if not got: return 'pris', None
    try:
        sig = _sig_line(acts, data, grid, act_id, all_too)
    except Exception as e:
        print(f"Signature, calcul {act_id} : {e}")
        sig, status = None, 'erreur'
    else:
        status = 'rien' if sig is None else _sig_write(token, act_id, sig['line'])
        if status == 'auth': status = 'droits'   # jeton de la signature refusé : accès retiré, jamais une déconnexion
    with _engine().begin() as conn:
        if status in ('erreur', 'droits'):
            conn.execute(text("DELETE FROM signature_sorties WHERE activity_id = :i"), {"i": str(act_id)})   # réessayé plus tard
        else:
            conn.execute(text("UPDATE signature_sorties SET statut = :s WHERE activity_id = :i"), {"s": status, "i": str(act_id)})
        if status == 'droits':
            conn.execute(text("UPDATE strava_users SET sig_write = FALSE WHERE athlete_id = :a"), {"a": aid})
    return status, sig

def _sig_token_or_off(aid):
    """Jeton de la signature, ou None après avoir noté que Strava a retiré l'accès. Lève _SigNetwork si Strava ne répond pas."""
    token = _sig_token(aid)
    if not token:
        with _engine().begin() as conn:
            conn.execute(text("UPDATE strava_users SET sig_write = FALSE WHERE athlete_id = :a"), {"a": aid})
    return token

@app.route('/api/signature/run', methods=['POST'])
def api_signature_run():
    """Appelé par la carte une fois chargée : signe les nouvelles sorties pas encore traitées (2 au plus par appel).
    La signature automatique (webhook Strava, plus bas) fait le même travail sans que l'utilisateur ouvre Unlock."""
    if not session.get('access_token'): return jsonify({"error": "Login required"}), 401
    if not _csrf_ok(request.headers.get('X-CSRF')): abort(400)
    if not sig_available(): return jsonify({"done": 0, "on": False})
    aid = session.get('athlete_id')
    p = _sig_prefs(aid)
    _sig_session(p)
    def out(**k):   # l'état réel est renvoyé à chaque fois : la carte ne se fie pas à un état gardé sur l'appareil
        return jsonify({"on": bool(p and p['on']), "write": bool(p and p['write']), "all": bool(p and p['all']), **k})
    if not (p and p['on'] and p['since']): return out(done=0)
    if not p['write']: return out(done=0, autoriser=True)
    grid = _sig_grid()
    if grid != p.get('grid'):   # taille de bloc regardée : reprise par la signature automatique
        try:
            with _engine().begin() as conn:
                conn.execute(text("UPDATE strava_users SET sig_grid = :g WHERE athlete_id = :a"), {"g": grid, "a": aid})
        except Exception:
            pass   # migration 2026-12-12 pas encore faite
    # Historique pas encore lu en entier : un bloc « nouveau » pourrait déjà avoir été vu. On attend.
    if _hist_pending() or not _quota_ok(): return out(done=0, plus_tard=True)
    try:
        todo = _sig_todo(aid, _sig_since(p), SIG_PER_CALL + 1)
    except Exception as e:
        print(f"Signature, sorties à traiter : {e}")
        return out(done=0)
    if not todo: return out(done=0)
    try:
        token = _sig_token_or_off(aid)
    except _SigNetwork:
        return out(done=0, plus_tard=True)
    if not token:   # Strava a retiré l'accès en écriture (révoqué depuis les réglages Strava)
        p['write'] = False
        _sig_session(p)
        return out(done=0, autoriser=True)
    acts = get_strava_activities_cached()
    data = _activities_data('all', 'all', grid)
    done, lines = 0, []
    for act_id in todo[:SIG_PER_CALL]:
        status, sig = _sig_one(aid, act_id, acts, data, grid, token, p['all'])
        _sig_unqueue(act_id)
        if status == 'droits':
            p['write'] = False
            _sig_session(p)
            return out(done=done, autoriser=True)
        if status == 'erreur': break
        if status == 'ok':
            done += 1
            lines.append(sig['text'])
    return out(done=done, lignes=lines, more=len(todo) > SIG_PER_CALL)

# ------------------------------------------------------------
# Signature automatique : Strava prévient Unlock à chaque nouvelle sortie (webhook)
# ------------------------------------------------------------
# 1. Strava appelle POST /strava/webhook dès qu'une sortie est créée. Il faut répondre en moins de 2 s :
#    la sortie est seulement mise en file (signature_file), si l'athlète a activé la signature.
# 2. Toutes les minutes, Supabase (pg_cron) appelle POST /api/cron/signature, mais seulement s'il y a quelque
#    chose en file. Unlock relit alors l'historique de l'athlète sur Strava avec le jeton de la signature,
#    calcule la phrase comme à l'ouverture de la carte, puis l'écrit.
# 3. Une sortie pas encore visible chez Strava, ou Strava indisponible : réessayée plus tard (2, 4, 8… minutes),
#    abandonnée après SIG_QUEUE_TRIES essais. Les sports sans GPS finissent ainsi abandonnés sans rien écrire.
# Bonus : quand un athlète retire l'accès à Unlock depuis Strava, le webhook le dit et ses données sont effacées.
# Mise en place : migration 2026-12-12_signature_auto.sql, puis bouton « Activer » dans l'admin (abonnement Strava).
SIG_QUEUE_DELAY_MIN = 2      # attente après l'envoi de la sortie (le temps que l'utilisateur écrive sa description)
SIG_QUEUE_TRIES = 6
SIG_CRON_BUDGET_S = 6.0      # au-delà, on s'arrête : la suite part au passage suivant (limite de 10 s de Vercel)
_KV_CACHE = {}

def _kv_get(key, max_age=60):
    hit = _KV_CACHE.get(key)
    if hit and time.time() - hit[0] < max_age: return hit[1]
    v = None
    if DB_URL:
        try:
            with _engine().connect() as conn:
                v = conn.execute(text("SELECT value FROM app_kv WHERE key = :k"), {"k": key}).scalar()
        except Exception:
            v = None
    _KV_CACHE[key] = (time.time(), v)
    return v

def _webhook_token():
    """Jeton de vérification de l'abonnement Strava, dérivé de SECRET_KEY (aucune variable de plus à créer)."""
    return hmac.new(app.secret_key.encode(), b'unlock-strava-webhook', hashlib.sha256).hexdigest()[:32]

def sig_auto():
    """Vrai si l'abonnement aux nouvelles sorties est en place (la ligne arrive sans ouvrir Unlock)."""
    v = _kv_get('strava_webhook')
    return bool(v and v.get('id'))

def _sig_unqueue(act_id):
    try:
        with _engine().begin() as conn:
            conn.execute(text("DELETE FROM signature_file WHERE activity_id = :i"), {"i": str(act_id)})
    except Exception:
        pass   # migration 2026-12-12 pas encore faite

def _sig_retry(conn, act_ids):
    """Réessai plus tard (2, 4, 8… minutes), abandon après SIG_QUEUE_TRIES essais."""
    if not act_ids: return
    conn.execute(text("""UPDATE signature_file SET essais = essais + 1,
                           apres = NOW() + make_interval(mins => LEAST(60, POWER(2, essais + 1)::int))
                         WHERE activity_id = ANY(:i)"""), {"i": [str(x) for x in act_ids]})
    conn.execute(text("DELETE FROM signature_file WHERE activity_id = ANY(:i) AND essais >= :m"),
                 {"i": [str(x) for x in act_ids], "m": SIG_QUEUE_TRIES})

@app.route('/strava/webhook', methods=['GET', 'POST'])
def strava_webhook():
    if request.method == 'GET':   # validation de l'abonnement par Strava
        if request.args.get('hub.mode') == 'subscribe' and secrets.compare_digest(
                (request.args.get('hub.verify_token') or '').encode(), _webhook_token().encode()):
            return jsonify({"hub.challenge": request.args.get('hub.challenge', '')})
        return jsonify({"error": "Jeton invalide"}), 403
    ev = request.get_json(silent=True) or {}
    sub = _kv_get('strava_webhook', max_age=300) or {}
    if not sub.get('id') or str(ev.get('subscription_id')) != str(sub.get('id')):
        return jsonify({"ok": True})   # événement qui ne vient pas de notre abonnement : ignoré
    try:
        owner, obj, kind = int(ev.get('owner_id')), ev.get('object_id'), ev.get('aspect_type')
    except (TypeError, ValueError):
        return jsonify({"ok": True})
    try:
        if ev.get('object_type') == 'athlete' and str((ev.get('updates') or {}).get('authorized')).lower() == 'false':
            # Accès retiré depuis Strava : tout ce qui concerne l'athlète est effacé (Strava API Policy)
            _purge_user(None, owner, 'revocation_strava')
            log_event('delete', owner)
        elif ev.get('object_type') == 'activity' and kind == 'create' and obj:
            with _engine().begin() as conn:
                conn.execute(text("""INSERT INTO signature_file (activity_id, athlete_id, apres)
                                     SELECT :i, :a, NOW() + make_interval(mins => :d) FROM strava_users
                                     WHERE athlete_id = :a AND sig_on AND sig_write
                                       AND NOT EXISTS (SELECT 1 FROM signature_sorties WHERE activity_id = :i)
                                     ON CONFLICT (activity_id) DO NOTHING"""),
                             {"i": str(obj), "a": owner, "d": SIG_QUEUE_DELAY_MIN})
        elif ev.get('object_type') == 'activity' and kind == 'delete' and obj:
            _sig_unqueue(obj)
    except Exception as e:
        print(f"Webhook Strava : {e}")
    return jsonify({"ok": True})   # toujours 200, sinon Strava renvoie l'événement

def _sig_auto_athlete(aid, ids):
    """Signe les sorties en file d'un athlète, hors de toute visite (session de travail créée pour lui)."""
    with app.test_request_context('/api/cron/signature'):
        p = _sig_prefs(aid)
        with _engine().begin() as conn:
            if not (p and p['on'] and p['write'] and p['since']):
                conn.execute(text("DELETE FROM signature_file WHERE athlete_id = :a"), {"a": aid})
                return 0
        try:
            token = _sig_token_or_off(aid)
        except _SigNetwork:
            token = False
        if token is None:
            with _engine().begin() as conn:
                conn.execute(text("DELETE FROM signature_file WHERE athlete_id = :a"), {"a": aid})
            return 0
        if token is False or not _quota_ok():
            with _engine().begin() as conn: _sig_retry(conn, ids)
            return 0
        # Sans jeton de renouvellement en session : _valid_token() garde celui-ci (valable encore au moins 5 min)
        session.update(access_token=token, athlete_id=aid, expires_at=time.time() + 290)
        try:
            for _ in range(3):   # historique long : on finit de le lire, sinon un bloc « nouveau » pourrait être faux
                if not _hist_pending(): break
                if _hist_chunk().get('paused'): break
            if _hist_pending(): raise RuntimeError("historique incomplet")
            acts = get_strava_activities_cached()
            grid = p.get('grid') or 250
            data = _activities_data('all', 'all', grid)
            with _engine().connect() as conn:
                starts = {r.activity_id: r.start_epoch for r in conn.execute(text(
                    "SELECT activity_id, start_epoch FROM activities WHERE activity_id = ANY(:i)"), {"i": [str(x) for x in ids]})}
        except Exception as e:
            print(f"Signature automatique, lecture de {aid} : {e}")
            with _engine().begin() as conn: _sig_retry(conn, ids)
            return 0
        since, done, later = _sig_since(p), 0, []
        for act_id in ids:
            if act_id not in starts:   # pas encore chez Strava, ou sport sans GPS
                later.append(act_id); continue
            if starts[act_id] < since:   # sortie d'avant l'activation (ou trop ancienne)
                _sig_unqueue(act_id); continue
            status, _ = _sig_one(aid, act_id, acts, data, grid, token, p['all'])
            if status == 'erreur':
                later.append(act_id); continue
            _sig_unqueue(act_id)
            if status == 'droits': break
            done += status == 'ok'
        if later:
            with _engine().begin() as conn: _sig_retry(conn, later)
        return done

@app.route('/api/cron/signature', methods=['GET', 'POST'])
def cron_signature():
    """Appelé chaque minute par Supabase (pg_cron) quand des sorties attendent leur ligne. Même secret que le nettoyage."""
    cron_secret = (os.getenv('CRON_SECRET') or '').strip()
    auth_header = request.headers.get('Authorization') or ''
    if not cron_secret or not secrets.compare_digest(auth_header.encode(), f"Bearer {cron_secret}".encode()):
        return jsonify({"error": "Non autorisé"}), 401
    if not DB_URL or SIGNATURE_MODE == 'off': return jsonify({"done": 0})
    t0, done, athletes = time.time(), 0, 0
    with _engine().connect() as conn:
        rows = conn.execute(text("""SELECT athlete_id, array_agg(activity_id ORDER BY recu_at) AS ids FROM signature_file
                                    WHERE apres <= NOW() GROUP BY athlete_id ORDER BY MIN(recu_at) LIMIT 5""")).fetchall()
    for r in rows:
        if time.time() - t0 > SIG_CRON_BUDGET_S: break
        try:
            done += _sig_auto_athlete(r.athlete_id, list(r.ids))
        except Exception as e:
            print(f"Signature automatique, athlète {r.athlete_id} : {e}")
        athletes += 1
    return jsonify({"done": done, "athletes": athletes, "duree_s": round(time.time() - t0, 2)})

@app.route('/api/admin/webhook', methods=['GET', 'POST', 'DELETE'])
def admin_webhook():
    """Abonnement Strava aux nouvelles sorties (un seul pour toute l'appli). GET : état. POST : créer. DELETE : supprimer."""
    if not is_admin(): return jsonify({"error": "Introuvable"}), 404
    if request.method != 'GET' and not _csrf_ok(request.headers.get('X-CSRF')): abort(400)
    base = "https://www.strava.com/api/v3/push_subscriptions"
    creds = {'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET}
    callback = url_for('strava_webhook', _external=True, _scheme='https')
    try:
        if request.method == 'POST':
            r = requests.post(base, data={**creds, 'callback_url': callback, 'verify_token': _webhook_token()}, timeout=15)
            if r.status_code not in (200, 201):
                return jsonify({"error": f"Strava a refusé l'abonnement ({r.status_code}) : {r.text[:300]}"}), 502
        elif request.method == 'DELETE':
            cur = _kv_get('strava_webhook', max_age=0) or {}
            if cur.get('id'):
                requests.delete(f"{base}/{cur['id']}", params=creds, timeout=15)
            kv_set('strava_webhook', {})
            _KV_CACHE.pop('strava_webhook', None)
            return jsonify({"active": False})
        r = requests.get(base, params=creds, timeout=15)
        subs = r.json() if r.status_code == 200 else []
        if not isinstance(subs, list): subs = []
    except Exception as e:
        return jsonify({"error": f"Strava injoignable : {e}"}), 502
    sub = subs[0] if subs else None
    kv_set('strava_webhook', {'id': sub['id'], 'callback': sub.get('callback_url')} if sub else {})
    _KV_CACHE.pop('strava_webhook', None)
    queue = None
    try:
        with _engine().connect() as conn:
            queue = conn.execute(text("SELECT COUNT(*) FROM signature_file")).scalar()
    except Exception:
        pass
    return jsonify({"active": bool(sub), "callback": sub and sub.get('callback_url'), "expected": callback, "queue": queue,
                    "cron": bool(os.getenv('CRON_SECRET'))})


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith('/api/'):
        return jsonify({"error": "Introuvable"}), 404
    return render_template('error.html', code=404, title="Page introuvable",
                           message="Cette page n'existe pas ou n'est plus disponible."), 404

if __name__ == '__main__':
    app.run(debug=True, port=5000)