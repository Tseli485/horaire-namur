# -*- coding: utf-8 -*-
"""
HoraireManager - Prison de Namur / SPF Justice
Application web de gestion des horaires rotatifs
Lancement: python app_horaire.py  -> http://localhost:5050
"""
import sys, os, secrets
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'lib'))

import json, uuid as _uuid, time
import urllib.request, urllib.parse, urllib.error
from datetime import date, timedelta
from calendar import monthrange, isleap
from pathlib import Path

from flask import Flask, jsonify, request, Response, session, redirect, g, has_request_context
from werkzeug.security import generate_password_hash, check_password_hash

from horaire_agent import get_shift, MONTH_NAMES_FR, DAY_NAMES_FR, CYCLE_LEN, ANCHOR, OFFSET_TO_TEAM
from conges_bosa import LEAVE_CATALOG, get_public_holidays, get_vac_entitlement, get_sick_capital

app = Flask(__name__)
_data_dir = Path(os.environ.get("DATA_DIR", str(Path(__file__).parent)))
DATA_FILE  = _data_dir / "agenda_data.json"

def _persistent_secret_key():
    """Clé de session stable entre redémarrages (sinon tout le monde est
    déconnecté à chaque reload). Priorité à la variable d'env SECRET_KEY,
    sinon clé générée une fois et conservée dans DATA_DIR/.secret_key."""
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    kp = _data_dir / ".secret_key"
    try:
        if kp.exists():
            return kp.read_text(encoding="utf-8").strip()
        k = os.urandom(32).hex()
        _data_dir.mkdir(parents=True, exist_ok=True)
        kp.write_text(k, encoding="utf-8")
        return k
    except Exception:
        return os.urandom(32)

app.secret_key = _persistent_secret_key()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30)  # 30 jours

# ── Auth PAR AGENT (chacun son PIN, accès à son seul horaire) ──────────────
# Chaque agent possède un pin_hash. La connexion ouvre une session liée à son
# identifiant ; toute route comportant <aid> est verrouillée sur l'agent connecté.
_PUBLIC_PATHS = {"/", "/manifest.json", "/icon.svg", "/dev-version",
                 "/api/auth/login", "/api/auth/register", "/api/auth/me", "/api/auth/logout"}

def current_aid():
    return session.get("agent_id")

@app.before_request
def check_auth():
    p = request.path
    if p in _PUBLIC_PATHS or p.startswith("/static"):
        return
    # iCal : accès sans session via jeton secret propre à l'agent
    # (permet la synchro Google Agenda tout en restant privé : le lien d'un
    #  agent est indevinable et ne donne accès qu'à SON horaire)
    if p.startswith("/ical/"):
        ag_id = (request.view_args or {}).get("aid")
        tok   = request.args.get("token", "")
        ag    = load()["agents"].get(ag_id) if ag_id else None
        if ag and tok and secrets.compare_digest(tok, ag.get("ical_token") or ""):
            return
        return jsonify({"error": "Lien iCal invalide ou expiré"}), 403
    aid = current_aid()
    if not aid:
        return jsonify({"error": "Non autorisé", "login_required": True}), 401
    # Propriété : une route avec <aid> ne peut viser QUE l'agent connecté
    route_aid = (request.view_args or {}).get("aid")
    if route_aid is not None and route_aid != aid:
        return jsonify({"error": "Accès interdit à l'horaire d'un autre agent"}), 403

def parse_birth_date(v):
    """Date de naissance ISO (AAAA-MM-JJ) validée : réelle, passée, âge 16-100 ans.
    Retourne (iso, None) ou (None, message d'erreur)."""
    v = str(v or "").strip()
    if not v:
        return None, "Date de naissance obligatoire (calcul correct de l'âge et des congés)"
    try:
        bd = date.fromisoformat(v)
    except ValueError:
        return None, "Date de naissance invalide"
    age = age_exact(bd)
    if bd > date.today() or age < 16 or age > 100:
        return None, "Date de naissance invalide (âge hors limites)"
    return bd.isoformat(), None

def age_exact(bd, ref=None):
    """Âge exact en années révolues à la date `ref` (aujourd'hui par défaut) :
    tient compte du mois ET du jour (29/02 fêté le 01/03 les années non bissextiles)."""
    ref = ref or date.today()
    return ref.year - bd.year - (1 if (ref.month, ref.day) < (bd.month, bd.day) else 0)

@app.route("/api/auth/register", methods=["POST"])
def api_register():
    """Crée un compte agent avec son PIN et ouvre la session."""
    data = load()
    body = request.json or {}
    aid  = (body.get("id") or "").strip().upper()
    name = (body.get("name") or "").strip()
    pin  = str(body.get("pin") or "")
    if not _AID_RE.match(aid):
        return jsonify({"error": "Identifiant invalide (lettres/chiffres, 1-64)"}), 400
    if aid in data["agents"]:
        return jsonify({"error": "Cet identifiant existe déjà — choisissez-en un autre"}), 409
    if not name:
        return jsonify({"error": "Nom obligatoire"}), 400
    if len(pin) < 4:
        return jsonify({"error": "PIN trop court (4 chiffres minimum)"}), 400
    birth, err = parse_birth_date(body.get("birth_date"))
    if err:
        return jsonify({"error": err}), 400
    r45 = body.get("regime_4_5")
    data["agents"][aid] = {
        "name":         name,
        "birth_date":   birth,
        "career_start": body.get("career_start") or None,
        "team_offset":  int(body.get("offset", 0)),
        "regime_4_5":   int(r45) if r45 not in (None, "") else None,
        "pin_hash":     generate_password_hash(pin),
        "ical_token":   secrets.token_urlsafe(16),
    }
    save(data)
    session.permanent = True
    session["agent_id"] = aid
    return jsonify({"ok": True, "id": aid})

@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    """Connexion : identifiant + PIN."""
    data = load()
    body = request.json or {}
    aid  = (body.get("id") or "").strip().upper()
    pin  = str(body.get("pin") or "")
    ag = data["agents"].get(aid)
    if not ag:
        return jsonify({"error": "Identifiant ou PIN incorrect"}), 403
    ph = ag.get("pin_hash")
    if not ph:
        # Agent existant sans PIN (ancienne donnée) : le 1er PIN saisi le définit
        ag["pin_hash"] = generate_password_hash(pin)
        save(data)
    elif not check_password_hash(ph, pin):
        return jsonify({"error": "Identifiant ou PIN incorrect"}), 403
    session.permanent = True
    session["agent_id"] = aid
    return jsonify({"ok": True, "id": aid})

@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    session.clear()
    return jsonify({"ok": True})

@app.route("/api/auth/me")
def api_auth_me():
    """Renvoie l'agent connecté (ou logged_in=False)."""
    aid = current_aid()
    if not aid:
        return jsonify({"logged_in": False})
    ag = load()["agents"].get(aid)
    if not ag:
        session.clear()
        return jsonify({"logged_in": False})
    return jsonify({"logged_in": True, "id": aid, "name": ag["name"],
                    "team_offset": ag.get("team_offset", 0),
                    "regime_4_5": ag.get("regime_4_5"),
                    "birth_date": ag.get("birth_date"),
                    "age": (age_exact(date.fromisoformat(ag["birth_date"]))
                            if ag.get("birth_date") else None),
                    "career_start": ag.get("career_start"),
                    "matricule": ag.get("matricule")})

# ─────────────────────── ROOT + PWA ──────────────────────────
@app.route("/")
def index():
    return Response(HTML, mimetype='text/html; charset=utf-8')

@app.after_request
def no_cache_shell(resp):
    """Empêche le cache navigateur/PWA de servir une vieille version de l'app
    (les téléphones gardaient l'ancien HTML faute d'en-tête Cache-Control)."""
    if request.path in ("/", "/dev-version", "/manifest.json"):
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp

@app.route("/dev-version")
def dev_version():
    mtime = int(Path(__file__).stat().st_mtime)
    return jsonify({"v": mtime})

@app.route("/manifest.json")
def pwa_manifest():
    return jsonify({
        "name": "HoraireManager — Prison de Namur",
        "short_name": "Horaire",
        "description": "Gestion des horaires rotatifs SPF Justice",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#1e293b",
        "orientation": "any",
        "icons": [{"src": "/icon.svg", "type": "image/svg+xml", "sizes": "any"}]
    })

@app.route("/icon.svg")
def pwa_icon():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        '<rect width="100" height="100" rx="20" fill="#0f172a"/>'
        '<rect x="14" y="28" width="72" height="58" rx="9" fill="none" stroke="#3b82f6" stroke-width="5"/>'
        '<line x1="14" y1="46" x2="86" y2="46" stroke="#3b82f6" stroke-width="5"/>'
        '<line x1="34" y1="28" x2="34" y2="18" stroke="#94a3b8" stroke-width="5" stroke-linecap="round"/>'
        '<line x1="66" y1="28" x2="66" y2="18" stroke="#94a3b8" stroke-width="5" stroke-linecap="round"/>'
        '<rect x="24" y="54" width="13" height="11" rx="3" fill="#ef4444"/>'
        '<rect x="44" y="54" width="13" height="11" rx="3" fill="#f97316"/>'
        '<rect x="64" y="54" width="13" height="11" rx="3" fill="#22c55e"/>'
        '<rect x="24" y="70" width="13" height="11" rx="3" fill="#22c55e"/>'
        '<rect x="44" y="70" width="13" height="11" rx="3" fill="#ef4444"/>'
        '<rect x="64" y="70" width="13" height="11" rx="3" fill="#f97316"/>'
        '</svg>'
    )
    return svg, 200, {"Content-Type": "image/svg+xml"}

# ─────────────────────── DATA HELPERS ────────────────────────
_DEFAULTS = {"agents": {}, "events": [], "reliquats": {}, "capitals": {},
             "exchanges": [], "remarks": {}, "shift_overrides": {},
             "fiches_rh": {},   # {aid: {year: fiche RH importée}} — additif, vide par défaut
             "reprises_heures": []}   # journal des heures reprises (récupérées) — additif

def load():
    data = _load_fichier()
    try:
        medex_superposer(data)
    except Exception:
        pass
    return data

def _load_fichier():
    if not DATA_FILE.exists():
        return json.loads(json.dumps(_DEFAULTS))
    data = json.loads(DATA_FILE.read_text(encoding="utf-8-sig"))
    # Normalisation défensive : un export PowerShell (ConvertTo-Json) écrit les
    # collections vides en objets `{}`. Sans cela, `data["events"].append(...)`
    # lève AttributeError sur un dict. On rétablit le type attendu.
    for key, default in _DEFAULTS.items():
        val = data.get(key)
        if isinstance(default, list) and not isinstance(val, list):
            if isinstance(val, dict) and isinstance(val.get("value"), list):
                data[key] = val["value"]      # {"value": [...], "Count": n}
            elif isinstance(val, dict) and val:
                data[key] = list(val.values())
            else:
                data[key] = []
        elif isinstance(default, dict) and not isinstance(val, dict):
            data[key] = {}
    return data

def save(data):
    # Agent relié à MEDEX : ses changements de calendrier partent d'abord dans
    # le calendrier commun. Si c'est impossible, MedexIndisponible est levée et
    # RIEN n'est enregistré (pas de divergence entre les deux programmes).
    # Agent non relié : medex_pousser ne fait rien.
    medex_pousser(data)
    # Le jeton MEDEX change à chaque rafraîchissement : ne jamais réécrire
    # dans le fichier un jeton déjà consommé.
    for _aid, _ag in (data.get("agents") or {}).items():
        _l = _ag.get("medex") if isinstance(_ag, dict) else None
        if isinstance(_l, dict) and _MEDEX_REFRESH.get(_aid):
            _l["refresh"] = _MEDEX_REFRESH[_aid]
    _save_fichier(data)

def _save_fichier(data):
    _data_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    tmp_path = DATA_FILE.with_suffix(DATA_FILE.suffix + ".tmp")
    last_err = None
    for _attempt in range(3):
        try:
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, DATA_FILE)
            return
        except OSError as _e:
            last_err = _e
            time.sleep(0.05)
    raise last_err

# ─────────────── LIAISON MEDEX : CALENDRIER COMMUN ───────────────
# Un agent peut relier son compte HoraireManager à son compte MEDEX Manager
# (Mon compte → Relier à MEDEX). Ses congés, remarques et postes modifiés
# vivent alors dans UN calendrier commun (base en ligne de MEDEX, collection
# « calendrier_commun ») que les deux programmes lisent et écrivent :
# - à la lecture (load), la partie de l'agent relié est remplacée par le
#   calendrier commun ;
# - à l'écriture (save), seules les différences faites pendant la requête
#   sont reportées dans le calendrier commun (jamais d'écrasement global).
# Chaque absence a un identifiant unique (uid) : pas de doublon possible.
# Sans liaison, rien ne change. Si MEDEX est injoignable, l'agent relié voit
# sa dernière copie locale mais ne peut pas modifier son calendrier (message
# clair) : aucune file d'attente, donc aucune donnée périmée rejouée plus tard.
MEDEX_SB_URL = "https://qzpnfzveszatcijosgmp.supabase.co"
MEDEX_SB_KEY = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InF6cG5menZlc3phdGNpam9zZ21wIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODU0MjIxMTcsImV4cCI6MjEwMDk5ODExN30.V_hjA0XfqlcHNbs4WGoPNcgYjWc-qwiqZhfgl4kiIKs")
MEDEX_WEB = "https://medex-manager.onrender.com"
_SECRETS_AGENT = ("pin_hash", "google", "medex", "profil_avant_fusion")   # jamais envoyés au navigateur
_MEDEX_TOKENS = {}     # aid -> (access_token, expiration)
_MEDEX_REFRESH = {}    # aid -> dernier refresh_token (rotatif)
_MEDEX_CACHE = {}      # aid -> (horodatage, calendrier commun)
_MEDEX_PROFIL = {}     # aid -> (horodatage, {horaire, quotas, fiches_rh} de MEDEX)
_MEDEX_ETAT = {}       # aid -> {"ok": bool, "erreur": str, "quand": "HH:MM"}
_MEDEX_PANNE = {}      # aid -> horodatage jusqu'auquel on ne réessaie pas
_MEDEX_DELAI = 4       # secondes max par appel réseau (un seul worker)
_MEDEX_PAUSE = 60      # après une panne, pas de nouvel essai pendant 60 s


class MedexIndisponible(Exception):
    """Modification du calendrier refusée : calendrier commun inaccessible."""


class MedexARefaire(Exception):
    """Le jeton MEDEX a été révoqué : la liaison doit être refaite."""


@app.errorhandler(MedexIndisponible)
def _medex_indisponible(e):
    return jsonify({"error": str(e)}), 503


def _sb_http(method, path, token=None, body=None, prefer=None):
    req = urllib.request.Request(MEDEX_SB_URL + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 method=method)
    req.add_header("apikey", MEDEX_SB_KEY)
    req.add_header("Authorization", "Bearer " + (token or MEDEX_SB_KEY))
    req.add_header("Content-Type", "application/json")
    if prefer:
        req.add_header("Prefer", prefer)
    with urllib.request.urlopen(req, timeout=_MEDEX_DELAI) as r:
        txt = r.read().decode("utf-8")
    return json.loads(txt) if txt.strip() else None


def medex_connexion(email, mot_de_passe):
    """Identifiants MEDEX -> (user_id, refresh_token, access_token, durée)."""
    try:
        d = _sb_http("POST", "/auth/v1/token?grant_type=password",
                     body={"email": email, "password": mot_de_passe})
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):
            raise ValueError("E-mail ou mot de passe MEDEX incorrect")
        raise
    return d["user"]["id"], d["refresh_token"], d["access_token"], d.get("expires_in", 3600)


def _medex_lien(data, aid):
    ag = (data.get("agents") or {}).get(aid) or {}
    lien = ag.get("medex")
    return lien if isinstance(lien, dict) and lien.get("uid") else None


def _medex_persister(aid, **champs):
    """Met à jour la liaison dans le fichier (hors du flux load/save)."""
    brut = _load_fichier()
    lien = (brut.get("agents", {}).get(aid) or {}).get("medex")
    if isinstance(lien, dict):
        lien.update(champs)
        for k, v in list(lien.items()):
            if v is None:
                lien.pop(k)
        _save_fichier(brut)


def _medex_access(aid, lien):
    tok = _MEDEX_TOKENS.get(aid)
    if tok and tok[1] > time.time() + 60:
        return tok[0]
    refresh = _MEDEX_REFRESH.get(aid) or lien.get("refresh")
    try:
        d = _sb_http("POST", "/auth/v1/token?grant_type=refresh_token", body={"refresh_token": refresh})
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):
            _MEDEX_TOKENS.pop(aid, None); _MEDEX_REFRESH.pop(aid, None)
            _medex_persister(aid, a_refaire=True)
            lien["a_refaire"] = True
            raise MedexARefaire("Liaison MEDEX expirée")
        raise
    _MEDEX_TOKENS[aid] = (d["access_token"], time.time() + int(d.get("expires_in", 3600)))
    _MEDEX_REFRESH[aid] = d["refresh_token"]
    # Le jeton de rafraîchissement change à chaque usage : on le conserve.
    _medex_persister(aid, refresh=d["refresh_token"])
    return d["access_token"]


def _commun_lire(aid, lien, force=False):
    c = _MEDEX_CACHE.get(aid)
    if c and not force and time.time() - c[0] < 10:
        return json.loads(json.dumps(c[1]))
    tok = _medex_access(aid, lien)
    rows = _sb_http("GET", "/rest/v1/donnees_agent?collection=eq.calendrier_commun&select=payload", tok)
    com = rows[0]["payload"] if rows else None
    if com is not None:
        _MEDEX_CACHE[aid] = (time.time(), com)
    return json.loads(json.dumps(com)) if com is not None else None


def _commun_ecrire(aid, lien, com):
    tok = _medex_access(aid, lien)
    _sb_http("POST", "/rest/v1/donnees_agent", tok,
             body={"user_id": lien["uid"], "collection": "calendrier_commun", "payload": com},
             prefer="resolution=merge-duplicates,return=minimal")
    _MEDEX_CACHE[aid] = (time.time(), json.loads(json.dumps(com)))


def _commun_normaliser(c):
    c = c or {}
    for k, v in (("evenements", []), ("remarques", {}), ("postes", {}), ("echanges", [])):
        if not isinstance(c.get(k), type(v)):
            c[k] = v
    return c


def _entree_vers_event(e, aid):
    ev = {"agent_id": aid, "code": e.get("code"),
          "label": e.get("label") or LEAVE_CATALOG.get(e.get("code"), {}).get("label", e.get("code")),
          "category": e.get("categorie") or LEAVE_CATALOG.get(e.get("code"), {}).get("category", ""),
          "date_start": e.get("debut"), "date_end": e.get("fin") or e.get("debut"),
          "note": e.get("note", ""), "status": e.get("statut", "accepte"),
          "created": (e.get("cree_le") or "")[:10], "uid": e.get("id"),
          "_commun": e}
    if e.get("doc"):
        ev["doc"] = e["doc"]
    return ev


def _event_vers_entree(ev):
    base = dict(ev.get("_commun") or {})
    cat = LEAVE_CATALOG.get(ev.get("code"), {})
    base.update({"id": ev.get("uid"), "code": ev.get("code"), "label": ev.get("label"),
                 "categorie": ev.get("category") or cat.get("category", ""),
                 "couleur": base.get("couleur") or cat.get("color", "#888"),
                 "debut": ev.get("date_start"), "fin": ev.get("date_end") or ev.get("date_start"),
                 "note": ev.get("note", ""), "statut": ev.get("status", "accepte"),
                 "origine": base.get("origine") or "horaire",
                 "cree_le": base.get("cree_le") or ev.get("created") or date.today().isoformat()})
    return base


def _vue_agent(data, aid):
    """Partie synchronisée de l'agent : {evts: {uid: entrée}, rem: {}, postes: {}}."""
    evs = [e for e in data.get("events", []) if e.get("agent_id") == aid]
    vus = set()
    for e in sorted(evs, key=lambda x: (x.get("date_start") or "")):
        if not e.get("uid") or e["uid"] in vus:
            # nouvel événement, ou morceau issu d'une confirmation partielle
            e["uid"] = (e.get("uid") or "h") + "-" + _uuid.uuid4().hex[:8]
        vus.add(e["uid"])
    return {"evts": {e["uid"]: _event_vers_entree(e) for e in evs},
            "rem": dict((data.get("remarks") or {}).get(aid, {})),
            "postes": dict((data.get("shift_overrides") or {}).get(aid, {}))}


def _appliquer(com, diff):
    """Applique à la version FRAÎCHE du calendrier commun les changements de
    la requête. Une absence modifiée ici mais supprimée entre-temps dans MEDEX
    n'est pas ressuscitée ; les entrées masquées (rattachées à un document)
    ne sont jamais touchées."""
    com = _commun_normaliser(com)
    evts = [e for e in com["evenements"] if e.get("id") not in diff["suppr"]]
    idx = {e.get("id"): i for i, e in enumerate(evts)}
    for e in diff["maj"]:
        if e["id"] in idx:
            ancien = evts[idx[e["id"]]]
            if ancien.get("rattache_a"):
                e = dict(e, rattache_a=ancien["rattache_a"])
            evts[idx[e["id"]]] = e
        elif e["id"] in diff.get("nouveaux", ()):
            parent = diff.get("parents", {}).get(e["id"])
            if parent and parent not in idx:
                continue          # morceau d'une absence supprimée entre-temps
            evts.append(e)
    com["evenements"] = evts
    for k, v in diff["rem"].items():
        if v is None:
            com["remarques"].pop(k, None)
        else:
            com["remarques"][k] = v
    for k, v in diff["postes"].items():
        if v is None:
            com["postes"].pop(k, None)
        else:
            com["postes"][k] = v
    com["maj"] = date.today().isoformat()
    return com


# ── Fusion du profil : équipe, 4/5, soldes, fiche RH (depuis le 28/11/2026) ──
# Pour un agent relié, ces réglages vivent dans les collections MEDEX
# `horaire`, `quotas` et `fiches_rh` (profil `pid` du calendrier commun).
# MEDEX fait foi ; une valeur absente de MEDEX est complétée par celle
# d'HoraireManager (jamais l'inverse). La copie HoraireManager d'avant la
# fusion est conservée dans agents[aid].profil_avant_fusion (hors de la
# liaison : elle survit à « Délier » et à « Relier à nouveau »). La complétion
# HoraireManager -> MEDEX n'a lieu qu'UNE fois, à la fusion initiale ; ensuite
# MEDEX fait foi, y compris quand une valeur y est retirée.
_PROFIL_COLLS = ("horaire", "quotas", "fiches_rh")
_PROFIL_HORAIRE = ("team_offset", "regime_4_5", "work_regime", "mi_temps_anchor")
_QUOTA_CLES = (("vacances", "conge_annuel"), ("maladie", "maladie"), ("reliquat", "reliquat"))
_ABSENT = object()


def _profil_lire(aid, lien, force=False):
    c = _MEDEX_PROFIL.get(aid)
    if c and not force and time.time() - c[0] < 10:
        return json.loads(json.dumps(c[1]))
    tok = _medex_access(aid, lien)
    p = {}
    for col in _PROFIL_COLLS:
        rows = _sb_http("GET", f"/rest/v1/donnees_agent?collection=eq.{col}&select=payload", tok)
        p[col] = rows[0]["payload"] if rows else None
    _MEDEX_PROFIL[aid] = (time.time(), json.loads(json.dumps(p)))
    return p


def _profil_ecrire(aid, lien, p, cols):
    tok = _medex_access(aid, lien)
    for col in cols:
        _sb_http("POST", "/rest/v1/donnees_agent", tok,
                 body={"user_id": lien["uid"], "collection": col, "payload": p[col]},
                 prefer="resolution=merge-duplicates,return=minimal")
    _MEDEX_PROFIL[aid] = (time.time(), json.loads(json.dumps(p)))


def _vue_profil(data, aid):
    """Réglages synchronisés de l'agent, côté HoraireManager."""
    ag = (data.get("agents") or {}).get(aid) or {}
    caps = (data.get("capitals") or {}).get(aid) or {}
    rel = (data.get("reliquats") or {}).get(aid) or {}
    q = {}
    for y in set(caps) | set(rel):
        c = caps.get(y) or {}
        q[str(y)] = {"vacances": c.get("vacances"), "maladie": c.get("maladie"),
                     "reliquat": rel.get(y)}
    return {"horaire": {k: ag.get(k) for k in _PROFIL_HORAIRE}, "quotas": q,
            "fiches": json.loads(json.dumps((data.get("fiches_rh") or {}).get(aid) or {}))}


def _nombre(v):
    """Compteur MEDEX -> nombre (MEDEX peut stocker « 28 » en texte)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    try:
        f = float(str(v).replace(",", ".").strip())
    except ValueError:
        return None
    return int(f) if f.is_integer() else f


def _vue_medex(p, pid):
    """Les mêmes réglages lus dans MEDEX (seules les valeurs présentes)."""
    h = (p.get("horaire") or {}).get(pid) if isinstance(p.get("horaire"), dict) else None
    hv = {}
    if isinstance(h, dict):
        if h.get("team_offset") is not None:
            hv["team_offset"] = int(h["team_offset"])
        if "regime_45" in h:
            j45 = h.get("jour_45")
            hv["regime_4_5"] = int(j45) if (h.get("regime_45") and j45 is not None) else None
        for k in ("work_regime", "mi_temps_anchor"):
            if k in h:
                hv[k] = h[k]
    q = {}
    qall = p.get("quotas") if isinstance(p.get("quotas"), dict) else {}
    qp = qall.get(pid) if isinstance(qall.get(pid), dict) else qall.get("default")   # comme MEDEX
    for y, v in (qp or {}).items():
        if isinstance(v, dict):
            q[str(y)] = {hk: _nombre(v.get(mk)) for hk, mk in _QUOTA_CLES}
    fp = (p.get("fiches_rh") or {}).get(pid) if isinstance(p.get("fiches_rh"), dict) else None
    return {"horaire": hv, "quotas": q,
            "fiches": json.loads(json.dumps(fp)) if isinstance(fp, dict) else {}}


def _profil_fusionner(local, mx, initiale):
    """MEDEX fait foi. Fusion initiale (une seule fois) : ce qui manque dans
    MEDEX vient d'HoraireManager ; un compteur à 0 dans MEDEX compte comme non
    saisi (MEDEX enregistre 0 pour tout compteur laissé vide). Ensuite, MEDEX
    seul : une valeur retirée dans MEDEX disparaît aussi d'HoraireManager."""
    h = dict(local["horaire"]); h.update(mx["horaire"])
    if not initiale:
        return {"horaire": h, "quotas": json.loads(json.dumps(mx["quotas"])),
                "fiches": json.loads(json.dumps(mx["fiches"]))}
    q = {}
    for y in set(local["quotas"]) | set(mx["quotas"]):
        a, b = local["quotas"].get(y) or {}, mx["quotas"].get(y) or {}
        q[y] = {}
        for k, _ in _QUOTA_CLES:
            vb, va = b.get(k), a.get(k)
            vide_mx = vb is None or (vb == 0 and k != "reliquat")
            q[y][k] = va if (vide_mx and va not in (None, 0)) else vb if vb is not None else va
    f = dict(local["fiches"]); f.update(mx["fiches"])
    return {"horaire": h, "quotas": q, "fiches": f}


def _profil_appliquer_local(data, aid, vue):
    ag = data["agents"][aid]
    for k, v in vue["horaire"].items():
        if k == "team_offset" and v is None:
            continue
        ag[k] = v
    caps = data.setdefault("capitals", {}).setdefault(aid, {})
    rel = data.setdefault("reliquats", {}).setdefault(aid, {})
    for y, v in vue["quotas"].items():
        c = caps.setdefault(y, {})
        for k in ("vacances", "maladie"):
            if v.get(k) is None:
                c.pop(k, None)
            else:
                c[k] = v[k]
        if v.get("reliquat") is None:
            rel.pop(y, None)
        else:
            rel[y] = v["reliquat"]
    data.setdefault("fiches_rh", {})[aid] = json.loads(json.dumps(vue["fiches"]))


def _profil_vers_medex(p, pid, avant, apres):
    """Reporte dans les collections MEDEX (p) les champs changés entre deux
    vues. Retourne les collections modifiées."""
    cols = set()
    hd = {k: v for k, v in apres["horaire"].items() if avant["horaire"].get(k, _ABSENT) != v}
    if "team_offset" in hd and hd["team_offset"] is None:
        del hd["team_offset"]
    if hd:
        H = p["horaire"] if isinstance(p.get("horaire"), dict) else {}
        e = H.get(pid) if isinstance(H.get(pid), dict) else {}
        if "team_offset" in hd:
            e["team_offset"] = int(hd["team_offset"])
            e["equipe"] = OFFSET_TO_TEAM.get(e["team_offset"])
        if "regime_4_5" in hd:
            e["regime_45"] = hd["regime_4_5"] is not None
            if hd["regime_4_5"] is not None:
                e["jour_45"] = int(hd["regime_4_5"])
        for k in ("work_regime", "mi_temps_anchor"):
            if k in hd:
                e[k] = hd[k]
        H[pid] = e; p["horaire"] = H; cols.add("horaire")
    Q = p["quotas"] if isinstance(p.get("quotas"), dict) else {}
    per = Q.get(pid) if isinstance(Q.get(pid), dict) else \
        json.loads(json.dumps(Q.get("default") if isinstance(Q.get("default"), dict) else {}))
    vide = {k: None for k, _ in _QUOTA_CLES}
    for y in set(avant["quotas"]) | set(apres["quotas"]):
        a, b = avant["quotas"].get(y) or {}, apres["quotas"].get(y) or vide
        for hk, mk in _QUOTA_CLES:
            if a.get(hk) != b.get(hk):
                ent = per.setdefault(y, {})
                if b.get(hk) is None:
                    ent.pop(mk, None)
                else:
                    ent[mk] = b[hk]
                cols.add("quotas")
    if "quotas" in cols:
        Q[pid] = per; p["quotas"] = Q
    F = p["fiches_rh"] if isinstance(p.get("fiches_rh"), dict) else {}
    fper = F.get(pid) if isinstance(F.get(pid), dict) else {}
    for y in set(avant["fiches"]) | set(apres["fiches"]):
        if avant["fiches"].get(y, _ABSENT) != apres["fiches"].get(y, _ABSENT):
            if y in apres["fiches"]:
                fper[y] = json.loads(json.dumps(apres["fiches"][y]))
            else:
                fper.pop(y, None)
            cols.add("fiches_rh")
    if "fiches_rh" in cols:
        F[pid] = fper; p["fiches_rh"] = F
    return cols


def _profil_superposer(data, aid, lien, com):
    """Lit le profil MEDEX, complète les manques par HoraireManager (écrit
    dans MEDEX), puis remplace la copie locale. Retourne la vue de référence."""
    pid = str(com.get("pid") or "")
    if not pid:
        return None
    p = _profil_lire(aid, lien)
    local = _vue_profil(data, aid)
    ag = data["agents"][aid]
    initiale = not ag.get("profil_avant_fusion")
    mx = _vue_medex(p, pid)
    fusion = _profil_fusionner(local, mx, initiale)
    cols = _profil_vers_medex(p, pid, mx, fusion)
    if cols:
        # Complétion initiale : si l'écriture échoue, l'exception remonte
        # (traitée comme une panne) et la fusion initiale sera refaite.
        _profil_ecrire(aid, lien, p, cols)
    if initiale:
        copie = {"le": date.today().isoformat(), "medex_uid": lien.get("uid"), "vue": local}
        brut = _load_fichier()
        if aid in brut.get("agents", {}) and not brut["agents"][aid].get("profil_avant_fusion"):
            brut["agents"][aid]["profil_avant_fusion"] = copie
            _save_fichier(brut)
        ag["profil_avant_fusion"] = copie
    if fusion != local:
        # Copie locale tenue à jour : si MEDEX devient injoignable, HoraireManager
        # affiche les derniers chiffres de MEDEX, pas les anciens.
        brut = _load_fichier()
        if aid in brut.get("agents", {}):
            _profil_appliquer_local(brut, aid, fusion)
            _save_fichier(brut)
    _profil_appliquer_local(data, aid, fusion)
    return fusion


def medex_superposer(data, aid=None):
    """Remplace la partie de l'agent connecté par le calendrier commun."""
    if not has_request_context():
        return
    aid = aid or current_aid()
    lien = _medex_lien(data, aid) if aid else None
    if not lien:
        return
    if _MEDEX_REFRESH.get(aid):
        lien["refresh"] = _MEDEX_REFRESH[aid]
    com, en_ligne = None, False
    if lien.get("a_refaire"):
        _MEDEX_ETAT[aid] = {"ok": False, "erreur": "Liaison MEDEX expirée", "quand": time.strftime("%H:%M")}
    elif _MEDEX_PANNE.get(aid, 0) > time.time():
        pass                      # panne récente : pas de nouvel essai tout de suite
    else:
        try:
            com = _commun_lire(aid, lien)
            en_ligne = True
            _MEDEX_ETAT[aid] = {"ok": True, "erreur": "", "quand": time.strftime("%H:%M")}
        except MedexARefaire:
            _MEDEX_ETAT[aid] = {"ok": False, "erreur": "Liaison MEDEX expirée", "quand": time.strftime("%H:%M")}
        except Exception as e:
            _MEDEX_PANNE[aid] = time.time() + _MEDEX_PAUSE
            _MEDEX_ETAT[aid] = {"ok": False, "erreur": str(e)[:120], "quand": time.strftime("%H:%M")}
    if en_ligne and com is not None:
        com = _commun_normaliser(com)
        data["events"] = [e for e in data.get("events", []) if e.get("agent_id") != aid] + \
                         [_entree_vers_event(e, aid) for e in com["evenements"]
                          if e.get("debut") and not e.get("rattache_a")]
        data.setdefault("remarks", {})[aid] = dict(com["remarques"])
        data.setdefault("shift_overrides", {})[aid] = dict(com["postes"])
        try:
            _profil_superposer(data, aid, lien, com)
        except MedexARefaire:
            _MEDEX_ETAT[aid] = {"ok": False, "erreur": "Liaison MEDEX expirée", "quand": time.strftime("%H:%M")}
            en_ligne = False
        except Exception as e:
            _MEDEX_PANNE[aid] = time.time() + _MEDEX_PAUSE
            _MEDEX_ETAT[aid] = {"ok": False, "erreur": str(e)[:120], "quand": time.strftime("%H:%M")}
            en_ligne = False
    # Instantané de référence : les changements de la requête seront
    # calculés par rapport à lui (en ligne : le commun ; sinon : la copie locale).
    vue = _vue_agent(data, aid)
    vue["profil"] = _vue_profil(data, aid)
    vue["pid"] = str((com or {}).get("pid") or "") if en_ligne else ""
    g.medex_snap = (aid, json.loads(json.dumps(vue)), en_ligne)


def medex_pousser(data):
    """Reporte dans le calendrier commun les modifications de la requête.
    Lève MedexIndisponible si c'est impossible (rien n'est alors enregistré)."""
    if not has_request_context() or not getattr(g, "medex_snap", None):
        return
    aid, avant, en_ligne = g.medex_snap
    lien = _medex_lien(data, aid)
    if not lien:
        return
    apres = _vue_agent(data, aid)
    apres["profil"] = _vue_profil(data, aid)
    apres["pid"] = avant.get("pid", "")
    profil_change = avant.get("profil") is not None and apres["profil"] != avant["profil"]
    diff = {"suppr": [k for k in avant["evts"] if k not in apres["evts"]],
            "maj": [v for k, v in apres["evts"].items() if avant["evts"].get(k) != v],
            "nouveaux": [k for k in apres["evts"] if k not in avant["evts"]],
            "parents": {k: p for k in apres["evts"] if k not in avant["evts"]
                        for p in avant["evts"] if k.startswith(p + "-")},
            "rem": {k: apres["rem"].get(k) for k in set(avant["rem"]) | set(apres["rem"])
                    if avant["rem"].get(k) != apres["rem"].get(k)},
            "postes": {k: apres["postes"].get(k) for k in set(avant["postes"]) | set(apres["postes"])
                       if avant["postes"].get(k) != apres["postes"].get(k)}}
    cal_change = bool(diff["suppr"] or diff["maj"] or diff["rem"] or diff["postes"])
    if not (cal_change or profil_change):
        return
    if lien.get("a_refaire"):
        raise MedexIndisponible("Liaison MEDEX expirée : Mon compte → Liaison MEDEX Manager → "
                                "Relier à nouveau. Rien n'a été enregistré.")
    if not en_ligne:
        raise MedexIndisponible("MEDEX est momentanément injoignable : réessayez dans une minute. "
                                "Rien n'a été enregistré.")
    if _MEDEX_REFRESH.get(aid):
        lien["refresh"] = _MEDEX_REFRESH[aid]
    try:
        if cal_change:
            com = _commun_lire(aid, lien, force=True)
            _commun_ecrire(aid, lien, _appliquer(com, diff))
        if profil_change and avant.get("pid"):
            p = _profil_lire(aid, lien, force=True)
            cols = _profil_vers_medex(p, avant["pid"], avant["profil"], apres["profil"])
            if cols:
                _profil_ecrire(aid, lien, p, cols)
        _MEDEX_ETAT[aid] = {"ok": True, "erreur": "", "quand": time.strftime("%H:%M")}
    except MedexARefaire:
        raise MedexIndisponible("Liaison MEDEX expirée : Mon compte → Liaison MEDEX Manager → "
                                "Relier à nouveau. Rien n'a été enregistré.")
    except Exception as e:
        _MEDEX_PANNE[aid] = time.time() + _MEDEX_PAUSE
        _MEDEX_ETAT[aid] = {"ok": False, "erreur": str(e)[:120], "quand": time.strftime("%H:%M")}
        raise MedexIndisponible("MEDEX est momentanément injoignable : réessayez dans une minute. "
                                "Rien n'a été enregistré.")
    g.medex_snap = (aid, json.loads(json.dumps(apres)), True)


@app.route("/api/medex/status")
def api_medex_status():
    aid = current_aid()
    data = load()
    lien = _medex_lien(data, aid)
    et = _MEDEX_ETAT.get(aid, {})
    return jsonify({"lie": bool(lien), "email": (lien or {}).get("email", ""),
                    "a_refaire": bool((lien or {}).get("a_refaire")),
                    "ok": et.get("ok", True), "erreur": et.get("erreur", ""),
                    "quand": et.get("quand", ""), "medex_url": MEDEX_WEB})


@app.route("/api/medex/link", methods=["POST", "DELETE"])
def api_medex_link():
    aid = current_aid()
    # Délier : partir de la vue commune la plus récente (si MEDEX répond).
    data = load() if request.method == "DELETE" else _load_fichier()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    if request.method == "DELETE":
        data["agents"][aid].pop("medex", None)
        # Les absences restent dans HoraireManager, mais redeviennent des
        # absences ordinaires (modifiables et supprimables ici).
        for ev in data.get("events", []):
            if ev.get("agent_id") == aid:
                for k in ("doc", "_commun", "uid"):
                    ev.pop(k, None)
        _MEDEX_TOKENS.pop(aid, None); _MEDEX_REFRESH.pop(aid, None)
        _MEDEX_CACHE.pop(aid, None); _MEDEX_PANNE.pop(aid, None); _MEDEX_ETAT.pop(aid, None)
        _MEDEX_PROFIL.pop(aid, None)
        _save_fichier(data)
        return jsonify({"ok": True})
    body = request.json or {}
    email = (body.get("email") or "").strip()
    try:
        uid, refresh, access, exp = medex_connexion(email, body.get("password") or "")
    except ValueError as e:
        return jsonify({"error": str(e)}), 403
    except Exception as e:
        return jsonify({"error": "MEDEX injoignable : " + str(e)[:100]}), 502
    _MEDEX_TOKENS[aid] = (access, time.time() + int(exp))
    _MEDEX_REFRESH[aid] = refresh
    _MEDEX_PANNE.pop(aid, None)
    ancien = _medex_lien(data, aid)
    lien = {"email": email, "uid": uid, "refresh": refresh,
            "lie_le": (ancien or {}).get("lie_le") or date.today().isoformat()}
    if ancien and ancien.get("uid") == uid:
        # Liaison renouvelée (jeton expiré) : même compte, rien à fusionner.
        data["agents"][aid]["medex"] = lien
        _save_fichier(data)
        return jsonify({"ok": True, "email": email, "ajoutes": 0})
    # Fusion initiale, une seule fois : calendrier commun existant (ou agenda
    # MEDEX existant) + données HoraireManager de l'agent, sans doublon.
    try:
        com = _commun_lire(aid, lien, force=True)
        prof = _sb_http("GET", "/rest/v1/donnees_agent?collection=eq.profiles&select=payload", access)
        profs = (prof[0]["payload"] if prof else None) or []
        if com is None:
            com = {"evenements": [], "remarques": {}, "postes": {}, "echanges": []}
            ag = _sb_http("GET", "/rest/v1/donnees_agent?collection=eq.agenda&select=payload", access)
            if profs and ag:
                base = (ag[0]["payload"] or {}).get(str(profs[0].get("id"))) or {}
                com["evenements"] = list(base.get("evenements", []))
                com["remarques"] = dict(base.get("remarques", {}))
                com["postes"] = dict(base.get("postes", {}))
                com["echanges"] = list(base.get("echanges", []))
        com = _commun_normaliser(com)
        if profs and not com.get("pid"):
            com["pid"] = str(profs[0].get("id"))   # profil MEDEX propriétaire
        cles = {(e.get("code"), e.get("debut"), e.get("fin") or e.get("debut")) for e in com["evenements"]}
        ajoutes = 0
        for ev in [e for e in data.get("events", []) if e.get("agent_id") == aid]:
            k = (ev.get("code"), ev.get("date_start"), ev.get("date_end"))
            if k in cles:
                continue
            ev["uid"] = ev.get("uid") or "h-" + _uuid.uuid4().hex[:10]
            com["evenements"].append(_event_vers_entree(ev))
            cles.add(k); ajoutes += 1
        for k, v in (data.get("remarks") or {}).get(aid, {}).items():
            com["remarques"].setdefault(k, v)
        for k, v in (data.get("shift_overrides") or {}).get(aid, {}).items():
            com["postes"].setdefault(k, v)
        _commun_ecrire(aid, lien, com)
    except Exception as e:
        return jsonify({"error": "Liaison impossible : " + str(e)[:120]}), 502
    data["agents"][aid]["medex"] = lien
    _save_fichier(data)
    return jsonify({"ok": True, "email": email, "ajoutes": ajoutes})


def _get_week_shift(d: date, offset: int) -> str:
    """Poste dominant (M ou S) de la semaine contenant d.
    Parcourt lun-ven, ignore R/36/38, retourne M si égalité."""
    monday = d - timedelta(days=d.weekday())
    counts = {'M': 0, 'S': 0}
    for i in range(5):
        sh = get_shift(monday + timedelta(i), offset)
        if sh in ('M', 'S'):
            counts[sh] += 1
    return 'S' if counts['S'] > counts['M'] else 'M'

def _get_displaced_target(d_orig: date, offset: int) -> "date | None":
    """Où atterrit un R ou 38h déplacé par le jour 4/5.
    Avance depuis d_orig+1 en sautant R et 38h (qui restent en place).
    S'arrête au premier M, S ou 36h (la pose qui sera remplacée)."""
    cand = d_orig + timedelta(1)
    for _ in range(7):
        sh = get_shift(cand, offset)
        if sh not in ('R', '38'):
            return cand   # M, S ou 36h → destination du déplacé
        cand += timedelta(1)
    return None

def _short_leave_label(code, label):
    """Libellé court et lisible pour le calendrier : 'Maladie' pour toute
    absence maladie, sinon le 1er mot du libellé ('Congé' pour les vacances
    et congés de circonstance). Le détail complet reste dans le modal jour."""
    cat = LEAVE_CATALOG.get(code, {}).get("category", "")
    if cat == "MALADIE":
        return "Maladie"
    return (label.split()[0] if label else code)

def _type_et_raison(ev):
    """(type de congé, raison) affichés sur la grille. Le type est le libellé
    avant « — » (« Congé annuel — demande 2026-012 » -> « Congé annuel ») :
    le numéro de document et le nom d'une personne soignée ne s'affichent pas.
    La raison est la note de l'absence (motif MIOF, lien de parenté…), envoyée
    par MEDEX v1.59 ou saisie dans HoraireManager."""
    label = (ev.get("label") or LEAVE_CATALOG.get(ev.get("code"), {}).get("label")
             or ev.get("code") or "")
    typ = label.split(" — ")[0].strip()
    raison = " ".join(str(ev.get("note") or "").split())
    if len(raison) > 80:
        raison = raison[:79].rstrip() + "…"
    return typ, raison

def get_day_info(d: date, agent_id: str, data: dict) -> dict:
    agent   = data["agents"][agent_id]
    offset  = agent["team_offset"]
    regime  = agent.get("regime_4_5")
    raw_base = get_shift(d, offset)
    base     = raw_base

    # ── RÉGIME DE TRAVAIL PERSONNALISÉ (fixe M/S/N, mi-temps 1 j sur 2) ───────
    # Remplace le cycle d'équipe comme source du poste de base.
    # Les surcharges manuelles (override) restent prioritaires : un agent fixe
    # ou mi-temps peut toujours décider de travailler en pause un jour donné.
    work_regime = agent.get("work_regime")
    _fixed_regime = work_regime in ("fixe_M", "fixe_S", "fixe_N")
    _fixed_letter = work_regime[-1] if _fixed_regime else None
    if _fixed_regime:
        # Service fixe : la grille de l'équipe reste LA référence. Seules les
        # plages travaillées (M / S) deviennent le poste fixe ; tous les repos
        # de la grille (R, 36h, 38h) sont conservés tels quels.
        # Le 4/5 SE CUMULE avec un régime fixe (bloc 4/5 ci-dessous, mêmes
        # règles de décalage des repos que pour un agent « cycle »).
        base = _fixed_letter if raw_base in ('M', 'S') else raw_base
    elif work_regime == "mi_temps":
        try:
            _anchor = date.fromisoformat(agent.get("mi_temps_anchor") or "")
        except ValueError:
            _anchor = None
        if _anchor:
            if (d - _anchor).days % 2 == 0:          # jour travaillé (1 j sur 2)
                ms = agent.get("mi_temps_shift")
                if ms in ("M", "S", "N"):
                    base = ms                        # poste fixe choisi
                # sinon : on garde le poste du cycle d'équipe ce jour-là
            else:                                    # jour suivant = non travaillé
                base = 'R'
            regime = None

    # ── RÉGIME 4/5 ────────────────────────────────────────────────────────────
    # Règles :
    #  1. Le jour désigné (lun-ven) est TOUJOURS vert "4/5".
    #  2. Si ce jour avait R ou 38h dans le cycle → glisse à droite (en sautant
    #     R et 38h) jusqu'au 1er M/S/36h qui reçoit le repos déplacé.
    #  3. Si ce jour avait 36h → 4/5 prend ce jour, pas de déplacement
    #     (36h hors 4/5 est converti en pose de la semaine).
    #  4. Tous les autres 36h de la semaine → convertis en M ou S.
    # ──────────────────────────────────────────────────────────────────────────
    decale_38 = False     # badge "38h → ici"
    decale_r  = False     # label "Repos décalé"

    if regime is not None:
        # Jour de repos 4/5 de CETTE semaine
        monday   = d - timedelta(days=d.weekday())
        rest_day = monday + timedelta(regime)

        if d == rest_day:
            # Ce jour EST le 4/5 — base R (repos), code géré plus bas
            base = 'R'
        else:
            # Vérifier si un déplacement (R ou 38h) arrive sur ce jour
            # depuis la semaine courante OU la semaine précédente
            # (ex: 38h vendredi → déplacé au lundi suivant)
            displaced = False
            for wdelta in (0, -7):
                ref      = d + timedelta(wdelta)
                mon_ref  = ref - timedelta(days=ref.weekday())
                rest_ref = mon_ref + timedelta(regime)
                raw_rest = get_shift(rest_ref, offset)
                if raw_rest in ('R', '38'):
                    disp = _get_displaced_target(rest_ref, offset)
                    if disp == d:
                        base = raw_rest   # R ou 38h s'installe ici
                        if raw_rest == '38':
                            decale_38 = True
                        else:
                            decale_r = True
                        displaced = True
                        break
            # Si pas de déplacement : convertir 36h en pose de la semaine
            if not displaced and base == '36':
                # Agent fixe : le 36h isolé redevient SA plage fixe.
                base = _fixed_letter or _get_week_shift(d, offset)

    # ── OVERRIDE MANUEL ───────────────────────────────────────────────────────
    shift_ov = data.get("shift_overrides", {}).get(agent_id, {}).get(d.isoformat())
    if shift_ov == "R" or (shift_ov and is_worked_shift(shift_ov)):
        base = shift_ov
        decale_38 = False
        decale_r  = False

    # ── FÉRIÉS, CONGÉS ────────────────────────────────────────────────────────
    hols   = {h[0]: (h[1], h[2]) for h in get_public_holidays(d.year)}
    events = [e for e in data["events"]
               if e["agent_id"] == agent_id
               and date.fromisoformat(e["date_start"]) <= d
               <= date.fromisoformat(e["date_end"])]
    eff, code, label = base, None, None
    ev_status = None                      # 'demande' | 'accepte' pour un congé posé
    if d in hols:
        eff, code, label = hols[d][0], hols[d][0], hols[d][1]
    label_short = None
    type_label, raison = None, ""
    if events:
        ev = events[0]
        eff, code, label = ev["code"], ev["code"], ev["label"]
        ev_status = ev.get("status", "accepte")   # anciens congés = acceptés
        label_short = _short_leave_label(ev["code"], label)
        type_label, raison = _type_et_raison(ev)

    # ── JOUR 4/5 (priorité SUR fériés/ponts, sous congés explicites/overrides) ──
    # Un jour 4/5 reste affiché 4/5 même si c'est un jour férié.
    # Seuls les congés encodés manuellement (events) gardent la priorité.
    if regime is not None and shift_ov is None and not events:
        monday   = d - timedelta(days=d.weekday())
        rest_day = monday + timedelta(regime)
        if d == rest_day and d.weekday() < 5:
            eff, code, label = 'R', '4/5', 'Régime 4/5'

    # ── REPOS DÉPLACÉ ─────────────────────────────────────────────────────────
    if code is None and shift_ov is None and (decale_38 or decale_r):
        if decale_38:
            eff, code, label = 'R', 'REPOS-38', 'Repos 38h (décalé ↓)'
        else:
            eff, code, label = 'R', 'REPOS-R',  'Repos (décalé ↓)'

    # ── COULEUR ───────────────────────────────────────────────────────────────
    _BASE_COLOR = {"M": "red", "S": "orange", "12H": "purple", "08H": "teal", "N": "indigo"}
    if code is None:
        color = _BASE_COLOR.get(base) or ("teal" if is_worked_shift(base) else "green")
    elif code in ("FERIE", "PONT"):
        color = "blue"
    else:
        color = "green"

    return {"date": d.isoformat(), "day_num": d.day, "day_name": DAY_NAMES_FR[d.weekday()],
            "weekday": d.weekday(), "base": base, "effective": eff,
            "code": code, "label": label, "label_short": label_short, "color": color,
            "type_label": type_label, "raison": raison,
            "event_status": ev_status,
            "is_today": d == date.today(), "events": events, "remark": "",
            "decale_38": decale_38, "decale_r": decale_r}

# ─────────────────────── API ROUTES ──────────────────────────
@app.route("/api/agents", methods=["GET"])
def api_agents():
    """Ne renvoie QUE l'agent connecté (isolation des données), sans le pin_hash."""
    aid = current_aid()
    ag  = load()["agents"].get(aid)
    if not ag:
        return jsonify({})
    return jsonify({aid: {k: v for k, v in ag.items() if k not in _SECRETS_AGENT}})

@app.route("/api/reset", methods=["POST"])
def api_reset():
    """Désactivé en mode multi-agents (protège les données des autres)."""
    return jsonify({"error": "Réinitialisation désactivée en mode multi-agents"}), 403

import re as _re
_AID_RE = _re.compile(r'^[a-zA-Z0-9_\-]{1,64}$')

@app.route("/api/agents", methods=["POST"])
def api_add_agent():
    """Création de compte : passer par /api/auth/register (avec PIN)."""
    return jsonify({"error": "Utilisez la création de compte (avec PIN)"}), 403

@app.route("/api/agents/<aid>", methods=["PATCH"])
def api_patch_agent(aid):
    # Propriété déjà vérifiée par check_auth (aid == agent connecté)
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    body = request.json
    if "regime_4_5" in body:
        v = body["regime_4_5"]
        data["agents"][aid]["regime_4_5"] = int(v) if v is not None else None
    if "work_regime" in body:
        v = body["work_regime"]
        if v not in (None, "", "cycle", "fixe_M", "fixe_S", "fixe_N", "mi_temps"):
            return jsonify({"error": "Régime invalide"}), 400
        data["agents"][aid]["work_regime"] = v if v in ("fixe_M", "fixe_S", "fixe_N", "mi_temps") else None
    if "mi_temps_anchor" in body:
        v = body["mi_temps_anchor"]
        if v:
            try:
                date.fromisoformat(v)
            except ValueError:
                return jsonify({"error": "Date de départ mi-temps invalide"}), 400
        data["agents"][aid]["mi_temps_anchor"] = v or None
    if "mi_temps_shift" in body:
        v = body["mi_temps_shift"]
        data["agents"][aid]["mi_temps_shift"] = v if v in ("M", "S", "N") else None
    if "birth_date" in body:
        birth, err = parse_birth_date(body["birth_date"])
        if err:
            return jsonify({"error": err}), 400
        data["agents"][aid]["birth_date"] = birth
    if "career_start" in body:
        data["agents"][aid]["career_start"] = body["career_start"] or None
    if "matricule" in body:                   # numéro de matricule SPF Justice (fiche RH)
        v = str(body["matricule"] or "").strip()
        if v and not _re.fullmatch(r"\d{4,10}", v):
            return jsonify({"error": "Matricule invalide (4 à 10 chiffres)"}), 400
        data["agents"][aid]["matricule"] = v or None
    if "team_offset" in body:
        data["agents"][aid]["team_offset"] = int(body["team_offset"])
    if body.get("pin"):                       # changement de PIN
        if len(str(body["pin"])) < 4:
            return jsonify({"error": "PIN trop court (4 chiffres minimum)"}), 400
        data["agents"][aid]["pin_hash"] = generate_password_hash(str(body["pin"]))
    save(data)
    ag = {k: v for k, v in data["agents"][aid].items() if k != "pin_hash"}
    return jsonify({"ok": True, "agent": {k: v for k, v in ag.items() if k not in _SECRETS_AGENT}})

@app.route("/api/agents/<aid>", methods=["DELETE"])
def api_del_agent(aid):
    data = load()
    data["agents"].pop(aid, None)
    data["events"] = [e for e in data["events"] if e["agent_id"] != aid]
    data["reprises_heures"] = [r for r in data.get("reprises_heures", []) if r.get("agent_id") != aid]
    save(data)
    return jsonify({"ok": True})

VALID_OFFSETS = {0, 7, 14, 21, 28, 35, 42, 49}
SHIFT_LABELS = {'M':'Matin','S':'Soir','N':'Nuit','R':'Repos','36':'Repos 36h','38':'Repos 38h'}
SHIFT_HOURS  = {'M':'06:00 – 14:00', 'S':'14:00 – 22:00', 'N':'22:00 – 06:30'}

# ── HORAIRES DÉCALÉS (shift de 8h : fin = début + 8h) + NUIT (22h → 06h30) ───
_DECALE_RE = _re.compile(r'^(\d{1,2})H(\d{2})?$')   # ex: 07H30, 09H, 12H00

def shift_hours_of(code):
    """Heures 'HH:MM – HH:MM' d'un poste travaillé, sinon None.
    M/S/N/12H = horaires fixes ; tout code type 07H30 = début + 8h de travail."""
    fixed = {'M': '06:00 – 14:00', 'S': '14:00 – 22:00',
             'N': '22:00 – 06:30', '12H': '07:00 – 19:00'}
    if code in fixed:
        return fixed[code]
    m = _DECALE_RE.match(code or '')
    if m:
        h, mn = int(m.group(1)), int(m.group(2) or 0)
        if h > 23 or mn > 59:
            return None
        return f'{h:02d}:{mn:02d} – {(h + 8) % 24:02d}:{mn:02d}'
    return None

def is_worked_shift(code):
    """Poste travaillé : M, S, N, 12H, 08H ou horaire décalé (07H30…)."""
    return bool(shift_hours_of(code))

# ── PRORATA BOSA (prestations réduites) ──────────────────────────────────────
# Règle BOSA : le droit est réduit proportionnellement aux prestations non
# fournies — droit = Base − (Y × Base / 260) — puis ARRONDI À L'UNITÉ SUPÉRIEURE.
#   4/5 (Y = 52 j/an)  ->  Base × 4/5   (ex. 33 j -> 26,4 -> 27 j)
#   mi-temps           ->  Base × 1/2
# Un régime fixe (Matin/Soir/Nuit, Lun-Ven) reste du temps plein : coefficient 1.
# Calcul en entiers : évite toute dérive de virgule flottante (0.8 inexact).
def regime_fraction(agent):
    """Fraction de prestations (num, den) de l'agent. (1,1) = temps plein."""
    if agent.get("work_regime") == "mi_temps":
        return (1, 2)
    if agent.get("regime_4_5") is not None:
        return (4, 5)
    return (1, 1)

def regime_label(frac):
    """Libellé court du régime pour l'affichage ('' si temps plein)."""
    return {(4, 5): "4/5", (1, 2): "1/2"}.get(tuple(frac), "")

def prorata_bosa(days, frac):
    """Droit proratisé, arrondi à l'unité SUPÉRIEURE (règle BOSA)."""
    num, den = frac
    if days is None or num == den:
        return days
    return -(-int(days) * num // den)   # division entière plafond, exacte

def _hols_dict(year):
    """Construit {date: nom} depuis get_public_holidays (liste de tuples)."""
    return {d: name for d, _, name in get_public_holidays(year)}

_DAY_NAMES = {0:'Lun',1:'Mar',2:'Mer',3:'Jeu',4:'Ven',5:'Sam',6:'Dim'}

def _team_day(dt, offset, hols):
    """Construit le dict jour pour la route team, identique au format get_day_info."""
    sh  = get_shift(dt, offset)
    hol = hols.get(dt)
    # code vide pour les jours normaux — sinon renderGrid affiche le badge CONGÉ
    code  = 'FERIE' if hol else ''
    label = hol if hol else SHIFT_LABELS.get(sh, sh)
    return {
        "date":         dt.isoformat(),
        "weekday":      dt.weekday(),
        "day_name":     _DAY_NAMES[dt.weekday()],
        "day_num":      dt.day,
        "base":         sh,
        "code":         code,
        "shift":        sh,
        "label":        label,
        "is_holiday":   bool(hol),
        "holiday_name": hol or "",
        "shift_hours":  SHIFT_HOURS.get(sh, ""),
        "is_today":     dt == date.today(),
        "remark":       "",
        "events":       [],
        "decale_38":    False,
        "decale_r":     False,
    }

@app.route("/api/calendar/team/<int:offset>/<int:year>/<int:month>")
def api_calendar_team(offset, year, month):
    """Calendrier d'une equipe (pas d'agent requis)."""
    if offset not in VALID_OFFSETS:
        return jsonify({"error": "Offset invalide"}), 400
    if not (1 <= month <= 12):
        return jsonify({"error": "Mois invalide"}), 400
    days_in_month = monthrange(year, month)[1]
    first_day_wd  = date(year, month, 1).weekday()
    hols = _hols_dict(year)
    days = [_team_day(date(year, month, d), offset, hols) for d in range(1, days_in_month + 1)]
    return jsonify({"year": year, "month": month,
                    "month_name": MONTH_NAMES_FR[month-1],
                    "first_weekday": first_day_wd, "days": days})

@app.route("/api/day/team/<int:offset>/<date_str>")
def api_day_team(offset, date_str):
    """Info jour pour une equipe (pas d'agent requis)."""
    if offset not in VALID_OFFSETS:
        return jsonify({"error": "Offset invalide"}), 400
    try:
        dt = date.fromisoformat(date_str)
    except ValueError:
        return jsonify({"error": "Date invalide"}), 400
    hols = _hols_dict(dt.year)
    return jsonify(_team_day(dt, offset, hols))

@app.route("/api/calendar/<aid>/<int:year>/<int:month>")
def api_calendar(aid, year, month):
    data  = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    if not (1 <= month <= 12):
        return jsonify({"error": "Mois invalide"}), 400
    days_in_month = monthrange(year, month)[1]
    first_day_wd  = date(year, month, 1).weekday()   # 0=Lun
    remarks = data.get("remarks", {}).get(aid, {})
    marks = _exchange_marks(data, aid)
    days = []
    for d in range(1, days_in_month + 1):
        day_info = get_day_info(date(year, month, d), aid, data)
        day_info["remark"] = remarks.get(day_info["date"], "")
        day_info["echanges"] = marks.get(day_info["date"], [])
        days.append(day_info)
    return jsonify({"year": year, "month": month,
                    "month_name": MONTH_NAMES_FR[month-1],
                    "first_weekday": first_day_wd,
                    "days": days})

@app.route("/api/remarks/<aid>/<date_str>", methods=["GET", "PUT"])
def api_remark(aid, date_str):
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    if "remarks" not in data:
        data["remarks"] = {}
    if request.method == "GET":
        txt = data["remarks"].get(aid, {}).get(date_str, "")
        return jsonify({"remark": txt})
    txt = (request.json or {}).get("remark", "").strip()
    if aid not in data["remarks"]:
        data["remarks"][aid] = {}
    if txt:
        data["remarks"][aid][date_str] = txt
    else:
        data["remarks"][aid].pop(date_str, None)
    save(data)
    return jsonify({"ok": True, "remark": txt})

@app.route("/api/shift_override/<aid>/<date_str>", methods=["PUT", "DELETE"])
def api_shift_override(aid, date_str):
    """Remplace ou supprime le poste manuellement pour un jour donné."""
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    data.setdefault("shift_overrides", {})
    if request.method == "DELETE":
        data["shift_overrides"].get(aid, {}).pop(date_str, None)
        save(data)
        return jsonify({"ok": True})
    shift = (request.json or {}).get("shift", "").upper()
    if shift != "R" and not is_worked_shift(shift):
        return jsonify({"error": "Shift invalide (M/S/N/R/12H/08H ou décalé ex: 07H30)"}), 400
    data["shift_overrides"].setdefault(aid, {})[date_str] = shift
    save(data)
    return jsonify({"ok": True, "shift": shift})

@app.route("/print/<aid>/<int:year>/<int:month>")
def print_month(aid, year, month):
    """Page A4 imprimable : jours prestés (MATIN/SOIR) du mois."""
    data = load()
    if aid not in data["agents"]:
        return "Agent inconnu", 404
    agent = data["agents"][aid]
    if not (1 <= month <= 12):
        return "Mois invalide", 400
    days_in_month = monthrange(year, month)[1]
    remarks = data.get("remarks", {}).get(aid, {})
    worked_days = []   # jours réellement prestés (comptés)
    greve_days  = []   # jours de grève (affichés, jamais comptés comme prestation)
    for d in range(1, days_in_month + 1):
        day_info = get_day_info(date(year, month, d), aid, data)
        day_info["remark"] = remarks.get(day_info["date"], "")
        if day_info["code"] == "GREVE":
            # Absence pour grève : affichée sur la fiche mais jamais un jour presté
            greve_days.append(day_info)
        # Jour presté = poste travaillé (M/S/N/12H/08H/décalé), sans congé/événement posé
        elif is_worked_shift(day_info["base"]) and day_info["code"] is None:
            worked_days.append(day_info)
    display_days = sorted(worked_days + greve_days, key=lambda x: x["day_num"])
    month_name = MONTH_NAMES_FR[month - 1]
    matin_count = sum(1 for d in worked_days if d["base"] == "M")
    soir_count  = sum(1 for d in worked_days if d["base"] == "S")
    day_names_full = {"Lun": "Lundi", "Mar": "Mardi", "Mer": "Mercredi",
                      "Jeu": "Jeudi", "Ven": "Vendredi", "Sam": "Samedi", "Dim": "Dimanche"}
    rows_html = ""
    for i, day in enumerate(display_days, 1):
        _pill = {"M": ("MATIN", "#dbeafe", "#1e40af"),
                 "S": ("SOIR",  "#ffedd5", "#9a3412"),
                 "N": ("NUIT",  "#e0e7ff", "#3730a3"),
                 "12H": ("12H", "#ede9fe", "#6d28d9"),
                 "08H": ("08H", "#ccfbf1", "#0f766e")}
        if day["code"] == "GREVE":
            pill_label, pill_bg, pill_color = ("GRÈVE", "#dcfce7", "#166534")
        else:
            pill_label, pill_bg, pill_color = _pill.get(day["base"], (day["base"], "#ccfbf1", "#0f766e"))
        remark_txt = day.get("remark", "")
        full_name  = day_names_full.get(day["day_name"], day["day_name"])
        rows_html += (
            '<tr>'
            '<td class="num">' + str(i) + '</td>'
            '<td class="date-cell">' + full_name + ' <strong>' + str(day["day_num"]).zfill(2) + '</strong></td>'
            '<td><span class="pill" style="background:' + pill_bg + ';color:' + pill_color + '">' + pill_label + '</span></td>'
            '<td class="remark-cell">' + (remark_txt or '') + '</td>'
            '</tr>'
        )
    if not rows_html:
        rows_html = '<tr><td colspan="4" style="text-align:center;color:#94a3b8;padding:20px">Aucun jour presté ce mois</td></tr>'
    today_str = date.today().strftime("%d/%m/%Y")
    page_html = (
        '<!DOCTYPE html>'
        '<html lang="fr"><head>'
        '<meta charset="utf-8">'
        '<title>Prestations ' + month_name + ' ' + str(year) + ' — ' + agent["name"] + '</title>'
        '<style>'
        '@page{size:A4 portrait;margin:15mm 15mm 20mm 15mm}'
        '*{box-sizing:border-box;margin:0;padding:0}'
        'body{font-family:"Segoe UI",Arial,sans-serif;font-size:11pt;color:#1e293b;background:#fff}'
        '.header{border-bottom:3px solid #1e40af;padding-bottom:10px;margin-bottom:16px;display:flex;justify-content:space-between;align-items:flex-end}'
        '.header h1{font-size:19pt;color:#1e40af;font-weight:700}'
        '.header .sub{font-size:10.5pt;color:#64748b;margin-top:3px}'
        '.header-right{text-align:right;font-size:8.5pt;color:#94a3b8}'
        '.summary{display:flex;gap:14px;margin-bottom:16px}'
        '.sbox{flex:1;border:1.5px solid #e2e8f0;border-radius:8px;padding:9px 12px;text-align:center}'
        '.sbox .val{font-size:24pt;font-weight:800;color:#1e40af}'
        '.sbox .lbl{font-size:8.5pt;color:#64748b;margin-top:2px;text-transform:uppercase;letter-spacing:.5px}'
        '.sbox.soir .val{color:#9a3412}'
        'table{width:100%;border-collapse:collapse;margin-bottom:14px}'
        'th{background:#1e40af;color:#fff;padding:8px 10px;text-align:left;font-size:9.5pt;font-weight:600;text-transform:uppercase;letter-spacing:.4px}'
        'td{padding:7px 10px;border-bottom:1px solid #e2e8f0;vertical-align:middle;font-size:10.5pt}'
        'tr:nth-child(even) td{background:#f8fafc}'
        'tr:last-child td{border-bottom:2px solid #1e40af}'
        '.num{width:32px;text-align:center;color:#94a3b8;font-size:9pt}'
        '.date-cell{width:160px}'
        '.pill{display:inline-block;padding:3px 12px;border-radius:20px;font-weight:700;font-size:9.5pt;letter-spacing:.6px}'
        '.remark-cell{color:#64748b;font-size:9pt;font-style:italic}'
        '.footer{position:fixed;bottom:8mm;left:15mm;right:15mm;font-size:7.5pt;color:#94a3b8;border-top:1px solid #e2e8f0;padding-top:4px;display:flex;justify-content:space-between}'
        '@media print{body{-webkit-print-color-adjust:exact;print-color-adjust:exact}}'
        '</style></head><body>'
        '<div class="header">'
        '  <div>'
        '    <h1>Prestations — ' + month_name + ' ' + str(year) + '</h1>'
        '    <div class="sub">Agent&nbsp;: <strong>' + agent["name"] + '</strong>&nbsp;&nbsp;|&nbsp;&nbsp;Prison de Namur / SPF Justice</div>'
        '  </div>'
        '  <div class="header-right">Généré le ' + today_str + '</div>'
        '</div>'
        '<div class="summary">'
        '  <div class="sbox"><div class="val">' + str(len(worked_days)) + '</div><div class="lbl">Jours prestés</div></div>'
        '  <div class="sbox"><div class="val">' + str(matin_count) + '</div><div class="lbl">Postes Matin</div></div>'
        '  <div class="sbox soir"><div class="val">' + str(soir_count) + '</div><div class="lbl">Postes Soir</div></div>'
        + ('  <div class="sbox" style="border-color:#16a34a"><div class="val" style="color:#16a34a">' + str(len(greve_days)) + '</div><div class="lbl">Jours de grève</div></div>' if greve_days else '')
        + '</div>'
        '<table>'
        '  <thead><tr><th>#</th><th>Date</th><th>Poste</th><th>Remarque</th></tr></thead>'
        '  <tbody>' + rows_html + '</tbody>'
        '</table>'
        '<div class="footer">'
        '  <span>HoraireManager — Prison de Namur / SPF Justice</span>'
        '  <span>' + agent["name"] + '&nbsp;|&nbsp;' + month_name + ' ' + str(year) + '</span>'
        '</div>'
        '<script>window.print();</script>'
        '</body></html>'
    )
    return Response(page_html, mimetype='text/html; charset=utf-8')

# ── FICHE ANNUELLE INTERACTIVE (6 mois en haut + 6 en bas, A4 portrait) ─────
_FICHE_TEAM = {0: 4, 7: 8, 14: 1, 21: 5, 28: 2, 35: 6, 42: 3, 49: 7}

# Postes TRAVAILLÉS (colorés) ; tout le reste (R/36/38/congé) = grisé
def _poste_kind(p):
    """Classe CSS du poste : m/s/n/w12/w08/dec = travaillé (coloré), off = grisé."""
    if p == 'M':   return 'm'
    if p == 'S':   return 's'
    if p == 'N':   return 'n'
    if p == '12H': return 'w12'
    if p == '08H': return 'w08'
    if is_worked_shift(p): return 'dec'   # horaire décalé (07H30, 09H…)
    return 'off'   # R, 36, 38, congés, 4/5… -> grisé

_FICHE_CSS = """
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Segoe UI',Arial,sans-serif;background:#475569;color:#0f172a;padding:14px}
.sheet{background:#fff;width:210mm;min-height:297mm;margin:0 auto;padding:8mm 7mm;
  box-shadow:0 4px 24px rgba(0,0,0,.35);border-radius:4px}
.hdr{display:flex;justify-content:space-between;align-items:flex-end;
  border-bottom:3px solid #1e40af;padding-bottom:6px;margin-bottom:7px}
.hdr h1{font-size:15pt;color:#1e40af;font-weight:800;letter-spacing:.3px}
.hdr .sub{font-size:8pt;color:#64748b;margin-top:2px}
.legend{display:flex;gap:9px;align-items:center;font-size:7.5pt;color:#475569;flex-wrap:wrap;justify-content:flex-end}
.legend .b{display:inline-flex;align-items:center;gap:3px}
.legend .sw{width:11px;height:11px;border-radius:3px;display:inline-block}
.sw.m{background:#fecaca}.sw.s{background:#fed7aa}.sw.n{background:#c7d2fe}
.sw.w12{background:#ddd6fe}.sw.w08{background:#99f6e4}.sw.dec{background:#fde68a}.sw.off{background:#cbd5e1}
table{width:100%;border-collapse:collapse;table-layout:fixed;margin-bottom:5mm}
table.b2{margin-bottom:0}
th{background:#1e40af;color:#fff;font-size:8pt;font-weight:700;padding:3px 2px;
  text-transform:uppercase;letter-spacing:.2px;border:1px solid #1e3a8a}
td{border:1px solid #e2e8f0;height:3.7mm;padding:0 3px;vertical-align:middle;
  white-space:nowrap;overflow:hidden}
td.empty{background:#f8fafc}
td.d{font-size:7pt;line-height:1}
/* Largeurs FIXES -> toutes les colonnes alignées (M, S, R, 4/5, 12H, VAC… même gabarit) */
td.d .dn{display:inline-block;width:22px;color:#94a3b8;font-size:6.5pt}
td.d .num{display:inline-block;width:15px;text-align:right;font-weight:700;font-size:7pt}
td.d .pose{display:inline-block;width:24px;text-align:center;font-weight:800;
  border-radius:3px;padding:1px 0;margin:0 3px;font-size:7pt;box-sizing:border-box}
/* POSTES TRAVAILLÉS = colorés */
td.m .pose{background:#fee2e2;color:#b91c1c}
td.s .pose{background:#ffedd5;color:#c2410c}
td.n .pose{background:#e0e7ff;color:#3730a3}
td.w12 .pose{background:#ede9fe;color:#6d28d9}
td.w08 .pose{background:#ccfbf1;color:#0f766e}
td.dec .pose{background:#fef3c7;color:#92400e}
/* TOUT LE RESTE (R/36/38/congé/4-5) = case grisée */
td.off{background:#cbd5e1}
td.off .pose{background:transparent;color:#334155}
td.off .dn,td.off .num{color:#64748b}
td.d .c{vertical-align:middle;cursor:pointer;width:11px;height:11px;accent-color:#1e40af;margin-left:2px}
/* CASE C MANUELLE COCHÉE -> grise cette case */
td.d.on{background:#cbd5e1!important}
td.d.on .pose{background:transparent!important;color:#334155!important}
td.d.on .dn,td.d.on .num{color:#64748b}
.bar{max-width:210mm;margin:0 auto 12px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.bar button{background:#1e40af;color:#fff;border:none;border-radius:7px;
  padding:8px 16px;font-size:13px;font-weight:600;cursor:pointer}
.bar button.ghost{background:#fff;color:#1e40af;border:1px solid #1e40af}
.bar .yr{margin-left:auto;font-size:13px;color:#e2e8f0}
@page{size:A4 portrait;margin:8mm}
@media print{
  body{background:#fff;padding:0}
  .bar{display:none}
  .sheet{box-shadow:none;width:auto;min-height:auto;padding:0;border-radius:0}
  *{-webkit-print-color-adjust:exact;print-color-adjust:exact}
}
"""

_FICHE_JS = """
const KEY='STORAGEKEY';
function tog(cb){cb.closest('td').classList.toggle('on', cb.checked);save();}
function save(){
  const on=[...document.querySelectorAll('input.c:checked')].map(c=>c.dataset.k);
  localStorage.setItem(KEY, JSON.stringify(on));
}
function load(){
  let on=[]; try{on=JSON.parse(localStorage.getItem(KEY)||'[]')}catch(e){}
  const set=new Set(on);
  document.querySelectorAll('input.c').forEach(cb=>{
    if(set.has(cb.dataset.k)){cb.checked=true;cb.closest('td').classList.add('on');}
  });
}
function clearAll(){
  if(!confirm('Décocher toutes les cases C manuelles ?'))return;
  document.querySelectorAll('input.c').forEach(cb=>{cb.checked=false;cb.closest('td').classList.remove('on');});
  save();
}
document.addEventListener('DOMContentLoaded', load);
"""

def _fiche_block(year, months, day_fn, css_cls=''):
    """Un bloc de 6 mois (6 colonnes x 31 lignes). day_fn(d)->(badge,kind,title)."""
    head = "".join(f'<th>{MONTH_NAMES_FR[m-1].capitalize()}</th>' for m in months)
    rows = []
    for day in range(1, 32):
        tds = []
        for m in months:
            try:
                d = date(year, m, day)
            except ValueError:
                tds.append('<td class="empty"></td>')
                continue
            badge, kind, title = day_fn(d)
            dn  = DAY_NAMES_FR[d.weekday()]
            key = f'{m}-{day}'
            t   = f' title="{title}"' if title else ''
            tds.append(
                f'<td class="d {kind}" data-k="{key}"{t}>'
                f'<span class="dn">{dn}</span>'
                f'<span class="num">{day}</span>'
                f'<span class="pose">{badge}</span>'
                f'<input type="checkbox" class="c" data-k="{key}" '
                f'onchange="tog(this)" title="Congé (marquage manuel)">'
                f'</td>'
            )
        rows.append(f'<tr>{"".join(tds)}</tr>')
    return (f'<table class="{css_cls}"><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')

def _fiche_page(year, title_html, subtitle, day_fn, storage_key):
    """Page complète : 6 premiers mois en haut, 6 derniers en bas (A4 portrait)."""
    block_top = _fiche_block(year, [1, 2, 3, 4, 5, 6],  day_fn, 'b1')
    block_bot = _fiche_block(year, [7, 8, 9, 10, 11, 12], day_fn, 'b2')
    js = _FICHE_JS.replace("STORAGEKEY", storage_key)
    html = (
        '<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{title_html} — {year}</title>'
        f'<style>{_FICHE_CSS}</style></head><body>'
        '<div class="bar">'
        '<button onclick="window.print()">🖨️ Imprimer / PDF</button>'
        '<button class="ghost" onclick="clearAll()">Tout décocher</button>'
        f'<span class="yr">{title_html} · {year}</span>'
        '</div>'
        '<div class="sheet">'
        '<div class="hdr">'
        f'<div><h1>Prison de Namur — {year}</h1>'
        f'<div class="sub">{subtitle}</div></div>'
        '<div class="legend">'
        '<span class="b"><span class="sw m"></span>Matin</span>'
        '<span class="b"><span class="sw s"></span>Soir</span>'
        '<span class="b"><span class="sw n"></span>Nuit</span>'
        '<span class="b"><span class="sw w12"></span>12H</span>'
        '<span class="b"><span class="sw w08"></span>08H</span>'
        '<span class="b"><span class="sw dec"></span>Décalé</span>'
        '<span class="b"><span class="sw off"></span>Repos / Congé</span>'
        '</div></div>'
        + block_top + block_bot +
        '</div>'
        f'<script>{js}</script>'
        '</body></html>'
    )
    return Response(html, mimetype='text/html; charset=utf-8')

@app.route("/fiche/<int:offset>/<int:year>")
def fiche_blank(offset, year):
    """Fiche annuelle VIERGE : cycle brut de l'équipe (sans 4/5 ni congés)."""
    if offset not in VALID_OFFSETS:
        return "Offset invalide", 400
    team = _FICHE_TEAM.get(offset, "?")

    def day_fn(d):
        sh = get_shift(d, offset)
        return (sh, _poste_kind(sh), '')

    return _fiche_page(year, f"Équipe {team}",
                       f"Horaire annuel vierge · Équipe {team} · SPF Justice",
                       day_fn, f"fiche_{offset}_{year}")

def _agent_fiche_day(d, aid, data):
    """(badge, kind, title) d'un jour pour les fiches agent (annuelle & mensuelle)."""
    info = get_day_info(d, aid, data)
    base = info["base"]
    code = info["code"]
    # Férié/pont : afficher le POSTE RÉEL (travaillé->coloré, repos->grisé).
    # (FERIE/PONT sont aussi des clés du catalogue -> traités AVANT la branche congé)
    if code in ("FERIE", "PONT"):
        return (base, _poste_kind(base), info.get("label") or "Férié")
    if code in LEAVE_CATALOG:                 # congé/absence -> grisé + code (3 car. max, aligné)
        return (code[:3], 'off', info.get("label") or code)
    if code == '4/5':                         # jour 4/5 -> grisé, marqué 4/5
        return ('4/5', 'off', 'Régime 4/5')
    # Postes (M/S/N/12H/08H/décalés travaillés -> colorés ; R/36/38 -> grisés)
    return (base, _poste_kind(base), info.get("label") or '')

@app.route("/fiche/agent/<aid>/<int:year>")
def fiche_agent(aid, year):
    """Fiche annuelle PERSONNELLE : horaire réel de l'agent avec ses
    modifications (régime 4/5, congés, surcharges de poste, fériés).
    Tout ce qui n'est pas un poste travaillé (M/S/N/12H/08H/décalé) est grisé."""
    data = load()
    if aid not in data["agents"]:
        return "Agent inconnu", 404
    agent = data["agents"][aid]
    team  = _FICHE_TEAM.get(agent.get("team_offset", 0), "?")
    day_fn = lambda d: _agent_fiche_day(d, aid, data)
    return _fiche_page(year, agent["name"],
                       f"Horaire personnel · {agent['name']} · Équipe {team} · SPF Justice",
                       day_fn, f"fiche_agent_{aid}_{year}")

# ── FICHE MENSUELLE (1 mois, compteur jours prestés + remboursement km) ──────
_FICHE_MOIS_CSS = """
.wrap{display:flex;gap:6mm;align-items:flex-start}
.wrap table{width:47%;margin-bottom:0}
.wrap td{height:6.4mm}
.wrap td.d{font-size:8pt}
.wrap td.d .dn{width:26px;font-size:7.5pt}
.wrap td.d .num{width:17px;font-size:8pt}
.wrap td.d .pose{width:46px;font-size:8pt;padding:2px 0}
.side{flex:1;display:flex;flex-direction:column;gap:5mm}
.panel{border:1px solid #e2e8f0;border-radius:6px;padding:4mm}
.panel h2{font-size:10pt;color:#1e40af;margin-bottom:3mm;border-bottom:2px solid #1e40af;padding-bottom:1.5mm}
.cnt{width:100%;border-collapse:collapse;table-layout:auto;margin-bottom:0}
.cnt td,.cnt th{border:1px solid #e2e8f0;font-size:8.5pt;padding:3px 6px;height:auto;white-space:nowrap}
.cnt th{background:#eff6ff;color:#1e40af;text-align:left;text-transform:none;letter-spacing:0;font-weight:600}
.cnt td.v{text-align:right;font-weight:800;width:52px}
.cnt tr.tot td{background:#1e40af;color:#fff;font-weight:800;font-size:9.5pt;border-color:#1e3a8a}
.km input{width:100%;border:1px solid #cbd5e1;border-radius:4px;padding:3px 5px;font-size:9pt;
  font-weight:700;text-align:right;font-family:inherit;color:#0f172a;background:#fff}
.km .res{text-align:right;font-weight:800;font-size:9.5pt}
.km .res.neg{color:#b91c1c}
.km .res.pos{color:#15803d}
.note{font-size:7pt;color:#94a3b8;margin-top:2mm;line-height:1.35}
.bar select{padding:7px 10px;border-radius:7px;border:1px solid #1e40af;font-size:13px;
  font-weight:600;color:#1e40af;background:#fff;cursor:pointer}
@media print{.km input{border:none}}
"""

_FICHE_MOIS_JS = """
const KEY='STORAGEKEY';
function tog(cb){cb.closest('td').classList.toggle('on', cb.checked);save();refresh();}
function save(){
  const on=[...document.querySelectorAll('input.c:checked')].map(c=>c.dataset.k);
  localStorage.setItem(KEY, JSON.stringify(on));
}
function loadCk(){
  let on=[]; try{on=JSON.parse(localStorage.getItem(KEY)||'[]')}catch(e){}
  const set=new Set(on);
  document.querySelectorAll('input.c').forEach(cb=>{
    if(set.has(cb.dataset.k)){cb.checked=true;cb.closest('td').classList.add('on');}
  });
}
function clearAll(){
  if(!confirm('Décocher toutes les cases C manuelles ?'))return;
  document.querySelectorAll('input.c').forEach(cb=>{cb.checked=false;cb.closest('td').classList.remove('on');});
  save();refresh();
}
const KINDS={m:'Matin (M)',s:'Soir (S)',n:'Nuit (N · 22h-06h30)',w12:'Jour 12H',w08:'Jour 08H',dec:'Horaire décalé (8h)'};
function counts(){
  const c={m:0,s:0,n:0,w12:0,w08:0,dec:0};
  document.querySelectorAll('td.d').forEach(td=>{
    if(td.classList.contains('on'))return;      // marqué congé manuellement -> exclu
    for(const k in c){ if(td.classList.contains(k)){c[k]++;break;} }
  });
  return c;
}
function fmt(x){return x.toLocaleString('fr-BE',{minimumFractionDigits:2,maximumFractionDigits:2});}
function refresh(){
  const c=counts(); let tot=0, rows='';
  for(const k in KINDS){ rows+='<tr><th>'+KINDS[k]+'</th><td class="v">'+c[k]+'</td></tr>'; tot+=c[k]; }
  rows+='<tr class="tot"><td>TOTAL jours prestés</td><td class="v">'+tot+'</td></tr>';
  document.getElementById('cnt-body').innerHTML=rows;
  const km   =parseFloat(document.getElementById('km').value)||0;
  const tarif=parseFloat(document.getElementById('tarif').value)||0;
  const remb =parseFloat(document.getElementById('remb').value)||0;
  const totKm=tot*km, calc=totKm*tarif, diff=calc-remb;
  document.getElementById('nbj').textContent=tot;
  document.getElementById('tot-km').textContent=fmt(totKm)+' km';
  document.getElementById('calc').textContent=fmt(calc)+' €';
  const dEl=document.getElementById('diff');
  dEl.textContent=(diff>0?'+':'')+fmt(diff)+' €';
  dEl.className='res '+(diff>0.004?'neg':(diff<-0.004?'pos':''));
  localStorage.setItem(KEY+'_km', JSON.stringify({
    km:document.getElementById('km').value,
    tarif:document.getElementById('tarif').value,
    remb:document.getElementById('remb').value}));
}
function loadKm(){
  try{
    const v=JSON.parse(localStorage.getItem(KEY+'_km')||'{}');
    if(v.km)document.getElementById('km').value=v.km;
    if(v.tarif)document.getElementById('tarif').value=v.tarif;
    if(v.remb)document.getElementById('remb').value=v.remb;
  }catch(e){}
}
function goTo(y,m){location.href='/fiche/mois/AGENTID/'+y+'/'+m;}
document.addEventListener('DOMContentLoaded',()=>{loadCk();loadKm();refresh();});
"""

@app.route("/fiche/mois/<aid>/<int:year>/<int:month>")
def fiche_month(aid, year, month):
    """Fiche MENSUELLE : même présentation que la fiche annuelle, un seul mois,
    avec compteur de jours prestés (M/S/N/12H/08H/décalés) et tableau de
    remboursement kilométrique (comparaison montant calculé / remboursé)."""
    data = load()
    if aid not in data["agents"]:
        return "Agent inconnu", 404
    if not (1 <= month <= 12):
        return "Mois invalide", 400
    agent = data["agents"][aid]
    team  = _FICHE_TEAM.get(agent.get("team_offset", 0), "?")
    month_name = MONTH_NAMES_FR[month - 1].capitalize()

    rows = []
    for day in range(1, monthrange(year, month)[1] + 1):
        d = date(year, month, day)
        badge, kind, title = _agent_fiche_day(d, aid, data)
        dn  = DAY_NAMES_FR[d.weekday()]
        key = f'{month}-{day}'
        t   = f' title="{title}"' if title else ''
        rows.append(
            f'<tr><td class="d {kind}" data-k="{key}"{t}>'
            f'<span class="dn">{dn}</span>'
            f'<span class="num">{day}</span>'
            f'<span class="pose">{badge}</span>'
            f'<input type="checkbox" class="c" data-k="{key}" '
            f'onchange="tog(this)" title="Congé (marquage manuel)">'
            f'</td></tr>'
        )

    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
    month_opts = "".join(
        f'<option value="{m}"{" selected" if m == month else ""}>'
        f'{MONTH_NAMES_FR[m-1].capitalize()}</option>' for m in range(1, 13))
    year_opts = "".join(
        f'<option value="{y}"{" selected" if y == year else ""}>{y}</option>'
        for y in range(year - 1, year + 3))
    js = (_FICHE_MOIS_JS
          .replace("STORAGEKEY", f"fiche_mois_{aid}_{year}_{month}")
          .replace("AGENTID", aid))

    html = (
        '<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{agent["name"]} — {month_name} {year}</title>'
        f'<style>{_FICHE_CSS}{_FICHE_MOIS_CSS}</style></head><body>'
        '<div class="bar">'
        '<button onclick="window.print()">🖨️ Imprimer / PDF</button>'
        '<button class="ghost" onclick="clearAll()">Tout décocher</button>'
        f'<button class="ghost" onclick="goTo({prev_y},{prev_m})">◀</button>'
        '<select id="selm" onchange="goTo(document.getElementById(\'sely\').value,this.value)">'
        f'{month_opts}</select>'
        '<select id="sely" onchange="goTo(this.value,document.getElementById(\'selm\').value)">'
        f'{year_opts}</select>'
        f'<button class="ghost" onclick="goTo({next_y},{next_m})">▶</button>'
        f'<span class="yr">{agent["name"]} · {month_name} {year}</span>'
        '</div>'
        '<div class="sheet">'
        '<div class="hdr">'
        f'<div><h1>Prison de Namur — {month_name} {year}</h1>'
        f'<div class="sub">Fiche mensuelle · {agent["name"]} · Équipe {team} · SPF Justice</div></div>'
        '<div class="legend">'
        '<span class="b"><span class="sw m"></span>Matin</span>'
        '<span class="b"><span class="sw s"></span>Soir</span>'
        '<span class="b"><span class="sw n"></span>Nuit</span>'
        '<span class="b"><span class="sw w12"></span>12H</span>'
        '<span class="b"><span class="sw w08"></span>08H</span>'
        '<span class="b"><span class="sw dec"></span>Décalé</span>'
        '<span class="b"><span class="sw off"></span>Repos / Congé</span>'
        '</div></div>'
        '<div class="wrap">'
        f'<table><thead><tr><th>{month_name} {year}</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
        '<div class="side">'
        '<div class="panel"><h2>🧮 Jours prestés du mois</h2>'
        '<table class="cnt"><tbody id="cnt-body"></tbody></table>'
        '<div class="note">Sont comptés : les postes M, S, N (nuit 22h-06h30), 12H, 08H '
        'et les horaires décalés (shift de 8h). Repos, congés, 4/5 et cases cochées '
        'manuellement sont exclus du compteur.</div></div>'
        '<div class="panel"><h2>🚗 Remboursement kilométrique</h2>'
        '<table class="cnt km"><tbody>'
        '<tr><th>Jours prestés (aller-retour)</th><td class="v" id="nbj">0</td></tr>'
        '<tr><th>Km aller-retour officiel</th><td class="v">'
        '<input type="number" id="km" step="0.1" min="0" oninput="refresh()" placeholder="0,0"></td></tr>'
        '<tr><th>Tarif administration (€/km)</th><td class="v">'
        '<input type="number" id="tarif" step="0.0001" min="0" oninput="refresh()" placeholder="0,0000"></td></tr>'
        '<tr><th>Total km du mois</th><td class="res" id="tot-km">0,00 km</td></tr>'
        '<tr class="tot"><td>Montant calculé</td><td class="v" id="calc">0,00 €</td></tr>'
        '<tr><th>Montant remboursé par l\'État (€)</th><td class="v">'
        '<input type="number" id="remb" step="0.01" min="0" oninput="refresh()" placeholder="0,00"></td></tr>'
        '<tr><th>Différence (calculé − remboursé)</th><td class="res" id="diff">0,00 €</td></tr>'
        '</tbody></table>'
        '<div class="note">Encodez le km aller-retour officiel et le tarif au km de '
        'l\'administration : le montant est calculé sur les jours prestés du mois. '
        'Comparez ensuite avec le montant réellement remboursé par l\'État. '
        'Les valeurs encodées sont conservées sur cet appareil.</div></div>'
        '</div>'
        '</div>'
        f'<script>{js}</script>'
        '</body></html>'
    )
    return Response(html, mimetype='text/html; charset=utf-8')

def _jours_conge_effectifs(aid, data, date_start, date_end):
    """Nombre de jours ou l'agent est cense travailler (hors ferie/pont) dans
    l'intervalle [date_start, date_end] — meme decompte que /api/entitlements,
    utilise pour verifier les plafonds annuels (ex: MIOF 20j/an)."""
    es, ee = date.fromisoformat(date_start), date.fromisoformat(date_end)
    hols = {h[0] for h in get_public_holidays(es.year)}
    if ee.year != es.year:
        hols |= {h[0] for h in get_public_holidays(ee.year)}
    n, d = 0, es
    while d <= ee:
        base = get_day_info(d, aid, data)["base"]
        if is_worked_shift(base) and d not in hols:
            n += 1
        d += timedelta(1)
    return n

@app.route("/api/events", methods=["POST"])
def api_add_event():
    data = load()
    body = request.json
    aid  = body["agent_id"]
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 400
    if body["code"] not in LEAVE_CATALOG:
        return jsonify({"error": f"Code inconnu: {body['code']}"}), 400
    # Maladie 1 jour sans certificat : max 2 par année civile (AR 19/11/1998, mod. 17/05/2019)
    if body["code"] == "MSC":
        if body["date_start"] != body["date_end"]:
            return jsonify({"error": "Maladie sans certificat : 1 seul jour à la fois (BOSA)"}), 400
        yr = body["date_start"][:4]
        used = sum(1 for e in data["events"]
                   if e["agent_id"] == aid and e["code"] == "MSC"
                   and e["date_start"][:4] == yr)
        if used >= 2:
            return jsonify({"error": f"Limite BOSA atteinte : 2 jours sans certificat déjà pris en {yr} — certificat médical requis"}), 400
    # Motifs impérieux d'ordre familial : max 20j/an, stat. et contractuels (AR 19/11/1998 art. 38-40 + AR 11/10/1991)
    if body["code"] == "MIOF":
        quota = LEAVE_CATALOG["MIOF"].get("days") or 0
        yr = body["date_start"][:4]
        nouveaux = _jours_conge_effectifs(aid, data, body["date_start"], body["date_end"])
        deja_pris = sum(
            _jours_conge_effectifs(aid, data, e["date_start"], e["date_end"])
            for e in data["events"]
            if e["agent_id"] == aid and e["code"] == "MIOF" and e["date_start"][:4] == yr
        )
        if deja_pris + nouveaux > quota:
            return jsonify({"error": f"Limite MIOF atteinte : {deja_pris}/{quota} j déjà pris en {yr} — cette demande de {nouveaux} j dépasse le plafond annuel"}), 400
    # Pas de doublon : même type d'absence aux mêmes dates déjà encodé
    # (ici ou dans MEDEX Manager via le calendrier commun).
    if any(e["agent_id"] == aid and e["code"] == body["code"]
           and e["date_start"] == body["date_start"] and e["date_end"] == body["date_end"]
           for e in data["events"]):
        return jsonify({"error": "Ce congé est déjà encodé à ces dates (pas de doublon)."}), 409
    status = body.get("status", "demande")
    if status not in ("demande", "accepte"):
        status = "demande"
    ev = {"agent_id": aid, "code": body["code"],
          "label": LEAVE_CATALOG[body["code"]]["label"],
          "category": LEAVE_CATALOG[body["code"]]["category"],
          "date_start": body["date_start"], "date_end": body["date_end"],
          "note": body.get("note", ""), "status": status,
          "created": date.today().isoformat()}
    data["events"].append(ev)
    save(data)
    return jsonify({"ok": True})

@app.route("/api/events/confirm", methods=["POST"])
def api_confirm_event():
    """Confirme un congé demandé — en totalité ou sur une plage partielle.
    La partie confirmée passe en 'accepte' ; le reste demeure 'demande'
    (un congé peut donc être scindé en jusqu'à 3 morceaux)."""
    data = load()
    body = request.json or {}
    aid  = body.get("agent_id")
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 400
    key = (body.get("code"), body.get("date_start"), body.get("date_end"))
    # Plage confirmée (par défaut : tout le congé)
    c_start = body.get("confirm_start") or key[1]
    c_end   = body.get("confirm_end")   or key[2]
    try:
        cs, ce = date.fromisoformat(c_start), date.fromisoformat(c_end)
    except (ValueError, TypeError):
        return jsonify({"error": "Dates de confirmation invalides"}), 400

    out, target = [], None
    for e in data["events"]:
        if (e["agent_id"] == aid and e["code"] == key[0]
                and e["date_start"] == key[1] and e["date_end"] == key[2]
                and e.get("status", "accepte") == "demande"):
            target = e
        else:
            out.append(e)
    if target is None:
        return jsonify({"error": "Congé demandé introuvable"}), 404
    if target.get("doc"):
        return jsonify({"error": "Ce congé suit une demande MEDEX : encodez la décision dans MEDEX (Mes demandes → Réponse)"}), 400

    es, ee = date.fromisoformat(target["date_start"]), date.fromisoformat(target["date_end"])
    cs, ce = max(cs, es), min(ce, ee)
    if cs > ce:
        return jsonify({"error": "La plage confirmée est hors du congé"}), 400

    def _clone(s, e, st):
        n = dict(target); n["date_start"] = s.isoformat()
        n["date_end"] = e.isoformat(); n["status"] = st
        return n

    if es < cs:                              # avant : reste demandé
        out.append(_clone(es, cs - timedelta(1), "demande"))
    out.append(_clone(cs, ce, "accepte"))    # confirmé
    if ce < ee:                              # après : reste demandé
        out.append(_clone(ce + timedelta(1), ee, "demande"))

    data["events"] = out
    save(data)
    return jsonify({"ok": True})

@app.route("/api/events", methods=["DELETE"])
def api_del_event():
    data = load()
    body = request.json
    if any(e.get("doc") for e in data["events"]
           if e["agent_id"] == body["agent_id"] and e["date_start"] == body["date_start"]
           and e["code"] == body["code"]):
        return jsonify({"error": "Cette absence vient d'un document MEDEX : supprimez-la dans MEDEX"}), 400
    before = len(data["events"])
    data["events"] = [e for e in data["events"]
                      if not (e["agent_id"] == body["agent_id"]
                              and e["date_start"] == body["date_start"]
                              and e["code"] == body["code"])]
    save(data)
    return jsonify({"removed": before - len(data["events"])})

@app.route("/api/balance/<aid>/<int:year>")
def api_balance(aid, year):
    data  = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    agent = data["agents"][aid]
    # Age exact au 01/01 de l'annee (sans arrondi — pas d'anticipation d'anniversaire)
    bd_str = agent.get("birth_date")
    if bd_str:
        bd  = date.fromisoformat(bd_str)
        age = year - bd.year - (1 if (1, 1) < (bd.month, bd.day) else 0)
    else:
        age = agent.get("age", 40)
    vac_info  = get_vac_entitlement(age)
    # Prorata BOSA si prestations réduites (4/5, mi-temps) — arrondi supérieur
    _frac      = regime_fraction(agent)
    vac_droit  = prorata_bosa(vac_info["days"], _frac)
    sick_droit = prorata_bosa(21, _frac)   # allocation annuelle indicative
    counters   = {}   # jours ACCEPTÉS (entament le solde)
    pending    = {}   # jours DEMANDÉS (comptés à part, provisoires)
    hols       = {h[0] for h in get_public_holidays(year)}
    offset     = agent["team_offset"]
    for e in data["events"]:
        if e["agent_id"] != aid:
            continue
        es, ee = date.fromisoformat(e["date_start"]), date.fromisoformat(e["date_end"])
        code   = e["code"]
        days   = 0
        d = es
        while d <= ee:
            if d.year == year:
                # Poste réellement prévu pour CET agent (4/5, régime fixe,
                # mi-temps, surcharges) — et non le cycle brut d'équipe.
                base = get_day_info(d, aid, data)["base"]
                if is_worked_shift(base) and d not in hols:
                    days += 1
            d += timedelta(1)
        bucket = pending if e.get("status", "accepte") == "demande" else counters
        bucket[code] = bucket.get(code, 0) + days
    vac_used  = counters.get("VAC",  0)
    vac_att   = pending.get("VAC",   0)   # vacances en attente de validation
    sick_used = counters.get("MAL",  0) + counters.get("MAL_LONG", 0) + counters.get("MSC", 0)
    # Jours sans certificat : comptés en NOMBRE D'ABSENCES (max 2/an), pas en jours cycle
    msc_used = sum(1 for e in data["events"]
                   if e["agent_id"] == aid and e["code"] == "MSC"
                   and e["date_start"][:4] == str(year))
    return jsonify({
        "agent": agent["name"], "year": year, "age": age,
        "regime": regime_label(_frac),   # '4/5', '1/2' ou '' (temps plein)
        "vacances": {"droit": vac_droit,  "utilise": vac_used,  "solde": vac_droit - vac_used,
                     "en_attente": vac_att},
        "maladie":  {"droit": sick_droit, "utilise": sick_used, "solde": sick_droit - sick_used},
        "sans_certif": {"droit": 2, "utilise": msc_used, "solde": 2 - msc_used},
        "detail": counters, "en_attente": pending,
    })

@app.route("/api/entitlements/<aid>/<int:year>")
def api_entitlements(aid, year):
    """Tableau de bord complet des droits legaux BOSA pour l'annee donnee."""
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    agent  = data["agents"][aid]
    offset = agent["team_offset"]

    # Age EXACT au 01/01 de l'annee de reference (sans arrondi — sans anticiper l'anniversaire)
    # L'agent voit l'age qu'il a au debut de l'annee; si son anniversaire change la tranche
    # en cours d'annee, on affiche la date de changement dans le frontend.
    bd_str = agent.get("birth_date")
    if bd_str:
        bd     = date.fromisoformat(bd_str)
        # Age au 1er janvier de l'annee cible (exact, pas d'arrondi)
        age_yr = year - bd.year - (1 if (1, 1) < (bd.month, bd.day) else 0)
        # Birthday this year (info supplementaire pour le frontend)
        try:
            bday_this_year = date(year, bd.month, bd.day).isoformat()
        except ValueError:
            bday_this_year = None  # 29 fevrier annee non-bissextile
    else:
        age_yr = agent.get("age", 40)
        bd     = None
        bday_this_year = None

    # Droits vacances annuels + reliquat
    vac_info = get_vac_entitlement(age_yr)
    # Prorata BOSA appliqué aux valeurs INDICATIVES seulement : un quota saisi
    # manuellement provient de la fiche RH et est déjà proratisé — on n'y touche pas.
    _frac         = regime_fraction(agent)
    _regime_lbl   = regime_label(_frac)
    vac_auto_prorata = prorata_bosa(vac_info["days"], _frac)
    reliquat = data.get("reliquats", {}).get(aid, {}).get(str(year), 0)
    # Capitals manuels saisis par l'utilisateur (overrides calcul auto)
    manual_caps = data.get("capitals", {}).get(aid, {}).get(str(year), {})
    vac_droit_manual = manual_caps.get("vacances")   # None = non saisi = 0
    sick_cap_manual  = manual_caps.get("maladie")    # None = non saisi = 0
    # Droit vacances effectif : 0 par défaut, l'utilisateur saisit son quota réel
    vac_droit_eff = vac_droit_manual if vac_droit_manual is not None else 0
    # Detecter si l'anniversaire de cette annee change la tranche vacances
    next_bracket_info = None
    if bd_str and bday_this_year:
        age_after_bday = age_yr + 1
        vac_after = get_vac_entitlement(age_after_bday)
        if vac_after["days"] != vac_info["days"]:
            _after_prorata = prorata_bosa(vac_after["days"], _frac)
            next_bracket_info = {
                "date":   bday_this_year,
                "age":    age_after_bday,
                "days":   _after_prorata,
                "delta":  _after_prorata - vac_auto_prorata,
            }

    # Capital maladie (calcule a partir d'aujourd'hui, annees COMPLETES sans arrondi)
    cs_str    = agent.get("career_start")
    sick_info = None
    if cs_str:
        cs = date.fromisoformat(cs_str)
        today = date.today()
        svc_months = (today.year - cs.year) * 12 + (today.month - cs.month)
        sick_info = get_sick_capital(svc_months)

    # Cache jours feries par annee
    _hc: dict = {}
    def hols(yr):
        if yr not in _hc:
            _hc[yr] = {h[0] for h in get_public_holidays(yr)}
        return _hc[yr]

    # Comptage de tous les conges : cette annee + total toutes annees pour MAL
    counters_year  = {}   # code -> jours ACCEPTÉS pris cette annee
    pending_year   = {}   # code -> jours DEMANDÉS (en attente), cette annee
    sick_all_years = 0    # total historique MAL/MAL_LONG pour le capital

    for e in data["events"]:
        if e["agent_id"] != aid:
            continue
        es   = date.fromisoformat(e["date_start"])
        ee   = date.fromisoformat(e["date_end"])
        code = e["code"]
        is_pending = e.get("status", "accepte") == "demande"
        d = es
        while d <= ee:
            # Poste réellement prévu pour CET agent (4/5, régime fixe, mi-temps,
            # surcharges) — et non le cycle brut d'équipe.
            base = get_day_info(d, aid, data)["base"]
            if is_worked_shift(base) and d not in hols(d.year):
                if d.year == year:
                    if is_pending:
                        pending_year[code] = pending_year.get(code, 0) + 1
                    else:
                        counters_year[code] = counters_year.get(code, 0) + 1
                # Un congé maladie n'est pas "demandé" ; on ne compte que l'accepté
                if code in ("MAL", "MAL_LONG") and not is_pending:
                    sick_all_years += 1
            d += timedelta(1)

    vac_used = counters_year.get("VAC", 0)

    # Construire le detail de chaque type de conge
    conges_detail = {}
    for code, info in LEAVE_CATALOG.items():
        used_yr = counters_year.get(code, 0)
        quota   = info.get("days")  # None si variable
        # Inclure si utilise OU si quota fixe (circonstances, specials)
        pend_yr = pending_year.get(code, 0)
        if used_yr > 0 or pend_yr > 0 or (quota is not None):
            conges_detail[code] = {
                "label":    info["label"],
                "category": info["category"],
                "used":     used_yr,
                "pending":  pend_yr,
                "quota":    quota,
            }

    result = {
        "agent":              agent["name"],
        "year":               year,
        "age_this_year":      age_yr,
        "birthday_this_year": bday_this_year,
        "next_bracket":       next_bracket_info,
        "birth_date":         bd_str,
        "career_start":       cs_str,
        "regime":             _regime_lbl,   # '4/5', '1/2' ou '' (temps plein)
        "vacances": {
            "droit":         vac_droit_eff,
            "droit_auto":    vac_auto_prorata,        # indicatif, proratisé BOSA
            "droit_auto_tp": vac_info["days"],        # référence temps plein
            "reliquat":      reliquat,
            "total":         vac_droit_eff + reliquat,
            "utilise":       vac_used,
            "solde":         vac_droit_eff + reliquat - vac_used,
            "epargnable_an": vac_info["annual_save"],
            "manual":        vac_droit_manual is not None,
            "en_attente":    pending_year.get("VAC", 0),
        },
        "conges_detail": conges_detail,
    }
    # Capital maladie : toujours affiché, 0 par défaut jusqu'à saisie manuelle
    effective_capital = sick_cap_manual if sick_cap_manual is not None else 0
    # Capital indicatif proratisé : BOSA confirme la réduction pour prestations
    # réduites mais ne publie pas la formule -> estimation, à confirmer par le
    # service du personnel. Le capital effectif reste la saisie manuelle.
    _cap_auto = prorata_bosa(sick_info["capital"], _frac) if sick_info else None
    result["maladie"] = {
        "capital":        effective_capital,
        "capital_auto":   _cap_auto,          # estimation proratisée (indicatif)
        "utilise":        sick_all_years,
        "solde":          effective_capital - sick_all_years,
        "is_advance":     False,
        "service_months": sick_info["service_months"] if sick_info else None,
        "manual":         sick_cap_manual is not None,
    }
    return jsonify(result)


@app.route("/api/reliquat/<aid>/<int:year>", methods=["GET", "PUT"])
def api_reliquat(aid, year):
    """Reliquat de conges annuels reporte de l'annee precedente."""
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    if request.method == "GET":
        val = data.get("reliquats", {}).get(aid, {}).get(str(year), 0)
        return jsonify({"reliquat": val})
    # PUT
    val = max(0, int(request.json.get("reliquat", 0)))
    if "reliquats" not in data:
        data["reliquats"] = {}
    if aid not in data["reliquats"]:
        data["reliquats"][aid] = {}
    data["reliquats"][aid][str(year)] = val
    save(data)
    return jsonify({"ok": True, "reliquat": val})


@app.route("/api/capitals/<aid>/<int:year>", methods=["GET", "PUT"])
def api_capitals(aid, year):
    """Capitals manuels (vacances droit + maladie) saisies par l'utilisateur."""
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    if request.method == "GET":
        caps = data.get("capitals", {}).get(aid, {}).get(str(year), {})
        return jsonify(caps)
    # PUT — chaque cle est optionnelle; None/vide = supprimer l'override
    body = request.json or {}
    if "capitals" not in data:
        data["capitals"] = {}
    if aid not in data["capitals"]:
        data["capitals"][aid] = {}
    if str(year) not in data["capitals"][aid]:
        data["capitals"][aid][str(year)] = {}
    caps = data["capitals"][aid][str(year)]
    for key in ("maladie", "vacances"):
        if key in body:
            v = body[key]
            if v is None or v == "":
                caps.pop(key, None)
            else:
                caps[key] = max(0, int(v))
    data["capitals"][aid][str(year)] = caps
    save(data)
    return jsonify({"ok": True, "capitals": caps})


# ─────────────────────── FICHE RH (PDF « Fiche de congé ») ────
# Import du PDF RH de la DG EPI. Additif : ne crée jamais d'événement et ne
# modifie ni capitals ni reliquats — sauf via /apply, action explicite.
import fiche_rh as _frh

_FICHE_MAX_BYTES = 5 * 1024 * 1024

def _app_dates_by_code(aid, data, y0, y1):
    """{code: set(iso)} des jours ACCEPTÉS de l'agent (événements + repos 36/38
    du planning) entre y0 et y1 inclus — pour le rapprochement."""
    out = {}
    for e in data["events"]:
        if e["agent_id"] != aid or e.get("status", "accepte") == "demande":
            continue
        d, ee = date.fromisoformat(e["date_start"]), date.fromisoformat(e["date_end"])
        while d <= ee:
            if y0 <= d <= y1:
                out.setdefault(e["code"], set()).add(d.isoformat())
            d += timedelta(1)
    d = y0
    while d <= y1:
        base = get_day_info(d, aid, data)["base"]
        if base in ("36", "38"):
            out.setdefault("__" + base, set()).add(d.isoformat())
        d += timedelta(1)
    return out

_RUBRIQUES_APP_CODES = {c for info in _frh.RUBRIQUES_INFO.values()
                         for c in (info.get("app_codes") or [])}

def _autres_depuis(aid, data, y1, today):
    """Tout code de congé/absence saisi dans l'app depuis la fin de période de
    la fiche (y1) qui n'a PAS de rubrique RH correspondante (ex. Grève, ou tout
    nouveau code futur) — pour ne rien perdre dans le récap Fiche RH, même ce
    que le PDF officiel ne couvre pas et ne couvrira jamais."""
    by_code = _app_dates_by_code(aid, data, y1 + timedelta(1), today)
    out = {}
    for code, dates in by_code.items():
        if code.startswith("__") or code in _RUBRIQUES_APP_CODES:
            continue
        depuis = sorted(dates)
        if not depuis:
            continue
        out[code] = {
            "label": LEAVE_CATALOG.get(code, {}).get("label", code),
            "jours_depuis": len(depuis),
            "dates_depuis": depuis,
        }
    return out

def _fiche_payload(aid, year, data):
    entry = data.get("fiches_rh", {}).get(aid, {}).get(str(year))
    if not entry:
        return None
    f = entry["fiche"]
    p0, p1 = f.get("periode") or [None, None]
    y0 = date.fromisoformat(p0) if p0 else date(year, 1, 1)
    y1 = date.fromisoformat(p1) if p1 else date(year, 12, 31)
    rapp = _frh.reconcile(f, _app_dates_by_code(aid, data, y0, y1))
    today = date.today()
    reelle, autres = {}, {}
    if today > y1:   # fiche imprimée dans le passé : y a-t-il du nouveau dans l'app depuis ?
        reelle = _frh.situation_reelle(f, _app_dates_by_code(aid, data, y1 + timedelta(1), today))
        autres = _autres_depuis(aid, data, y1, today)
    return {"fiche": f, "importee_le": entry.get("importee_le"),
            "historique": entry.get("historique", []),
            "rapprochement": rapp, "situation_reelle": reelle,
            "autres_depuis": autres,
            "analyse": entry.get("analyse"),
            "rubriques_info": _frh.RUBRIQUES_INFO}

@app.route("/api/fiche_rh/<aid>")
def api_fiche_rh_years(aid):
    """Années pour lesquelles une fiche RH est importée."""
    data = load()
    yrs = sorted(data.get("fiches_rh", {}).get(aid, {}).keys(), reverse=True)
    return jsonify({"years": yrs, "matricule": data["agents"].get(aid, {}).get("matricule")})

@app.route("/api/fiche_rh/<aid>/<int:year>")
def api_fiche_rh_get(aid, year):
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    p = _fiche_payload(aid, year, data)
    if p is None:
        return jsonify({"error": "Aucune fiche RH importée pour cette année"}), 404
    return jsonify(p)

@app.route("/api/fiche_rh/<aid>/import", methods=["POST"])
def api_fiche_rh_import(aid):
    """Importe le PDF (champ 'pdf'). Ne conserve QUE la fiche dont le matricule
    est celui de l'agent connecté ; les autres agents du PDF sont ignorés."""
    data = load()
    ag = data["agents"].get(aid)
    if not ag:
        return jsonify({"error": "Agent inconnu"}), 404
    mat = ag.get("matricule")
    if not mat:
        return jsonify({"error": "Renseignez d'abord votre matricule (Mon compte)"}), 400
    up = request.files.get("pdf")
    if not up:
        return jsonify({"error": "Aucun fichier PDF reçu"}), 400
    raw = up.read(_FICHE_MAX_BYTES + 1)
    if len(raw) > _FICHE_MAX_BYTES:
        return jsonify({"error": "PDF trop volumineux (max 5 Mo)"}), 400
    try:
        parsed = _frh.parse_pdf(raw)
    except Exception as ex:   # PDF illisible, pdfplumber absent…
        return jsonify({"error": f"PDF illisible : {ex}"}), 400
    fiche = parsed["agents"].get(mat)
    if not fiche:
        return jsonify({"error": f"Aucune fiche pour le matricule {mat} dans ce PDF "
                                 f"({len(parsed['agents'])} agent(s) trouvé(s))"}), 400
    year = _frh.fiche_year(fiche)
    # Rapprochement + analyse sur la période PROPRE à cette fiche (cumulative
    # depuis le 1er janvier) : couvre donc aussi tout ce qui a été saisi dans
    # l'app entre le précédent import et celui-ci — c'est la vérification
    # demandée à chaque nouvel import, pas seulement une comparaison locale.
    p0, p1 = fiche.get("periode") or [None, None]
    y0 = date.fromisoformat(p0) if p0 else date(year, 1, 1)
    y1 = date.fromisoformat(p1) if p1 else date(year, 12, 31)
    rapp = _frh.reconcile(fiche, _app_dates_by_code(aid, data, y0, y1))
    analyse = _frh.resume_analyse(fiche, rapp)
    store = data.setdefault("fiches_rh", {}).setdefault(aid, {})
    prev = store.get(str(year))
    hist = list(prev.get("historique", [])) if prev else []
    if prev:   # même agent + même année : la nouvelle remplace, trace conservée
        hist.append({"importee_le": prev.get("importee_le"),
                     "imprimee_le": prev["fiche"].get("imprimee_le"),
                     "periode": prev["fiche"].get("periode"),
                     "analyse": prev.get("analyse")})
    store[str(year)] = {"fiche": fiche, "importee_le": date.today().isoformat(),
                        "historique": hist[-12:], "analyse": analyse}
    save(data)
    return jsonify({"ok": True, "year": year, "periode": fiche.get("periode"),
                    "imprimee_le": fiche.get("imprimee_le"),
                    "nb_rubriques": len(fiche["rubriques"]),
                    "inconnues": [u["titre"] for u in fiche.get("inconnues", [])],
                    "remplace": bool(prev), "analyse": analyse})

@app.route("/api/fiche_rh/<aid>/<int:year>", methods=["DELETE"])
def api_fiche_rh_delete(aid, year):
    data = load()
    removed = data.get("fiches_rh", {}).get(aid, {}).pop(str(year), None)
    if removed is not None:
        save(data)
    return jsonify({"ok": True, "removed": removed is not None})

@app.route("/api/fiche_rh/<aid>/<int:year>/apply", methods=["POST"])
def api_fiche_rh_apply(aid, year):
    """Action EXPLICITE : recopie le droit vacances RH dans le quota manuel
    (capitals.vacances) et le report+réserve dans le reliquat de l'année.
    C'est la seule écriture de la fiche RH vers les données existantes."""
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    entry = data.get("fiches_rh", {}).get(aid, {}).get(str(year))
    if not entry:
        return jsonify({"error": "Aucune fiche RH pour cette année"}), 404
    conge = entry["fiche"]["rubriques"].get("CONGE") or {}
    if "droit" not in conge:
        return jsonify({"error": "Rubrique CONGE absente de la fiche"}), 400
    droit = int(round(conge["droit"]))
    reliquat = max(0, int(round(conge.get("report", 0) + conge.get("reserve", 0))))
    caps = data.setdefault("capitals", {}).setdefault(aid, {}).setdefault(str(year), {})
    before = {"vacances": caps.get("vacances"),
              "reliquat": data.get("reliquats", {}).get(aid, {}).get(str(year), 0)}
    caps["vacances"] = droit
    data.setdefault("reliquats", {}).setdefault(aid, {})[str(year)] = reliquat
    save(data)
    return jsonify({"ok": True, "avant": before,
                    "apres": {"vacances": droit, "reliquat": reliquat}})


# ─────────────────────── ÉCHANGES DE SERVICE ─────────────────
# Deux natures d'échange :
#  - « collegue »   : entre agents (donné / reçu), solde par collègue ;
#  - « hierarchie » : entre l'agent et le PLANNING. Si le planning demande de
#    travailler un jour où l'agent n'est pas censé travailler (repos R/36h/38h,
#    jour 4/5, congé), ce jour est « à rendre » : il reste en attente, avec son
#    ancienneté, jusqu'à ce que le planning ait rendu un jour (date_remboursement).
def _echange_prevu(aid, d, data):
    """Ce qui était PRÉVU ce jour-là (grille, service fixe, 4/5, congés), sans
    tenir compte d'une surcharge manuelle du poste faite après coup."""
    d2 = dict(data)
    d2["shift_overrides"] = {}
    info = get_day_info(d, aid, d2)
    code = info["code"]
    hors_service = code not in (None, "FERIE", "PONT")        # 4/5, repos décalé, congé…
    repos = hors_service or not is_worked_shift(info["base"])
    jour = code if hors_service else info["base"]
    label = info["label"] if hors_service else SHIFT_LABELS.get(info["base"], info["base"])
    return {"jour_prevu": jour, "prevu_repos": bool(repos), "label": label}

def _ex_a_rendre(ex):
    """Un échange hiérarchie compte comme « jour à rendre » sauf mention contraire
    (anciens échanges, sans le champ : comportement historique = à rendre)."""
    return ex.get("type") == "hierarchie" and ex.get("a_rendre", True) is not False

def _ex_attente(ex):
    """Jours écoulés depuis le service presté, tant que rien n'a été rendu."""
    if ex.get("status") != "pending":
        return None
    try:
        return max(0, (date.today() - date.fromisoformat(ex.get("date_service") or "")).days)
    except ValueError:
        return None

def _exchange_marks(data, aid):
    """{date ISO: [repères]} pour le calendrier : jour presté / jour rendu."""
    marks = {}
    for e in data.get("exchanges", []):
        if e.get("agent_id") != aid:
            continue
        base = {"id": e.get("id"), "type": e.get("type"), "a_rendre": _ex_a_rendre(e),
                "status": e.get("status"), "colleague": e.get("colleague", ""),
                "direction": e.get("direction", ""), "note": e.get("note", ""),
                "date_service": e.get("date_service"),
                "date_remboursement": e.get("date_remboursement")}
        if e.get("date_service"):
            marks.setdefault(e["date_service"], []).append(dict(base, role="service"))
        if e.get("date_remboursement"):
            marks.setdefault(e["date_remboursement"], []).append(dict(base, role="rendu"))
    return marks

@app.route("/api/exchanges/<aid>")
def api_exchanges_list(aid):
    data = load()
    exs  = sorted(
        [dict(e) for e in data.get("exchanges", []) if e["agent_id"] == aid],
        key=lambda x: x.get("date_service",""), reverse=True
    )
    for e in exs:
        e["a_rendre"] = _ex_a_rendre(e)
        e["attente_jours"] = _ex_attente(e) if e["a_rendre"] else None
    return jsonify(exs)

@app.route("/api/exchanges/<aid>/preview/<date_str>")
def api_exchanges_preview(aid, date_str):
    """Ce qui était prévu ce jour-là : sert à savoir si le jour est « à rendre »."""
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    try:
        d = date.fromisoformat(date_str)
    except ValueError:
        return jsonify({"error": "Date invalide"}), 400
    return jsonify(_echange_prevu(aid, d, data))

@app.route("/api/exchanges/<aid>/balance")
def api_exchanges_balance(aid):
    data = load()
    exs  = [e for e in data.get("exchanges", []) if e["agent_id"] == aid and e["status"] == "pending"]
    hier = [e for e in exs if _ex_a_rendre(e)]
    ages = [a for a in (_ex_attente(e) for e in hier) if a is not None]
    cols: dict = {}
    for e in exs:
        if e["type"] != "collegue":
            continue
        c = (e.get("colleague") or "?").strip() or "?"
        if c not in cols:
            cols[c] = {"donne": 0, "recu": 0}
        if e.get("direction") == "donne":
            cols[c]["donne"] += 1
        else:
            cols[c]["recu"] += 1
    return jsonify({
        "hierarchie_pending": len(hier),
        "a_rendre": len(hier),
        "plus_ancien_jours": max(ages) if ages else 0,
        "collegues": {
            c: {"donne": v["donne"], "recu": v["recu"], "balance": v["donne"] - v["recu"]}
            for c, v in cols.items()
        },
    })

@app.route("/api/exchanges", methods=["POST"])
def api_exchanges_create():
    data = load()
    body = request.json or {}
    aid  = body.get("agent_id")
    if not aid or aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 400
    typ  = body.get("type", "collegue")
    if typ not in ("collegue", "hierarchie"):
        return jsonify({"error": "Type d'échange invalide"}), 400
    ds   = body.get("date_service", "")
    dr   = body.get("date_remboursement") or None
    for champ in (ds, dr):
        if champ:
            try:
                date.fromisoformat(champ)
            except ValueError:
                return jsonify({"error": "Date invalide"}), 400
    ex   = {
        "id":                  str(_uuid.uuid4())[:8],
        "agent_id":            aid,
        "type":                typ,
        "direction":           body.get("direction", "donne"),
        "date_service":        ds,
        "poste_service":       body.get("poste_service", ""),
        "colleague":           body.get("colleague", ""),
        "date_remboursement":  dr,
        "poste_remboursement": body.get("poste_remboursement") or None,
        "note":                body.get("note", ""),
        "created":             date.today().isoformat(),
    }
    if typ == "hierarchie":
        prevu = {"jour_prevu": None, "prevu_repos": True}
        if ds:
            prevu = _echange_prevu(aid, date.fromisoformat(ds), data)
        # Le planning a demandé de travailler un jour non prévu => jour à rendre.
        # L'agent peut corriger (case à cocher) : « a_rendre » explicite prioritaire.
        a_rendre = body.get("a_rendre")
        a_rendre = bool(prevu["prevu_repos"]) if a_rendre is None else bool(a_rendre)
        ex["jour_prevu"] = prevu["jour_prevu"]
        ex["a_rendre"]   = a_rendre
        ex["status"]     = "done" if (dr or not a_rendre) else "pending"
    else:
        ex["status"]     = "done" if dr else "pending"
    data.setdefault("exchanges", []).append(ex)
    save(data)
    return jsonify({"ok": True, "id": ex["id"], "a_rendre": ex.get("a_rendre"),
                    "jour_prevu": ex.get("jour_prevu")})

@app.route("/api/exchanges/<eid>", methods=["PATCH"])
def api_exchanges_update(eid):
    data = load()
    for ex in data.get("exchanges", []):
        if ex["id"] == eid:
            if ex.get("agent_id") != current_aid():
                return jsonify({"error": "Accès interdit"}), 403
            body = request.json or {}
            for f in ("date_service", "date_remboursement"):
                if body.get(f):
                    try:
                        date.fromisoformat(body[f])
                    except ValueError:
                        return jsonify({"error": "Date invalide"}), 400
            for f in ("date_service", "poste_service", "colleague", "note", "direction"):
                if f in body:
                    ex[f] = body[f]
            for f in ("date_remboursement", "poste_remboursement"):
                if f in body:
                    ex[f] = body[f] or None
            if "a_rendre" in body and ex.get("type") == "hierarchie":
                ex["a_rendre"] = bool(body["a_rendre"])
            ex["status"] = "done" if (ex.get("date_remboursement")
                                      or (ex.get("type") == "hierarchie" and not _ex_a_rendre(ex))) else "pending"
            save(data)
            return jsonify({"ok": True, "exchange": ex})
    return jsonify({"error": "Exchange not found"}), 404

@app.route("/api/exchanges/<eid>", methods=["DELETE"])
def api_exchanges_delete(eid):
    data   = load()
    before = len(data.get("exchanges", []))
    data["exchanges"] = [e for e in data.get("exchanges", [])
                         if not (e["id"] == eid and e.get("agent_id") == current_aid())]
    save(data)
    return jsonify({"removed": before - len(data["exchanges"])})

# ─────────────────────── REPRISES D'HEURES ───────────────────
# Journal des heures reprises (récupérées) par l'agent, avec totaux.
# Données additives : clé « reprises_heures » (liste), jamais mêlée aux autres.
def _totaux_reprises(items):
    par_annee = {}
    for r in items:
        a = (r.get("date") or "")[:4]
        par_annee[a] = par_annee.get(a, 0) + int(r.get("minutes") or 0)
    return {"total_minutes": sum(par_annee.values()), "par_annee": par_annee}

@app.route("/api/reprises/<aid>", methods=["GET", "POST"])
def api_reprises(aid):
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    if request.method == "POST":
        body = request.json or {}
        try:
            d = date.fromisoformat(body.get("date") or "")
        except ValueError:
            return jsonify({"error": "Date invalide"}), 400
        try:
            minutes = int(body.get("heures") or 0) * 60 + int(body.get("minutes") or 0)
        except (TypeError, ValueError):
            return jsonify({"error": "Durée invalide"}), 400
        if not (1 <= minutes <= 24 * 60):
            return jsonify({"error": "Durée invalide (1 minute à 24 h)"}), 400
        rep = {"id": str(_uuid.uuid4())[:8], "agent_id": aid, "date": d.isoformat(),
               "minutes": minutes, "note": str(body.get("note") or "").strip()[:200],
               "created": date.today().isoformat()}
        data.setdefault("reprises_heures", []).append(rep)
        save(data)
    items = sorted([r for r in data.get("reprises_heures", []) if r.get("agent_id") == aid],
                   key=lambda r: (r.get("date", ""), r.get("created", "")), reverse=True)
    return jsonify(dict(_totaux_reprises(items), items=items))

@app.route("/api/reprises/<aid>/<rid>", methods=["DELETE"])
def api_reprises_delete(aid, rid):
    data = load()
    avant = len(data.get("reprises_heures", []))
    data["reprises_heures"] = [r for r in data.get("reprises_heures", [])
                               if not (r.get("id") == rid and r.get("agent_id") == aid)]
    save(data)
    return jsonify({"removed": avant - len(data["reprises_heures"])})

# ── SYNC GOOGLE AGENDA (sens unique : programme -> calendrier dédié) ─────────
GOOGLE_CLIENT_ID     = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI  = os.environ.get("GOOGLE_REDIRECT_URI",
                                      "https://tseli.pythonanywhere.com/oauth/google/callback")
GOOGLE_SCOPE = "https://www.googleapis.com/auth/calendar"

@app.route("/api/google/status")
def google_status():
    g = load()["agents"].get(current_aid(), {}).get("google", {})
    return jsonify({
        "configured": bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET),
        "connected":  bool(g.get("refresh_token")),
    })

@app.route("/oauth/google/start")
def google_oauth_start():
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        return "Google Agenda non configuré (variables d'environnement manquantes)", 500
    state = secrets.token_urlsafe(16)
    session["oauth_state"] = state
    params = {
        "client_id":     GOOGLE_CLIENT_ID,
        "redirect_uri":  GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope":         GOOGLE_SCOPE,
        "access_type":   "offline",     # -> refresh_token
        "prompt":        "consent",     # force le refresh_token à chaque fois
        "state":         state,
        "include_granted_scopes": "true",
    }
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params))

@app.route("/oauth/google/callback")
def google_oauth_callback():
    aid = current_aid()
    if not aid:
        return "Session expirée — reconnectez-vous à l'app puis réessayez.", 401
    if request.args.get("state") != session.get("oauth_state"):
        return "État OAuth invalide (sécurité CSRF) — relancez la connexion.", 400
    if request.args.get("error"):
        return f"Autorisation Google refusée : {request.args.get('error')}", 400
    code = request.args.get("code")
    if not code:
        return "Code d'autorisation manquant.", 400
    body = urllib.parse.urlencode({
        "code":          code,
        "client_id":     GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri":  GOOGLE_REDIRECT_URI,
        "grant_type":    "authorization_code",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            tok = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return "Échec de l'échange de token : " + e.read().decode()[:400], 400
    d = load()
    g = d["agents"][aid].setdefault("google", {})
    if tok.get("refresh_token"):
        g["refresh_token"] = tok["refresh_token"]
    g["access_token"] = tok.get("access_token")
    g["expiry"]       = int(time.time()) + int(tok.get("expires_in", 0))
    save(d)
    return redirect("/?gconnected=1")

# ── PHASE 2/3 : écriture des postes dans un calendrier Google dédié ─────────
# Sens unique programme -> Google. Calendrier séparé "Horaire Prison" créé sur
# le compte de l'agent ; l'agenda personnel de l'utilisateur n'est jamais touché.
GOOGLE_COLOR_ID = {  # -> Google Calendar colorId (mêmes couleurs que l'app)
    # ATTENTION : colorId Google Calendar 2 = "Sage" (vert clair), PAS bleu.
    # Le bleu le plus proche disponible est 1 = "Lavender".
    "red": "11", "orange": "6", "indigo": "9", "purple": "3",
    "teal": "7", "green": "10", "blue": "1",
}
GOOGLE_SHIFT_TITLES = {
    "M": "🌅 MATIN", "S": "🌆 SOIR", "N": "🌙 NUIT",
    "12H": "🕛 JOUR 12H", "08H": "🕗 JOUR 08H",
}
GOOGLE_SYNC_PAST_DAYS   = 92    # ~3 mois passés
GOOGLE_SYNC_FUTURE_DAYS = 365   # ~12 mois futurs (écriture par lots -> pas de timeout)

def _google_ensure_token(aid, data):
    """Rafraîchit l'access_token via le refresh_token si expiré (ou absent)."""
    g = data["agents"][aid].get("google", {})
    if not g.get("refresh_token"):
        return None
    if g.get("access_token") and int(g.get("expiry", 0)) > int(time.time()) + 60:
        return g["access_token"]
    body = urllib.parse.urlencode({
        "client_id":     GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "refresh_token": g["refresh_token"],
        "grant_type":    "refresh_token",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            tok = json.loads(r.read().decode())
    except urllib.error.HTTPError:
        return None
    g["access_token"] = tok.get("access_token")
    g["expiry"]       = int(time.time()) + int(tok.get("expires_in", 0))
    data["agents"][aid]["google"] = g
    save(data)
    return g["access_token"]

def _google_api(aid, data, method, path, body=None, params=None):
    """Appel authentifié à l'API Google Calendar v3. Réessaie brièvement en cas
    de limite de débit (429/403 rateLimitExceeded)."""
    token = _google_ensure_token(aid, data)
    if not token:
        raise RuntimeError("Google Agenda non connecté — cliquez sur 'Connecter mon Google Agenda'.")
    url = "https://www.googleapis.com/calendar/v3" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    payload = json.dumps(body).encode() if body is not None else None
    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=payload, method=method,
                                     headers={"Authorization": f"Bearer {token}",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (403, 429) and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"Erreur API Google ({e.code}) : {e.read().decode()[:300]}")
    raise RuntimeError(f"Erreur API Google ({last_err.code}) après réessais.")

def _google_batch(aid, data, requests):
    """Exécute des requêtes Calendar par lots de 50 via l'endpoint batch Google
    (multipart/mixed). Divise ~700 appels séquentiels en ~15 → indispensable avec
    la fenêtre 3→12 mois pour ne pas dépasser le timeout requête PythonAnywhere.
    `requests` = [{'method','path','body'(optionnel)}]. Renvoie le nb de 2xx."""
    token = _google_ensure_token(aid, data)
    if not token:
        raise RuntimeError("Google Agenda non connecté — cliquez sur 'Connecter mon Google Agenda'.")
    ok = 0
    for i in range(0, len(requests), 50):
        chunk    = requests[i:i + 50]
        boundary = f"batch_horaire_{i}"
        parts    = []
        for j, rq in enumerate(chunk):
            sub = f"{rq['method']} {rq['path']} HTTP/1.1\r\n"
            if rq.get("body") is not None:
                sub += "Content-Type: application/json\r\n\r\n" + json.dumps(rq["body"])
            else:
                sub += "\r\n"
            parts.append(f"--{boundary}\r\n"
                         f"Content-Type: application/http\r\n"
                         f"Content-ID: <item{j}>\r\n\r\n{sub}\r\n")
        payload = ("".join(parts) + f"--{boundary}--\r\n").encode()
        for attempt in range(4):
            req = urllib.request.Request(
                "https://www.googleapis.com/batch/calendar/v3",
                data=payload, method="POST",
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": f"multipart/mixed; boundary={boundary}"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    resp = r.read().decode(errors="replace")
                for m in ("HTTP/1.1 200", "HTTP/1.1 201", "HTTP/1.1 204"):
                    ok += resp.count(m)
                break
            except urllib.error.HTTPError as e:
                if e.code in (403, 429, 500, 503) and attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"Erreur batch Google ({e.code}) : {e.read().decode()[:300]}")
    return ok

def _google_ensure_calendar(aid, data):
    """Crée le calendrier dédié 'Horaire Prison' et enregistre son id."""
    created = _google_api(aid, data, "POST", "/calendars",
                          body={"summary": "Horaire Prison", "timeZone": "Europe/Brussels"})
    cal_id = created["id"]
    g = data["agents"][aid].setdefault("google", {})
    g["calendar_id"] = cal_id
    save(data)
    return cal_id

def _google_list_events(aid, data, cal_id_quoted):
    items, page_token = [], None
    while True:
        params = {"maxResults": 250}
        if page_token:
            params["pageToken"] = page_token
        page = _google_api(aid, data, "GET", f"/calendars/{cal_id_quoted}/events", params=params)
        items += page.get("items", [])
        page_token = page.get("nextPageToken")
        if not page_token:
            break
    return items

def _google_sync_events(aid):
    """Vide le calendrier dédié puis le réécrit avec les postes de l'agent
    (sur la fenêtre GOOGLE_SYNC_PAST_DAYS/GOOGLE_SYNC_FUTURE_DAYS)."""
    data = load()
    if aid not in data["agents"]:
        raise RuntimeError("Agent inconnu.")

    cal_id = data["agents"][aid].get("google", {}).get("calendar_id")
    existing = []
    if cal_id:
        try:
            existing = _google_list_events(aid, data, urllib.parse.quote(cal_id))
        except RuntimeError:
            cal_id = None   # calendrier supprimé côté Google -> on en recrée un
    if not cal_id:
        cal_id = _google_ensure_calendar(aid, data)

    q = urllib.parse.quote(cal_id)
    # Suppression par lots (batch) — évite ~N appels séquentiels
    del_reqs = [{"method": "DELETE", "path": f"/calendar/v3/calendars/{q}/events/{ev['id']}"}
                for ev in existing if ev.get("id")]
    deleted = _google_batch(aid, data, del_reqs) if del_reqs else 0

    start = date.today() - timedelta(days=GOOGLE_SYNC_PAST_DAYS)
    end   = date.today() + timedelta(days=GOOGLE_SYNC_FUTURE_DAYS)
    cur = start
    post_reqs = []
    while cur < end:
        info = get_day_info(cur, aid, data)
        eff, code, label = info["effective"], info["code"], info["label"]

        if code and code not in ("REPOS-38", "REPOS-R"):
            title = f"❔ {label} (demandé)" if info.get("event_status") == "demande" else f"🗓 {label}"
        elif code in ("REPOS-38", "REPOS-R"):
            title = f"🛌 {label}"          # ex: "Repos 38h (décalé ↓)"
        elif is_worked_shift(eff):
            title = GOOGLE_SHIFT_TITLES.get(eff, f"🕐 DÉCALÉ {eff}")
        else:
            title = "🛌 " + SHIFT_LABELS.get(eff, "Repos")   # R, 38, 36

        color_id = GOOGLE_COLOR_ID.get(info["color"], "8")
        hours = None if code else shift_hours_of(eff)
        if hours:
            # Poste travaillé : horaires intégrés au titre (l'info reste visible)
            title = f"{title} · {hours}"
        # TOUS les jours en JOURNÉE ENTIÈRE : la case du mois est remplie d'une
        # bande à la couleur du poste (présentation demandée), tout reste lisible.
        # transparency=transparent -> purement visuel, ne bloque pas la dispo.
        body = {
            "summary": title,
            "colorId": color_id,
            "transparency": "transparent",
            "start": {"date": cur.isoformat()},
            "end":   {"date": (cur + timedelta(1)).isoformat()},
        }
        post_reqs.append({"method": "POST", "path": f"/calendar/v3/calendars/{q}/events", "body": body})
        cur += timedelta(1)

    # Insertion par lots (batch)
    created = _google_batch(aid, data, post_reqs) if post_reqs else 0
    return {"deleted": deleted, "created": created}

@app.route("/api/google/sync", methods=["POST"])
def api_google_sync():
    aid = current_aid()
    if not aid:
        return jsonify({"error": "Non connecté"}), 401
    try:
        result = _google_sync_events(aid)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, **result})

@app.route("/api/ical_url")
def api_ical_url():
    """Renvoie le lien iCal privé (avec jeton) de l'agent connecté."""
    aid  = current_aid()
    data = load()
    ag   = data["agents"].get(aid)
    if not ag:
        return jsonify({"error": "Non connecté"}), 401
    if not ag.get("ical_token"):
        ag["ical_token"] = secrets.token_urlsafe(16)
        save(data)
    url = request.host_url.rstrip("/") + f"/ical/{aid}.ics?token={ag['ical_token']}"
    return jsonify({"url": url})

@app.route("/ical/<aid>.ics")
def export_ical(aid):
    """Flux iCal abonnable par Google Agenda / Apple Calendrier."""
    data = load()
    try:
        medex_superposer(data, aid)      # calendrier commun (liaison MEDEX)
    except Exception:
        pass
    if aid not in data["agents"]:
        return "Agent inconnu", 404
    agent = data["agents"][aid]
    name  = agent.get("name", aid)

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//HoraireManager Prison de Namur//FR",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:Horaire {name} – SPF Justice",
        "X-WR-TIMEZONE:Europe/Brussels",
        "X-WR-CALDESC:Horaire rotatif Prison de Namur",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
    ]

    SHIFT_LABELS = {
        "M":  ("🌅 MATIN",  "06:00", "14:00", "OPAQUE"),
        "S":  ("🌆 SOIR",   "14:00", "22:00", "OPAQUE"),
        "N":  ("🌙 NUIT",   "22:00", "06:30", "OPAQUE"),
        "12H":("🕛 JOUR 12H","07:00","19:00", "OPAQUE"),
        "08H":("🕗 JOUR 08H","08:00","16:00", "OPAQUE"),
        "R":  ("🛌 REPOS",  None,    None,    "TRANSPARENT"),
        "38": ("📋 38h",    None,    None,    "TRANSPARENT"),
        "36": ("📋 36h",    None,    None,    "TRANSPARENT"),
    }

    # Générer 18 mois : 3 mois passés + 15 mois futurs
    today = date.today()
    start = date(today.year, today.month, 1) - timedelta(days=92)
    end   = date(today.year + 1, today.month, 1) + timedelta(days=31*3)
    cur   = start

    import hashlib
    while cur < end:
        info = get_day_info(cur, aid, data)
        eff  = info["effective"]
        code = info["code"]
        label = info["label"] or ""

        # Titre de l'événement
        if code and code not in ("REPOS-38", "REPOS-R"):
            if info.get("event_status") == "demande":
                title = f"❔ {label} (demandé)"
            else:
                title = f"🗓 {label}"
            transp = "TRANSPARENT"
            color  = "7"   # cyan = congé/férié
        elif eff in SHIFT_LABELS:
            s = SHIFT_LABELS[eff]
            title = s[0]
            transp = s[3]
            color  = "11" if eff == "M" else ("6" if eff == "S" else "8")
        elif is_worked_shift(eff):
            # Horaire décalé (07H30, 09H…) : shift de 8h
            title  = f"🕐 DÉCALÉ {eff}"
            transp = "OPAQUE"
            color  = "8"
        else:
            cur += timedelta(1)
            continue

        uid = hashlib.md5(f"{aid}-{cur.isoformat()}".encode()).hexdigest()
        dt  = cur.strftime("%Y%m%d")
        now = date.today().strftime("%Y%m%dT%H%M%SZ")

        hours = None if code else shift_hours_of(eff)
        if hours:
            h1, h2 = [x.strip() for x in hours.split("–")]
            # Fin <= début (ex: NUIT 22:00 – 06:00) -> l'événement se termine le lendemain
            end_dt = (cur + timedelta(1)).strftime("%Y%m%d") if h2 <= h1 else dt
            lines += [
                "BEGIN:VEVENT",
                f"UID:{uid}@horaire-namur",
                f"DTSTAMP:{now}",
                f"DTSTART;TZID=Europe/Brussels:{dt}T{h1.replace(':','')}00",
                f"DTEND;TZID=Europe/Brussels:{end_dt}T{h2.replace(':','')}00",
                f"SUMMARY:{title}",
                f"COLOR:{color}",
                f"TRANSP:{transp}",
                "END:VEVENT",
            ]
        else:
            # Journée entière
            next_dt = (cur + timedelta(1)).strftime("%Y%m%d")
            lines += [
                "BEGIN:VEVENT",
                f"UID:{uid}@horaire-namur",
                f"DTSTAMP:{now}",
                f"DTSTART;VALUE=DATE:{dt}",
                f"DTEND;VALUE=DATE:{next_dt}",
                f"SUMMARY:{title}",
                f"TRANSP:{transp}",
                "END:VEVENT",
            ]
        cur += timedelta(1)

    lines.append("END:VCALENDAR")
    ical_text = "\r\n".join(lines) + "\r\n"
    return Response(ical_text, mimetype="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{aid}_horaire.ics"'})


@app.route("/api/leaves_catalog")
def api_catalog():
    return jsonify({k: {"label": v["label"], "category": v["category"],
                        "days": v.get("days"), "annual_days": v.get("annual_days"),
                        "note": v.get("note",""), "base_ref": v.get("base_ref","")}
                    for k,v in LEAVE_CATALOG.items()})

@app.route("/api/day/<aid>/<date_str>")
def api_day(aid, date_str):
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    d = date.fromisoformat(date_str)
    remarks = data.get("remarks", {}).get(aid, {})
    info = get_day_info(d, aid, data)
    info["remark"] = remarks.get(date_str, "")
    info["echanges"] = _exchange_marks(data, aid).get(date_str, [])
    agent = data["agents"][aid]
    offset = agent["team_offset"]
    delta = (d - ANCHOR).days
    cycle_pos = (delta - offset) % CYCLE_LEN
    mon = d - timedelta(days=d.weekday())
    week = [get_day_info(mon + timedelta(i), aid, data) for i in range(7)]
    for wd in week:
        wd["remark"] = remarks.get(wd["date"], "")
    shift_hours = shift_hours_of(info["base"]) or "Hors service"
    shift_overridden = date_str in data.get("shift_overrides", {}).get(aid, {})
    return jsonify({**info,
        "week": week,
        "cycle_pos": cycle_pos + 1,
        "cycle_len": CYCLE_LEN,
        "shift_hours": shift_hours,
        "shift_overridden": shift_overridden,
        "prev_date": (d - timedelta(1)).isoformat(),
        "next_date": (d + timedelta(1)).isoformat(),
    })

@app.route("/api/stats/<aid>/<int:year>")
def api_stats(aid, year):
    data = load()
    if aid not in data["agents"]:
        return jsonify({"error": "Agent inconnu"}), 404
    agent  = data["agents"][aid]
    offset = agent["team_offset"]
    hols   = {h[0]: h[2] for h in get_public_holidays(year)}
    months_data = []
    for m in range(1, 13):
        cm = cm_s = ca = cr = cf = cl = 0
        for d in range(1, monthrange(year, m)[1]+1):
            info = get_day_info(date(year, m, d), aid, data)
            b = info["base"]
            if info["code"] in ("FERIE","PONT"): cf += 1
            elif info["code"]:                   cl += 1
            elif b == "M":                        cm += 1
            elif b == "S":                        cm_s += 1
            elif is_worked_shift(b):              ca += 1   # Nuit, 12H, 08H, décalés
            else:                                 cr += 1
        months_data.append({"month": MONTH_NAMES_FR[m-1][:3],
                             "M": cm, "S": cm_s, "A": ca, "R": cr, "F": cf, "C": cl})
    return jsonify(months_data)

# ─────────────────────── HTML TEMPLATE ───────────────────────
HTML = r"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>HoraireManager — Prison de Namur</title>
<link rel="manifest" href="/manifest.json">
<meta name="theme-color" content="#1e293b">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Horaire">
<link rel="apple-touch-icon" href="/icon.svg">
<style>
:root{
  --red:#ef4444; --orange:#f97316; --green:#22c55e;
  --green-dark:#16a34a; --red-dark:#dc2626; --orange-dark:#ea580c;
  --bg:#0f172a; --sidebar:#1e293b; --card:#1e293b; --card2:#263348;
  --border:#334155; --text:#f1f5f9; --muted:#94a3b8; --accent:#3b82f6;
}
*{box-sizing:border-box;margin:0;padding:0}
html{overflow-x:hidden;max-width:100vw}
body{font-family:'Segoe UI',system-ui,sans-serif;background:var(--bg);color:var(--text);min-height:100vh;display:flex;overflow-x:hidden;max-width:100vw}

/* ── SIDEBAR ── */
#sidebar{width:260px;background:var(--sidebar);display:flex;flex-direction:column;border-right:1px solid var(--border);flex-shrink:0}
#sidebar .logo{padding:24px 20px;border-bottom:1px solid var(--border)}
#sidebar .logo h1{font-size:16px;font-weight:700;color:var(--text);letter-spacing:.5px}
#sidebar .logo p{font-size:11px;color:var(--muted);margin-top:3px}
.nav-section{padding:16px 12px 8px;font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:1px}
.nav-btn{display:flex;align-items:center;gap:10px;padding:10px 16px;border-radius:8px;cursor:pointer;font-size:13px;color:var(--muted);transition:.15s;border:none;background:none;width:100%;text-align:left}
.nav-btn:hover,.nav-btn.active{background:var(--card2);color:var(--text)}
.nav-btn svg{width:16px;height:16px;opacity:.7}

/* team buttons */
.team-btn{flex:0 0 calc(25% - 5px);padding:7px 4px;border-radius:8px;border:1px solid var(--border);background:var(--card2);color:var(--muted);font-size:12px;font-weight:700;cursor:pointer;text-align:center;transition:.15s}
.team-btn:hover{border-color:var(--accent);color:var(--text)}
.team-btn.active{background:var(--accent);border-color:var(--accent);color:#fff}

/* agent select */
.agent-section{padding:16px;border-top:1px solid var(--border);margin-top:auto}
.agent-section label{font-size:11px;color:var(--muted);display:block;margin-bottom:6px}
select,input{width:100%;padding:8px 10px;background:var(--card2);border:1px solid var(--border);border-radius:6px;color:var(--text);font-size:13px;outline:none}
select:focus,input:focus{border-color:var(--accent)}
.btn{padding:8px 16px;border-radius:6px;border:none;font-size:13px;font-weight:600;cursor:pointer;transition:.15s;display:inline-flex;align-items:center;gap:6px}
.btn-primary{background:var(--accent);color:#fff}
.btn-primary:hover{background:#2563eb}
.btn-danger{background:#7f1d1d;color:#fca5a5}
.btn-danger:hover{background:#991b1b}
.btn-green{background:#14532d;color:#86efac}
.btn-green:hover{background:#166534}
.btn-sm{padding:5px 10px;font-size:11px}

/* ── MAIN ── */
#main{flex:1;display:flex;flex-direction:column;overflow:hidden}
#topbar{padding:16px 24px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;background:var(--sidebar)}
#topbar h2{font-size:18px;font-weight:700}
.month-nav{display:flex;align-items:center;gap:12px}
.month-nav button{background:var(--card2);border:1px solid var(--border);color:var(--text);border-radius:6px;padding:6px 12px;cursor:pointer;font-size:13px}
.month-nav button:hover{background:var(--border)}
.month-nav span{font-size:15px;font-weight:600;min-width:160px;text-align:center}

#content{flex:1;overflow-y:auto;padding:24px;display:grid;grid-template-columns:1fr 280px;gap:20px}

/* ── CALENDAR ── */
#calendar-wrap{display:flex;flex-direction:column;gap:14px}
.legend{display:flex;gap:20px;flex-wrap:wrap;padding:10px 14px;background:var(--card);border-radius:10px;border:1px solid var(--border)}
.legend-item{display:flex;align-items:center;gap:7px;font-size:12px;color:var(--text)}
.legend-bar{width:4px;height:20px;border-radius:2px}
.cal-grid{display:grid;grid-template-columns:repeat(7,1fr);gap:4px}
.cal-header{text-align:center;font-size:11px;font-weight:700;color:var(--muted);padding:8px 0;letter-spacing:.5px;text-transform:uppercase}

/* cellule jour */
.cal-day{
  min-height:82px;background:var(--card);border-radius:8px;
  padding:8px 8px 8px 13px;cursor:pointer;position:relative;
  border:1px solid var(--border);border-left-width:4px;
  display:flex;flex-direction:column;gap:2px;
  transition:background .12s, box-shadow .12s;
}
.cal-day:hover{background:var(--card2);box-shadow:0 2px 12px rgba(0,0,0,.3)}
.cal-day.empty{background:transparent;border:none;cursor:default}
.cal-day.today{box-shadow:0 0 0 2px #f8fafc!important}
.cal-day.weekend{opacity:.85}

/* contenu cellule */
.day-top{display:flex;justify-content:space-between;align-items:center}
.day-abbr{font-size:10px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.5px}
.shift-pill{font-size:10px;font-weight:800;padding:2px 8px;border-radius:20px;letter-spacing:.3px;white-space:nowrap}
.day-num{font-size:30px;font-weight:900;line-height:1;color:var(--text);margin-top:2px}
.cal-day.today .day-num{
  display:inline-flex;align-items:center;justify-content:center;
  width:38px;height:38px;border-radius:50%;
  background:rgba(248,250,252,.18);color:#fff;
}
.day-reason{font-size:11px;font-weight:600;margin-top:auto;line-height:1.3;
  overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;opacity:.85;}
.day-remark{font-size:9px;color:var(--accent);opacity:.9;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%;margin-top:1px}
.badge-ech{display:inline-block;font-size:8px;font-weight:800;border-radius:4px;padding:1px 4px;margin-top:2px;letter-spacing:.3px}
.ech-due{background:#7f1d1d;color:#fecaca}.ech-ok{background:#1e3a8a;color:#bfdbfe}.ech-back{background:#14532d;color:#bbf7d0}
.nav-badge{display:inline-block;background:#dc2626;color:#fff;border-radius:10px;font-size:10px;font-weight:800;padding:1px 6px;margin-left:6px}
.badge-decale{display:inline-block;font-size:8px;font-weight:800;background:#374151;color:#fbbf24;border-radius:4px;padding:1px 4px;margin-top:2px;letter-spacing:.3px}
.remark-dot{display:inline-block;width:5px;height:5px;border-radius:50%;background:var(--accent);margin-right:2px;vertical-align:middle;flex-shrink:0}
/* Remarques : épingle visible (tous appareils) + popup au survol + alerte modal */
.cal-day{position:relative}
.rem-pin{position:absolute;top:2px;right:3px;font-size:11px;line-height:1;z-index:2;pointer-events:none}
.week-card{position:relative}
.wc-pin{position:absolute;top:4px;right:6px;font-size:12px;z-index:2;pointer-events:none}
#rem-pop{position:fixed;z-index:10001;max-width:240px;background:#1e293b;color:#f1f5f9;
  border:1px solid #f59e0b;border-radius:10px;padding:9px 12px;font-size:12.5px;line-height:1.4;
  box-shadow:0 8px 24px rgba(0,0,0,.5);display:none;pointer-events:none}
#rem-pop .rp-h{font-size:10px;font-weight:800;color:#fbbf24;text-transform:uppercase;letter-spacing:.5px;margin-bottom:3px}
.dm-remark-alert{background:rgba(245,158,11,.15);border:1px solid #f59e0b;border-radius:10px;
  padding:10px 12px;margin:0 0 12px;font-size:13px;color:var(--text);display:flex;gap:8px;align-items:flex-start}
.dm-remark-alert .rp-h{color:#f59e0b;font-weight:800;font-size:11px;text-transform:uppercase;letter-spacing:.5px;margin-bottom:2px}
.n-red    .day-reason{color:#f87171}
.n-orange .day-reason{color:#fb923c}
.n-green  .day-reason{color:#4ade80}
.n-blue   .day-reason{color:#93c5fd}
.n-purple .day-reason{color:#c084fc}

/* ── COULEURS PAR TYPE ── */
/* Bordures gauches */
.b-red   {border-left-color:#f87171}
.b-orange{border-left-color:#fb923c}
.b-green {border-left-color:#4ade80}
.b-blue  {border-left-color:#60a5fa}
.b-purple{border-left-color:#c084fc}
.b-violet{border-left-color:#a78bfa}
.b-teal  {border-left-color:#2dd4bf}
.b-indigo{border-left-color:#818cf8}
.b-amber {border-left-color:#f59e0b}

/* Fonds tintés des cellules */
.c-red   {background:rgba(239,68,68,.14)!important}
.c-orange{background:rgba(249,115,22,.13)!important}
.c-green {background:rgba(34,197,94,.10)!important}
.c-blue  {background:rgba(59,130,246,.14)!important}
.c-purple{background:rgba(168,85,247,.12)!important}
.c-violet{background:rgba(139,92,246,.16)!important}
.c-teal  {background:rgba(20,184,166,.16)!important}
.c-indigo{background:rgba(99,102,241,.16)!important}
.c-amber {background:rgba(245,158,11,.18)!important}

/* Pills plus opaques */
.p-red   {background:rgba(239,68,68,.35);color:#fca5a5;font-weight:900}
.p-orange{background:rgba(249,115,22,.35);color:#fdba74;font-weight:900}
.p-green {background:rgba(34,197,94,.30);color:#86efac;font-weight:900}
.p-blue  {background:rgba(59,130,246,.35);color:#93c5fd;font-weight:900}
.p-purple{background:rgba(168,85,247,.30);color:#d8b4fe;font-weight:900}
.p-violet{background:rgba(139,92,246,.35);color:#c4b5fd;font-weight:900}
.p-teal  {background:rgba(20,184,166,.35);color:#5eead4;font-weight:900}
.p-indigo{background:rgba(99,102,241,.38);color:#c7d2fe;font-weight:900}
.p-amber {background:rgba(245,158,11,.38);color:#fcd34d;font-weight:900}

/* Numéros colorés par type */
.n-red   .day-num{color:#f87171}
.n-orange .day-num{color:#fb923c}
.n-green  .day-num{color:#4ade80}
.n-blue   .day-num{color:#93c5fd}
.n-purple .day-num{color:#c084fc}
.n-violet .day-num{color:#a78bfa}
.n-teal   .day-num{color:#2dd4bf}
.n-indigo .day-num{color:#818cf8}
.n-amber  .day-num{color:#fbbf24}
/* today override : cercle blanc brillant */
.cal-day.today .day-num{color:#fff!important}

/* ── RIGHT PANEL ── */
#right-panel{display:flex;flex-direction:column;gap:16px}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px}
.card h3{font-size:13px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;margin-bottom:12px}
.balance-row{display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid var(--border)}
.balance-row:last-child{border:none}
.balance-label{font-size:12px;color:var(--muted)}
.balance-value{font-size:14px;font-weight:700}
.balance-bar{height:4px;border-radius:2px;background:var(--border);margin-top:4px;overflow:hidden}
.balance-fill{height:100%;border-radius:2px;background:var(--green)}
.balance-fill.warn{background:var(--orange)}
.balance-fill.danger{background:var(--red)}

/* ── MODAL ── */
.modal-overlay{position:fixed;inset:0;background:rgba(0,0,0,.7);z-index:100;display:none;align-items:center;justify-content:center}
.modal-overlay.open{display:flex}
.modal{background:var(--sidebar);border:1px solid var(--border);border-radius:16px;padding:24px;width:420px;max-width:95vw;box-shadow:0 25px 60px rgba(0,0,0,.5)}
.modal h2{font-size:16px;margin-bottom:20px;display:flex;align-items:center;justify-content:space-between}
.modal h2 .close{cursor:pointer;opacity:.5;font-size:20px;line-height:1}
.modal h2 .close:hover{opacity:1}
.form-group{margin-bottom:14px}
.form-group label{display:block;font-size:12px;color:var(--muted);margin-bottom:5px}
.form-row{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.form-note{font-size:11px;color:var(--muted);margin-top:4px;padding:6px 10px;background:var(--bg);border-radius:4px}
.modal-footer{display:flex;gap:8px;justify-content:flex-end;margin-top:20px}

/* ── AGENT MODAL ── */
#agent-modal .modal{width:360px}

/* ── STATS ── */
.stat-bar{display:flex;height:20px;border-radius:6px;overflow:hidden;gap:1px;margin-top:8px}
.stat-bar div{transition:.3s}

/* ── TOAST ── */
#toast{position:fixed;bottom:24px;right:24px;background:var(--green-dark);color:#fff;padding:12px 20px;border-radius:10px;font-size:13px;z-index:999;transform:translateY(80px);opacity:0;transition:.3s}
#toast.show{transform:translateY(0);opacity:1}
#toast.error{background:#7f1d1d}

/* ── 4/5 BUTTONS ── */
.btn-45{
  padding:8px 4px;border-radius:8px;border:2px solid var(--border);
  background:var(--card2);color:var(--muted);font-size:12px;font-weight:700;
  cursor:pointer;transition:.15s;text-align:center;
}
.btn-45:hover{border-color:var(--green);color:var(--green)}
.btn-45.active{
  background:rgba(34,197,94,.20);border-color:#4ade80;
  color:#4ade80;box-shadow:0 0 0 1px #4ade80;
}

/* ── DAY MODAL WIDE ── */
#day-modal .modal{width:680px;max-width:96vw;padding:0;overflow:hidden;border-radius:16px}
.dm-nav{display:flex;align-items:center;justify-content:space-between;padding:14px 20px;border-bottom:1px solid var(--border)}
.dm-nav-arrow{background:var(--card2);border:1px solid var(--border);color:var(--text);border-radius:8px;padding:6px 14px;cursor:pointer;font-size:15px;line-height:1;transition:.12s}
.dm-nav-arrow:hover{background:var(--border)}
.dm-date-title{text-align:center}
.dm-date-title .dm-weekday{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:1px}
.dm-date-title .dm-main-date{font-size:22px;font-weight:800;line-height:1.1}
.dm-body{padding:20px}
.dm-top{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:16px}
.dm-shift-block{border-radius:12px;padding:16px;display:flex;flex-direction:column;gap:6px}
.dm-shift-code{font-size:36px;font-weight:900;letter-spacing:-1px;line-height:1}
.dm-shift-label{font-size:13px;font-weight:600}
.dm-shift-hours{font-size:12px;opacity:.75;font-family:monospace;margin-top:2px}
.dm-shift-cycle{font-size:11px;opacity:.6;margin-top:4px}
.dm-week-strip{border:1px solid var(--border);border-radius:12px;padding:12px 14px}
.dm-week-strip .dm-ws-title{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.8px;margin-bottom:8px;font-weight:700}
.dm-week-cells{display:grid;grid-template-columns:repeat(7,1fr);gap:4px}
.dm-wc{border-radius:6px;padding:5px 2px;text-align:center;cursor:pointer;transition:.12s;border:1px solid transparent}
.dm-wc:hover{border-color:var(--muted)}
.dm-wc.dm-wc-active{border-color:#f8fafc!important;box-shadow:0 0 0 1px #f8fafc}
.dm-wc .dm-wc-d{font-size:9px;color:var(--muted);font-weight:700;text-transform:uppercase}
.dm-wc .dm-wc-n{font-size:15px;font-weight:800;line-height:1.2}
.dm-wc .dm-wc-s{font-size:8px;font-weight:700;margin-top:2px;opacity:.8}
.dm-events-section{margin-top:4px}
.dm-events-section .dm-sec-title{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.7px;font-weight:700;margin-bottom:8px}
.dm-event-row{display:flex;justify-content:space-between;align-items:center;padding:10px 12px;background:var(--bg);border-radius:8px;margin-bottom:6px;border:1px solid var(--border)}
.dm-event-row .dm-ev-label{font-size:13px;font-weight:600}
.dm-event-row .dm-ev-meta{font-size:11px;color:var(--muted);margin-top:2px}
.dm-footer{padding:16px 20px;border-top:1px solid var(--border);display:flex;justify-content:space-between;align-items:center}

/* scrollbar */
::-webkit-scrollbar{width:6px}
::-webkit-scrollbar-track{background:var(--bg)}
::-webkit-scrollbar-thumb{background:var(--border);border-radius:3px}

/* ══════════════════════════════════════════
   RESPONSIVE — TABLETTE PAYSAGE  (≤ 1024px)
══════════════════════════════════════════ */
@media(max-width:1024px){
  #sidebar{width:72px}
  #sidebar .logo p,.nav-section,.agent-section{display:none}
  #sidebar .logo{padding:16px;text-align:center}
  #sidebar .logo h1{font-size:22px}
  .nav-btn{padding:12px 0;justify-content:center;font-size:0;gap:0}
  .nav-btn svg{width:22px;height:22px;opacity:1}
  #mobile-agent-bar{display:flex!important}
  #mobile-team-bar{display:flex!important}
  #team-btns{display:none!important}
  #content{padding:14px;gap:12px}
}

/* ══════════════════════════════════════════
   RESPONSIVE — TABLETTE PORTRAIT  (≤ 768px)
══════════════════════════════════════════ */
@media(max-width:768px){
  /* Cellules légèrement plus compactes */
  .cal-day{min-height:72px;padding:6px 6px 6px 10px}
  .day-num{font-size:24px}
  .shift-pill{font-size:9px;padding:2px 6px}
  .day-abbr{font-size:9px}
  .day-reason{font-size:10px}
  /* Topbar */
  #topbar h2{font-size:15px}
  .month-nav span{font-size:14px}
  /* Légende : 2 colonnes sur tablette portrait */
  .legend{display:grid;grid-template-columns:1fr 1fr;gap:6px}
  /* Échanges : 2 colonnes */
  .exch-balance-grid{grid-template-columns:repeat(2,1fr)}
  .exr-note{display:none}
  /* Formulaires modals → 1 colonne */
  .form-row{grid-template-columns:1fr!important}
  /* Annual : 1 colonne */
  #annual-content{padding:14px}
  #annual-grid{grid-template-columns:1fr!important}
}

/* ══════════════════════════════════════════
   RESPONSIVE — SMARTPHONE  (≤ 640px)
══════════════════════════════════════════ */
@media(max-width:640px){
  body{flex-direction:column}

  /* Sidebar → barre de navigation en bas */
  #sidebar{
    width:100%;height:60px;flex-direction:row;
    position:fixed;bottom:0;left:0;right:0;z-index:60;
    border-right:none;border-top:1px solid var(--border);
    padding-bottom:env(safe-area-inset-bottom,0);
  }
  #sidebar .logo,#sidebar .agent-section,.nav-section{display:none}
  .nav-btn{flex:1;flex-direction:column;justify-content:center;align-items:center;
    padding:6px 0;font-size:9px;font-weight:700;gap:3px;border-radius:0;color:var(--muted)}
  .nav-btn svg{width:20px;height:20px;opacity:1}
  .nav-btn.active{color:var(--text);background:rgba(255,255,255,.05)}
  #btn-panel-mobile{display:flex!important}

  /* Zone principale */
  #main{padding-bottom:calc(60px + env(safe-area-inset-bottom,0));overflow:hidden}

  /* Topbar compact — 1 seule ligne */
  #topbar{padding:4px 8px;gap:4px;flex-direction:row;align-items:center;flex-wrap:wrap}
  #topbar h2{font-size:12px;font-weight:800;flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .month-nav{justify-content:flex-end;gap:3px;flex:2;flex-wrap:wrap;row-gap:4px}
  .month-nav button{padding:4px 8px;font-size:12px;min-width:30px;border-radius:7px}
  .month-nav span{font-size:12px;min-width:80px;text-align:center}
  #btn-week-toggle{padding:4px 8px;font-size:11px}

  /* Barre agent + équipe (mobile) */
  #mobile-agent-bar{display:flex!important}
  #mobile-team-bar{display:flex!important}
  #team-btns{display:none!important}

  /* Grille calendrier — forcée dans la largeur du GSM */
  #content{grid-template-columns:1fr;padding:2px;gap:4px;width:100%;overflow:hidden}
  #right-panel{display:none}
  #right-panel.panel-open{display:flex!important;flex-direction:column}
  #calendar-wrap{width:100%;overflow:hidden}
  .cal-grid{gap:1px;width:100%}
  .cal-header{font-size:8px;padding:4px 0;font-weight:800;letter-spacing:0;overflow:hidden}
  .cal-day{min-height:58px;padding:3px 2px 3px 5px;gap:1px;overflow:hidden;min-width:0}
  .cal-day.today .day-num{width:24px;height:24px;font-size:13px}
  .day-num{font-size:15px;font-weight:900}
  .day-abbr{display:none}
  .day-top{justify-content:flex-end;overflow:hidden}
  .shift-pill{font-size:7px;padding:1px 3px;letter-spacing:0;white-space:nowrap;max-width:100%;overflow:hidden}
  .day-reason{font-size:7px;-webkit-line-clamp:1;margin-top:1px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .day-remark{display:none}
  .badge-decale{font-size:6px;padding:1px 2px}
  .badge-ech{font-size:6px;padding:1px 2px}

  /* Entitlements scrollable */
  #entitlements-bar{padding:6px 8px}
  #btn-panel-mobile{font-size:10px;padding:6px 8px}

  /* Pill du jour → toujours en haut à droite (abbr masqué) */
  .day-top{justify-content:flex-end}

  /* Légende → scroll horizontal compact */
  .legend{overflow-x:auto;flex-wrap:nowrap;gap:8px;padding:5px 8px;
    -webkit-overflow-scrolling:touch;scrollbar-width:none}
  .legend::-webkit-scrollbar{display:none}
  .legend-item{flex-shrink:0;font-size:10px;gap:4px}

  /* Bouton Imprimer inutile sur mobile */
  #btn-print{display:none!important}

  /* Toast — au-dessus de la bottom nav */
  #toast{bottom:72px;right:12px;left:12px;text-align:center}

  /* Vue annuelle — padding réduit */
  #annual-content{padding:10px 8px}
  #annual-grid{grid-template-columns:1fr!important}

  /* Bannière base-planning → empilée */
  #base-banner{flex-direction:column;gap:6px;text-align:center;font-size:12px}

  /* Formulaires dans modals → 1 colonne */
  .form-row{grid-template-columns:1fr!important}

  /* Modals → tiroir du bas */
  .modal-overlay{align-items:flex-end;padding:0}
  .modal{
    border-radius:20px 20px 0 0!important;
    width:100%!important;max-width:100%!important;
    max-height:90dvh;overflow-y:auto;
    padding-bottom:env(safe-area-inset-bottom,12px);
  }
  /* Le modal jour doit DÉFILER sur mobile (sinon la remarque, tout en bas,
     est coupée) — la règle #day-modal .modal a overflow:hidden par défaut */
  #day-modal .modal{border-radius:20px 20px 0 0!important;
    overflow-y:auto!important;max-height:90dvh}
  .dm-top{grid-template-columns:1fr}
  .dm-nav{padding:12px 16px}
  .dm-main-date{font-size:18px}
  .dm-body{padding:14px}
}

/* entitlements bar — grille 2 colonnes sur mobile */
@media(max-width:640px){
  #entitlements-content{grid-template-columns:1fr 1fr!important}
  #ent-details .ent-grid{grid-template-columns:1fr!important}
}

/* ── EXCHANGES VIEW ── */
#exchanges-content{flex:1;padding:24px;overflow-y:auto;display:none}
#ficherh-content{flex:1;padding:24px;overflow-y:auto;display:none}
.frh-table{width:100%;border-collapse:collapse;font-size:12px}
.frh-table th,.frh-table td{padding:6px 8px;border-bottom:1px solid var(--border);text-align:right;white-space:nowrap}
.frh-table th{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px}
.frh-table td:first-child,.frh-table th:first-child{text-align:left;white-space:normal}
.frh-neg{color:#f87171;font-weight:700}.frh-pos{color:#86efac;font-weight:700}
.frh-dates{font-size:11px;color:var(--muted);line-height:1.7;word-break:break-word}
.frh-badge{display:inline-block;padding:1px 7px;border-radius:10px;font-size:10px;font-weight:700;margin-left:6px}
.frh-badge.ok{background:#14532d;color:#86efac}.frh-badge.warn{background:#7c2d12;color:#fdba74}
.frh-fixbtn{font:inherit;font-size:11px;font-weight:700;background:#7c2d12;color:#fdba74;border:1px solid #9a3412;border-radius:6px;padding:1px 7px;cursor:pointer}
.frh-fixbtn:hover{background:#9a3412}
.frh-fixbtn.extra{background:#7f1d1d;color:#fca5a5;border-color:#991b1b}
.frh-fixbtn.extra:hover{background:#991b1b}
.frh-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:16px}

.exch-balance-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:12px;margin-bottom:20px}
.exch-balance-card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px 16px}
.exch-balance-card .ebc-title{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.8px;font-weight:700;margin-bottom:6px}
.exch-balance-card .ebc-num{font-size:30px;font-weight:900;line-height:1}
.exch-balance-card .ebc-sub{font-size:11px;color:var(--muted);margin-top:4px}
.exch-filter{display:flex;gap:6px;margin-bottom:14px}
.exch-filter button{padding:5px 14px;border-radius:20px;border:1px solid var(--border);background:var(--card2);color:var(--muted);font-size:12px;cursor:pointer;font-weight:600}
.exch-filter button.active{background:var(--accent);color:#fff;border-color:var(--accent)}
.exch-list{display:flex;flex-direction:column;gap:8px}
.exch-row{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:12px 16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.exch-row:hover{background:var(--card2)}
.exr-date{font-size:12px;font-weight:700;min-width:90px;color:var(--muted)}
.exr-type{font-size:10px;padding:3px 8px;border-radius:20px;font-weight:700;white-space:nowrap}
.exr-type.hier{background:rgba(168,85,247,.2);color:#d8b4fe}
.exr-type.col-donne{background:rgba(34,197,94,.15);color:#86efac}
.exr-type.col-recu{background:rgba(249,115,22,.15);color:#fdba74}
.exr-who{flex:1;font-size:13px;font-weight:600;min-width:120px}
.exr-poste{font-size:11px;color:var(--muted);white-space:nowrap}
.exr-note{font-size:11px;color:var(--muted);font-style:italic;max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.exr-status{font-size:11px;font-weight:700;padding:3px 10px;border-radius:20px;white-space:nowrap}
.exr-status.pending{background:rgba(249,115,22,.2);color:#fdba74}
.exr-status.done{background:rgba(34,197,94,.15);color:#86efac}
.exr-actions{display:flex;gap:6px;margin-left:auto}
@media(max-width:640px){
  #exchanges-content{padding:12px}
  #ficherh-content{padding:12px}
  .frh-grid{grid-template-columns:1fr}
  .exch-row{gap:8px}
  .exr-note{display:none}
}

/* ══════ Très petits écrans (≤ 380px) ══════ */
@media(max-width:380px){
  .cal-day{min-height:50px;padding:3px 2px 3px 5px}
  .day-num{font-size:15px}
  .shift-pill{font-size:7px;padding:1px 3px}
  .cal-header{font-size:8px}
  /* Sur très petit écran, masquer le texte raison — couleur + pill suffisent */
  .day-reason{display:none}
  .day-remark{display:none}
}
/* Textarea remarque dans modal jour */
#dm-remark-area{width:100%;padding:10px;background:var(--card2);border:1px solid var(--border);border-radius:8px;color:var(--text);font-size:13px;resize:none;min-height:70px;font-family:inherit;outline:none;margin-top:6px}
#dm-remark-area:focus{border-color:var(--accent)}
.dm-shift-override{padding:12px 16px;border-top:1px solid var(--border)}
.dm-shift-override .dm-sec-label{font-size:10px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.8px;margin-bottom:8px}
.shift-btn-group{display:flex;gap:8px;flex-wrap:wrap}
.shift-btn{flex:1;min-width:80px;padding:8px 4px;border:2px solid var(--border);border-radius:8px;background:var(--card2);color:var(--text);cursor:pointer;font-weight:700;font-size:13px;transition:.15s;text-align:center}
.shift-btn:hover{border-color:var(--accent)}
.shift-btn.sb-matin{border-color:#ef4444;color:#fca5a5}
.shift-btn.sb-soir{border-color:#f97316;color:#fdba74}
.shift-btn.sb-nuit{border-color:#6366f1;color:#a5b4fc}
.shift-btn.sb-h12{border-color:#8b5cf6;color:#c4b5fd}
.shift-btn.sb-h08{border-color:#14b8a6;color:#5eead4}
.shift-btn.sb-repos{border-color:#22c55e;color:#86efac}
.shift-btn.sb-greve{border-color:#16a34a;color:#4ade80}
.shift-btn.sb-reset{border-color:var(--muted);color:var(--muted);font-size:11px}
.shift-btn.sb-active{opacity:1;font-size:14px}
.shift-btn:not(.sb-active){opacity:.55}
.dm-remark-section{padding:12px 16px;border-top:1px solid var(--border)}
.dm-remark-label{font-size:10px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.8px;margin-bottom:4px;display:flex;align-items:center;justify-content:space-between}
.dm-remark-save{font-size:11px;padding:4px 12px;border-radius:6px;border:none;background:var(--accent);color:#fff;cursor:pointer;font-weight:600}
.dm-remark-save:hover{background:#2563eb}

/* ══════════════════════════════════════════
   VUE SEMAINE MOBILE
══════════════════════════════════════════ */
#week-view{display:none;flex-direction:column;gap:8px;padding:10px 10px 84px;overflow-y:auto;flex:1}
#week-view.wv-active{display:flex}

/* Barre soldes en haut de la vue semaine */
#wv-balance{display:flex;gap:0;background:var(--card);border-radius:12px;border:1px solid var(--border);overflow:hidden;flex-shrink:0;margin-bottom:2px}
.wvb-item{display:flex;flex-direction:column;align-items:center;justify-content:center;flex:1;padding:10px 6px;gap:1px;border-right:1px solid var(--border)}
.wvb-item:last-child{border-right:none}
.wvb-lbl{font-size:9px;font-weight:800;color:var(--muted);text-transform:uppercase;letter-spacing:.6px}
.wvb-val{font-size:22px;font-weight:900;line-height:1.1}
.wvb-sub{font-size:9px;color:var(--muted)}
.wvb-action{background:none;border:none;font-size:9px;color:var(--accent);cursor:pointer;font-weight:700;margin-top:2px;text-decoration:underline}

/* Carte de jour */
.week-card{
  display:flex;align-items:stretch;border-radius:14px;
  border:1px solid var(--border);border-left-width:5px;
  min-height:82px;cursor:pointer;overflow:hidden;
  transition:.12s;background:var(--card);
  -webkit-tap-highlight-color:transparent;user-select:none
}
.week-card:active{opacity:.78;transform:scale(.988)}
.wc-today{outline:2.5px solid var(--accent);outline-offset:0px}

/* Colonne date */
.wc-date{
  width:62px;min-width:62px;text-align:center;
  padding:10px 4px;display:flex;flex-direction:column;
  align-items:center;justify-content:center;gap:1px;
  border-right:1px solid rgba(255,255,255,.07)
}
.wc-dow{font-size:9px;font-weight:800;color:var(--muted);text-transform:uppercase;letter-spacing:.6px}
.wc-num{font-size:28px;font-weight:900;line-height:1.1;color:var(--text)}
.wc-num.wc-num-today{
  background:var(--accent);color:#fff;
  width:36px;height:36px;border-radius:50%;
  display:inline-flex;align-items:center;justify-content:center;
  font-size:18px;line-height:1
}
.wc-month{font-size:9px;color:var(--muted);margin-top:1px}

/* Colonne poste */
.wc-shift-col{
  width:86px;min-width:86px;display:flex;flex-direction:column;
  align-items:center;justify-content:center;gap:3px;
  padding:8px 6px;border-right:1px solid rgba(255,255,255,.07)
}
.wc-shift{font-size:14px;font-weight:900;letter-spacing:.2px;text-align:center;padding:4px 8px;border-radius:8px}
.wc-hours{font-size:9px;color:var(--muted);font-weight:600;text-align:center;line-height:1.2}

/* Colonne info */
.wc-info{
  flex:1;padding:10px 8px 10px 10px;
  display:flex;flex-direction:column;justify-content:center;
  gap:4px;overflow:hidden;min-width:0
}
/* Reason : jusqu'à 2 lignes */
.wc-reason{
  font-size:12px;color:var(--text);font-weight:600;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
  overflow:hidden;white-space:normal;line-height:1.35
}
/* Remark visible sur 1 ligne */
.wc-remark{
  display:flex;align-items:flex-start;gap:5px;
  font-size:11px;color:var(--accent);font-style:italic;
  overflow:hidden;white-space:normal;
  display:-webkit-box;-webkit-line-clamp:1;-webkit-box-orient:vertical
}
.wc-chevron{font-size:18px;color:var(--muted);padding-right:8px;display:flex;align-items:center;opacity:.4;flex-shrink:0}

.wv-empty{text-align:center;color:var(--muted);padding:40px 20px;font-size:14px;line-height:1.5}

/* Toggle semaine/mois — visible seulement sur mobile */
#btn-week-toggle{
  display:none;padding:5px 10px;border-radius:8px;
  border:1px solid var(--border);background:var(--card2);
  color:var(--text);font-size:12px;font-weight:700;
  cursor:pointer;white-space:nowrap;align-items:center;gap:5px
}
@media(max-width:640px){
  #btn-week-toggle{display:inline-flex}
}
</style>
</head>
<body>

<!-- AUTH OVERLAY (connexion / création de compte par agent) -->
<div id="login-overlay" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.88);z-index:9999;align-items:center;justify-content:center;flex-direction:column">
  <div style="background:#1e293b;border:1px solid #334155;border-radius:16px;padding:28px 30px;max-width:380px;width:92%;text-align:center;box-sizing:border-box">
    <div style="font-size:2rem;margin-bottom:4px">🏛</div>
    <h2 style="color:#f1f5f9;margin:0 0 2px">HoraireManager</h2>
    <p style="color:#94a3b8;font-size:.78rem;margin:0 0 18px">Prison de Namur — SPF Justice</p>
    <div style="display:flex;gap:6px;margin-bottom:16px">
      <button id="tab-login" onclick="authMode('login')"
        style="flex:1;padding:9px;border-radius:8px;border:none;cursor:pointer;font-weight:700;background:#3b82f6;color:#fff">Connexion</button>
      <button id="tab-register" onclick="authMode('register')"
        style="flex:1;padding:9px;border-radius:8px;border:1px solid #475569;cursor:pointer;font-weight:700;background:transparent;color:#94a3b8">Créer un compte</button>
    </div>
    <input id="auth-id" placeholder="Identifiant (ex: TSE)" maxlength="64" autocomplete="off"
      style="width:100%;padding:11px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#f1f5f9;font-size:1rem;box-sizing:border-box;margin-bottom:10px"
      onkeydown="if(event.key==='Enter')doAuth()">
    <input id="auth-pin" type="password" inputmode="numeric" placeholder="Code PIN" maxlength="20"
      style="width:100%;padding:11px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#f1f5f9;font-size:1rem;text-align:center;box-sizing:border-box;margin-bottom:10px"
      onkeydown="if(event.key==='Enter')doAuth()">
    <div id="register-fields" style="display:none">
      <input id="auth-name" placeholder="Prénom NOM" maxlength="60"
        style="width:100%;padding:11px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#f1f5f9;font-size:1rem;box-sizing:border-box;margin-bottom:10px">
      <select id="auth-offset"
        style="width:100%;padding:11px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#f1f5f9;font-size:1rem;box-sizing:border-box;margin-bottom:10px">
        <option value="14">Équipe 1</option><option value="28">Équipe 2</option>
        <option value="42">Équipe 3</option><option value="0">Équipe 4</option>
        <option value="21">Équipe 5</option><option value="35">Équipe 6</option>
        <option value="49">Équipe 7</option><option value="7">Équipe 8</option>
      </select>
      <select id="auth-45"
        style="width:100%;padding:11px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#f1f5f9;font-size:1rem;box-sizing:border-box;margin-bottom:10px">
        <option value="">— Pas de régime 4/5 —</option>
        <option value="0">4/5 : Lundi</option><option value="1">4/5 : Mardi</option>
        <option value="2">4/5 : Mercredi</option><option value="3">4/5 : Jeudi</option>
        <option value="4">4/5 : Vendredi</option>
      </select>
      <input id="auth-birth" type="date" required max="2007-12-31"
        style="width:100%;padding:11px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#94a3b8;font-size:.9rem;box-sizing:border-box;margin-bottom:10px">
      <div style="color:#64748b;font-size:.72rem;text-align:left;margin:-4px 0 10px">Date de naissance <b>obligatoire</b> (jour, mois et année : calcul exact de l'âge et des congés)</div>
    </div>
    <button id="auth-submit" onclick="doAuth()"
      style="width:100%;padding:12px;border-radius:8px;background:#3b82f6;color:#fff;font-weight:700;font-size:1rem;border:none;cursor:pointer">
      Connexion
    </button>
    <p id="auth-error" style="color:#ef4444;font-size:.82rem;margin:10px 0 0;display:none"></p>
  </div>
</div>

<!-- DATE DE NAISSANCE MANQUANTE (anciens comptes) -->
<div id="birth-overlay" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.88);z-index:9998;align-items:center;justify-content:center">
  <div style="background:#1e293b;border-radius:14px;padding:26px;width:min(92vw,360px);text-align:center;color:#f1f5f9">
    <div style="font-size:1.1rem;font-weight:800;margin-bottom:6px">🎂 Date de naissance requise</div>
    <div style="font-size:.8rem;color:#94a3b8;margin-bottom:14px">Elle sert au calcul exact de votre âge et de vos droits au congé annuel. Vos autres données ne sont pas modifiées.</div>
    <input id="birth-input" type="date" max="2007-12-31"
      style="width:100%;padding:11px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#f1f5f9;font-size:1rem;box-sizing:border-box;margin-bottom:10px">
    <button onclick="saveBirthDate()" style="width:100%;padding:12px;border-radius:8px;background:#3b82f6;color:#fff;font-weight:700;font-size:1rem;border:none;cursor:pointer">Enregistrer</button>
    <p id="birth-error" style="color:#ef4444;font-size:.82rem;margin:10px 0 0;display:none"></p>
  </div>
</div>

<!-- SIDEBAR -->
<div id="sidebar">
  <div class="logo">
    <h1>🏛 HoraireManager</h1>
    <p>Prison de Namur — SPF Justice</p>
  </div>
  <div class="nav-section">Navigation</div>
  <button class="nav-btn active" onclick="showView('calendar')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>
    Calendrier
  </button>
  <button class="nav-btn" onclick="showView('annuel')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 19v-6a2 2 0 00-2-2H5a2 2 0 00-2 2v6a2 2 0 002 2h2a2 2 0 002-2zm0 0V9a2 2 0 012-2h2a2 2 0 012 2v10m-6 0a2 2 0 002 2h2a2 2 0 002-2m0 0V5a2 2 0 012-2h2a2 2 0 012 2v14a2 2 0 01-2 2h-2a2 2 0 01-2-2z"/></svg>
    Annuel
  </button>
  <button class="nav-btn" onclick="showView('exchanges')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M7 16V4m0 0L3 8m4-4l4 4M17 8v12m0 0l4-4m-4 4l-4-4"/></svg>
    Échanges<span class="nav-badge" id="nav-ech-badge" style="display:none"></span>
  </button>
  <button class="nav-btn" onclick="showView('ficherh')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="16" y2="17"/></svg>
    Fiche RH
  </button>
  <button class="nav-btn" onclick="showView('heures')">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></svg>
    Heures reprises
  </button>
  <button class="nav-btn" onclick="openAgentModal()">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 21v-2a4 4 0 00-4-4H8a4 4 0 00-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
    Mon compte
  </button>
  <button class="nav-btn" id="btn-panel-mobile" style="display:none" onclick="toggleMobilePanel()">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M19.07 4.93a10 10 0 010 14.14M4.93 19.07a10 10 0 010-14.14"/><path d="M15.54 8.46a5 5 0 010 7.07M8.46 15.54a5 5 0 010-7.07"/></svg>
    Réglages
  </button>

  <div class="nav-section" id="team-section-label">Équipe</div>
  <div id="team-btns" style="display:flex;flex-wrap:wrap;gap:6px;padding:0 12px 12px">
    <button class="team-btn" data-offset="14" onclick="selectTeam(14)">Éq 1</button>
    <button class="team-btn" data-offset="28" onclick="selectTeam(28)">Éq 2</button>
    <button class="team-btn" data-offset="42" onclick="selectTeam(42)">Éq 3</button>
    <button class="team-btn" data-offset="0"  onclick="selectTeam(0)">Éq 4</button>
    <button class="team-btn" data-offset="21" onclick="selectTeam(21)">Éq 5</button>
    <button class="team-btn" data-offset="35" onclick="selectTeam(35)">Éq 6</button>
    <button class="team-btn" data-offset="49" onclick="selectTeam(49)">Éq 7</button>
    <button class="team-btn" data-offset="7"  onclick="selectTeam(7)">Éq 8</button>
  </div>

  <div class="agent-section">
    <label>Agent actif</label>
    <select id="agent-select" onchange="onAgentChange()">
      <option value="">— Sélectionner —</option>
    </select>
    <div style="margin-top:8px;font-size:11px;color:var(--muted)" id="agent-info"></div>
  </div>
</div>

<!-- MAIN -->
<div id="main">
  <div id="topbar">
    <div style="display:flex;align-items:center;gap:16px">
      <h2 id="view-title">Calendrier mensuel</h2>
    </div>
    <div class="month-nav">
      <button onclick="prevPeriod()">◀</button>
      <span id="period-label"></span>
      <button onclick="nextPeriod()">▶</button>
      <button onclick="gotoToday()" style="margin-left:4px">Auj.</button>
      <button id="btn-week-toggle" onclick="toggleWeekMode()">📋 Semaine</button>
      <button id="btn-print" onclick="printMonth()" title="Imprimer les jours prestés (A4 PDF)" style="margin-left:8px;background:#1e40af;color:#fff;border:none;border-radius:6px;padding:6px 12px;cursor:pointer;font-size:13px">🖨️ Imprimer</button>
      <button id="btn-fiche-me" onclick="openFicheAgent()" title="Fiche annuelle de l'agent (avec ses congés, 4/5, modifications)" style="margin-left:4px;background:#0f766e;color:#fff;border:none;border-radius:6px;padding:6px 12px;cursor:pointer;font-size:13px">📄 Ma fiche</button>
      <button id="btn-fiche-blank" onclick="openFicheBlank()" title="Fiche annuelle vierge de l'équipe (cycle brut)" style="margin-left:4px;background:#64748b;color:#fff;border:none;border-radius:6px;padding:6px 12px;cursor:pointer;font-size:13px">📄 Vierge</button>
      <button id="btn-fiche-mois" onclick="openFicheMois()" title="Fiche mensuelle : jours prestés + remboursement kilométrique" style="margin-left:4px;background:#7c3aed;color:#fff;border:none;border-radius:6px;padding:6px 12px;cursor:pointer;font-size:13px">📄 Mois</button>
    </div>
  </div>
  <!-- Barre agent — visible seulement sur tablette/mobile -->
  <div id="mobile-agent-bar" style="display:none;padding:8px 14px;border-bottom:1px solid var(--border);background:var(--sidebar);gap:10px;align-items:center">
    <span style="font-size:11px;color:var(--muted);white-space:nowrap">Agent :</span>
    <select id="agent-select-mobile" onchange="onAgentChangeMobile()" style="flex:1;padding:6px 8px;background:var(--card2);border:1px solid var(--border);border-radius:6px;color:var(--text);font-size:13px">
      <option value="">— Sélectionner —</option>
    </select>
    <div style="font-size:11px;color:var(--muted)" id="agent-info-mobile"></div>
  </div>
  <!-- Barre équipe mobile — toujours visible sur mobile -->
  <div id="mobile-team-bar" style="display:none;padding:8px 10px;border-bottom:1px solid var(--border);background:var(--sidebar);gap:5px;flex-wrap:wrap">
    <button class="team-btn" data-offset="14" onclick="selectTeam(14)">Éq 1</button>
    <button class="team-btn" data-offset="28" onclick="selectTeam(28)">Éq 2</button>
    <button class="team-btn" data-offset="42" onclick="selectTeam(42)">Éq 3</button>
    <button class="team-btn" data-offset="0"  onclick="selectTeam(0)">Éq 4</button>
    <button class="team-btn" data-offset="21" onclick="selectTeam(21)">Éq 5</button>
    <button class="team-btn" data-offset="35" onclick="selectTeam(35)">Éq 6</button>
    <button class="team-btn" data-offset="49" onclick="selectTeam(49)">Éq 7</button>
    <button class="team-btn" data-offset="7"  onclick="selectTeam(7)">Éq 8</button>
  </div>

  <!-- CALENDAR VIEW -->
  <div id="content" style="display:grid">
    <div id="calendar-wrap">
      <div class="legend">
        <div class="legend-item"><div class="legend-bar" style="background:#ef4444"></div><span style="color:#fca5a5;font-weight:700">M</span> Matin</div>
        <div class="legend-item"><div class="legend-bar" style="background:#f97316"></div><span style="color:#fdba74;font-weight:700">S</span> Soir</div>
        <div class="legend-item"><div class="legend-bar" style="background:#22c55e"></div><span style="color:#86efac;font-weight:700">R</span> Repos / Congé</div>
        <div class="legend-item"><div class="legend-bar" style="background:#3b82f6"></div><span style="color:#93c5fd;font-weight:700">⭐</span> Jour férié</div>
        <div class="legend-item"><div style="width:18px;height:18px;border-radius:4px;border:2px solid #f8fafc"></div> Aujourd'hui</div>
      </div>
      <!-- TABLEAU DE BORD DROITS LEGAUX -->
      <div id="entitlements-bar" style="display:none;padding:14px 16px;background:var(--card);border-radius:10px;border:1px solid var(--border)">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
          <div style="font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.8px;font-weight:700">Droits légaux — <span id="ent-year-label"></span></div>
          <button id="btn-ent-details" onclick="toggleEntDetails()" style="background:var(--card2);border:1px solid var(--border);color:var(--text);border-radius:5px;padding:3px 10px;cursor:pointer;font-size:11px;font-weight:700">Réduire ▴</button>
        </div>
        <div id="entitlements-content" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:0;border-radius:8px;overflow:visible;border:1px solid var(--border)"></div>
        <div id="ent-details" style="margin-top:10px"></div>
      </div>
      <div id="base-banner" style="display:none;padding:10px 16px;background:rgba(249,115,22,.15);border:1px solid #fb923c;border-radius:10px;color:#fdba74;font-size:13px;font-weight:600;display:flex;align-items:center;justify-content:space-between">
        <span>⚠ Vue planning de base — le régime 4/5 est masqué</span>
        <button onclick="toggleBase()" style="background:none;border:1px solid #fb923c;color:#fdba74;border-radius:6px;padding:4px 12px;cursor:pointer;font-size:12px;font-weight:700">Revenir au 4/5</button>
      </div>
      <div class="cal-grid" id="cal-grid"></div>
    </div>
    <div id="right-panel">
      <div class="card" id="balance-card">
        <h3>Soldes congés <span id="bal-year"></span></h3>
        <div id="balance-content"></div>
      </div>
      <div class="card">
        <h3>Activité du mois</h3>
        <div id="month-stats"></div>
      </div>
      <div class="card" id="card-45">
        <h3>Régime 4/5 — jour de repos</h3>
        <div style="font-size:11px;color:var(--muted);margin-bottom:10px">Cliquez pour choisir le jour fixe. Si ce jour est un 36/38/R, la logique de glissement s'applique automatiquement.</div>
        <div style="display:grid;grid-template-columns:repeat(5,1fr);gap:5px;margin-bottom:10px" id="btn-45-row">
          <button class="btn-45" data-wd="0" onclick="set45(0)">Lun</button>
          <button class="btn-45" data-wd="1" onclick="set45(1)">Mar</button>
          <button class="btn-45" data-wd="2" onclick="set45(2)">Mer</button>
          <button class="btn-45" data-wd="3" onclick="set45(3)">Jeu</button>
          <button class="btn-45" data-wd="4" onclick="set45(4)">Ven</button>
        </div>
        <div style="display:flex;gap:6px;margin-top:0">
          <button class="btn btn-sm" style="background:var(--card2);flex:1;color:var(--muted)" onclick="set45(null)">✕ Désactiver</button>
          <button class="btn btn-sm" id="btn-toggle-base" style="flex:1" onclick="toggleBase()">Voir base</button>
        </div>
        <div style="margin-top:10px;font-size:11px;color:var(--muted)" id="label-45"></div>
      </div>
      <div class="card" id="card-regime">
        <h3>Régime de travail</h3>
        <div style="font-size:11px;color:var(--muted);margin-bottom:10px">Cycle d'équipe par défaut. Un service fixe remplace uniquement les plages M/S de la grille (tous les repos sont conservés) ; le mi-temps remplace le cycle — vous gardez la possibilité de changer le poste d'un jour donné (travail en pause) via le détail du jour.</div>
        <select id="wr-select" onchange="onWorkRegimeChange()" style="width:100%;padding:8px;background:var(--card2);border:1px solid var(--border);border-radius:6px;color:var(--text);font-size:13px;margin-bottom:8px">
          <option value="">🔄 Cycle d'équipe (défaut)</option>
          <option value="fixe_M">🌅 Fixe Matin — repos de la grille conservés</option>
          <option value="fixe_S">🌆 Fixe Soir — repos de la grille conservés</option>
          <option value="fixe_N">🌙 Fixe Nuit (22h-06h30) — repos de la grille conservés</option>
          <option value="mi_temps">½ Mi-temps — 1 jour sur 2</option>
        </select>
        <div id="wr-mitemps" style="display:none;flex-direction:column;gap:8px">
          <label style="font-size:11px;color:var(--muted)">Premier jour travaillé :
            <input type="date" id="wr-anchor" style="width:100%;padding:7px;background:var(--card2);border:1px solid var(--border);border-radius:6px;color:var(--text);font-size:13px;margin-top:3px">
          </label>
          <label style="font-size:11px;color:var(--muted)">Poste des jours travaillés :
            <select id="wr-shift" style="width:100%;padding:7px;background:var(--card2);border:1px solid var(--border);border-radius:6px;color:var(--text);font-size:13px;margin-top:3px">
              <option value="">Selon le cycle d'équipe</option>
              <option value="M">🌅 Matin</option>
              <option value="S">🌆 Soir</option>
              <option value="N">🌙 Nuit (22h-06h30)</option>
            </select>
          </label>
        </div>
        <button class="btn btn-primary btn-sm" style="width:100%;margin-top:8px" onclick="saveWorkRegime()">Enregistrer le régime</button>
        <div style="margin-top:8px;font-size:11px;color:var(--muted)" id="wr-label"></div>
      </div>
      <div class="card">
        <h3>Actions rapides</h3>
        <div style="display:flex;flex-direction:column;gap:8px">
          <button class="btn btn-primary" onclick="openLeaveModal()">+ Ajouter un congé</button>
          <button class="btn btn-green btn-sm" onclick="showView('annuel')">Vue annuelle →</button>
          <button class="btn btn-sm" id="btn-gcal" style="background:#4285f4;color:#fff;display:none" onclick="syncGoogleCal()">📅 Synchroniser Google Agenda</button>
        </div>
        <div id="gcal-info" style="display:none;margin-top:10px;font-size:11px;color:var(--muted);line-height:1.5"></div>
      </div>
    </div>
  </div>

  <!-- WEEK VIEW (mobile) -->
  <div id="week-view"></div>

  <!-- ANNUAL VIEW -->
  <div id="annual-content" style="display:none;padding:24px;overflow-y:auto">
    <div id="annual-grid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:16px"></div>
  </div>

  <!-- EXCHANGES VIEW -->
  <div id="exchanges-content">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:20px;flex-wrap:wrap;gap:10px">
      <div>
        <div style="font-size:15px;font-weight:700;color:var(--text)">Échanges de service</div>
        <div style="font-size:11px;color:var(--muted);margin-top:2px">Changements demandés par le planning (jours à rendre au plus vite) + échanges entre collègues</div>
      </div>
      <button class="btn btn-primary" onclick="openExchangeModal()">+ Nouvel échange</button>
    </div>
    <div id="exch-balance-area"></div>
    <div class="exch-filter" id="exch-filter">
      <button class="active" onclick="filterExchanges('all',this)">Tout</button>
      <button onclick="filterExchanges('pending',this)">⏳ En attente</button>
      <button onclick="filterExchanges('done',this)">✅ Soldés</button>
    </div>
    <div class="exch-list" id="exch-list"></div>
  </div>

  <!-- HEURES REPRISES VIEW -->
  <div id="heures-content" style="flex:1;padding:24px;overflow-y:auto;display:none">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;flex-wrap:wrap;gap:10px">
      <div>
        <div style="font-size:15px;font-weight:700;color:var(--text)">Heures reprises</div>
        <div style="font-size:11px;color:var(--muted);margin-top:2px">Indiquez chaque fois que vous reprenez (récupérez) des heures : le total se calcule automatiquement.</div>
      </div>
    </div>
    <div class="exch-balance-grid" id="hr-totaux"></div>
    <div class="card" style="margin-bottom:16px">
      <h3>Ajouter une reprise d'heures</h3>
      <div class="form-row">
        <div class="form-group"><label>Date de la reprise</label><input type="date" id="hr-date"></div>
        <div class="form-group"><label>Durée reprise</label>
          <div style="display:flex;gap:8px;align-items:center">
            <input type="number" id="hr-h" min="0" max="24" value="0" style="width:80px"> h
            <input type="number" id="hr-m" min="0" max="59" value="0" style="width:80px"> min
          </div></div>
      </div>
      <div class="form-group"><label>Motif / remarque (facultatif)</label><input type="text" id="hr-note" maxlength="200" placeholder="Ex: récupération heures supplémentaires du 12/09"></div>
      <button class="btn btn-primary" onclick="addReprise()">+ Enregistrer la reprise</button>
    </div>
    <div class="exch-list" id="hr-list"></div>
  </div>

  <!-- FICHE RH VIEW -->
  <div id="ficherh-content">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;flex-wrap:wrap;gap:10px">
      <div>
        <div style="font-size:15px;font-weight:700;color:var(--text)">Fiche RH — « Fiche de congé (Après RT) »</div>
        <div style="font-size:11px;color:var(--muted);margin-top:2px">Import du PDF du service du personnel : compteurs officiels + rapprochement avec l'app. Lecture seule : rien n'est modifié sans votre action.</div>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <select id="frh-year" onchange="renderFicheRH()" style="padding:7px 10px;background:var(--card2);border:1px solid var(--border);border-radius:6px;color:var(--text);font-size:13px"></select>
        <input type="file" id="frh-file" accept="application/pdf,.pdf" style="display:none" onchange="importFicheRH(this)">
        <button class="btn btn-primary" onclick="document.getElementById('frh-file').click()">📥 Importer un PDF</button>
      </div>
    </div>
    <div id="frh-body"></div>
  </div>
</div>

<!-- MODAL CONGÉ -->
<div class="modal-overlay" id="leave-modal">
  <div class="modal">
    <h2>Ajouter un congé / absence <span class="close" onclick="closeModal('leave-modal')">✕</span></h2>
    <div class="form-group">
      <label>Type de congé</label>
      <select id="leave-code" onchange="onLeaveCodeChange()"></select>
      <div class="form-note" id="leave-note"></div>
    </div>
    <div class="form-row">
      <div class="form-group"><label>Date début</label><input type="date" id="leave-start"></div>
      <div class="form-group"><label>Date fin</label><input type="date" id="leave-end"></div>
    </div>
    <div class="form-group">
      <label>Note (optionnel)</label>
      <input type="text" id="leave-note-text" placeholder="Ex: grippe, congé été...">
    </div>
    <div class="form-group">
      <label>Statut</label>
      <select id="leave-status">
        <option value="demande" selected>⏳ Demandé (en attente de validation)</option>
        <option value="accepte">✅ Déjà accepté (officiel)</option>
      </select>
      <div class="form-note">Un congé demandé pourra être confirmé (total ou partiel) une fois accordé.</div>
    </div>
    <div class="modal-footer">
      <button class="btn" onclick="closeModal('leave-modal')" style="background:var(--card2)">Annuler</button>
      <button class="btn btn-primary" onclick="submitLeave()">Enregistrer</button>
    </div>
  </div>
</div>

<!-- MODAL AGENT -->
<div class="modal-overlay" id="agent-modal">
  <div class="modal">
    <h2>Mon compte <span class="close" onclick="closeModal('agent-modal')">✕</span></h2>
    <div id="agent-list" style="margin-bottom:16px"></div>
    <hr style="border-color:var(--border);margin:16px 0">
    <div style="font-size:13px;font-weight:600;margin-bottom:10px">📅 Date de début de carrière (SPF Justice)</div>
    <div class="form-row">
      <div class="form-group">
        <input type="date" id="acc-career" max="2025-12-31">
        <div class="form-note">Sert au calcul du capital maladie (21j × années de service)</div>
      </div>
      <div class="form-group"><label>&nbsp;</label><button class="btn btn-primary" onclick="saveCareer()">Enregistrer</button></div>
    </div>
    <hr style="border-color:var(--border);margin:16px 0">
    <div style="font-size:13px;font-weight:600;margin-bottom:10px">🪪 Numéro de matricule (SPF Justice)</div>
    <div class="form-row">
      <div class="form-group">
        <input id="acc-matricule" inputmode="numeric" maxlength="10" placeholder="ex. 083734">
        <div class="form-note">Sert à retrouver VOTRE fiche dans le PDF « Fiche de congé » importé (onglet Fiche RH)</div>
      </div>
      <div class="form-group"><label>&nbsp;</label><button class="btn btn-primary" onclick="saveMatricule()">Enregistrer</button></div>
    </div>
    <hr style="border-color:var(--border);margin:16px 0">
    <div style="font-size:13px;font-weight:600;margin-bottom:10px">🔒 Changer mon code PIN</div>
    <div class="form-row">
      <div class="form-group"><label>Nouveau PIN (4 chiffres min.)</label><input id="acc-pin" type="password" inputmode="numeric" maxlength="20" placeholder="••••"></div>
      <div class="form-group"><label>&nbsp;</label><button class="btn btn-primary" onclick="changePin()">Mettre à jour</button></div>
    </div>
    <hr style="border-color:var(--border);margin:16px 0">
    <div style="font-size:13px;font-weight:600;margin-bottom:8px">🔗 Liaison MEDEX Manager</div>
    <div id="acc-medex" style="font-size:12px;color:var(--muted);margin-bottom:6px">Chargement…</div>
    <hr style="border-color:var(--border);margin:16px 0">
    <div style="font-size:13px;font-weight:600;margin-bottom:8px">🔗 Google Agenda</div>
    <div id="acc-google" style="font-size:12px;color:var(--muted)">Chargement…</div>
    <div id="acc-version" style="font-size:11px;color:var(--muted);text-align:center;margin-top:14px"></div>
    <div class="modal-footer" style="justify-content:space-between">
      <button class="btn btn-danger btn-sm" onclick="deleteMyAccount()" title="Supprime définitivement ton compte et toutes tes données">🗑 Supprimer mon compte</button>
      <div style="display:flex;gap:8px">
        <button class="btn" onclick="closeModal('agent-modal')" style="background:var(--card2)">Fermer</button>
        <button class="btn btn-primary" onclick="doLogout()" style="background:#dc2626">⎋ Déconnexion</button>
      </div>
    </div>
  </div>
</div>

<!-- MODAL JOUR (detail) -->
<div class="modal-overlay" id="day-modal">
  <div class="modal">
    <div class="dm-nav">
      <button class="dm-nav-arrow" id="dm-prev">&#8592;</button>
      <div class="dm-date-title">
        <div class="dm-weekday" id="dm-weekday"></div>
        <div class="dm-main-date" id="dm-maindate"></div>
      </div>
      <div style="display:flex;align-items:center;gap:8px">
        <button class="dm-nav-arrow" id="dm-next">&#8594;</button>
        <span class="close" onclick="closeModal('day-modal')" style="margin-left:6px;opacity:.5;cursor:pointer;font-size:20px">✕</span>
      </div>
    </div>
    <div class="dm-body">
      <div id="dm-remark-alert" style="display:none"></div>
      <div class="dm-top">
        <div class="dm-shift-block" id="dm-shift-block"></div>
        <div class="dm-week-strip" id="dm-week-strip"></div>
      </div>
      <div class="dm-events-section" id="dm-events"></div>
      <div class="dm-events-section" id="dm-echanges"></div>
    </div>
    <div class="dm-shift-override">
      <div class="dm-sec-label">🔄 Changer le poste</div>
      <div class="shift-btn-group" id="dm-shift-btns">
        <button class="shift-btn sb-matin" id="sb-M" onclick="setShiftOverride('M')">🌅 MATIN</button>
        <button class="shift-btn sb-soir" id="sb-S" onclick="setShiftOverride('S')">🌆 SOIR</button>
        <button class="shift-btn sb-nuit" id="sb-N" onclick="setShiftOverride('N')">🌙 NUIT</button>
        <button class="shift-btn sb-h12" id="sb-12H" onclick="setShiftOverride('12H')">🕛 12H</button>
        <button class="shift-btn sb-h08" id="sb-08H" onclick="setShiftOverride('08H')">🕗 08H</button>
        <button class="shift-btn sb-repos" id="sb-R" onclick="setShiftOverride('R')">🛌 REPOS</button>
        <button class="shift-btn sb-greve" id="sb-GREVE" onclick="toggleGreve()" title="Journée de grève : absence, comptée en vert, jamais comme un jour presté">📢 GRÈVE</button>
        <button class="shift-btn sb-reset" id="sb-reset" onclick="resetShiftOverride()" title="Restaurer le poste original du cycle">↩ Original</button>
      </div>
      <select id="sb-decale" onchange="if(this.value)setShiftOverride(this.value)" title="Horaire décalé : shift de 8h, la fin est calculée automatiquement (nuit = 22h-06h30 via NUIT)" style="margin-top:8px;width:100%;padding:8px;border:2px solid var(--border);border-radius:8px;background:var(--card2);color:var(--text);font-weight:700;font-size:13px;cursor:pointer">
        <option value="">🕐 Horaire décalé (shift 8h) — choisir l'heure de début…</option>
      </select>
    </div>
    <div class="dm-remark-section">
      <div class="dm-remark-label">
        <span>📝 Remarque personnelle</span>
        <button class="dm-remark-save" onclick="saveDayRemark()">Enregistrer</button>
      </div>
      <textarea id="dm-remark-area" placeholder="Ajouter une note pour ce jour..."></textarea>
    </div>
    <div class="dm-footer">
      <button class="btn" onclick="closeModal('day-modal')" style="background:var(--card2)">Fermer</button>
      <button class="btn btn-primary" onclick="openLeaveFromDay()">+ Ajouter congé</button>
    </div>
  </div>
</div>

<!-- MODAL ÉCHANGE DE SERVICE -->
<div class="modal-overlay" id="repay-modal">
  <div class="modal" style="width:420px">
    <h2>Jour rendu <span class="close" onclick="closeModal('repay-modal')">✕</span></h2>
    <div class="form-row">
      <div class="form-group"><label>Date du jour rendu / remboursé</label><input type="date" id="rp-date"></div>
      <div class="form-group"><label>Poste</label>
        <select id="rp-poste"><option value="R">🟢 Repos (R)</option><option value="">— Non précisé</option>
          <option value="M">🔴 Matin (M)</option><option value="S">🟠 Soir (S)</option></select></div>
    </div>
    <label id="rp-cal-row" style="display:flex;gap:8px;align-items:center;font-size:12px;margin-bottom:12px"><input type="checkbox" id="rp-apply-cal" checked style="width:auto;flex:none;margin:0"> Mettre ce jour en repos dans mon calendrier</label>
    <div class="modal-footer">
      <button class="btn" style="background:var(--card2);color:var(--muted)" onclick="closeModal('repay-modal')">Annuler</button>
      <button class="btn btn-primary" onclick="confirmRepay()">Enregistrer</button>
    </div>
  </div>
</div>

<div class="modal-overlay" id="exchange-modal">
  <div class="modal" style="width:480px">
    <h2>Échange de service <span class="close" onclick="closeModal('exchange-modal')">✕</span></h2>
    <div class="form-group">
      <label>Type d'échange</label>
      <select id="ex-type" onchange="onExTypeChange()">
        <option value="collegue">Échange avec un collègue</option>
        <option value="hierarchie">Demande du planning (travail sur un jour non prévu)</option>
      </select>
    </div>
    <div id="ex-collegue-section">
      <div class="form-row">
        <div class="form-group">
          <label>Sens</label>
          <select id="ex-direction">
            <option value="donne">↗ J'ai travaillé POUR lui/elle</option>
            <option value="recu">↙ Il/elle a travaillé POUR moi</option>
          </select>
        </div>
        <div class="form-group">
          <label>Nom du collègue</label>
          <input type="text" id="ex-colleague" placeholder="Ex: Jean Dupont">
        </div>
      </div>
    </div>
    <div class="form-row">
      <div class="form-group">
        <label>Date du service échangé</label>
        <input type="date" id="ex-date-service" onchange="onExDateChange()">
      </div>
      <div class="form-group">
        <label>Poste ce jour-là</label>
        <select id="ex-poste-service">
          <option value="M">🔴 Matin (M)</option>
          <option value="S">🟠 Soir (S)</option>
          <option value="N">🌙 Nuit (N)</option>
          <option value="R">🟢 Repos (R)</option>
          <option value="">— Non précisé</option>
        </select>
      </div>
    </div>
    <div id="ex-hier-section" style="display:none;margin-bottom:12px">
      <div id="ex-prevu-hint" style="font-size:12px;padding:8px 10px;border-radius:8px;background:var(--card2);color:var(--muted);margin-bottom:8px"></div>
      <label style="display:flex;gap:8px;align-items:center;font-size:12px;margin-bottom:6px"><input type="checkbox" id="ex-a-rendre" checked style="width:auto;flex:none;margin:0"> Jour à me rendre par le planning (le plus rapidement possible)</label>
      <label style="display:flex;gap:8px;align-items:center;font-size:12px"><input type="checkbox" id="ex-apply-cal" checked style="width:auto;flex:none;margin:0"> Mettre mon calendrier à jour (poste presté ce jour-là)</label>
    </div>
    <div class="form-row">
      <div class="form-group">
        <label>Date de remboursement <span style="color:var(--muted)">(si déjà connu)</span></label>
        <input type="date" id="ex-date-remb">
      </div>
      <div class="form-group">
        <label>Poste remboursement</label>
        <select id="ex-poste-remb">
          <option value="">— Non précisé</option>
          <option value="M">🔴 Matin (M)</option>
          <option value="S">🟠 Soir (S)</option>
          <option value="R">🟢 Repos (R)</option>
        </select>
      </div>
    </div>
    <div class="form-group">
      <label>Note / motif</label>
      <input type="text" id="ex-note" placeholder="Ex: urgence, accord verbal avec chef...">
    </div>
    <div class="modal-footer">
      <button class="btn" style="background:var(--card2);color:var(--muted)" onclick="closeModal('exchange-modal')">Annuler</button>
      <button class="btn btn-primary" onclick="saveExchange()">Enregistrer</button>
    </div>
  </div>
</div>

<div class="modal-overlay" id="frh-analyse-modal">
  <div class="modal" style="width:560px">
    <h2>Vérification de l'import <span class="close" onclick="closeModal('frh-analyse-modal')">✕</span></h2>
    <div id="frh-analyse-body" style="font-size:13px;line-height:1.6"></div>
    <div class="modal-footer">
      <button class="btn btn-primary" onclick="closeModal('frh-analyse-modal')">Fermer</button>
    </div>
  </div>
</div>

<div id="toast"></div>
<div id="medex-banner" style="display:none;position:fixed;bottom:10px;left:50%;transform:translateX(-50%);z-index:9000;background:#92400e;color:#fff;padding:8px 14px;border-radius:10px;font-size:12px;max-width:92vw"></div>

<script>
let curYear  = new Date().getFullYear();
let curMonth = new Date().getMonth() + 1;
let curAgent = '';
let curTeamOffset = null;  // offset actif (0-49) — null = aucune équipe sélectionnée
let _allAgents = {};  // cache de tous les agents (toutes équipes)
let curView  = 'calendar';
let catalog  = {};
let selDay   = null;
let viewBase = false;   // true = masque le 4/5, affiche le planning de base
let curWeekStart = null;   // Date (lundi) — semaine affichée en mode mobile
let mobileWeekMode = false; // true = vue semaine sur mobile
const MN = ['Janvier','Février','Mars','Avril','Mai','Juin','Juillet','Août','Septembre','Octobre','Novembre','Décembre'];

// ── HELPERS SEMAINE ──
function isMobile() { return window.innerWidth <= 640; }
function getMondayOf(d) {
  const r = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const wd = r.getDay();
  r.setDate(r.getDate() - (wd === 0 ? 6 : wd - 1));
  return r;
}
function toDateStr(d) {
  return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
}

// ── INIT ──
async function init() {
  mobileWeekMode = isMobile();
  catalog = await fetch('/api/leaves_catalog').then(r=>r.json());
  populateCatalog();
  await loadAgents();   // ne renvoie QUE l'agent connecté -> curAgent = soi
  chargerMedex();       // liaison MEDEX (calendrier commun) : état + bandeau
  ensureBirthDate();    // date de naissance manquante (anciens comptes) : demandée
  majBadgeEchanges(true); // jours à rendre par le planning : pastille + alerte
  // Mode mono-agent : masquer la sélection d'équipe et d'agent (un agent ne voit que lui)
  ['team-btns','mobile-team-bar','mobile-agent-bar','team-section-label'].forEach(id=>{
    const e=document.getElementById(id); if(e) e.style.display='none';
  });
  const aSec=document.querySelector('.agent-section'); if(aSec) aSec.style.display='none';
  showView('calendar');
  gotoToday();
  initSwipe();
  window.addEventListener('resize', ()=>{
    if(!isMobile() && mobileWeekMode){ mobileWeekMode=false; showView('calendar'); }
    updateWeekToggleBtn();
  });
}

function populateCatalog() {
  const sel = document.getElementById('leave-code');
  const cats = {};
  Object.entries(catalog).forEach(([k,v])=>{
    if(!cats[v.category]) cats[v.category]=[];
    cats[v.category].push([k,v]);
  });
  Object.entries(cats).forEach(([cat,items])=>{
    const og = document.createElement('optgroup');
    og.label = cat;
    items.forEach(([k,v])=>{
      const o = document.createElement('option');
      o.value=k; o.textContent=`${v.label}${v.days?' ('+v.days+'j)':''}`;
      og.appendChild(o);
    });
    sel.appendChild(og);
  });
  onLeaveCodeChange();
}

function onLeaveCodeChange() {
  const code = document.getElementById('leave-code').value;
  const info = catalog[code];
  const el   = document.getElementById('leave-note');
  if(info && info.note) el.textContent = '📌 '+info.note;
  else el.textContent = '';
}

// ── AGENTS ──
function _applyTeamFilter(offset, autoSelect = true) {
  // Filtre le dropdown agent sur l'équipe (offset) ou tous si offset=null
  // autoSelect=true : sélectionne le 1er agent si aucun agent courant n'est dans l'équipe
  // autoSelect=false : vide la sélection (bouton équipe = vue planning brut)
  const sel  = document.getElementById('agent-select');
  const selM = document.getElementById('agent-select-mobile');
  const prev = curAgent || sel.value || '';
  const agents = offset !== null
    ? Object.fromEntries(Object.entries(_allAgents).filter(([,a]) => a.team_offset === offset))
    : _allAgents;
  [sel, selM].forEach(s => {
    s.innerHTML = '<option value="">— Sélectionner —</option>';
    Object.entries(agents).forEach(([id,a]) => {
      const o = document.createElement('option');
      o.value = id; o.textContent = a.name; s.appendChild(o);
    });
    if(prev && agents[prev]) s.value = autoSelect ? prev : '';
    else if(autoSelect && Object.keys(agents).length > 0) s.value = Object.keys(agents)[0];
    else s.value = '';
  });
  curAgent = sel.value;
}

async function loadAgents() {
  _allAgents = await fetch('/api/agents').then(r=>r.json());
  // Remplir le dropdown filtré par équipe si une équipe est déjà active
  _applyTeamFilter(curTeamOffset);
  curAgent = document.getElementById('agent-select').value;
  updateAgentInfo(_allAgents);
  renderAgentList(_allAgents);
  if(curAgent && _allAgents[curAgent]) {
    // Synchroniser le bouton équipe avec l'agent actif
    const agentOffset = _allAgents[curAgent].team_offset;
    curTeamOffset = agentOffset;
    document.querySelectorAll('.team-btn').forEach(b => {
      b.classList.toggle('active', parseInt(b.dataset.offset) === agentOffset);
    });
    const t = OFFSET_TO_TEAM[agentOffset];
    document.getElementById('view-title').textContent = t ? `Équipe ${t} — Calendrier` : 'Calendrier';
    refresh();
    const btnGcal = document.getElementById('btn-gcal');
    if(btnGcal) btnGcal.style.display = '';
  } else if(curTeamOffset !== null) {
    refresh();
  }
}

function onAgentChangeMobile() {
  const selM = document.getElementById('agent-select-mobile');
  document.getElementById('agent-select').value = selM.value;
  onAgentChange();
}

function toggleMobilePanel() {
  const rp = document.getElementById('right-panel');
  rp.classList.toggle('panel-open');
  document.getElementById('btn-panel-mobile').classList.toggle('active', rp.classList.contains('panel-open'));
}

async function syncGoogleCal() {
  if(!curAgent) return;
  const ok = confirm('Ceci va vider le calendrier Google "Horaire Prison" puis le réécrire '
    + 'avec votre horaire actuel (1 mois passé + 4 mois à venir). Votre agenda personnel '
    + 'n\'est jamais modifié. Continuer ?');
  if(!ok) return;
  const btns  = [document.getElementById('btn-gcal')].filter(Boolean);
  const infos = [document.getElementById('gcal-info'), document.getElementById('gcal-info-acc')].filter(Boolean);
  const setInfo = txt => infos.forEach(el => { el.style.display = 'block'; el.textContent = txt; });
  setInfo('Synchronisation en cours…');
  btns.forEach(b => b.disabled = true);
  try {
    const r = await fetch('/api/google/sync', {method:'POST'});
    const body = await r.json().catch(()=>({}));
    if(!r.ok){
      if(/connect/i.test(body.error||'')){
        setInfo('Non connecté à Google Agenda.');
        toast('Connectez d\'abord votre compte Google (⚙ Mon compte → Google Agenda)','error');
      } else {
        setInfo('Erreur : ' + (body.error || 'inconnue'));
        toast('Échec de la synchronisation','error');
      }
      return;
    }
    setInfo(`✅ Synchronisé : ${body.created} événement(s) écrit(s) `
      + `(${body.deleted} ancien(s) supprimé(s)).`);
    toast('Google Agenda synchronisé ✅','ok');
  } catch(e) {
    setInfo('Erreur réseau.');
    toast('Échec de la synchronisation','error');
  } finally {
    btns.forEach(b => b.disabled = false);
  }
}

const WD_FR=['Lundi','Mardi','Mercredi','Jeudi','Vendredi'];
const WD_SHORT=['Lun','Mar','Mer','Jeu','Ven'];
const OFFSET_TO_TEAM={0:4,7:8,14:1,21:5,28:2,35:6,42:3,49:7};
function teamLabel(offset){const t=OFFSET_TO_TEAM[offset];return t?`Équipe ${t}`:`Offset ${offset}j`;}

function updateAgentInfo(agents) {
  const el = document.getElementById('agent-info');
  if(!curAgent || !agents[curAgent]) { el.textContent=''; return; }
  const a = agents[curAgent];
  let age_str = '';
  if(a.birth_date) {
    age_str = `${ageExact(a.birth_date)} ans`;
  } else if(a.age) age_str = `${a.age} ans`;
  let info = age_str ? `${age_str} | ` : '';
  info += teamLabel(a.team_offset);
  if(a.regime_4_5 != null) info += ` | 4/5 ${WD_SHORT[a.regime_4_5]}`;
  const WR_SHORT={fixe_M:'Fixe Matin',fixe_S:'Fixe Soir',fixe_N:'Fixe Nuit',mi_temps:'Mi-temps'};
  if(a.work_regime) info += ` | ${WR_SHORT[a.work_regime]||a.work_regime}`;
  el.textContent = info;
  refresh45UI(a.regime_4_5);
  fillWorkRegime(a);
}

// ── RÉGIME DE TRAVAIL (fixe M/S/N, mi-temps 1j/2) ──
const WR_LABELS={
  fixe_M:'Fixe Matin (06:00-14:00 — repos R/36/38 de la grille conservés)',
  fixe_S:'Fixe Soir (14:00-22:00 — repos R/36/38 de la grille conservés)',
  fixe_N:'Fixe Nuit (22:00-06:30 — repos R/36/38 de la grille conservés)',
  mi_temps:'Mi-temps : 1 jour travaillé / 1 jour repos'
};
function onWorkRegimeChange(){
  const v=document.getElementById('wr-select').value;
  document.getElementById('wr-mitemps').style.display = v==='mi_temps' ? 'flex' : 'none';
}
function fillWorkRegime(a){
  const sel=document.getElementById('wr-select'); if(!sel) return;
  sel.value=a.work_regime||'';
  const anc=document.getElementById('wr-anchor'); if(anc) anc.value=a.mi_temps_anchor||'';
  const sh=document.getElementById('wr-shift'); if(sh) sh.value=a.mi_temps_shift||'';
  onWorkRegimeChange();
  const lbl=document.getElementById('wr-label');
  if(lbl){
    if(a.work_regime){
      let t='Régime actif : '+(WR_LABELS[a.work_regime]||a.work_regime);
      if(a.work_regime==='mi_temps'&&a.mi_temps_anchor) t+=' — 1er jour travaillé : '+a.mi_temps_anchor;
      if(a.work_regime==='mi_temps') t+=' — poste : '+({M:'Matin',S:'Soir',N:'Nuit'}[a.mi_temps_shift]||'selon cycle');
      lbl.textContent=t;
    } else lbl.textContent="Régime actuel : cycle d'équipe.";
  }
  // Interaction 4/5 <-> régime : le régime personnalisé suspend le 4/5 -> le dire clairement
  const c45=document.getElementById('card-45');
  const _mt = a.work_regime==='mi_temps';
  if(c45) c45.style.opacity = _mt ? .5 : 1;
  if(a.regime_4_5 != null){
    const l45=document.getElementById('label-45');
    if(l45) l45.textContent = _mt
      ? "⚠ 4/5 suspendu : le mi-temps est actif (incompatible). Repassez sur « Cycle d'équipe » ou un service fixe pour le réactiver."
      : (a.work_regime
          ? `Jour actif : ${WD_FR[a.regime_4_5]} — cumulé avec votre service fixe (repos de la grille décalés comme pour tout agent).`
          : `Jour actif : ${WD_FR[a.regime_4_5]} — le 36/38 de la semaine est absorbé automatiquement.`);
  }
}
async function saveWorkRegime(){
  if(!curAgent){ toast('Sélectionnez un agent','error'); return; }
  const v=document.getElementById('wr-select').value;
  if(v==='mi_temps' && document.querySelector('.btn-45.active')){
    if(!confirm("Le mi-temps remplace le cycle d'équipe ET suspend votre 4/5 tant qu'il est actif. Continuer ?")) return;
  }
  const body={work_regime:v||null};
  if(v==='mi_temps'){
    const a=document.getElementById('wr-anchor').value;
    if(!a){ toast('Choisissez le premier jour travaillé','error'); return; }
    body.mi_temps_anchor=a;
    body.mi_temps_shift=document.getElementById('wr-shift').value||null;
  }
  const r=await fetch('/api/agents/'+curAgent,{
    method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const j=await r.json();
  if(r.ok){
    toast('Régime de travail enregistré','ok');
    fillWorkRegime(j.agent);
    const ags=await fetch('/api/agents').then(x=>x.json());
    updateAgentInfo(ags);
    renderCalendar();
  } else toast(j.error||'Erreur','error');
}

function refresh45UI(wd) {
  document.querySelectorAll('.btn-45').forEach(b=>{
    b.classList.toggle('active', wd != null && parseInt(b.dataset.wd)===wd);
  });
  const lbl = document.getElementById('label-45');
  if(lbl) lbl.textContent = wd != null
    ? `Jour actif : ${WD_FR[wd]} — le 36/38 de la semaine est absorbé automatiquement.`
    : 'Aucun régime 4/5 actif.';
}

async function set45(wd) {
  if(!curAgent){ toast('Sélectionnez un agent','error'); return; }
  const _wr=document.getElementById('wr-select');
  if(wd!=null && _wr && _wr.value==='mi_temps'){
    if(!confirm("Le mi-temps est actif : le 4/5 ne s'appliquera que si vous repassez sur « Cycle d'équipe » ou un service fixe. Continuer ?")) return;
  }
  const r = await fetch(`/api/agents/${curAgent}`, {
    method:'PATCH',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({regime_4_5: wd})
  });
  if(!r.ok){ toast('Erreur mise à jour 4/5','error'); return; }
  const data = await r.json();
  const newWd = data.agent.regime_4_5;
  // Quand on change le jour 4/5, on revient à la vue 4/5
  if(viewBase){ viewBase=false; _applyBaseToggleUI(); }
  refresh45UI(newWd);
  const agents = await fetch('/api/agents').then(r=>r.json());
  updateAgentInfo(agents);
  toast(wd != null ? `4/5 activé le ${WD_FR[wd]}` : '4/5 désactivé');
  renderCalendar();
}

function toggleBase() {
  viewBase = !viewBase;
  _applyBaseToggleUI();
  renderCalendar();
}

function _applyBaseToggleUI() {
  const btn  = document.getElementById('btn-toggle-base');
  const ban  = document.getElementById('base-banner');
  if(viewBase) {
    if(btn){ btn.textContent='Voir 4/5'; btn.style.background='rgba(249,115,22,.25)'; btn.style.color='#fdba74'; btn.style.border='1px solid #fb923c'; }
    if(ban){ ban.style.display='flex'; }
  } else {
    if(btn){ btn.textContent='Voir base'; btn.style.background=''; btn.style.color=''; btn.style.border=''; }
    if(ban){ ban.style.display='none'; }
  }
}

function onAgentChange() {
  curAgent = document.getElementById('agent-select').value;
  const selM = document.getElementById('agent-select-mobile');
  if(selM) selM.value = curAgent;
  viewBase = false;
  _applyBaseToggleUI();
  loadAgents();
}

function selectTeam(offset) {
  curTeamOffset = offset;
  viewBase = false;
  _applyBaseToggleUI();
  document.querySelectorAll('.team-btn').forEach(b => {
    b.classList.toggle('active', parseInt(b.dataset.offset) === offset);
  });
  const t = OFFSET_TO_TEAM[offset];
  document.getElementById('view-title').textContent = `Équipe ${t} — Calendrier`;
  // Filtrer le dropdown sur l'équipe SANS auto-sélectionner un agent
  // (le bouton équipe affiche le planning brut du PDF sans 4/5)
  _applyTeamFilter(offset, false);
  updateAgentInfo(_allAgents);
  curAgent = '';
  document.getElementById('agent-select').value = '';
  const selM = document.getElementById('agent-select-mobile');
  if(selM) selM.value = '';
  document.getElementById('agent-info').textContent = '';
  const aim = document.getElementById('agent-info-mobile');
  if(aim) aim.textContent = '';
  const ebar = document.getElementById('entitlements-bar');
  if(ebar) ebar.style.display = 'none';
  refresh();
}

const TEAM_OPTIONS = [{v:14,t:1},{v:28,t:2},{v:42,t:3},{v:0,t:4},{v:21,t:5},{v:35,t:6},{v:49,t:7},{v:7,t:8}];

function renderAgentList(agents) {
  const el = document.getElementById('agent-list');
  if(Object.keys(agents).length===0){el.innerHTML='<p style="color:var(--muted);font-size:12px">Aucun agent enregistré.</p>';return;}
  el.innerHTML = Object.entries(agents).map(([id,a])=>{
    let meta = id;
    if(a.birth_date) {
      meta += ` · ${ageExact(a.birth_date)} ans (né ${a.birth_date})`;
    } else if(a.age) meta += ` · ${a.age} ans`;
    if(a.career_start) meta += ` · carrière depuis ${a.career_start}`;
    const warn = !a.birth_date ? ' <span style="color:#fb923c;font-size:10px">⚠ Ajouter date naissance</span>' : '';
    const opts = TEAM_OPTIONS.map(o=>`<option value="${o.v}"${o.v===a.team_offset?' selected':''}>Équipe ${o.t}</option>`).join('');
    return `<div style="display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid var(--border)">
      <div style="flex:1;min-width:0">
        <div style="font-size:13px;font-weight:600">${a.name}${warn}</div>
        <div style="font-size:11px;color:var(--muted)">${meta}</div>
        <div style="margin-top:4px;display:flex;align-items:center;gap:6px">
          <select style="font-size:11px;padding:2px 4px;background:var(--card2);color:var(--fg);border:1px solid var(--border);border-radius:6px" onchange="changeTeam('${id}',this.value)">${opts}</select>
        </div>
      </div>
      <button class="btn btn-danger btn-sm" onclick="deleteAgent('${id}')" style="margin-left:8px">Suppr.</button>
    </div>`;
  }).join('');
}

async function changeTeam(aid, offset) {
  await fetch(`/api/agents/${aid}`,{method:'PATCH',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({team_offset:parseInt(offset)})});
  const agents = await fetch('/api/agents').then(r=>r.json());
  updateAgentInfo(agents);
  renderAgentList(agents);
  if(curAgent===aid){ toast(`Équipe mise à jour — ${teamLabel(parseInt(offset))}`); refresh(); }
}

async function addAgent() {
  const id    = document.getElementById('na-id').value.trim().toUpperCase();
  const name  = document.getElementById('na-name').value.trim();
  const birth = document.getElementById('na-birth').value;
  const career= document.getElementById('na-career').value;
  const offset= parseInt(document.getElementById('na-offset').value);
  const r45   = document.getElementById('na-45').value;
  if(!id || !name){ toast('ID et Nom obligatoires','error'); return; }
  if(!birth){ toast('Date de naissance obligatoire','error'); return; }
  await fetch('/api/agents',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({id, name, birth_date: birth, career_start: career||null,
                         offset, regime_4_5: r45===''?null:parseInt(r45)})});
  toast(`Agent ${name} ajouté`);
  await loadAgents();
  document.getElementById('na-id').value='';
  document.getElementById('na-name').value='';
  document.getElementById('na-birth').value='';
  document.getElementById('na-career').value='';
}

async function deleteAgent(id) {
  if(!confirm('Supprimer ce compte et toutes ses données ?')) return;
  await fetch(`/api/agents/${id}`,{method:'DELETE'});
  if(id===curAgent){ await fetch('/api/auth/logout',{method:'POST'}); location.reload(); return; }
  toast('Compte supprimé');
  await loadAgents();
}

// ── Mon compte ──
async function changePin(){
  const pin = document.getElementById('acc-pin').value.trim();
  if(pin.length < 4){ toast('PIN trop court (4 chiffres min.)','error'); return; }
  const r = await fetch(`/api/agents/${curAgent}`,{method:'PATCH',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify({pin})});
  if(r.ok){ toast('PIN mis à jour'); document.getElementById('acc-pin').value=''; }
  else toast('Erreur','error');
}
async function saveCareer(){
  const career = document.getElementById('acc-career').value || null;
  const r = await fetch(`/api/agents/${curAgent}`,{method:'PATCH',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify({career_start:career})});
  if(r.ok){ toast('Date de carrière enregistrée'); loadAgents(); }
  else toast('Erreur','error');
}
async function saveMatricule(){
  const matricule = document.getElementById('acc-matricule').value.trim();
  const r = await fetch(`/api/agents/${curAgent}`,{method:'PATCH',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify({matricule})});
  const j = await r.json().catch(()=>({}));
  if(r.ok){ toast(matricule?'Matricule enregistré':'Matricule effacé'); loadAgents(); }
  else toast(j.error||'Erreur','error');
}
async function deleteMyAccount(){
  if(!confirm('⚠️ Supprimer DÉFINITIVEMENT ton compte et toutes tes données ?')) return;
  if(!confirm('Dernière confirmation : cette action est irréversible.')) return;
  await fetch(`/api/agents/${curAgent}`,{method:'DELETE'});
  await fetch('/api/auth/logout',{method:'POST'});
  location.reload();
}

function printMonth() {
  if(!curAgent){ toast('Sélectionnez un agent avant d\'imprimer','error'); return; }
  window.open('/print/'+curAgent+'/'+curYear+'/'+curMonth, '_blank');
}

function openFicheAgent() {
  if(!curAgent){ toast('Sélectionnez un agent pour sa fiche personnelle','error'); return; }
  window.open('/fiche/agent/'+curAgent+'/'+curYear, '_blank');
}
function openFicheMois() {
  if(!curAgent){ toast('Sélectionnez un agent pour sa fiche mensuelle','error'); return; }
  window.open('/fiche/mois/'+curAgent+'/'+curYear+'/'+curMonth, '_blank');
}
function openFicheBlank() {
  const off = (curTeamOffset !== null) ? curTeamOffset : 0;
  window.open('/fiche/'+off+'/'+curYear, '_blank');
}

async function resetAllData() {
  if(!confirm('⚠️ ATTENTION : Cela supprime TOUTES les données (agents, congés, échanges, remarques).\n\nConfirmer pour remettre à zéro ?')) return;
  if(!confirm('Dernière confirmation : remettre vraiment tout à zéro ?')) return;
  const r = await fetch('/api/reset', {method:'POST'});
  if(r.ok){
    curAgent = '';
    toast('Toutes les données ont été supprimées', 'ok');
    closeModal('agent-modal');
    loadAgents();
    renderCalendar();
  } else toast('Erreur','error');
}

// ── NAVIGATION ──
function gotoToday() {
  const now = new Date();
  curYear=now.getFullYear(); curMonth=now.getMonth()+1;
  curWeekStart = getMondayOf(now);
  refresh();
}
function prevPeriod() {
  if(curView==='calendar' && isMobile() && mobileWeekMode){
    curWeekStart = new Date(curWeekStart); curWeekStart.setDate(curWeekStart.getDate()-7);
  } else if(curView==='calendar'){ if(--curMonth<1){curMonth=12;curYear--;} }
  else curYear--;
  refresh();
}
function nextPeriod() {
  if(curView==='calendar' && isMobile() && mobileWeekMode){
    curWeekStart = new Date(curWeekStart); curWeekStart.setDate(curWeekStart.getDate()+7);
  } else if(curView==='calendar'){ if(++curMonth>12){curMonth=1;curYear++;} }
  else curYear++;
  refresh();
}
function showView(v) {
  curView=v;
  const calMobile = v==='calendar' && isMobile() && mobileWeekMode;
  document.getElementById('content').style.display           = (v==='calendar' && !calMobile) ? 'grid' : 'none';
  document.getElementById('week-view').classList.toggle('wv-active', calMobile);
  document.getElementById('annual-content').style.display    = v==='annuel'    ? 'block' : 'none';
  document.getElementById('exchanges-content').style.display = v==='exchanges' ? 'block' : 'none';
  document.getElementById('ficherh-content').style.display   = v==='ficherh'   ? 'block' : 'none';
  document.getElementById('heures-content').style.display    = v==='heures'    ? 'block' : 'none';
  const titles={calendar:'Calendrier',annuel:'Vue annuelle',exchanges:'Échanges de service',ficherh:'Fiche RH',heures:'Heures reprises'};
  document.getElementById('view-title').textContent = titles[v]||v;
  document.querySelectorAll('.nav-btn').forEach((b,i)=>{
    b.classList.toggle('active',
      (i===0&&v==='calendar')||(i===1&&v==='annuel')||(i===2&&v==='exchanges')||(i===3&&v==='ficherh')||(i===4&&v==='heures'));
  });
  refresh();
}
function refresh() {
  if(curView==='calendar'){
    if(isMobile() && mobileWeekMode) renderWeekView();
    else renderCalendar();
  } else if(curView==='annuel') renderAnnual();
  else if(curView==='exchanges') renderExchanges();
  else if(curView==='ficherh') renderFicheRH();
  else if(curView==='heures') renderHeures();
  updateWeekToggleBtn();
}

// ── TOGGLE SEMAINE/MOIS ──
function toggleWeekMode() {
  mobileWeekMode = !mobileWeekMode;
  if(mobileWeekMode && !curWeekStart) curWeekStart = getMondayOf(new Date());
  showView('calendar');
}
function updateWeekToggleBtn() {
  const btn = document.getElementById('btn-week-toggle');
  if(!btn) return;
  btn.textContent = mobileWeekMode ? '📅 Mois' : '📋 Semaine';
}

// ── SWIPE SEMAINE ──
function initSwipe() {
  let sx=0, sy=0;
  const el = document.getElementById('week-view');
  el.addEventListener('touchstart', e=>{ sx=e.touches[0].clientX; sy=e.touches[0].clientY; },{passive:true});
  el.addEventListener('touchend', e=>{
    const dx = e.changedTouches[0].clientX - sx;
    const dy = e.changedTouches[0].clientY - sy;
    if(Math.abs(dx) > 55 && Math.abs(dx) > Math.abs(dy)*1.5){
      if(dx < 0) nextPeriod(); else prevPeriod();
    }
  },{passive:true});
}

// ── VUE SEMAINE ──
const WV_DOW  = ['Lun','Mar','Mer','Jeu','Ven','Sam','Dim'];
const WV_MON  = ['jan','fév','mar','avr','mai','jun','jul','aoû','sep','oct','nov','déc'];
const WV_MONL = ['Janvier','Février','Mars','Avril','Mai','Juin','Juillet','Août','Septembre','Octobre','Novembre','Décembre'];

async function renderWeekView() {
  if(!curWeekStart) curWeekStart = getMondayOf(new Date());
  const wv = document.getElementById('week-view');

  // Label période
  const endDate = new Date(curWeekStart); endDate.setDate(endDate.getDate()+6);
  const sL = `${curWeekStart.getDate()} ${WV_MON[curWeekStart.getMonth()]}`;
  const eL = `${endDate.getDate()} ${WV_MON[endDate.getMonth()]} ${endDate.getFullYear()}`;
  document.getElementById('period-label').textContent = `${sL} – ${eL}`;

  if(!curAgent && curTeamOffset === null){
    wv.innerHTML='<div class="wv-empty">Sélectionner une équipe pour voir la semaine</div>';
    return;
  }

  // 7 dates de la semaine
  const dates = [];
  for(let i=0;i<7;i++){
    const d = new Date(curWeekStart); d.setDate(d.getDate()+i);
    dates.push(toDateStr(d));
  }

  // Fetch jours + soldes en parallèle
  const yr = curWeekStart.getFullYear();
  const dayUrl = dt => curAgent
    ? `/api/day/${curAgent}/${dt}`
    : `/api/day/team/${curTeamOffset}/${dt}`;
  const [days, bal] = await Promise.all([
    Promise.all(dates.map(dt=>
      fetch(dayUrl(dt)).then(r=>r.json()).catch(()=>null)
    )),
    curAgent ? fetch(`/api/balance/${curAgent}/${yr}`).then(r=>r.json()).catch(()=>null) : Promise.resolve(null),
  ]);

  // ── Mini barre de soldes ──
  let balHtml = '';
  if(bal && !bal.error){
    const v=bal.vacances, m=bal.maladie;
    const vC=v.solde<=5?'var(--red)':v.solde<=8?'var(--orange)':'var(--green)';
    const mC=m.solde<21?'var(--red)':m.solde<63?'var(--orange)':'var(--green)';
    // Compter les postes de la semaine
    let nM=0,nS=0,nR=0;
    days.forEach(d=>{ if(!d)return; const b=(viewBase&&d.code==='4/5')?d.base:d.base; if(d.code&&d.code!=='4/5'&&d.code!=='REPOS-R'&&d.code!=='REPOS-38'){nR++;}else if(b==='M')nM++;else if(b==='S')nS++;else nR++;});
    balHtml = `<div id="wv-balance">
      <div class="wvb-item">
        <div class="wvb-lbl">🏖 Vacances</div>
        <div class="wvb-val" style="color:${vC}">${v.solde}</div>
        <div class="wvb-sub">j restants / ${v.droit}j</div>
      </div>
      <div class="wvb-item">
        <div class="wvb-lbl">🏥 Maladie</div>
        <div class="wvb-val" style="color:${mC}">${m.solde}</div>
        <div class="wvb-sub">j restants</div>
      </div>
      <div class="wvb-item">
        <div class="wvb-lbl">📅 Cette sem.</div>
        <div class="wvb-val" style="font-size:13px;margin-top:3px;color:var(--text)">
          ${nM?`<span style="color:#fca5a5">${nM}M</span> `:''}${nS?`<span style="color:#fdba74">${nS}S</span> `:''}${nR?`<span style="color:#86efac">${nR}R</span>`:''}
        </div>
        <button class="wvb-action" onclick="openLeaveModal()">+ Congé</button>
      </div>
    </div>`;
  }

  // ── Cartes jours ──
  const todayStr = toDateStr(new Date());
  let cardsHtml = '';

  days.forEach((day, i) => {
    if(!day || day.error) return;
    const dt = dates[i];
    const dn = parseInt(dt.slice(8,10),10);
    const mo = parseInt(dt.slice(5,7),10)-1;
    const isToday = dt===todayStr;

    const code = (viewBase && day.code==='4/5') ? null : day.code;
    const base = day.base;
    let bCls='b-green', cCls='c-green', pCls='p-green', pillTxt='Repos', reasonTxt='', hours='';

    if(code==='FERIE'||code==='PONT'){
      bCls='b-blue'; cCls='c-blue'; pCls='p-blue';
      const _sp={M:'Matin',S:'Soir',N:'Nuit',R:'Repos','36':'36h','38':'38h'};
      pillTxt=_sp[base]||'Repos';
      reasonTxt=(code==='PONT'?'Pont — ':'Jour férié — ')+(day.label||'');
      hours=day.shift_hours||'';
    } else if(code==='4/5'){
      bCls='b-green'; cCls='c-green'; pCls='p-green'; pillTxt='4/5'; reasonTxt='Régime 4/5';
    } else if(code==='REPOS-R'||code==='REPOS-38'){
      bCls='b-green'; cCls='c-green'; pCls='p-green'; pillTxt='Repos';
      reasonTxt=code==='REPOS-38'?'38h décalé':'Repos décalé';
    } else if(code){
      const pend=day.event_status==='demande';
      bCls=pend?'b-amber':'b-green'; cCls=pend?'c-amber':'c-green'; pCls=pend?'p-amber':'p-green';
      const sh=day.label_short||day.label||code;
      pillTxt=(pend?'⏳ ':'')+sh;   // ex: "Maladie", "Congé", "⏳ Congé"
      reasonTxt='';
    } else if(base==='M'){
      bCls='b-red'; cCls='c-red'; pCls='p-red'; pillTxt='Matin'; hours=day.shift_hours||'06:00 – 14:00';
    } else if(base==='S'){
      bCls='b-orange'; cCls='c-orange'; pCls='p-orange'; pillTxt='Soir'; hours=day.shift_hours||'14:00 – 22:00';
    } else if(base==='12H'){
      bCls='b-violet'; cCls='c-violet'; pCls='p-violet'; pillTxt='12H'; hours=day.shift_hours||'07:00 – 19:00';
    } else if(base==='08H'){
      bCls='b-teal'; cCls='c-teal'; pCls='p-teal'; pillTxt='08H'; hours=day.shift_hours||'08:00 – 16:00';
    } else if(base==='N'){
      bCls='b-indigo'; cCls='c-indigo'; pCls='p-indigo'; pillTxt='Nuit'; hours=day.shift_hours||'22:00 – 06:30';
    } else if(/^\d{1,2}H\d{2}$/.test(base)){
      bCls='b-teal'; cCls='c-teal'; pCls='p-teal'; pillTxt=base; hours=day.shift_hours||'';
    } else if(base==='36'||base==='38'){
      bCls='b-purple'; cCls='c-purple'; pCls='p-purple'; pillTxt='Repos '+base;
    }

    const todayCls = isToday ? 'wc-today' : '';
    const hasRem = day.remark && day.remark.trim();
    const remarkHtml = hasRem
      ? `<div class="wc-remark"><span class="remark-dot" style="flex-shrink:0"></span>${day.remark}</div>` : '';
    const remAttr = hasRem ? ` data-rem="${encodeURIComponent(day.remark)}"` : '';
    const pinHtml = hasRem ? '<span class="wc-pin">📌</span>' : '';

    cardsHtml += `<div class="week-card ${bCls} ${cCls} ${todayCls}" onclick="openDayModal('${dt}')"${remAttr}>
      ${pinHtml}
      <div class="wc-date">
        <div class="wc-dow">${WV_DOW[i]}</div>
        <div class="wc-num${isToday?' wc-num-today':''}">${dn}</div>
        <div class="wc-month">${WV_MON[mo]}</div>
      </div>
      <div class="wc-shift-col">
        <div class="wc-shift ${pCls}">${pillTxt}</div>
        ${hours?`<div class="wc-hours">${hours}</div>`:''}
      </div>
      <div class="wc-info">
        ${reasonTxt?`<div class="wc-reason">${reasonTxt}</div>`:''}
        ${remarkHtml}
      </div>
      <div class="wc-chevron">›</div>
    </div>`;
  });

  wv.innerHTML = balHtml + (cardsHtml || '<div class="wv-empty">Aucune donnée pour cette semaine</div>');
}

// ── CALENDAR ──
async function renderCalendar() {
  document.getElementById('period-label').textContent = `${MN[curMonth-1]} ${curYear}`;
  // Mode équipe sans agent
  if(!curAgent && curTeamOffset !== null) {
    const cal = await fetch(`/api/calendar/team/${curTeamOffset}/${curYear}/${curMonth}`).then(r=>r.json());
    renderGrid(cal);
    document.getElementById('entitlements-bar').style.display='none';
    return;
  }
  if(!curAgent){ clearCalendar(); document.getElementById('entitlements-bar').style.display='none'; return; }
  const [cal,bal,stats,ent] = await Promise.all([
    fetch(`/api/calendar/${curAgent}/${curYear}/${curMonth}`).then(r=>r.json()),
    fetch(`/api/balance/${curAgent}/${curYear}`).then(r=>r.json()),
    fetch(`/api/stats/${curAgent}/${curYear}`).then(r=>r.json()),
    fetch(`/api/entitlements/${curAgent}/${curYear}`).then(r=>r.json()),
  ]);
  renderGrid(cal);
  renderBalance(bal);
  renderMonthStats(stats[curMonth-1]);
  renderEntitlements(ent);
}

// ── ENTITLEMENTS ──
let _lastEnt = null;
let _entDetailsOpen = true;  // détails toujours ouverts par défaut

function toggleEntDetails() {
  _entDetailsOpen = !_entDetailsOpen;
  const btn = document.getElementById('btn-ent-details');
  const det = document.getElementById('ent-details');
  if(_entDetailsOpen && _lastEnt) {
    det.style.display = 'block';
    renderEntDetails(_lastEnt);
    if(btn){ btn.textContent = 'Réduire ▴'; btn.style.color='var(--text)'; }
  } else {
    det.style.display = 'none';
    if(btn){ btn.textContent = 'Détails ▾'; btn.style.color=''; }
  }
}

function renderEntitlements(ent) {
  _lastEnt = ent;
  const bar  = document.getElementById('entitlements-bar');
  const cont = document.getElementById('entitlements-content');
  const lbl  = document.getElementById('ent-year-label');
  const det  = document.getElementById('ent-details');
  if(!ent || ent.error){ bar.style.display='none'; return; }
  bar.style.display = 'block';
  lbl.textContent = `${ent.year} · ${ent.agent}`;

  const v   = ent.vacances;
  const m   = ent.maladie;
  const vPct = v.total>0 ? Math.min(Math.round(v.utilise/v.total*100),100) : 0;
  const vC   = v.solde<=5?'var(--red)':v.solde<=8?'var(--orange)':'var(--green)';

  // ── Pill vacances ──
  const vManualTag = v.manual ? ' <span style="color:var(--orange);font-weight:900">✎</span>' : '';
  const vNotSet = !v.manual && v.droit === 0;
  let vBody = '';
  if(vNotSet) {
    // Suggestion BOSA : droit indicatif, déjà proratisé si prestations réduites
    const sugg = (v.droit_auto != null)
      ? '<div style="font-size:10px;color:var(--accent);margin-top:2px">≈ ' + v.droit_auto + 'j selon BOSA'
        + (ent.regime ? ' (' + ent.regime + ' — proratisé)' : '') + '</div>'
      : '';
    vBody = '<div style="font-size:13px;color:var(--orange);font-weight:700;margin:4px 0">⚠ À définir</div>'
          + sugg
          + '<div style="font-size:10px;color:var(--muted)">' + v.utilise + 'j déjà pris</div>';
  } else {
    const reliqHtml = v.reliquat > 0
      ? ' + <span style="color:var(--accent)">' + v.reliquat + 'j reliquat</span> = ' + v.total + 'j total'
      : '';
    vBody = '<div style="display:flex;align-items:baseline;gap:4px">'
          + '<span style="font-size:24px;font-weight:900;color:' + vC + '">' + v.solde + '</span>'
          + '<span style="font-size:11px;color:var(--muted)">j restants</span></div>'
          + '<div style="height:3px;background:var(--border);border-radius:2px;margin:4px 0;overflow:hidden">'
          + '<div style="width:' + vPct + '%;height:100%;background:' + vC + ';border-radius:2px"></div></div>'
          + '<div style="font-size:10px;color:var(--muted)">' + v.droit + 'j droit' + reliqHtml + ' · ' + v.utilise + 'j pris</div>';
  }
  const vBtnColor = (vNotSet || v.manual) ? 'var(--orange)' : 'var(--accent)';
  const vBtnText  = vNotSet ? '⚡ Saisir quota' : (v.manual ? '🔧 Quota: ' + v.droit + 'j' : '✏ Quota: ' + v.droit + 'j');
  let html = '<div style="padding:10px 14px;border-right:1px solid var(--border);border-bottom:1px solid var(--border)">'
    + '<div style="font-size:10px;color:var(--muted);font-weight:700;margin-bottom:3px">🏖️ VACANCES ' + ent.year + vManualTag + '</div>'
    + vBody
    + '<div style="font-size:10px;margin-top:4px;display:flex;gap:8px;flex-wrap:wrap">'
    + '<span onclick="editReliquat()" style="cursor:pointer;color:var(--accent);text-decoration:underline">✏ Reliquat: ' + v.reliquat + 'j</span>'
    + '<span onclick="editCapitalVacances()" style="cursor:pointer;color:' + vBtnColor + ';font-weight:' + (vNotSet?'700':'400') + ';text-decoration:underline">' + vBtnText + '</span>'
    + '</div></div>';

  // ── Pill maladie capital ──
  if(m){
    const mPct = m.capital>0 ? Math.min(Math.round(m.utilise/m.capital*100),100) : 0;
    const mC   = m.solde < 21?'var(--red)':m.solde < 63?'var(--orange)':'var(--green)';
    const mNotSet = !m.manual && m.capital === 0;
    const mManTag = m.manual ? ' <span style="color:var(--orange);font-weight:900">✎</span>' : '';
    let mBody = '';
    if(mNotSet) {
      // Estimation indicative : BOSA réduit le capital pour prestations réduites
      // mais ne publie pas la formule -> à confirmer par le service du personnel.
      const suggM = (m.capital_auto != null)
        ? '<div style="font-size:10px;color:var(--accent);margin-top:2px">≈ ' + m.capital_auto + 'j estimés'
          + (ent.regime ? ' (' + ent.regime + ')' : '') + ' — à confirmer RH</div>'
        : '';
      mBody = '<div style="font-size:13px;color:var(--orange);font-weight:700;margin:4px 0">⚠ À définir</div>'
            + suggM
            + '<div style="font-size:10px;color:var(--muted)">' + m.utilise + 'j déjà pris</div>';
    } else {
      mBody = '<div style="display:flex;align-items:baseline;gap:4px">'
            + '<span style="font-size:24px;font-weight:900;color:' + mC + '">' + m.solde + '</span>'
            + '<span style="font-size:11px;color:var(--muted)">j restants / ' + m.capital + 'j</span></div>'
            + '<div style="height:3px;background:var(--border);border-radius:2px;margin:4px 0;overflow:hidden">'
            + '<div style="width:' + mPct + '%;height:100%;background:' + mC + ';border-radius:2px"></div></div>'
            + '<div style="font-size:10px;color:var(--muted)">' + m.utilise + 'j pris (toutes années)</div>';
    }
    const mBtnColor = (mNotSet || m.manual) ? 'var(--orange)' : 'var(--accent)';
    const mBtnText  = mNotSet ? '⚡ Saisir capital' : (m.manual ? '🔧 Capital: ' + m.capital + 'j' : '✏ Capital: ' + m.capital + 'j');
    html += '<div style="padding:10px 14px;border-right:1px solid var(--border);border-bottom:1px solid var(--border)">'
      + '<div style="font-size:10px;color:var(--muted);font-weight:700;margin-bottom:3px">🤒 CAP. MALADIE' + mManTag + '</div>'
      + mBody
      + '<div style="font-size:10px;margin-top:4px">'
      + '<span onclick="editCapitalMaladie()" style="cursor:pointer;color:' + mBtnColor + ';font-weight:' + (mNotSet?'700':'400') + ';text-decoration:underline">' + mBtnText + '</span>'
      + '</div></div>';
  }

  // ── Pill ancienneté ──
  if(m && m.service_months != null){
    const sy = Math.floor(m.service_months/12), smo = m.service_months%12;
    const nextCap = (Math.floor(m.service_months/12)+1)*21;
    html += `<div style="padding:10px 14px;border-right:1px solid var(--border);border-bottom:1px solid var(--border)">
      <div style="font-size:10px;color:var(--muted);font-weight:700;margin-bottom:3px">📅 ANCIENNETÉ</div>
      <div style="font-size:22px;font-weight:900;color:var(--text)">${sy}<span style="font-size:12px;color:var(--muted)">a</span> ${smo}<span style="font-size:12px;color:var(--muted)">m</span></div>
      <div style="font-size:10px;color:var(--muted);margin-top:4px">Prochain cap auto: ${nextCap}j</div>
    </div>`;
  }

  // ── Pill âge ──
  const ageTxt = ent.age_this_year !== undefined ? ent.age_this_year : '?';
  let nextBracketHtml = '';
  if(ent.next_bracket){
    const nb = ent.next_bracket;
    const d  = new Date(nb.date);
    const fmt = d.toLocaleDateString('fr-BE',{day:'numeric',month:'short'});
    nextBracketHtml = `<div style="font-size:9px;color:var(--accent);margin-top:3px">
      ▶ ${fmt}: ${nb.age} ans → ${nb.days}j (+${nb.delta}j)</div>`;
  }
  html += `<div style="padding:10px 14px;border-bottom:1px solid var(--border)">
    <div style="font-size:10px;color:var(--muted);font-weight:700;margin-bottom:3px">👤 ÂGE au 01/01/${ent.year}</div>
    <div style="font-size:22px;font-weight:900;color:var(--text)">${ageTxt}<span style="font-size:12px;color:var(--muted)"> ans</span></div>
    <div style="font-size:10px;color:var(--muted);margin-top:4px">${v.droit}j/an BOSA</div>
    ${nextBracketHtml}
    ${!ent.birth_date?`<div style="font-size:9px;color:var(--orange);margin-top:2px">⚠ Ajouter date naiss.</div>`:''}
  </div>`;

  cont.innerHTML = html;

  // Re-render détails si ouverts
  if(_entDetailsOpen) renderEntDetails(ent);
  else det.innerHTML = '';
}

// Congés de circonstance à afficher avec leurs quotas légaux
const CIRC_CONFIG = [
  {code:'CIRC_NAI',         icon:'👶', quota:20,  label:'Naissance / coparentalité'},
  {code:'CIRC_DEC_CONJOINT',icon:'🖤', quota:10,  label:'Décès conjoint / enfant'},
  {code:'CIRC_DEC_PARENT',  icon:'🖤', quota:4,   label:'Décès père/mère/beau-parent'},
  {code:'CIRC_DEC_AUTRE',   icon:'🖤', quota:2,   label:'Décès frère/sœur/grd-parents'},
  {code:'CIRC_MAR_AGENT',   icon:'💍', quota:4,   label:'Mariage de l\'agent'},
  {code:'CIRC_MAR_ENFANT',  icon:'💍', quota:1,   label:'Mariage enfant/frère/sœur'},
  {code:'CIRC_COM',         icon:'✝️', quota:1,   label:'Communion / cérémonie laïque'},
  {code:'CIRC_DON',         icon:'🩸', quota:null, label:'Don de sang / organe'},
  {code:'CIRC_JURY',        icon:'⚖️', quota:null, label:'Jury Cour d\'Assises'},
];
const OTHER_CONFIG = [
  {code:'ACC_TRAV',   label:'Accident travail / mal. prof.'},
  {code:'CONG_MAT',   label:'Congé de maternité (semaines)'},
  {code:'CONG_PAR',   label:'Congé parental'},
  {code:'SOINS_FAM',  label:'Soins à un proche'},
  {code:'MIOF',       label:"Motifs impérieux d'ordre familial", quota:20},
  {code:'SYNDI',      label:'Congé syndical'},
  {code:'FORM',       label:'Formation / examen'},
  {code:'RECUP',      label:'Récupération / compensé'},
  {code:'INTERR_CARR',label:'Interruption de carrière'},
  {code:'COMPEN',     label:'Compensation férié weekend'},
];

function renderEntDetails(ent) {
  const det  = document.getElementById('ent-details');
  const used = ent.conges_detail || {};

  // Compter les congés de circonstance actifs cette année
  let circHtml = '';
  CIRC_CONFIG.forEach(cfg => {
    const u = used[cfg.code]?.used || 0;
    const q = cfg.quota;
    const pct = q ? Math.min(Math.round(u/q*100),100) : 0;
    const col = !q ? 'var(--muted)' : (u>=q ? 'var(--red)' : u>0 ? 'var(--orange)' : 'var(--green)');
    const solde = q ? `${u}/${q}j` : (u>0 ? `${u}j pris` : '—');
    circHtml += `<div style="background:var(--bg);border-radius:6px;padding:8px 10px;border:1px solid var(--border)">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <span style="font-size:11px;font-weight:600">${cfg.icon} ${cfg.label}</span>
        <span style="font-size:13px;font-weight:700;color:${col}">${solde}</span>
      </div>
      ${q?`<div style="height:2px;background:var(--border);border-radius:1px;margin-top:5px;overflow:hidden"><div style="width:${pct}%;height:100%;background:${col};border-radius:1px"></div></div>`:''}
    </div>`;
  });

  // Autres congés utilisés cette année (+ décompte pris/reste pour celles à quota annuel fixe)
  let otherHtml = '';
  OTHER_CONFIG.forEach(cfg => {
    const u = (used[cfg.code]?.used || 0);
    const q = cfg.quota;
    if(u === 0 && !q) return;
    const pct  = q ? Math.min(Math.round(u/q*100),100) : 0;
    const col  = !q ? 'var(--green)' : (u>=q ? 'var(--red)' : u>0 ? 'var(--orange)' : 'var(--green)');
    const solde = q ? `${u}/${q}j` : `${u}j`;
    otherHtml += `<div style="background:var(--bg);border-radius:6px;padding:8px 10px;border:1px solid var(--border)">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <span style="font-size:11px;font-weight:600">${cfg.label}</span>
        <span style="font-size:13px;font-weight:700;color:${col}">${solde}</span>
      </div>
      ${q?`<div style="height:2px;background:var(--border);border-radius:1px;margin-top:5px;overflow:hidden"><div style="width:${pct}%;height:100%;background:${col};border-radius:1px"></div></div>`:''}
    </div>`;
  });

  det.innerHTML = `<div style="border-top:1px solid var(--border);padding-top:12px">
    <div style="font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.8px;font-weight:700;margin-bottom:8px">
      Congés de circonstance · ${ent.year}
    </div>
    <div class="ent-grid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:6px">
      ${circHtml}
    </div>
    ${otherHtml ? `<div style="font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.8px;font-weight:700;margin:12px 0 8px">
      Autres congés utilisés · ${ent.year}
    </div>
    <div class="ent-grid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:6px">
      ${otherHtml}
    </div>` : ''}
  </div>`;
}

async function editReliquat() {
  if(!curAgent) return;
  const cur = _lastEnt?.vacances?.reliquat ?? 0;
  const val = prompt(`Reliquat vacances reporté de ${curYear-1} vers ${curYear}\n(jours non pris l'an passé) :`, cur);
  if(val === null) return;
  const num = parseInt(val);
  if(isNaN(num) || num < 0){ toast('Valeur invalide','error'); return; }
  const r = await fetch(`/api/reliquat/${curAgent}/${curYear}`,{
    method:'PUT', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({reliquat: num})
  });
  if(r.ok){ toast(`Reliquat ${curYear}: ${num}j enregistré`); renderCalendar(); }
  else toast('Erreur','error');
}

async function editCapitalVacances() {
  if(!curAgent) return;
  const v = _lastEnt?.vacances;
  const isManual = v?.manual ?? false;
  const curVal   = isManual ? String(v.droit) : '';
  const msg = `Quota vacances annuel ${curYear}\n`
    + (isManual ? `Valeur actuelle : ${v.droit}j\n` : `Aucun quota défini (compteur à 0)\n`)
    + `\nEntrez le nombre de jours de vacances accordés par votre RH :`
    + (isManual ? `\n(Laissez vide pour remettre à 0)` : '');
  const val = prompt(msg, curVal);
  if(val === null) return;
  let body;
  if(val.trim() === '') {
    body = {vacances: null};   // remettre à 0
  } else {
    const num = parseInt(val);
    if(isNaN(num) || num < 0){ toast('Valeur invalide','error'); return; }
    body = {vacances: num};
  }
  const r = await fetch(`/api/capitals/${curAgent}/${curYear}`,{
    method:'PUT', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body)
  });
  if(r.ok){ toast(body.vacances===null ? `Quota vacances remis à 0` : `Quota vacances ${curYear} : ${body.vacances}j`,'ok'); renderCalendar(); }
  else toast('Erreur','error');
}

async function editCapitalMaladie() {
  if(!curAgent) return;
  const m = _lastEnt?.maladie;
  const isManual = m?.manual ?? false;
  const curVal   = isManual ? String(m.capital) : '';
  const msg = `Capital maladie ${curYear}\n`
    + (isManual ? `Valeur actuelle : ${m.capital}j\n` : `Aucun capital défini (compteur à 0)\n`)
    + `\nEntrez votre capital maladie (jours restants selon RH/Medex) :`
    + (isManual ? `\n(Laissez vide pour remettre à 0)` : '');
  const val = prompt(msg, curVal);
  if(val === null) return;
  let body;
  if(val.trim() === '') {
    body = {maladie: null};  // supprimer override
  } else {
    const num = parseInt(val);
    if(isNaN(num) || num < 0){ toast('Valeur invalide','error'); return; }
    body = {maladie: num};
  }
  const r = await fetch(`/api/capitals/${curAgent}/${curYear}`,{
    method:'PUT', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body)
  });
  if(r.ok){ toast(body.maladie===null ? `Capital maladie remis à 0` : `Capital maladie : ${body.maladie}j`,'ok'); renderCalendar(); }
  else toast('Erreur','error');
}

function clearCalendar() {
  document.getElementById('cal-grid').innerHTML='<div style="color:var(--muted);font-size:13px;padding:20px;grid-column:span 7">Sélectionnez un agent pour afficher le calendrier.</div>';
}

function _escTxt(t){
  return String(t||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function renderGrid(cal) {
  const grid = document.getElementById('cal-grid');
  const days_hdr = ['Lun','Mar','Mer','Jeu','Ven','Sam','Dim'];
  let html = days_hdr.map(d=>`<div class="cal-header">${d}</div>`).join('');

  for(let i=0;i<cal.first_weekday;i++) html+=`<div class="cal-day empty"></div>`;

  cal.days.forEach(day=>{
    let bCls, cCls, nCls, pCls, pillTxt, reasonTxt='';
    // En mode "base": ignorer le 4/5, afficher le poste du cycle brut
    const code = (viewBase && day.code==='4/5') ? null : day.code;
    const base = day.base;  // toujours disponible dans la réponse API

    if(code==='FERIE'||code==='PONT'){
      bCls='b-blue'; cCls='c-blue'; nCls='n-blue'; pCls='p-blue';
      const _sp={M:'MATIN',S:'SOIR',N:'NUIT',R:'REPOS','36':'REPOS-36','38':'REPOS-38'};
      pillTxt=_sp[base]||'REPOS';
      reasonTxt=(code==='PONT'?'[Pont] ':'[Ferie] ')+(day.label||'');
    } else if(code==='4/5'){
      bCls='b-green'; cCls='c-green'; nCls='n-green'; pCls='p-green';
      pillTxt='4/5'; reasonTxt='Régime 4/5';
    } else if(code==='REPOS-R'||code==='REPOS-38'){
      bCls='b-green'; cCls='c-green'; nCls='n-green'; pCls='p-green';
      pillTxt='REPOS';
      reasonTxt=code==='REPOS-38'?'38h decale':'R decale';
    } else if(code){
      const pend=day.event_status==='demande';
      bCls=pend?'b-amber':'b-green'; cCls=pend?'c-amber':'c-green';
      nCls=pend?'n-amber':'n-green'; pCls=pend?'p-amber':'p-green';
      const sh=day.label_short||day.label||code;
      pillTxt=(pend?'⏳ ':'')+sh;   // ex: "Maladie", "Congé"
      // Type de congé suivi de la raison (motif MIOF, lien de parenté…)
      reasonTxt=_escTxt((day.type_label||'')+(day.raison?' — '+day.raison:''));
    } else if(base==='M'){
      bCls='b-red';    cCls='c-red';    nCls='n-red';    pCls='p-red';    pillTxt='MATIN';
    } else if(base==='S'){
      bCls='b-orange'; cCls='c-orange'; nCls='n-orange'; pCls='p-orange'; pillTxt='SOIR';
    } else if(base==='12H'){
      bCls='b-violet'; cCls='c-violet'; nCls='n-violet'; pCls='p-violet'; pillTxt='12H';
    } else if(base==='08H'){
      bCls='b-teal';   cCls='c-teal';   nCls='n-teal';   pCls='p-teal';   pillTxt='08H';
    } else if(base==='N'){
      bCls='b-indigo'; cCls='c-indigo'; nCls='n-indigo'; pCls='p-indigo'; pillTxt='NUIT';
    } else if(/^\d{1,2}H\d{2}$/.test(base)){
      bCls='b-teal';   cCls='c-teal';   nCls='n-teal';   pCls='p-teal';   pillTxt=base;
    } else if(base==='36'||base==='38'){
      bCls='b-purple'; cCls='c-purple'; nCls='n-purple'; pCls='p-purple'; pillTxt='REPOS '+base;
    } else {
      bCls='b-green';  cCls='c-green';  nCls='n-green';  pCls='p-green';  pillTxt='REPOS';
    }

    const todayCls = day.is_today?'today':'';
    const weCls    = (day.weekday>=5)?'weekend':'';
    const hasRemark  = day.remark && day.remark.trim() !== '';
    const dataStr    = JSON.stringify(day).replace(/"/g,'&quot;');
    const remarkHtml = hasRemark
      ? '<div class="day-remark"><span class="remark-dot"></span>' + day.remark + '</div>'
      : '';
    const decaleHtml = day.decale_38
      ? '<div class="badge-decale">38h &#8595;</div>'
      : (day.decale_r ? '<div class="badge-decale">R &#8595;</div>' : '');

    const echHtml = (day.echanges||[]).map(m=>{
      if(m.role==='rendu') return '<div class="badge-ech ech-back">↩ jour rendu</div>';
      if(m.type==='hierarchie') return (m.a_rendre && m.status==='pending')
        ? '<div class="badge-ech ech-due">⚠ à rendre</div>' : '<div class="badge-ech ech-ok">🏛 planning</div>';
      return '<div class="badge-ech ech-ok">↔ échange</div>';
    }).join('');
    const remAttr = hasRemark ? ' data-rem="'+encodeURIComponent(day.remark)+'"' : '';
    const pinHtml = hasRemark ? '<span class="rem-pin">📌</span>' : '';
    html+='<div class="cal-day '+bCls+' '+cCls+' '+nCls+' '+todayCls+' '+weCls+'"'
        +' onclick="openDayModal('+dataStr+')"'+remAttr
        +' title="'+day.day_name+' '+day.day_num+' — '+pillTxt+(reasonTxt?' : '+reasonTxt:'')+(hasRemark?' | Note: '+day.remark:'')+'">'
        +pinHtml
        +'<div class="day-top">'
        +'<span class="day-abbr">'+day.day_name+'</span>'
        +'<span class="shift-pill '+pCls+'">'+pillTxt+'</span>'
        +'</div>'
        +'<div class="day-num">'+day.day_num+'</div>'
        +(reasonTxt?'<div class="day-reason">'+reasonTxt+'</div>':'')
        +decaleHtml
        +echHtml
        +remarkHtml
        +'</div>';
  });
  grid.innerHTML=html;
}

function renderBalance(bal) {
  document.getElementById('bal-year').textContent=bal.year;
  const v=bal.vacances, m=bal.maladie, sc=bal.sans_certif||{droit:2,utilise:0};
  const vPct=Math.round((v.utilise/v.droit)*100);
  const mPct=Math.round((m.utilise/m.droit)*100);
  const vCls=vPct>80?'danger':vPct>60?'warn':'';
  const mCls=mPct>80?'danger':mPct>60?'warn':'';
  let detail='';
  Object.entries(bal.detail||{}).forEach(([k,v])=>{
    if(k!=='VAC'&&k!=='MAL'&&k!=='MSC'&&v>0) detail+=`<div class="balance-row"><span class="balance-label">${catalog[k]?.label||k}</span><span class="balance-value" style="color:var(--green)">${v}j</span></div>`;
  });
  document.getElementById('balance-content').innerHTML=`
    <div class="balance-row">
      <div style="flex:1">
        <div style="display:flex;justify-content:space-between"><span class="balance-label">Vacances</span><span class="balance-value" style="color:var(--green)">${v.solde}/${v.droit}j</span></div>
        <div class="balance-bar"><div class="balance-fill ${vCls}" style="width:${vPct}%"></div></div>
      </div>
    </div>
    <div class="balance-row">
      <div style="flex:1">
        <div style="display:flex;justify-content:space-between"><span class="balance-label">Maladie</span><span class="balance-value" style="color:${mPct>80?'var(--red)':'var(--green)'}">${m.solde}/${m.droit}j</span></div>
        <div class="balance-bar"><div class="balance-fill ${mCls}" style="width:${mPct}%"></div></div>
      </div>
    </div>
    <div class="balance-row">
      <span class="balance-label">🤒 Maladie sans certificat <span style="opacity:.65">(max 2/an — BOSA)</span></span>
      <span class="balance-value" style="color:${sc.utilise>=sc.droit?'var(--red)':'var(--green)'}">${sc.utilise} / ${sc.droit}</span>
    </div>
    ${detail}`;
}

function renderMonthStats(s) {
  if(!s){document.getElementById('month-stats').innerHTML='';return;}
  const sA=s.A||0;
  const total=s.M+s.S+sA+s.R+s.F+s.C;
  document.getElementById('month-stats').innerHTML=`
    <div class="stat-bar">
      <div style="width:${s.M/total*100}%;background:var(--red);border-radius:6px 0 0 6px" title="Matin ${s.M}j"></div>
      <div style="width:${s.S/total*100}%;background:var(--orange)" title="Soir ${s.S}j"></div>
      <div style="width:${sA/total*100}%;background:#6366f1" title="Nuit/décalés ${sA}j"></div>
      <div style="width:${(s.R+s.C)/total*100}%;background:var(--green)" title="Repos/Congés ${s.R+s.C}j"></div>
      <div style="width:${s.F/total*100}%;background:var(--green-dark);border-radius:0 6px 6px 0" title="Fériés ${s.F}j"></div>
    </div>
    <div style="display:flex;gap:12px;flex-wrap:wrap;margin-top:10px;font-size:12px;color:var(--muted)">
      <span><span style="color:var(--red)">●</span> Matin: ${s.M}j</span>
      <span><span style="color:var(--orange)">●</span> Soir: ${s.S}j</span>
      ${sA?`<span><span style="color:#a5b4fc">●</span> Nuit/décalés: ${sA}j</span>`:''}
      <span><span style="color:var(--green)">●</span> Repos: ${s.R}j</span>
      <span><span style="color:var(--green-dark)">●</span> Fériés: ${s.F}j</span>
      ${s.C?`<span><span style="color:#86efac">●</span> Congés: ${s.C}j</span>`:''}
    </div>`;
}

// ── ANNUAL VIEW ──
async function renderAnnual() {
  document.getElementById('period-label').textContent = curYear.toString();
  if(!curAgent){document.getElementById('annual-grid').innerHTML='<p style="color:var(--muted)">Sélectionnez un agent.</p>';return;}
  const grid=document.getElementById('annual-grid');
  grid.innerHTML='<div style="color:var(--muted);font-size:13px">Chargement…</div>';
  const months = await Promise.all(
    Array.from({length:12},(_,i)=>fetch(`/api/calendar/${curAgent}/${curYear}/${i+1}`).then(r=>r.json()))
  );
  grid.innerHTML=months.map(cal=>renderMiniMonth(cal)).join('');
}

function renderMiniMonth(cal) {
  let html=`<div class="card" style="padding:14px">
    <div style="font-weight:700;font-size:13px;margin-bottom:10px;color:var(--text)">${cal.month_name}</div>
    <div style="display:grid;grid-template-columns:repeat(7,1fr);gap:2px">
    ${['L','M','M','J','V','S','D'].map(d=>`<div style="text-align:center;font-size:9px;font-weight:700;color:var(--muted);padding:2px 0">${d}</div>`).join('')}`;
  for(let i=0;i<cal.first_weekday;i++) html+=`<div></div>`;
  cal.days.forEach(d=>{
    let bc, tc;
    if(d.code==='FERIE'||d.code==='PONT'){bc='rgba(59,130,246,.35)';tc='#93c5fd';}
    else if(d.code){bc='rgba(34,197,94,.28)';tc='#86efac';}
    else if(d.base==='M'){bc='rgba(239,68,68,.35)';tc='#fca5a5';}
    else if(d.base==='S'){bc='rgba(249,115,22,.35)';tc='#fdba74';}
    else if(d.base==='N'){bc='rgba(99,102,241,.35)';tc='#a5b4fc';}
    else if(d.base==='12H'||d.base==='08H'||/^\d{1,2}H\d{2}$/.test(d.base)){bc='rgba(20,184,166,.35)';tc='#5eead4';}
    else if(d.base==='36'||d.base==='38'){bc='rgba(168,85,247,.28)';tc='#d8b4fe';}
    else{bc='rgba(34,197,94,.22)';tc='#86efac';}
    const ring=d.is_today?'box-shadow:0 0 0 1.5px #f8fafc;':'';
    html+=`<div style="background:${bc};border-radius:3px;text-align:center;font-size:10px;font-weight:800;padding:4px 1px;cursor:pointer;color:${tc};${ring}"
      title="${d.day_name} ${d.day_num} — ${d.label||d.code||d.base}"
      onclick="showView('calendar');curMonth=${cal.month};renderCalendar()">${d.day_num}</div>`;
  });
  html+=`</div></div>`;
  return html;
}

// ── DAY MODAL ──
let _dayDate=null;
let _dayInfo=null;   // dernière réponse /api/day chargée (pour le bouton GRÈVE)

const COLOR_MAP={
  red:   {bg:'rgba(239,68,68,.15)',border:'#ef4444',text:'#fca5a5'},
  orange:{bg:'rgba(249,115,22,.15)',border:'#f97316',text:'#fdba74'},
  green: {bg:'rgba(34,197,94,.15)', border:'#22c55e',text:'#86efac'},
  blue:  {bg:'rgba(59,130,246,.15)',border:'#3b82f6',text:'#93c5fd'},
  purple:{bg:'rgba(139,92,246,.15)',border:'#8b5cf6',text:'#c4b5fd'},
  teal:  {bg:'rgba(20,184,166,.15)',border:'#14b8a6',text:'#5eead4'},
  indigo:{bg:'rgba(99,102,241,.15)',border:'#6366f1',text:'#a5b4fc'},
};
const SHIFT_FULL={M:'MATIN',S:'SOIR',N:'NUIT','12H':'JOUR 12H','08H':'JOUR 08H',R:'REPOS','36':'REPOS-36','38':'REPOS-38'};
const DAY_FR=['Lundi','Mardi','Mercredi','Jeudi','Vendredi','Samedi','Dimanche'];
const MO_FR=['janvier','février','mars','avril','mai','juin','juillet','août','septembre','octobre','novembre','décembre'];

async function openDayModal(dayOrStr) {
  let dateStr;
  if(typeof dayOrStr==='string') dateStr=dayOrStr;
  else dateStr=dayOrStr.date||`${curYear}-${String(curMonth).padStart(2,'0')}-${String(dayOrStr.day_num).padStart(2,'0')}`;
  if(!curAgent) return;
  _dayDate=dateStr;
  openModal('day-modal');
  await renderDayModal(dateStr);
}

async function renderDayModal(dateStr) {
  const d=await fetch(`/api/day/${curAgent}/${dateStr}`).then(r=>r.json());
  if(d.error){toast(d.error,'error');return;}
  _dayDate=dateStr;
  _dayInfo=d;

  // Nav buttons
  document.getElementById('dm-prev').onclick=()=>renderDayModal(d.prev_date);
  document.getElementById('dm-next').onclick=()=>renderDayModal(d.next_date);

  // Header
  const parts=dateStr.split('-');
  const mo=parseInt(parts[1])-1;
  document.getElementById('dm-weekday').textContent=DAY_FR[d.weekday];
  document.getElementById('dm-maindate').textContent=`${d.day_num} ${MO_FR[mo]} ${parts[0]}`;

  // Shift block
  const clr=COLOR_MAP[d.color]||COLOR_MAP.green;
  const shiftLabel=d.code&&d.code!=='FERIE'&&d.code!=='PONT'
    ? (d.label||d.code)
    : (SHIFT_FULL[d.effective]||d.effective);
  document.getElementById('dm-shift-block').innerHTML=`
    <div style="border-left:4px solid ${clr.border};padding-left:12px;height:100%;display:flex;flex-direction:column;justify-content:center;gap:5px;background:${clr.bg};border-radius:10px;padding:14px 14px 14px 16px">
      <div class="dm-shift-code" style="color:${clr.text}">${d.effective}</div>
      <div class="dm-shift-label" style="color:${clr.text}">${shiftLabel}</div>
      <div class="dm-shift-hours" style="color:${clr.text}">${d.shift_hours}</div>
      <div class="dm-shift-cycle">Cycle · position ${d.cycle_pos} / ${d.cycle_len}</div>
    </div>`;

  // Week strip
  const wdays=['L','M','M','J','V','S','D'];
  let wcHTML='<div class="dm-ws-title">Semaine en cours</div><div class="dm-week-cells">';
  d.week.forEach((wd,i)=>{
    const wclr=COLOR_MAP[wd.color]||COLOR_MAP.green;
    const isAct=wd.date===dateStr;
    const pill=wd.code&&wd.code!=='FERIE'&&wd.code!=='PONT'?'C':(wd.code==='FERIE'||wd.code==='PONT'?'F':(SHIFT_FULL[wd.base]||wd.base).slice(0,1));
    wcHTML+=`<div class="dm-wc${isAct?' dm-wc-active':''}"
      style="background:${wclr.bg};border-color:${isAct?'#f8fafc':wclr.border}"
      onclick="renderDayModal('${wd.date}')" title="${DAY_FR[i]} ${wd.day_num}">
      <div class="dm-wc-d" style="color:${wclr.text}">${wdays[i]}</div>
      <div class="dm-wc-n" style="color:${wclr.text}">${wd.day_num}</div>
      <div class="dm-wc-s" style="color:${wclr.text}">${pill}</div>
    </div>`;
  });
  wcHTML+='</div>';
  document.getElementById('dm-week-strip').innerHTML=wcHTML;

  // Events
  let evHTML=`<div class="dm-sec-title">Congés / Absences</div>`;
  if(d.events&&d.events.length>0){
    evHTML+=d.events.map(e=>{
      const st = e.status || 'accepte';
      const badge = st==='demande'
        ? '<span style="background:#fef3c7;color:#92400e;font-size:10px;font-weight:800;padding:2px 7px;border-radius:10px">⏳ DEMANDÉ</span>'
        : '<span style="background:#dcfce7;color:#166534;font-size:10px;font-weight:800;padding:2px 7px;border-radius:10px">✅ ACCEPTÉ</span>';
      const ident = `'${e.agent_id}','${e.code}','${e.date_start}','${e.date_end}'`;
      const docUrl = (!e.doc && _medex.lie) ? medexDocUrl(e) : null;
      const confirmBtns = (st==='demande' && !e.doc
        ? `<button class="btn btn-sm" style="background:var(--green,#16a34a);color:#fff" onclick="confirmEvent(${ident},true)">✅ Tout accepter</button>
           <button class="btn btn-sm" style="background:var(--card2)" onclick="confirmEvent(${ident},false)">Partiel…</button>`
        : '')
        + (e.doc ? '<span style="background:#dbeafe;color:#1e40af;font-size:10px;font-weight:800;padding:2px 7px;border-radius:10px">📄 DOCUMENT MEDEX</span>' : '')
        + (docUrl ? `<a class="btn btn-sm" style="background:#1a5276;color:#fff" target="_blank" href="${docUrl}">📄 Établir le document dans MEDEX</a>` : '');
      return `
      <div class="dm-event-row">
        <div>
          <div class="dm-ev-label">${e.label} ${badge}</div>
          <div class="dm-ev-meta">${e.date_start} au ${e.date_end}${e.note?' · '+e.note:''}</div>
          <div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap">${confirmBtns}</div>
        </div>
        ${e.doc ? '' : `<button class="btn btn-danger btn-sm" onclick="removeEvent('${e.agent_id}','${e.date_start}','${e.code}')">Suppr.</button>`}
      </div>`;}).join('');
  } else {
    evHTML+=`<div style="color:var(--muted);font-size:12px;padding:10px 0">Aucun congé enregistré pour ce jour.</div>`;
  }
  document.getElementById('dm-events').innerHTML=evHTML;
  // Échanges de service liés à ce jour (jour presté / jour rendu)
  const echs=d.echanges||[];
  document.getElementById('dm-echanges').innerHTML = echs.length
    ? '<div class="dm-sec-title">Échanges de service</div>'+echs.map(m=>{
        const who = m.type==='hierarchie' ? 'Planning' : (m.colleague||'Collègue');
        let txt;
        if(m.role==='rendu') txt=`↩ Jour rendu par ${who}`+(m.date_service?` (en échange du ${fmtFR(m.date_service)})`:'');
        else if(m.type==='hierarchie') txt = m.a_rendre
            ? (m.status==='pending' ? '⚠ Travail demandé par le planning un jour non prévu — <b>jour à rendre au plus vite</b>'
                                    : `✅ Demandé par le planning — rendu le ${fmtFR(m.date_remboursement)}`)
            : '🏛 Changement de poste demandé par le planning';
        else txt=`↔ Échange avec ${who} (${m.direction==='donne'?"j'ai travaillé pour lui/elle":"il/elle a travaillé pour moi"})`;
        return `<div class="dm-event-row"><div><div class="dm-ev-label">${txt}</div>${m.note?`<div class="dm-ev-meta">${m.note}</div>`:''}</div></div>`;
      }).join('')
    : '';

  // Remarque
  const remEl = document.getElementById('dm-remark-area');
  if(remEl) remEl.value = d.remark || '';
  // Alerte remarque en haut du modal (visible surtout sur mobile)
  const alertEl = document.getElementById('dm-remark-alert');
  if(alertEl){
    if(d.remark && d.remark.trim()){
      alertEl.style.display=''; alertEl.className='dm-remark-alert';
      alertEl.innerHTML='<span style="font-size:17px;line-height:1">📌</span>'
        +'<div><div class="rp-h">Remarque du jour</div><span id="dm-ra-txt"></span></div>';
      const t=document.getElementById('dm-ra-txt'); if(t) t.textContent=d.remark;
    } else { alertEl.style.display='none'; alertEl.innerHTML=''; }
  }

  // Shift override buttons — surligner le poste actuel
  const curBase = d.base; // poste effectif (peut être override)
  ['M','S','N','12H','08H','R'].forEach(s=>{
    const btn=document.getElementById('sb-'+s);
    if(btn) btn.classList.toggle('sb-active', curBase===s);
  });
  const greveBtn=document.getElementById('sb-GREVE');
  if(greveBtn) greveBtn.classList.toggle('sb-active', d.code==='GREVE');
  // Sélecteur d'horaire décalé (shift 8h : fin = début + 8h)
  initDecaleSelect();
  const dsel=document.getElementById('sb-decale');
  if(dsel){ dsel.value=curBase; if(dsel.value!==curBase) dsel.value=''; }
  // Bouton reset : visible seulement si override actif
  const resetBtn=document.getElementById('sb-reset');
  if(resetBtn) resetBtn.style.display = d.shift_overridden ? 'block' : 'none';
}

function initDecaleSelect(){
  const sel=document.getElementById('sb-decale');
  if(!sel||sel.options.length>1) return;   // déjà rempli
  for(let h=5;h<=17;h++){
    for(const mn of [0,30]){
      const code=String(h).padStart(2,'0')+'H'+String(mn).padStart(2,'0');
      const eh=(h+8)%24;
      const lab='🕐 '+String(h).padStart(2,'0')+':'+String(mn).padStart(2,'0')
               +' → '+String(eh).padStart(2,'0')+':'+String(mn).padStart(2,'0')+'  (8h)';
      const o=document.createElement('option'); o.value=code; o.textContent=lab;
      sel.appendChild(o);
    }
  }
}

async function setShiftOverride(shift) {
  if(!curAgent||!_dayDate) return;
  const r=await fetch('/api/shift_override/'+curAgent+'/'+_dayDate,{
    method:'PUT',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({shift:shift})
  });
  if(r.ok){
    const labels={M:'MATIN 🌅',S:'SOIR 🌆',N:'NUIT 🌙','12H':'12H 🕛','08H':'08H 🕗',R:'REPOS 🛌'};
    toast('Poste changé : '+(labels[shift]||shift),'ok');
    await renderDayModal(_dayDate);
    renderCalendar();
  } else toast('Erreur','error');
}

async function toggleGreve() {
  // Bouton "poste" à un clic pour la Grève — techniquement toujours une absence
  // (événement GREVE), jamais une surcharge de poste : verte, non comptée comme
  // jour presté, visible en Fiche RH et sur la fiche du mois.
  if(!curAgent||!_dayDate) return;
  if(_dayInfo && _dayInfo.code==='GREVE'){
    const ev=(_dayInfo.events||[]).find(e=>e.code==='GREVE');
    if(ev){ await removeEvent(ev.agent_id, ev.date_start, 'GREVE'); return; }
  }
  const r=await fetch('/api/events',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({agent_id:curAgent,code:'GREVE',date_start:_dayDate,date_end:_dayDate,status:'accepte'})});
  if(r.ok){ toast('Journée marquée Grève','ok'); await renderDayModal(_dayDate); renderCalendar(); }
  else { const j=await r.json().catch(()=>({})); toast(j.error||'Erreur','error'); }
}

async function resetShiftOverride() {
  if(!curAgent||!_dayDate) return;
  const r=await fetch('/api/shift_override/'+curAgent+'/'+_dayDate,{method:'DELETE'});
  if(r.ok){
    toast('Poste original restauré','ok');
    await renderDayModal(_dayDate);
    renderCalendar();
  } else toast('Erreur','error');
}

async function saveDayRemark() {
  if(!curAgent || !_dayDate) return;
  const txt = (document.getElementById('dm-remark-area').value || '').trim();
  const r = await fetch('/api/remarks/'+curAgent+'/'+_dayDate, {
    method:'PUT', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({remark: txt})
  });
  if(r.ok){
    toast(txt ? 'Remarque enregistrée' : 'Remarque supprimée', 'ok');
    renderCalendar();
  } else toast('Erreur','error');
}

function openLeaveFromDay() {
  if(!_dayDate) return;
  closeModal('day-modal');
  document.getElementById('leave-start').value=_dayDate;
  document.getElementById('leave-end').value=_dayDate;
  openModal('leave-modal');
}

// ── LEAVE MODAL ──
function openLeaveModal() {
  const today=new Date();
  const ds=today.toISOString().split('T')[0];
  document.getElementById('leave-start').value=ds;
  document.getElementById('leave-end').value=ds;
  openModal('leave-modal');
}

async function submitLeave() {
  const code=document.getElementById('leave-code').value;
  const start=document.getElementById('leave-start').value;
  const end=document.getElementById('leave-end').value;
  const note=document.getElementById('leave-note-text').value;
  const stEl=document.getElementById('leave-status');
  const status = stEl ? stEl.value : 'demande';
  if(!curAgent){toast('Sélectionnez un agent','error');return;}
  if(!code||!start||!end){toast('Remplissez tous les champs','error');return;}
  if(start>end){toast('Date fin < date début','error');return;}
  const r=await fetch('/api/events',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({agent_id:curAgent,code,date_start:start,date_end:end,note,status})});
  if(r.ok){toast(status==='accepte'?'Congé accepté enregistré':'Demande de congé enregistrée');closeModal('leave-modal');renderCalendar();}
  else { const j=await r.json().catch(()=>({})); toast(j.error||'Erreur lors de l\'enregistrement','error'); }
}

async function confirmEvent(agent,code,start,end,full){
  let cs=start, ce=end;
  if(!full){
    cs=prompt('Confirmer À PARTIR du (AAAA-MM-JJ) :',start);
    if(!cs) return;
    ce=prompt('Confirmer JUSQU\'AU (AAAA-MM-JJ) :',end);
    if(!ce) return;
  }
  const r=await fetch('/api/events/confirm',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({agent_id:agent,code,date_start:start,date_end:end,confirm_start:cs,confirm_end:ce})});
  if(r.ok){toast(full?'Congé accepté ✅':'Jours confirmés ✅');renderCalendar();if(_dayDate) renderDayModal(_dayDate);}
  else{const j=await r.json().catch(()=>({}));toast(j.error||'Erreur','error');}
}

async function removeEvent(agent,start,code) {
  const r=await fetch('/api/events',{method:'DELETE',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({agent_id:agent,date_start:start,code})});
  if(r.ok){toast('Congé supprimé');renderCalendar();if(_dayDate) renderDayModal(_dayDate);}
  else{const j=await r.json().catch(()=>({}));toast(j.error||'Suppression impossible','error');}
}

// ── MODALS ──
function openModal(id){document.getElementById(id).classList.add('open')}
function closeModal(id){document.getElementById(id).classList.remove('open')}
function openAgentModal(){
  loadAgents();
  const c=document.getElementById('acc-career');
  if(c && _allAgents[curAgent]) c.value = _allAgents[curAgent].career_start || '';
  const mEl=document.getElementById('acc-matricule');
  if(mEl && _allAgents[curAgent]) mEl.value = _allAgents[curAgent].matricule || '';
  // Version installée : permet de vérifier qu'on a bien la dernière mise à jour
  const gEl=document.getElementById('acc-google');
  if(gEl){
    gEl.textContent='Chargement…';
    fetch('/api/google/status').then(r=>r.json()).then(s=>{
      if(!s.configured){
        gEl.innerHTML='<span style="color:#f59e0b">⚠ Non configuré côté serveur (variables d\'environnement Google manquantes).</span>';
      } else if(s.connected){
        gEl.innerHTML='<span style="color:var(--green,#16a34a)">✅ Connecté à Google Agenda.</span>'
          +' <button class="btn btn-sm btn-primary" style="margin-left:6px" onclick="syncGoogleCal()">📅 Synchroniser maintenant</button>'
          +' <button class="btn btn-sm" style="background:var(--card2);margin-left:6px" onclick="location.href=\'/oauth/google/start\'">Reconnecter</button>'
          +'<div id="gcal-info-acc" style="margin-top:8px;font-size:11px;color:var(--muted);line-height:1.5"></div>';
      } else {
        gEl.innerHTML='<button class="btn btn-sm btn-primary" onclick="location.href=\'/oauth/google/start\'">🔗 Connecter mon Google Agenda</button>';
      }
    }).catch(()=>{ gEl.textContent='Indisponible.'; });
  }
  renderMedexLien();
  const vEl=document.getElementById('acc-version');
  if(vEl){
    fetch('/dev-version',{cache:'no-store'}).then(r=>r.json()).then(d=>{
      const dt=new Date(d.v*1000);
      vEl.textContent='Version du '+dt.toLocaleDateString('fr-BE')
        +' à '+dt.toLocaleTimeString('fr-BE',{hour:'2-digit',minute:'2-digit'});
    }).catch(()=>{ vEl.textContent=''; });
  }
  openModal('agent-modal');
}

// ── LIAISON MEDEX (calendrier commun) ──
let _medex = {lie:false, medex_url:'https://medex-manager.onrender.com'};
// Modification refusée car MEDEX injoignable (503) : message explicite partout.
(function(){ const f=window.fetch.bind(window);
  window.fetch=async function(...a){ const r=await f(...a);
    if(r.status===503) r.clone().json().then(j=>{ if(j&&j.error){ setTimeout(()=>toast(j.error,'error'),60); chargerMedex(); } }).catch(()=>{});
    return r; }; })();
async function chargerMedex(){
  try{ _medex = await fetch('/api/medex/status').then(r=>r.json()); }catch(e){}
  const b=document.getElementById('medex-banner');
  if(b){ b.style.display = (_medex.lie && (_medex.ok===false || _medex.a_refaire)) ? '' : 'none';
    b.textContent = _medex.a_refaire
      ? '⚠ Liaison MEDEX expirée — Mon compte → Liaison MEDEX Manager → Relier à nouveau. En attendant, votre calendrier est en lecture seule.'
      : '⚠ MEDEX momentanément injoignable — calendrier en lecture seule, réessayez dans une minute.'; }
}
function renderMedexLien(){
  const el=document.getElementById('acc-medex'); if(!el) return;
  chargerMedex().then(()=>{
    if(_medex.lie && _medex.a_refaire){
      el.innerHTML='<div style="color:#f59e0b;margin-bottom:6px">⚠ Liaison expirée ('+_medex.email+') : reconnectez-vous avec votre mot de passe MEDEX.</div>'
        +'<div class="form-row"><div class="form-group"><input id="mx-email" type="email" value="'+_medex.email+'"></div>'
        +'<div class="form-group"><input id="mx-pass" type="password" placeholder="Mot de passe MEDEX"></div></div>'
        +'<button class="btn btn-primary btn-sm" onclick="relierMedex()">🔗 Relier à nouveau</button> '
        +'<button class="btn btn-sm" style="background:var(--card2)" onclick="delierMedex()">Délier</button>';
    } else if(_medex.lie){
      el.innerHTML='<span style="color:var(--green,#16a34a)">✅ Relié à MEDEX ('+_medex.email+')</span>'
        +(_medex.ok===false?'<div style="color:#f59e0b;margin-top:4px">⚠ MEDEX momentanément injoignable ('+(_medex.erreur||'réseau')+') : lecture seule.</div>':'')
        +'<div style="margin-top:6px">Congés, maladies, grève, remarques et postes sont communs aux deux programmes.</div>'
        +'<button class="btn btn-sm" style="background:var(--card2);margin-top:8px" onclick="delierMedex()">Délier</button>';
    } else {
      el.innerHTML='<div style="margin-bottom:6px">Reliez votre compte pour partager le même calendrier avec MEDEX Manager (certificats, demandes de congé, congés pour soins).</div>'
        +'<div class="form-row"><div class="form-group"><input id="mx-email" type="email" placeholder="E-mail du compte MEDEX"></div>'
        +'<div class="form-group"><input id="mx-pass" type="password" placeholder="Mot de passe MEDEX"></div></div>'
        +'<button class="btn btn-primary btn-sm" onclick="relierMedex()">🔗 Relier à MEDEX</button>';
    }
  });
}
async function relierMedex(){
  const email=document.getElementById('mx-email').value.trim(), password=document.getElementById('mx-pass').value;
  if(!email||!password){ toast('E-mail et mot de passe MEDEX requis','error'); return; }
  const r=await fetch('/api/medex/link',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email,password})});
  const j=await r.json().catch(()=>({}));
  if(!r.ok){ toast(j.error||'Liaison impossible','error'); return; }
  toast('Relié à MEDEX ✔ — calendrier commun activé'); renderMedexLien(); renderCalendar(); chargerMedex();
}
async function delierMedex(){
  if(!confirm('Délier MEDEX ? Votre calendrier HoraireManager garde son contenu actuel mais ne sera plus synchronisé.')) return;
  await fetch('/api/medex/link',{method:'DELETE'}); toast('Liaison MEDEX retirée'); renderMedexLien(); renderCalendar();
}
function medexDocUrl(e){
  const t={MAL:'certificat',MAL_LONG:'certificat',ACC_TRAV:'certificat',VAC:'demande',SOINS_FAM:'conge_soins',MIOF:'miof'}[e.code];
  return t ? (_medex.medex_url||'https://medex-manager.onrender.com')+'/?doc='+t+'&debut='+e.date_start+'&fin='+e.date_end : null;
}

// ── TOAST ──
function toast(msg,type='ok'){
  const el=document.getElementById('toast');
  el.textContent=msg; el.className='show'+(type==='error'?' error':'');
  setTimeout(()=>el.className='',2500);
}

// ─────────────── FICHE RH (PDF « Fiche de congé ») ───────────────
let _frhYears = null;   // années disponibles (cache par agent)
function _frhFmtJ(v){ if(v===undefined||v===null) return '—'; const s=(Math.round(v*100)/100).toLocaleString('fr-BE'); return s+' j'; }
function _frhFmtHM(m){ const sg=m<0?'−':''; m=Math.abs(m); return sg+String(Math.floor(m/60)).padStart(2,'0')+'h'+String(m%60).padStart(2,'0'); }
function _frhFmtDate(iso){ const [y,mo,d]=iso.split('-'); return `${d}/${mo}/${y}`; }
function _frhCls(v){ return v<0?'frh-neg':(v>0?'frh-pos':''); }

// Rubriques "jours" de la fiche RH à cumuler dans le décompte (hors heures supp., à part)
const FRH_KPI_RUBRIQUES = [
  {key:'CONGE',        icon:'🏖️', label:'Vacances'},
  {key:'COMPENSATION', icon:'🔁', label:'Compensation'},
  {key:'JOURS DE PONT',icon:'🌉', label:'Jours de pont'},
  {key:'REPOS 38H',    icon:'😴', label:'Repos 38h'},
  {key:'REPOS 36H',    icon:'😴', label:'Repos 36h'},
  {key:'REPOS',        icon:'😴', label:'Repos'},
  {key:'FERIES',       icon:'📅', label:'Fériés'},
];
// Codes du catalogue BOSA pour lesquels le "quota/an" du catalogue ne représente pas
// un total annuel exploitable (ex: FERIE = 1 jour par férié, pas un quota) — on affiche
// alors la note descriptive à la place d'un chiffre trompeur.
const FRH_CATALOG_NO_NUM_QUOTA = new Set(['FERIE','PONT','COMPEN']);
const FRH_CATALOG_ORDER = ['VACANCES','MALADIE','CIRCONSTANCE','FAMILIAL','FERIE','GREVE','SPECIAL'];
const FRH_CATALOG_CAT_LABEL = {
  VACANCES:'🏖️ Vacances', MALADIE:'🤒 Maladie', CIRCONSTANCE:'🎗️ Congés de circonstance',
  FAMILIAL:'👶 Congés familiaux', FERIE:'📅 Fériés & ponts', GREVE:'📢 Grève',
  SPECIAL:'🗂️ Autres congés statutaires',
};

function _frhSyntheseHtml(R, reelle, ent, catalog, year){
  // ── Décompte : ce qu'il reste à prendre, tous compteurs de la fiche RH ──
  let totalJours = 0;
  const kpis = [];
  FRH_KPI_RUBRIQUES.forEach(cfg => {
    const x = R[cfg.key]; if(!x || x.solde === undefined) return;
    const rl = reelle[cfg.key];
    const val = rl ? rl.solde_actualise : x.solde;
    totalJours += (val || 0);
    kpis.push(`<div style="padding:10px 14px;border-right:1px solid var(--border);border-bottom:1px solid var(--border);min-width:120px">
      <div style="font-size:10px;color:var(--muted);font-weight:700;margin-bottom:3px">${cfg.icon} ${cfg.label.toUpperCase()}</div>
      <div style="font-size:22px;font-weight:900" class="${_frhCls(val)}">${_frhFmtJ(val)}</div>
      ${rl?'<div style="font-size:9px;color:var(--muted);margin-top:2px">réel actualisé</div>':''}
    </div>`);
  });
  const hs = R['HEURES SUPP.'];
  if(hs){
    kpis.push(`<div style="padding:10px 14px;border-right:1px solid var(--border);border-bottom:1px solid var(--border);min-width:120px">
      <div style="font-size:10px;color:var(--muted);font-weight:700;margin-bottom:3px">⏱️ HEURES SUPP.</div>
      <div style="font-size:22px;font-weight:900" class="${_frhCls(hs.solde_final_min||0)}">${_frhFmtHM(hs.solde_final_min||0)}</div>
    </div>`);
  }
  if(ent && ent.maladie){
    const m = ent.maladie;
    kpis.push(`<div style="padding:10px 14px;border-right:1px solid var(--border);border-bottom:1px solid var(--border);min-width:120px">
      <div style="font-size:10px;color:var(--muted);font-weight:700;margin-bottom:3px">🤒 CAP. MALADIE</div>
      <div style="font-size:22px;font-weight:900" class="${_frhCls(m.solde)}">${_frhFmtJ(m.solde)}</div>
      ${!m.manual?'<div style="font-size:9px;color:var(--orange);margin-top:2px">à confirmer RH</div>':''}
    </div>`);
  }
  const greveUsed = (ent && ent.conges_detail && ent.conges_detail.GREVE && ent.conges_detail.GREVE.used) || 0;
  kpis.push(`<div style="padding:10px 14px;border-right:1px solid var(--border);border-bottom:1px solid var(--border);min-width:120px">
    <div style="font-size:10px;color:var(--muted);font-weight:700;margin-bottom:3px">📢 GRÈVE ${year||''}</div>
    <div style="font-size:22px;font-weight:900;color:#16a34a">${greveUsed}<span style="font-size:11px;color:var(--muted)"> j</span></div>
    <div style="font-size:9px;color:var(--muted);margin-top:2px">jours d'absence pour grève, non comptés</div>
  </div>`);
  let h = `<div class="card" style="margin-bottom:16px">
    <h3>📊 Ce qu'il vous reste à prendre</h3>
    <div style="font-size:11px;color:var(--muted);margin-bottom:8px">Cumul des soldes « réels » (fiche RH + jours saisis dans l'app depuis l'impression). Les heures supp., le capital maladie et les jours de grève sont à part (pas des jours de congé classiques).</div>
    <div style="display:flex;flex-wrap:wrap;border-top:1px solid var(--border);border-left:1px solid var(--border)">${kpis.join('')}</div>
    <div style="margin-top:10px;font-size:13px"><b>Total jours de congé disponibles à planifier : <span class="${_frhCls(totalJours)}">${_frhFmtJ(totalJours)}</span></b></div>
  </div>`;

  // ── Catalogue complet des congés légaux BOSA ──
  if(catalog && Object.keys(catalog).length){
    const cd = (ent && ent.conges_detail) || {};
    const cats = {};
    Object.entries(catalog).forEach(([code, info]) => { (cats[info.category] = cats[info.category] || []).push({code, ...info}); });
    let rowsHtml = '';
    FRH_CATALOG_ORDER.filter(c => cats[c]).forEach(cat => {
      rowsHtml += `<tr><td colspan="4" style="background:var(--card2);font-weight:700;color:var(--text);text-align:left">${FRH_CATALOG_CAT_LABEL[cat]||cat}</td></tr>`;
      cats[cat].forEach(info => {
        let quota = FRH_CATALOG_NO_NUM_QUOTA.has(info.code) ? null : (info.days ?? info.annual_days);
        let used = cd[info.code]?.used || 0, pend = cd[info.code]?.pending || 0, dispo = null;
        if(info.code === 'VAC' && ent){ quota = ent.vacances.droit_auto_tp; used = ent.vacances.utilise; dispo = ent.vacances.solde; }
        else if(info.code === 'MAL' && ent){ quota = ent.maladie.capital_auto || ent.maladie.capital; used = ent.maladie.utilise; dispo = ent.maladie.solde; }
        else if(quota != null){ dispo = Math.max(0, quota - used - pend); }
        const quotaTxt = quota != null ? `${quota} j/an` : (info.note || 'variable');
        rowsHtml += `<tr><td style="text-align:left"><b>${info.label}</b><div style="font-size:9px;color:var(--muted)">${info.base_ref||''}</div></td>
          <td>${quotaTxt}</td>
          <td>${used ? used+' j'+(pend?' (+'+pend+' att.)':'') : '—'}</td>
          <td>${dispo!=null ? `<b class="${dispo>0?'frh-pos':''}">${dispo} j</b>` : '—'}</td></tr>`;
      });
    });
    h += `<div class="card" style="margin-bottom:16px">
      <details><summary style="cursor:pointer;font-weight:700;font-size:14px">📖 Tous les congés légaux BOSA auxquels vous avez droit (secteur public fédéral)</summary>
      <div style="font-size:11px;color:var(--muted);margin:8px 0 10px">Catalogue officiel BOSA (AR 19/11/1998 et textes associés). Les congés « variables » ou « sur justification » dépendent de votre situation exacte — à vérifier auprès du service du personnel avant toute demande.</div>
      <div style="overflow-x:auto"><table class="frh-table"><tr><th style="text-align:left">Type de congé</th><th>Droit/an</th><th>Pris ${year||''}</th><th>Disponible</th></tr>${rowsHtml}</table></div>
      </details>
    </div>`;
  }
  return h;
}

async function renderFicheRH(){
  const body=document.getElementById('frh-body');
  const sel=document.getElementById('frh-year');
  if(!curAgent){ body.innerHTML='<div style="color:var(--muted);padding:20px 0">Sélectionnez un agent.</div>'; return; }
  const yr=await fetch(`/api/fiche_rh/${curAgent}`).then(r=>r.json()).catch(()=>({years:[]}));
  _frhYears=yr.years||[];
  if(!yr.matricule){
    sel.innerHTML='';
    body.innerHTML='<div class="card"><h3>Matricule requis</h3><div style="font-size:13px;line-height:1.6">Renseignez d\'abord votre <b>numéro de matricule</b> dans <b>Mon compte</b> : il permet de retrouver votre fiche dans le PDF (qui peut contenir plusieurs agents — seule la vôtre est conservée).</div>'
      +'<button class="btn btn-primary btn-sm" style="margin-top:10px" onclick="openAgentModal()">⚙ Mon compte</button></div>';
    return;
  }
  if(!_frhYears.length){
    sel.innerHTML='';
    body.innerHTML='<div class="card"><h3>Aucune fiche importée</h3><div style="font-size:13px;line-height:1.6">Cliquez sur <b>📥 Importer un PDF</b> et choisissez le fichier « Fiche de congé (Après RT) » remis par le service du personnel. Matricule attendu : <b>'+yr.matricule+'</b>.</div></div>';
    return;
  }
  const wanted=sel.value&&_frhYears.includes(sel.value)?sel.value:_frhYears[0];
  sel.innerHTML=_frhYears.map(y=>`<option value="${y}" ${y===wanted?'selected':''}>Fiche ${y}</option>`).join('');
  const [r, ent, catalog] = await Promise.all([
    fetch(`/api/fiche_rh/${curAgent}/${wanted}`),
    fetch(`/api/entitlements/${curAgent}/${wanted}`).then(x=>x.json()).catch(()=>null),
    fetch('/api/leaves_catalog').then(x=>x.json()).catch(()=>({})),
  ]);
  if(!r.ok){ body.innerHTML='<div style="color:#f87171">Erreur de chargement.</div>'; return; }
  const p=await r.json(); const f=p.fiche, R=f.rubriques, info=p.rubriques_info, rap=p.rapprochement||{}, reelle=p.situation_reelle||{}, autres=p.autres_depuis||{}, an=p.analyse;
  const per=f.periode&&f.periode[0]?`${_frhFmtDate(f.periode[0])} → ${_frhFmtDate(f.periode[1])}`:'—';
  let h=`<div class="card" style="margin-bottom:16px"><div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;align-items:center">
    <div style="font-size:13px;line-height:1.6"><b>${f.nom}</b> · matricule ${f.matricule}<br>
    <span style="color:var(--muted)">Situation ${per} · imprimée le ${f.imprimee_le?_frhFmtDate(f.imprimee_le):'?'} · importée le ${p.importee_le?_frhFmtDate(p.importee_le):'?'}${p.historique&&p.historique.length?` · ${p.historique.length} import(s) précédent(s) remplacé(s)`:''}</span>
    ${an?`<div style="margin-top:4px">${an.ok?'<span class="frh-badge ok">✓ vérifié à l\'import : conforme</span>':`<span class="frh-badge warn">⚠ ${an.nb_ecarts} écart(s) détecté(s) à l'import</span> <button type="button" class="btn btn-sm" style="padding:2px 8px;font-size:11px" onclick="_frhShowAnalyse()">Voir le détail</button>`}</div>`:''}</div>
    <div style="display:flex;gap:6px;flex-wrap:wrap">
      <button class="btn btn-green btn-sm" onclick="applyFicheRH('${wanted}')" title="Recopie le droit vacances RH dans le quota manuel de l'app (avec confirmation)">✔ Appliquer le quota vacances RH</button>
      <button class="btn btn-danger btn-sm" onclick="deleteFicheRH('${wanted}')">🗑 Retirer cette fiche</button>
    </div></div>`;
  if(f.inconnues&&f.inconnues.length) h+=`<div style="margin-top:8px;font-size:12px;color:#fdba74">⚠ Rubriques non reconnues (nouveau format ?) : ${f.inconnues.map(u=>u.titre).join(', ')} — conservées brutes, à signaler.</div>`;
  h+='</div>';
  _frhCurAnalyse=an;

  h+=_frhSyntheseHtml(R, reelle, ent, catalog, wanted);

  // ── Tableau compteurs jours (5 colonnes) ──
  const five=['CONGE','FERIES','COMPENSATION','JOURS DE PONT','REPOS 38H','REPOS 36H','REPOS'].filter(k=>R[k]);
  h+='<div class="card" style="margin-bottom:16px"><h3>Compteurs (jours)</h3><div style="overflow-x:auto"><table class="frh-table"><tr><th>Rubrique</th><th>Réserve</th><th>Report</th><th>Droit</th><th>Pris</th><th>Réduction</th><th>Solde</th></tr>';
  five.forEach(k=>{ const x=R[k]; const adj=x.ajustements||{}; const red=Object.entries(adj).filter(([n])=>n.startsWith('Réduction 19')).reduce((a,[,v])=>a+v,0);
    const adjTxt=Object.entries(adj).filter(([,v])=>v).map(([n,v])=>`${n} ${_frhFmtJ(v)}`).join(' · ');
    const rl=reelle[k];
    const soldeTxt=rl?`${_frhFmtJ(x.solde)}<div style="font-size:10px;color:var(--muted)">réel : <b class="${_frhCls(rl.solde_actualise)}">${_frhFmtJ(rl.solde_actualise)}</b> (${rl.jours_depuis} j pris dans l'app depuis${rl.approx?', réduction non recalculée':''})</div>`:_frhFmtJ(x.solde);
    h+=`<tr><td><b>${(info[k]||{}).label||k}</b>${adjTxt?`<div style="font-size:10px;color:var(--muted)">${adjTxt}</div>`:''}</td><td>${_frhFmtJ(x.reserve)}</td><td class="${_frhCls(x.report)}">${_frhFmtJ(x.report)}</td><td>${_frhFmtJ(x.droit)}</td><td>${_frhFmtJ(x.pris)}</td><td>${red?_frhFmtJ(red):'—'}</td><td class="${_frhCls(x.solde)}">${soldeTxt}</td></tr>`; });
  const three=['EPARGNE-TEMPS','FORMATION','PROMO. SOCIALE'].filter(k=>R[k]);
  three.forEach(k=>{ const x=R[k]; const fm=x.unite==='min'?_frhFmtHM:_frhFmtJ;
    h+=`<tr><td><b>${(info[k]||{}).label||k}</b></td><td>—</td><td>—</td><td>${fm(x.droit)}</td><td>${fm(x.pris)}</td><td>—</td><td class="${_frhCls(x.solde)}">${fm(x.solde)}</td></tr>`; });
  const totals=Object.keys(R).filter(k=>R[k].total!==undefined);
  totals.forEach(k=>{ const x=R[k]; const rl=reelle[k];
    const totTxt=rl?`${_frhFmtJ(x.total)}<div style="font-size:10px;color:var(--muted)">réel : <b>${_frhFmtJ(rl.total_actualise)}</b> (+${rl.jours_depuis} j depuis)</div>`:_frhFmtJ(x.total);
    h+=`<tr><td><b>${(info[k]||{}).label||k}</b></td><td colspan="3"></td><td>${totTxt}</td><td colspan="2"></td></tr>`; });
  h+='</table></div><div style="font-size:10px;color:var(--muted);margin-top:8px">Solde = Réserve + Report + Droit − Pris − Réduction. « Réduction 19 j. abs » = 1 jour de repos 36h/38h retiré par tranche de 19 jours d\'absence (proratisé au régime).'
    +(Object.keys(reelle).length?' « réel » = compteur RH + jours saisis dans l\'app depuis la fin de période de cette fiche (recalculé à chaque affichage).':'')+'</div></div>';

  // ── Heures supp ──
  const hs=R['HEURES SUPP.'];
  if(hs){ h+=`<div class="card" style="margin-bottom:16px"><h3>Heures supplémentaires</h3><div style="display:flex;gap:18px;flex-wrap:wrap;font-size:13px">
      <div>Report N-1 <b>${_frhFmtHM(hs.report_n1_min||0)}</b></div><div>Réserve <b>${_frhFmtHM(hs.reserve_min||0)}</b></div>
      <div>Solde final <b class="${_frhCls(hs.solde_final_min||0)}">${_frhFmtHM(hs.solde_final_min||0)}</b></div></div>`;
    if(hs.mouvements&&hs.mouvements.length) h+=`<div class="frh-dates" style="margin-top:8px">${hs.mouvements.map(m=>`${_frhFmtDate(m.date)} <span class="${_frhCls(m.minutes)}">${m.minutes>0?'+':''}${_frhFmtHM(m.minutes)}</span>`).join(' · ')}</div>`;
    h+='</div>'; }

  // ── Rapprochement + dates ──
  h+='<div class="frh-grid">';
  Object.keys(R).forEach(k=>{ const x=R[k]; if(!x.dates||!x.dates.length) return; const rp=rap[k];
    let badge='';
    if(rp){ const nMiss=rp.rh_seulement.length, nExtra=rp.app_seulement.length;
      badge=(nMiss||nExtra)?`<span class="frh-badge warn">${nMiss} manquant(s) dans l'app · ${nExtra} en trop</span>`:`<span class="frh-badge ok">✓ concordance ${rp.communes}/${rp.nb_rh}</span>`; }
    h+=`<div class="card"><h3>${(info[k]||{}).label||k} — ${x.dates.length} date(s)${badge}</h3>`;
    h+=`<div class="frh-dates">${x.dates.map(d=>{ const miss=rp&&rp.rh_seulement.includes(d.date);
      return miss
        ? `<button type="button" class="frh-fixbtn" onclick="openDayModal('${d.date}')" title="Sur la fiche RH, absente de l'app — cliquez pour ouvrir ce jour et ajouter/corriger l'événement">⚠ ${_frhFmtDate(d.date)}${d.jours!==1?' ('+d.jours+'j)':''}</button>`
        : `<span>${_frhFmtDate(d.date)}${d.jours!==1?' ('+d.jours+'j)':''}</span>`;
    }).join(' ')}</div>`;
    if(rp&&rp.app_seulement.length) h+=`<div style="font-size:11px;margin-top:8px;color:var(--muted)">Dans l'app mais pas sur la fiche : ${rp.app_seulement.map(dt=>`<button type="button" class="frh-fixbtn extra" onclick="openDayModal('${dt}')" title="Enregistré dans l'app, absent de la fiche RH — normal si postérieur à l'impression (voir « réel » ci-dessus), sinon cliquez pour corriger">${_frhFmtDate(dt)}</button>`).join(' ')}</div>`;
    if(rp&&rp.rh_seulement.length) h+=`<div style="font-size:10px;margin-top:6px;color:var(--muted)">⚠ dates de la fiche RH sans événement correspondant dans l'app (${k.startsWith('REPOS')?'repos 36/38 du planning':'congés acceptés'}) — cliquez une date pour ouvrir ce jour et corriger manuellement.</div>`;
    h+='</div>'; });
  Object.keys(reelle).forEach(k=>{ const rl=reelle[k]; if(!rl.dates_depuis||!rl.dates_depuis.length) return;
    h+=`<div class="card"><h3>${(info[k]||{}).label||k} — depuis l'impression <span class="frh-badge warn">${rl.jours_depuis} jour(s)</span></h3>`;
    h+=`<div class="frh-dates">${rl.dates_depuis.map(dt=>`<button type="button" class="frh-fixbtn extra" onclick="openDayModal('${dt}')" title="Saisi dans l'app après la fin de période de cette fiche — cliquez pour vérifier ou corriger ce jour">${_frhFmtDate(dt)}</button>`).join(' ')}</div>`;
    h+=`<div style="font-size:10px;margin-top:6px;color:var(--muted)">Jours pris dans l'app depuis la fin de période de la fiche (le PDF ne les couvre pas encore) — vérifiez chaque date, corrigez si besoin.</div>`;
    h+='</div>'; });
  Object.keys(autres).forEach(code=>{ const rl=autres[code]; if(!rl.dates_depuis||!rl.dates_depuis.length) return;
    h+=`<div class="card"><h3>${rl.label} — depuis l'impression <span class="frh-badge warn">${rl.jours_depuis} jour(s)</span></h3>`;
    h+=`<div class="frh-dates">${rl.dates_depuis.map(dt=>`<button type="button" class="frh-fixbtn extra" onclick="openDayModal('${dt}')" title="Saisi dans l'app après la fin de période de cette fiche — sans rubrique officielle sur le PDF RH — cliquez pour vérifier ou corriger ce jour">${_frhFmtDate(dt)}</button>`).join(' ')}</div>`;
    h+=`<div style="font-size:10px;margin-top:6px;color:var(--muted)">Sans rubrique correspondante sur la fiche RH officielle (ex. Grève) — jours saisis dans l'app depuis la fin de période, à titre informatif.</div>`;
    h+='</div>'; });
  h+='</div>';
  body.innerHTML=h;
}
let _frhCurAnalyse=null;
function _frhShowAnalyse(){
  if(!_frhCurAnalyse) return;
  document.getElementById('frh-analyse-body').innerHTML=
    `<div style="margin-bottom:10px;color:var(--muted)">Rapprochement enregistré au moment du dernier import de cette fiche.</div>`
    + _frhAnalyseHtml(_frhCurAnalyse);
  openModal('frh-analyse-modal');
}
function _frhAnalyseHtml(analyse, dateStyle){
  // dateStyle: fonction (date)=>label, permet de réutiliser hors modale
  if(!analyse) return '';
  if(analyse.ok) return '<div style="color:#4ade80">✓ Aucun écart : tout ce qui est saisi dans l\'app depuis le 1er janvier correspond à la fiche RH.</div>';
  return analyse.details.map(d=>{
    const cls=d.type==='manquant_app'?'frh-fixbtn':'frh-fixbtn extra';
    const tip=d.type==='manquant_app'
      ? "Sur la fiche RH, absente de l'app — cliquez pour ouvrir ce jour et ajouter/corriger l'événement"
      : "Dans l'app, absente de la fiche RH — cliquez pour vérifier/corriger ce jour, ou contrôler auprès du service du personnel";
    return `<div style="margin-bottom:12px"><b>${d.label}</b><div style="color:var(--muted);margin:2px 0 6px">${d.message}</div>`
      +`<div class="frh-dates">${d.dates.map(dt=>`<button type="button" class="${cls}" onclick="openDayModal('${dt}')" title="${tip}">${_frhFmtDate(dt)}</button>`).join(' ')}</div></div>`;
  }).join('');
}
async function importFicheRH(inp){
  const file=inp.files&&inp.files[0]; inp.value=''; if(!file) return;
  if(!curAgent){ toast('Sélectionnez un agent','error'); return; }
  const fd=new FormData(); fd.append('pdf',file);
  toast('Lecture du PDF…');
  const r=await fetch(`/api/fiche_rh/${curAgent}/import`,{method:'POST',body:fd});
  const j=await r.json().catch(()=>({error:'Réponse invalide'}));
  if(!r.ok){ toast(j.error||'Import impossible','error'); return; }
  toast(`Fiche ${j.year} importée${j.remplace?' (ancienne version remplacée)':''} — ${j.nb_rubriques} rubriques`);
  document.getElementById('frh-year').value=String(j.year);
  renderFicheRH();
  const a=j.analyse;
  document.getElementById('frh-analyse-body').innerHTML=
    `<div style="margin-bottom:10px;color:var(--muted)">Rapprochement de la fiche ${j.year} (période cumulée depuis le 1er janvier) avec tout ce qui est saisi dans l'app — y compris les congés/maladies entrés depuis le précédent import.</div>`
    + _frhAnalyseHtml(a);
  openModal('frh-analyse-modal');
}
async function applyFicheRH(year){
  const p=await fetch(`/api/fiche_rh/${curAgent}/${year}`).then(r=>r.json());
  const c=(p.fiche.rubriques||{}).CONGE||{};
  if(c.droit===undefined){ toast('Rubrique CONGE absente','error'); return; }
  const rel=Math.max(0,Math.round((c.report||0)+(c.reserve||0)));
  if(!confirm(`Recopier dans l'app pour ${year} :\n• Quota vacances = ${Math.round(c.droit)} j (droit RH)\n• Reliquat = ${rel} j (report + réserve RH)\n\nCela remplace les valeurs saisies manuellement. Continuer ?`)) return;
  const r=await fetch(`/api/fiche_rh/${curAgent}/${year}/apply`,{method:'POST'});
  const j=await r.json().catch(()=>({}));
  if(r.ok){ toast(`Quota ${j.apres.vacances} j / reliquat ${j.apres.reliquat} j appliqués (visibles dans le calendrier)`); }
  else toast(j.error||'Erreur','error');
}
async function deleteFicheRH(year){
  if(!confirm(`Retirer la fiche RH ${year} de l'app ? (le PDF n'est pas touché, vos congés non plus)`)) return;
  await fetch(`/api/fiche_rh/${curAgent}/${year}`,{method:'DELETE'});
  document.getElementById('frh-year').value=''; renderFicheRH();
}

// ─────────────── ÉCHANGES DE SERVICE ───────────────
let _exchFilter = 'all';
let _allExchanges = [];

async function renderExchanges() {
  const balArea = document.getElementById('exch-balance-area');
  const listEl  = document.getElementById('exch-list');
  if(!curAgent){
    balArea.innerHTML = '<div style="color:var(--muted);padding:20px 0">Sélectionnez un agent pour voir les échanges.</div>';
    listEl.innerHTML  = ''; return;
  }
  const [exs, balance] = await Promise.all([
    fetch(`/api/exchanges/${curAgent}`).then(r=>r.json()),
    fetch(`/api/exchanges/${curAgent}/balance`).then(r=>r.json()),
  ]);
  _allExchanges = exs;
  renderExchangeBalance(balance);
  renderExchangeList(_allExchanges, _exchFilter);
}

function renderExchangeBalance(balance) {
  const area = document.getElementById('exch-balance-area');
  let html = '<div class="exch-balance-grid">';
  // Hiérarchie
  const hp = balance.a_rendre ?? balance.hierarchie_pending ?? 0;
  const old = balance.plus_ancien_jours || 0;
  html += `<div class="exch-balance-card" ${hp>0?'style="border-color:var(--red)"':''}>
    <div class="ebc-title">🏛 Planning</div>
    <div class="ebc-num" style="color:${hp>0?'var(--red)':'var(--green)'}">${hp}</div>
    <div class="ebc-sub">jour${hp>1?'s':''} à rendre par le planning${hp>0?` — le plus ancien depuis ${old} j : à réclamer au plus vite`:''}</div>
  </div>`;
  // Collègues
  const cols = balance.collegues || {};
  const names = Object.keys(cols);
  if(names.length===0){
    html += `<div class="exch-balance-card">
      <div class="ebc-title">👥 Collègues</div>
      <div class="ebc-num" style="color:var(--green)">0</div>
      <div class="ebc-sub">aucun échange en cours</div>
    </div>`;
  } else {
    names.forEach(name=>{
      const c   = cols[name];
      const bal = c.balance;
      const bC  = bal>0?'var(--green)':(bal<0?'var(--red)':'var(--muted)');
      const bTxt= bal>0?`me doit ${bal}`:(bal<0?`je dois ${-bal}`:'soldé');
      html += `<div class="exch-balance-card">
        <div class="ebc-title">👤 ${name}</div>
        <div class="ebc-num" style="color:${bC}">${Math.abs(bal)}</div>
        <div class="ebc-sub">${bTxt} service${Math.abs(bal)>1?'s':''}</div>
      </div>`;
    });
  }
  html += '</div>';
  area.innerHTML = html;
}

const POSTE_COLORS={M:'var(--red)',S:'var(--orange)',N:'#818cf8','12H':'#a78bfa','08H':'#2dd4bf',R:'var(--green)'};
function posteTag(p){ if(!p)return''; const c=POSTE_COLORS[p]||'var(--muted)'; return `<span style="font-size:11px;font-weight:800;color:${c};margin-left:4px">${p}</span>`;}

function renderExchangeList(exs, filter) {
  const list = document.getElementById('exch-list');
  const data  = filter==='all' ? exs : exs.filter(e=>e.status===filter);
  if(!data.length){
    list.innerHTML = `<div style="color:var(--muted);text-align:center;padding:30px;background:var(--card);border-radius:10px;border:1px solid var(--border)">Aucun échange enregistré.</div>`;
    return;
  }
  list.innerHTML = data.map(ex=>{
    const isHier = ex.type==='hierarchie';
    const isDone = ex.status==='done';
    const ds     = new Date(ex.date_service+'T00:00:00');
    const dsf    = ds.toLocaleDateString('fr-BE',{day:'2-digit',month:'2-digit',year:'numeric'});
    // Type badge
    const dir    = ex.direction;
    const typeCls= isHier?'hier':(dir==='donne'?'col-donne':'col-recu');
    const typeTxt= isHier?'🏛 Planning':(dir==='donne'?'↗ J\'ai donné':'↙ J\'ai reçu');
    // Who
    const who    = isHier?'<span style="color:var(--muted);font-style:italic">Planning'+(ex.jour_prevu?' — prévu ce jour : '+ex.jour_prevu:'')+'</span>'
      :`<span style="font-weight:800">${ex.colleague||'?'}</span>`;
    // Remboursement
    let rembHtml = '';
    if(isDone && ex.date_remboursement){
      const dr  = new Date(ex.date_remboursement+'T00:00:00');
      const drf = dr.toLocaleDateString('fr-BE',{day:'2-digit',month:'2-digit',year:'numeric'});
      rembHtml  = `<span style="font-size:11px;color:var(--green);margin-left:10px">✅ rembours. ${drf}${ex.poste_remboursement?posteTag(ex.poste_remboursement):''}</span>`;
    }
    let statusHtml = `<div class="exr-status ${ex.status}">${isDone?'✅ Soldé':'⏳ En attente'}</div>`;
    if(isHier && ex.a_rendre!==false){
      const att = ex.attente_jours;
      const urgent = !isDone && att!==null && att>=14;
      statusHtml = isDone
        ? '<div class="exr-status done">✅ Jour rendu</div>'
        : `<div class="exr-status pending" style="${urgent?'background:rgba(220,38,38,.25);color:#fecaca':''}">⚠ À rendre${att!==null?` · depuis ${att} j`:''}</div>`;
    } else if(isHier){
      statusHtml = '<div class="exr-status done">✅ Pas de jour à rendre</div>';
    }
    return `<div class="exch-row">
      <div class="exr-date">${dsf}</div>
      <div class="exr-type ${typeCls}">${typeTxt}</div>
      <div class="exr-who">${who}${posteTag(ex.poste_service)}${rembHtml}</div>
      ${ex.note?`<div class="exr-note" title="${ex.note}">📝 ${ex.note}</div>`:''}
      ${statusHtml}
      <div class="exr-actions">
        ${!isDone?`<button class="btn btn-sm btn-green" onclick="markRepaid('${ex.id}')" title="Le planning m'a rendu un jour / échange remboursé">✓ Jour rendu</button>`:''}
        <button class="btn btn-sm btn-danger" onclick="deleteExchange('${ex.id}')" title="Supprimer">🗑</button>
      </div>
    </div>`;
  }).join('');
}

function filterExchanges(f,btn){
  _exchFilter=f;
  document.querySelectorAll('.exch-filter button').forEach(b=>b.classList.remove('active'));
  if(btn) btn.classList.add('active');
  renderExchangeList(_allExchanges,f);
}

function onExTypeChange(){
  const t=document.getElementById('ex-type').value;
  document.getElementById('ex-collegue-section').style.display=t==='collegue'?'block':'none';
  document.getElementById('ex-hier-section').style.display=t==='hierarchie'?'block':'none';
  if(t==='hierarchie') onExDateChange();
}
// Ce qui était prévu ce jour-là : décide si le jour est « à rendre »
async function onExDateChange(){
  if(document.getElementById('ex-type').value!=='hierarchie') return;
  const d=document.getElementById('ex-date-service').value;
  const hint=document.getElementById('ex-prevu-hint');
  if(!d||!curAgent){ hint.textContent=''; return; }
  const r=await fetch(`/api/exchanges/${curAgent}/preview/${d}`).then(x=>x.json()).catch(()=>null);
  if(!r||r.error){ hint.textContent=''; return; }
  document.getElementById('ex-a-rendre').checked=!!r.prevu_repos;
  hint.innerHTML = r.prevu_repos
    ? `Ce jour-là, vous n'étiez <b>pas censé travailler</b> (${r.label}) : le planning doit vous le rendre au plus vite.`
    : `Ce jour-là, vous deviez travailler (${r.label}) : simple changement de poste, rien à rendre (décochez/cochez si besoin).`;
}

function openExchangeModal(){
  document.getElementById('ex-type').value          = 'collegue';
  document.getElementById('ex-direction').value     = 'donne';
  document.getElementById('ex-colleague').value     = '';
  document.getElementById('ex-date-service').value  = new Date().toISOString().slice(0,10);
  document.getElementById('ex-poste-service').value = 'M';
  document.getElementById('ex-date-remb').value     = '';
  document.getElementById('ex-poste-remb').value    = '';
  document.getElementById('ex-note').value          = '';
  document.getElementById('ex-collegue-section').style.display='block';
  document.getElementById('ex-hier-section').style.display='none';
  document.getElementById('ex-prevu-hint').textContent='';
  document.getElementById('exchange-modal').classList.add('open');
}

async function saveExchange(){
  if(!curAgent) return;
  const type = document.getElementById('ex-type').value;
  const colleague = (document.getElementById('ex-colleague').value||'').trim();
  if(type==='collegue' && !colleague){ toast('Nom du collègue requis','error'); return; }
  const dateService = document.getElementById('ex-date-service').value;
  if(!dateService){ toast('Date du service requise','error'); return; }
  const payload = {
    agent_id:            curAgent,
    type,
    direction:           document.getElementById('ex-direction').value,
    date_service:        dateService,
    poste_service:       document.getElementById('ex-poste-service').value,
    colleague,
    date_remboursement:  document.getElementById('ex-date-remb').value||null,
    poste_remboursement: document.getElementById('ex-poste-remb').value||null,
    note:                document.getElementById('ex-note').value.trim(),
  };
  if(type==='hierarchie') payload.a_rendre = document.getElementById('ex-a-rendre').checked;
  const r = await fetch('/api/exchanges',{
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(payload)
  });
  if(r.ok){
    // Le planning a demandé un poste : le calendrier montre ce poste (si coché)
    if(type==='hierarchie' && document.getElementById('ex-apply-cal').checked
       && ['M','S','N'].includes(payload.poste_service)){
      await fetch(`/api/shift_override/${curAgent}/${dateService}`,{method:'PUT',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({shift:payload.poste_service})});
    }
    closeModal('exchange-modal'); toast('Échange enregistré ✅'); renderExchanges(); majBadgeEchanges();
    if(curView==='calendar') refresh();
  }
  else toast('Erreur','error');
}

let _repayId=null;
function markRepaid(eid){
  const ex=_allExchanges.find(e=>e.id===eid); if(!ex) return;
  _repayId=eid;
  document.getElementById('rp-date').value=new Date().toISOString().slice(0,10);
  document.getElementById('rp-poste').value=ex.type==='hierarchie'?'R':'';
  document.getElementById('rp-cal-row').style.display=ex.type==='hierarchie'?'flex':'none';
  document.getElementById('rp-apply-cal').checked=ex.type==='hierarchie';
  document.getElementById('repay-modal').classList.add('open');
}
async function confirmRepay(){
  const dateRemb=document.getElementById('rp-date').value;
  if(!dateRemb){ toast('Date requise','error'); return; }
  const posteRemb=document.getElementById('rp-poste').value;
  const ex=_allExchanges.find(e=>e.id===_repayId);
  const r = await fetch(`/api/exchanges/${_repayId}`,{
    method:'PATCH', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({date_remboursement: dateRemb, poste_remboursement: posteRemb||null})
  });
  if(r.ok){
    if(ex && ex.type==='hierarchie' && posteRemb==='R' && document.getElementById('rp-apply-cal').checked){
      await fetch(`/api/shift_override/${curAgent}/${dateRemb}`,{method:'PUT',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({shift:'R'})});
    }
    closeModal('repay-modal'); toast('Jour rendu enregistré ✅'); renderExchanges(); majBadgeEchanges();
    if(curView==='calendar') refresh();
  }
  else toast('Erreur','error');
}

// Pastille d'alerte : jours à rendre par le planning
async function majBadgeEchanges(first){
  if(!curAgent) return;
  const b=await fetch(`/api/exchanges/${curAgent}/balance`).then(r=>r.json()).catch(()=>null);
  const el=document.getElementById('nav-ech-badge'); if(!el||!b) return;
  const n=b.a_rendre||0;
  el.style.display=n?'inline-block':'none'; el.textContent=n;
  if(n && first) toast(`⚠ ${n} jour${n>1?'s':''} à rendre par le planning (le plus ancien depuis ${b.plus_ancien_jours} j)`,'error');
}

// ── HEURES REPRISES ──
const fmtHM=m=>{m=parseInt(m)||0;return Math.floor(m/60)+' h '+String(m%60).padStart(2,'0');};
const fmtFR=iso=>{if(!iso)return'';const p=iso.split('-');return p[2]+'/'+p[1]+'/'+p[0];};
async function renderHeures(){
  if(!curAgent) return;
  const dt=document.getElementById('hr-date'); if(dt&&!dt.value) dt.value=new Date().toISOString().slice(0,10);
  const j=await fetch(`/api/reprises/${curAgent}`).then(r=>r.json()).catch(()=>null);
  if(!j) return;
  const an=String(new Date().getFullYear());
  let tot=`<div class="exch-balance-card"><div class="ebc-title">Total général repris</div><div class="ebc-num" style="color:var(--green)">${fmtHM(j.total_minutes)}</div><div class="ebc-sub">${j.items.length} reprise${j.items.length>1?'s':''} enregistrée${j.items.length>1?'s':''}</div></div>`;
  Object.keys(j.par_annee).sort().reverse().forEach(a=>{
    tot+=`<div class="exch-balance-card"><div class="ebc-title">Année ${a}${a===an?' (en cours)':''}</div><div class="ebc-num">${fmtHM(j.par_annee[a])}</div><div class="ebc-sub">repris en ${a}</div></div>`;
  });
  document.getElementById('hr-totaux').innerHTML=tot;
  document.getElementById('hr-list').innerHTML = j.items.length ? j.items.map(r=>`
    <div class="exch-row"><div class="exr-date">${fmtFR(r.date)}</div>
      <div class="exr-who">${fmtHM(r.minutes)} reprises${r.note?` <span class="exr-note" style="display:inline" title="${r.note}">📝 ${r.note}</span>`:''}</div>
      <div class="exr-actions"><button class="btn btn-sm btn-danger" onclick="delReprise('${r.id}')" title="Supprimer">🗑</button></div></div>`).join('')
    : '<div style="color:var(--muted);text-align:center;padding:30px;background:var(--card);border-radius:10px;border:1px solid var(--border)">Aucune reprise d\'heures enregistrée.</div>';
}
async function addReprise(){
  const body={date:document.getElementById('hr-date').value,heures:document.getElementById('hr-h').value,
              minutes:document.getElementById('hr-m').value,note:document.getElementById('hr-note').value.trim()};
  const r=await fetch(`/api/reprises/${curAgent}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const j=await r.json().catch(()=>({}));
  if(!r.ok){ toast(j.error||'Erreur','error'); return; }
  document.getElementById('hr-h').value=0; document.getElementById('hr-m').value=0; document.getElementById('hr-note').value='';
  toast('Reprise enregistrée ✅'); renderHeures();
}
async function delReprise(id){
  if(!confirm('Supprimer cette reprise d\'heures ?')) return;
  const r=await fetch(`/api/reprises/${curAgent}/${id}`,{method:'DELETE'});
  if(r.ok){ toast('Supprimée'); renderHeures(); } else toast('Erreur','error');
}

async function deleteExchange(eid){
  if(!confirm('Supprimer cet échange de service ?')) return;
  const r = await fetch(`/api/exchanges/${eid}`,{method:'DELETE'});
  if(r.ok){ toast('Supprimé'); renderExchanges(); }
  else toast('Erreur','error');
}

// ── KEYBOARD ──
document.addEventListener('keydown',e=>{if(e.key==='Escape'){
  document.querySelectorAll('.modal-overlay.open').forEach(m=>m.classList.remove('open'));
}});

// ── Popup remarque au survol (PC uniquement ; sur mobile = alerte dans le modal) ──
(function(){
  const canHover = window.matchMedia('(hover:hover)').matches;
  if(!canHover) return;
  let pop=null;
  function ensure(){
    if(!pop){ pop=document.createElement('div'); pop.id='rem-pop';
      pop.innerHTML='<div class="rp-h">📌 Remarque</div><div class="rp-body"></div>';
      document.body.appendChild(pop); }
    return pop;
  }
  document.addEventListener('mouseover',e=>{
    const el=e.target.closest && e.target.closest('[data-rem]'); if(!el) return;
    const p=ensure();
    p.querySelector('.rp-body').textContent=decodeURIComponent(el.getAttribute('data-rem'));
    const r=el.getBoundingClientRect();
    const pw=Math.min(240,window.innerWidth-16);
    let left=r.left; if(left+pw>window.innerWidth-8) left=window.innerWidth-8-pw; if(left<8) left=8;
    let top=r.bottom+6; p.style.display='block';
    if(top+p.offsetHeight>window.innerHeight-8) top=r.top-p.offsetHeight-6;
    p.style.left=left+'px'; p.style.top=top+'px';
  });
  document.addEventListener('mouseout',e=>{
    if(e.target.closest && e.target.closest('[data-rem]') && pop) pop.style.display='none';
  });
})();

// Âge exact (mois ET jour pris en compte) à partir d'une date AAAA-MM-JJ
function ageExact(iso){
  const p=String(iso||'').split('-').map(Number);
  if(p.length!==3||!p[0]) return '?';
  const t=new Date();
  let a=t.getFullYear()-p[0];
  if((t.getMonth()+1)<p[1] || ((t.getMonth()+1)===p[1] && t.getDate()<p[2])) a--;
  return a;
}
// Compte existant sans date de naissance : on la demande (aucune donnée modifiée par ailleurs)
async function ensureBirthDate(){
  const me = await fetch('/api/auth/me').then(r=>r.json()).catch(()=>({}));
  if(!me.logged_in || me.birth_date) return;
  document.getElementById('birth-overlay').style.display='flex';
}
async function saveBirthDate(){
  const v=document.getElementById('birth-input').value;
  const err=document.getElementById('birth-error');
  if(!v){ err.textContent='Indiquez votre date de naissance complète.'; err.style.display='block'; return; }
  const r=await fetch('/api/agents/'+curAgent,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({birth_date:v})});
  const j=await r.json().catch(()=>({}));
  if(!r.ok){ err.textContent=j.error||'Erreur'; err.style.display='block'; return; }
  document.getElementById('birth-overlay').style.display='none';
  toast('Date de naissance enregistrée ✅');
  loadAgents && loadAgents();
  refresh();
}

// ── AUTH PAR AGENT ────────────────────────────────────────────
let _authMode = 'login';
function authMode(m){
  _authMode = m;
  const reg = m === 'register';
  document.getElementById('register-fields').style.display = reg ? 'block' : 'none';
  document.getElementById('auth-submit').textContent = reg ? 'Créer mon compte' : 'Connexion';
  document.getElementById('auth-error').style.display = 'none';
  const tl = document.getElementById('tab-login'), tr = document.getElementById('tab-register');
  tl.style.background = reg ? 'transparent' : '#3b82f6'; tl.style.color = reg ? '#94a3b8' : '#fff';
  tl.style.border = reg ? '1px solid #475569' : 'none';
  tr.style.background = reg ? '#3b82f6' : 'transparent'; tr.style.color = reg ? '#fff' : '#94a3b8';
  tr.style.border = reg ? 'none' : '1px solid #475569';
}
function _authErr(msg){
  const e = document.getElementById('auth-error');
  e.textContent = msg; e.style.display = 'block';
}
async function doAuth(){
  const id  = document.getElementById('auth-id').value.trim().toUpperCase();
  const pin = document.getElementById('auth-pin').value.trim();
  if(!id || !pin){ _authErr('Identifiant et PIN obligatoires'); return; }
  let url, payload;
  if(_authMode === 'register'){
    const name = document.getElementById('auth-name').value.trim();
    if(!name){ _authErr('Nom obligatoire'); return; }
    const r45 = document.getElementById('auth-45').value;
    if(!document.getElementById('auth-birth').value){ _authErr('Date de naissance obligatoire'); return; }
    payload = { id, pin, name,
      offset: parseInt(document.getElementById('auth-offset').value),
      regime_4_5: r45 === '' ? null : parseInt(r45),
      birth_date: document.getElementById('auth-birth').value };
    url = '/api/auth/register';
  } else {
    payload = { id, pin };
    url = '/api/auth/login';
  }
  const r = await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const j = await r.json().catch(()=>({}));
  if(r.ok){
    document.getElementById('login-overlay').style.display = 'none';
    document.getElementById('auth-pin').value = '';
    init();
  } else {
    _authErr(j.error || 'Erreur');
  }
}
async function doLogout(){
  await fetch('/api/auth/logout',{method:'POST'});
  location.reload();
}

(async function checkAuth(){
  const me = await fetch('/api/auth/me').then(r=>r.json()).catch(()=>({logged_in:false}));
  if(me.logged_in){
    document.getElementById('login-overlay').style.display = 'none';
    init();
  } else {
    authMode('login');
    document.getElementById('login-overlay').style.display = 'flex';
    document.getElementById('auth-id').focus();
  }
})();
</script>
<script>
/* ── Notification de mise à jour ─────────────────────────────────────────
   Avant : rechargement forcé et silencieux toutes les 2 s (l'agent perdait
   sa saisie en cours et n'était jamais informé). Maintenant : bandeau visible
   avec un bouton, l'agent choisit quand actualiser.
   Vérification toutes les 60 s + à chaque retour sur l'app (onglet/PWA). */
window.APP_VERSION = null;
(function(){
  function showUpdateBanner(){
    if(document.getElementById('update-banner')) return;
    const b=document.createElement('div');
    b.id='update-banner';
    b.style.cssText='position:fixed;left:50%;transform:translateX(-50%);bottom:18px;'
      +'z-index:10000;background:#1e40af;color:#fff;padding:12px 16px;border-radius:10px;'
      +'display:flex;align-items:center;gap:14px;font-size:14px;max-width:92vw;'
      +'box-shadow:0 6px 24px rgba(0,0,0,.45)';
    const txt=document.createElement('span');
    txt.textContent='🔄 Nouvelle version disponible';
    const btn=document.createElement('button');
    btn.textContent='Actualiser';
    btn.style.cssText='background:#fff;color:#1e40af;border:none;border-radius:7px;'
      +'padding:7px 14px;font-weight:700;cursor:pointer;white-space:nowrap';
    btn.onclick=()=>location.reload();
    const close=document.createElement('span');
    close.textContent='✕';
    close.title='Plus tard';
    close.style.cssText='cursor:pointer;opacity:.75;font-size:16px';
    close.onclick=()=>b.remove();
    b.appendChild(txt); b.appendChild(btn); b.appendChild(close);
    document.body.appendChild(b);
  }
  /* Confirmation après coup : si l'app était FERMÉE pendant le déploiement,
     l'agent n'aurait rien vu. On compare la version au dernier lancement
     (mémorisée sur l'appareil) et on confirme la mise à jour. */
  function showUpdatedToast(txt){
    const b=document.createElement('div');
    b.style.cssText='position:fixed;left:50%;transform:translateX(-50%);bottom:18px;'
      +'z-index:10000;background:#15803d;color:#fff;padding:11px 16px;border-radius:10px;'
      +'font-size:13.5px;max-width:92vw;box-shadow:0 6px 24px rgba(0,0,0,.45)';
    b.textContent='✅ Application mise à jour — version du '+txt;
    document.body.appendChild(b);
    setTimeout(()=>b.remove(),7000);
  }
  const _KEY='app_version_seen';
  function check(){
    fetch('/dev-version',{cache:'no-store'}).then(r=>r.json()).then(d=>{
      if(window.APP_VERSION===null){
        window.APP_VERSION=d.v;
        let seen=null;
        try{ seen=parseInt(localStorage.getItem(_KEY)||'',10)||null; }catch(e){}
        if(seen && seen!==d.v){
          const dt=new Date(d.v*1000);
          showUpdatedToast(dt.toLocaleDateString('fr-BE')+' à '
            +dt.toLocaleTimeString('fr-BE',{hour:'2-digit',minute:'2-digit'}));
        }
        try{ localStorage.setItem(_KEY,String(d.v)); }catch(e){}
        return;
      }
      if(d.v!==window.APP_VERSION) showUpdateBanner();
    }).catch(()=>{});
  }
  check();
  setInterval(check,60000);
  document.addEventListener('visibilitychange',()=>{ if(!document.hidden) check(); });
})();
</script>
<script>
/* ── Avis de mise à jour : affiché UNE fois par version à chaque utilisateur ── */
(function(){
  const APP_VERSION='2026-10-09-service';
  const NEWS=[
    ['📌','<b>Service fixe corrigé</b> — un service fixe Matin/Soir ne change que les plages M/S de votre grille : '
        +'tous les repos (R, 36h, 38h) sont conservés. Le <b>4/5</b> s\'applique de la même façon qu\'avec le cycle.'],
    ['🏛','<b>Échanges avec le planning</b> — si le planning vous fait travailler un jour où vous ne deviez pas, '
        +'le jour est marqué <b>« à rendre »</b> (alerte, ancienneté, repère sur le calendrier) jusqu\'à ce que le planning vous le rende.'],
    ['⏱','<b>Heures reprises</b> — nouvel onglet pour indiquer chaque reprise d\'heures, avec le total général et par année.'],
    ['🎂','<b>Date de naissance</b> — obligatoire (calcul exact de l\'âge et des congés). Si elle manque sur votre compte, elle vous sera demandée une fois.'],
  ];
  function show(){
    if(localStorage.getItem('hm_seen_version')===APP_VERSION) return;
    const ov=document.createElement('div');
    ov.style.cssText='position:fixed;inset:0;background:rgba(0,0,0,.65);display:flex;'
      +'align-items:center;justify-content:center;z-index:9999;padding:16px';
    ov.innerHTML=
      '<div style="background:var(--card,#1e293b);color:var(--text,#e2e8f0);'
      +'border:1px solid var(--border,#334155);border-radius:14px;max-width:540px;width:100%;'
      +'padding:22px;box-shadow:0 10px 40px rgba(0,0,0,.5);max-height:85vh;overflow-y:auto">'
      +'<div style="font-size:17px;font-weight:800;margin-bottom:4px">🆕 Mise à jour de l\'application</div>'
      +'<div style="font-size:12px;color:var(--muted,#94a3b8);margin-bottom:14px">Nouveautés du 09/10/2026</div>'
      +NEWS.map(n=>'<div style="display:flex;gap:10px;margin-bottom:12px;font-size:13.5px;line-height:1.5">'
        +'<div style="font-size:20px;flex-shrink:0">'+n[0]+'</div><div>'+n[1]+'</div></div>').join('')
      +'<button id="wn-ok" style="margin-top:6px;width:100%;padding:11px;border:none;border-radius:9px;'
      +'background:#1e40af;color:#fff;font-weight:700;font-size:14px;cursor:pointer">OK, compris !</button>'
      +'</div>';
    document.body.appendChild(ov);
    document.getElementById('wn-ok').onclick=function(){
      localStorage.setItem('hm_seen_version',APP_VERSION);
      ov.remove();
    };
  }
  if(document.readyState==='loading') document.addEventListener('DOMContentLoaded',show);
  else show();
})();
</script>
</body>
</html>"""

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    host = "0.0.0.0"
    import socket
    local_ip = socket.gethostbyname(socket.gethostname())
    print("=" * 55)
    print("  HoraireManager — Prison de Namur / SPF Justice")
    print(f"  Local  : http://localhost:{port}")
    print(f"  Reseau : http://{local_ip}:{port}  <-- telephone/tablette")
    print("  Ctrl+C pour arrêter")
    print("=" * 55)
    app.run(host=host, port=port, debug=False, use_reloader=True)
