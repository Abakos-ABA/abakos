"""Themenwahl der eigenen Weltlage-Shorts: dieselbe Meldungsgruppe darf nicht zweimal hintereinander gebaut werden
(Befund 25.11.2026: zwei Huawei-Shorts aus derselben englischen Schlagzeilen-Gruppe in der Warteschlange)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import weltlage_short_eigen as se  # noqa: E402
import weltlage_shorts_takt as takt  # noqa: E402
import weltlage_themen as th  # noqa: E402

GRUPPE = {"articles": [{"title": "US jury convicts Huawei of violating sanctions, stealing trade secrets"},
                       {"title": "New York jury convicts Huawei of stealing trade secrets"}]}
ANDERE = {"articles": [{"title": "Senegal reinstated as Africa Cup champions after CAS ruling against Morocco"}]}


class ThemaWahlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for p in (mock.patch.object(se, "VERLAUF", self.tmp / "v.json"),
                  mock.patch.object(th, "vergangene_folgen", lambda *a, **k: []),
                  mock.patch.object(takt, "warteschlange", lambda *a, **k: self.queue)):
            p.start()
            self.addCleanup(p.stop)
        self.queue = []

    def test_gruppe_in_warteschlange_wird_uebersprungen(self):
        ordner = self.tmp / "s1"
        ordner.mkdir()
        (ordner / "skript.json").write_text(json.dumps({"material": GRUPPE}), encoding="utf-8")
        self.queue = [{"key": "short-eigen-s1", "ordner": str(ordner),
                       "meta": {"title": "Huawei in den USA schuldig gesprochen"}}]
        self.assertIs(se.thema_waehlen([GRUPPE, ANDERE]), ANDERE)

    def test_gruppe_im_verlauf_per_kopf_wird_uebersprungen(self):
        se._schreiben({"shorts": [{"titel": "Huawei in den USA schuldig", "kopf": se._kopf(GRUPPE)}]})
        self.assertIs(se.thema_waehlen([GRUPPE, ANDERE]), ANDERE)

    def test_frische_gruppe_wird_gewaehlt(self):
        self.assertIs(se.thema_waehlen([GRUPPE]), GRUPPE)


class LockTest(unittest.TestCase):
    """Vorfall 27.11.2026: das Zeitlimit eines alten Laufs loeschte das Lock des neueren, es liefen zwei parallel."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        p = mock.patch.object(se, "LOCK", self.tmp / "l.lock")
        p.start()
        self.addCleanup(p.stop)

    def test_fremdes_lock_bleibt_beim_freigeben(self):
        se.LOCK.write_text("999999", encoding="utf-8")
        se._lock_freigeben()
        self.assertTrue(se.LOCK.exists())

    def test_eigenes_lock_wird_freigegeben(self):
        self.assertTrue(se._lock_nehmen())
        se._lock_freigeben()
        self.assertFalse(se.LOCK.exists())

    def test_zweiter_lauf_bekommt_kein_lock(self):
        with mock.patch.object(se, "_pid_lebt", lambda pid: True):
            se.LOCK.write_text("999999", encoding="utf-8")
            self.assertFalse(se._lock_nehmen())
            self.assertEqual(se.auffuellen()["grund"], "anderer Auffuell-Lauf aktiv")

    def test_takt_ein_short_pro_lauf(self):
        self.assertEqual((se.ZIEL_WARTESCHLANGE, se.MAX_PRO_LAUF), (1, 1))


if __name__ == "__main__":
    unittest.main()
