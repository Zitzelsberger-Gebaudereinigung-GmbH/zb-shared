# -*- coding: utf-8 -*-
"""Wachhund — Schutz vor Angriffen von außen für alle Zitzelsberger-Apps (v0.4.3, 21.12.2026).

WOZU
----
Konzept „Security-Agent Wachhund“ ([log-3335]): Nacht-Monitor und Monats-Selbsttest bemerken einen
Angriff frühestens nachts. Der Wachhund sieht JEDE Anfrage und reagiert in Sekunden:

* **Honigtopf-Pfade** (`/.env`, `/.git/…`, `/wp-login.php`, `*.php` …) ruft kein Mensch auf — wer sie
  anfragt, ist ein Scanner: sofort 24 h Sperre (nur für nicht angemeldete Anfragen).
* **Muster je Absender** in kurzen Fenstern: viele 404 (Pfad-Scan), viele 401/403 (Raten),
  viele Fehlversuche an Anmelde-Pfaden (Code raten) → Sperre 15 min, Wiederholung 2 h, dann 24 h.
* **Verteilte Angriffe**: sehr viele Anmelde-Fehlversuche über alle Absender → Ereignis „kritisch“
  (keine Sperre — die träfe Unbeteiligte).
* **Konto-Schutz** (W3): ein gültiges Konto ruft ungewöhnlich viel ab oder exportiert in Serie →
  Ereignis „kritisch“ für den Menschen. Mitarbeitende werden NIE automatisch gesperrt.

GRUNDSÄTZE
----------
* **Regeln entscheiden, keine KI.** Die KI (in der App) schreibt höchstens das Lagebild.
* **Nur nicht angemeldete Anfragen werden gesperrt.** Mobilfunk-Kunden teilen sich oft eine Adresse
  (Carrier-NAT). Ausnahme „hart“: Wer WÄHREND einer Sperre weiter in Serie 401 sammelt, ist kein
  Mensch → 2 h für alle Anfragen dieser Adresse.
* **Keine volle IP-Adresse gespeichert.** Ereignisse tragen `ip_kurz` (letztes Oktett/Gruppen weg)
  und `ip_hash` (HMAC mit dem App-Salz). Sperren laufen über den Hash. Keine Inhalte, keine Abfrage-
  parameter, Pfade gekürzt.
* **Modus** `beobachten` (Standard): alles wird erkannt und gemeldet, aber nichts gesperrt
  (`wuerde_sperren`). `scharf`: Sperren greifen. Der Modus kann eine Funktion sein (je Anfrage gelesen).
* **Darf die App nie stören.** Jeder interne Fehler wird geschluckt und protokolliert; die Anfrage
  läuft dann ungeprüft weiter. Kein Netz, keine Datenbank im Anfragepfad — Speichern macht die App
  über den Rückruf `melden` (soll nur in eine Warteschlange legen).
* **EIN Prozess.** Zähler liegen im Speicher. Bei mehreren Instanzen braucht es einen gemeinsamen
  Speicher (dann Sperren über `sperren_setzen` aus der DB nachladen — das tut die MA-App ohnehin).
* Die IP kommt aus `CF-Connecting-IP`/`True-Client-IP` NUR, wenn die Anfrage nachweislich von einem
  Cloudflare-Rand kommt (v0.4.3): Maßgeblich ist die äußerste öffentliche Adresse, die unsere eigene
  Infrastruktur gesehen hat — der rechteste nicht-interne Eintrag in `X-Forwarded-For` (Render hängt
  ihn an; alles links davon kann der Client fälschen), ohne Kette die Socket-Adresse. Liegt diese
  Adresse in `CLOUDFLARE_NETZE`, gilt der Cloudflare-Kopf, sonst diese Adresse selbst. So kann niemand,
  der Render direkt anspricht, per Kopfzeile die Adresse eines Kunden sperren lassen.
  Achtung: `uvicorn --forwarded-allow-ips '*'` setzt `scope["client"]` auf den LINKESTEN (fälschbaren)
  Eintrag — deshalb liest der Wachhund die Kette selbst.

`/.wachhund-probe` beantwortet der Wachhund selbst (404 + `X-Wachhund: an; modus=…`) — daran prüft
der Monats-Selbsttest von außen, dass er in jeder App läuft, ohne etwas auszulösen.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import re
import threading
import time
from collections import deque
from typing import Callable, Iterable, Optional, Union

_log = logging.getLogger("zb_shared.wachhund")

PROBE_PFAD = "/.wachhund-probe"

# Kein Pfad, den eine unserer Apps bedient. Neue Einträge nur, wenn sicher ist, dass KEINE App ihn nutzt.
HONIGTOPF = re.compile(
    r"(^/\.env|^/\.git(/|$)|^/\.svn(/|$)|^/\.hg(/|$)|^/\.aws(/|$)|^/\.ssh(/|$)|^/\.ds_store$|^/\.htpasswd"
    r"|^/wp-(login|admin|content|includes|config)|/xmlrpc\.php|\.php\d?$|\.aspx?$|\.jsp$|\.cgi$"
    r"|^/phpmyadmin|^/pma(/|$)|^/myadmin|^/server-status|^/actuator(/|$)|^/cgi-bin/|^/vendor/phpunit"
    r"|^/boaform|^/hnap1|^/solr/|^/jenkins|^/druid/|^/console/|^/manager/html|^/telescope"
    r"|\.(sql|bak|old|swp)$|^/backup(\.|/)|^/dump\.|^/config\.(json|ya?ml)$|^/web\.config$)",
    re.I,
)

DAUER = {1: 15 * 60, 2: 2 * 3600, 3: 24 * 3600}
HART_DAUER = 2 * 3600

# Schwellen (Anzahl, Fenster in s). Kalibriert werden sie in den 14 Tagen „beobachten“.
SCAN_404 = (40, 300)
AUTH_FEHLER = (30, 300)
LOGIN_FEHLER = (10, 600)
LOGIN_VERTEILT = (150, 3600)
HART_401 = (30, 600)
KONTO_GESAMT = (1500, 600)
KONTO_EXPORT = (40, 600)
#: Nur echte Massen-Exporte (v0.4.3): „alle“, „bulk“, „download“ und PDF-Routen trafen Alltagswege
#: (Jour-fixe-Punkte, Berichte in Serie) und lösten Fehlalarme an die GF aus.
EXPORT_MUSTER = re.compile(r"(^|/)exports?(/|$)|\.(csv|xlsx|zip)$", re.I)
LOGIN_STATUS = (400, 401, 403, 422, 429)

_MAX_EINTRAEGE = 50000
_LAENGSTES_FENSTER = max(SCAN_404[1], AUTH_FEHLER[1], LOGIN_FEHLER[1], LOGIN_VERTEILT[1], HART_401[1],
                         KONTO_GESAMT[1], KONTO_EXPORT[1])
_FEGEN_TAKT_S = 60

#: Cloudflare-Randadressen (https://www.cloudflare.com/ips-v4 und /ips-v6, Stand 21.12.2026). Fest im
#: Code, damit kein Netzabruf im Anfragepfad nötig ist. Ändert Cloudflare die Liste, fällt der Wachhund
#: für neue Randadressen auf die Randadresse selbst zurück (zählt dann zu grob, sperrt aber keinen Fremden).
CLOUDFLARE_NETZE = tuple(ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32",
))
#: Interne Sprünge (Render-Lastverteiler, Docker, lokal) — werden in der Kette übersprungen. Bewusst
#: eine feste Liste statt `is_private`: Python zählt auch Dokumentations-Netze (203.0.113.0/24 …) dazu.
_INTERNE_NETZE = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10",
))

#: Werden beobachtet, aber NIE gesperrt: Seiten und statische Dateien laden auch Mitarbeitende ohne
#: Anmelde-Kopfzeile. Hinter einer Mobilfunk-Adresse (Carrier-NAT) mit einem Scanner dürfen sie die App
#: trotzdem öffnen können. Geschützt werden die Schnittstellen.
FREI_STANDARD = re.compile(r"^/($|static/|sw\.js$|favicon|robots\.txt$|[^/]+\.(html?|js|css|png|svg|ico|webmanifest|txt)$)", re.I)


def ip_kurz(ip: str) -> str:
    """Gekürzte Adresse für Menschen: IPv4 ohne letztes Oktett, IPv6 nur die ersten 3 Gruppen."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return "?"
    if a.version == 4:
        t = str(a).split(".")
        return ".".join(t[:3]) + ".x"
    voll = a.exploded.split(":")
    return ":".join(voll[:3]) + "::x"


def ip_schluessel(ip: str) -> str:
    """Zähl-/Sperrschlüssel: IPv4 voll, IPv6 als /64-Netz (sonst wechselt ein Angreifer die Adresse
    in seinem Netz bei jeder Anfrage und läuft an jeder Sperre vorbei)."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip or "?"
    if a.version == 6:
        return str(ipaddress.ip_network(f"{a}/64", strict=False))
    return str(a)


def _hart_aktiv(s: Optional[dict], jetzt: float) -> bool:
    return bool(s and s.get("hart") and float(s.get("hart_bis") or s.get("bis") or 0) > jetzt)


def ip_hash(ip: str, salz: bytes) -> str:
    return hmac.new(salz, ip_schluessel(ip).encode(), hashlib.sha256).hexdigest()[:16]


def _pfad_normal(pfad: str) -> str:
    """`//.env` → `/.env` (v0.4.3): doppelte Schrägstriche umgingen sonst die Honigtopf-Muster."""
    return re.sub(r"/{2,}", "/", pfad or "")


def ist_honigtopf(pfad: str) -> bool:
    return bool(HONIGTOPF.search(_pfad_normal(pfad)))


#: Ein Pfad-Abschnitt bleibt nur lesbar, wenn er wie ein fester Routenname aussieht: Kleinbuchstaben,
#: Punkt, Binde-/Unterstrich, höchstens 24 Zeichen, keine Ziffer. Alles andere (IDs, UUIDs, Token,
#: Link-Codes, E-Mail-Adressen, Namen in Großschreibung, Prozent-Kodiertes) wird zu „…“ (v0.4.3).
_ABSCHNITT_OK = re.compile(r"^[a-z._-]{1,24}$")


def _kurz_pfad(pfad: str) -> str:
    """Pfad für DB, Log und Anzeige: ohne Abfrage/Fragment, ohne Steuerzeichen, dynamische Abschnitte
    maskiert, höchstens 8 Abschnitte. `/.env` und `/wp-login.php` bleiben lesbar."""
    p = re.split(r"[?#]", pfad or "/", maxsplit=1)[0]
    p = re.sub(r"[\x00-\x1f\x7f]", "", p)      # Steuerzeichen (z. B. %00) bricht sonst die Datenbank
    p = _pfad_normal(p)
    teile = p.split("/")
    aus = [t if (t == "" or _ABSCHNITT_OK.match(t)) else "…" for t in teile[:9]]
    if len(teile) > 9:
        aus.append("…")
    return ("/".join(aus) or "/")[:120]


class _Fenster:
    """Gleitende Zähler je Schlüssel.

    Überlauf (v0.4.3): Früher wurde bei 50.000 Schlüsseln ALLES geleert — ein Angreifer mit vielen
    Adressen setzte so jeden laufenden Zähler zurück. Jetzt werden zuerst abgelaufene Schlüssel
    weggefegt; ist danach noch kein Platz, wird der NEUE Schlüssel ignoriert (bestehende zählen weiter)
    und `ignoriert` hochgezählt. Globale Zähler (1-Tupel wie `("login_alle",)`) bekommen immer Platz."""

    def __init__(self):
        self.d: dict = {}
        self.max = _MAX_EINTRAEGE
        self.ignoriert = 0
        self._gefegt = -1e18

    def _fegen(self, jetzt: float) -> None:
        if jetzt - self._gefegt < _FEGEN_TAKT_S:
            return
        self._gefegt = jetzt
        grenze = jetzt - _LAENGSTES_FENSTER
        for k in [k for k, q in self.d.items() if not q or q[-1] <= grenze]:
            del self.d[k]

    def zaehle(self, schluessel, jetzt: float, fenster: int) -> int:
        q = self.d.get(schluessel)
        if q is None:
            if len(self.d) >= self.max:
                self._fegen(jetzt)
            if len(self.d) >= self.max and not (isinstance(schluessel, tuple) and len(schluessel) == 1):
                self.ignoriert += 1
                return 0
            q = self.d[schluessel] = deque()
        while q and q[0] <= jetzt - fenster:
            q.popleft()
        q.append(jetzt)
        return len(q)

    def leeren(self, schluessel) -> None:
        self.d.pop(schluessel, None)


class Waechter:
    """Die Regel-Maschine — ohne ASGI, damit sie sich direkt testen lässt."""

    def __init__(self, app_name: str, salz: Union[str, bytes], *,
                 modus: Union[str, Callable[[], str]] = "beobachten",
                 melden: Optional[Callable[[dict], None]] = None,
                 login_pfade: Iterable[str] = (),
                 uhr: Callable[[], float] = time.time):
        self.app = app_name
        self.salz = salz.encode() if isinstance(salz, str) else (salz or b"zb-wachhund")
        self._modus = modus
        self._melden = melden
        self.login_pfade = tuple(login_pfade)
        self.uhr = uhr
        self._lock = threading.Lock()
        self._f = _Fenster()
        self.sperren: dict[str, dict] = {}        # ip_hash -> {stufe, bis, hart, grund, ip_kurz}
        self._letzte_stufe: dict[str, tuple] = {}  # ip_hash -> (stufe, zeit) für die Steigerung
        self._gemeldet: dict = {}                  # Drossel: schluessel -> zeit
        self.bekannte: Optional[frozenset] = None  # gültige Kontokennungen (sub); None = nicht genutzt
        self.stat = {"anfragen": 0, "abgewiesen": 0, "honigtopf": 0, "sperren": 0, "kritisch": 0,
                     "konto_spitze": 0, "ueberlauf_ignoriert": 0, "cf_kopf_verworfen": 0, "fehler": 0,
                     "seit": self.uhr()}
        self._ueberlauf_gemeldet = False
        self._gefegt: dict = {}

    # ── Modus / Hilfen ─────────────────────────────────────────────────────────
    @property
    def modus(self) -> str:
        try:
            m = self._modus() if callable(self._modus) else self._modus
        except Exception:                                   # noqa: BLE001
            m = "beobachten"
        return "scharf" if str(m).strip().lower() == "scharf" else "beobachten"

    def _melde(self, e: dict, drossel: Optional[tuple] = None, sekunden: int = 600) -> None:
        if drossel is not None:
            t = self._gemeldet.get(drossel)
            if t and self.uhr() - t < sekunden:
                return
            if t is None and not self._platz(self._gemeldet, "gemeldet", 3600, lambda v: v):
                return                                      # voll: lieber still als Meldeflut
            self._gemeldet[drossel] = self.uhr()
        e.setdefault("app", self.app)
        e.setdefault("zeit", self.uhr())
        e.setdefault("modus", self.modus)
        if e.get("schwere") == "kritisch":
            self.stat["kritisch"] += 1
        if self._melden:
            try:
                self._melden(e)
            except Exception:                               # noqa: BLE001
                _log.exception("Wachhund: Melden fehlgeschlagen")

    def _platz(self, d: dict, name: str, alter_s: float, zeit_von: Callable) -> bool:
        """Platz für einen NEUEN Schlüssel in d? Sonst Veraltetes wegfegen (höchstens 1×/min); ist es dann
        noch voll: False (neuer Schlüssel wird ignoriert, Bestand bleibt) — nie alles leeren (v0.4.3)."""
        if len(d) < _MAX_EINTRAEGE:
            return True
        jetzt = self.uhr()
        if jetzt - self._gefegt.get(name, -1e18) >= _FEGEN_TAKT_S:
            self._gefegt[name] = jetzt
            for k in [k for k, v in d.items() if jetzt - float(zeit_von(v) or 0) > alter_s]:
                del d[k]
        if len(d) < _MAX_EINTRAEGE:
            return True
        self.stat["ueberlauf_ignoriert"] += 1
        self._ueberlauf_melden(name)
        return False

    def _ueberlauf_melden(self, name: str) -> None:
        if self._ueberlauf_gemeldet:
            return
        self._ueberlauf_gemeldet = True
        _log.warning("Wachhund: Zähler voll (%s, %s Einträge) — neue Adressen werden nicht mehr gezählt", name,
                     _MAX_EINTRAEGE)
        self._melde({"art": "ueberlauf", "schwere": "warn", "anzahl": _MAX_EINTRAEGE,
                     "grund": f"Zähler voll ({_MAX_EINTRAEGE} Einträge): neue Adressen werden nicht mehr "
                              "gezählt, bestehende Zähler laufen weiter. Hinweis auf eine Flut vieler Adressen."})

    def _ueberlauf_pruefen(self) -> None:
        n = self._f.ignoriert
        if n:
            self.stat["ueberlauf_ignoriert"] += n
            self._f.ignoriert = 0
            self._ueberlauf_melden("fenster")

    def _ist_login(self, pfad: str) -> bool:
        return any(pfad.startswith(p) for p in self.login_pfade)

    def bekannte_setzen(self, kennungen: Iterable[str]) -> None:
        """Kennungen (JWT-`sub`) aller gültigen Konten, z. B. aktive Mitarbeitende. Ist die Liste gesetzt,
        gilt eine Anfrage nur dann als angemeldet, wenn ihr Token eine dieser Kennungen trägt — ein
        erfundener Token („Bearer xxxx…“) zählt dann wie eine anonyme Anfrage. Eine leere Liste wird
        ignoriert (sonst sperrte ein Ladefehler alle aus)."""
        neu = frozenset(str(k) for k in (kennungen or ()) if k)
        if neu:
            self.bekannte = neu

    # ── Sperren ───────────────────────────────────────────────────────────────
    def gesperrt(self, ip: str, angemeldet: bool) -> Optional[dict]:
        """Aktive Sperre für diese Adresse, sonst None. Im Modus „beobachten“ sperrt nichts — auch
        keine aus der Datenbank geladene Sperre (Rückschalten muss sofort wirken)."""
        if self.modus != "scharf":
            return None
        h = ip_hash(ip, self.salz)
        s = self.sperren.get(h)
        if not s:
            return None
        if s["bis"] <= self.uhr():
            with self._lock:
                self.sperren.pop(h, None)
            return None
        if angemeldet and not _hart_aktiv(s, self.uhr()):
            return None
        return s

    def _sperren(self, ip: str, grund: str, *, stufe: Optional[int] = None, hart: bool = False,
                 anzahl: int = 0, pfad: str = "") -> None:
        h = ip_hash(ip, self.salz)
        jetzt = self.uhr()
        if stufe is None:
            vorher = self._letzte_stufe.get(h)
            stufe = min(3, vorher[0] + 1) if vorher and jetzt - vorher[1] < 86400 else 1
        dauer = HART_DAUER if hart else DAUER[stufe]
        alt = self.sperren.get(h)
        if alt and alt["bis"] >= jetzt + dauer and (alt.get("hart") or not hart):
            return                                          # schon mindestens so streng gesperrt
        scharf = self.modus == "scharf"
        vorher = self._letzte_stufe.get(h)
        if not scharf and vorher and vorher[0] >= stufe and jetzt - vorher[1] < dauer:
            return                                          # beobachten: dieselbe Sperre nicht dauernd melden
        if h in self._letzte_stufe or self._platz(self._letzte_stufe, "stufe", 86400, lambda v: v[1]):
            self._letzte_stufe[h] = (stufe, jetzt)
        bis = max(jetzt + dauer, alt["bis"]) if alt else jetzt + dauer   # „hart“ verkürzt nie eine längere Sperre
        # „hart“ wirkt höchstens HART_DAUER (v0.4.3) — auch wenn die Grundsperre (z. B. 24 h) länger läuft.
        hart_bis = jetzt + HART_DAUER if hart else (float(alt.get("hart_bis") or 0) if alt else 0.0)
        s = {"stufe": max(stufe, alt["stufe"]) if alt else stufe, "bis": bis, "hart": hart or bool(alt and alt.get("hart")),
             "hart_bis": min(hart_bis, bis), "grund": grund, "ip_kurz": ip_kurz(ip), "seit": jetzt}
        if scharf:
            self.sperren[h] = s
        self.stat["sperren"] += 1
        self._melde({"art": "sperre", "schwere": "warn", "grund": grund, "ip_kurz": s["ip_kurz"],
                     "ip_hash": h, "stufe": stufe, "hart": hart, "bis": s["bis"], "hart_bis": s["hart_bis"],
                     "anzahl": anzahl,
                     "pfad": _kurz_pfad(pfad), "wuerde_sperren": not scharf})

    def sperren_setzen(self, liste: Iterable[dict]) -> None:
        """Sperren aus der Datenbank übernehmen (überlebt Neustarts, Aufheben per Knopf).
        Erwartet {ip_hash, bis (epoch s), stufe, hart, grund, ip_kurz}. Ersetzt den Bestand — außer
        Sperren, die hier in den letzten 2 Minuten entstanden und noch nicht gespeichert sein können."""
        neu = {}
        jetzt = self.uhr()
        with self._lock:
            for h, s in self.sperren.items():
                if jetzt - float(s.get("seit") or 0) < 120 and s["bis"] > jetzt:
                    neu[h] = s
        for s in liste or ():
            try:
                if float(s["bis"]) > jetzt:
                    bis = float(s["bis"])
                    hart = bool(s.get("hart"))
                    # hart_bis: gespeichert oder aus dem Entstehungszeitpunkt; ohne beides konservativ jetzt+2 h.
                    hb = s.get("hart_bis") or (float(s["erstellt"]) + HART_DAUER if s.get("erstellt") else None)
                    hart_bis = min(bis, float(hb) if hb else jetzt + HART_DAUER) if hart else 0.0
                    neu[str(s["ip_hash"])] = {"stufe": int(s.get("stufe") or 1), "bis": bis, "hart": hart,
                                              "hart_bis": hart_bis, "grund": s.get("grund") or "",
                                              "ip_kurz": s.get("ip_kurz") or "?"}
            except (KeyError, TypeError, ValueError):
                continue
        with self._lock:
            self.sperren = neu

    def aufheben(self, h: str) -> None:
        with self._lock:
            self.sperren.pop(h, None)
            self._letzte_stufe.pop(h, None)

    # ── Beobachten ────────────────────────────────────────────────────────────
    def beobachte(self, ip: str, pfad: str, status: int, *, angemeldet: bool, methode: str = "GET",
                  war_gesperrt: bool = False, frei: bool = False) -> None:
        """Zählt nur NICHT angemeldete Anfragen. Ob eine Anfrage „angemeldet“ war, entscheidet ab v0.4.3
        die Mittelschicht NACH der Antwort (401 = nicht angemeldet, siehe `Wachhund.__call__`).
        Seiten/freie Pfade zählen nicht als Scan. `war_gesperrt`: die Anfrage kam trotz Sperre durch, weil
        sie eine Anmeldung trug — sammelt sie dabei 401 in Serie, wird die Adresse „hart“ gesperrt."""
        jetzt = self.uhr()
        with self._lock:
            try:
                self._beobachte(ip, pfad, status, angemeldet, methode, war_gesperrt, frei, jetzt)
            finally:
                self._ueberlauf_pruefen()

    def _beobachte(self, ip, pfad, status, angemeldet, methode, war_gesperrt, frei, jetzt) -> None:
        h = None
        ik = ip_schluessel(ip)          # v0.4.3: Zähler in derselben Einheit wie die Sperre (IPv6 je /64)
        self.stat["anfragen"] += 1
        if ist_honigtopf(pfad):
            self.stat["honigtopf"] += 1
            h = ip_hash(ip, self.salz)
            self._melde({"art": "honigtopf", "schwere": "info", "ip_kurz": ip_kurz(ip), "ip_hash": h,
                         "pfad": _kurz_pfad(pfad), "status": status, "methode": methode},
                        drossel=("hg", h))
            if not angemeldet:
                self._sperren(ip, "Honigtopf", stufe=3, pfad=pfad)
            return
        if war_gesperrt:
            # v0.4.3: ohne `self.bekannte is None` — sonst war „hart“ in der MA-App (Kontoliste) tot. Gezählt
            # wird jede Antwort ≥ 400, die die Anmeldung NICHT bestätigt hat (die Mittelschicht übergibt dann
            # angemeldet=False): eine erfundene Kopfzeile scannt auch während der Sperre nicht unbemerkt.
            if status >= 400 and not angemeldet and self._f.zaehle(("hart", ik), jetzt, HART_401[1]) >= HART_401[0]:
                self._f.leeren(("hart", ik))
                self._sperren(ip, "401-Serie während Sperre", hart=True, anzahl=HART_401[0], pfad=pfad)
            return
        if angemeldet:
            return
        if status == 404 and not frei:
            n = self._f.zaehle(("404", ik), jetzt, SCAN_404[1])
            if n >= SCAN_404[0]:
                self._f.leeren(("404", ik))
                self._sperren(ip, "Pfad-Scan (viele 404)", anzahl=n, pfad=pfad)
        if status in (401, 403) and not frei:
            n = self._f.zaehle(("auth", ik), jetzt, AUTH_FEHLER[1])
            if n >= AUTH_FEHLER[0]:
                self._f.leeren(("auth", ik))
                self._sperren(ip, "Viele abgewiesene Anmeldungen (401/403)", anzahl=n, pfad=pfad)
        if self._ist_login(pfad) and status in LOGIN_STATUS:
            n = self._f.zaehle(("login", ik), jetzt, LOGIN_FEHLER[1])
            if n >= LOGIN_FEHLER[0]:
                self._f.leeren(("login", ik))
                self._sperren(ip, "Anmelde-Code raten", anzahl=n, pfad=pfad)
            g = self._f.zaehle(("login_alle",), jetzt, LOGIN_VERTEILT[1])
            if g >= LOGIN_VERTEILT[0]:
                self._melde({"art": "verteilt", "schwere": "kritisch", "anzahl": g,
                             "pfad": _kurz_pfad(pfad),
                             "grund": f"{g} Anmelde-Fehlversuche in {LOGIN_VERTEILT[1] // 60} min "
                                      "über viele Adressen"}, drossel=("verteilt",), sekunden=3600)

    def konto(self, konto_id: str, pfad: str, status: int) -> None:
        """W3: nur erfolgreiche Abrufe gültiger Konten zählen (eine gefälschte Kennung bekommt 401)."""
        if not konto_id or status >= 300:
            return
        jetzt = self.uhr()
        with self._lock:
            try:
                self._konto(konto_id, pfad, jetzt)
            finally:
                self._ueberlauf_pruefen()

    def _konto(self, konto_id: str, pfad: str, jetzt: float) -> None:
        n = self._f.zaehle(("konto", konto_id), jetzt, KONTO_GESAMT[1])
        if n > self.stat["konto_spitze"]:
            self.stat["konto_spitze"] = n               # nur der Höchstwert, ohne Person
        if n >= KONTO_GESAMT[0]:
            self._melde({"art": "konto_menge", "schwere": "kritisch", "konto": konto_id, "anzahl": n,
                         "pfad": _kurz_pfad(pfad),
                         "grund": f"{n} Abrufe in {KONTO_GESAMT[1] // 60} min über ein Konto"},
                        drossel=("km", konto_id), sekunden=3600)
        if EXPORT_MUSTER.search(pfad or ""):
            m = self._f.zaehle(("export", konto_id), jetzt, KONTO_EXPORT[1])
            if m >= KONTO_EXPORT[0]:
                self._melde({"art": "konto_export", "schwere": "kritisch", "konto": konto_id,
                             "anzahl": m, "pfad": _kurz_pfad(pfad),
                             "grund": f"{m} Exporte/Downloads in {KONTO_EXPORT[1] // 60} min über ein Konto"},
                            drossel=("ke", konto_id), sekunden=3600)

    def statistik(self) -> dict:
        jetzt = self.uhr()
        with self._lock:
            kopie = dict(self.sperren)
        aktiv = [h for h, s in kopie.items() if s["bis"] > jetzt]
        return dict(self.stat, modus=self.modus, sperren_aktiv=len(aktiv))


# ── ASGI-Mittelschicht ────────────────────────────────────────────────────────
def _kopf(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or ():
        if k == name:
            try:
                return v.decode("latin-1").strip()
            except Exception:                               # noqa: BLE001
                return ""
    return ""


def _als_ip(wert: str):
    """„1.2.3.4“, „1.2.3.4:443“, „[2001:db8::1]:443“, „2001:db8::1“ → Adresse, sonst None."""
    v = (wert or "").strip().strip('"')[:64]
    if v.startswith("[") and "]" in v:
        v = v[1:v.index("]")]
    elif v.count(":") == 1:
        v = v.split(":", 1)[0]
    try:
        return ipaddress.ip_address(v)
    except ValueError:
        return None


def ist_cloudflare(ip) -> bool:
    a = ip if isinstance(ip, (ipaddress.IPv4Address, ipaddress.IPv6Address)) else _als_ip(str(ip or ""))
    return bool(a) and any(a in n for n in CLOUDFLARE_NETZE if n.version == a.version)


def _intern(a) -> bool:
    return any(a in n for n in _INTERNE_NETZE if n.version == a.version)


def _randadresse(scope):
    """Die äußerste Adresse, die unsere Infrastruktur selbst gesehen hat: von rechts in X-Forwarded-For
    der erste nicht-interne Eintrag (interne Sprünge = Render/Docker werden übersprungen). Ohne Kette oder
    bei kaputtem Eintrag: die Socket-Adresse."""
    kette: list = []
    for k, v in scope.get("headers") or ():
        if k == b"x-forwarded-for":
            try:
                kette.extend(v.decode("latin-1").split(","))
            except Exception:                               # noqa: BLE001
                pass
    for eintrag in reversed(kette[-20:]):
        a = _als_ip(eintrag)
        if a is None:
            break                                           # Unlesbares = Grenze des Vertrauens
        if not _intern(a):
            return a
    c = scope.get("client")
    roh = (c[0] if c else "") or ""
    return _als_ip(roh) or roh[:64] or "?"


def _absender(scope) -> tuple:
    """(Adresse, cf_kopf_verworfen). Cloudflare-Kopf nur, wenn die Randadresse ein Cloudflare-Netz ist."""
    rand = _randadresse(scope)
    if isinstance(rand, str):
        return rand, False
    kopf = [_kopf(scope, k) for k in (b"cf-connecting-ip", b"true-client-ip")]
    if ist_cloudflare(rand):
        for v in kopf:
            if v:
                a = _als_ip(v)
                if a is not None:
                    return str(a), False
                break                                       # kein gültiges Format → Randadresse
        return str(rand), False
    return str(rand), any(kopf)


def absender_ip(scope) -> str:
    return _absender(scope)[0]


def angemeldet_standard(scope) -> bool:
    """Trägt die Anfrage überhaupt eine Anmeldung? (Gültigkeit prüft die App selbst — antwortet sie 401,
    zählt die Anfrage ab v0.4.3 nachträglich als NICHT angemeldet.)"""
    a = _kopf(scope, b"authorization")
    return a.lower().startswith("bearer ") and len(a) > 20


def konto_aus_jwt(scope) -> Optional[str]:
    """`sub` aus dem Bearer-JWT, UNGEPRÜFT — nur zum Zählen; gezählt wird nur bei Erfolg (<300)."""
    a = _kopf(scope, b"authorization")
    if not a.lower().startswith("bearer "):
        return None
    teile = a[7:].strip().split(".")
    if len(teile) != 3:
        return None
    import base64
    try:
        roh = teile[1] + "=" * (-len(teile[1]) % 4)
        sub = json.loads(base64.urlsafe_b64decode(roh.encode()).decode()).get("sub")
        return str(sub)[:64] if sub else None
    except Exception:                                       # noqa: BLE001
        return None


class Wachhund:
    """ASGI-Mittelschicht. Einbau (FastAPI/Starlette):

        from zb_shared.wachhund import Wachhund
        app.add_middleware(Wachhund, app_name="kundenportal", salz=os.getenv("WACHHUND_SALZ", ""))

    Optional: modus (str|callable), melden (callable), login_pfade, ausnahmen (Pfad-Präfixe, die weder
    gezählt noch gesperrt werden, z. B. interne Cron-Aufrufe), frei (Präfixe, die gezählt, aber nie
    gesperrt werden — zusätzlich zu Seiten/statischen Dateien, z. B. /api/config), angemeldet (callable(scope)), konto (callable(scope)),
    waechter (eine vorhandene Waechter-Instanz, z. B. um sie in der App abzufragen).
    """

    def __init__(self, app, *, app_name: str = "app", salz: Union[str, bytes] = "",
                 modus: Union[str, Callable[[], str]] = "beobachten",
                 melden: Optional[Callable[[dict], None]] = None,
                 login_pfade: Iterable[str] = (), ausnahmen: Iterable[str] = (), frei: Iterable[str] = (),
                 angemeldet: Callable = angemeldet_standard, konto: Optional[Callable] = konto_aus_jwt,
                 waechter: Optional[Waechter] = None):
        self.app = app
        self.w = waechter or Waechter(app_name, salz or app_name, modus=modus, melden=melden,
                                      login_pfade=login_pfade)
        self.ausnahmen = tuple(ausnahmen)
        self.frei = tuple(frei)
        self.angemeldet = angemeldet
        self.konto = konto

    async def _antwort(self, send, status: int, text: str, extra: list) -> None:
        body = json.dumps({"detail": text}, ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                (b"content-length", str(len(body)).encode()),
                                (b"cache-control", b"no-store")] + extra})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        beantwortet = False
        try:
            pfad = scope.get("path") or "/"
            ip, verworfen = _absender(scope)
            if verworfen:
                self.w.stat["cf_kopf_verworfen"] += 1
            sub = konto_aus_jwt(scope) if self.w.bekannte is not None else None
            angem = bool(sub and sub in self.w.bekannte) if self.w.bekannte is not None \
                else bool(self.angemeldet(scope))
            methode = scope.get("method") or "GET"
            if pfad == PROBE_PFAD:
                beantwortet = True
                return await self._antwort(send, 404, "Nicht gefunden.",
                                           [(b"x-wachhund", f"an; modus={self.w.modus}".encode())])
            ausgenommen = any(pfad.startswith(p) for p in self.ausnahmen)
            # Sperre für die Adresse (auch wenn sie für angemeldete Anfragen nicht greift)
            ist_frei = bool(FREI_STANDARD.match(pfad)) or any(pfad.startswith(p) for p in self.frei)
            sperre = None if (ausgenommen or ist_frei) else self.w.gesperrt(ip, False)
            hart_greift = _hart_aktiv(sperre, self.w.uhr())     # v0.4.3: auch mit Kontoliste, höchstens 2 h
            if sperre is not None and (not angem or hart_greift):
                rest = max(1, int(sperre["bis"] - self.w.uhr()))
                self.w.stat["abgewiesen"] += 1
                beantwortet = True
                return await self._antwort(send, 429, "Zu viele Anfragen. Bitte später erneut versuchen.",
                                           [(b"retry-after", str(rest).encode())])
            if ist_honigtopf(pfad) and not ausgenommen:
                self.w.beobachte(ip, pfad, 404, angemeldet=angem, methode=methode)
                beantwortet = True
                return await self._antwort(send, 404, "Nicht gefunden.", [])
        except Exception:                                   # noqa: BLE001
            if beantwortet:                                 # Antwort lief schon an (z. B. Client weg)
                return
            self.w.stat["fehler"] += 1
            _log.exception("Wachhund: Vorprüfung fehlgeschlagen — Anfrage läuft ungeprüft weiter")
            return await self.app(scope, receive, send)

        status_box = {"s": 500}

        async def _senden(msg):
            if msg.get("type") == "http.response.start":
                status_box["s"] = int(msg.get("status") or 500)
            await send(msg)

        try:
            await self.app(scope, receive, _senden)
        finally:
            try:
                st = status_box["s"]
                # v0.4.3: Angemeldet ist nur, wen die App auch angenommen hat. 401 = Token ungültig/erfunden →
                # zählt als anonym (in Apps ohne Kontoliste der einzige Schutz gegen „Bearer xxxx…“).
                # 403 ebenso — außer das Konto steht in der Kontoliste (dann fehlt nur eine Rolle; eine
                # Mitarbeiterin ohne Recht soll keine Mobilfunk-Adresse sperren).
                verifiziert = self.w.bekannte is not None and angem
                # Nur eine Antwort < 400 bestätigt eine Anmeldung (die App hat sie angenommen). 4xx ohne
                # Bestätigung (404 Scan, 400/422 vor der Prüfung) → anonym. Einzige Ausnahme: 403 an ein
                # Konto aus der Kontoliste (fehlende Rolle — dafür musste die App das Token prüfen).
                angem_nachher = angem and (st < 400 or (st == 403 and verifiziert))
                # Unbekannte, aber von der App angenommene Kennung (neues Konto seit dem letzten Laden)
                # ab sofort als bekannt führen — auf freien/ausgenommenen Wegen nicht (dort prüft niemand).
                if self.w.bekannte is not None and not angem and st < 300 and not ist_frei and not ausgenommen:
                    neu_sub = konto_aus_jwt(scope)
                    if neu_sub and len(self.w.bekannte) < _MAX_EINTRAEGE:
                        self.w.bekannte = self.w.bekannte | {neu_sub}
                if not ausgenommen:
                    self.w.beobachte(ip, pfad, st, angemeldet=angem_nachher, methode=methode,
                                     war_gesperrt=sperre is not None, frei=ist_frei)
                # Konto-Zähler nur für echte Schnittstellen-Abrufe; mit Kontoliste nur für bekannte Konten
                # (ein gefälschter `sub` auf einem offenen Pfad darf keinen Alarm gegen eine Kollegin auslösen).
                if self.konto and st < 300 and not ist_frei and not ausgenommen \
                        and (self.w.bekannte is None or angem):
                    k = self.konto(scope)
                    if k:
                        self.w.konto(k, pfad, st)
            except Exception:                               # noqa: BLE001
                self.w.stat["fehler"] += 1
                _log.exception("Wachhund: Nachprüfung fehlgeschlagen")
