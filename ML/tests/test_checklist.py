"""CheckList: Shift+click selects or clears the range from the last clicked row."""
from pathlib import Path
import sys
import tkinter as tk
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'app_tk'),
               str(Path(__file__).resolve().parents[1] / 'app'),
               str(Path(__file__).resolve().parents[1])]
from widgets import CheckList


class CheckListRangeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
        except tk.TclError as error:
            raise unittest.SkipTest(f'Tk unavailable: {error}')
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def test_range_follows_anchor_state(self):
        changes = []
        check = CheckList(self.root, on_change=changes.append)
        check.set_items([f'S{i}' for i in range(8)])
        check.listbox.selection_set(5)
        check.select_range(5, 2)
        self.assertEqual(check.get_selected(), ['S2', 'S3', 'S4', 'S5'])
        self.assertEqual(changes[-1], ['S2', 'S3', 'S4', 'S5'])
        check.select_range(7, 4)  # row 7 is not selected: the range is cleared
        self.assertEqual(check.get_selected(), ['S2', 'S3'])


if __name__ == '__main__':
    unittest.main()
