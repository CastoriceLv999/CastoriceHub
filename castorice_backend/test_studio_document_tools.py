import unittest
from types import SimpleNamespace

from agent.host_tools import _studio_hint
from agent.host_protocol import SettingOnce


class StudioDocumentHints(unittest.TestCase):
    def test_offer_is_bound_to_requesting_client(self):
        offer = SimpleNamespace(client_id='other-app', setting_once=None, ai_tools=None)
        for key in ('app.settings.list', 'app.settings.set', 'app.actions.list', 'app.actions.invoke'):
            self.assertEqual(_studio_hint(offer, key), '')
        offer.client_id = 'castorice-md'
        self.assertIn('doc_comments', _studio_hint(offer, 'app.actions.list'))
        self.assertNotIn('doc_comments', _studio_hint(offer, 'app.settings.set'))
        offer.ai_tools = object()
        self.assertEqual(_studio_hint(offer, 'app.actions.invoke'), '')

    def test_setting_offer_round_trips_zero_and_new_keys(self):
        for key, value in [('smart-wrap', 0), ('paragraph-indent', 1), ('auto-space-mode', 2)]:
            offer = SimpleNamespace(client_id='castorice-md', ai_tools=None,
                                    setting_once=SettingOnce(key=key, value=value))
            self.assertIn('{"key":"%s","value":%s}' % (key, value), _studio_hint(offer, 'app.settings.set'))
            self.assertEqual(_studio_hint(offer, 'app.settings.reset'), '')
            self.assertIn('host_app_settings_list', _studio_hint(offer, 'app.settings.list'))


class StudioCloudMarkdown(unittest.TestCase):
    def setUp(self):
        from providers import modelbest
        self.route = dict(provider='modelbest', model=modelbest.VISION[0], base_url=modelbest.BASE,
                          tools_verified=True, mode='cloud')
        self.comments = dict(studio_markdown='comments', client_id='castorice-md', versions=[1],
                             instance_id='a'*32, request_id='b'*32, scope_id='doc', space_id='test',
                             route_id='a'*64, revision=0, session_id='s', capabilities=['app.actions.invoke'])

    def test_grant_does_not_unlock_other_cloud_tools(self):
        from agent.host_protocol import Offer
        from agent.host_tools import grant, negotiate
        offer = Offer(**self.comments)
        key = 'app.actions.invoke'
        grants = [grant(key)]
        self.assertEqual(negotiate(offer, grants, self.route), ([key], {}))
        self.assertEqual(negotiate(offer, [], self.route), ([], {key: 'not_granted'}))
        plain = Offer(**{**self.comments, 'studio_markdown': None})
        self.assertEqual(negotiate(plain, grants, self.route), ([], {key: 'model'}))
        for extra in [{'mode': 'local'}, {'hybrid': True}, {'offline': True}, {'tools_verified': False},
                      {'base_url': 'https://api.modelbest.cn.invalid/v1'}, {'provider': 'dashscope'}]:
            with self.subTest(extra=extra):
                self.assertEqual(negotiate(offer, grants, {**self.route, **extra})[0], [])

    def test_setting_is_exact_and_closed(self):
        from agent.host_protocol import Offer
        from agent.host_tools import negotiate
        key = 'app.settings.set'
        for name, allowed in [('smart-wrap', True), ('auto-space-mode', True), ('paragraph-indent', True),
                              ('ambient-theme', False), ('system', False)]:
            o = Offer(**{**self.comments, 'studio_markdown': 'setting', 'capabilities': [key],
                         'setting_once': dict(key=name, value=1)})
            self.assertEqual(negotiate(o, [], self.route)[0], [key] if allowed else [])

    def test_never_mix_capabilities(self):
        from agent.host_protocol import Offer
        from pydantic import ValidationError
        for extra in [{'client_id': 'other-app'}, {'browser': 'visible'}, {'revision': 1},
                      {'capabilities': ['app.actions.invoke', 'browser.read']},
                      {'capabilities': ['file.read']}, {'setting_once': dict(key='smart-wrap', value=0)}]:
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                Offer(**{**self.comments, **extra})

    def test_model_cannot_pass_identifiers_or_other_actions(self):
        from agent.host_tools import CommentCommand
        from pydantic import ValidationError
        CommentCommand(name='doc_comments', arguments=dict(action='resolve', ordinal=1))
        for name, args in [('music', {'action': 'list'}), ('doc_comments', {'action': 'delete'}),
                           ('doc_comments', {'action': 'resolve', 'threadId': 'abc'}),
                           ('doc_comments', {'action': 'read', 'ordinal': 0}),
                           ('doc_comments', {'action': 'read', 'ordinal': True}),
                           ('doc_comments', {'action': 'reply', 'body': 'a'*1001})]:
            with self.assertRaises(ValidationError):
                CommentCommand(name=name, arguments=args)
