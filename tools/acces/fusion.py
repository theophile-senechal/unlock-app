"""Fusionne les calculs par fichier et écrit les fichiers de l'app.

    python tools/acces/fusion.py <dossier des .pkl> [data/acces]

Pour chaque département : ses blocs viennent de tous les fichiers qui contiennent ses communes.
Un bloc est accessible si AU MOINS UN fichier y trouve une voie à moins de la marge (le fichier du
département, ou celui d'un voisin pour un sentier qui longe la limite). Sinon il est inaccessible.
Les départements absents de ce calcul gardent leur fichier précédent.
"""
import os, sys, glob, json, pickle, datetime
from collections import defaultdict
import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))
import acces  # noqa: E402

SIZES = (100, 250)
PROFILS = ('pied', 'velo')


def main(src, out):
    paths = sorted(glob.glob(os.path.join(src, '**', '*.pkl'), recursive=True))
    if not paths: sys.exit('Aucun calcul trouvé')
    os.makedirs(out, exist_ok=True)
    index_path = os.path.join(out, 'index.json')
    try: index = json.load(open(index_path))
    except Exception: index = {'departements': {}}

    # Département -> nombre de communes, d'après le fichier qui en contient le plus
    nb_communes = defaultdict(int)
    parts = []
    for p in paths:
        d = pickle.load(open(p, 'rb'))
        parts.append(d)
        for dep, n in d['communes'].items(): nb_communes[dep] = max(nb_communes[dep], n)
    # On n'écrit que les départements dont le fichier a été calculé : les communes voisines présentes
    # dans un autre fichier servent seulement à compléter (sinon un département incomplet écraserait l'ancien)
    deps = sorted({x for d in parts for x in (d['principal'] if isinstance(d['principal'], list) else [d['principal']])})
    absents = sorted(set(nb_communes) - set(deps))
    if absents: print('Vus seulement comme voisins (fichier précédent conservé) :', ' '.join(absents))

    for size in SIZES:
        # Blocs accessibles connus, tous fichiers confondus (par profil)
        acc = {nom: [] for nom in PROFILS}
        blocs = defaultdict(list)
        for d in parts:
            k = d['cles']
            for dep in d['communes']:
                b = acces.unpack_keys(k[f'{dep}|{size}|blocs']); blocs[dep].append(b)
                for nom in PROFILS:
                    acc[nom].append(np.setdiff1d(b, acces.unpack_keys(k[f'{dep}|{size}|{nom}']), assume_unique=True))
            for nom in PROFILS:
                acc[nom].append(acces.unpack_keys(k[f'*|{size}|{nom}']))
        acc = {nom: np.unique(np.concatenate(v)) for nom, v in acc.items()}
        for dep in deps:
            tous = np.unique(np.concatenate(blocs[dep]))
            res = {nom: np.setdiff1d(tous, acc[nom], assume_unique=True) for nom in PROFILS}
            acces.write_file(os.path.join(out, f'{dep}_{size}.bin'), res['pied'], res['velo'])
            e = index['departements'].setdefault(dep, {})
            e[str(size)] = {'blocs': int(len(tous)), 'pied': int(len(res['pied'])), 'velo': int(len(res['velo']))}
            e['communes'] = int(max(d['communes'].get(dep, 0) for d in parts))
    ecrire_lieux(parts, deps, os.path.join(os.path.dirname(os.path.abspath(out)), 'lieux'))
    ecrire_contours_be(parts, out)
    index.update({'maj': datetime.date.today().isoformat(), 'marge_m': acces.MARGE_M,
                  'fichiers': len(paths), 'source': '© contributeurs OpenStreetMap (ODbL)'})
    json.dump(index, open(index_path, 'w'), ensure_ascii=False, indent=1, sort_keys=True)
    total = sum(os.path.getsize(p) for p in glob.glob(os.path.join(out, '*.bin')))
    print(f'{len(paths)} fichiers, {len(deps)} départements mis à jour, {total / 1e6:.1f} Mo au total')


def ecrire_lieux(parts, deps, out):
    """data/lieux/<dep>.json : lieux à collectionner du département et nom de ses communes.
    Un lieu proche d'une limite peut être vu dans plusieurs fichiers : on le garde une fois (identifiant OSM)."""
    os.makedirs(out, exist_ok=True)
    maj = datetime.date.today().isoformat()
    resume = {}
    for dep in deps:
        lieux, noms = {}, {}
        for d in parts:
            for code, nom in d.get('noms', {}).items():
                if acces_dep(code) == dep: noms[code] = nom
            for l in d.get('lieux', []):
                if acces_dep(l['insee']) == dep: lieux.setdefault(l['id'], l)
        rows = sorted(([l['id'], l['lat'], l['lon'], l['r'], l['cat'], int(l['mh']), l['nom'], l['insee'], l['wiki']]
                       for l in lieux.values()), key=lambda r: (r[7], r[6]))
        with open(os.path.join(out, f'{dep}.json'), 'w', encoding='utf-8') as fh:
            json.dump({'v': 1, 'dep': dep, 'source': '© contributeurs OpenStreetMap (ODbL)',
                       'colonnes': ['id', 'lat', 'lon', 'rayon_m', 'categorie', 'monument_historique', 'nom', 'insee', 'wiki'],
                       'communes': dict(sorted(noms.items())), 'lieux': rows}, fh, ensure_ascii=False, separators=(',', ':'))
        resume[dep] = len(rows)
    # Toutes les communes de France (recherche dans l'app) : code, nom, emprise, nombre de lieux.
    # Les départements non recalculés ce mois-ci gardent leur liste précédente.
    cpath = os.path.join(out, 'communes.json')
    try: toutes = json.load(open(cpath, encoding='utf-8'))
    except Exception: toutes = {}
    for dep in deps:
        noms, emp, nb = {}, {}, {}
        for d in parts:
            for code, nom in d.get('noms', {}).items():
                if acces_dep(code) == dep: noms[code] = nom; emp[code] = d.get('emprises', {}).get(code)
            for l in d.get('lieux', []):
                if acces_dep(l['insee']) == dep: nb.setdefault(l['insee'], set()).add(l['id'])
        toutes[dep] = [[c, noms[c], *(emp[c] or (None,) * 4), len(nb.get(c, ()))] for c in sorted(noms) if emp.get(c)]
    with open(cpath, 'w', encoding='utf-8') as fh:
        json.dump(dict(sorted(toutes.items())), fh, ensure_ascii=False, separators=(',', ':'))
    idx = os.path.join(out, 'index.json')
    try: old = json.load(open(idx))
    except Exception: old = {'departements': {}}
    old['departements'].update(resume); old['maj'] = maj
    json.dump(old, open(idx, 'w'), ensure_ascii=False, indent=1, sort_keys=True)
    print(f'Lieux : {sum(resume.values())} dans {len(resume)} départements')


def acces_dep(code):
    return acces.zone_of(code)


def ecrire_contours_be(parts, out):
    """data/acces/communes_be.json.gz : code, nom et contour de chaque commune belge, pour l'import dans Supabase
    (bouton « Belgique » de l'admin). Rien n'est écrit si aucun fichier belge n'a été calculé ce mois-ci."""
    import gzip
    rows = {}
    for d in parts:
        for code, g in d.get('contours', {}).items():
            rows[code] = [code, d.get('noms', {}).get(code, code), _arrondi(g)]
    if not rows: return
    data = {'v': 1, 'maj': datetime.date.today().isoformat(), 'source': '© contributeurs OpenStreetMap (ODbL)',
            'communes': [rows[c] for c in sorted(rows)]}
    with gzip.open(os.path.join(out, 'communes_be.json.gz'), 'wt', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(',', ':'))
    print(f'Communes belges : {len(rows)} contours')


def _arrondi(g):
    """Coordonnées arrondies à 6 décimales (~10 cm) : fichier plus léger."""
    def r(c):
        return [round(c[0], 6), round(c[1], 6)] if isinstance(c[0], (int, float)) else [r(x) for x in c]
    return {'type': g['type'], 'coordinates': r(g['coordinates'])}


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else 'data/acces')
