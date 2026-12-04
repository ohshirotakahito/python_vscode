"""Default and chosen numbers of parallel BNAL processes (second_step_io)."""
import unittest
from unittest import mock

import second_step_io as s


class DefaultWorkersTest(unittest.TestCase):
    def test_cpu_bound(self):
        self.assertEqual(s.default_workers(24, 30), 20)  # this PC: max 20
        self.assertEqual(s.default_workers(12, 32), 8)  # logical CPUs - 4

    def test_memory_bound(self):
        self.assertEqual(s.default_workers(16, 8), 10)  # (8 - 4) / 0.4
        self.assertEqual(s.default_workers(24, 6), 5)

    def test_small_pcs(self):
        self.assertEqual(s.default_workers(4, 8), 2)
        self.assertEqual(s.default_workers(2, 4), 1)
        self.assertEqual(s.default_workers(1, None), 1)

    def test_unknown_memory_uses_cpus(self):
        self.assertEqual(s.default_workers(12, None), 8)

    def test_chosen_kept_in_range(self):
        with mock.patch.object(s.os, "cpu_count", return_value=8):
            self.assertEqual(s.worker_count(20), 8)
            self.assertEqual(s.worker_count(3), 3)
            self.assertEqual(s.worker_count(-1), 1)

    def test_memory_is_read(self):
        memory = s.total_memory_gb()
        self.assertTrue(memory is None or memory > 0.5)


if __name__ == "__main__":
    unittest.main()
