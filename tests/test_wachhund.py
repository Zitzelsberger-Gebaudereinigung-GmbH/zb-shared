# -*- coding: utf-8 -*-
"""Tests Wachhund (v0.4.2 + v0.4.3)."""
import asyncio
import base64
import json

from zb_shared import wachhund as wh


class Uhr:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def _w(modus="scharf", **kw):
    gemeldet = []
    uhr = Uhr()
    w = wh.Waechter("test", "salz", modus=modus, melden=gemeldet.append, uhr=uhr,
                    login_pfade=("/api/auth/",), **kw)
    return w, gemeldet, uhr


def test_honigtopf_muster():
    for p in ("/.env", "/.git/config", "/wp-login.php", "/index.php", "/phpmyadmin/", "/backup.sql",
              "/actuator/health", "/cgi-bin/x"):
        assert wh.ist_honigtopf(p), p
    for p in ("/", "/api/auth/otp", "/static/app.js", "/.well-known/assetlinks.json", "/version",
              "/api/mitarbeiter", "/static/manifest.json", "/api/export/pdf"):
        assert not wh.ist_honigtopf(p), p


def test_ip_kuerzen_und_hash():
    assert wh.ip_kurz("203.0.113.77") == "203.0.113.x"
    assert wh.ip_kurz("2001:db8:abcd:12::1") == "2001:0db8:abcd::x"
    assert wh.ip_kurz("kaputt") == "?"
    assert wh.ip_hash("1.2.3.4", b"a") != wh.ip_hash("1.2.3.4", b"b")
    assert len(wh.ip_hash("1.2.3.4", b"a")) == 16


def test_honigtopf_sperrt_anonym_24h_aber_nicht_angemeldet():
    w, g, uhr = _w()
    w.beobachte("1.1.1.1", "/.env", 404, angemeldet=False)
    s = w.gesperrt("1.1.1.1", angemeldet=False)
    assert s and s["stufe"] == 3 and s["bis"] - uhr.t == 24 * 3600
    assert w.gesperrt("1.1.1.1", angemeldet=True) is None       # Carrier-NAT: Mitarbeitende nie
    arten = [e["art"] for e in g]
    assert "honigtopf" in arten and "sperre" in arten
    assert all("1.1.1.1" not in json.dumps(e) for e in g)       # volle IP nie im Ereignis


def test_beobachten_sperrt_nicht_und_meldet_einmal():
    w, g, _ = _w(modus="beobachten")
    for _ in range(5):
        w.beobachte("2.2.2.2", "/wp-login.php", 404, angemeldet=False)
    assert w.gesperrt("2.2.2.2", angemeldet=False) is None
    sperren = [e for e in g if e["art"] == "sperre"]
    assert len(sperren) == 1 and sperren[0]["wuerde_sperren"] is True


def test_scan_404_stufen_steigen():
    w, g, uhr = _w()
    for _ in range(wh.SCAN_404[0]):
        w.beobachte("3.3.3.3", "/x", 404, angemeldet=False)
    s = w.gesperrt("3.3.3.3", False)
    assert s["stufe"] == 1 and s["bis"] - uhr.t == 15 * 60
    uhr.t += 16 * 60
    assert w.gesperrt("3.3.3.3", False) is None
    for _ in range(wh.SCAN_404[0]):
        w.beobachte("3.3.3.3", "/y", 404, angemeldet=False)
    assert w.gesperrt("3.3.3.3", False)["stufe"] == 2


def test_angemeldete_404_zaehlen_nicht_als_scan():
    w, _, _ = _w()
    for _ in range(100):
        w.beobachte("4.4.4.4", "/x", 404, angemeldet=True)
    assert w.gesperrt("4.4.4.4", False) is None


def test_login_raten_und_verteilt():
    w, g, _ = _w()
    for i in range(wh.LOGIN_FEHLER[0]):
        w.beobachte("5.5.5.5", "/api/auth/verify", 400, angemeldet=False)
    assert w.gesperrt("5.5.5.5", False)
    for i in range(wh.LOGIN_VERTEILT[0]):
        w.beobachte(f"10.0.{i // 200}.{i % 200}", "/api/auth/verify", 401, angemeldet=False)
    krit = [e for e in g if e["art"] == "verteilt"]
    assert len(krit) == 1 and krit[0]["schwere"] == "kritisch"


def test_konto_schutz_nur_erfolg_und_gedrosselt():
    w, g, _ = _w()
    for _ in range(wh.KONTO_EXPORT[0] + 5):
        w.konto("u1", "/api/personal/export", 200)
    for _ in range(100):
        w.konto("u2", "/api/personal/export", 401)            # gefälschtes Konto zählt nicht
    k = [e for e in g if e["art"] == "konto_export"]
    assert len(k) == 1 and k[0]["konto"] == "u1"
    assert w.stat["konto_spitze"] >= wh.KONTO_EXPORT[0]


def test_sperren_setzen_und_aufheben():
    w, _, uhr = _w()
    h = wh.ip_hash("6.6.6.6", w.salz)
    w.sperren_setzen([{"ip_hash": h, "bis": uhr.t + 60, "stufe": 2}, {"ip_hash": "alt", "bis": uhr.t - 1}])
    assert w.gesperrt("6.6.6.6", False)["stufe"] == 2
    assert "alt" not in w.sperren
    w.aufheben(h)
    assert w.gesperrt("6.6.6.6", False) is None


# ── ASGI ─────────────────────────────────────────────────────────────────────
def _jwt(sub):
    p = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).decode().rstrip("=")
    return f"Bearer aaa.{p}.bbb"


async def _app(scope, receive, send):
    st = 200 if scope["path"] == "/ok" else (401 if scope["path"] == "/geheim" else 404)
    await send({"type": "http.response.start", "status": st, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


CF_RAND = "172.70.1.1"                                          # liegt in 172.64.0.0/13 (Cloudflare)


def _rufe(mw, pfad, ip="7.7.7.7", auth=None, status=None):
    """Wie auf Render hinter Cloudflare: Render-Lastverteiler (10.x) → Kette „Client, Cloudflare-Rand“."""
    hd = [(b"cf-connecting-ip", ip.encode()), (b"x-forwarded-for", f"{ip}, {CF_RAND}".encode())]
    if auth:
        hd.append((b"authorization", auth.encode()))
    out = []

    async def send(m):
        out.append(m)

    async def receive():
        return {"type": "http.request"}

    asyncio.run(mw({"type": "http", "path": pfad, "method": "GET", "headers": hd, "client": ("10.0.0.5", 1)},
                   receive, send))
    start = out[0]
    return start["status"], dict(start.get("headers") or [])


def test_asgi_probe_honigtopf_sperre_und_angemeldet_durch():
    g = []
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf", melden=g.append)
    st, hd = _rufe(mw, wh.PROBE_PFAD)
    assert st == 404 and hd[b"x-wachhund"].startswith(b"an; modus=scharf")
    assert _rufe(mw, "/.env")[0] == 404
    assert _rufe(mw, "/ok")[0] == 429                          # anonym gesperrt
    assert _rufe(mw, "/ok", auth=_jwt("u1"))[0] == 200         # angemeldet läuft weiter
    assert _rufe(mw, "/ok", ip="8.8.8.8")[0] == 200            # andere Adresse unberührt


def test_asgi_hart_bei_401_serie_waehrend_sperre():
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf")
    _rufe(mw, "/.env")
    for _ in range(wh.HART_401[0]):
        _rufe(mw, "/geheim", auth="Bearer gefaelscht.gefaelscht.gefaelscht")
    assert _rufe(mw, "/ok", auth=_jwt("u1"))[0] == 429


def test_asgi_ausnahmen_und_fehler_schlucken():
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf", ausnahmen=("/api/internal/",))
    _rufe(mw, "/.env")
    assert _rufe(mw, "/api/internal/cron")[0] == 404           # nie gesperrt (App antwortet selbst)

    def kaputt(scope):
        raise RuntimeError("x")

    mw2 = wh.Wachhund(_app, app_name="t", salz="s", angemeldet=kaputt)
    assert _rufe(mw2, "/ok")[0] == 200                          # interner Fehler stört nie


def test_asgi_seiten_und_freie_pfade_nie_gesperrt():
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf", frei=("/api/config",))
    _rufe(mw, "/.env")
    assert _rufe(mw, "/api/x")[0] == 429
    for p in ("/", "/app.html", "/static/app.js", "/sw.js", "/api/config"):
        assert _rufe(mw, p)[0] != 429, p


# ── v0.4.2: Befunde Kritiker-Review 20.12.2026 ──────────────────────────────
def test_mit_kontoliste_umgeht_ein_erfundener_token_nichts():
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf")
    mw.w.bekannte_setzen(["echt-1"])
    falsch = "Bearer xxxxxxxxxxxxxxxxxxxxxxxxxxxx"
    assert _rufe(mw, "/.env", auth=falsch)[0] == 404           # Honigtopf zählt trotz Kopfzeile
    assert _rufe(mw, "/api/x", auth=falsch)[0] == 429           # Sperre greift
    assert _rufe(mw, "/api/x", auth=_jwt("fremd"))[0] == 429    # unbekannte Kennung ebenso
    assert _rufe(mw, "/ok", auth=_jwt("echt-1"))[0] == 200      # Mitarbeitende kommen durch


def test_leere_kontoliste_wird_ignoriert():
    w, _, _ = _w()
    w.bekannte_setzen([])
    assert w.bekannte is None


def test_antworten_an_mitarbeitende_sperren_keine_adresse():
    w, g, _ = _w()
    for _ in range(wh.AUTH_FEHLER[0] + 5):
        w.beobachte("5.5.5.5", "/api/chef", 403, angemeldet=True)
    for _ in range(wh.SCAN_404[0] + 5):
        w.beobachte("5.5.5.5", "/static/alt.js", 404, angemeldet=False, frei=True)
    assert not [e for e in g if e["art"] == "sperre"]


def test_beobachten_wendet_auch_geladene_sperren_nicht_an():
    w, _, uhr = _w(modus="beobachten")
    w.sperren_setzen([{"ip_hash": wh.ip_hash("6.6.6.6", w.salz), "bis": uhr.t + 600}])
    assert w.gesperrt("6.6.6.6", False) is None


def test_nullzeichen_und_steuerzeichen_aus_dem_pfad():
    assert "\x00" not in wh._kurz_pfad("/.env\x00.bak\n")


def test_ipv6_zaehlt_je_64er_netz_und_kaputte_kopfzeile():
    assert wh.ip_hash("2001:db8:1:2::1", b"s") == wh.ip_hash("2001:db8:1:2:ffff::9", b"s")
    assert wh.ip_hash("2001:db8:1:2::1", b"s") != wh.ip_hash("2001:db8:1:3::1", b"s")
    sc = {"headers": [(b"cf-connecting-ip", b"nicht-ip")], "client": ("104.16.0.9", 1)}
    assert wh.absender_ip(sc) == "104.16.0.9"                    # Cloudflare-Rand, aber Kopf kaputt


def test_hart_verkuerzt_keine_lange_sperre():
    w, _, uhr = _w()
    w._sperren("4.4.4.4", "Honigtopf", stufe=3)
    bis = w.sperren[wh.ip_hash("4.4.4.4", w.salz)]["bis"]
    w._sperren("4.4.4.4", "401-Serie", hart=True)
    assert w.sperren[wh.ip_hash("4.4.4.4", w.salz)]["bis"] >= bis


def test_frische_sperre_ueberlebt_den_abgleich():
    w, _, _ = _w()
    w._sperren("3.3.3.3", "Honigtopf", stufe=3)
    w.sperren_setzen([])                                         # DB kennt sie noch nicht
    assert w.gesperrt("3.3.3.3", False) is not None


def test_konto_alarm_nur_fuer_bekannte_und_nicht_auf_freien_pfaden():
    g = []
    mw = wh.Wachhund(_app, app_name="t", salz="s", melden=g.append, frei=("/ok",))
    mw.w.bekannte_setzen(["echt-1"])
    for _ in range(wh.KONTO_GESAMT[0] + 1):
        _rufe(mw, "/ok", auth=_jwt("echt-1"))                    # freier Pfad → kein Zählen
    assert not [e for e in g if e["art"] == "konto_menge"]


# ── v0.4.3: Plenum-Review 21.12.2026 ────────────────────────────────────────
# Nr. 1 — CF-Connecting-IP nur von Cloudflare
def _sc(client, xff=None, cf=None):
    hd = []
    if xff is not None:
        hd.append((b"x-forwarded-for", xff.encode()))
    if cf is not None:
        hd.append((b"cf-connecting-ip", cf.encode()))
    return {"headers": hd, "client": (client, 1)}


def test_cf_kopf_gilt_nur_vom_cloudflare_rand():
    # über Cloudflare (Render hängt die Cloudflare-Randadresse an)
    assert wh.absender_ip(_sc("10.0.0.5", "81.2.3.4, 172.70.1.1", cf="81.2.3.4")) == "81.2.3.4"
    assert wh.absender_ip(_sc("10.0.0.5", "2a06:98c1::5", cf="2001:db8::7")) == "2001:db8::7"   # IPv6-Rand
    # direkt auf *.onrender.com: Angreifer fälscht CF-Kopf UND linke Kettenglieder → seine echte Adresse
    ang = _sc("10.0.0.5", "81.2.3.4, 172.70.1.1, 66.66.66.66", cf="81.2.3.4")
    assert wh.absender_ip(ang) == "66.66.66.66"
    assert wh._absender(ang)[1] is True                         # wird als verworfen gezählt
    # ohne Kette: Socket-Adresse entscheidet
    assert wh.absender_ip(_sc("66.66.66.66", cf="81.2.3.4")) == "66.66.66.66"
    assert wh.absender_ip(_sc("162.158.4.4", cf="81.2.3.4")) == "81.2.3.4"
    # interne Sprünge rechts werden übersprungen, Ports/Klammern verstanden
    assert wh.absender_ip(_sc("10.0.0.5", "81.2.3.4:5555, [2400:cb00::1]:443, 10.1.2.3", cf="81.2.3.4")) == "81.2.3.4"
    # uvicorn --forwarded-allow-ips '*' setzt client auf den LINKESTEN Eintrag — darf nicht zählen
    assert wh.absender_ip(_sc("1.1.1.1", "1.1.1.1, 66.66.66.66")) == "66.66.66.66"
    # unlesbares Kettenglied = Vertrauensgrenze → Socket
    assert wh.absender_ip(_sc("10.0.0.5", "81.2.3.4, unbekannt")) == "10.0.0.5"


def test_cloudflare_netze_v4_und_v6():
    assert wh.ist_cloudflare("104.16.0.1") and wh.ist_cloudflare("2606:4700::1")
    assert not wh.ist_cloudflare("8.8.8.8") and not wh.ist_cloudflare("2001:db8::1")
    assert not wh.ist_cloudflare("kaputt")
    assert {n.version for n in wh.CLOUDFLARE_NETZE} == {4, 6}


def test_asgi_gefaelschter_cf_kopf_sperrt_keinen_kunden():
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf")
    out = []

    async def send(m):
        out.append(m)

    async def receive():
        return {"type": "http.request"}

    direkt = {"type": "http", "path": "/.env", "method": "GET", "client": ("10.0.0.5", 1),
              "headers": [(b"cf-connecting-ip", b"81.2.3.4"), (b"x-forwarded-for", b"81.2.3.4, 66.66.66.66")]}
    asyncio.run(mw(direkt, receive, send))
    assert _rufe(mw, "/api/x", ip="81.2.3.4")[0] == 404          # der Kunde über Cloudflare: nicht gesperrt
    assert _rufe(mw, "/api/x", ip="66.66.66.66")[0] == 429       # die echte Angreifer-Adresse schon
    assert mw.w.stat["cf_kopf_verworfen"] == 1


# Nr. 2 — angemeldet nur, wen die App annimmt
def test_asgi_erfundener_bearer_ohne_kontoliste_zaehlt_ueber_401():
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf")
    falsch = "Bearer xxxxxxxxxxxxxxxxxxxxxxxxxxxx"
    for _ in range(wh.AUTH_FEHLER[0]):
        _rufe(mw, "/geheim", auth=falsch)                         # App antwortet 401
    assert _rufe(mw, "/api/x")[0] == 429


def test_asgi_403_mit_kontoliste_bleibt_angemeldet_ohne_wird_anonym():
    async def app403(scope, receive, send):
        await send({"type": "http.response.start", "status": 403, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})
    mit = wh.Wachhund(app403, app_name="t", salz="s", modus="scharf")
    mit.w.bekannte_setzen(["echt-1"])
    for _ in range(wh.AUTH_FEHLER[0] + 5):
        _rufe(mit, "/api/chef", auth=_jwt("echt-1"))             # Mitarbeiterin ohne Rolle
    assert not mit.w.sperren
    ohne = wh.Wachhund(app403, app_name="t", salz="s", modus="scharf")
    for _ in range(wh.AUTH_FEHLER[0]):
        _rufe(ohne, "/api/chef", auth="Bearer xxxxxxxxxxxxxxxxxxxxxxxxxxxx")
    assert ohne.w.sperren


def test_asgi_nur_bestaetigte_anmeldung_zaehlt_nicht():
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf")
    for _ in range(wh.SCAN_404[0] + 5):
        _rufe(mw, "/ok", auth=_jwt("u1"))                         # 200: von der App angenommen
    assert not mw.w.sperren
    for _ in range(wh.SCAN_404[0]):
        _rufe(mw, "/fehlt", auth=_jwt("u1"))                      # 404 bestätigt nichts → Scan zählt
    assert mw.w.sperren                                         # (Codex-Befund 4: Kopfzeile ≠ Identität)


# Nr. 3 — Hart-Sperre greift auch mit Kontoliste
def test_asgi_hart_auch_mit_kontoliste():
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf")
    mw.w.bekannte_setzen(["echt-1"])
    _rufe(mw, "/.env")
    assert _rufe(mw, "/ok", auth=_jwt("echt-1"))[0] == 200        # noch nicht hart: Mitarbeitende durch
    for _ in range(wh.HART_401[0]):
        _rufe(mw, "/geheim", auth=_jwt("echt-1"))                 # bekannte sub, aber Signatur falsch → 401
    assert _rufe(mw, "/ok", auth=_jwt("echt-1"))[0] == 429


# Nr. 5 — Überlauf: Bestand bleibt, neue Schlüssel werden ignoriert, einmal gemeldet
def test_ueberlauf_leert_nicht_alles_und_meldet_einmal(monkeypatch):
    monkeypatch.setattr(wh, "_MAX_EINTRAEGE", 50)
    w, g, uhr = _w()
    for _ in range(wh.SCAN_404[0] - 1):
        w.beobachte("3.3.3.3", "/x", 404, angemeldet=False)        # laufender Zähler kurz vor der Grenze
    for i in range(200):
        w.beobachte(f"20.0.{i // 250}.{i % 250}", "/x", 404, angemeldet=False)
    w.beobachte("3.3.3.3", "/x", 404, angemeldet=False)
    assert w.gesperrt("3.3.3.3", False)                         # Zähler wurde NICHT zurückgesetzt
    ueb = [e for e in g if e["art"] == "ueberlauf"]
    assert len(ueb) == 1 and w.stat["ueberlauf_ignoriert"] > 0
    assert len(w._f.d) <= 50
    w.beobachte("20.9.9.9", "/x", 404, angemeldet=False)
    assert len([e for e in g if e["art"] == "ueberlauf"]) == 1   # nur einmal


def test_ueberlauf_fegt_abgelaufene_schluessel(monkeypatch):
    monkeypatch.setattr(wh, "_MAX_EINTRAEGE", 20)
    w, g, uhr = _w()
    for i in range(20):
        w.beobachte(f"20.0.0.{i}", "/x", 404, angemeldet=False)
    uhr.t += wh._LAENGSTES_FENSTER + 1
    w.beobachte("3.3.3.3", "/x", 404, angemeldet=False)
    assert ("404", "3.3.3.3") in w._f.d                         # nach dem Fegen wieder Platz
    assert not [e for e in g if e["art"] == "ueberlauf"]


def test_ueberlauf_globaler_zaehler_bekommt_immer_platz(monkeypatch):
    monkeypatch.setattr(wh, "_MAX_EINTRAEGE", 5)
    w, g, _ = _w()
    for i in range(10):
        w.beobachte(f"20.0.0.{i}", "/x", 404, angemeldet=False)
    w.beobachte("20.0.1.1", "/api/auth/verify", 401, angemeldet=False)
    assert ("login_alle",) in w._f.d


# Nr. 6 — Exportmuster
def test_exportmuster_eng():
    for p in ("/api/personal/export", "/api/export", "/api/x/exports/12", "/api/liste.csv", "/a/b.XLSX",
              "/api/paket.zip"):
        assert wh.EXPORT_MUSTER.search(p), p
    for p in ("/api/punkte/7/entfallen", "/api/bericht/pdf", "/api/x.pdf", "/api/alle", "/api/download/1",
              "/api/bulk", "/api/exporter", "/api/reexport"):
        assert not wh.EXPORT_MUSTER.search(p), p


# Nr. 9 — doppelte Schrägstriche
def test_doppelte_schraegstriche_treffen_den_honigtopf():
    for p in ("//.env", "///.git/config", "/wp-admin//x", "//phpmyadmin/"):
        assert wh.ist_honigtopf(p), p
    w, _, _ = _w()
    w.beobachte("1.2.3.4", "//.env", 404, angemeldet=False)
    assert w.gesperrt("1.2.3.4", False)["stufe"] == 3
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf")
    assert _rufe(mw, "//.env")[0] == 404
    assert _rufe(mw, "/api/x")[0] == 429


def test_fehler_werden_gezaehlt():
    def kaputt(scope):
        raise RuntimeError("x")
    mw = wh.Wachhund(_app, app_name="t", salz="s", angemeldet=kaputt)
    assert _rufe(mw, "/ok")[0] == 200
    assert mw.w.stat["fehler"] == 1


# ── v0.4.3: Codex-Gegenprüfung 3 (21.12.2026) ──────────────────────────────
def test_pfade_werden_strikt_bereinigt():
    k = wh._kurz_pfad
    assert k("/.env") == "/.env" and k("/wp-login.php") == "/wp-login.php"
    assert k("/api/personal/1234/akte?x=1#t=abc") == "/api/personal/…/akte"
    assert k("/link/max.muster@firma.de") == "/link/…"
    assert k("/r/AbCdEfGh") == "/r/…"                            # Groß/klein gemischt = Code
    assert k("/api/x/550e8400-e29b-41d4-a716-446655440000") == "/api/x/…"
    assert k("/api/x/Hans%20Meier") == "/api/x/…"
    assert k("//a//b") == "/a/b"
    assert k("/" + "/".join(["a"] * 20)).count("/") <= 10
    assert k("/sehr-langer-abschnitt-ueber-vierundzwanzig") == "/…"


def test_ereignisse_tragen_nur_bereinigte_pfade():
    w, g, _ = _w()
    w.beobachte("1.2.3.4", "/.git/Hans.Meier@x.de/42", 404, angemeldet=False)
    assert g and all("Hans" not in json.dumps(e) and "42" not in (e.get("pfad") or "") for e in g)


def test_hart_wirkt_hoechstens_zwei_stunden():
    w, _, uhr = _w()
    w._sperren("4.4.4.4", "Honigtopf", stufe=3)                 # 24 h
    w._sperren("4.4.4.4", "Serie", hart=True)
    assert w.gesperrt("4.4.4.4", angemeldet=True)               # hart: auch Angemeldete
    uhr.t += wh.HART_DAUER + 1
    assert w.gesperrt("4.4.4.4", angemeldet=True) is None       # nach 2 h nur noch für Anonyme
    assert w.gesperrt("4.4.4.4", angemeldet=False)


def test_hart_aus_der_datenbank_ohne_hart_bis():
    w, _, uhr = _w()
    h = wh.ip_hash("6.6.6.6", w.salz)
    w.sperren_setzen([{"ip_hash": h, "bis": uhr.t + 86400, "hart": True, "erstellt": uhr.t - 3 * 3600}])
    assert w.gesperrt("6.6.6.6", angemeldet=True) is None       # erstellt vor 3 h → hart vorbei
    w.sperren_setzen([{"ip_hash": h, "bis": uhr.t + 86400, "hart": True}])
    assert w.gesperrt("6.6.6.6", angemeldet=True)               # ohne Angabe: konservativ 2 h ab jetzt


def test_waehrend_sperre_zaehlt_jeder_unbestaetigte_fehler_zur_hart_serie():
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf")
    _rufe(mw, "/.env")
    for _ in range(wh.HART_401[0]):
        _rufe(mw, "/fehlt", auth="Bearer xxxxxxxxxxxxxxxxxxxxxxxxxxxx")   # 404-Scan mit erfundener Kopfzeile
    assert _rufe(mw, "/ok", auth=_jwt("u1"))[0] == 429


def test_neues_konto_wird_nach_erfolg_bekannt():
    mw = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf")
    mw.w.bekannte_setzen(["alt"])
    _rufe(mw, "/ok", auth=_jwt("neu"))                           # App nimmt das Token an (200)
    assert "neu" in mw.w.bekannte
    mw2 = wh.Wachhund(_app, app_name="t", salz="s", modus="scharf", frei=("/ok",))
    mw2.w.bekannte_setzen(["alt"])
    _rufe(mw2, "/ok", auth=_jwt("neu"))                          # freier Weg prüft nichts → nicht lernen
    assert "neu" not in mw2.w.bekannte


def test_ipv6_zaehler_je_64er_netz():
    w, _, _ = _w()
    for i in range(wh.SCAN_404[0]):
        w.beobachte(f"2001:db8:1:2::{i + 1:x}", "/x", 404, angemeldet=False)   # jede Anfrage neue Adresse
    assert w.gesperrt("2001:db8:1:2::ffff", False)


def test_probe_sendefehler_ruft_die_app_nicht_nochmal():
    gerufen = []

    async def app(scope, receive, send):
        gerufen.append(1)

    mw = wh.Wachhund(app, app_name="t", salz="s")

    async def send(m):
        raise RuntimeError("Client weg")

    async def receive():
        return {"type": "http.request"}
    asyncio.run(mw({"type": "http", "path": wh.PROBE_PFAD, "method": "GET", "headers": [],
                    "client": ("10.0.0.5", 1)}, receive, send))
    assert not gerufen
