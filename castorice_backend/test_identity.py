import os
import unittest
from unittest.mock import patch

os.environ.setdefault('DASHSCOPE_API_KEY', 'offline-test-key')

import isolated_data  # noqa: F401  Before main: the tests get a data folder of their own.
import main
from identity import AGENT_INSTRUCTIONS

ROLE_PLAY = ('崩坏', '星穹铁道', '冥河', '花海', '剧情', '星海资讯', '银河网络', 'helpful assistant')


class NeutralIdentity(unittest.TestCase):
    def prompt(self, lang, **kwargs):
        with patch.object(main.configuration, 'value', {'appearance': {'system_prompt': ''}}):
            return main.get_system_prompt(lang, **kwargs)

    def test_prompts_keep_name_and_trailblazer_without_role_play(self):
        prompts = {
            'zh': self.prompt('zh-CN', enable_search=True),
            'en': self.prompt('en-US', enable_search=True),
            'agent': AGENT_INSTRUCTIONS,
        }
        for name, text in prompts.items():
            with self.subTest(name):
                self.assertIn('遐蝶', text)
                self.assertIn('Castorice', text)
                self.assertTrue('开拓者' in text or 'Trailblazer' in text)
                for phrase in ROLE_PLAY:
                    self.assertNotIn(phrase, text)

    def test_chat_language_follows_ui_language(self):
        self.assertTrue(self.prompt('zh-CN').endswith('请用中文回答。'))
        self.assertTrue(self.prompt('en-US').endswith('Please answer in English.'))
        self.assertEqual(self.prompt('fr-FR'), self.prompt('zh-CN'))

    def test_custom_prompt_still_overrides_identity(self):
        with patch.object(main.configuration, 'value', {'appearance': {'system_prompt': 'Custom.'}}):
            self.assertEqual(main.get_system_prompt('zh-CN', rag_context='doc'), 'Custom.\n\n【参考资料】\ndoc')


if __name__ == '__main__':
    unittest.main()
