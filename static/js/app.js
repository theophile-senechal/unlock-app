/* UNLOCK: shared front-end helpers (loader, sheets, PWA install, toasts) */
(function () {
  'use strict';

  const U = (window.Unlock = window.Unlock || {});

  /* ---------------- Mesure d'usage ----------------
     Unlock.track(nom, {d, v}) : remplacé par static/js/track.js quand la mesure est active.
     Sinon (admin, refus, page de connexion) : ne fait rien. */
  const TRACKING = !!window.UNLOCK_TRACK;
  U.track = function (ev, opt) { if (TRACKING) (U._trackQueue = U._trackQueue || []).push([ev, opt]); };
  U.track.watching = function () {};
  // Site d'où vient la personne, gardé pour l'onglet avant le passage par Strava (jamais l'adresse complète)
  try {
    if (!sessionStorage.getItem('u.ref') && document.referrer) {
      const h = new URL(document.referrer).hostname.replace(/^www\./, '').toLowerCase();
      if (h && h !== location.hostname && !/(^|\.)strava\.com$/.test(h)) sessionStorage.setItem('u.ref', h.slice(0, 80));
    }
  } catch (e) {}

  /* ---------------- Sports ---------------- */
  U.SPORTS = {
    // Sports suivis : à pied ou à vélo (ski, natation et sports virtuels ne débloquent rien)
    Run: 'Course à pied', TrailRun: 'Trail', Ride: 'Vélo', GravelRide: 'Gravel', 'E-BikeRide': 'Vélo électrique',
    Velomobile: 'Vélomobile', Hike: 'Randonnée', Walk: 'Marche', Snowshoe: 'Raquettes'
  };
  U.sportLabel = (code) => U.SPORTS[code] || code;

  /* Icônes au trait (même jeu que les pages, voir icons.py) */
  U.icon = (name, cls = 'i') => `<svg class="${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${(window.UNLOCK_ICONS || {})[name] || ''}</svg>`;

  U.esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  U.fmt = (n, d = 0) => Number(n || 0).toLocaleString('fr-FR', { minimumFractionDigits: d, maximumFractionDigits: d }).replace(/\u202f/g, '\u00a0');

  /* ---------------- Fond de carte ----------------
     CARTO (clair, épuré) si une clé est configurée, sinon OpenStreetMap passé en gris clair. */
  U.baseLayer = function (map) {
    const key = (window.UNLOCK_CONFIG || {}).cartoKey;
    const osm = '© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>';
    map.attributionControl.setPrefix(false);
    if (key) {
      return L.tileLayer('https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png?key=' + encodeURIComponent(key), {
        maxZoom: 19, subdomains: 'abcd',
        attribution: osm + ' © <a href="https://carto.com/attributions" target="_blank" rel="noopener">CARTO</a>'
      }).addTo(map);
    }
    map.getContainer().classList.add('map--osm');
    return L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19, attribution: osm }).addTo(map);
  };

  /* Emprise d'un bloc carré : la largeur en longitude dépend de la latitude */
  U.cellBounds = function (lat, lon, size) {
    const w = size / Math.max(0.05, Math.cos(lat * Math.PI / 180));
    return [[lat - size / 2, lon - w / 2], [lat + size / 2, lon + w / 2]];
  };

  /* ---------------- Fetch ---------------- */
  U.getJSON = async function (url) {
    const res = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
    if (res.status === 401) { window.location.href = '/login'; throw new Error('auth'); }
    if (!res.ok) throw new Error('HTTP ' + res.status);
    // Première synchro avec un long historique : la suite se lit en arrière-plan une fois la page affichée
    if (res.headers.get('X-Unlock-Historique') === '1') setTimeout(() => U.history.start(), 1500);
    return res.json();
  };

  /* ---------------- Contour d'une commune à la demande ----------------
     La carte n'envoie les contours que des 150 premières communes (réponse légère). Pour les autres, on charge
     le contour public (/api/commune/<code>/contour, mis en cache) et on garde sa plus grande partie, comme le serveur. */
  const outlineReq = {};
  const ringArea = (r) => { let a = 0; for (let i = 0, j = r.length - 1; i < r.length; j = i++) a += (r[j][1] + r[i][1]) * (r[j][0] - r[i][0]); return Math.abs(a); };
  U.ensureOutline = function (city) {
    if (!city) return Promise.resolve(false);
    if (city.outline) return Promise.resolve(true);
    if (!city.code) return Promise.resolve(false);
    if (!outlineReq[city.code]) outlineReq[city.code] = U.getJSON(`/api/commune/${encodeURIComponent(city.code)}/contour`)
      .then((r) => { const polys = (r && r.shape) || []; if (!polys.length) return null;
        return polys.map((p) => p[0]).filter(Boolean).sort((a, b) => ringArea(b) - ringArea(a))[0] || null; })
      .catch(() => null);
    return outlineReq[city.code].then((ring) => { if (ring) city.outline = ring; return !!ring; });
  };

  /* ---------------- Historique ancien, lu par morceaux ----------------
     La carte s'affiche avec les 2 000 activités les plus récentes. Le reste arrive ensuite, quelques secondes
     par morceau, tant que le quota Strava le permet (sinon, reprise à la page suivante).
     Une page peut définir Unlock.onHistory() pour recharger ses données à la fin. */
  U.history = (function () {
    let running = false;
    const LOCK = 'u.hist', wait = (ms) => new Promise((r) => setTimeout(r, ms));
    const locked = () => { try { return Date.now() - (+localStorage.getItem(LOCK) || 0) < 20000; } catch (e) { return false; } };
    const lock = (on) => { try { on ? localStorage.setItem(LOCK, String(Date.now())) : localStorage.removeItem(LOCK); } catch (e) {} };
    async function step() {
      const res = await fetch('/api/historique', { method: 'POST', credentials: 'same-origin',
        headers: { Accept: 'application/json', 'X-CSRF': (window.UNLOCK_CONFIG || {}).csrf || '' } });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      return res.json();
    }
    async function start() {
      if (running || locked() || !(window.UNLOCK_CONFIG || {}).csrf) return;
      running = true; lock(true);
      let added = 0, announced = false;
      try {
        for (let i = 0; i < 40; i++) {
          const r = await step(); lock(true);
          if (r.paused) { if (added) U.track('historique', { d: 'pause', v: added }); break; }
          added += r.added || 0;
          if (r.done) {
            if (added) {
              U.toast(r.capped ? 'Historique chargé, vos 10\u00a0000 sorties les plus récentes' : 'Tout votre historique est chargé', 'check');
              U.track('historique', { d: r.capped ? 'plafond' : 'complet', v: added });
              if (typeof U.onHistory === 'function') U.onHistory();
            }
            break;
          }
          U.toast(r.jusqu_a ? `Historique chargé jusqu\u2019à ${r.jusqu_a}` : 'Chargement de votre historique…', 'clock', 9000);
          if (!announced) { announced = true; U.track('historique', { d: 'debut' }); }
          await wait(900);
        }
      } catch (e) { /* réseau ou serveur : on reprendra à la prochaine page */ }
      running = false; lock(false);
    }
    return { start };
  })();

  /* ---------------- Full-screen loader ---------------- */
  const loader = () => document.getElementById('loader');
  let msgTimer = null, patienceTimers = [];
  // Messages affichés si le chargement dure, selon la situation connue du serveur :
  // 'first' = 1re connexion (tout l'historique Strava est lu), 'refresh' = relecture après quelques jours, 'fast' = cache prêt
  U.sync = (window.UNLOCK_CONFIG || {}).sync || 'fast';
  const PATIENCE = {
    first: [
      [15000, 'Encore un peu de patience. La première connexion lit vos sorties Strava récentes.'],
      [45000, 'Ça peut prendre un moment si vous avez beaucoup de sorties. Les prochaines ouvertures seront quasi instantanées.'],
      [120000, 'Toujours en cours… Merci pour votre patience. Ne fermez pas la page.']
    ],
    refresh: [
      [15000, 'On relit votre historique Strava après quelques jours d\u2019absence.'],
      [60000, 'Encore un instant, ensuite tout sera de nouveau rapide.'],
      [120000, 'Toujours en cours… Merci pour votre patience. Ne fermez pas la page.']
    ],
    fast: [
      [12000, 'Encore quelques secondes…'],
      [45000, 'Toujours en cours… Merci pour votre patience.']
    ]
  }[U.sync] || [];
  function setHint(el, text) {
    let h = el.querySelector('.loader__hint');
    if (!h) { h = document.createElement('p'); h.className = 'loader__hint'; el.querySelector('.loader__msg').after(h); }
    h.classList.add('is-fading');
    setTimeout(() => { h.textContent = text; h.classList.remove('is-fading'); }, 250);
  }
  U.loader = {
    show(messages) {
      const el = loader(); if (!el) return;
      el.classList.remove('is-hidden');
      const msgEl = el.querySelector('.loader__msg');
      clearInterval(msgTimer); patienceTimers.forEach(clearTimeout);
      if (msgEl && messages && messages.length) {
        // Les étapes défilent une fois puis restent sur la dernière (pas de boucle trompeuse)
        let i = 0; msgEl.textContent = messages[0];
        msgTimer = setInterval(() => {
          if (i >= messages.length - 1) { clearInterval(msgTimer); return; }
          i += 1;
          msgEl.classList.add('is-fading');
          setTimeout(() => { msgEl.textContent = messages[i]; msgEl.classList.remove('is-fading'); }, 250);
        }, 4000);
      }
      patienceTimers = PATIENCE.map(([ms, text]) => setTimeout(() => setHint(el, text), ms));
    },
    hide() {
      const el = loader(); if (el) el.classList.add('is-hidden');
      clearInterval(msgTimer); patienceTimers.forEach(clearTimeout);
    }
  };

  /* Busy pill for refreshes that shouldn't block the screen */
  let busyTimer = null;
  let busyWanted = false;   // un « off » très rapide ne doit pas être suivi d'un affichage différé
  U.busy = {
    /* title : action en cours ; sub : précision (filtres…) ; opts.veil : voile flou sur le contenu */
    on(title, sub, opts) {
      const b = document.getElementById('busy'); if (!b) return;
      clearTimeout(busyTimer);
      document.getElementById('busy-title').textContent = title || 'Mise à jour…';
      document.getElementById('busy-sub').textContent = sub || '';
      b.classList.toggle('working--veil', !!(opts && opts.veil));
      busyWanted = true;
      b.hidden = false; requestAnimationFrame(() => { if (busyWanted) b.classList.add('is-on'); });
    },
    off() {
      const b = document.getElementById('busy'); if (!b) return;
      busyWanted = false;
      b.classList.remove('is-on');
      busyTimer = setTimeout(() => { b.hidden = true; }, 260);
    }
  };

  /* ---------------- Toast ---------------- */
  let toastTimer = null;
  /* Message bref en bas de l'écran. `icon` (facultatif) : nom d'une icône du jeu Unlock, affichée devant le texte. */
  U.toast = function (text, icon, ms) {
    let t = document.getElementById('toast');
    if (!t) { t = document.createElement('div'); t.id = 'toast'; t.className = 'toast'; t.setAttribute('role', 'status'); document.body.appendChild(t); }
    t.innerHTML = (icon && (window.UNLOCK_ICONS || {})[icon] ? U.icon(icon, 'i toast__i') : '') + `<span>${U.esc(text)}</span>`;
    t.classList.add('is-on');
    clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove('is-on'), ms || 3200);
  };

  /* ---------------- Sheets ---------------- */
  let lastFocus = null;
  U.openSheet = function (id) {
    const s = document.getElementById(id); if (!s) return;
    lastFocus = document.activeElement;
    s.classList.add('is-open'); s.setAttribute('aria-hidden', 'false');
    // Focus sur un bouton plutôt qu'un champ (évite d'ouvrir le clavier / une liste de recherche à l'ouverture)
    const focusable = s.querySelector('[autofocus]') || s.querySelector('button:not([hidden]), a[href]');
    setTimeout(() => focusable && focusable.focus({ preventScroll: true }), 60);
    const p = s.querySelector('.sheet__panel'); if (p) { p.scrollTop = 0; requestAnimationFrame(() => moreHint(p)); setTimeout(() => moreHint(p), 320); }
  };
  // Fondu en bas d'une fenêtre tant qu'il reste du contenu à faire défiler
  function moreHint(p) { p.classList.toggle('has-more', p.scrollTop + p.clientHeight < p.scrollHeight - 6); }
  document.addEventListener('scroll', (e) => { if (e.target.classList && e.target.classList.contains('sheet__panel')) moreHint(e.target); }, true);
  window.addEventListener('resize', () => document.querySelectorAll('.sheet.is-open .sheet__panel').forEach(moreHint));
  U.closeSheet = function (id) {
    const s = id ? document.getElementById(id) : document.querySelector('.sheet.is-open');
    if (!s || s.dataset.locked) return;          // fenêtre obligatoire (accord des CGU)
    s.classList.remove('is-open'); s.setAttribute('aria-hidden', 'true');
    if (lastFocus && lastFocus.focus) lastFocus.focus({ preventScroll: true });
  };
  document.addEventListener('click', (e) => {
    const open = e.target.closest('[data-sheet-open]');
    // Fenêtre absente sur cette page : un lien suit simplement son adresse (ex. « Soutenir » -> Ko-fi)
    if (open && document.getElementById(open.dataset.sheetOpen)) { e.preventDefault(); U.openSheet(open.dataset.sheetOpen); return; }
    if (open) return;
    const close = e.target.closest('[data-sheet-close]');
    if (close) { e.preventDefault(); U.closeSheet(close.closest('.sheet') && close.closest('.sheet').id); }
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') U.closeSheet(); });

  /* ---------------- Copier dans le presse-papiers ---------------- */
  document.addEventListener('click', async (e) => {
    const b = e.target.closest('[data-copy]'); if (!b) return;
    try {
      await navigator.clipboard.writeText(b.dataset.copy);
      U.track('copier_id');
      U.toast('Identifiant copié');
      b.classList.add('is-done'); setTimeout(() => b.classList.remove('is-done'), 1500);
    } catch (err) {
      const t = document.getElementById('my-athlete-id');
      if (t) { const r = document.createRange(); r.selectNodeContents(t); const sel = getSelection(); sel.removeAllRanges(); sel.addRange(r); }
      U.toast('Sélectionné : copiez avec Ctrl+C');
    }
  });

  /* ---------------- PWA ---------------- */
  const isStandalone = () => window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
  const ua = navigator.userAgent || '';
  const isIOS = /iphone|ipad|ipod/i.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  let deferredPrompt = null;

  function refreshInstallButtons() {
    const canShow = !isStandalone() && (deferredPrompt || isIOS);
    document.querySelectorAll('[data-install]').forEach((b) => { b.hidden = !canShow; });
  }

  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault(); deferredPrompt = e; refreshInstallButtons();
    // Une fois par onglet : le navigateur propose l'installation (bouton visible dans le menu)
    try { if (!sessionStorage.getItem('u.pp')) { sessionStorage.setItem('u.pp', '1'); U.track('pwa_propose'); } } catch (err) {}
  });
  window.addEventListener('appinstalled', () => { deferredPrompt = null; refreshInstallButtons(); U.track('pwa_installee', { d: 'android_pc' }); U.toast('Unlock est installée sur votre appareil'); });

  /* Télécharger mes chiffres : zip de fichiers CSV et GeoJSON, calculé à la demande (Menu) */
  let exporting = false;
  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-export]'); if (!btn) return;
    e.preventDefault();
    if (exporting) return;
    exporting = true; btn.setAttribute('aria-busy', 'true');
    U.closeSheet('sheet-menu');
    const hasLoader = !!document.getElementById('loader');
    if (hasLoader) U.loader.show(['Préparation de vos chiffres…', 'Calcul de vos communes mois par mois…', 'Création du fichier…']);
    else U.toast('Préparation de vos chiffres…', 'download');
    try {
      const r = await fetch('/api/export', { credentials: 'same-origin' });
      if (r.status === 401) { location.href = '/login?error=expired'; return; }
      if (!r.ok) throw new Error(r.status);
      const blob = await r.blob();
      const m = /filename="([^"]+)"/.exec(r.headers.get('Content-Disposition') || '');
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob); a.download = m ? m[1] : 'unlock-chiffres.zip';
      document.body.appendChild(a); a.click();
      setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 2000);
      U.track('export_csv');
      U.toast('Vos chiffres sont téléchargés', 'check');
    } catch (err) {
      U.track('export_echec');
      U.toast("Le téléchargement n'a pas abouti. Réessayez dans un instant.", 'alert');
    } finally {
      if (hasLoader) U.loader.hide();
      exporting = false; btn.removeAttribute('aria-busy');
    }
  });

  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-install]'); if (!btn) return;
    e.preventDefault();
    U.closeSheet('sheet-menu');
    U.track('pwa_clic', { d: isIOS ? 'ios' : 'invite' });
    if (deferredPrompt) {
      deferredPrompt.prompt();
      const { outcome } = await deferredPrompt.userChoice;
      deferredPrompt = null; refreshInstallButtons();
      if (outcome === 'dismissed') { U.track('pwa_refusee'); U.toast('Installation annulée. Le bouton reste dans le menu.'); }
    } else if (isIOS) {
      U.track('pwa_guide_ios');
      setTimeout(() => U.openSheet('sheet-ios'), 50);
    }
  });

  if ('serviceWorker' in navigator && window.isSecureContext) {
    window.addEventListener('load', () => { navigator.serviceWorker.register('/sw.js').catch(() => {}); });
  }

  document.addEventListener('DOMContentLoaded', () => {
    refreshInstallButtons();
    if (isStandalone()) document.documentElement.classList.add('is-standalone');
    // Historique ancien encore à lire (connexion précédente interrompue, ou pause pour le quota) : on reprend
    if ((window.UNLOCK_CONFIG || {}).hist) setTimeout(() => U.history.start(), 2500);
  });
})();

/* ------------------------------------------------------------
   Animations (v61) : chiffres qui montent, barres qui se remplissent,
   cartes en cascade, pastille des sélecteurs qui glisse.
   Aucun style au repos ne change. Coupé si « réduire les animations » est activé.
   ------------------------------------------------------------ */
(() => {
  if (!('IntersectionObserver' in window) || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const ease = (p) => 1 - Math.pow(1 - p, 3);
  const fmt = (n, d) => n.toLocaleString('fr-FR', { minimumFractionDigits: d, maximumFractionDigits: d }).replace(/ /g, ' ');
  const shown = (el) => el.getClientRects().length > 0;

  /* 1. Chiffres qui montent jusqu'à leur valeur, dès qu'ils sont à l'écran.
        Seulement les valeurs purement numériques (« 1 156 », « 12 % », « 762 », « +5,5 % ») :
        pas les dates (« Janvier 2026 ») ni les créneaux (« 18 h – 21 h »). */
  const NUM = '.kpi__val, .stat__val[id], .stat__val > span[id], .city__pct, #dk-visited';
  const parse = (s) => {
    const m = String(s).replace(/[  ]/g, ' ').trim().match(/^([+]?)(\d{1,3}(?: \d{3})*|\d+)(,\d+)?( ?(?:%|km|pts?|blocs?))?$/);
    if (!m) return null;
    return { pre: m[1], n: parseFloat((m[2] + (m[3] || '')).replace(/ /g, '').replace(',', '.')), dec: m[3] ? m[3].length - 1 : 0, post: (m[4] || '').replace(' ', ' ') };
  };
  const pending = new Map();
  function run(el, v) {
    const from = el.__mLast || 0, final = el.__mFinal; el.__mLast = v.n;
    if (from === v.n) { el.textContent = el.__mSet = final; return; }
    const t0 = performance.now(), dur = from ? 500 : 750;
    const step = (now) => {
      if (el.__mFinal !== final) return;                       // une nouvelle valeur est arrivée entre-temps
      const p = Math.min(1, (now - t0) / dur);
      el.textContent = el.__mSet = p < 1 ? v.pre + fmt(from + (v.n - from) * ease(p), v.dec) + v.post : final;
      if (p < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }
  const numIO = new IntersectionObserver((es) => es.forEach((e) => {
    if (!e.isIntersecting || !pending.has(e.target)) return;
    const v = pending.get(e.target); pending.delete(e.target); numIO.unobserve(e.target); run(e.target, v);
  }), { threshold: .3 });
  function onNumber(el) {
    if (el.textContent === el.__mSet) return;                  // c'est nous qui venons d'écrire
    const txt = el.textContent, v = parse(txt);
    if (!v || !shown(el)) { el.__mLast = v ? v.n : 0; el.__mFinal = txt; return; }
    el.__mFinal = txt; pending.set(el, v);
    el.textContent = el.__mSet = v.pre + fmt(el.__mLast || 0, v.dec) + v.post;
    numIO.unobserve(el); numIO.observe(el);
  }

  /* 2. Barres ajoutées avec leur largeur déjà fixée : elles partent de 0 */
  function growBars(root) {
    const bars = root.matches && root.matches('.bar__fill') ? [root] : root.querySelectorAll ? root.querySelectorAll('.bar__fill') : [];
    bars.forEach((b) => {
      const w = b.style.width; if (!w || w === '0px' || w === '0%' || !shown(b)) return;
      b.style.width = '0'; requestAnimationFrame(() => requestAnimationFrame(() => { b.style.width = w; }));
    });
  }

  /* 4. Cartes qui arrivent en cascade quand elles entrent à l'écran */
  const rvIO = new IntersectionObserver((es) => {
    es.filter((e) => e.isIntersecting).forEach((e, i) => {
      e.target.style.transitionDelay = `${Math.min(i, 6) * 70}ms`; e.target.classList.add('m-in'); rvIO.unobserve(e.target);
      setTimeout(() => { e.target.style.transitionDelay = ''; }, 1200);
    });
  }, { threshold: .08 });
  document.querySelectorAll('main .surface, main .kpi, .panel .stat').forEach((el) => {
    if (el.parentElement && el.parentElement.closest('.m-rv')) return;   // une seule animation par bloc
    el.classList.add('m-rv'); rvIO.observe(el);
  });

  /* 6. Sélecteurs (Tracés / Blocs / Communes / France, etc.) : la pastille glisse */
  function setupSeg(seg) {
    if (seg.__mInd) return;
    const ind = document.createElement('span'); ind.className = 'seg__ind'; ind.setAttribute('aria-hidden', 'true'); seg.__mInd = ind;
    const on = seg.querySelector('.seg__btn[aria-pressed="true"]');
    const cs = on ? getComputedStyle(on) : null;
    ind.style.background = cs && cs.backgroundColor !== 'rgba(0, 0, 0, 0)' ? cs.backgroundColor : 'var(--ink)';
    if (cs) ind.style.boxShadow = cs.boxShadow;
    seg.prepend(ind); seg.classList.add('m-ind');
    const place = (instant) => {
      if (!seg.contains(ind)) seg.prepend(ind);
      const b = seg.querySelector('.seg__btn[aria-pressed="true"]');
      if (!b || !b.offsetWidth) { ind.style.opacity = '0'; return; }
      if (instant) ind.style.transition = 'none';
      ind.style.opacity = '1'; ind.style.top = b.offsetTop + 'px'; ind.style.height = b.offsetHeight + 'px';
      ind.style.width = b.offsetWidth + 'px'; ind.style.transform = `translateX(${b.offsetLeft}px)`;
      if (instant) { void ind.offsetWidth; ind.style.transition = ''; }
    };
    place(true);
    new MutationObserver(() => place(false)).observe(seg, { subtree: true, childList: true, attributes: true, attributeFilter: ['aria-pressed'] });
    if ('ResizeObserver' in window) new ResizeObserver(() => place(true)).observe(seg);
  }
  document.querySelectorAll('.seg').forEach(setupSeg);

  /* Un seul observateur pour tout ce qui arrive après le chargement */
  new MutationObserver((ms) => ms.forEach((m) => {
    const t = m.target.nodeType === 3 ? m.target.parentElement : m.target;
    if (!t || !t.closest) return;
    const num = t.closest(NUM); if (num) onNumber(num);
    m.addedNodes.forEach((n) => {
      if (n.nodeType !== 1) return;
      growBars(n);
      if (n.matches('.seg')) setupSeg(n); n.querySelectorAll('.seg').forEach(setupSeg);
    });
  })).observe(document.body, { subtree: true, childList: true, characterData: true });
})();

/* ============================================================
   Signature Strava (v61) : réglage (menu), carte de découverte et ajout de la ligne après le chargement de la carte.
   La ligne n'est ajoutée que si l'utilisateur l'a activée. Le serveur décide de tout (sorties concernées, phrase).
   ============================================================ */
(() => {
  const U = window.Unlock, C = window.UNLOCK_CONFIG || {};
  if (!C.sig) return;
  const S = C.sig, $ = (id) => document.getElementById(id);
  const store = {
    get() { try { return JSON.parse(localStorage.getItem('unlock.sigcard') || '{}'); } catch (e) { return {}; } },
    set(v) { try { localStorage.setItem('unlock.sigcard', JSON.stringify(Object.assign(this.get(), v))); } catch (e) { /* stockage bloqué */ } },
  };
  // L'adresse du site ne se coupe jamais en fin de ligne (« unlock- / app.fr »)
  const lineHTML = (t) => U.esc(t).replace(/unlock-app\.fr$/, '<span style="white-space:nowrap">unlock-app.fr</span>');
  const grid = () => { const g = $('grid-select'); return g && g.value ? g.value : '250'; };
  async function post(url, body) {
    const r = await fetch(url, { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-CSRF': C.csrf || '' }, body: JSON.stringify(body || {}) });
    if (r.status === 401) { window.location.href = '/login'; throw new Error('auth'); }
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.json();
  }

  /* Retour de Strava après la demande d'accord */
  const q = new URLSearchParams(location.search), ret = q.get('signature');
  if (ret) {
    const msg = { ok: ['Signature activée. Vos prochaines sorties auront leur ligne Unlock.', 'check'],
      refus: ["Strava n'a pas donné l'accès en écriture. La signature reste désactivée.", 'info'],
      compte: ["Ce n'est pas le compte Strava connecté à Unlock. Rien n'a changé.", 'alert'],
      erreur: ["L'activation n'a pas abouti. Réessayez dans un instant.", 'alert'] }[ret];
    if (msg) setTimeout(() => U.toast(msg[0], msg[1], 5200), 400);
    if (ret === 'ok') U.track('signature_reglage', { d: 'activee' });
    q.delete('signature');
    history.replaceState(null, '', location.pathname + (q.toString() ? '?' + q : '') + location.hash);
  }

  /* ---------- Réglage (fenêtre du menu) ---------- */
  // État réel relu sur le serveur à chaque ouverture et à chaque chargement de la carte (jamais celui gardé sur l'appareil)
  let state = { on: S.on, all: false, write: S.write, preview: undefined }, loaded = false;
  const sync = (r) => { if (r && 'on' in r) Object.assign(state, { on: !!r.on, write: !!r.write, all: !!r.all }); };
  function paint() {
    const on = $('sig-on'), all = $('sig-all'); if (!on) return;
    const active = state.on && state.write;
    on.checked = active; all.checked = state.all;
    on.disabled = !loaded; all.disabled = !loaded || !active;   // pas de clic avant de connaître les vrais réglages
    $('sig-all-row').classList.toggle('is-off', !active);
    $('sig-on-sub').hidden = state.write;
    $('sig-renew').hidden = !(state.on && !state.write);
    const sub = $('sig-menu-sub'); if (sub) sub.textContent = state.on ? (state.write ? 'Activée' : 'Accès Strava à renouveler') : 'Désactivée';
    const box = $('sig-prev'), p = state.preview;
    let txt, empty = true;
    if (p === undefined) txt = 'Calcul de l’aperçu…';
    else if (p === null) txt = 'Aperçu indisponible pour le moment.';
    else if (state.all && p.line_all) { txt = p.line_all; empty = false; }
    else if (p.line) { txt = p.line; empty = false; }
    else txt = 'Votre dernière sortie n’a pas de nouveau bloc. Rien ne serait ajouté.';
    box.innerHTML = empty ? U.esc(txt) : lineHTML(txt); box.parentElement.classList.toggle('is-empty', empty);
  }
  async function loadState() {
    loaded = false; paint();
    try {
      const r = await U.getJSON(`/api/signature?apercu=1&grid=${encodeURIComponent(grid())}`);
      state = { on: r.on, all: r.all, write: r.write, preview: r.missing ? null : (r.preview === undefined ? null : r.preview) };
      loaded = !r.missing;
    } catch (e) { state.preview = null; }
    paint();
  }
  async function save(body, row) {
    row && row.classList.add('is-busy');
    try {
      const r = await post('/api/signature', body);
      if (r.autoriser) { U.toast('Ouverture de Strava…', 'external'); window.location.href = r.autoriser; return; }
      if (r.error) throw new Error(r.error);
      Object.assign(state, { on: r.on, all: r.all, write: r.write });
      U.track('signature_reglage', { d: body.on === false ? 'desactivee' : body.on ? 'activee' : (r.all ? 'tout_oui' : 'tout_non') });
      if (body.on === false) U.toast('Signature désactivée. Rien ne sera ajouté à vos prochaines sorties.');
      else if (body.on) U.toast('Signature activée', 'check');
    } catch (e) {
      if (e.message !== 'auth') U.toast('Réglage impossible pour le moment. Réessayez dans un instant.', 'alert');
    } finally { row && row.classList.remove('is-busy'); paint(); }
  }
  document.addEventListener('click', (e) => { if (e.target.closest('[data-sheet-open="sheet-sig"]')) { paint(); loadState(); } });
  document.addEventListener('change', (e) => {
    if (e.target.id === 'sig-on') save({ on: e.target.checked }, $('sig-on-row'));
    if (e.target.id === 'sig-all') { state.all = e.target.checked; paint(); save({ all: e.target.checked }, $('sig-all-row')); }
  });

  /* ---------- Après le chargement de la carte ---------- */
  async function run(n) {
    try {
      const r = await post('/api/signature/run', { grid: +grid() });
      sync(r); paint();
      if (!r.on) { if (n === 0) setTimeout(discover, 3600); return; }   // après le message « commune la plus explorée »
      if (r.autoriser) return;
      if (r.done) U.toast(r.done > 1 ? `Ligne Unlock ajoutée à ${r.done} sorties Strava` : 'Ligne Unlock ajoutée à votre sortie Strava', 'check', 4200);
      if (r.more && n < 3) setTimeout(() => run(n + 1), 1500);
    } catch (e) { /* réessayé au prochain chargement */ }
  }
  function card(p) {
    const map = $('mapview'); if (!map || document.querySelector('.sigcard')) return;
    const el = document.createElement('div');
    el.className = 'sigcard'; el.setAttribute('role', 'dialog'); el.setAttribute('aria-labelledby', 'sigcard-t');
    el.innerHTML = `<div class="sigcard__top"><span class="sigcard__ic">${U.icon('unlock')}</span>
      <div style="min-width:0"><div class="sigcard__t" id="sigcard-t">${U.esc(p.text)}</div>
      <div class="sigcard__s">Partager ça avec vos abonnés Strava ?</div></div></div>
      <div class="sigcard__line">${lineHTML(p.line)}</div>
      <div class="sigcard__btns"><button type="button" class="btn btn--ghost" data-k="later">Plus tard</button>
      <button type="button" class="btn btn--primary" data-k="go">Activer</button></div>`;
    const close = (k) => { store.set({ snooze: Date.now() }); el.remove(); U.track('signature_carte', { d: k }); };
    el.addEventListener('click', (e) => {
      const b = e.target.closest('button'); if (!b) return;
      if (b.dataset.k === 'go') { U.track('signature_carte', { d: 'activer' }); store.set({ snooze: Date.now() }); el.remove(); save({ on: true }); }
      else close(b.dataset.k);
    });
    map.appendChild(el);
    U.track('signature_carte', { d: 'vue' });
  }
  async function discover() {
    const st = store.get(), now = Date.now();
    if (st.snooze && now - st.snooze < 30 * 864e5) return;      // « Plus tard » : pas avant 30 jours
    if (st.checked && now - st.checked < 6 * 36e5) return;      // au plus une vérification toutes les 6 h
    store.set({ checked: now });
    try {
      const r = await U.getJSON(`/api/signature?apercu=1&grid=${encodeURIComponent(grid())}`);
      const p = r.preview;
      if (!r.on && p && p.recent && p.line && ['pays', 'dep', 'commune', 'cap'].includes(p.kind)) card(p);
    } catch (e) { /* rien à montrer */ }
  }
  U.signatureAfterMap = () => run(0);
})();
