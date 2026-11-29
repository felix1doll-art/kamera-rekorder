"""Storage availability (spec 5.2) and storage path validation (PUT /api/storage)."""

import os
import unittest

import _util  # noqa: F401
from rekorder import storage as s
from rekorder.config import ValidationError


class AvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _util.make_tempdir("storage-")
        self.path = os.path.join(self.tmp, "Aufnahmen")
        os.makedirs(self.path)

    def tearDown(self):
        _util.remove_tempdir(self.tmp)

    def test_available_with_marker(self):
        s.write_marker(self.path, 0)
        st = s.check_storage(self.path, internal_name="Macintosh HD")
        self.assertTrue(st.available)
        self.assertIsNone(st.problem)
        self.assertFalse(st.is_external)
        self.assertEqual(st.volume_name, "Macintosh HD")

    def test_missing_marker(self):
        st = s.check_storage(self.path)
        self.assertFalse(st.available)
        self.assertIn("Markierungsdatei", st.problem)

    def test_not_a_directory_or_missing(self):
        st = s.check_storage(os.path.join(self.tmp, "fehlt"))
        self.assertFalse(st.available)
        self.assertIn("existiert nicht", st.problem)
        f = os.path.join(self.tmp, "datei")
        open(f, "w").close()
        self.assertFalse(s.check_storage(f).available)

    def test_relative(self):
        st = s.check_storage("Aufnahmen")
        self.assertFalse(st.available)
        self.assertIn("vollständiger Pfad", st.problem)

    def test_not_writable(self):
        s.write_marker(self.path, 0)
        st = s.check_storage(self.path, access=lambda p, m: False)
        self.assertFalse(st.available)
        self.assertIn("nicht geschrieben", st.problem)

    def test_volumes_mount_point_rule(self):
        calls = []

        def not_mounted(p):
            calls.append(p)
            return False
        st = s.check_storage("/Volumes/Archiv/KameraRekorder", ismount=not_mounted)
        self.assertFalse(st.available)
        self.assertTrue(st.is_external)
        self.assertEqual(st.volume_name, "Archiv")
        self.assertIn("„Archiv“ ist nicht angeschlossen", st.problem)
        self.assertEqual(calls, ["/Volumes/Archiv"])  # the volume root, not the sub folder

    def test_volumes_mounted_but_folder_missing(self):
        st = s.check_storage("/Volumes/GibtEsNicht123/KameraRekorder", ismount=lambda p: True)
        self.assertFalse(st.available)
        self.assertIn("existiert nicht", st.problem)

    def test_volume_root(self):
        self.assertEqual(s.volume_root("/Volumes/Archiv/a/b"), "/Volumes/Archiv")
        self.assertEqual(s.volume_root("/Volumes/My Disk"), "/Volumes/My Disk")
        self.assertIsNone(s.volume_root("/Users/x/Volumes/Archiv"))
        self.assertIsNone(s.volume_root("/Volumes"))
        self.assertIsNone(s.volume_root("/Volumes/"))

    def test_prepare_creates_folder_and_marker(self):
        p = os.path.join(self.tmp, "neu", "Ordner")
        s.prepare_storage(p, 1700000000)
        self.assertTrue(s.has_marker(p))
        self.assertTrue(s.check_storage(p).available)
        self.assertEqual(sorted(os.listdir(p)), [s.MARKER])


class ValidateNewPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _util.make_tempdir("storage-")

    def tearDown(self):
        _util.remove_tempdir(self.tmp)

    def bad(self, path, fragment, **kw):
        with self.assertRaises(ValidationError) as cm:
            s.validate_new_storage_path(path, **kw)
        self.assertEqual(cm.exception.field, "path")
        self.assertIn(fragment, cm.exception.message)

    def test_rejections(self):
        home = os.path.expanduser("~")
        self.bad("relativ/ordner", "vollständigen Pfad")
        self.bad("", "Ordner angeben")
        self.bad(None, "Ordner angeben")
        self.bad("/", "„/“")
        self.bad(home, "Benutzerverzeichnis")
        self.bad(home + "/", "Benutzerverzeichnis")
        self.bad(home + "/x/..", "Benutzerverzeichnis")
        for sysdir in ("/System", "/Library/Aufnahmen", "/private/tmp/x", "/usr/local/x", "/bin/x", "/etc/x",
                       "/var/x", "/Applications/x", "/tmp/x"):
            self.bad(sysdir, "Systemordner")
        self.bad("/Users", "Unterordner")
        self.bad("/Volumes/NichtDa/KameraRekorder", "nicht angeschlossen", ismount=lambda p: False)
        self.bad("/Volumes/Archiv", "nicht die ganze", ismount=lambda p: True)

    def test_symlink_to_system_folder_rejected(self):
        link = os.path.join(self.tmp, "link")
        os.symlink("/usr", link)
        self.bad(link + "/x", "Systemordner")

    def test_ok_returns_realpath(self):
        p = os.path.join(self.tmp, "Aufnahmen")
        self.assertEqual(s.validate_new_storage_path(p + "/"), p)
        link = os.path.join(self.tmp, "link")
        os.makedirs(p)
        os.symlink(p, link)
        self.assertEqual(s.validate_new_storage_path(link), p)

    def test_mounted_volume_ok(self):
        self.assertEqual(s.validate_new_storage_path("/Volumes/GibtEsNicht123/KameraRekorder",
                                                     ismount=lambda p: True),
                         "/Volumes/GibtEsNicht123/KameraRekorder")


class LocationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _util.make_tempdir("vol-")
        self.vols = os.path.join(self.tmp, "Volumes")
        os.makedirs(os.path.join(self.vols, "Archiv"))
        os.makedirs(os.path.join(self.vols, "Abgezogen"))
        os.symlink("/", os.path.join(self.vols, "Macintosh HD"))

    def tearDown(self):
        _util.remove_tempdir(self.tmp)

    def test_list_locations(self):
        home_storage = os.path.join(self.tmp, "home", "Aufnahmen")
        archiv = os.path.join(self.vols, "Archiv")
        locs = s.list_locations(home_storage, home_storage, volumes_dir=self.vols,
                                ismount=lambda p: p == archiv)
        self.assertEqual(len(locs), 2)
        self.assertEqual(locs[0]["path"], home_storage)
        self.assertEqual(locs[0]["volume_name"], "Macintosh HD")
        self.assertTrue(locs[0]["is_current"])
        self.assertFalse(locs[0]["is_external"])
        self.assertEqual(locs[1]["path"], os.path.join(archiv, "KameraRekorder"))
        self.assertEqual(locs[1]["volume_name"], "Archiv")
        self.assertTrue(locs[1]["is_external"])
        self.assertIsInstance(locs[1]["free_bytes"], int)
        for loc in locs:
            self.assertEqual(set(loc), {"label", "path", "volume_name", "is_external", "total_bytes",
                                        "free_bytes", "is_current"})

    def test_current_custom_path_listed(self):
        home_storage = os.path.join(self.tmp, "home", "Aufnahmen")
        locs = s.list_locations(home_storage, "/Users/x/Filme/Kamera", volumes_dir=self.vols,
                                ismount=lambda p: False)
        self.assertEqual(locs[-1]["path"], "/Users/x/Filme/Kamera")
        self.assertTrue(locs[-1]["is_current"])


if __name__ == "__main__":
    unittest.main()
