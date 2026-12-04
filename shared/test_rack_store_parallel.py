"""rack_store.per_server: servers at the same time, the shares of one server one after another."""
import threading
import time
import unittest

from shared import rack_store


class PerServerTest(unittest.TestCase):
    def test_servers_overlap_shares_of_one_server_do_not(self):
        items = [('A', 1), ('A', 2), ('B', 1), ('C', 1), ('B', 2)]
        running, peak, per_server_peak, guard = set(), [0], {}, threading.Lock()

        def work(item):
            with guard:
                running.add(item)
                peak[0] = max(peak[0], len(running))
                same = sum(1 for other in running if other[0] == item[0])
                per_server_peak[item[0]] = max(per_server_peak.get(item[0], 0), same)
            time.sleep(0.05)
            with guard:
                running.remove(item)
            return f'{item[0]}{item[1]}'

        done = rack_store.per_server(items, lambda item: item[0], work)
        self.assertEqual([result for _, result, _ in done], ['A1', 'A2', 'B1', 'C1', 'B2'])  # order of items
        self.assertEqual(peak[0], 3)  # A, B and C at the same time
        self.assertEqual(set(per_server_peak.values()), {1})  # never two shares of one server

    def test_server_names_ignore_case_and_errors_are_returned(self):
        order = []

        def work(item):
            order.append(item)
            if item == 'qt/backup':
                raise OSError('unreachable')
            return item

        done = rack_store.per_server(['QT/analysis', 'qt/backup', 'QD/analysis'],
                                     lambda item: item.split('/')[0], work)
        self.assertIsNone(done[1][1])
        self.assertIsInstance(done[1][2], OSError)
        self.assertEqual(done[2][1], 'QD/analysis')  # another server goes on
        self.assertLess(order.index('QT/analysis'), order.index('qt/backup'))  # same server: in order


if __name__ == '__main__':
    unittest.main()
