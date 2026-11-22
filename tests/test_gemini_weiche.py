# -*- coding: utf-8 -*-
"""v0.3.1: Gemini-Weiche der Transkription (3.8 Flash in `eu`, Rückfall 2.5 in der EU)."""
import asyncio
import importlib
import json

import pytest

import zb_shared.vertex_transkript as vt

NEU, ALT = "gemini-3.8-flash", "gemini-2.5-flash"


class _Antwort:
    def __init__(self, code, daten=None, text=""):
        self.status_code, self._d, self.text = code, daten, text

    def json(self):
        return self._d


def _ok(text, finish="STOP"):
    return _Antwort(200, {"candidates": [{"finishReason": finish, "content": {"parts": [
        {"text": "ich denke …", "thought": True}, {"text": text}]}}]})


@pytest.fixture
def m(monkeypatch):
    for k in ("VERTEX_GEMINI_LOCATIONS", "KI_GEMINI_NEU", "KI_GEMINI_REGION",
              "KI_GEMINI_DENKSTUFE", "KI_GEMINI_DENK_RESERVE", "VERTEX_GEMINI_MODEL"):
        monkeypatch.delenv(k, raising=False)
    mod = importlib.reload(vt)

    class _Creds:
        token, project_id = "t", "p"
    monkeypatch.setattr(mod, "_get_credentials", lambda: _Creds())

    async def _kein_warten(*a, **k):
        return None
    monkeypatch.setattr(mod.asyncio, "sleep", _kein_warten)
    yield mod
    importlib.reload(vt)


def _lauf(mod, monkeypatch, antworten, detail=True):
    aufrufe = []

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            aufrufe.append((url, json))
            return antworten.pop(0)
    monkeypatch.setattr(mod.httpx, "AsyncClient", _Client)
    f = mod.transcribe_audio_detail_async if detail else mod.transcribe_audio_async
    return asyncio.run(f("QUJD")), aufrufe


def _json(deutsch="Hallo", original="Merhaba", sprache="Türkisch"):
    return json.dumps({"deutsch": deutsch, "original": original, "sprache": sprache})


def test_reihenfolge_standard(m):
    assert m._versuche() == [(NEU, "eu", True), (ALT, "europe-west1", False),
                             (ALT, "europe-west4", False)]


def test_neu_antwortet_mit_3x_config(m, monkeypatch):
    r, a = _lauf(m, monkeypatch, [_ok(_json())])
    url, body = a[0]
    assert url.startswith("https://aiplatform.eu.rep.googleapis.com/v1/projects/p/locations/eu/")
    assert f"{NEU}:generateContent" in url
    cfg = body["generationConfig"]
    assert "temperature" not in cfg and cfg["thinkingConfig"] == {"thinkingLevel": "LOW"}
    assert cfg["maxOutputTokens"] == m.TRANSKRIPT_MAX_TOKENS + 4096
    assert r == {"text": "Hallo", "original": "Merhaba", "sprache": "Türkisch"}, "Denk-Teil ignoriert"


def test_404_faellt_auf_alt_und_sperrt(m, monkeypatch):
    r, a = _lauf(m, monkeypatch, [_Antwort(404, text="nicht freigeschaltet"), _ok(_json())])
    url2, body2 = a[1]
    assert url2.startswith("https://europe-west1-aiplatform.googleapis.com/") and ALT in url2
    assert body2["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert body2["generationConfig"]["temperature"] == 0.0
    assert r["text"] == "Hallo"
    # zweiter Aufruf: kein vergeblicher Versuch mehr
    r, a = _lauf(m, monkeypatch, [_ok(_json())])
    assert ALT in a[0][0] and len(a) == 1
    assert m._versuche()[-1] == (NEU, "eu", True), "gesperrtes Ziel bleibt als letzter Weg"


def test_429_erst_nach_wiederholung_gesperrt(m, monkeypatch):
    r, a = _lauf(m, monkeypatch, [_Antwort(429), _Antwort(429), _ok(_json())])
    assert [NEU in u for u, _ in a] == [True, True, False]
    assert m._gesperrt(NEU, "eu")


def test_5xx_sperrt_nicht(m, monkeypatch):
    _lauf(m, monkeypatch, [_Antwort(503), _Antwort(503), _ok(_json())])
    assert not m._gesperrt(NEU, "eu")


def test_abgeschnitten_beim_neuen_geht_zum_alten(m, monkeypatch):
    r, a = _lauf(m, monkeypatch, [_ok("{", finish="MAX_TOKENS"), _ok(_json())])
    assert ALT in a[1][0] and r["text"] == "Hallo"


def test_abgeschnitten_beim_alten_bleibt_fehler(m, monkeypatch):
    monkeypatch.setenv("KI_GEMINI_NEU", "")
    with pytest.raises(m.KiAntwortAbgeschnitten):
        _lauf(m, monkeypatch, [_ok("{", finish="MAX_TOKENS")])


def test_weiche_aus_und_nicht_eu_ziele(m, monkeypatch):
    monkeypatch.setenv("KI_GEMINI_NEU", "")
    assert m._versuche()[0] == (ALT, "europe-west1", False)
    monkeypatch.setenv("KI_GEMINI_NEU", "gemini-3.8-flash|global, gemini-3.8-flash|us, gemini-3.8-flash|europe-west4")
    assert m.gemini_ziele() == [(NEU, "europe-west4")]
    monkeypatch.setenv("KI_GEMINI_NEU", "gpt-5, gemini-2.5-flash")
    assert m.gemini_ziele() == []
    with pytest.raises(m.SpracheingabeNichtVerfuegbar):
        m._endpoint("us-central1", "p")
    with pytest.raises(m.SpracheingabeNichtVerfuegbar):
        m._endpoint("global", "p")


def test_denkstufe_aus_env(m, monkeypatch):
    monkeypatch.setenv("KI_GEMINI_DENKSTUFE", "medium")
    c = m.config_fuer(NEU, {"temperature": 0.0, "maxOutputTokens": 100,
                            "thinkingConfig": {"thinkingBudget": 0}})
    assert c == {"maxOutputTokens": 4196, "thinkingConfig": {"thinkingLevel": "MEDIUM"}}
    assert m.config_fuer(ALT, {"temperature": 0.0}) == {"temperature": 0.0}


def test_leere_antwort_beim_neuen_geht_zum_alten(m, monkeypatch):
    leer = _Antwort(200, {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [
        {"text": "nur gedacht", "thought": True}]}}]})
    aufrufe = []

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, headers=None, json=None):
            aufrufe.append(url)
            return [leer, _ok("Hallo")][len(aufrufe) - 1]
    monkeypatch.setattr(m.httpx, "AsyncClient", _Client)
    t = asyncio.run(m._generate([{"text": "x"}], {"maxOutputTokens": 10}))
    assert t == "Hallo" and NEU in aufrufe[0] and ALT in aufrufe[1]
