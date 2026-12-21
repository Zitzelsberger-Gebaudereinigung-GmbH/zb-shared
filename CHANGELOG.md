# Changelog zb-shared

## 0.4.3 — 2026-12-21
Wachhund gehärtet nach Plenum-Code-Review (4 Fremd-KIs, gegengeprüft, `plenum-runs/2026-12-21-review-wachhund`):
- **Absender-Adresse:** `CF-Connecting-IP`/`True-Client-IP` gilt nur noch, wenn die Randadresse (rechtester
  nicht-interner Eintrag in `X-Forwarded-For`, sonst Socket) in `CLOUDFLARE_NETZE` (IPv4+IPv6, fest im Code) liegt;
  sonst zählt die Randadresse selbst. Verworfene Köpfe → `stat["cf_kopf_verworfen"]`. Unabhängig von
  `uvicorn --forwarded-allow-ips '*'` (das den linkesten, fälschbaren Eintrag nimmt).
- **Angemeldet erst nach der Antwort:** 401 → zählt als nicht angemeldet (auch ohne Kontoliste, schließt
  „Bearer xxxx…“); 403 ebenso, außer das Konto steht in der Kontoliste (fehlende Rolle).
- **Hart-Sperre** greift auch mit Kontoliste (`hart_greift = bool(sperre and sperre.get("hart"))`, Zähler ohne
  `bekannte is None`).
- **Exportmuster** nur noch `(^|/)exports?(/|$)|\.(csv|xlsx|zip)$` (keine PDF-/„alle“-/„bulk“-Treffer mehr).
- **Zählerüberlauf:** nie mehr alles leeren; zuerst Abgelaufenes wegfegen, dann neue Schlüssel ignorieren
  (`stat["ueberlauf_ignoriert"]`) und EINMAL ein Ereignis `art="ueberlauf"` melden. Globale Zähler behalten Platz.
- **Honigtopf:** doppelte Schrägstriche (`//.env`) werden vor der Prüfung zusammengefasst.
- Interne Fehler zählen in `stat["fehler"]` (Fail-open bleibt).
- Nach Codex-Gegenprüfung 3: **Pfade strikt bereinigt** (`_kurz_pfad`: Abfrage/Fragment weg, jeder Abschnitt mit
  Ziffer, „@“, Großbuchstaben, „%“ oder > 24 Zeichen → „…“, höchstens 8 Abschnitte) — gilt für DB, Log und Anzeige.
- **Anmeldung erst bestätigt bei Antwort < 400** (403 nur mit Konto aus der Kontoliste); während einer Sperre zählt
  jede unbestätigte 4xx-Antwort zur Hart-Serie (Scan mit erfundener Kopfzeile).
- **Hart wirkt höchstens 2 h** (`hart_bis`, auch aus `erstellt` beim DB-Abgleich), nicht die volle Restlaufzeit.
- Neue, von der App angenommene Kennung wird sofort „bekannt“ (Lücke bis zum nächsten Laden der Kontoliste).
- IPv6: Zähler in derselben /64-Einheit wie die Sperre. Probe markiert „beantwortet“ vor dem Senden.

## 0.4.2 — 2026-12-20
- Wachhund gehärtet nach Kritiker-Review: `Waechter.bekannte_setzen()` (nur echte Kontokennungen gelten als angemeldet — erfundener Bearer umgeht nichts mehr), Zähler nur für NICHT angemeldete Anfragen (403/401 an Mitarbeitende sperren keine Adresse), freie Pfade zählen nicht als Scan, Modus „beobachten“ wendet auch geladene Sperren nicht an, Steuerzeichen aus Pfaden, IPv6 je /64, ungültige Adress-Kopfzeile → Socket, „hart“ verkürzt keine Sperre, frische Sperren überleben den DB-Abgleich, Konto-Zähler nur für bekannte Konten und nicht auf freien/ausgenommenen Pfaden, keine doppelte Antwort, Statistik threadsicher.

## v0.4.1 — 2026-12-20 — Wachhund: Seiten/statische Dateien nie sperren (Carrier-NAT), Parameter `frei`

## v0.4.0 — 2026-12-20 — Wachhund: Schutz vor Angriffen von außen

Neu **`zb_shared.wachhund`** (rein additiv, keine neuen Abhängigkeiten): ASGI-Mittelschicht +
Regel-Maschine `Waechter` für alle Apps (Konzept „Security-Agent Wachhund“, KMS log-3335).

- Honigtopf-Pfade (`/.env`, `/.git/`, `*.php` …) → 24 h Sperre; Pfad-Scan (40×404/5 min),
  401/403-Serie (30/5 min), Anmelde-Code raten (10/10 min) → 15 min, 2 h, 24 h.
- Nur NICHT angemeldete Anfragen werden gesperrt; „hart“ (alle Anfragen, 2 h) erst bei 401-Serie
  während einer Sperre. Verteilte Anmelde-Angriffe und Konto-Massenabrufe/-Exporte → Ereignis
  „kritisch“, keine Sperre.
- Modus `beobachten` (Standard) / `scharf`; keine volle IP in Ereignissen (`ip_kurz` + HMAC-`ip_hash`).
- `/.wachhund-probe` → 404 + `X-Wachhund: an; modus=…` für den Monats-Selbsttest.
- Tests: `tests/test_wachhund.py` (12).

## v0.3.1 — 2026-11-22 — Gemini-Weiche in der Transkription (gemini-2.5-flash abgekündigt)

`gemini-2.5-flash` ist auf Vertex seit 20.10.2026 abgekündigt. `vertex_transkript` versucht jetzt
zuerst **`gemini-3.8-flash` am Multi-Regions-Endpunkt `eu`** (aiplatform.eu.rep.googleapis.com),
dann wie bisher das alte Modell in `VERTEX_GEMINI_LOCATIONS` (EU). Gleiche Logik/ENV wie MA-App 972:

- `KI_GEMINI_NEU` (Default `gemini-3.8-flash`, leer = Weiche aus, je Eintrag `modell|region`),
  `KI_GEMINI_REGION` (Default `eu`), `KI_GEMINI_DENKSTUFE` (LOW), `KI_GEMINI_DENK_RESERVE` (4096).
- EU-Linie: Ziel-Region nur `eu` oder EU-Einzelregion; `_endpoint` wirft bei Nicht-EU
  (`SpracheingabeNichtVerfuegbar`), `global` gibt es nicht mehr.
- 3.x-Parameter: ohne temperature/topP/topK, thinkingBudget → thinkingLevel, Ausgabegrenze + Reserve;
  Denk-Teile (`thought`) fließen nicht in den Text.
- Rückfall: HTTP-Fehler, leere Antwort oder MAX_TOKENS beim neuen Modell → altes Modell.
  403/404 sperren das Ziel 30 min, 429 (nach Wiederholung) 5 min, je Prozess.
- Tests: `tests/test_gemini_weiche.py` (9).

## v0.3.0 — 2026-11-22 — Modellweiche mit Ersatzliste (Sonnet 4.5 Abschaltung 30.11.2026)

Google schaltet `claude-sonnet-4-5@20250929` auf Vertex AI am **30.11.2026** ab. Die Weiche der
MA-App (Builds 967–969, `ki_modelle.py` + `ki_buch._Messages`) liegt jetzt zentral in zb_shared.

- **Neu `zb_shared.ki_modelle`** (Port, gleiche Logik und ENV-Namen wie in der MA-App):
  `KI_WEICHE_AUS`, `KI_SONNET_NEU` (Default `claude-sonnet-5-5,claude-sonnet-5,claude-sonnet-4-6`,
  je Eintrag optional `modell|region`), `KI_SONNET_REGION` (Default `eu`), `KI_HAIKU_NEU`
  (Default leer = aus), `KI_HAIKU_REGION`.
  EU-Linie fail-closed: nur `eu`, `europe-west1/3/4`; `global`/`us`/Tippfehler → Ziel wird
  übersprungen, im Zweifel läuft das alte Modell.
  Parameter je Ziel: Sonnet 5.5 ohne `temperature/top_p/top_k`, Denken `between_tools`
  (`disabled` wäre 400), erzwungenes `tool_choice` → `auto` + Satz im `system`; Sonnet 5 ohne
  Sampling, Denken `disabled`, erzwungenes Werkzeug erlaubt; Sonnet 4.6 unverändert.
  Rückfall bei 400/403/404/429, `stop_reason == "refusal"` und fehlendem erzwungenem Werkzeug;
  5xx/Timeout: kein Wechsel. Sperre: 404/403 30 min, 429 5 min (je Prozess).
- **`ki_client.get_anthropic_async()/_sync()`** liefern im Vertex-Fall einen dünnen Mantel
  (`mit_weiche()`): nur `messages.create` fährt die Kette; `messages.stream`, `count_tokens`,
  `beta`, … werden **ohne Weiche** durchgereicht. `with_options()`/`copy()` liefern wieder einen
  Mantel. Ersatz-Client für Region `eu` = gleiche Klasse, Projekt, Zeitlimits, Credentials,
  Endpunkt ausdrücklich `https://aiplatform.eu.rep.googleapis.com/v1`.
  Direktweg (`ANTHROPIC_BACKEND=direct`) unverändert, ohne Mantel.
- **Erkennungsmerkmal `_zb_weiche = True`**, roher SDK-Client in `_zb_roh`. **Achtung MA-App:**
  `ki_buch` weicht selbst. Vor dem Wechsel der MA-App auf v0.3.0 muss `ki_buch.erfasse_client`
  den Mantel erkennen und `_zb_roh` umhüllen – sonst sieht ki_buch keinen Vertex-Client
  (Weiche dort aus) und bucht Tokens des neuen Modells auf das alte Modell.
- **`ki_client.weiche_stand()`** für `/health`: Version + aktuelle Weichen-Einstellung + Sperren.
- Kein Kostenbuch/Not-Aus in zb_shared (bleibt MA-App); hier nur Logging
  (`zb_shared.ki_client`: Warnung bei jedem Rückfall, Info bei Umleitung).
