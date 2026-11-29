"""Cleanup / retention rules and deletion safety guards (spec 5.3)."""

import datetime
import os
import unittest

import _util  # noqa: F401  (sys.path)
from rekorder import cleanup
from rekorder.cleanup import GB, Cleaner, ensure_day_dirs, safety_problem, scan
from rekorder.storage import MARKER

NOW = datetime.datetime(2026, 11, 24, 15, 0, 0).timestamp()
RET_OFF = {"max_age_enabled": False, "max_age_days": 7, "min_free_gb": 1,
           "max_total_enabled": False, "max_total_gb": 50}


def ret(**kw):
    r = dict(RET_OFF)
    r.update(kw)
    return r


def plenty(_path):
    return 1000 * GB


class CleanupTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = _util.make_tempdir("cleanup-")
        self.store = os.path.join(self.tmp, "Aufnahmen")
        os.makedirs(self.store)
        with open(os.path.join(self.store, MARKER), "w") as fh:
            fh.write("{}")

    def tearDown(self):
        _util.remove_tempdir(self.tmp)

    def rec(self, folder, days_ago=0.0, size=1000, mtime_age=None, hour_offset=0.0, store=None):
        """Create a recording that started ``days_ago`` before NOW."""
        start = datetime.datetime.fromtimestamp(NOW - days_ago * 86400 - hour_offset * 3600)
        d = os.path.join(store or self.store, folder, start.strftime("%Y-%m-%d"))
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, start.strftime("%H-%M-%S") + ".mp4")
        with open(p, "wb") as fh:
            fh.truncate(size)  # sparse: large sizes cost no disk space
        mt = NOW - (mtime_age if mtime_age is not None else max(days_ago * 86400 - 600, 3600))
        os.utime(p, (mt, mt))
        return p

    def plain(self, rel, size=10, mtime_age=10 * 86400):
        p = os.path.join(self.store, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(b"x" * size)
        os.utime(p, (NOW - mtime_age, NOW - mtime_age))
        return p

    def run_clean(self, retention, free_fn=plenty, current=(), store=None):
        return Cleaner(free_fn=free_fn).run(store or self.store, retention, NOW, current)


class RuleTests(CleanupTestBase):
    def test_rule1_max_age(self):
        old1 = self.rec("A", days_ago=10)
        old2 = self.rec("B", days_ago=8)
        young = self.rec("A", days_ago=6)
        res = self.run_clean(ret(max_age_enabled=True, max_age_days=7))
        self.assertFalse(os.path.exists(old1))
        self.assertFalse(os.path.exists(old2))
        self.assertTrue(os.path.exists(young))
        self.assertEqual(res.deleted_files, 2)
        self.assertEqual(res.freed_bytes, 2000)
        self.assertEqual(res.text, "2 Aufnahmen gelöscht (2 kB): älter als 7 Tage")

    def test_rule1_disabled_keeps_everything(self):
        old = self.rec("A", days_ago=400)
        res = self.run_clean(ret(max_age_enabled=False, max_age_days=1))
        self.assertTrue(os.path.exists(old))
        self.assertEqual(res.deleted_files, 0)
        self.assertEqual(res.text, "Nichts zu löschen")

    def test_rule2_max_total_oldest_first_across_cameras(self):
        a1 = self.rec("A", days_ago=3, size=int(0.4 * GB))
        b1 = self.rec("B", days_ago=2.5, size=int(0.4 * GB))
        a2 = self.rec("A", days_ago=2, size=int(0.4 * GB))
        b2 = self.rec("B", days_ago=1, size=int(0.4 * GB))
        res = self.run_clean(ret(max_total_enabled=True, max_total_gb=1))
        # 1.6 GB -> delete the two oldest (a1, b1) -> 0.8 GB <= 1 GB
        self.assertFalse(os.path.exists(a1))
        self.assertFalse(os.path.exists(b1))
        self.assertTrue(os.path.exists(a2))
        self.assertTrue(os.path.exists(b2))
        self.assertIn("mehr als 1 GB belegt", res.text)
        self.assertEqual(res.total_bytes, 2 * int(0.4 * GB))
        self.assertEqual(res.total_files, 2)

    def test_rule2_disabled(self):
        a1 = self.rec("A", days_ago=3, size=int(2 * GB))
        self.run_clean(ret(max_total_enabled=False, max_total_gb=1))
        self.assertTrue(os.path.exists(a1))

    def test_rule3_min_free_uses_injected_free_space(self):
        files = [self.rec("A", days_ago=5 - i, size=int(0.4 * GB)) for i in range(5)]
        calls = []

        def free_fn(path):
            calls.append(path)
            return int(9.5 * GB)
        res = self.run_clean(ret(min_free_gb=10), free_fn=free_fn)
        # need 0.5 GB more -> two oldest 0.4 GB files
        self.assertEqual([os.path.exists(f) for f in files], [False, False, True, True, True])
        self.assertEqual(calls, [self.store])
        self.assertIn("weniger als 10 GB frei", res.text)
        self.assertFalse(res.no_deletable_left)

    def test_rule3_enough_free_nothing_deleted(self):
        f = self.rec("A", days_ago=1)
        res = self.run_clean(ret(min_free_gb=10), free_fn=lambda p: 11 * GB)
        self.assertTrue(os.path.exists(f))
        self.assertEqual(res.deleted_files, 0)

    def test_rule3_nothing_left_sets_warning_flag(self):
        cur = self.rec("A", days_ago=0.01, size=100)
        res = self.run_clean(ret(min_free_gb=10), free_fn=lambda p: 1 * GB, current=[cur])
        self.assertTrue(os.path.exists(cur))
        self.assertTrue(res.no_deletable_left)

    def test_rules_combined_and_ordering_by_path_time_not_mtime(self):
        # Name says older, mtime says newer (but > 90 s): path time decides.
        older_by_name = self.rec("A", days_ago=4, size=int(0.6 * GB), mtime_age=3600)
        newer_by_name = self.rec("B", days_ago=3, size=int(0.6 * GB), mtime_age=86400 * 5)
        res = self.run_clean(ret(max_total_enabled=True, max_total_gb=1))
        self.assertFalse(os.path.exists(older_by_name))
        self.assertTrue(os.path.exists(newer_by_name))
        self.assertEqual(res.deleted_files, 1)

    def test_free_fn_none_skips_rule3(self):
        f = self.rec("A", days_ago=1)
        res = self.run_clean(ret(min_free_gb=10), free_fn=lambda p: None)
        self.assertTrue(os.path.exists(f))
        self.assertIsNone(res.refused)

    def test_singular_text(self):
        self.rec("A", days_ago=3)
        res = self.run_clean(ret(max_age_enabled=True, max_age_days=1))
        self.assertEqual(res.text, "1 Aufnahme gelöscht (1 kB): älter als 1 Tag")

    def test_stats_oldest_newest_per_folder(self):
        self.rec("A", days_ago=3, size=100)
        self.rec("B", days_ago=1, size=50)
        self.rec("B", days_ago=2, size=25)
        res = self.run_clean(RET_OFF)
        self.assertEqual(res.folder_bytes, {"A": 100, "B": 75})
        self.assertEqual(res.total_files, 3)
        self.assertAlmostEqual(res.oldest_ts, NOW - 3 * 86400, delta=1)
        self.assertAlmostEqual(res.newest_ts, NOW - 1 * 86400, delta=1)


class ProtectionTests(CleanupTestBase):
    AGGRESSIVE = ret(max_age_enabled=True, max_age_days=1, max_total_enabled=True, max_total_gb=1,
                     min_free_gb=10000)

    def nothing(self, _p):
        return 0

    def test_current_file_never_deleted(self):
        cur = self.rec("A", days_ago=30)
        other = self.rec("A", days_ago=29)
        self.run_clean(self.AGGRESSIVE, free_fn=self.nothing, current=[cur])
        self.assertTrue(os.path.exists(cur))
        self.assertFalse(os.path.exists(other))

    def test_recently_modified_never_deleted(self):
        recent = self.rec("A", days_ago=30, mtime_age=60)       # modified 60 s ago
        boundary = self.rec("B", days_ago=30, mtime_age=89)
        old = self.rec("C", days_ago=30, mtime_age=91)
        future = self.rec("D", days_ago=30, mtime_age=-3600)    # clock skew: mtime in the future
        self.run_clean(self.AGGRESSIVE, free_fn=self.nothing)
        self.assertTrue(os.path.exists(recent))
        self.assertTrue(os.path.exists(boundary))
        self.assertTrue(os.path.exists(future))
        self.assertFalse(os.path.exists(old))

    def test_strict_pattern_only(self):
        keep = [
            self.plain("A/2026-01-01/10-00-00.mov"),
            self.plain("A/2026-01-01/10-00-00.mp4.part"),
            self.plain("A/2026-01-01/1-00-00.mp4"),
            self.plain("A/2026-01-05/10-00-00.MP4"),          # upper case (own dir: APFS ignores case)
            self.plain("A/2026-01-01/x10-00-00.mp4"),
            self.plain("A/2026-01-01/10-00-00.mp4~"),
            self.plain("A/2026-01-01/notes.txt"),
            self.plain("A/2026-1-01/10-00-00.mp4"),          # bad day format
            self.plain("A/2026-13-45/10-00-00.mp4"),         # impossible date
            self.plain("A/2026-02-30/10-00-00.mp4"),         # impossible date
            self.plain("A/2026-01-01/25-00-00.mp4"),         # impossible time
            self.plain("A/10-00-00.mp4"),                    # too shallow
            self.plain("10-00-00.mp4"),                      # top level
            self.plain("2026-01-01/10-00-00.mp4"),           # no camera folder level... see below
            self.plain("A/2026-01-01/sub/10-00-00.mp4"),     # too deep
            self.plain("A/B/2026-01-01/10-00-00.mp4"),       # too deep
            self.plain(".Trashes/2026-01-01/10-00-00.mp4"),  # hidden folder
        ]
        os.makedirs(os.path.join(self.store, "A", "2026-01-02", "10-00-00.mp4"))  # a directory
        match = self.plain("A/2026-01-01/10-00-00.mp4")
        self.run_clean(self.AGGRESSIVE, free_fn=self.nothing)
        for p in keep[:13] + keep[14:]:
            self.assertTrue(os.path.exists(p), p)
        self.assertTrue(os.path.isdir(os.path.join(self.store, "A", "2026-01-02", "10-00-00.mp4")))
        self.assertFalse(os.path.exists(match))
        # "<store>/2026-01-01/10-00-00.mp4" is ambiguous: folder "2026-01-01" has no day level
        # below it, so it does not match <folder>/<day>/<file> either.
        self.assertTrue(os.path.exists(keep[13]))

    def test_symlinked_file_not_deleted_and_target_kept(self):
        outside = os.path.join(self.tmp, "fremd.mp4")
        with open(outside, "wb") as fh:
            fh.write(b"fremd")
        os.utime(outside, (NOW - 86400 * 30, NOW - 86400 * 30))
        d = os.path.join(self.store, "A", "2026-01-01")
        os.makedirs(d)
        link = os.path.join(d, "10-00-00.mp4")
        os.symlink(outside, link)
        self.run_clean(self.AGGRESSIVE, free_fn=self.nothing)
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.exists(outside))

    def test_symlinked_camera_and_day_dirs_not_followed(self):
        other = os.path.join(self.tmp, "anderer-ordner")
        victim = os.path.join(other, "2026-01-01", "10-00-00.mp4")
        os.makedirs(os.path.dirname(victim))
        with open(victim, "wb") as fh:
            fh.write(b"x")
        os.utime(victim, (NOW - 86400 * 30, NOW - 86400 * 30))
        os.symlink(other, os.path.join(self.store, "LinkKamera"))
        os.makedirs(os.path.join(self.store, "B"))
        os.symlink(os.path.join(other, "2026-01-01"), os.path.join(self.store, "B", "2026-01-02"))
        self.run_clean(self.AGGRESSIVE, free_fn=self.nothing)
        self.assertTrue(os.path.exists(victim))
        self.assertTrue(os.path.islink(os.path.join(self.store, "B", "2026-01-02")))

    def test_file_replaced_by_symlink_after_scan_is_skipped(self):
        p = self.rec("A", days_ago=30)
        outside = os.path.join(self.tmp, "ziel.mp4")
        with open(outside, "wb") as fh:
            fh.write(b"ziel")
        real_scan = cleanup.scan

        def racing_scan(path):
            recs = real_scan(path)
            os.unlink(p)
            os.symlink(outside, p)  # swapped between scan and delete
            return recs
        cleanup.scan = racing_scan
        try:
            res = self.run_clean(self.AGGRESSIVE, free_fn=self.nothing)
        finally:
            cleanup.scan = real_scan
        self.assertTrue(os.path.islink(p))
        self.assertTrue(os.path.exists(outside))
        self.assertEqual(res.deleted_files, 0)

    def test_file_touched_after_scan_is_skipped(self):
        p = self.rec("A", days_ago=30)
        real_scan = cleanup.scan

        def racing_scan(path):
            recs = real_scan(path)
            os.utime(p, (NOW - 5, NOW - 5))  # ffmpeg started writing it again
            return recs
        cleanup.scan = racing_scan
        try:
            self.run_clean(self.AGGRESSIVE, free_fn=self.nothing)
        finally:
            cleanup.scan = real_scan
        self.assertTrue(os.path.exists(p))

    def test_unlink_error_is_survived(self):
        a = self.rec("A", days_ago=30)
        b = self.rec("A", days_ago=29)
        calls = []

        def bad_unlink(path):
            calls.append(path)
            if path == a:
                raise PermissionError("nope")
            os.unlink(path)
        res = Cleaner(free_fn=self.nothing, unlink=bad_unlink).run(self.store, self.AGGRESSIVE, NOW, ())
        self.assertTrue(os.path.exists(a))
        self.assertFalse(os.path.exists(b))
        self.assertEqual(res.deleted_files, 1)
        self.assertEqual(calls.count(a), 1)  # tried once, not in a loop


class GuardTests(CleanupTestBase):
    AGGRESSIVE = ProtectionTests.AGGRESSIVE

    def assertRefused(self, path, fragment):
        deleted = []
        res = Cleaner(free_fn=lambda p: 0, unlink=deleted.append).run(path, self.AGGRESSIVE, NOW, ())
        self.assertIsNotNone(res.refused, path)
        self.assertIn(fragment, res.refused)
        self.assertEqual(deleted, [])
        self.assertEqual(res.deleted_files, 0)
        return res

    def test_missing_marker_refuses(self):
        f = self.rec("A", days_ago=30)
        os.unlink(os.path.join(self.store, MARKER))
        res = self.assertRefused(self.store, "Markierungsdatei")
        self.assertTrue(os.path.exists(f))
        self.assertTrue(res.text.startswith("Nicht aufgeräumt"))

    def test_marker_as_directory_or_symlink_refuses(self):
        os.unlink(os.path.join(self.store, MARKER))
        os.makedirs(os.path.join(self.store, MARKER))
        self.assertRefused(self.store, "Markierungsdatei")
        os.rmdir(os.path.join(self.store, MARKER))
        target = os.path.join(self.tmp, "m")
        open(target, "w").close()
        os.symlink(target, os.path.join(self.store, MARKER))
        self.assertRefused(self.store, "Markierungsdatei")

    def test_root_home_shallow_system(self):
        self.assertRefused("/", "„/“")
        self.assertRefused(os.path.expanduser("~"), "Benutzerverzeichnis")
        self.assertRefused("/Users", "2 Ordnerebenen")
        self.assertRefused("/Volumes", "2 Ordnerebenen")
        self.assertRefused("/usr/local", "Systemordner")
        self.assertRefused("/private/var/tmp", "Systemordner")
        self.assertRefused("relativ/pfad", "vollständiger Pfad")
        self.assertRefused("", "vollständiger Pfad")
        self.assertRefused(None, "vollständiger Pfad")

    def test_home_guard_uses_injected_home(self):
        self.rec("A", days_ago=30)
        deleted = []
        res = Cleaner(free_fn=lambda p: 0, unlink=deleted.append, home=self.store).run(
            self.store, self.AGGRESSIVE, NOW, ())
        self.assertIn("Benutzerverzeichnis", res.refused)
        self.assertEqual(deleted, [])

    def test_storage_path_through_symlink_refused(self):
        f = self.rec("A", days_ago=30)
        link = os.path.join(self.tmp, "link-zum-speicher")
        os.symlink(self.store, link)
        self.assertRefused(link, "symbolischen Link")
        self.assertTrue(os.path.exists(f))

    def test_missing_storage_refused(self):
        self.assertRefused(os.path.join(self.tmp, "gibt-es-nicht"), "existiert nicht")

    def test_safety_problem_ok(self):
        self.assertIsNone(safety_problem(self.store))


class EmptyDayDirTests(CleanupTestBase):
    def test_empty_day_dirs_removed_except_today_tomorrow(self):
        today = datetime.date.fromtimestamp(NOW)
        names = {"old": "2026-01-01", "ds": "2026-01-02", "full": "2026-01-03",
                 "today": today.isoformat(), "tomorrow": (today + datetime.timedelta(days=1)).isoformat()}
        for n in names.values():
            os.makedirs(os.path.join(self.store, "A", n))
        open(os.path.join(self.store, "A", names["ds"], ".DS_Store"), "w").close()
        open(os.path.join(self.store, "A", names["full"], "notiz.txt"), "w").close()
        os.makedirs(os.path.join(self.store, "A", "kein-datum"))
        self.run_clean(RET_OFF)
        exists = {k: os.path.isdir(os.path.join(self.store, "A", v)) for k, v in names.items()}
        self.assertEqual(exists, {"old": False, "ds": False, "full": True, "today": True, "tomorrow": True})
        self.assertTrue(os.path.isdir(os.path.join(self.store, "A", "kein-datum")))
        self.assertTrue(os.path.isdir(os.path.join(self.store, "A")))

    def test_day_dir_emptied_by_cleanup_is_removed(self):
        p = self.rec("A", days_ago=30)
        self.run_clean(ret(max_age_enabled=True, max_age_days=7))
        self.assertFalse(os.path.exists(os.path.dirname(p)))


class DayFolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _util.make_tempdir("days-")

    def tearDown(self):
        _util.remove_tempdir(self.tmp)

    def test_today_and_tomorrow_across_midnight_and_year(self):
        before = datetime.datetime(2026, 12, 31, 23, 59, 50).astimezone()
        created = ensure_day_dirs(self.tmp, "Cam", before)
        self.assertEqual(sorted(os.path.basename(p) for p in created), ["2026-12-31", "2027-01-01"])
        after = datetime.datetime(2027, 1, 1, 0, 0, 10).astimezone()
        created = ensure_day_dirs(self.tmp, "Cam", after)
        self.assertEqual([os.path.basename(p) for p in created], ["2027-01-02"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "Cam"))),
                         ["2026-12-31", "2027-01-01", "2027-01-02"])
        self.assertEqual(ensure_day_dirs(self.tmp, "Cam", after), [])

    def test_leap_day(self):
        ensure_day_dirs(self.tmp, "Cam", datetime.datetime(2028, 2, 28, 23, 0).astimezone())
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "Cam"))), ["2028-02-28", "2028-02-29"])

    def test_interval_within_spec(self):
        from rekorder import camera
        self.assertLessEqual(camera.DAY_DIR_INTERVAL, 30)


class ScanTests(CleanupTestBase):
    def test_scan_sorted_and_sizes(self):
        self.rec("B", days_ago=1, size=7)
        self.rec("A", days_ago=2, size=5)
        recs = scan(self.store)
        self.assertEqual([r.folder for r in recs], ["A", "B"])
        self.assertEqual([r.size for r in recs], [5, 7])


if __name__ == "__main__":
    unittest.main()
