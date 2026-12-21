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
