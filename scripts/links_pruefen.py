"""Prüft die fest eingetragenen Links der Seite und meldet tote Links.

Geprüft werden die von Hand gepflegten Links (data/dokumente.json, data/richtwerte.json), die festen Links der Vorlage
und je Gesetz ein Paragrafenlink ins RIS. Nicht geprüft werden die vielen Links aus den Abrufen (Entscheidungen,
Förderzusagen): Sie kommen bei jedem Lauf frisch aus der Quelle.

Gemeldet wird ein Link erst nach zwei Fehlschlägen in Folge (Fehlalarme durch kurze Ausfälle), und jeder tote Link nur
einmal, bis er wieder geht. Gelöscht oder geändert wird nichts.

Aufruf: python scripts/links_pruefen.py [--stand links_stand.json] [--bericht links.md] [--schon-gemeldet offen.txt]
        python scripts/links_pruefen.py --probe URL [URL …]     (nur anzeigen, was die Prüfung zu einem Link sagt)
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import html
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASIS = pathlib.Path(__file__).resolve().parent.parent
UA = "Mozilla/5.0 (compatible; Linkpruefung/1.0)"
MELDEN_AB = 2          # Fehlschläge in Folge
VERSUCHE = 3           # je Link und Lauf
WARTEN = (10, 30)      # Sekunden zwischen den Versuchen
TIMEOUT = 45
MAX_BYTES = 400_000

RE_URL = re.compile(r"""https://[^\s"'<>`\\]+""")
RE_DATENSATZ = re.compile(r"^https://www\.data\.gv\.at/datasets/([^/?#]+)")
RE_DMS_PDF = re.compile(r'href="/share/proxy/alfresco-noauth/api/internal/shared/node/[^"]+?/content/')


# ---------------------------------------------------------------------------
# Links sammeln
# ---------------------------------------------------------------------------

def sammle(basis: pathlib.Path) -> dict[str, dict]:
    """URL -> {"wo": Fundstelle, "art": "PDF" oder ""}; jede URL nur einmal."""
    aus: dict[str, dict] = {}

    def dazu(url, wo, art=""):
        if isinstance(url, str) and url.startswith("https://"):
            e = aus.setdefault(url, {"wo": wo, "art": art})
            if art and not e["art"]:
                e["art"] = art

    dok = json.loads((basis / "data" / "dokumente.json").read_text(encoding="utf-8"))
    for d in dok.get("dokumente") or []:
        dazu(d.get("datensatz"), f"Datensatz zu „{d.get('titel')}“ (data/dokumente.json)")
        dazu(d.get("datei"), f"„{d.get('titel')}“ (data/dokumente.json)", "PDF" if d.get("art") == "PDF" else "")

    def quellen(x):
        if isinstance(x, dict):
            if x.get("link"):
                dazu(x["link"], f"Quelle zum Stand {x.get('ab', '?')} (data/richtwerte.json)")
            for v in x.values():
                quellen(v)
        elif isinstance(x, list):
            for v in x:
                quellen(v)
    quellen(json.loads((basis / "data" / "richtwerte.json").read_text(encoding="utf-8")))

    vorlage = (basis / "vorlage" / "seite.html").read_text(encoding="utf-8")
    for m in RE_URL.finditer(vorlage):
        url = html.unescape(m.group(0))
        if url.endswith("="):   # Anfang eines Links, den die Seite erst zusammensetzt
            continue
        dazu(url, "fester Link der Seite (vorlage/seite.html)")
    gesetze = re.search(r"var GESETZ_NR = (\{[^}]*\});", vorlage)
    for gesetz, nr in (json.loads(gesetze.group(1)) if gesetze else {}).items():
        dazu(f"https://www.ris.bka.gv.at/NormDokument.wxe?Abfrage=Bundesnormen&Gesetzesnummer={nr}&Paragraf=1",
             f"Paragrafenlinks zum {gesetz} (vorlage/seite.html)")
    return aus


# ---------------------------------------------------------------------------
# Prüfen
# ---------------------------------------------------------------------------

def hole(url: str) -> tuple[int, str, bytes]:
    """(HTTP-Status, Adresse nach Weiterleitungen, Anfang des Inhalts)"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Accept-Language": "de"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.geturl(), r.read(MAX_BYTES)
    except urllib.error.HTTPError as err:
        with err:
            return err.code, err.geturl() or url, b""


def beurteile(url: str, art: str, status: int, inhalt: bytes) -> str | None:
    """Grund, warum der Link als Fehlschlag zählt, sonst None."""
    if status in (404, 410):
        return f"Seite gibt es nicht mehr (HTTP {status})"
    if status >= 400:
        return f"Server antwortet mit einem Fehler (HTTP {status})"
    pdf = inhalt.lstrip()[:5] == b"%PDF-"
    text = inhalt.decode("utf-8", "replace")
    if url.startswith("https://dms.wien.gv.at/share/"):
        return None if pdf or RE_DMS_PDF.search(text) else "Freigabe enthält kein PDF mehr"
    if (art == "PDF" or urllib.parse.urlsplit(url).path.lower().endswith(".pdf")) and not pdf:
        return "Statt des PDF kommt etwas anderes"
    if not inhalt.strip():
        return "Seite ist leer"
    return None


def pruefadresse(url: str) -> str:
    """Datensatzseiten von data.gv.at baut erst der Browser auf; ob es den Datensatz gibt, sagt die Schnittstelle."""
    m = RE_DATENSATZ.match(url)
    return f"https://www.data.gv.at/api/hub/search/datasets/{m.group(1)}" if m else url


def pruefe(url: str, art: str = "", warten=WARTEN) -> str | None:
    grund = None
    for i in range(VERSUCHE):
        if i:
            time.sleep(warten[min(i - 1, len(warten) - 1)])
        try:
            status, _, inhalt = hole(pruefadresse(url))
            grund = beurteile(url, art, status, inhalt)
            if grund is None or status in (404, 410):
                return grund
        except (OSError, ValueError) as err:   # URLError, Zeitüberschreitung, TLS, abgebrochene Verbindung
            grund = f"nicht erreichbar ({getattr(err, 'reason', None) or err})"
    return grund


# ---------------------------------------------------------------------------
# Stand und Bericht
# ---------------------------------------------------------------------------

def neuer_stand(alt: dict, ergebnis: dict[str, str | None], heute: str) -> dict:
    """Fehlschläge in Folge je Link. Geht gar kein Link, liegt es an der eigenen Verbindung: Dann zählt der Lauf nicht."""
    if ergebnis and all(ergebnis.values()):
        return alt
    neu = {}
    for url, grund in ergebnis.items():
        if grund:
            war = alt.get(url) or {}
            neu[url] = {"folge": war.get("folge", 0) + 1, "seit": war.get("seit", heute), "grund": grund,
                        "gemeldet": bool(war.get("gemeldet"))}
    return neu


def zu_melden(stand: dict, offen: str) -> list[str]:
    """Links ab zwei Fehlschlägen in Folge, die weder gemeldet noch in einem offenen Issue genannt sind."""
    return [u for u, s in stand.items() if s["folge"] >= MELDEN_AB and not s["gemeldet"] and u not in offen]


def bericht(urls: list[str], stand: dict, links: dict) -> str:
    zeilen = ["Diese Links auf der Seite haben bei mindestens zwei Prüfungen in Folge nicht funktioniert. "
              "Geändert wurde nichts, der Link steht weiter auf der Seite.", ""]
    for u in urls:
        s = stand[u]
        # Adresse als Code, damit hier kein toter Link zum Anklicken steht
        zeilen += [f"- {links[u]['wo']}", f"  - Adresse: `{u}`", f"  - Grund: {s['grund']}",
                   f"  - fehlt seit der Prüfung vom {datetime.date.fromisoformat(s['seit']):%d.%m.%Y}"]
    return "\n".join(zeilen) + "\n"


def lade_stand(pfad: pathlib.Path) -> dict:
    try:
        d = json.loads(pfad.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--basis", type=pathlib.Path, default=BASIS)
    ap.add_argument("--stand", type=pathlib.Path)
    ap.add_argument("--bericht", type=pathlib.Path)
    ap.add_argument("--schon-gemeldet", type=pathlib.Path)
    ap.add_argument("--probe", nargs="+")
    a = ap.parse_args(argv)
    links = {u: {"wo": "Probe", "art": ""} for u in a.probe} if a.probe else sammle(a.basis)
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        ergebnis = dict(zip(links, pool.map(lambda u: pruefe(u, links[u]["art"]), links)))
    for u, grund in ergebnis.items():
        print(("FEHLT " if grund else "OK    ") + u + (f"  [{grund}]" if grund else ""))
    print(f"{sum(1 for g in ergebnis.values() if not g)} von {len(ergebnis)} Links in Ordnung")
    if a.probe or not a.stand:
        return 0
    if ergebnis and all(ergebnis.values()):
        print("Kein einziger Link erreichbar: Das liegt eher an der Verbindung, dieser Lauf zählt nicht.")
    stand = neuer_stand(lade_stand(a.stand), ergebnis, datetime.date.today().isoformat())
    offen = a.schon_gemeldet.read_text(encoding="utf-8") if a.schon_gemeldet and a.schon_gemeldet.exists() else ""
    neu = [u for u in zu_melden(stand, offen) if u in links]
    if neu and a.bericht:
        a.bericht.write_text(bericht(neu, stand, links), encoding="utf-8")
        for u in neu:
            stand[u]["gemeldet"] = True
    a.stand.parent.mkdir(parents=True, exist_ok=True)
    a.stand.write_text(json.dumps(stand, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
