"""Storage-level invariant tests (SQLite driver; two isolated files).

Run: python -m tests.test_storage
"""
import os
import tempfile
import unittest

from app.db.storage import Conflict, NotFound, SqliteLibrary


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.lib = SqliteLibrary("测试", os.path.join(self.tmp, "t.db"))
        self.lib.init_schema()

    def test_fixtures_seeded(self):
        self.assertEqual(len(self.lib.list_checkouts()), 0)
        co = self.lib.create_checkout("F1", "INS-A")
        self.assertEqual(co["checkout_no"], "CO-00000001")
        self.assertEqual(co["status"], "OPEN")

    def test_one_open_checkout_per_fixture(self):
        self.lib.create_checkout("F1", "INS-A")
        with self.assertRaises(Conflict):
            self.lib.create_checkout("F1", "INS-B")
        # 归还后同一夹具可再领，且领用号不同
        self.lib.return_checkout("CO-00000001")
        co2 = self.lib.create_checkout("F1", "INS-B")
        self.assertEqual(co2["checkout_no"], "CO-00000002")

    def test_checkout_number_globally_unique_and_monotonic(self):
        numbers = {
            self.lib.create_checkout(f, "INS-A")["checkout_no"]
            for f in ("F1", "F2", "F3", "F4")
        }
        self.assertEqual(len(numbers), 4)
        self.assertEqual(sorted(numbers), [f"CO-{i:08d}" for i in range(1, 5)])

    def test_reading_idempotent_and_unique_seq(self):
        self.lib.create_checkout("F1", "INS-A")
        first = self.lib.insert_reading("CO-00000001", 1, 100.0)
        self.assertFalse(first["duplicate"])
        again = self.lib.insert_reading("CO-00000001", 1, 100.0)
        self.assertTrue(again["duplicate"])
        self.lib.insert_reading("CO-00000001", 2, 101.0)
        rows = self.lib.list_readings("CO-00000001")
        self.assertEqual([r["seq"] for r in rows], [1, 2])
        self.assertEqual(self.lib.count_readings(), 2)

    def test_late_report_after_return_rejected(self):
        self.lib.create_checkout("F1", "INS-A")
        self.lib.insert_reading("CO-00000001", 1, 100.0)
        self.lib.return_checkout("CO-00000001")
        with self.assertRaises(Conflict):
            self.lib.insert_reading("CO-00000001", 2, 101.0)
        with self.assertRaises(Conflict):
            self.lib.return_checkout("CO-00000001")

    def test_pressure_range(self):
        self.lib.create_checkout("F1", "INS-A")
        with self.assertRaises(Conflict):
            self.lib.insert_reading("CO-00000001", 1, -0.1)
        with self.assertRaises(Conflict):
            self.lib.insert_reading("CO-00000001", 1, 2000.1)
        self.lib.insert_reading("CO-00000001", 1, 2000.0)
        self.lib.insert_reading("CO-00000001", 2, 0.0)

    def test_unknown_checkout(self):
        with self.assertRaises(NotFound):
            self.lib.list_readings("CO-99999999")

    def test_dump_merge_is_idempotent(self):
        self.lib.create_checkout("F1", "INS-A")
        for s in range(1, 6):
            self.lib.insert_reading("CO-00000001", s, 100.0 + s)
        other = SqliteLibrary("另一", os.path.join(self.tmp, "o.db"))
        other.init_schema()
        dump = self.lib.dump_all()
        for _ in range(3):  # merge repeatedly -> still no duplicates
            for row in dump["checkouts"]:
                other.merge_checkout(row)
            for row in dump["readings"]:
                other.merge_reading(row)
        self.assertEqual(other.count_readings(), 5)
        self.assertEqual(
            [r["seq"] for r in other.list_readings("CO-00000001")],
            [1, 2, 3, 4, 5],
        )

    def test_stopped_library_rejects_writes(self):
        self.lib.stop()
        with self.assertRaises(Exception):
            self.lib.create_checkout("F2", "INS-A")
        self.lib.start()
        co = self.lib.create_checkout("F2", "INS-A")
        self.assertEqual(co["fixture_id"], "F2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
