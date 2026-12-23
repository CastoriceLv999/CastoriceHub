import unittest
import json
from agent.media_agent import parse, select_video, music_hint


class MediaAgentTests(unittest.TestCase):
    def test_music(self):
        for q, artist, song in [('播放周杰伦的晴天','周杰伦','晴天'),('帮我播放林俊杰的江南','林俊杰','江南'),('来首《海阔天空》','','海阔天空')]:
            plan = parse(q)
            self.assertEqual((plan.artist,plan.title),(artist,song))
            self.assertEqual(plan.library_args()['query'], (artist+' '+song).strip())
            self.assertEqual(music_hint(q, []), '')
            self.assertIn(plan.library_args()['query'],music_hint(q,[json.dumps({'name':'ext_music_library'})]))
        self.assertEqual(parse('搜索歌曲晴天').action,'list')

    def test_guard(self):
        for q in ['不要播放周杰伦的晴天','播放文件','播放晴天然后打开软件','如何播放电影','播放B站原神官方尼可PV','播放QQ音乐的每日推荐','播放视频','打开微信']:
            self.assertIsNone(parse(q),q)

    def test_video(self):
        for q,title in [('播放向往的生活第一季','向往的生活 第一季 · 第1期'),('播放功夫熊猫电影','功夫熊猫 · 电影正片'),('播放我们都爱笑综艺节目','我们都爱笑 · 收官'),('帮我播放活佛济公第一季','活佛济公 第一季 · 第1集')]:
            plan=parse(q)
            self.assertEqual(plan.kind,'video')
            row={'title':title,'url':'https://www.mgtv.com/b/1/22.html'}
            self.assertEqual(select_video(plan,[row,dict(row,url='https://example.com/'),dict(row,title='其他作品')]),[row])
        self.assertFalse(select_video(parse('播放功夫熊猫电影'),[dict(row,title='功夫熊猫3')]))
        self.assertFalse(select_video(parse('播放向往的生活第一季'),[dict(row,title='向往的生活 第十一季')]))


import test_host_protocol as hp


class MediaIntegrationTests(unittest.TestCase):
    def run_case(self, question, title, url, provider, op):
        case = hp.HostTests()
        case.setUp()
        try:
            case.video_request(op, 'video.play', question=question, providers=(provider,))
            with case.run_stream() as response:
                events = hp.stream(response)
                case.video_reply(events,op,dict(sources=[dict(title=title,url=url)]))
                args=case.video_reply(events,'video.play',dict(player_id='screen_a',url=url,visible=True,playback='waiting',
                    before_ms=0,after_ms=0,advertising=True,fullscreen=False))
                self.assertEqual(args['url'],url)
                self.assertIn('广告',str(list(events)))
        finally:
            case.doCleanups()

    def test_movie(self):
        self.run_case('播放功夫熊猫电影','功夫熊猫 · 电影正片','https://v.youku.com/v_show/id_XMzAyMzE4MTEy.html','youku','video.series')

    def test_variety(self):
        self.run_case('播放我们都爱笑综艺节目','我们都爱笑 · 2015-12-27 收官','https://www.mgtv.com/b/290468/3167707.html','mango','video.series')

    def test_named(self):
        self.run_case('播放B站原神官方尼可PV','《原神》尼可角色PV','https://www.bilibili.com/video/BV1cX516vEu8/','bilibili','video.search')
