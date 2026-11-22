"""zb_shared.ki_client — kanonischer KI-Zugang fuer alle Zitzelsberger-Apps.

Loest die kopierten vertex_embeddings.py + die per-App ANTHROPIC_BACKEND-Switches ab
(Konsolidierung P2.3, [d-303]). EU-Default (DSGVO, [d-211]):
  * Embeddings: Vertex text-multilingual-embedding-002 (768 Dim, europe-west3)
  * Claude:     Vertex AI (europe-west1); im Betrieb (Render) ausschliesslich, lokal per
                ANTHROPIC_BACKEND=direct auch die US-API (siehe IM_BETRIEB unten)
  * Modellweiche (v0.3.0): Vertex-Clients kommen im Mantel; `messages.create` mit Sonnet 4.5 laeuft
                ueber die Ersatzliste aus zb_shared.ki_modelle (Abschaltung 30.11.2026).
                Steuerung: KI_WEICHE_AUS, KI_SONNET_NEU, KI_SONNET_REGION, KI_HAIKU_NEU, KI_HAIKU_REGION.

Credentials (Pro-Dienst-Secret statt geteilter Datei, P2.3):
  * GOOGLE_APPLICATION_CREDENTIALS_JSON  — kompletter Service-Account-JSON-Inhalt (Render-Secret), ODER
  * GOOGLE_APPLICATION_CREDENTIALS       — Pfad zur .json (lokal)

Hintergrund [L-188]: nur google-auth (kein grpc) + httpx-REST, damit der gRPC-DNS-Resolver
im Docker-Container die httpx-Aufrufe nicht zerschiesst.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from typing import Literal

from zb_shared import logschutz as _logschutz

# Protokollschutz fuer jede App, die den KI-Client nutzt (v0.2.7, Vorfall 09.11.2026).
_logschutz.einschalten()

# ── Modell-/Region-Registry (EINE zentrale Stelle) ───────────────────────────
EMBED_MODEL = os.getenv("VERTEX_EMBED_MODEL", "text-multilingual-embedding-002")
EMBED_DIM = 768
EMBED_LOCATION = os.getenv("VERTEX_EMBED_LOCATION", "europe-west3")
CLAUDE_LOCATION = os.getenv("VERTEX_CLAUDE_LOCATION", "europe-west1")
# Seit 2026-11-03 (v0.2.6): Im Betrieb (Render, Env RENDER gesetzt) laeuft Claude NUR ueber
# Vertex AI in der EU. Google hat bestaetigt, dass Anthropic dabei kein Unterauftragsverarbeiter
# ist (Google hostet die Modelle, kein Training, EU) — Auftragsverarbeiter ist allein Google.
# Fehlt ANTHROPIC_BACKEND auf Render, gilt 'vertex'; steht dort 'direct', liefert get_anthropic_*
# None (Aufrufer blendet die KI-Funktion aus) statt still an api.anthropic.com (USA) zu gehen.
# Bewusste Ausnahme nur mit ANTHROPIC_DIREKT_AUSNAHME=<Begruendung> (z. B. ai-news-agent:
# web_search gibt es nur auf der Direkt-API, keine Personendaten). Lokal bleibt 'direct' moeglich.
IM_BETRIEB = bool(os.getenv("RENDER"))
ANTHROPIC_BACKEND = os.getenv("ANTHROPIC_BACKEND", "vertex" if IM_BETRIEB else "direct").strip().lower()
DIREKT_AUSNAHME = os.getenv("ANTHROPIC_DIREKT_AUSNAHME", "").strip()


def direkt_erlaubt() -> bool:
    """US-Direktweg nur lokal oder mit ausdruecklicher, begruendeter Ausnahme."""
    return (not IM_BETRIEB) or bool(DIREKT_AUSNAHME)


if IM_BETRIEB and ANTHROPIC_BACKEND != "vertex":
    import logging as _logging
    _logging.getLogger("zb_shared.ki_client").error(
        "ANTHROPIC_BACKEND=%r im Betrieb: %s", ANTHROPIC_BACKEND,
        f"Direktweg per Ausnahme erlaubt ({DIREKT_AUSNAHME})" if DIREKT_AUSNAHME
        else "Claude-Aufrufe werden verweigert (nur Vertex EU erlaubt)")
CLAUDE_MODEL_DIRECT = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
# EU-Default: in europe-west1 ist (Stand 2026-06-26) als aktuelles Claude NUR
# claude-sonnet-4-5@20250929 verfuegbar (sonnet-4-6 existiert dort NICHT -> 404). [L-356]
CLAUDE_MODEL_VERTEX = os.getenv("ANTHROPIC_MODEL_VERTEX", "claude-sonnet-4-5@20250929")


def claude_model() -> str:
    """Das passende Claude-Modell je Backend (Vertex braucht den @version-Suffix)."""
    return CLAUDE_MODEL_VERTEX if ANTHROPIC_BACKEND == "vertex" else CLAUDE_MODEL_DIRECT


def using_vertex() -> bool:
    return ANTHROPIC_BACKEND == "vertex"


# ── GCP-Credentials-Bootstrap (Render-Secret -> ADC) ─────────────────────────
def ensure_gcp_creds() -> bool:
    """Stellt Application-Default-Credentials bereit: GOOGLE_APPLICATION_CREDENTIALS_JSON
    (Inhalt) -> Temp-Datei -> GOOGLE_APPLICATION_CREDENTIALS. True, wenn Creds verfuegbar."""
    pfad = (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    if pfad.startswith("{"):
        # v0.2.7: Schlüssel-INHALT steht in der Pfad-Variable (Vorfall 09.11.2026). Früher hiess
        # es hier „vorhanden“, google-auth versuchte den Inhalt als Datei zu oeffnen und schrieb
        # ihn in die Fehlermeldung. Jetzt: wie _JSON behandeln, Pfad-Variable ersetzen, warnen
        # (ohne Inhalt).
        import logging as _logging
        _logging.getLogger("zb_shared.ki_client").warning(
            "GOOGLE_APPLICATION_CREDENTIALS enthaelt JSON statt eines Dateipfads — bitte in "
            "GOOGLE_APPLICATION_CREDENTIALS_JSON umbenennen. Wird diesmal automatisch umgesetzt.")
        os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
        if not os.getenv("GOOGLE_APPLICATION_CREDENTIALS_JSON", "").strip():
            os.environ["GOOGLE_APPLICATION_CREDENTIALS_JSON"] = pfad
        pfad = ""
    if pfad:
        return True
    raw = os.getenv("GOOGLE_APPLICATION_CREDENTIALS_JSON", "").strip()
    if not raw:
        return False
    try:
        info = json.loads(raw)
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(info, f)
        f.close()
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = f.name
        return True
    except Exception:
        return False


# ── Vertex-Embeddings (REST, kein grpc) ──────────────────────────────────────
_creds = None
_creds_lock = threading.Lock()


def _vertex_credentials():
    from google.oauth2 import service_account
    import google.auth.transport.requests

    global _creds
    if _creds is None:
        with _creds_lock:
            if _creds is None:
                scopes = ["https://www.googleapis.com/auth/cloud-platform"]
                j = os.getenv("GOOGLE_APPLICATION_CREDENTIALS_JSON", "").strip()
                if j:
                    _creds = service_account.Credentials.from_service_account_info(
                        json.loads(j), scopes=scopes)
                else:
                    p = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
                    if not p:
                        raise RuntimeError(
                            "Keine GCP-Credentials: GOOGLE_APPLICATION_CREDENTIALS_JSON (Inhalt) "
                            "oder GOOGLE_APPLICATION_CREDENTIALS (Pfad) setzen.")
                    _creds = service_account.Credentials.from_service_account_file(p, scopes=scopes)
    if not _creds.valid:
        _creds.refresh(google.auth.transport.requests.Request())
    return _creds


def _embed_endpoint() -> str:
    creds = _vertex_credentials()
    pid = creds.project_id
    if not pid:
        raise RuntimeError("Service-Account-JSON enthaelt keine project_id.")
    return (f"https://{EMBED_LOCATION}-aiplatform.googleapis.com/v1/"
            f"projects/{pid}/locations/{EMBED_LOCATION}/"
            f"publishers/google/models/{EMBED_MODEL}:predict")


def _payload(texts: list[str], kind: str) -> dict:
    task = "RETRIEVAL_DOCUMENT" if kind == "passage" else "RETRIEVAL_QUERY"
    return {"instances": [{"content": t, "task_type": task} for t in texts]}


def embed_batch_sync(texts: list[str], kind: Literal["passage", "query"] = "passage") -> list[list[float]]:
    """Synchrone Vertex-Embeddings (768 Dim, EU). Vertex-Limit 5 instances/Call -> intern gebatcht."""
    import httpx
    if not texts:
        return []
    creds = _vertex_credentials()
    endpoint = _embed_endpoint()
    out: list[list[float]] = []
    with httpx.Client(timeout=30.0) as c:
        for i in range(0, len(texts), 5):
            r = c.post(endpoint,
                       headers={"Authorization": f"Bearer {creds.token}", "Content-Type": "application/json"},
                       json=_payload(texts[i:i + 5], kind))
            if r.status_code != 200:
                raise RuntimeError(f"Vertex Embed HTTP {r.status_code}: {r.text[:300]}")
            for p in r.json().get("predictions", []):
                out.append(list(p["embeddings"]["values"]))
    return out


async def embed_batch_async(texts: list[str], kind: Literal["passage", "query"] = "passage") -> list[list[float]]:
    """Async-Variante (FastAPI). Identischer Vektor-Raum wie embed_batch_sync."""
    import httpx
    if not texts:
        return []
    creds = _vertex_credentials()
    endpoint = _embed_endpoint()
    out: list[list[float]] = []
    async with httpx.AsyncClient(timeout=30.0) as c:
        for i in range(0, len(texts), 5):
            r = await c.post(endpoint,
                             headers={"Authorization": f"Bearer {creds.token}", "Content-Type": "application/json"},
                             json=_payload(texts[i:i + 5], kind))
            if r.status_code != 200:
                raise RuntimeError(f"Vertex Embed HTTP {r.status_code}: {r.text[:300]}")
            for p in r.json().get("predictions", []):
                out.append(list(p["embeddings"]["values"]))
    return out


def embed_query(text: str) -> list[float]:
    return embed_batch_sync([text], kind="query")[0]


async def embed_query_async(text: str) -> list[float]:
    """Async-Einzel-Query-Embedding (768 Dim, EU). Identischer Vektor-Raum wie embed_query."""
    return (await embed_batch_async([text], kind="query"))[0]


def gcp_credentials():
    """Refreshte GCP-Service-Account-Credentials (mit .token) fuer Apps, die selbst Vertex-REST-Calls
    bauen (z. B. vertex_gemini). Ersetzt das fruehere per-App vertex_embeddings._get_credentials()."""
    return _vertex_credentials()


# ── Modellweiche (v0.3.0): Mantel um den Vertex-Client ───────────────────────
# Google schaltet claude-sonnet-4-5@20250929 auf Vertex am 30.11.2026 ab. Im Vertex-Fall liefern
# get_anthropic_async()/_sync() deshalb einen duennen Mantel: NUR `messages.create` faehrt die
# Ersatzkette aus zb_shared.ki_modelle (Sonnet 5.5 -> Sonnet 5 -> Sonnet 4.6, jeweils Region `eu`,
# zuletzt das alte Modell mit den Original-Parametern). Alles andere (messages.stream,
# messages.count_tokens, beta, models …) wird unveraendert an den SDK-Client durchgereicht -
# also OHNE Weiche. `with_options()`/`copy()` liefern wieder einen Mantel.
#
# Erkennungsmerkmal: Attribut `_zb_weiche = True`; der rohe SDK-Client steht in `_zb_roh`.
# Wer selbst weicht (MA-App: ki_buch._Messages), muss den Mantel erkennen und `_zb_roh` nehmen,
# sonst laufen zwei Weichen hintereinander (die innere greift dann, die aeussere sieht nur noch
# einen Nicht-Vertex-Client und bucht das alte Modell).
# Direktweg (ANTHROPIC_BACKEND=direct) bleibt ohne Mantel, wie bisher.
import inspect as _inspect
import logging as _logging_mod
import time as _time

_wlog = _logging_mod.getLogger("zb_shared.ki_client")
_geschwister_lock = threading.Lock()


def _eu_basis_url(region: str) -> str:
    """Endpunkt AUSDRUECKLICH aus der (EU-)Region - nie aus ANTHROPIC_VERTEX_BASE_URL, sonst ginge
    `locations/eu/…` an einen dort eingetragenen fremden Host."""
    if region == "eu":
        return "https://aiplatform.eu.rep.googleapis.com/v1"
    return f"https://{region}-aiplatform.googleapis.com/v1"


def _geschwister_client(inner, region: str):
    """Client GLEICHER Klasse (sync/async Vertex) fuer die Zielregion - lazy, einmal je Original.

    Der Ersatz haengt AM Original (Attribut) und lebt so lange wie dieses (ein prozessweit geteilter
    Async-Client scheiterte nach dem Ende eines Event-Loops mit „Event loop is closed“). Gleiche
    Projekt-ID, Zeitlimits, Wiederholungen, Anmeldung. Nur EU-Regionen."""
    from zb_shared import ki_modelle
    if not ki_modelle.region_erlaubt(region):
        raise ValueError(f"Region {region!r} ist nicht EU-zulaessig")
    if (getattr(inner, "region", None) or "") == region:
        return inner
    with _geschwister_lock:
        ablage = getattr(inner, "_zb_geschwister", None)
        if not isinstance(ablage, dict):
            ablage = {}
            try:
                setattr(inner, "_zb_geschwister", ablage)
            except Exception:                                    # noqa: BLE001
                pass                                             # dann eben je Aufruf neu
        c = ablage.get(region)
        if c is not None:
            return c
        kw = {"region": region, "project_id": getattr(inner, "project_id", None),
              "base_url": _eu_basis_url(region)}
        for attr in ("timeout", "max_retries", "credentials"):
            wert = getattr(inner, attr, None)
            if wert is not None and type(wert).__name__ not in ("NotGiven", "Omit"):
                kw[attr] = wert
        try:
            c = type(inner)(**kw)
        except TypeError:
            c = type(inner)(region=region, project_id=kw["project_id"], base_url=kw["base_url"])
        ablage[region] = c
        return c


def _modell_aus(antwort, gewaehlt):
    m = getattr(antwort, "model", None)
    return m if isinstance(m, str) and m else gewaehlt


def _ist_async(client) -> bool:
    """Das SDK legt um `create` eine synchrone Huelle - massgeblich ist die Klasse von
    `client.messages` (AsyncMessages vs. Messages), wie in ki_buch."""
    msgs = getattr(client, "messages", None)
    if _inspect.iscoroutinefunction(getattr(msgs, "create", None)):
        return True
    return any(k.__name__.startswith("Async") for k in type(msgs).__mro__)


class _WeicheMessages:
    """`create` faehrt die Ersatzkette; alles andere (stream, count_tokens …) geht unveraendert durch."""

    def __init__(self, client, asynchron: bool):
        self._client = client                    # roher SDK-Client (Klasse, Region, Projekt)
        self._inner = client.messages
        self.create = self._create_async if asynchron else self._create_sync

    def __getattr__(self, name):
        if name == "_inner":
            raise AttributeError(name)
        return getattr(self._inner, name)

    def _stufen(self, kw):
        """[(messages, neue Parameter, erzwungenes Werkzeug, modell, region), …] oder None. Wirft nie."""
        try:
            from zb_shared import ki_modelle
            plan = ki_modelle.plane(kw.get("model"), self._client)
            if plan is None:
                return None
            stufen = []
            for modell, region in plan.ziele():
                neu_kw, erzwungen = ki_modelle.passe_an(kw, modell)
                ziel = _geschwister_client(self._client, region)
                msgs = self._inner if ziel is self._client else ziel.messages
                stufen.append((msgs, neu_kw, erzwungen, modell, region))
            return stufen or None
        except Exception as e:                                   # noqa: BLE001
            _wlog.warning("KI-Modellweiche nicht anwendbar (%s) — altes Modell", type(e).__name__)
            return None

    @staticmethod
    def _fehler(e, modell, region, alt) -> bool:
        """True = naechstes Ziel bzw. zuletzt das alte Modell (und dieses Ziel eine Weile sperren)."""
        from zb_shared import ki_modelle
        if ki_modelle.rueckfall_erlaubt(e):
            ki_modelle.sperren(modell, region, e)
            _wlog.warning("KI-Modellweiche: %s (%s) lehnt ab (%s %s) — naechstes Ziel (statt %s)",
                          modell, region, type(e).__name__, ki_modelle.status_von(e) or "", alt)
            return True
        return False

    @staticmethod
    def _ergebnis_schlecht(antwort, modell, erzwungen) -> bool:
        """True = naechstes Ziel, weil dieses ablehnte (`stop_reason == "refusal"`, oft mit leerem
        content) oder das geforderte Werkzeug nicht aufrief."""
        from zb_shared import ki_modelle
        if getattr(antwort, "stop_reason", None) == "refusal":
            grund = "Ablehnung"
        elif not ki_modelle.ruft_werkzeug(antwort, erzwungen):
            grund = "WerkzeugNichtAufgerufen"
        else:
            return False
        _wlog.warning("KI-Modellweiche: %s %s (Werkzeug %s) — naechstes Ziel", modell, grund, erzwungen)
        return True

    @staticmethod
    def _letzte_statt_alt(e, letzte):
        if letzte is None:
            raise e
        # Altes Modell weg (z. B. nach der Abschaltung): dann die letzte Antwort eines Ziels -
        # die Aufrufer behandeln „kein Werkzeugaufruf“ ohnehin selbst.
        _wlog.warning("KI-Modellweiche: altes Modell nicht erreichbar (%s) — letzte Antwort von %s",
                      type(e).__name__, _modell_aus(letzte, None))
        return letzte

    async def _create_async(self, *args, **kw):
        stufen = self._stufen(kw)
        if not stufen:
            return await self._inner.create(*args, **kw)
        letzte = None
        for msgs, neu_kw, erzwungen, modell, region in stufen:
            t0 = _time.monotonic()
            try:
                antwort = await msgs.create(*args, **neu_kw)
            except Exception as e:
                if self._fehler(e, modell, region, kw.get("model")):
                    continue
                raise
            if self._ergebnis_schlecht(antwort, modell, erzwungen):
                letzte = antwort
                continue
            _wlog.info("KI-Modellweiche: %s -> %s (%s) in %d ms", kw.get("model"),
                       _modell_aus(antwort, modell), region, int((_time.monotonic() - t0) * 1000))
            return antwort
        try:
            return await self._inner.create(*args, **kw)
        except Exception as e:                                   # noqa: BLE001
            return self._letzte_statt_alt(e, letzte)

    def _create_sync(self, *args, **kw):
        stufen = self._stufen(kw)
        if not stufen:
            return self._inner.create(*args, **kw)
        letzte = None
        for msgs, neu_kw, erzwungen, modell, region in stufen:
            t0 = _time.monotonic()
            try:
                antwort = msgs.create(*args, **neu_kw)
            except Exception as e:
                if self._fehler(e, modell, region, kw.get("model")):
                    continue
                raise
            if self._ergebnis_schlecht(antwort, modell, erzwungen):
                letzte = antwort
                continue
            _wlog.info("KI-Modellweiche: %s -> %s (%s) in %d ms", kw.get("model"),
                       _modell_aus(antwort, modell), region, int((_time.monotonic() - t0) * 1000))
            return antwort
        try:
            return self._inner.create(*args, **kw)
        except Exception as e:                                   # noqa: BLE001
            return self._letzte_statt_alt(e, letzte)


class _WeicheClient:
    """Durchreichender Mantel um AnthropicVertex/AsyncAnthropicVertex (nur messages.create weicht)."""

    _zb_weiche = True

    def __init__(self, inner):
        self._zb_roh = inner
        self.messages = _WeicheMessages(inner, _ist_async(inner))

    def __getattr__(self, name):
        if name == "_zb_roh":                                    # z. B. waehrend copy/pickle
            raise AttributeError(name)
        return getattr(self._zb_roh, name)

    # `client.with_options(timeout=…).messages.create(…)` bleibt so ebenfalls in der Weiche.
    def with_options(self, *args, **kw):
        return _WeicheClient(self._zb_roh.with_options(*args, **kw))

    def copy(self, *args, **kw):
        return _WeicheClient(self._zb_roh.copy(*args, **kw))

    def __repr__(self):
        return f"<zb_shared Modellweiche um {self._zb_roh!r}>"


def mit_weiche(client):
    """Vertex-Client in den Weichen-Mantel huellen (idempotent; None/Direkt-Client unveraendert)."""
    if client is None or getattr(client, "_zb_weiche", False):
        return client
    from zb_shared import ki_modelle
    if not ki_modelle.ist_vertex(client):
        return client
    return _WeicheClient(client)


def weiche_stand() -> dict:
    """Einstellung der Modellweiche fuer /health (ohne Geheimnisse)."""
    from zb_shared import __version__, ki_modelle
    return {"zb_shared": __version__, **ki_modelle.stand()}


# ── Claude-Client: direct (US) oder Vertex (EU) ──────────────────────────────
def get_anthropic_async():
    """AsyncAnthropic (direct) ODER AsyncAnthropicVertex (EU) je ANTHROPIC_BACKEND.
    Im Vertex-Fall im Weichen-Mantel (v0.3.0, siehe oben; `_zb_weiche = True`).
    None, wenn Voraussetzungen fehlen (Key/Creds) -> Aufrufer blendet KI-Funktion aus."""
    try:
        import anthropic
    except ImportError:
        return None
    try:
        if ANTHROPIC_BACKEND == "vertex":
            if not ensure_gcp_creds():
                return None
            from anthropic import AsyncAnthropicVertex
            return mit_weiche(AsyncAnthropicVertex(region=CLAUDE_LOCATION,
                                                   project_id=_vertex_credentials().project_id))
        if not direkt_erlaubt():
            return None
        key = os.getenv("ANTHROPIC_API_KEY")
        if not key:
            return None
        return anthropic.AsyncAnthropic(api_key=key)
    except Exception:
        return None


def get_anthropic_sync():
    """Synchrone Variante (Skripte/Hintergrund). Vertex-Fall ebenfalls im Weichen-Mantel."""
    try:
        import anthropic
    except ImportError:
        return None
    try:
        if ANTHROPIC_BACKEND == "vertex":
            if not ensure_gcp_creds():
                return None
            from anthropic import AnthropicVertex
            return mit_weiche(AnthropicVertex(region=CLAUDE_LOCATION,
                                              project_id=_vertex_credentials().project_id))
        if not direkt_erlaubt():
            return None
        key = os.getenv("ANTHROPIC_API_KEY")
        if not key:
            return None
        return anthropic.Anthropic(api_key=key)
    except Exception:
        return None
