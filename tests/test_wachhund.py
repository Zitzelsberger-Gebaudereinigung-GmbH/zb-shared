# -*- coding: utf-8 -*-
"""Tests Wachhund (v0.4.2)."""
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


def _rufe(mw, pfad, ip="7.7.7.7", auth=None):
    hd = [(b"cf-connecting-ip", ip.encode())]
    if auth:
        hd.append((b"authorization", auth.encode()))
    out = []

    async def send(m):
        out.append(m)

    async def receive():
        return {"type": "http.request"}

    asyncio.run(mw({"type": "http", "path": pfad, "method": "GET", "headers": hd, "client": ("9.9.9.9", 1)},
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
    sc = {"headers": [(b"cf-connecting-ip", b"nicht-ip")], "client": ("9.9.9.9", 1)}
    assert wh.absender_ip(sc) == "9.9.9.9"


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
