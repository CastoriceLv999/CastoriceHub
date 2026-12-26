"""Semantic and layout tests. No live HWND, user data or launch operations."""

import os
import unittest
from unittest.mock import Mock, patch

from agent.chat_review import Controls, Layout, Rect, Slot, placement
from agent.native_reviews import NativeReviews


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.now = 1.0
        self.targets = [('Demo', r'C:\Demo\one.exe'), ('Demo', r'D:\Demo\two.exe')]
        self.slot = Slot('s', None, self.targets[:1], 'test', True, clock=lambda: self.now)
        self.rect = Rect(x=20, y=30, width=600, height=500)
        self.frame = Layout(step_id='s', seq=1, visible=True, slot=self.rect, viewport=self.rect, scale=1.25)

    def test_generic_and_cloud_card(self):
        from agent.chat_paint import paint
        from pathlib import Path
        slot=Slot('s',None,(),'请求方  Castorice Studio',False,
                  cloud=('云端推理','MiniCPM-V-4.7-35B-A3B · api.modelbest.cn',
                         '将发送本轮提问和工具说明，可能消耗积分。拒绝将停止本轮。\n本轮提问  你好'))
        view=Controls(slot)
        for theme in ('dark','light'):
            for width in (296,386,470):
                for detail in (False,True):
                    view.detail=detail
                    image,hits=paint(view,width*2,2,theme)
                    self.assertEqual(set(hits)-{'next'},{'approve','deny','detail','close'})
                    if width==386 and os.getenv('HUB_GLASS_SHOTS'):
                        image.save(Path(os.environ['HUB_GLASS_SHOTS'])/f'cloud-{theme}-{int(detail)}.png')
        slot.session_key=('test',)
        slot.history_rounds=49
        slot.history_budget=16384
        view=Controls(slot)
        self.assertTrue(view.always)
        view.menu=True
        image,hits=paint(view,772,2,'dark')
        self.assertIn('always',hits)
        if os.getenv('HUB_GLASS_SHOTS'):
            image.save(Path(os.environ['HUB_GLASS_SHOTS'])/'cloud-session.png')
        view.always=True
        view.menu=False
        view.down('approve',float('inf'))
        self.assertEqual(view.up('approve',float('inf')),('session',None))
        view.detail=True
        long=Controls(Slot('s',None,(),'Hub',False,action=('执行本机代码','run_host_code','line '*300)))
        long.detail=True
        image,hits=paint(long,330,1,'dark')
        self.assertIn('next',hits)
        self.assertNotIn('menu',hits)
        multi=Controls(Slot('s',None,(('窗口 1',''),('窗口 2','')),'Hub',False,action=('关闭应用','close_app','选择窗口')))
        _,hits=paint(multi,340,1,'light')
        self.assertNotIn('approve',hits)
        multi.index=0
        _,hits=paint(multi,340,1,'light')
        self.assertIn('approve',hits)

    def test_bounds(self):
        client = (-1500, 100, 700, 600)
        self.assertEqual(placement(self.frame, client, 136), ((-1480, 130, 588, 170), 'visible'))
        for change in [dict(x=-1), dict(x=21), dict(y=31), dict(height=169), dict(width=587)]:
            frame = self.frame.model_copy(update={'viewport': self.rect.model_copy(update=change)})
            if change.get('x') == -1:
                frame = frame.model_copy(update={'slot': frame.viewport})
            self.assertEqual(placement(frame, client, 136), (None, 'clipped'))
        self.assertEqual(placement(self.frame, (0, 0, 500, 500), 136)[1], 'clipped')
        for width, height in [(369, 500), (600, 169)]:
            frame = self.frame.model_copy(update={'slot': Rect(x=20, y=30, width=width, height=height)})
            self.assertEqual(placement(frame, client, 136)[1], 'needs_space')

    def test_lease_and_generation(self):
        s = self.slot
        s.update(self.frame)
        gen, _ = s.snapshot()
        s.report(gen, 'visible', s.height)
        self.assertIsNone(s.update(self.frame))
        self.assertEqual(s.update(self.frame.model_copy(update={'seq': 2}))['state'], 'visible')
        self.now += 1
        self.assertIsNone(s.snapshot()[1])
        self.assertFalse(s.commit(gen, ('once', None)))
        s.update(self.frame.model_copy(update={'seq': 3}))
        self.assertFalse(s.commit(gen, ('once', None)))
        s.update(Layout(step_id='s', seq=4, visible=False))
        self.assertFalse(s.commit(s.epoch, ('always', None)))
        s.update(self.frame.model_copy(update={'seq': 5}))
        s.report(s.epoch, 'visible', s.height)
        self.assertTrue(s.commit(s.epoch, ('once', None)))
        self.assertFalse(s.commit(s.epoch, ('always', None)))
        self.assertIsNone(s.update(self.frame.model_copy(update={'seq': 6})))

    @unittest.skipUnless(os.name == 'nt', 'Windows native card')
    def test_resize_is_inert_and_stays_in_verified_slot(self):
        from agent import chat_window as ui

        client = (0, 0, 700, 600)
        surface = ui.Surface(self.slot)
        surface.client = lambda: client
        self.slot.update(self.frame)
        surface.view.menu = True
        height = surface.drawn_height = surface.view.height
        box, _ = placement(self.frame, client, height)
        surface.display = self.slot.epoch, client, box, self.frame.scale, self.frame.theme
        surface.image, _ = ui.paint(surface.view, box[2], self.frame.scale, self.frame.theme)
        surface.view.menu = False
        surface.resize_start = 1
        with patch.object(ui, 'animations_enabled', return_value=True), patch.object(ui, 'present') as send:
            self.assertTrue(surface.resizing(1.07))
            frame = send.call_args.args[1]
            self.assertEqual(frame.size, surface.image.size)
            self.assertTrue(125 < frame.getbbox()[3] < frame.height)
            self.assertFalse(surface.resizing(1 + ui.FOLD + .01))
            self.slot.update(self.frame.model_copy(update={'visible': False, 'seq': 2}))
            self.assertFalse(surface.resizing(1.08))
            send.assert_called_once()
        self.assertIsNone(self.slot.committed)

    @unittest.skipUnless(os.name == 'nt', 'Windows native card')
    def test_glass_polarity_and_scope(self):
        from PIL import Image
        from agent.chat_paint import paint

        view = Controls(self.slot)
        for theme, wall in [('dark', '#697383'), ('light', '#d6cab7')]:
            view.menu = view.always = False
            card, hits = paint(view, 332, 1, theme)
            for xy in [(93, 48), (173, 64)]:
                self.assertLess(card.getpixel(xy)[3], 220)
            for hover in ('deny', 'approve', 'menu', 'close'):
                hovered, areas = paint(view, 332, 1, theme, hover)
                self.assertEqual(areas, hits)
                self.assertNotEqual(card.tobytes(), hovered.tobytes())
            view.always = True
            persistent, areas = paint(view, 332, 1, theme)
            self.assertEqual(areas, hits)
            self.assertNotEqual(persistent.getpixel((173, 64)), card.getpixel((173, 64)))
            view.menu = True
            menu, areas = paint(view, 332, 1, theme)
            self.assertNotIn('approve', areas)
            self.assertLess(menu.getpixel((81, 92))[3], 240)
            base = Image.new('RGBA', card.size, wall)
            r, g, b, _ = Image.alpha_composite(base, card).getpixel((93, 48))
            self.assertEqual(max(r, g, b) < 145, theme == 'dark')

    @unittest.skipUnless(os.name == 'nt', 'Windows native card')
    def test_compact_dimensions_theme_and_menu(self):
        from agent.chat_paint import paint
        from agent.chat_window import Surface

        self.assertEqual(self.slot.height, 100)
        view = Controls(self.slot)
        for width in (296, 368, 470):
            for scale in (1.0, 1.5):
                for theme in ('dark', 'light'):
                    view.menu = False
                    img, hits = paint(view, round(width * scale), scale, theme)
                    self.assertEqual(img.height, round(100 * scale))
                    self.assertLessEqual(img.getbbox()[2], round(min(width - 32, 300) * scale) + 3)
                    self.assertEqual(img.getpixel((img.width - 2, img.height // 2))[3], 0)
                    self.assertLess(img.getpixel((round(100 * scale), round(50 * scale)))[3], 235)
                    self.assertLessEqual(hits['approve'][2], hits['menu'][0])
                    view.menu = True
                    expanded, items = paint(view, round(width * scale), scale, theme)
                    self.assertEqual(expanded.height, round(184 * scale))
                    self.assertNotIn('approve', items)
                    self.assertLessEqual(items['once'][3], items['always'][1])
                    self.assertAlmostEqual(items['always'][2] + 4 * scale, items['menu'][2], delta=1)
        view.menu = False
        view.detail = True
        self.assertEqual(view.height, 214)
        group = Controls(Slot('s', None, self.targets, 'demo', False))
        self.assertEqual(group.height, 216)
        with patch('agent.chat_window.application_icon', return_value=None) as read:
            host = Surface(group.slot)
            for i in (0, 1):
                group.index = i
                paint(group, 296, 1, 'dark', icon_for=host.icon_for)
            self.assertEqual(read.call_count, 2)

    @unittest.skipUnless(os.name == 'nt', 'Windows native card')
    def test_icon_source_and_motion_preferences(self):
        from agent import chat_window as ui

        with patch.object(ui, 'extract') as read, patch.object(ui, 'package_icon') as package:
            for path in ('https://example.com/app.exe', r'\\server\share\a.exe', 'Demo.lnk', 'invalid!app'):
                self.assertIsNone(ui.application_icon(('Demo', path)))
            read.assert_not_called()
            package.assert_not_called()
        with patch.object(ui, 'system_preferences', return_value=False):
            self.assertFalse(ui.animations_enabled())
        s = ui.Surface(self.slot)
        s.fade_start = 1.0
        with (
            patch.object(ui, 'present') as present,
            patch.object(ui.time, 'monotonic', side_effect=[1.10, 1.20, 1 + ui.ENTER + .01]),
        ):
            s.present_frame(None)
            self.assertLess(present.call_args.args[-1], 70)
            s.present_frame(None)
            self.assertTrue(105 < present.call_args.args[-1] < 160)
            s.present_frame(None)
            self.assertEqual(present.call_args.args[-1], 255)
            self.assertIsNone(s.fade_start)

    def test_menu_motion_curve(self):
        from agent import chat_window as ui
        self.assertAlmostEqual(ui.glide(0), 0)
        self.assertAlmostEqual(ui.glide(1), 1)
        self.assertTrue(1 < ui.glide(.62) < 1.15)
        self.assertLess(ui.smooth(.1 / ui.EXPAND), .2)
        self.assertLess(ui.smooth(.1 / ui.FOLD), .3)
        self.assertGreater(ui.EXIT, .3)

    def test_native_button_contract(self):
        v = Controls(self.slot)

        def click(name):
            self.now += 1
            v.down(name, self.now)
            return v.up(name, self.now)

        v.reset_input(self.now)
        v.down('approve', self.now)
        self.assertIsNone(v.up('approve', self.now + 1))
        self.assertIsNone(click('menu'))
        self.assertIsNone(click('approve'))
        self.assertIsNone(click('always'))
        self.assertEqual(click('approve'), ('always', None))
        v = Controls(self.slot)
        v.reset_input(self.now)
        self.assertEqual(click('approve'), ('once', None))
        self.assertEqual(click('close'), ('deny', None))
        self.assertEqual(click('deny'), ('deny', None))
        v.down('approve', self.now)
        v.reset_input(self.now)
        self.assertIsNone(v.up('approve', self.now + 1))
        v = Controls(Slot('s', None, self.targets, 'test', True))
        v.reset_input(self.now)
        self.assertFalse(v.slot.remember)
        self.assertIsNone(click('approve'))
        self.assertIsNone(click('candidate:1'))
        self.assertEqual(click('approve'), ('once', 1))

    @unittest.skipUnless(os.name == 'nt', 'Win32 input boundary')
    def test_synthetic_input_cannot_submit(self):
        from agent import chat_window as ui

        slot = self.slot
        slot.update(self.frame)
        slot.report(slot.epoch, 'visible', slot.height)
        surface = ui.Surface(slot)
        surface.owner = Mock()
        surface.display = (slot.epoch,)
        surface.geometry = lambda: surface.display
        surface.hit = lambda: 'approve'
        surface.hits = {'approve': (0, 0, 90, 40)}
        surface.view.ready_at = 0

        def click(source, origin):
            def describe(p):
                p._obj[0], p._obj[1] = source, origin
                return True

            with patch.object(ui, 'input_source', describe):
                for event in (0x201, 0x202):
                    surface.process(None, event, 0, (10 << 16) + 10)

        for device, origin in ((2, 2), (4, 4), (0, 0), (1, 1)):
            click(device, origin)
            self.assertIsNone(slot.committed)
        click(16, 1)
        self.assertEqual(slot.committed, ('once', None))

    @unittest.skipUnless(os.name == 'nt', 'Windows system fonts')
    def test_paint_at_narrow_width(self):
        from agent.chat_paint import paint

        for scale in (0.75, 1.25, 2.0):
            view = Controls(self.slot)
            for theme in ('dark', 'light'):
                img, hits = paint(view, round(296 * scale), scale, theme)
                self.assertEqual(img.size, (round(296 * scale), round(view.height * scale)))
                self.assertIn('approve', hits)
                self.assertIn('menu', hits)
                for x, y, r, b in hits.values():
                    self.assertTrue(0 <= x < r <= img.width and 0 <= y < b <= img.height)
                view.menu = True
                _, hits = paint(view, img.width, scale, theme)
                self.assertNotIn('approve', hits)
                self.assertIn('always', hits)
                view.menu = False


class PeerTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_original_peer(self):
        r = Mock(headers={}, scope={'server': ('127.0.0.1', 18573)})
        r.client.host = '127.0.0.1'
        w = Mock(pid=12, server_port=18573)
        with patch('agent.windows_review.peer_pid', return_value=12):
            self.assertTrue(await NativeReviews.same_peer(None, r, w))
            r.headers = {'origin': 'null'}
            self.assertFalse(await NativeReviews.same_peer(None, r, w))
        r.headers = {}
        with patch('agent.windows_review.peer_pid', return_value=29):
            self.assertFalse(await NativeReviews.same_peer(None, r, w))
