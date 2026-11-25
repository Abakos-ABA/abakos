"""Weltlage Kompakt - Neugier-Luecken-Schlagzeile und -Titel per Groq (Marlons Praezisierung 21.10.2026).

Die 2-zeilige Schlagzeile unter dem roten Balken (und der Titel) nennt Land/Akteur/Ereignis, laesst aber die
entscheidende Information offen: «RUSSLAND STOPPT GAS - DAS STECKT DAHINTER!», «USA ZIEHEN TRUPPEN AB - WAS JETZT
PASSIERT!». Nicht zu vage (Thema muss sofort klar sein), nicht irrefuehrend (das Skript muss die Luecke einloesen).

Ablauf: Groq erzeugt mit festen Regeln bis zu 3 Kandidaten; jeder durchlaeuft den Pruefschritt
  1. Thema   - mindestens ein Thema-Wort (Land/Akteur/Ereignis, kein Fuellwort) steht im Skript,
  2. Luecke  - Neugier-Marker vorhanden (Deckel: «DAS STECKT DAHINTER», «WAS JETZT PASSIERT», «?» ...),
  3. Laenge  - Schlagzeile 4-8 Woerter, Grossbuchstaben, Titel <= 70 Zeichen,
  4. Wahrheit - zweiter Groq-Aufruf als Pruefer: loest das Skript die Luecke ein, ist jede Aussage belegt?
Faellt alles durch: None (Aufrufer behaelt die bisherigen Felder). Nie ein unbelegter Kandidat.

    python -m video.weltlage_schlagzeile <folgenordner>      (Probelauf, schreibt nichts)
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JARVIS_TOOLS = Path(r"C:\Users\Marlon\projekte\jarvis\tools")
MODELL = os.environ.get("NEWS_WELTLAGE_SCHLAGZEILE_MODELL", "openai/gpt-oss-120b")
URL = "https://api.groq.com/openai/v1/chat/completions"

LUECKE_RE = re.compile(
    r"\?|DAHINTER|WAS JETZT|WAS DANN|WAS (PASSIERT|STECKT|BEDEUTET|WIRKLICH)|WARUM|WIESO|WER |DIESER|DIESE[RSN]? "
    r"(SATZ|PLAN|SCHRITT|DEAL|ZAHL|DETAIL)|ÄNDERT|AENDERT|GEHEIM|PLÖTZLICH|PLOETZLICH|NIEMAND|KEINER|"
    r"(DAS|DIE|DER) (WIRKLICHE|WAHRE|ECHTE)|SO (REAGIERT|GEHT)|HIERAUF|DARAUF", re.I)
FUELL = set("DAS DIE DER DEN DEM DES EIN EINE UND ODER MIT FÜR FUER VON AUS NACH WAS WIE WER WARUM WIESO JETZT "
            "DANN DIESER DIESE DIESES DIESEN ALLES NICHT NUR AUCH NOCH SICH STECKT DAHINTER PASSIERT ÄNDERT "
            "AENDERT PLÖTZLICH PLOETZLICH GEHEIM BEDEUTET WIRKLICH".split())

REGELN = """Du schreibst Schlagzeilen für ein deutsches Nachrichten-Video mit Neugier-Lücke (Curiosity Gap).
Regeln (alle zwingend):
- Schlagzeile: 4 bis 8 Wörter, GROSSBUCHSTABEN, endet mit «!» oder «?».
- Sie nennt konkret Land/Akteur/Ereignis aus dem Skript, damit das Thema sofort klar ist.
- Sie lässt die entscheidende Info offen und weckt Neugier (z.B. «– DAS STECKT DAHINTER!», «– WAS JETZT PASSIERT!»,
  «DIESER SATZ ÄNDERT ALLES!»).
- Nie zu vage: «DAS ÄNDERT ALLES!» ohne Thema ist verboten.
- Nie irreführend: Nenne nur, was das Skript wirklich belegt und im Video auflöst. Keine erfundenen Zahlen,
  Namen oder Ereignisse, keine Übertreibung über das Skript hinaus.
- Titel: gleiches Prinzip, höchstens 70 Zeichen, beginnt mit dem wichtigsten Namen/Land/Konflikt der Folge plus «News»
  (Personen) oder «aktuell» (Länder/Konflikte), dann Doppelpunkt, z.B. «Trump News: Droht jetzt der Zoll-Eklat?»,
  normale Gross-/Kleinschreibung (höchstens ein GROSSGESCHRIEBENES Wort), endet mit «?» oder «!», kein Emoji.
- Schweizer Schreibweise (ss statt ß).
Antworte NUR mit JSON: {"kandidaten":[{"zeile1":"...","zeile2":"...","titel":"..."}, ... 3 Stück]}.
zeile1+zeile2 ergeben zusammen die Schlagzeile (zeile1 = Thema, zeile2 = Lücke)."""


def _key() -> str | None:
    if os.environ.get("GROQ_API_KEY"):
        return os.environ["GROQ_API_KEY"]
    try:   # Jarvis-KI-Backup-Ablage (DPAPI), Anbieter «groq»
        sys.path.insert(0, str(JARVIS_TOOLS.parent / "ki-backup"))
        import ki_keys   # noqa: PLC0415
        eintraege = ki_keys.load().get("groq") or []
        return eintraege[0]["key"] if eintraege else None
    except Exception:   # noqa: BLE001
        return None


def _groq(system: str, user: str, key: str, json_modus: bool = True, temperatur: float = 0.7) -> str:
    import httpx
    body = {"model": MODELL, "temperature": temperatur,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    if json_modus:
        body["response_format"] = {"type": "json_object"}
    for warte in (5, 15, 40, 0):   # Groq-Free-Tier: 429 mit Wartezeit wiederholen
        r = httpx.post(URL, json=body, headers={"Authorization": f"Bearer {key}"}, timeout=60)
        if r.status_code != 429 or not warte:
            break
        time.sleep(max(warte, min(60, float(r.headers.get("retry-after") or 0))))
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def _woerter(t: str) -> list[str]:
    return [w for w in re.split(r"[^\wÄÖÜäöüß-]+", t.upper()) if w]


def thema_ok(schlagzeile: str, skript: str) -> str | None:
    """Mindestens ein Thema-Wort (kein Fuellwort, >=4 Zeichen) steht im Skript. Gibt Fehlergrund oder None."""
    s = skript.upper().replace("SS", "SS")
    treffer = [w for w in _woerter(schlagzeile) if len(w) >= 4 and w not in FUELL and w[:5] in s]
    return None if treffer else "kein Thema-Wort (Land/Akteur/Ereignis) aus dem Skript in der Schlagzeile"


def luecke_ok(schlagzeile: str) -> str | None:
    return None if LUECKE_RE.search(schlagzeile) else "keine Neugier-Lücke erkennbar"


def form_ok(z1: str, z2: str, titel: str) -> str | None:
    sz = f"{z1} {z2}".strip()
    n = len(sz.split())
    if not 4 <= n <= 8:
        return f"Schlagzeile hat {n} Wörter (4 bis 8)"
    if sz != sz.upper():
        return "Schlagzeile nicht in Grossbuchstaben"
    if not sz.rstrip().endswith(("!", "?")):
        return "Schlagzeile endet nicht mit ! oder ?"
    if "ß" in sz + titel:
        return "ß statt ss"
    if not titel or len(titel) > 70 or not titel.rstrip().endswith(("!", "?")):
        return "Titel fehlt, >70 Zeichen oder ohne ! / ?"
    if len(re.findall(r"\b[A-ZÄÖÜ]{4,}\b", titel)) > 1:
        return "Titel hat mehr als ein GROSSGESCHRIEBENES Wort"
    if not re.match(r"^\S+(\s\S+){0,2}\s(News|aktuell)\s*:", titel):
        return "Titel nicht im Schema «Akteur News/aktuell: ...»"
    return None


def wahr_ok(z1: str, z2: str, titel: str, skript: str, key: str) -> str | None:
    """Zweiter Aufruf als Pruefer: belegt das Skript jede Aussage und loest es die Luecke ein?"""
    antwort = _groq(
        "Du bist ein strenger Faktenprüfer für Video-Schlagzeilen. Prüfe, ob (a) jede Tatsachenbehauptung in "
        "Schlagzeile und Titel durch das Skript belegt ist und (b) das Skript die angeteaserte Lücke tatsächlich "
        "beantwortet (kein Clickbait ohne Auflösung). Antworte NUR mit JSON: "
        '{"belegt":true|false,"loest_ein":true|false,"grund":"kurz"}.',
        f"SCHLAGZEILE: {z1} {z2}\nTITEL: {titel}\n\nSKRIPT:\n{skript[:9000]}", key, temperatur=0.0)
    try:
        j = json.loads(antwort)
    except ValueError:
        return "Prüfer-Antwort nicht lesbar"
    if j.get("belegt") is True and j.get("loest_ein") is True:
        return None
    return f"Prüfer: {j.get('grund') or 'nicht belegt / Lücke nicht eingelöst'}"


def skript_text(ordner: Path) -> tuple[str, dict]:
    """Sprechtext + Kopfdaten (titel/these/hook) der Folge aus texte.json / texte.entwurf.json / skript.json."""
    ordner = Path(ordner)
    t = None
    for name in ("texte.json", "texte.entwurf.json"):
        if (ordner / name).exists():
            t = json.loads((ordner / name).read_text(encoding="utf-8"))
            break
    if t is None and (ordner / "skript.json").exists():
        t = json.loads((ordner / "skript.json").read_text(encoding="utf-8")).get("skript") or {}
    t = t or {}
    teile = [str(t.get("hook") or ""), str(t.get("zentrale_these") or "")]
    for a in t.get("abschnitte") or []:
        teile.append(str(a.get("text") or "") if isinstance(a, dict) else str(a))
    return "\n".join(x for x in teile if x), t


def erzeugen(skript: str, kopf: dict | None = None, log=print, versuche: int = 3) -> dict | None:
    """-> {zeile1, zeile2, titel, versuche, pruefung} oder None (kein Key, Groq down, nichts bestand die Pruefung)."""
    key = _key()
    if not key or not skript.strip():
        log("Schlagzeile: kein Groq-Key oder kein Skript - bisherige Felder bleiben")
        return None
    kopf = kopf or {}
    ctx = (f"Bisheriger Titel: {kopf.get('titel', '')}\nThese: {kopf.get('zentrale_these', '')}\n\nSKRIPT:\n"
           f"{skript[:9000]}")
    hinweis = ""
    for v in range(1, versuche + 1):
        try:
            roh = json.loads(_groq(REGELN, ctx + hinweis, key))
        except Exception as e:   # noqa: BLE001
            log(f"Schlagzeile: Groq-Fehler {type(e).__name__}: {e}")
            return None
        fehler_liste = []
        for k in roh.get("kandidaten") or []:
            z1 = str(k.get("zeile1") or "").strip().upper()
            z2 = str(k.get("zeile2") or "").strip().upper()
            titel = str(k.get("titel") or "").strip().replace("‑", "-").replace("‐", "-")
            z1, z2 = z1.replace("‑", "-"), z2.replace("‑", "-")
            sz = f"{z1} {z2}"
            f = form_ok(z1, z2, titel) or thema_ok(sz, skript) or luecke_ok(sz)
            if not f:
                try:
                    f = wahr_ok(z1, z2, titel, skript, key)
                except Exception as e:   # noqa: BLE001
                    f = f"Prüfer-Fehler {type(e).__name__}"
            if not f:
                log(f"Schlagzeile OK (Versuch {v}): {sz} | {titel}")
                return {"zeile1": z1, "zeile2": z2, "titel": titel, "versuche": v,
                        "pruefung": "form+thema+luecke+wahrheit"}
            fehler_liste.append(f"«{sz}»: {f}")
            log(f"Schlagzeile verworfen: «{sz}» - {f}")
        hinweis = "\n\nDie letzten Kandidaten fielen durch:\n" + "\n".join(fehler_liste[:6]) + "\nMach es besser."
    return None


def fuer_folge(ordner: Path, log=print) -> dict | None:
    skript, t = skript_text(Path(ordner))
    return erzeugen(skript, t, log)


def gemerkt(ordner: Path, log=print) -> dict | None:
    """Einmal je Folge erzeugen und in <ordner>/thumbnails/schlagzeile.json merken (Thumbnail und Titel nutzen
    dasselbe). Kein Ergebnis = Aufrufer behaelt die bisherigen Felder; ein Fehlschlag wird nicht gemerkt."""
    datei = Path(ordner) / "thumbnails" / "schlagzeile.json"
    if datei.exists():
        try:
            return json.loads(datei.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    try:
        res = fuer_folge(ordner, log)
    except Exception as e:   # noqa: BLE001 - Schlagzeile ist Veredelung, nie Pflichtschritt
        log(f"Schlagzeile: Fehler {type(e).__name__}: {e}")
        return None
    if res:
        datei.parent.mkdir(parents=True, exist_ok=True)
        datei.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


if __name__ == "__main__":
    print(json.dumps(fuer_folge(Path(sys.argv[1])), ensure_ascii=False, indent=1))
