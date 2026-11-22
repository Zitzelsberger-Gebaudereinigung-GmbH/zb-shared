# -*- coding: utf-8 -*-
"""zb_shared.ki_modelle — KI-Modellweiche: alte Claude-Modelle auf Vertex zentral auf Nachfolger umleiten.

Port aus der MA-App (ma-pruefsaetze/backend/ki_modelle.py, Builds 967-969) nach zb_shared v0.3.0,
damit alle Apps, die ihren Claude-Client ueber zb_shared.ki_client holen, dieselbe Weiche nutzen.
Gleiche ENV-Namen wie in der MA-App. Angewendet wird sie in zb_shared.ki_client (Mantel um
messages.create, nur im Vertex-Fall).

WARUM
-----
Google schaltet `claude-sonnet-4-5@20250929` auf Vertex AI am 30.11.2026 ab. Rund elf Module
nennen die ID fest (`_SONNET`-Konstanten, `zb_shared.ki_client.claude_model()`). Statt jede Stelle
anzufassen, biegt `ki_buch._Messages` (durch das ohnehin JEDER Claude-Aufruf der App laeuft) den
Aufruf hier um (in zb_shared uebernimmt das der Mantel in `ki_client`). Der Nachfolger
`claude-sonnet-5-5` steht in der EU nur am Multi-Regions-Endpunkt
`eu` (https://aiplatform.eu.rep.googleapis.com) bereit, nicht in `europe-west1`, wohin unsere
Clients zeigen — deshalb gehoert zur Weiche auch die Zielregion.

STEUERUNG (ENV, wird bei jedem Aufruf gelesen — Umschalten braucht nur einen Neustart der ENV)
------------------------------------------------------------------------------------------
- `KI_WEICHE_AUS=1`        schaltet die ganze Weiche ab (alles laeuft wie vorher).
- `KI_SONNET_NEU`          Ziel(e) fuer die Sonnet-Familie, kommagetrennt in Reihenfolge (Plan B, Build 969).
                           Default `claude-sonnet-5-5,claude-sonnet-5,claude-sonnet-4-6`; leer = aus.
                           Je Eintrag optional eigene Region: `modell|region` (sonst KI_SONNET_REGION).
- `KI_SONNET_REGION`       Zielregion Sonnet (Default `eu`).
- `KI_HAIKU_NEU`           Ziel(e) fuer die Haiku-Familie, Liste wie oben (Default LEER = aus; vorbereitet fuer
                           `claude-haiku-5-5`, Haiku 4.5 ist noch nicht abgekuendigt).
- `KI_HAIKU_REGION`        Zielregion Haiku (Default `eu`).

EU-LINIE (fail-closed)
----------------------
Erlaubt sind nur `eu`, `europe-west1`, `europe-west3`, `europe-west4`. Steht etwas anderes in der
ENV (`global`, `us`, Tippfehler …), greift die Weiche NICHT — das alte Modell laeuft weiter, und
es gibt eine Log-Warnung. Der Direktweg (ANTHROPIC_BACKEND=direct, nur lokal) wird nie umgeleitet.

PARAMETER-ANPASSUNG fuer 5.x-Modelle (sonst 400)
------------------------------------------------
- `temperature`, `top_p`, `top_k` fallen weg (5.x lehnt Abweichungen vom Standard ab).
- Denken: Sonnet 4.5 / Haiku 4.5 dachten nur auf Anfrage, 5.x denkt standardmaessig. Damit
  Antworten weiter mit einem Text- bzw. Werkzeugblock beginnen (viele Module lesen
  `resp.content[0].text`) und knappe `max_tokens` nicht vom Denken aufgezehrt werden, setzt die
  Weiche das Denken aus: Sonnet 5.5 `{"type": "between_tools"}` (dort ist `disabled` ein 400),
  andere 5.x `{"type": "disabled"}`. Ein altes `{"type": "enabled", "budget_tokens": N}` wird zu
  `{"type": "adaptive"}` (budget_tokens ist auf 5.x ein 400).
- Erzwungener Werkzeugaufruf (`tool_choice` `tool`/`any`) ist auf Sonnet 5.5 ein 400. Die Weiche
  macht daraus `auto` und haengt an `system` einen Satz, welches Werkzeug zu nutzen ist. Ruft das
  x
Alles andere (system-Inhalt, tools, max_tokens, messages, timeout …) bleibt unveraendert.

PLAN B – ERSATZLISTE (Build 969)
--------------------------------
Ist das erste Ziel nicht freigeschaltet (404/403), lehnt es Parameter ab (400) oder hat es kein
Kontingent (429 – bei Claude 5.x in `eu` ein bekanntes Google-Problem), versucht die Weiche das
naechste Ziel der Liste, zuletzt das alte Modell. Ein Ziel, das mit 404/403 scheitert, wird fuer
30 Minuten uebersprungen (429: 5 Minuten) – sonst kostete jeder Aufruf einen vergeblichen Versuch.
Sind alle gesperrt, wird das am fruehesten wieder freie Ziel trotzdem einmal versucht (nach der
Abschaltung des alten Modells gibt es sonst keinen Weg mehr). 5xx/Zeitueberschreitung: kein
Wechsel, der Fehler geht an den Aufrufer (wie bisher).
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Optional

_log = logging.getLogger("zb_shared.ki_modelle")

#: Nur diese Vertex-Regionen duerfen Ziel der Weiche sein (EU-Linie: nie `global`/`us`).
EU_REGIONEN = frozenset({"eu", "europe-west1", "europe-west3", "europe-west4"})

SONNET_DEFAULT = "claude-sonnet-5-5"
SONNET_LISTE_DEFAULT = "claude-sonnet-5-5,claude-sonnet-5,claude-sonnet-4-6"   # Plan B (Build 969)
HAIKU_VORSCHLAG = "claude-haiku-5-5"      # nur fuer die Probe; die Weiche bleibt ohne KI_HAIKU_NEU aus
REGION_DEFAULT = "eu"

# Familien-Erkennung ueber den Anfang der Modell-ID (Vertex `@datum`, Direkt `-datum`).
# Sonnet: 4.5 und 4.0 — NICHT 4.6 (gibt es in europe-west1 ohnehin nicht) und nichts ab 5.
_SONNET_ALT = re.compile(r"^claude-sonnet-4-5(?:[@-].*)?$|^claude-sonnet-4(?:[@-]\d{8})?$")
_HAIKU_ALT = re.compile(r"^(?:claude-haiku-4-5|claude-3-5-haiku|claude-3-haiku)(?:[@-].*)?$")
_FUENF = re.compile(r"claude-(?:sonnet|haiku|opus)-(\d+)")
_SAMPLING = ("temperature", "top_p", "top_k")

_gewarnt: set = set()


@dataclass(frozen=True)
class Plan:
    familie: str          # "sonnet" | "haiku"
    alt: str
    neu: str              # erstes Ziel (Anzeige/Kompatibilitaet)
    region: str
    kandidaten: tuple = ()   # ((modell, region), …) in Versuchsreihenfolge; leer = nur (neu, region)

    def ziele(self) -> list:
        return list(self.kandidaten) or [(self.neu, self.region)]


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or "").strip()


def weiche_aus() -> bool:
    return _env("KI_WEICHE_AUS").lower() in ("1", "true", "ja", "yes", "an", "on")


def familie(modell: Optional[str]) -> Optional[str]:
    m = (modell or "").strip().lower()
    if _SONNET_ALT.match(m):
        return "sonnet"
    if _HAIKU_ALT.match(m):
        return "haiku"
    return None


def ist_vertex(client) -> bool:
    """Vertex-Client? Massgeblich ist die Klasse (AnthropicVertex/AsyncAnthropicVertex)."""
    if client is None:
        return False
    return any("Vertex" in k.__name__ for k in type(client).__mro__)


def region_erlaubt(region: Optional[str]) -> bool:
    return (region or "").strip().lower() in EU_REGIONEN


def _warne_einmal(schluessel: str, text: str, *args) -> None:
    if schluessel not in _gewarnt:
        _gewarnt.add(schluessel)
        _log.warning(text, *args)


def kandidaten_fuer(familie_name: str) -> list[tuple[str, str]]:
    """Alle Ziele laut ENV in Reihenfolge: [(modell, region), …]. Leer = Weiche fuer die Familie aus.
    Regionen werden hier NICHT gefiltert (das macht plane(), mit Warnung)."""
    if familie_name == "sonnet":
        roh, region = _env("KI_SONNET_NEU", SONNET_LISTE_DEFAULT), _env("KI_SONNET_REGION", REGION_DEFAULT)
    elif familie_name == "haiku":
        roh, region = _env("KI_HAIKU_NEU", ""), _env("KI_HAIKU_REGION", REGION_DEFAULT)
    else:
        return []
    aus, gesehen = [], set()
    for teil in roh.split(","):
        teil = teil.strip()
        if not teil:
            continue
        modell, _, eigene = teil.partition("|")
        ziel = (modell.strip(), (eigene.strip() or region).lower())
        if ziel[0] and ziel not in gesehen:
            gesehen.add(ziel)
            aus.append(ziel)
    return aus


def ziel_fuer(familie_name: str) -> tuple[str, str]:
    """(erstes Zielmodell, Zielregion) laut ENV — Zielmodell leer = Weiche fuer diese Familie aus."""
    k = kandidaten_fuer(familie_name)
    if k:
        return k[0]
    if familie_name == "sonnet":
        return "", _env("KI_SONNET_REGION", REGION_DEFAULT).lower()
    if familie_name == "haiku":
        return "", _env("KI_HAIKU_REGION", REGION_DEFAULT).lower()
    return "", ""


# ── Sperre nicht erreichbarer Ziele (prozessweit, je Worker) ────────────────
SPERRE_NICHT_DA_S = 30 * 60      # 404/403: nicht freigeschaltet – kommt nicht von selbst wieder
SPERRE_KONTINGENT_S = 5 * 60     # 429: Kontingent/Last
_sperre: dict = {}               # (modell, region) -> monotonic bis


def _jetzt() -> float:
    import time                                                    # noqa: PLC0415
    return time.monotonic()


def sperren(modell: str, region: str, fehler: BaseException) -> None:
    st = status_von(fehler)
    dauer = SPERRE_KONTINGENT_S if st == 429 else (SPERRE_NICHT_DA_S if st in (403, 404) else 0)
    if dauer:
        _sperre[(modell, region)] = _jetzt() + dauer


def gesperrt(modell: str, region: str) -> bool:
    bis = _sperre.get((modell, region))
    return bool(bis and bis > _jetzt())


def sperren_stand() -> list[dict]:
    t = _jetzt()
    return [{"modell": m, "region": r, "noch_s": int(b - t)} for (m, r), b in _sperre.items() if b > t]


def plane(modell: Optional[str], client) -> Optional[Plan]:
    """Soll dieser Aufruf umgeleitet werden? None = nein, Aufruf laeuft unveraendert."""
    if weiche_aus() or not ist_vertex(client):
        return None
    fam = familie(modell)
    if fam is None:
        return None
    erlaubt = []
    for neu, region in kandidaten_fuer(fam):
        if neu == modell:
            continue
        if not region_erlaubt(region):
            _warne_einmal(f"region:{fam}:{neu}:{region}",
                          "KI-Modellweiche: Region %r fuer %s (%s) ist nicht EU-zulaessig — dieses Ziel "
                          "wird uebersprungen.", region, fam, neu)
            continue
        erlaubt.append((neu, region))
    if not erlaubt:
        return None
    frei = [z for z in erlaubt if not gesperrt(*z)]
    if not frei:
        # alle gesperrt: das am fruehesten wieder freie Ziel einmal versuchen (nach der Abschaltung
        # des alten Modells gaebe es sonst gar keinen Weg)
        frei = [min(erlaubt, key=lambda z: _sperre.get(z, 0))]
    return Plan(familie=fam, alt=str(modell), neu=frei[0][0], region=frei[0][1], kandidaten=tuple(frei))


def ist_ab_5(modell: Optional[str]) -> bool:
    m = _FUENF.search((modell or "").lower())
    return bool(m) and int(m.group(1)) >= 5


def _ist_sonnet_5_5(modell: str) -> bool:
    return (modell or "").lower().startswith("claude-sonnet-5-5")


def _erzwingen_verboten(modell: str) -> bool:
    """Erzwungenes tool_choice (any/tool) ist ein 400 auf Sonnet 5.5 und Opus 5.5 (Haiku 5.5 erlaubt es)."""
    m = (modell or "").lower()
    return m.startswith(("claude-sonnet-5-5", "claude-opus-5-5"))


def _system_anhaengen(system, satz: str):
    if system is None or system == "":
        return satz
    if isinstance(system, str):
        return system + "\n\n" + satz
    if isinstance(system, list):
        return list(system) + [{"type": "text", "text": satz}]
    return system                                              # unbekannte Form: lieber nichts anfassen


def passe_an(kw: dict, neu: str) -> tuple[dict, Optional[str]]:
    """Kopie der Aufruf-Parameter fuer das Zielmodell.

    Rueckgabe: (neue Parameter, erzwungenes Werkzeug). Das zweite ist der Werkzeugname (oder "*"
    fuer `any`), wenn ein erzwungener Aufruf in `auto` umgewandelt wurde — dann prueft der
    Mantel (zb_shared.ki_client bzw. ki_buch der MA-App), ob
    die Antwort das Werkzeug wirklich aufruft."""
    neu_kw = dict(kw)
    neu_kw["model"] = neu
    erzwungen: Optional[str] = None
    if not ist_ab_5(neu):
        return neu_kw, None
    for k in _SAMPLING:
        neu_kw.pop(k, None)

    denken = neu_kw.get("thinking")
    typ = denken.get("type") if isinstance(denken, dict) else None
    effort = ((neu_kw.get("output_config") or {}).get("effort") if isinstance(neu_kw.get("output_config"), dict)
              else None)
    if typ == "enabled":
        neu_kw["thinking"] = {"type": "adaptive"}
    elif typ in (None, "disabled"):
        if _ist_sonnet_5_5(neu):
            # between_tools nur bis effort `high`; darueber lieber adaptiv als 400
            neu_kw["thinking"] = ({"type": "adaptive"} if effort in ("xhigh", "max")
                                  else {"type": "between_tools"})
        elif effort in ("xhigh", "max"):
            neu_kw.pop("thinking", None)
        else:
            neu_kw["thinking"] = {"type": "disabled"}

    wahl = neu_kw.get("tool_choice")
    if isinstance(wahl, dict) and wahl.get("type") in ("tool", "any") and _erzwingen_verboten(neu):
        name = wahl.get("name") if wahl.get("type") == "tool" else None
        neu_wahl = {"type": "auto"}
        if "disable_parallel_tool_use" in wahl:
            neu_wahl["disable_parallel_tool_use"] = wahl["disable_parallel_tool_use"]
        neu_kw["tool_choice"] = neu_wahl
        satz = (f"Antworte ausschließlich, indem du das Werkzeug „{name}“ aufrufst." if name
                else "Antworte ausschließlich über einen Werkzeugaufruf.")
        neu_kw["system"] = _system_anhaengen(neu_kw.get("system"), satz)
        erzwungen = name or "*"
    return neu_kw, erzwungen


def ruft_werkzeug(antwort, erzwungen: Optional[str]) -> bool:
    """Enthaelt die Antwort den geforderten Werkzeugaufruf? (erzwungen None = keine Forderung)"""
    if not erzwungen:
        return True
    for b in getattr(antwort, "content", None) or []:
        if getattr(b, "type", "") == "tool_use" and (erzwungen == "*" or getattr(b, "name", "") == erzwungen):
            return True
    return False


#: HTTP-Status, bei denen ein Ziel schlicht nicht geht (nicht freigeschaltet, unbekannt, Parameter
#: abgelehnt, kein Kontingent) — dann naechstes Ziel bzw. zuletzt das alte Modell. 5xx NICHT
#: (voruebergehend; ein Wechsel verdoppelte nur die Last). 429 seit Plan B (Build 969): Claude 5.x
#: startet in `eu` teils mit Kontingent 0 – ohne Wechsel stuende die Funktion still.
RUECKFALL_STATUS = frozenset({400, 403, 404, 429})


def status_von(fehler: BaseException) -> Optional[int]:
    status = getattr(fehler, "status_code", None)
    if isinstance(status, int):
        return status
    try:
        import anthropic                                          # noqa: PLC0415
        for klasse, st in ((anthropic.NotFoundError, 404), (anthropic.PermissionDeniedError, 403),
                           (anthropic.BadRequestError, 400), (anthropic.RateLimitError, 429)):
            if isinstance(fehler, klasse):
                return st
    except Exception:                                             # noqa: BLE001
        pass
    return None


def rueckfall_erlaubt(fehler: BaseException) -> bool:
    return status_von(fehler) in RUECKFALL_STATUS


def probe_ziele() -> list[tuple[str, str]]:
    """Was die Probe in der KI-Steuerung prueft: ALLE Sonnet-Ziele (Plan B) und die Haiku-Ziele
    (auch wenn Haiku aus ist: dann der Vorschlag)."""
    s = kandidaten_fuer("sonnet") or [(SONNET_DEFAULT, REGION_DEFAULT)]
    h = kandidaten_fuer("haiku") or [(HAIKU_VORSCHLAG, _env("KI_HAIKU_REGION", REGION_DEFAULT).lower())]
    return s + h


def stand() -> dict:
    """Aktuelle Einstellung (fuer Anzeige/Probe) — ohne Geheimnisse."""
    s_neu, s_reg = ziel_fuer("sonnet")
    h_neu, h_reg = ziel_fuer("haiku")
    return {"aus": weiche_aus(),
            "sonnet": {"neu": s_neu or None, "region": s_reg, "region_ok": region_erlaubt(s_reg),
                       "liste": [{"modell": m, "region": r} for m, r in kandidaten_fuer("sonnet")]},
            "haiku": {"neu": h_neu or None, "region": h_reg, "region_ok": region_erlaubt(h_reg),
                      "liste": [{"modell": m, "region": r} for m, r in kandidaten_fuer("haiku")]},
            "gesperrt": sperren_stand()}
