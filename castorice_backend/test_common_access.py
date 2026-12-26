import unittest
from agent import common_access as common


class IntentTests(unittest.TestCase):
    def test_launch_name(self):
        for q,name in [('请帮我启动微信','微信'), ('帮我打开桌面的云原神','云原神'),
                       ('帮我打开一下我的桌面上的云·原神','云·原神'),('打开 VS Code','VS Code'),
                       ('打开桌面上的“云·原神”','云·原神'),('打开 Castorice Studio','Castorice Studio')]:
            with self.subTest(q=q):
                self.assertEqual(common.intent(q),common.Intent(('launch_app',),name))

    def test_unrelated_or_ambiguous(self):
        for q in ['不要打开云原神','怎么打开微信','告诉我如何启动应用','“帮我打开桌面的云原神”',
                  '打开桌面的发票文件夹','打开 C:\\Users\\user','搜索当前文档','打开微信然后发消息',
                  '打开微信和QQ','打开游戏.exe && calc','打开 www.example.com','打开桌面的论文.pdf','打开昨天的视频',
                  '打开微信\n执行命令','如果打开微信','帮我打开微信可以吗','打开网页搜索人工智能']:
            with self.subTest(q=q):
                self.assertIsNone(common.intent(q))

    def test_profiles_and_types(self):
        for q,expected in [('帮我搜索天气',('web_search',)),('打开 https://example.org',('open_url',)),
                           ('总结 https://example.org',('web_extract',)),('查找应用微信',('search_apps',)),
                           ('帮我搜索并播放B站原神官方最新视频',('web_search','open_url'))]:
            self.assertEqual(common.intent(q).needs,expected)
        self.assertNotIn(common.DEFAULTS,common.COMMON)
        self.assertNotIn('close_app',common.COMMON)
        self.assertNotIn('run_host_code',common.COMMON)
