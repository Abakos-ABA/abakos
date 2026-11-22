"""Offline-Test: technische Fehlmeldungen des Weltlage-Tageslaufs gehen nicht an Marlon (intern=True), Rueckfragen
(Storyline-Wahl) laufen unveraendert ueber den Filter mit Knoepfen. Kein Netz, kein Telegram.

    .venv\Scripts\python.exe -m unittest tests.test_weltlage_fehler_intern -v
"""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import weltlage_entscheid as ent  # noqa: E402
import weltlage_tageslauf as tl  # noqa: E402


class FehlerIntern(unittest.TestCase):
    def test_intern_sendet_nichts_und_loggt(self):
        zeilen = []
        with mock.patch.object(ent, "mitteilen") as m:
            tl._melden("Weltlage 10:00", "NICHT veröffentlicht. Schritt «upload»: x", zeilen.append, intern=True)
        m.assert_not_called()
        self.assertTrue(zeilen and zeilen[0].startswith("INTERN (nicht an Marlon)"))

    def test_normale_meldung_geht_weiter(self):
        with mock.patch.object(ent, "mitteilen") as m:
            tl._melden("Weltlage 10:00", "Gestoppt", lambda s: None, art="antwort")
        m.assert_called_once()
        self.assertEqual(m.call_args.kwargs.get("art"), "antwort")

    def test_abbruch_setzt_status_fehler_und_meldet_intern(self):
        src = (ROOT / "tools" / "weltlage_tageslauf.py").read_text(encoding="utf-8")
        i = src.index("log(f\"ABBRUCH in Schritt")
        block = src[i:i + 700]
        self.assertIn('status="fehler"', block)
        self.assertIn("intern=True", block)

    def test_storyline_frage_mit_knoepfen_ueber_filter(self):
        gesendet = []
        with mock.patch.object(ent, "telegram_erlaubt", return_value=True) as f, \
                mock.patch.object(ent, "_tg", side_effect=lambda m, d, *a, **k: gesendet.append((m, d)) or {"message_id": 1}), \
                mock.patch.object(ent, "beta", return_value={"ok": True}), \
                mock.patch.object(ent, "speichern"), mock.patch.object(ent, "laden", return_value=None):
            ent.fragen("2026-11-22_10:00", "thema", "Welche Storyline?", {"A": "A", "B": "B"},
                       datetime.now().astimezone() + timedelta(minutes=10), log=lambda s: None)
        self.assertEqual(f.call_args.args[1], "entscheidung")
        self.assertEqual(gesendet[0][0], "sendMessage")
        self.assertIn("reply_markup", gesendet[0][1])


if __name__ == "__main__":
    unittest.main()
