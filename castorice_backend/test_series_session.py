import unittest
import test_host_protocol as hp
from agent.series_session import intent, SeriesSession, verify, describe

def sample():
    return dict(title='林中小屋', kind='series', provider='youku',
                current=dict(season=1,episode=3), target=dict(season=1,episode=4),
                seasons=[1,2], episodes=[1,2,3,4,6], elapsed=125)

class SessionTests(unittest.TestCase):
    def test_follow(self):
        x=SeriesSession(**sample())
        self.assertTrue(verify('下一集',x))
        self.assertFalse(verify('上一集',x))
        self.assertFalse(verify('下一季',x))
        self.assertTrue(verify('播放第四集',x))
        x.target.season=2
        x.target.episode=1
        self.assertTrue(verify('切换到第二季',x))
        self.assertTrue(verify('下一季',x))
        x.kind='movie'
        self.assertFalse(verify('下一季',x))
        for q in ['不要播放下一集','讲讲下一集的剧情','播放下一首','切换到第二季再打开浏览器']:
            self.assertFalse(intent(q))
        self.assertIn('1–4、6',describe('get_episodes',x))

    def test_host(self):
        case=hp.HostTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.video_request('video.series','video.play',question='下一集',providers=('youku',))
        with case.run_stream() as response:
            events=hp.stream(response)
            url='https://v.youku.com/v_show/id_X12345678.html'
            claimed=case.video_reply(events,'video.series',dict(sources=[dict(title='林中小屋 第1季 第4集',url=url)],series_session=sample()))
            self.assertEqual(claimed['query'],'下一集')
            args=case.video_reply(events,'video.play',dict(player_id='screen_a',url=url,visible=True,playback='waiting',
                    before_ms=0,after_ms=0,advertising=True,fullscreen=False))
            self.assertEqual(args['url'],url)
            self.assertIn('广告',str(list(events)))

    def test_no_play(self):
        for q in ['查看选集','上一集','有哪些季']:
            case=hp.HostTests()
            case.setUp()
            try:
                case.video_request('video.series','video.play',question=q,providers=('youku',))
                with case.run_stream() as response:
                    events=hp.stream(response)
                    case.video_reply(events,'video.series',dict(sources=[],series_session=sample()))
                    rest=str(list(events))
                    self.assertNotIn('host.call',rest)
                    self.assertIn('1–4、6' if q=='查看选集' else '1–2' if q=='有哪些季' else '保留',rest)
            finally:
                case.doCleanups()
