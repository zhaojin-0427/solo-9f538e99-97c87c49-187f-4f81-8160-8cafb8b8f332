"""Concurrency tests: fixture race and duplicate reading delivery.

The same library object is hammered by multiple threads to prove the
database-level partial unique index / unique constraint really enforce:
* at most one OPEN checkout per fixture;
* idempotent (checkout_no, seq) readings under concurrent retries.
"""
import os
import tempfile
import threading
import unittest

from app.db.storage import Conflict, SqliteLibrary


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.lib = SqliteLibrary("并发", os.path.join(self.tmp, "c.db"))
        self.lib.init_schema()

    def test_parallel_checkout_race_only_one_wins(self):
        winners, losers = [], []
        barrier = threading.Barrier(8)

        def worker(idx):
            barrier.wait()
            try:
                co = self.lib.create_checkout("F1", f"INS-{idx}")
                winners.append(co["checkout_no"])
            except Conflict:
                losers.append(idx)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(winners), 1, "同一夹具只能产生一张未归还领用单")
        self.assertEqual(len(losers), 7)

    def test_parallel_duplicate_readings_insert_once(self):
        self.lib.create_checkout("F2", "INS-A")
        ok, dup = [], []

        def worker():
            out = self.lib.insert_reading("CO-00000001", 1, 123.45)
            (dup if out["duplicate"] else ok).append(1)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        rows = self.lib.list_readings("CO-00000001")
        self.assertEqual(len(rows), 1, "并发重复投递只能落一条")
        self.assertEqual(len(ok), 1)
        self.assertEqual(len(dup), 7)

    def test_concurrent_distinct_seqs_all_persist(self):
        self.lib.create_checkout("F3", "INS-A")

        def worker(seq):
            self.lib.insert_reading("CO-00000001", seq, 100.0 + seq)

        threads = [threading.Thread(target=worker, args=(s,)) for s in range(1, 21)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        rows = self.lib.list_readings("CO-00000001")
        self.assertEqual([r["seq"] for r in rows], list(range(1, 21)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
