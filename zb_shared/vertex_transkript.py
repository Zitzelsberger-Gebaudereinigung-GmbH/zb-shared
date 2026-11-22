# -*- coding: utf-8 -*-
"""Audio-Transkription ueber Gemini (Vertex AI) — gemeinsamer Baustein.

HERKUNFT UND ZWECK
------------------
Dieser Baustein ist der **Transkriptions-Ausschnitt** aus
`Mitarbeiter-App/backend/vertex_gemini.py` (dort 1020 Zeilen, zusaetzlich mit
Bild-Analyse und Etikettenlesern, 19 abhaengige Module). Er wandert hierher,
damit ihn auch der Objektbesuch-Agent nutzen kann, ohne ihn zu kopieren
([log-1646]).

**Wichtig fuer den, der das spaeter aufraeumt:** Die MA-App nutzt vorerst
weiter ihre eigene Fassung, weil sie auf einen noch nicht gemergten Branch
gepinnt ist (`claude/ki-replikat-erstellen-nuqp1l`, PR #1). Sobald der gemergt
und der Pin auf einen Tag umgestellt ist, gehoert `vertex_gemini.transcribe_*`
dort durch einen Import aus diesem Modul ersetzt. Bis dahin existiert die
Strecke zweimal — bewusst und befristet, nicht aus Versehen.

WARUM DIE KOMMENTARE HIER STEHEN BLEIBEN
----------------------------------------
Der Code sieht laenger aus, als er sein muesste. Jede der folgenden Stellen
geht auf einen echten Vorfall zurueck; wer sie beim naechsten Aufraeumen
"vereinfacht", holt den Vorfall zurueck:

* **Nur EU-Regionen.** Bis 2026-08-15 stand `europe-west1,global,us-central1`
  in der Vorgabe. Der Rueckfall lief STILL: Antwortete Europa einmal nicht mit
  200, ging dieselbe Anfrage nach `global` und danach in die USA — ohne Hinweis,
  ohne Protokolleintrag. Betroffen waren Unfallhergaenge, Ticket-Texte,
  Gefaehrdungsbeurteilungen. Jetzt: zwei EU-Regionen als Rueckfall fuereinander,
  keine ausserhalb. Scheitern beide, scheitert der Aufruf **sichtbar**.
* **Nicht-EU-Regionen werden verworfen** (seit v0.2.5, DSB-Auflage M16).
  Vorher wurde eine Nicht-EU-Region in `VERTEX_GEMINI_LOCATIONS` nur
  protokolliert und dann trotzdem benutzt. Jetzt gilt eine Positivliste
  (`EU_REGIONEN`); bleibt nichts uebrig, liefert die Spracheingabe den Fehler
  "Spracheingabe nicht verfügbar" (`SpracheingabeNichtVerfuegbar`).
* **Regionswechsel wird protokolliert** ([log-1258]). Wer nicht sieht, dass
  europe-west1 ausgefallen ist, merkt auch nicht, dass die Anfrage woanders lief.
* **Wiederholung nur bei 429/5xx** — Quota- und Gateway-Stoerungen sind meist
  Sekunden spaeter weg. Bei Timeout/Netzfehler KEINE Wiederholung: Der
  Erstversuch hat dann schon die volle Zeit verbraucht.
* **Alle Ausfallgruende sammeln, nicht nur den letzten** ([log-1597]).
* **`MAX_TOKENS` erkennen** ([log-1396]). Bis 2026-09-15 fehlte ab etwa zehn
  Minuten Aufnahme der Rest des Gespraechs — ohne Fehlermeldung.

Zugangsdaten kommen aus `ki_client.gcp_credentials()` und bleiben damit
einquellig.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time

import httpx

from .ki_client import gcp_credentials as _get_credentials

GEMINI_MODEL = os.getenv("VERTEX_GEMINI_MODEL", "gemini-2.5-flash")

#: Google-Cloud-Regionen, die physisch in einem EU-Mitgliedstaat liegen
#: (Stand 2026-10-15, gegen cloud.google.com/compute/docs/regions-zones geprueft).
#: Bewusst eine POSITIVLISTE statt `startswith("europe-")`: `europe-west2`
#: (London) und `europe-west6` (Zuerich) heissen "europe-", liegen aber NICHT in
#: der EU; `global` und `us-*` sowieso nicht. Neue EU-Regionen hier ergaenzen.
EU_REGIONEN = frozenset({
    "europe-west1",       # St. Ghislain, Belgien
    "europe-west3",       # Frankfurt, Deutschland
    "europe-west4",       # Eemshaven, Niederlande
    "europe-west8",       # Mailand, Italien
    "europe-west9",       # Paris, Frankreich
    "europe-west10",      # Berlin, Deutschland
    "europe-west12",      # Turin, Italien
    "europe-north1",      # Hamina, Finnland
    "europe-north2",      # Stockholm, Schweden
    "europe-central2",    # Warschau, Polen
    "europe-southwest1",  # Madrid, Spanien
})


class SpracheingabeNichtVerfuegbar(RuntimeError):
    """Keine EU-Region konfiguriert — die Spracheingabe laeuft dann gar nicht,
    statt ausserhalb der EU zu laufen (DSB-Auflage M16)."""


def _nur_eu(roh: str) -> tuple[list[str], list[str]]:
    """Teilt eine Komma-Liste in (EU-Regionen, verworfene Regionen)."""
    alle = [l.strip() for l in (roh or "").split(",") if l.strip()]
    return ([l for l in alle if l in EU_REGIONEN],
            [l for l in alle if l not in EU_REGIONEN])


#: NUR EU. Siehe Modulkopf. Die Umgebungsvariable bleibt, damit im Notfall ohne
#: Deploy zwischen EU-Regionen gewechselt werden kann. Regionen ausserhalb der
#: EU werden seit v0.2.5 VERWORFEN (vorher nur protokolliert, DSB-Auflage M16).
#: Bleibt keine uebrig, scheitert jeder Aufruf mit `SpracheingabeNichtVerfuegbar`.
GEMINI_LOCATIONS, VERWORFENE_REGIONEN = _nur_eu(
    os.getenv("VERTEX_GEMINI_LOCATIONS", "europe-west1,europe-west4"))

if VERWORFENE_REGIONEN:
    logging.getLogger(__name__).error(
        "VERTEX_GEMINI_LOCATIONS enthaelt Region(en) ausserhalb der EU: %s — "
        "VERWORFEN, es wird nur in %s transkribiert.",
        ", ".join(VERWORFENE_REGIONEN),
        ", ".join(GEMINI_LOCATIONS) or "KEINER Region (Spracheingabe aus)")

#: HTTP-Status, bei denen ein zweiter Versuch Sinn hat. Bei 400/401/403 waere die
#: Wiederholung sinnlos — eine abgelehnte Anfrage bleibt abgelehnt.
_VORUEBERGEHEND = {429, 500, 502, 503, 504}
_WIEDERHOLUNGEN = 2
_WARTEN_SEK = 1.5

#: Denk-Tokens zaehlen bei Gemini 2.5 in dieselbe Ausgabegrenze; 4.096 reichten
#: nur fuer rund zehn Minuten, weil der Text doppelt (original + deutsch) kam.
TRANSKRIPT_MAX_TOKENS = 32768
TRANSKRIPT_TIMEOUT = 180.0


class KiAntwortAbgeschnitten(RuntimeError):
    """Das Modell hat seine Ausgabegrenze erreicht — die Antwort ist unvollstaendig."""


# ── Gemini-Weiche (v0.3.1, wie MA-App Build 972) ────────────────────────────
# `gemini-2.5-flash` ist auf Vertex seit 20.10.2026 abgekuendigt. Nachfolger
# `gemini-3.8-flash` gibt es in der EU NUR am Multi-Regions-Endpunkt `eu`
# (aiplatform.eu.rep.googleapis.com). Reihenfolge: neues Modell in `eu`, dann das
# alte Modell (VERTEX_GEMINI_MODEL) in GEMINI_LOCATIONS. ENV bei jedem Aufruf:
#   KI_GEMINI_NEU (Default gemini-3.8-flash, LEER = Weiche aus, je Eintrag `modell|region`),
#   KI_GEMINI_REGION (Default eu), KI_GEMINI_DENKSTUFE (LOW), KI_GEMINI_DENK_RESERVE (4096).
# EU-Linie: Ziel-Region nur `eu` oder EU_REGIONEN, sonst wird das Ziel verworfen.
# Sperre je Prozess: 403/404 → 30 min, 429 → 5 min (kein vergeblicher Versuch je Aufruf).
GEMINI_NEU_DEFAULT = "gemini-3.8-flash"
_MODELL_ID = re.compile(r"^gemini-[0-9][0-9a-z.\-]*$")
_DENKSTUFEN = ("LOW", "MEDIUM", "HIGH")
_NICHT_FUER_3 = ("temperature", "topP", "topK", "frequencyPenalty", "presencePenalty",
                 "candidateCount")
GEMINI_MAX_AUSGABE = 65536
_SPERRE_SEK = {403: 1800, 404: 1800, 429: 300}
_sperre: dict = {}


def gemini_ziele() -> list[tuple[str, str]]:
    """Neue Ziele laut ENV, EU-geprueft: [(modell, region), …]. Leer = Weiche aus."""
    roh = os.getenv("KI_GEMINI_NEU")
    roh = GEMINI_NEU_DEFAULT if roh is None else roh
    std = (os.getenv("KI_GEMINI_REGION") or "eu").strip().lower()
    ziele: list[tuple[str, str]] = []
    for eintrag in roh.split(","):
        modell, _, region = eintrag.strip().partition("|")
        modell, region = modell.strip().lower(), (region.strip().lower() or std)
        if not modell:
            continue
        if not _MODELL_ID.match(modell) or modell == GEMINI_MODEL:
            logging.getLogger(__name__).warning(
                "Gemini-Weiche: Ziel %r ungueltig — uebersprungen", modell)
            continue
        if region != "eu" and region not in EU_REGIONEN:
            logging.getLogger(__name__).warning(
                "Gemini-Weiche: Region %r fuer %s nicht EU-zulaessig — uebersprungen",
                region, modell)
            continue
        if (modell, region) not in ziele:
            ziele.append((modell, region))
    return ziele


def _gesperrt(modell: str, region: str) -> bool:
    bis = _sperre.get((modell, region))
    return bool(bis and bis > time.monotonic())


def _versuche() -> list[tuple[str, str, bool]]:
    """(modell, region, ist_neu): freie neue Ziele, altes Modell in der EU, gesperrte zuletzt."""
    neu = gemini_ziele()
    frei = [z for z in neu if not _gesperrt(*z)]
    gesperrt = [z for z in neu if z not in frei]
    return ([(m, r, True) for m, r in frei]
            + [(GEMINI_MODEL, l, False) for l in GEMINI_LOCATIONS]
            + [(m, r, True) for m, r in gesperrt])


def ist_ab_3(modell) -> bool:
    m = re.match(r"gemini-(\d+)", (modell or "").lower())
    return bool(m and int(m.group(1)) >= 3)


def _int_env(name: str, std: int) -> int:
    try:
        return max(0, int(os.getenv(name, "") or std))
    except ValueError:
        return std


def config_fuer(modell: str, cfg: dict) -> dict:
    """generationConfig fuer 3.x: Sampling raus (ignoriert/400), thinkingBudget → thinkingLevel
    (3.x kann Denken nicht abschalten), maxOutputTokens + Denkreserve. 2.x unveraendert."""
    if not ist_ab_3(modell):
        return cfg
    c = {k: v for k, v in (cfg or {}).items() if k not in _NICHT_FUER_3}
    tc = dict(c.get("thinkingConfig") or {})
    if "thinkingBudget" in tc:
        budget = tc.pop("thinkingBudget")
        if "thinkingLevel" not in tc:
            stufe = (os.getenv("KI_GEMINI_DENKSTUFE") or "LOW").strip().upper()
            stufe = stufe if stufe in _DENKSTUFEN else "LOW"
            if isinstance(budget, int) and budget > 0:
                stufe = "LOW" if budget <= 2048 else ("MEDIUM" if budget <= 8192 else "HIGH")
            elif isinstance(budget, int) and budget < 0:
                stufe = None
            if stufe:
                tc["thinkingLevel"] = stufe
    if tc:
        c["thinkingConfig"] = tc
    else:
        c.pop("thinkingConfig", None)
    mot = c.get("maxOutputTokens")
    if isinstance(mot, int) and mot > 0:
        c["maxOutputTokens"] = min(GEMINI_MAX_AUSGABE,
                                   mot + _int_env("KI_GEMINI_DENK_RESERVE", 4096))
    return c


def _endpoint(location: str, project_id: str, modell=None) -> str:
    if location == "eu":
        host = "aiplatform.eu.rep.googleapis.com"          # Multi-Region EU
    elif location in EU_REGIONEN:
        host = f"{location}-aiplatform.googleapis.com"
    else:
        raise SpracheingabeNichtVerfuegbar(f"Region {location!r} ist nicht EU-zulaessig")
    return (f"https://{host}/v1/projects/{project_id}/locations/{location}/"
            f"publishers/google/models/{modell or GEMINI_MODEL}:generateContent")


def _pruefe_abbruch(cand: dict, location: str) -> None:
    if (cand or {}).get("finishReason") == "MAX_TOKENS":
        raise KiAntwortAbgeschnitten(
            f"{location}: Ausgabegrenze erreicht (finishReason=MAX_TOKENS)")


async def _generate(parts: list[dict], generation_config: dict | None = None,
                    timeout: float = 90.0, pruefe_abbruch: bool = False) -> str:
    """Schickt `parts` an Gemini (Vertex), EU-Regionen der Reihe nach."""
    if not GEMINI_LOCATIONS:
        raise SpracheingabeNichtVerfuegbar(
            "Spracheingabe nicht verfügbar: keine EU-Region konfiguriert "
            "(VERTEX_GEMINI_LOCATIONS)")
    creds = _get_credentials()
    project_id = getattr(creds, "project_id", None)
    if not project_id:
        raise RuntimeError("Service-Account-JSON enthaelt keine project_id")

    basis_cfg = generation_config or {"temperature": 0.0, "maxOutputTokens": 4096}
    headers = {"Authorization": f"Bearer {creds.token}",
               "Content-Type": "application/json"}

    gruende: list[str] = []
    log = logging.getLogger(__name__)
    async with httpx.AsyncClient(timeout=timeout) as client:
        for modell, region, ist_neu in _versuche():
            location = f"{modell}@{region}" if ist_neu else region
            body = {"contents": [{"role": "user", "parts": parts}],
                    "generationConfig": config_fuer(modell, basis_cfg)}
            for versuch in range(1, _WIEDERHOLUNGEN + 1):
                try:
                    res = await client.post(_endpoint(region, project_id, modell),
                                            headers=headers, json=body)
                    if (ist_neu and res.status_code in _SPERRE_SEK
                            and (res.status_code != 429 or versuch >= _WIEDERHOLUNGEN)):
                        _sperre[(modell, region)] = (time.monotonic()
                                                     + _SPERRE_SEK[res.status_code])
                    if res.status_code != 200:
                        gruende.append(f"{location} (Versuch {versuch}): "
                                       f"HTTP {res.status_code}: {res.text[:200]}")
                        if res.status_code in _VORUEBERGEHEND and versuch < _WIEDERHOLUNGEN:
                            log.warning("Vertex Gemini: %s antwortete mit HTTP %s — "
                                        "Wiederholung in %.1f s",
                                        location, res.status_code, _WARTEN_SEK)
                            await asyncio.sleep(_WARTEN_SEK)
                            continue
                        log.warning("Vertex Gemini: %s antwortete mit HTTP %s — "
                                    "versuche naechste Region", location, res.status_code)
                        break
                    data = res.json()
                    cands = data.get("candidates") or []
                    if not cands:
                        pf = data.get("promptFeedback") or {}
                        grund = pf.get("blockReason")
                        if grund:
                            gruende.append(f"{location}: von der Sicherheitspruefung "
                                           f"abgelehnt (blockReason={grund})")
                            # Die naechste Region lehnt dasselbe genauso ab.
                            raise RuntimeError("Gemini-Aufruf fehlgeschlagen — "
                                               + "; ".join(gruende))
                        gruende.append(f"{location}: keine candidates ({str(data)[:160]})")
                        break
                    if pruefe_abbruch:
                        _pruefe_abbruch(cands[0], location)
                    parts_out = (cands[0].get("content") or {}).get("parts") or []
                    text = "".join(p.get("text", "") for p in parts_out
                                   if not p.get("thought")).strip()
                    fr = cands[0].get("finishReason")
                    if ist_neu and not text and fr not in (None, "STOP"):
                        # nur gedacht, nichts geantwortet (z. B. MAX_TOKENS ohne Pruefung)
                        gruende.append(f"{location}: leere Antwort (finishReason={fr})")
                        break
                    return text
                except KiAntwortAbgeschnitten as e:
                    if ist_neu:      # Denken hat die Grenze aufgezehrt → altes Modell (ohne Denken)
                        gruende.append(str(e))
                        break
                    raise            # Die naechste Region wuerde genauso abbrechen.
                except httpx.HTTPError as e:
                    # KEINE Wiederholung: Der Erstversuch hat schon `timeout`
                    # Sekunden verbraucht.
                    gruende.append(f"{location}: {type(e).__name__}: {e}")
                    break
                except RuntimeError:
                    raise
                except Exception as e:  # noqa: BLE001
                    gruende.append(f"{location}: {type(e).__name__}: {e}")
                    break
    raise RuntimeError("Gemini-Aufruf fehlgeschlagen — "
                       + ("; ".join(gruende) or "kein Grund ermittelt"))


def _parse_json_lenient(text: str) -> dict:
    """Robustes JSON-Parsing: schneidet ```json-Fences und Vorrede ab."""
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("```", 2)[1] if "```" in t[3:] else t[3:]
        if t.lstrip().startswith("json"):
            t = t.lstrip()[4:]
    a, b = t.find("{"), t.rfind("}")
    if a >= 0 and b > a:
        t = t[a:b + 1]
    return json.loads(t)


def _transkript_config(json_antwort: bool) -> dict:
    """Denk-Tokens bringen bei einer Transkription nichts und kosten Laenge —
    bei Flash-Modellen abschalten. Pro-Modelle erlauben das nicht (HTTP 400)."""
    cfg: dict = {"temperature": 0.0, "maxOutputTokens": TRANSKRIPT_MAX_TOKENS}
    if json_antwort:
        cfg["responseMimeType"] = "application/json"
    if "flash" in (GEMINI_MODEL or "").lower():
        cfg["thinkingConfig"] = {"thinkingBudget": 0}
    return cfg


_TRANSKRIPT_PROMPT = (
    "Transkribiere die folgende Audioaufnahme wörtlich und vollständig auf Deutsch. "
    "Gib NUR den gesprochenen Text zurück — ohne Vorrede, ohne Anführungszeichen, "
    "ohne Zeitstempel, ohne Sprecher-Labels. Wenn nichts Verständliches zu hören ist, "
    "gib eine leere Antwort zurück."
)

_MULTILANG_PROMPT = (
    "Du transkribierst eine Audioaufnahme aus dem Arbeitsalltag einer Gebäudereinigungs-Firma. "
    "Der Sprecher kann Deutsch ODER eine andere Sprache sprechen (häufig Türkisch, Polnisch, "
    "Rumänisch, Kroatisch/Bosnisch/Serbisch, Englisch). "
    "Erkenne die gesprochene Sprache, transkribiere wörtlich und liefere eine korrekte deutsche "
    "Übersetzung. Korrigiere offensichtliche Erkennungsfehler sinnvoll. "
    "Antworte AUSSCHLIESSLICH als JSON mit genau diesen Feldern:\n"
    '{\n'
    '  "sprache": "<Sprache des Sprechers auf Deutsch, z.B. Deutsch, Türkisch, Polnisch>",\n'
    '  "original": "<wörtliche Transkription in der Originalsprache>",\n'
    '  "deutsch": "<deutsche Fassung; bei deutschem Original identisch zur Transkription>"\n'
    '}\n'
    "Wenn nichts Verständliches zu hören ist, gib leere Strings zurück."
)


async def transcribe_audio_detail_async(audio_b64: str,
                                        mime_type: str = "audio/webm") -> dict:
    """Mehrsprachige Transkription. Gibt {text, original, sprache} zurueck:

    * ``text``     — deutsche Fassung (immer Deutsch, ggf. uebersetzt)
    * ``original`` — woertliche Transkription in der gesprochenen Sprache
    * ``sprache``  — erkannte Sprache (deutsche Bezeichnung)

    Bei Parsing-Problemen faellt die Funktion robust auf reine
    Deutsch-Transkription zurueck.
    """
    parts = [{"inlineData": {"mimeType": mime_type, "data": audio_b64}},
             {"text": _MULTILANG_PROMPT}]
    raw = await _generate(parts, _transkript_config(json_antwort=True),
                          timeout=TRANSKRIPT_TIMEOUT, pruefe_abbruch=True)
    try:
        d = _parse_json_lenient(raw)
        deutsch = (d.get("deutsch") or "").strip()
        original = (d.get("original") or "").strip()
        sprache = (d.get("sprache") or "").strip()
        # Bei deutscher Aufnahme bleibt `original` laut Prompt leer — die Aufrufer
        # erwarten dort aber den Wortlaut.
        return {"text": deutsch or original,
                "original": original or deutsch,
                "sprache": sprache}
    except KiAntwortAbgeschnitten:
        raise
    except Exception:
        text = await _generate(
            [{"inlineData": {"mimeType": mime_type, "data": audio_b64}},
             {"text": _TRANSKRIPT_PROMPT}],
            _transkript_config(json_antwort=False),
            timeout=TRANSKRIPT_TIMEOUT, pruefe_abbruch=True)
        return {"text": text, "original": text, "sprache": "Deutsch"}


async def transcribe_audio_async(audio_b64: str, mime_type: str = "audio/webm") -> str:
    """Reiner deutscher Transkript-Text (rueckwaertskompatibel)."""
    detail = await transcribe_audio_detail_async(audio_b64, mime_type)
    return detail.get("text", "")


def verfuegbar() -> bool:
    """True, wenn Google-Zugangsdaten bereitstehen — fuer Capability-Anzeigen.

    Bewusst ohne Netzaufruf: Die Oberflaeche will wissen, ob sie den Knopf
    anbieten darf, nicht ob Vertex gerade antwortet.
    """
    if not GEMINI_LOCATIONS:          # keine EU-Region -> Knopf nicht anbieten
        return False
    return bool(os.getenv("GOOGLE_APPLICATION_CREDENTIALS_JSON", "").strip()
                or os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip())
