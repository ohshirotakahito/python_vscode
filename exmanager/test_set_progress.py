import unittest

from exmanager.app import SET_STATE_COLORS, set_progress


class SetProgressTest(unittest.TestCase):
    def test_states_of_one_set(self):
        self.assertEqual(set_progress(['待機', '待機']), ('待機', 'set_waiting'))
        self.assertEqual(set_progress(['コピー中', '待機']), ('コピー中 0/2', 'set_running'))
        self.assertEqual(set_progress(['完了', '待機']), ('コピー中 1/2', 'set_running'))  # between its experiments
        self.assertEqual(set_progress(['完了', '完了']), ('完了', 'set_done'))
        self.assertEqual(set_progress(['完了', '警告あり']), ('完了（警告あり）', 'set_warning'))
        self.assertEqual(set_progress(['完了', '失敗（以降停止）']), ('失敗', 'set_failed'))
        self.assertEqual(set_progress(['未実行']), ('未実行（停止）', 'set_unstarted'))

    def test_every_tag_has_a_colour(self):
        tags = {tag for tag, _, _ in SET_STATE_COLORS}
        states = (['待機'], ['コピー中'], ['完了'], ['警告あり'], ['失敗（以降停止）'], ['未実行'])
        self.assertTrue({set_progress(s)[1] for s in states} <= tags)


if __name__ == '__main__':
    unittest.main()
