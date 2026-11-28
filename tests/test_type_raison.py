# -*- coding: utf-8 -*-
"""Type de congé et raison sur la grille du calendrier (pendant de MEDEX v1.59)."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'lib'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest


@pytest.fixture
def client(tmp_path):
    os.environ["DATA_DIR"] = str(tmp_path)
    import importlib
    import app_horaire
    importlib.reload(app_horaire)
    app_horaire.app.config["TESTING"] = True
    with app_horaire.app.test_client() as c:
        yield c


def _register(client, aid="AGENT-TR-001"):
    r = client.post("/api/auth/register",
                    json={"id": aid, "name": "Test TR", "pin": "1234", "offset": 0, "birth_date": "1980-05-15"})
    assert r.status_code == 200
    return r.get_json()["id"]


def test_type_et_raison_libelle_medex():
    import app_horaire as A
    assert A._type_et_raison({"code": "VAC", "label": "Congé annuel — demande 2026-012"}) == ("Congé annuel", "")
    assert A._type_et_raison({"code": "SOINS_FAM", "label": "Congé pour soins — DUPONT Marie",
                              "note": "pour mère"}) == ("Congé pour soins", "pour mère")
    t, r = A._type_et_raison({"code": "MIOF", "label": "", "note": "x" * 120})
    assert t == A.LEAVE_CATALOG["MIOF"]["label"] and len(r) == 80 and r.endswith("…")


def test_calendrier_expose_type_et_raison(client):
    aid = _register(client)
    r = client.post("/api/events", json={"agent_id": aid, "code": "MIOF",
                                         "date_start": "2026-11-10", "date_end": "2026-11-10",
                                         "note": "Enfant  malade"})
    assert r.status_code == 200
    cal = client.get(f"/api/calendar/{aid}/2026/11").get_json()
    j = next(d for d in cal["days"] if d["date"] == "2026-11-10")
    assert j["raison"] == "Enfant malade"
    assert j["type_label"]
    autre = next(d for d in cal["days"] if d["date"] == "2026-11-12")
    assert autre["type_label"] is None and autre["raison"] == ""


def test_grille_affiche_type_et_raison_echappes(client):
    _register(client)
    html = client.get("/").get_data(as_text=True)
    assert "function _escTxt" in html
    assert "reasonTxt=_escTxt((day.type_label||'')+(day.raison?' — '+day.raison:''))" in html
