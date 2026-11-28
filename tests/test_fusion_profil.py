# -*- coding: utf-8 -*-
"""Fusion HoraireManager -> MEDEX du profil (équipe, 4/5, soldes, fiche RH).
Supabase MEDEX simulé en mémoire. MEDEX fait foi ; HoraireManager complète
seulement ce qui manque ; la copie d'avant fusion est conservée."""
import sys, os, re, copy, json, urllib.error
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'lib'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

S = {}
PANNE = {'reseau': False}


def _sb(method, path, token=None, body=None, prefer=None):
    if PANNE['reseau']:
        raise urllib.error.URLError('réseau coupé')
    if 'grant_type=password' in path:
        return {'user': {'id': 'u1'}, 'refresh_token': 'r1', 'access_token': 'a1', 'expires_in': 3600}
    if 'grant_type=refresh_token' in path:
        return {'refresh_token': 'r2', 'access_token': 'a2', 'expires_in': 3600}
    if method == 'GET':
        col = re.search(r'collection=eq\.([^&]+)', path).group(1)
        v = S.get(('u1', col))
        return [{'payload': copy.deepcopy(v)}] if v is not None else []
    S[(body['user_id'], body['collection'])] = copy.deepcopy(body['payload'])


FICHE_MX = {'fiche': {'annee': 2026, 'rubriques': {'CONGE': {'droit': 34.0, 'report': 0, 'reserve': 0}}},
            'importee_le': '2026-11-20', 'historique': [], 'analyse': {'ok': True}}


@pytest.fixture
def env(tmp_path):
    os.environ["DATA_DIR"] = str(tmp_path)
    import importlib
    import app_horaire as H
    importlib.reload(H)
    H.app.config["TESTING"] = True
    H._sb_http = _sb
    S.clear(); PANNE['reseau'] = False
    S[('u1', 'profiles')] = [{'id': 'p1', 'nom': 'DUPONT', 'prenom': 'Marie'}]
    S[('u1', 'horaire')] = {'p1': {'equipe': 4, 'team_offset': 21, 'regime_45': True, 'jour_45': 2,
                                   'work_regime': None, 'google': {'x': 1}}}
    S[('u1', 'quotas')] = {'p1': {'2026': {'conge_annuel': 34, 'maladie': 0, 'regime': '1/1'}}}
    S[('u1', 'fiches_rh')] = {'p1': {'2026': copy.deepcopy(FICHE_MX)}}
    hm = H.app.test_client()
    assert hm.post('/api/auth/register', json={'id': 'DUPONT', 'name': 'DUPONT Marie', 'pin': '1234',
                                               'offset': 0, 'birth_date': '1980-05-15'}).status_code == 200
    # données HoraireManager d'avant la fusion
    assert hm.put('/api/capitals/DUPONT/2026', json={'vacances': 28, 'maladie': 69}).status_code == 200
    assert hm.put('/api/capitals/DUPONT/2027', json={'vacances': 30}).status_code == 200
    assert hm.put('/api/reliquat/DUPONT/2026', json={'reliquat': 3}).status_code == 200
    autre = H.app.test_client()
    assert autre.post('/api/auth/register', json={'id': 'MARTIN', 'name': 'MARTIN Luc', 'pin': '1234',
                                                  'offset': 7, 'birth_date': '1975-03-02'}).status_code == 200
    assert hm.post('/api/medex/link', json={'email': 'a@b.be', 'password': 'x'}).status_code == 200
    return H, hm, autre, tmp_path


def _fichier(tmp_path):
    return json.load(open(tmp_path / 'agenda_data.json', encoding='utf-8'))


def test_medex_fait_foi_et_hm_complete(env):
    H, hm, _, tmp = env
    ag = hm.get('/api/agents').get_json()['DUPONT']
    assert ag['team_offset'] == 21 and ag['regime_4_5'] == 2          # équipe et 4/5 de MEDEX
    assert hm.get('/api/capitals/DUPONT/2026').get_json() == {'vacances': 34, 'maladie': 69}   # 0 MEDEX = non saisi
    assert hm.get('/api/capitals/DUPONT/2027').get_json() == {'vacances': 30}   # absent de MEDEX : gardé
    assert hm.get('/api/reliquat/DUPONT/2026').get_json()['reliquat'] == 3
    q = S[('u1', 'quotas')]['p1']
    assert q['2026'] == {'conge_annuel': 34, 'maladie': 69, 'regime': '1/1', 'reliquat': 3}   # rien d'écrasé
    assert q['2027'] == {'conge_annuel': 30}
    assert S[('u1', 'horaire')]['p1']['google'] == {'x': 1}           # connexion Google intacte
    assert S[('u1', 'fiches_rh')]['p1']['2026'] == FICHE_MX
    r = hm.get('/api/fiche_rh/DUPONT/2026')
    assert r.status_code == 200


def test_copie_avant_fusion_conservee(env):
    H, hm, _, tmp = env
    hm.get('/api/agents')
    av = _fichier(tmp)['agents']['DUPONT']['profil_avant_fusion']['vue']
    assert av['quotas']['2026'] == {'vacances': 28, 'maladie': 69, 'reliquat': 3}
    assert av['horaire']['team_offset'] == 0
    ag = hm.get('/api/agents').get_json()['DUPONT']
    assert 'medex' not in ag and 'profil_avant_fusion' not in ag   # jamais envoyé au navigateur


def test_modifs_hm_partent_dans_medex(env):
    H, hm, _, tmp = env
    assert hm.patch('/api/agents/DUPONT', json={'regime_4_5': 4}).status_code == 200
    assert S[('u1', 'horaire')]['p1']['jour_45'] == 4 and S[('u1', 'horaire')]['p1']['regime_45'] is True
    assert hm.patch('/api/agents/DUPONT', json={'regime_4_5': None}).status_code == 200
    assert S[('u1', 'horaire')]['p1']['regime_45'] is False
    assert hm.patch('/api/agents/DUPONT', json={'team_offset': 35}).status_code == 200
    h = S[('u1', 'horaire')]['p1']
    assert h['team_offset'] == 35 and h['equipe'] == 6 and h['google'] == {'x': 1}
    assert hm.put('/api/capitals/DUPONT/2026', json={'vacances': 33}).status_code == 200
    assert hm.put('/api/reliquat/DUPONT/2026', json={'reliquat': 5}).status_code == 200
    q = S[('u1', 'quotas')]['p1']['2026']
    assert q['conge_annuel'] == 33 and q['reliquat'] == 5 and q['maladie'] == 69 and q['regime'] == '1/1'
    assert _fichier(tmp)['capitals']['DUPONT']['2026']['vacances'] == 33


def test_modifs_medex_visibles_dans_hm(env):
    H, hm, _, tmp = env
    hm.get('/api/agents')
    S[('u1', 'quotas')]['p1']['2026']['conge_annuel'] = 36
    S[('u1', 'horaire')]['p1']['jour_45'] = 1
    H._MEDEX_PROFIL.clear()                      # cache de 10 s expiré
    assert hm.get('/api/capitals/DUPONT/2026').get_json()['vacances'] == 36
    assert hm.get('/api/agents').get_json()['DUPONT']['regime_4_5'] == 1


def test_fiche_rh_retiree_dans_hm_retiree_dans_medex(env):
    H, hm, _, tmp = env
    assert hm.delete('/api/fiche_rh/DUPONT/2026').status_code == 200
    assert '2026' not in S[('u1', 'fiches_rh')]['p1']


def test_medex_injoignable_rien_enregistre(env):
    H, hm, _, tmp = env
    hm.get('/api/agents')
    H._MEDEX_PROFIL.clear(); H._MEDEX_CACHE.clear()
    PANNE['reseau'] = True
    r = hm.put('/api/capitals/DUPONT/2026', json={'vacances': 10})
    assert r.status_code == 503
    assert _fichier(tmp)['capitals']['DUPONT']['2026']['vacances'] == 34
    assert S[('u1', 'quotas')]['p1']['2026']['conge_annuel'] == 34


def test_agent_non_relie_intact(env):
    H, hm, autre, tmp = env
    assert autre.patch('/api/agents/MARTIN', json={'regime_4_5': 3}).status_code == 200
    assert autre.put('/api/capitals/MARTIN/2026', json={'vacances': 20}).status_code == 200
    d = _fichier(tmp)
    assert d['agents']['MARTIN']['regime_4_5'] == 3 and d['capitals']['MARTIN']['2026'] == {'vacances': 20}
    assert 'MARTIN' not in json.dumps({str(k): v for k, v in S.items()})


def test_delier_garde_les_valeurs(env):
    H, hm, _, tmp = env
    hm.get('/api/agents')
    assert hm.delete('/api/medex/link').status_code == 200
    PANNE['reseau'] = True
    assert hm.get('/api/capitals/DUPONT/2026').get_json()['vacances'] == 34
    assert hm.put('/api/capitals/DUPONT/2026', json={'vacances': 31}).status_code == 200


def test_relier_a_nouveau_et_delier_gardent_la_copie(env):
    H, hm, _, tmp = env
    hm.get('/api/agents')
    H._MEDEX_TOKENS.clear(); H._MEDEX_REFRESH.clear()
    assert hm.post('/api/medex/link', json={'email': 'a@b.be', 'password': 'x'}).status_code == 200
    hm.get('/api/agents')
    assert _fichier(tmp)['agents']['DUPONT']['profil_avant_fusion']['vue']['horaire']['team_offset'] == 0
    assert hm.delete('/api/medex/link').status_code == 200
    assert _fichier(tmp)['agents']['DUPONT']['profil_avant_fusion']['vue']['quotas']['2026']['vacances'] == 28


def test_retrait_dans_medex_non_ressuscite(env):
    H, hm, _, tmp = env
    hm.get('/api/agents')
    del S[('u1', 'fiches_rh')]['p1']['2026']
    S[('u1', 'quotas')]['p1']['2026'].pop('reliquat')
    H._MEDEX_PROFIL.clear()
    hm.get('/api/agents')
    assert '2026' not in S[('u1', 'fiches_rh')]['p1']
    assert 'reliquat' not in S[('u1', 'quotas')]['p1']['2026']
    assert hm.get('/api/fiche_rh/DUPONT/2026').status_code == 404
    assert hm.get('/api/reliquat/DUPONT/2026').get_json()['reliquat'] == 0


def test_completion_ratee_refaite(env):
    H, hm, _, tmp = env
    # nouvelle fusion initiale sur un autre agent dont l'écriture échoue d'abord
    d = _fichier(tmp); d['agents']['DUPONT'].pop('profil_avant_fusion', None)
    json.dump(d, open(tmp / 'agenda_data.json', 'w', encoding='utf-8'))
    S[('u1', 'quotas')] = {'p1': {}}
    H._MEDEX_PROFIL.clear()
    orig = H._sb_http
    def casse(method, path, token=None, body=None, prefer=None):
        if method == 'POST' and body and body.get('collection') == 'quotas':
            raise urllib.error.URLError('coupure')
        return orig(method, path, token, body, prefer)
    H._sb_http = casse
    hm.get('/api/agents')
    assert 'profil_avant_fusion' not in _fichier(tmp)['agents']['DUPONT']
    H._sb_http = orig; H._MEDEX_PANNE.clear(); H._MEDEX_PROFIL.clear()
    hm.get('/api/agents')
    assert S[('u1', 'quotas')]['p1']['2027'] == {'conge_annuel': 30}
    assert 'profil_avant_fusion' in _fichier(tmp)['agents']['DUPONT']


def test_quotas_default_medex_respectes(env):
    H, hm, _, tmp = env
    S[('u1', 'quotas')] = {'default': {'2026': {'conge_annuel': 34, 'regime': '4/5', 'repos': 6}}}
    H._MEDEX_PROFIL.clear()
    assert hm.get('/api/capitals/DUPONT/2026').get_json()['vacances'] == 34
    hm.put('/api/capitals/DUPONT/2026', json={'vacances': 33})
    q = S[('u1', 'quotas')]
    assert q['p1']['2026']['conge_annuel'] == 33 and q['p1']['2026']['repos'] == 6
    assert q['default']['2026']['conge_annuel'] == 34


def test_regime45_sans_jour(env):
    H, hm, _, tmp = env
    S[('u1', 'horaire')]['p1']['jour_45'] = None
    H._MEDEX_PROFIL.clear()
    assert hm.get('/api/agents').get_json()['DUPONT']['regime_4_5'] is None


def test_compteur_medex_en_texte(env):
    H, hm, _, tmp = env
    S[('u1', 'quotas')]['p1']['2027'] = {'conge_annuel': '28', 'maladie': 0}
    H._MEDEX_PROFIL.clear()
    assert hm.get('/api/capitals/DUPONT/2027').get_json()['vacances'] == 28
    assert hm.get('/api/entitlements/DUPONT/2027').status_code == 200
    assert hm.get('/api/balance/DUPONT/2027').status_code == 200
    assert S[('u1', 'quotas')]['p1']['2027']['conge_annuel'] == '28'   # MEDEX non réécrit
