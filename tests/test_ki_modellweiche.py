# -*- coding: utf-8 -*-
"""v0.3.0 - Modellweiche mit Ersatzliste (Port MA-App Build 967-969), netzwerkfrei mit Attrappen.

Geprueft: Familien/Liste/EU-Filter, Parameter je Zielmodell, Rueckfall-Kette (400/403/404/429,
Ablehnung, fehlendes Werkzeug), kein Wechsel bei 5xx, Sperre, Mantel (async/sync, with_options,
Durchreichen von stream/count_tokens, _zb_weiche), Geschwister-Client in Region `eu`,
Direktweg ohne Mantel, Getter im Vertex-Fall.
"""
from __future__ import annotations

import asyncio
import importlib
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from zb_shared import ki_client, ki_modelle  # noqa: E402

ALT = "claude-sonnet-4-5@20250929"
S55, S5, S46 = "claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6"


# ── Attrappen ───────────────────────────────────────────────────────────────
class _Fehler(Exception):
    status_code = 0


class NotFoundError(_Fehler):
    status_code = 404


class PermissionDeniedError(_Fehler):
    status_code = 403


class BadRequestError(_Fehler):
    status_code = 400


class RateLimitError(_Fehler):
    status_code = 429


class InternalServerError(_Fehler):
    status_code = 500


def _antwort(modell, werkzeug=None, ablehnung=False):
    inhalt = [SimpleNamespace(type="tool_use", name=werkzeug, id="t1", input={})] if werkzeug \
        else [SimpleNamespace(type="text", text="OK")]
    r = SimpleNamespace(model=modell, content=inhalt, stop_reason="end_turn")
    if ablehnung:
        r.stop_reason, r.content = "refusal", []
    return r


class _Regie:
    def __init__(self):
        self.aufrufe, self.verhalten, self.erzeugt = [], {}, []

    def antworte(self, region, kw):
        self.aufrufe.append((region, dict(kw)))
        v = self.verhalten.get(kw.get("model"))
        if isinstance(v, BaseException):
            raise v
        v = v or {}
        return _antwort(kw.get("model"), werkzeug=v.get("werkzeug"), ablehnung=v.get("ablehnung", False))


REGIE = _Regie()


class AsyncFakeMessages:
    def __init__(self, c):
        self._c = c

    async def create(self, **kw):
        return REGIE.antworte(self._c.region, kw)

    def stream(self, **kw):
        return ("stream", self._c.region, kw)

    def count_tokens(self, **kw):
        return ("zaehle", kw.get("model"))


class FakeMessages:
    def __init__(self, c):
        self._c = c

    def create(self, **kw):
        return REGIE.antworte(self._c.region, kw)


class AsyncAnthropicVertex:          # Klassenname wie im SDK -> gilt als Vertex
    def __init__(self, region=None, project_id=None, base_url=None, **kw):
        self.region, self.project_id, self.base_url = region, project_id, base_url
        self.timeout, self.max_retries = kw.get("timeout", 60), kw.get("max_retries", 2)
        self.credentials = kw.get("credentials")
        self.beta = "beta-roh"
        self.messages = AsyncFakeMessages(self)
        REGIE.erzeugt.append((type(self).__name__, region, base_url, project_id))

    def with_options(self, **kw):
        return type(self)(region=self.region, project_id=self.project_id, base_url=self.base_url,
                          timeout=kw.get("timeout", self.timeout), max_retries=kw.get("max_retries", self.max_retries))


class AnthropicVertex(AsyncAnthropicVertex):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.messages = FakeMessages(self)


class AsyncAnthropic:                # Direktweg
    def __init__(self, **kw):
        self.region = None
        self.messages = AsyncFakeMessages(self)


@pytest.fixture(autouse=True)
def umgebung(monkeypatch):
    for k in ("KI_WEICHE_AUS", "KI_SONNET_NEU", "KI_SONNET_REGION", "KI_HAIKU_NEU", "KI_HAIKU_REGION"):
        monkeypatch.delenv(k, raising=False)
    REGIE.__init__()
    ki_modelle._sperre.clear()
    yield
    ki_modelle._sperre.clear()


def _async(**kw):
    return ki_client.mit_weiche(AsyncAnthropicVertex(region="europe-west1", project_id="p", **kw))


def _lauf(c, **kw):
    kw.setdefault("max_tokens", 10)
    kw.setdefault("messages", [{"role": "user", "content": "x"}])
    return asyncio.run(c.messages.create(**kw))


def _modelle():
    return [kw["model"] for _, kw in REGIE.aufrufe]


# ── ki_modelle ──────────────────────────────────────────────────────────────
def test_familien():
    assert ki_modelle.familie(ALT) == "sonnet"
    assert ki_modelle.familie("claude-sonnet-4-5") == "sonnet"
    assert ki_modelle.familie("claude-sonnet-4-6") is None
    assert ki_modelle.familie("claude-sonnet-5-5") is None
    assert ki_modelle.familie("claude-opus-4-7") is None
    assert ki_modelle.familie("claude-haiku-4-5") == "haiku"


def test_standardliste_und_haiku_aus():
    assert ki_modelle.kandidaten_fuer("sonnet") == [(S55, "eu"), (S5, "eu"), (S46, "eu")]
    assert ki_modelle.kandidaten_fuer("haiku") == []
    assert ki_modelle.plane("claude-haiku-4-5", AsyncAnthropicVertex(region="europe-west1")) is None


def test_liste_aus_env_mit_eu_filter(monkeypatch):
    monkeypatch.setenv("KI_SONNET_NEU", "claude-sonnet-5-5, claude-sonnet-5|global ,claude-sonnet-4-6|europe-west4")
    p = ki_modelle.plane(ALT, AsyncAnthropicVertex(region="europe-west1"))
    assert p.ziele() == [(S55, "eu"), (S46, "europe-west4")], "global wird uebersprungen (EU-Linie)"


@pytest.mark.parametrize("region", ["global", "us", "us-east5", "Tippfehler"])
def test_nicht_eu_region_fail_closed(monkeypatch, region):
    monkeypatch.setenv("KI_SONNET_REGION", region)
    assert ki_modelle.plane(ALT, AsyncAnthropicVertex(region="europe-west1")) is None
    r = _lauf(_async(), model=ALT)
    assert r.model == ALT and _modelle() == [ALT] and REGIE.aufrufe[0][0] == "europe-west1"


def test_weiche_aus(monkeypatch):
    monkeypatch.setenv("KI_WEICHE_AUS", "1")
    r = _lauf(_async(), model=ALT, temperature=0.3)
    assert r.model == ALT and REGIE.aufrufe[0][1]["temperature"] == 0.3


def test_parameter_sonnet_5_5():
    kw = {"model": ALT, "temperature": 0.2, "top_p": 0.9, "top_k": 5, "system": "S",
          "tools": [{"name": "w"}], "tool_choice": {"type": "tool", "name": "w"}}
    neu, erzw = ki_modelle.passe_an(kw, S55)
    assert "temperature" not in neu and "top_p" not in neu and "top_k" not in neu
    assert neu["thinking"] == {"type": "between_tools"}, "disabled ist auf 5.5 ein 400"
    assert neu["tool_choice"] == {"type": "auto"} and erzw == "w" and "„w“" in neu["system"]
    assert kw["temperature"] == 0.2, "Original bleibt unveraendert"


def test_parameter_sonnet_5_und_4_6():
    kw = {"model": ALT, "temperature": 0.2, "tool_choice": {"type": "any"}}
    neu5, erzw5 = ki_modelle.passe_an(kw, S5)
    assert "temperature" not in neu5 and neu5["thinking"] == {"type": "disabled"}
    assert neu5["tool_choice"] == {"type": "any"} and erzw5 is None, "Sonnet 5 erlaubt erzwungenes Werkzeug"
    neu46, erzw46 = ki_modelle.passe_an(kw, S46)
    assert neu46 == {**kw, "model": S46} and erzw46 is None, "4.6: Parameter unveraendert"
    neu_en, _ = ki_modelle.passe_an({**kw, "thinking": {"type": "enabled", "budget_tokens": 2000}}, S55)
    assert neu_en["thinking"] == {"type": "adaptive"}


# ── Kette ───────────────────────────────────────────────────────────────────
def test_erstes_ziel_antwortet_in_region_eu():
    r = _lauf(_async(), model=ALT, temperature=0.2)
    assert r.model == S55 and REGIE.aufrufe[0][0] == "eu"
    eu = [e for e in REGIE.erzeugt if e[1] == "eu"]
    assert eu == [("AsyncAnthropicVertex", "eu", "https://aiplatform.eu.rep.googleapis.com/v1", "p")]


def test_geschwister_einmal_je_client():
    c = _async()
    _lauf(c, model=ALT)
    _lauf(c, model=ALT)
    assert len([e for e in REGIE.erzeugt if e[1] == "eu"]) == 1


@pytest.mark.parametrize("fehler", [NotFoundError("x"), PermissionDeniedError("x"), BadRequestError("x"), RateLimitError("x")])
def test_rueckfall_auf_zweites(fehler):
    REGIE.verhalten[S55] = fehler
    r = _lauf(_async(), model=ALT, temperature=0.2)
    assert r.model == S5 and _modelle() == [S55, S5]
    assert "temperature" not in REGIE.aufrufe[1][1] and REGIE.aufrufe[1][1]["thinking"] == {"type": "disabled"}


def test_sperre_404_und_429():
    REGIE.verhalten[S55] = NotFoundError("weg")
    REGIE.verhalten[S5] = RateLimitError("Kontingent 0")
    _lauf(_async(), model=ALT)
    st = {x["modell"]: x["noch_s"] for x in ki_modelle.sperren_stand()}
    assert 29 * 60 < st[S55] <= 30 * 60 and 4 * 60 < st[S5] <= 5 * 60
    REGIE.aufrufe.clear()
    r = _lauf(_async(), model=ALT)
    assert r.model == S46 and _modelle() == [S46], "gesperrte Ziele werden uebersprungen"


def test_kontingent_null_dann_4_6_mit_alten_parametern():
    REGIE.verhalten[S55] = RateLimitError("0")
    REGIE.verhalten[S5] = RateLimitError("0")
    r = _lauf(_async(), model=ALT, temperature=0.2, tools=[{"name": "w"}], tool_choice={"type": "tool", "name": "w"})
    assert r.model == S46 and REGIE.aufrufe[2][1]["temperature"] == 0.2
    assert REGIE.aufrufe[2][1]["tool_choice"] == {"type": "tool", "name": "w"}


def test_alle_ziele_weg_dann_altes_modell_mit_originalparametern():
    for m in (S55, S5, S46):
        REGIE.verhalten[m] = NotFoundError("weg")
    r = _lauf(_async(), model=ALT, temperature=0.4)
    assert r.model == ALT and _modelle() == [S55, S5, S46, ALT]
    assert REGIE.aufrufe[3][0] == "europe-west1" and REGIE.aufrufe[3][1]["temperature"] == 0.4


def test_alles_gesperrt_dann_fruehestes_einmal():
    for m in (S55, S5, S46, ALT):
        REGIE.verhalten[m] = NotFoundError("weg")
    with pytest.raises(NotFoundError):
        _lauf(_async(), model=ALT)
    REGIE.aufrufe.clear()
    REGIE.verhalten.pop(S55)
    r = _lauf(_async(), model=ALT)
    assert r.model == S55 and _modelle() == [S55]


def test_5xx_kein_wechsel():
    REGIE.verhalten[S55] = InternalServerError("kurz weg")
    with pytest.raises(InternalServerError):
        _lauf(_async(), model=ALT)
    assert _modelle() == [S55] and not ki_modelle.sperren_stand()


def test_werkzeug_nicht_aufgerufen_dann_naechstes():
    REGIE.verhalten[S5] = {"werkzeug": "w"}
    r = _lauf(_async(), model=ALT, tools=[{"name": "w"}], tool_choice={"type": "tool", "name": "w"})
    assert _modelle() == [S55, S5] and r.model == S5 and r.content[0].type == "tool_use"


def test_ablehnung_kette_und_letzte_antwort():
    for m in (S55, S5, S46):
        REGIE.verhalten[m] = {"ablehnung": True}
    REGIE.verhalten[ALT] = NotFoundError("abgeschaltet")
    r = _lauf(_async(), model=ALT)
    assert _modelle() == [S55, S5, S46, ALT] and r.model == S46 and r.stop_reason == "refusal"
    assert not ki_modelle.sperren_stand(), "Ablehnung sperrt kein Ziel"


def test_neues_modell_direkt_angefragt_bleibt():
    r = _lauf(_async(), model=S46)
    assert r.model == S46 and _modelle() == [S46] and REGIE.aufrufe[0][0] == "europe-west1"


# ── Mantel ──────────────────────────────────────────────────────────────────
def test_sync_kette():
    c = ki_client.mit_weiche(AnthropicVertex(region="europe-west1", project_id="p"))
    REGIE.verhalten[S55] = PermissionDeniedError("kein Zugriff")
    r = c.messages.create(model=ALT, max_tokens=5, messages=[{"role": "user", "content": "x"}])
    assert r.model == S5 and _modelle() == [S55, S5]
    assert [e[0] for e in REGIE.erzeugt if e[1] == "eu"] == ["AnthropicVertex"]


def test_mantel_merkmale_und_durchreichen():
    roh = AsyncAnthropicVertex(region="europe-west1", project_id="p")
    c = ki_client.mit_weiche(roh)
    assert c._zb_weiche is True and c._zb_roh is roh and c.beta == "beta-roh" and c.region == "europe-west1"
    assert ki_client.mit_weiche(c) is c, "idempotent"
    assert c.messages.stream(model=ALT) == ("stream", "europe-west1", {"model": ALT}), "stream ohne Weiche"
    assert c.messages.count_tokens(model=ALT) == ("zaehle", ALT)


def test_with_options_bleibt_im_mantel():
    c = _async().with_options(timeout=5)
    assert c._zb_weiche is True and c._zb_roh.timeout == 5
    r = _lauf(c, model=ALT)
    assert r.model == S55


def test_direktweg_ohne_mantel():
    d = AsyncAnthropic()
    assert ki_client.mit_weiche(d) is d
    assert ki_client.mit_weiche(None) is None


def test_getter_vertex_liefert_mantel(monkeypatch):
    import anthropic
    monkeypatch.setattr(anthropic, "AsyncAnthropicVertex", AsyncAnthropicVertex)
    monkeypatch.setattr(anthropic, "AnthropicVertex", AnthropicVertex)
    monkeypatch.setattr(ki_client, "ANTHROPIC_BACKEND", "vertex")
    monkeypatch.setattr(ki_client, "ensure_gcp_creds", lambda: True)
    monkeypatch.setattr(ki_client, "_vertex_credentials", lambda: SimpleNamespace(project_id="p"))
    a, s = ki_client.get_anthropic_async(), ki_client.get_anthropic_sync()
    assert a._zb_weiche and s._zb_weiche and isinstance(s._zb_roh, AnthropicVertex)
    assert s.messages.create(model=ALT, max_tokens=5, messages=[]).model == S55


def test_weiche_stand():
    st = ki_client.weiche_stand()
    import zb_shared
    assert st["zb_shared"] == zb_shared.__version__ == "0.3.1"
    assert [x["modell"] for x in st["sonnet"]["liste"]] == [S55, S5, S46] and st["haiku"]["neu"] is None
