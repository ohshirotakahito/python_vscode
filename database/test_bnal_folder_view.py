import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from database.bnal_folder_view import bnal_folder_path, read_folder


class BnalFolderViewTests(unittest.TestCase):
    def test_path_uses_the_selected_share(self):
        row = dict(experiment='Project', sample='Sample', target='Target')
        left = Path('server-a', 'analysis')
        right = Path('server-b', 'backup')
        relative = Path('Project', 'Sample', 'Sample_10k_Sample', 'T', 'BNAL@Target')
        self.assertEqual(bnal_folder_path(dict(row, root=left)), left / relative)
        self.assertEqual(bnal_folder_path(dict(row, root=right)), right / relative)
        with self.assertRaises(ValueError):
            bnal_folder_path(row)
        with self.assertRaises(ValueError):
            bnal_folder_path(dict(row, root=left, target='../outside'))

    def test_lists_only_the_current_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / 'old').mkdir()
            (path / 'old' / 'B@@old.tdms').touch()
            (path / 'B@@new.TDMS').touch()
            (path / 'B@@new.tdms.part').touch()
            self.assertEqual(read_folder(path, lambda: False), [
                ('old', True), ('B@@new.TDMS', False), ('B@@new.tdms.part', False),
            ])
            self.assertEqual(read_folder(path, lambda: True), [])
            with self.assertRaises(FileNotFoundError):
                read_folder(path / 'missing', lambda: False)

    @unittest.skipUnless(os.name == 'nt', 'Windows UNC paths')
    def test_long_share_path_uses_extended_unc_prefix(self):
        path = Path(r'\\server\share') / ('project' * 35) / 'sample'
        with patch('database.bnal_folder_view.os.scandir') as scan:
            scan.return_value.__enter__.return_value = iter(())
            self.assertEqual(read_folder(path, lambda: False), [])
        scan.assert_called_once_with('\\\\?\\UNC\\' + str(path)[2:])
