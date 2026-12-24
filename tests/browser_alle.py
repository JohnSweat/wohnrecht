"""Führt alle drei Browsertests gleichzeitig aus und fasst das Ergebnis zusammen.

Aufruf: python tests/browser_alle.py dist/ogh-wohnrecht.html [--ausgabe ordner] [--bericht datei.txt] [--zweiter-versuch]

--zweiter-versuch wiederholt gescheiterte Tests einmal, damit ein einzelner Aussetzer die Datenaktualisierung nicht
aufhält. Bei Änderungen am Code (Ablauf „Tests“) bleibt das weg, dort soll jeder Aussetzer auffallen.
"""
import argparse
import concurrent.futures
import pathlib
import subprocess
import sys
import tempfile

HIER = pathlib.Path(__file__).resolve().parent
ZEITGRENZE = 300   # Sekunden je Test


def starte(name: str, argumente: list[str]) -> tuple[int, str]:
    try:
        r = subprocess.run([sys.executable, str(HIER / name), *argumente], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=ZEITGRENZE)
        return r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired as err:
        bisher = err.stdout or b""
        bisher = bisher.decode("utf-8", "replace") if isinstance(bisher, bytes) else bisher
        return 1, bisher + f"\nAbgebrochen: nach {ZEITGRENZE} Sekunden nicht fertig"


def gescheitert(text: str) -> list[str]:
    """Die nicht bestandenen Prüfungen; ist der Test vorher abgebrochen, die letzte Zeile der Ausgabe."""
    zeilen = [z.strip() for z in text.splitlines() if z.strip()]
    fehl = [z[5:] for z in zeilen if z.startswith("FEHL ")]
    if not any("Prüfungen bestanden" in z for z in zeilen):
        fehl.append("Test abgebrochen: " + (zeilen[-1] if zeilen else "keine Ausgabe"))
    return fehl


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("seite")
    ap.add_argument("--ausgabe", type=pathlib.Path, default=pathlib.Path(tempfile.gettempdir()) / "ogh-browsertests")
    ap.add_argument("--bericht", type=pathlib.Path)
    ap.add_argument("--zweiter-versuch", action="store_true")
    a = ap.parse_args(argv)
    tests = {
        "browser_test.py": [a.seite, str(a.ausgabe / "browser")],
        "wien_browser_test.py": [str(a.ausgabe / "wien")],
        "ergaenzungen_browser_test.py": [a.seite, str(a.ausgabe / "ergaenzungen")],
    }
    offen, texte = list(tests), {}
    for versuch in range(2 if a.zweiter_versuch else 1):
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            for name, (code, text) in zip(offen, pool.map(lambda n: starte(n, tests[n]), offen)):
                print(f"===== {name}, Versuch {versuch + 1}: {'bestanden' if code == 0 else 'GESCHEITERT'}\n{text}", flush=True)
                texte[name] = None if code == 0 else text
        offen = [n for n in offen if texte[n] is not None]
        if not offen:
            break
    zeilen = [f"{n}: {p}" for n in offen for p in gescheitert(texte[n])]
    if zeilen:
        print("Nicht bestanden:\n" + "\n".join(zeilen))
        if a.bericht:
            a.bericht.write_text("\n".join(zeilen) + "\n", encoding="utf-8")
    else:
        print("Alle Browsertests bestanden")
    return 1 if offen else 0


if __name__ == "__main__":
    sys.exit(main())
