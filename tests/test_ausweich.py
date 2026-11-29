"""Ausweichbetrieb (storage.fallback_internal): fehlt die externe Platte, intern aufnehmen + Mail."""

import os
import time
import unittest

import _util  # noqa: F401
from rekorder import service as service_mod
from rekorder import storage as storage_mod
from rekorder.secrets import FileBackend, SecretStore
from rekorder.service import Service


class AusweichTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _util.make_tempdir("ausweich-")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.mails = []
        self.alt_delay = service_mod.FALLBACK_MAIL_DELAY
        service_mod.FALLBACK_MAIL_DELAY = 0
        store = SecretStore(FileBackend(os.path.join(self.home, "secrets.json")), None)
        self.svc = Service(self.home, secret_store=store, ismount=lambda p: False,
                           mailer=lambda betreff, zeilen: self.mails.append(betreff) or True)
        store.redactor = self.svc.redactor

        def fn(cfg):
            cfg["storage"]["path"] = "/Volumes/GibtsNicht-Test/KameraRekorder"
            cfg["storage"]["fallback_internal"] = True
        self.svc.config.update(fn)
        self.svc.start(run_workers=False)

    def tearDown(self):
        self.svc.stop()
        service_mod.FALLBACK_MAIL_DELAY = self.alt_delay
        _util.remove_tempdir(self.tmp)

    def warte_mails(self, n):
        ende = time.time() + 5
        while len(self.mails) < n and time.time() < ende:
            time.sleep(0.05)

    def test_ausweichen_mail_und_rueckkehr(self):
        st = self.svc.check_storage_now()
        self.assertTrue(st.available)
        self.assertTrue(st.fallback)
        self.assertEqual(os.path.normpath(st.path), os.path.normpath(self.svc.fallback_path))
        self.assertIn("nicht angeschlossen", st.primary_problem)
        self.svc.check_storage_now()
        self.warte_mails(1)
        self.assertEqual(len(self.mails), 1)
        self.assertIn("nicht erreichbar", self.mails[0])
        self.svc.check_storage_now()
        time.sleep(0.2)
        self.assertEqual(len(self.mails), 1, "keine doppelte Mail")
        self.assertTrue(self.svc.status()["storage"]["fallback"])
        # gewählter Speicherort wieder da (hier: interner Testordner mit Markierung)
        neu = os.path.join(self.tmp, "platte", "KameraRekorder")
        storage_mod.prepare_storage(neu, 0)

        def fn(cfg):
            cfg["storage"]["path"] = neu
        self.svc.config.update(fn)
        st = self.svc.check_storage_now()
        self.assertFalse(st.fallback)
        self.assertEqual(st.path, neu)
        self.warte_mails(2)
        self.assertEqual(len(self.mails), 2)
        self.assertIn("wieder da", self.mails[1])

    def test_ohne_schalter_wird_gewartet(self):
        def fn(cfg):
            cfg["storage"]["fallback_internal"] = False
        self.svc.config.update(fn)
        st = self.svc.check_storage_now()
        self.assertFalse(st.available)
        self.assertFalse(st.fallback)
        self.assertEqual(self.mails, [])


    def test_verweigerte_erlaubnis_bleibt_im_ausweichbetrieb(self):
        """Platte gemountet, macOS verweigert Schreiben: nicht nach 1 s zurück auf die Platte springen."""
        alt_probe = storage_mod.probe_access
        storage_mod.probe_access = lambda path, timeout=10: False
        self.svc.ismount = lambda p: p == "/Volumes/GibtsNicht-Test"
        try:
            for _ in range(3):
                st = self.svc.check_storage_now()
                self.assertTrue(st.fallback)
                self.assertIn("nicht zugegriffen", st.primary_problem)
        finally:
            storage_mod.probe_access = alt_probe


if __name__ == "__main__":
    unittest.main()
