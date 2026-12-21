"""Offline regression tests. All model calls are mocked; no video requests are sent."""
import asyncio
import json
import tempfile
import os
import unittest
from collections import OrderedDict
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
import isolated_data  # Before main: the tests get a data folder of their own.
import main
from configuration import Configuration
from storage import AgentLog, Database


class TestDataFolder(unittest.TestCase):
    def test_the_tests_have_a_data_folder_of_their_own(self):
        """Otherwise main.py opens, and migrates, the dev backend's settings, uploads and castorice.db."""
        folder = isolated_data.DATA_DIR
        self.assertNotEqual(main.DATA_DIR.resolve(), main.BASE_DIR)
        for path in (main.DATA_DIR, main.UPLOAD_DIR.parent, main.FILE_INDEX.parent, main.configuration.path.parent,
                     Path(main.agent_log.database.path).parent):
            self.assertEqual(Path(path).resolve(), folder)


class Regressions(unittest.TestCase):
    def setUp(self):
        self.settings_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.settings_directory.cleanup)
        self.environment = patch.dict(os.environ, {'DASHSCOPE_API_KEY': 'offline-test-key'})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.settings_patch = patch.object(main, 'configuration', Configuration(Path(self.settings_directory.name)))
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)

    def test_stream_error_is_valid_sse(self):
        async def collect():
            return [x async for x in main.dashscope_stream_adapter(iter([
                {'status_code': 429, 'message': 'quota "exhausted"\nretry'}]))]
        events = asyncio.run(collect())
        self.assertTrue(events[0].startswith('data: '))
        self.assertIn('quota', json.loads(events[0][6:])['error'])

    def test_stream_empty_content_is_not_brackets(self):
        item = SimpleNamespace(status_code=200, output=SimpleNamespace(choices=[{'message': {'content': []}}]))
        async def collect():
            return [x async for x in main.dashscope_stream_adapter(iter([item]))]
        self.assertEqual(asyncio.run(collect()), ['data: [DONE]\n\n'])

    def test_upload_survives_store_reload(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
            root = Path(folder)
            with patch.object(main, 'UPLOAD_DIR', root), patch.object(main, 'FILE_INDEX', root / 'index.json'), patch.object(main, 'file_store', {}):
                response = TestClient(main.app).post('/api/upload', files={'file': ('test.txt', b'sample')})
                self.assertEqual(response.status_code, 200)
                meta = main.load_file_store()[response.json()['file_id']]
                self.assertEqual(meta['filename'], 'test.txt')
                self.assertEqual(meta['path'].read_text(), 'sample')

    def test_ocr_mode_uses_text_not_image(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
            path = Path(folder) / 'test.png'
            path.touch()
            with patch.object(main, 'file_store', {'img': {'path': path, 'type': 'image'}}), patch.object(main, 'ocr_image', return_value='CASTORICE 742'):
                req = main.ChatRequest(messages=[{'role': 'user', 'content': 'Read this'}], files=['img'], image_mode='ocr')
                messages = asyncio.run(main.build_messages(req))
                self.assertIn('CASTORICE 742', messages[0]['content'][0]['text'])
                self.assertFalse(any('image' in item for msg in messages for item in msg['content']))

    def test_missing_attachment_is_reported(self):
        with patch.object(main, 'file_store', {}):
            response = TestClient(main.app).post('/api/chat', json={'messages': [{'role': 'user', 'content': 'Hi'}], 'files': ['missing']})
            self.assertEqual(response.status_code, 404)

    def test_the_old_agent_endpoints_are_gone(self):
        """The Agent page uses /api/v1/agent; the old endpoints could still spend the API key."""
        client = TestClient(main.app)
        for path in ('/api/agent', '/api/agent/stream'):
            self.assertEqual(client.post(path, json={'messages': [{'role': 'user', 'content': 'hi'}]}).status_code, 404, path)

    def test_video_arguments_without_network(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
            path = Path(folder) / 'test.mp4'
            path.touch()
            response = SimpleNamespace(status_code=200, output=SimpleNamespace(task_id='mock-task'))
            with patch.object(main, 'file_store', {'v': {'type': 'video', 'path': path}}), patch.object(main.VideoSynthesis, 'async_call', return_value=response) as call:
                result = asyncio.run(main.generate_video(main.VideoGenRequest(prompt='Edit this video', files=['v'], resolution='480P', ratio='adaptive', duration=-1, audio=False, prompt_extend=False, watermark=False, seed=42)))
                self.assertEqual(result['task_id'], 'mock-task')
                self.assertEqual(call.call_args.kwargs['model'], 'wan3.0-video-prime')
                self.assertEqual(call.call_args.kwargs['media'][0]['type'], 'reference_video')
                for key, value in {'resolution': '480P', 'ratio': 'adaptive', 'duration': -1, 'audio': False, 'prompt_extend': False, 'watermark': False, 'seed': 42}.items():
                    self.assertEqual(call.call_args.kwargs[key], value)
                self.assertNotIn('negative_prompt', call.call_args.kwargs)

    def test_image_advanced_parameters_without_network(self):
        response = SimpleNamespace(status_code=200, output=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=[{'image': 'https://example.invalid/test.png'}]))]))
        with patch.object(main.MultiModalConversation, 'call', return_value=response) as call:
            result = asyncio.run(main.generate_image(main.ImageGenRequest(prompt='test', n=6, size='768*1152', watermark=True, prompt_extend=False, negative_prompt='blur')))
            self.assertTrue(result['success'])
            for key, value in {'n': 6, 'size': '768*1152', 'watermark': True, 'prompt_extend': False, 'negative_prompt': 'blur'}.items():
                self.assertEqual(call.call_args.kwargs[key], value)

    def test_chat_controls_reach_provider_in_both_response_modes(self):
        response = SimpleNamespace(status_code=200, output=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=[{'text': 'ok'}], reasoning_content='reasoning'))]))
        for stream, thinking, search in [(False, True, False), (True, False, True)]:
            with self.subTest(stream=stream), patch.object(main.MultiModalConversation, 'call', return_value=iter([response]) if stream else response) as call:
                result = TestClient(main.app).post('/api/chat/stream' if stream else '/api/chat', json={'messages': [{'role': 'user', 'content': 'test'}], 'thinking': thinking, 'enable_search': search})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(call.call_args.kwargs['enable_thinking'], thinking)
                self.assertEqual(call.call_args.kwargs['enable_search'], search)
                self.assertEqual(call.call_args.kwargs.get('stream', False), stream)

    def test_video_invalid_duration_does_not_call_provider(self):
        with patch.object(main.VideoSynthesis, 'async_call') as call:
            result = TestClient(main.app).post('/api/generate/video', json={'prompt': 'test', 'duration': 1})
            self.assertEqual(result.status_code, 400)
            call.assert_not_called()


def chat_answer(text='ok', **usage):
    return SimpleNamespace(status_code=200, usage=usage or None,
                           output=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=[{'text': text}], reasoning_content=''))]))


def embeddings(model, input, api_key):
    """TextEmbedding.call: 1,000 tokens per text."""
    return {'status_code': 200, 'output': {'embeddings': [{'embedding': [1.0, float(index), 0.5]} for index, _ in enumerate(input)]},
            'usage': {'total_tokens': 1000 * len(input)}}


class DailyCosts(unittest.TestCase):
    """Chat-page messages, embeddings and Studio images and videos count toward the daily cap, and stop there."""

    CHAT = {'messages': [{'role': 'user', 'content': 'hi'}], 'connection': 'bailian', 'model': 'qwen4-35b-a3b'}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        database = Database(':memory:')
        self.addCleanup(database.close)
        self.log = AgentLog(database)
        for name, value in (('configuration', Configuration(self.root)), ('agent_log', self.log), ('rag_cache', OrderedDict()),
                            ('video_task_cache', {})):
            patcher = patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        environment = patch.dict(os.environ, {'DASHSCOPE_API_KEY': 'offline-test-key'})
        environment.start()
        self.addCleanup(environment.stop)
        self.client = TestClient(main.app)

    def costs(self):
        return [(row['kind'], round(row['amount'], 6), row['reference']) for row in self.log.database.query('SELECT * FROM costs ORDER BY id')]

    def test_chat_messages_record_their_tokens_and_searches(self):
        # qwen4-35b-a3b: 1,000 input tokens 0.0004 CNY, 500 output tokens 0.0012 CNY, one search 0.003 CNY.
        answer = chat_answer(input_tokens=1000, output_tokens=500, plugins={'search': {'count': 1, 'strategy': 'turbo'}})
        with patch.object(main.MultiModalConversation, 'call', return_value=answer):
            self.assertEqual(self.client.post('/api/chat', json={**self.CHAT, 'enable_search': True}).status_code, 200)
        chunks = [chat_answer('o', input_tokens=1000, output_tokens=250), chat_answer('k', input_tokens=1000, output_tokens=500)]
        with patch.object(main.MultiModalConversation, 'call', return_value=iter(chunks)):
            response = self.client.post('/api/chat/stream', json=self.CHAT)
            self.assertIn('[DONE]', response.text)
        # The stream counts once, with its last chunk's usage, which covers the whole answer.
        self.assertEqual(self.costs(), [('chat', 0.0046, None), ('chat', 0.0016, None)])
        self.assertEqual(self.log.spent_since(0), Decimal('0.0062'))

    def test_paid_requests_stop_at_the_daily_cap(self):
        self.log.record_cost('chat', Decimal(50))
        requests = (('/api/chat', self.CHAT), ('/api/chat/stream', self.CHAT), ('/api/generate/image', {'prompt': 'x'}),
                    ('/api/generate/video', {'prompt': 'x'}))
        with patch.object(main.MultiModalConversation, 'call') as call, patch.object(main.VideoSynthesis, 'async_call') as video:
            for path, body in requests:
                response = self.client.post(path, json=body)
                self.assertEqual(response.status_code, 429, path)
                self.assertIn('每日上限 50.00 元', response.json()['detail'])
            call.assert_not_called()
            video.assert_not_called()

        async def local_answer(route, messages, thinking, search):
            yield {'content': 'local', 'reasoning': ''}
        with patch.object(main, 'chat_events', local_answer):  # A local model costs nothing, so it still answers.
            response = self.client.post('/api/chat', json={**self.CHAT, 'connection': 'ollama', 'model': 'qwen3.5:4b'})
            self.assertEqual(response.json()['content'], 'local')
        main.configuration.value['budget']['daily_cost_cap'] = 0  # 0: no cap.
        with patch.object(main.MultiModalConversation, 'call', return_value=chat_answer()):
            self.assertEqual(self.client.post('/api/chat', json=self.CHAT).status_code, 200)

    def test_an_estimate_over_what_is_left_is_refused(self):
        self.log.record_cost('chat', Decimal('49.5'))
        image = SimpleNamespace(status_code=200, output=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=[{'image': 'https://example.invalid/1.png'}, {'image': 'https://example.invalid/2.png'}]))]))
        with patch.object(main.MultiModalConversation, 'call', return_value=image) as call:
            response = self.client.post('/api/generate/image', json={'prompt': 'x', 'n': 3})  # 0.75 CNY
            self.assertEqual(response.status_code, 429)
            self.assertIn('预计费用 0.75 元', response.json()['detail'])
            call.assert_not_called()
            self.assertEqual(self.client.post('/api/generate/image', json={'prompt': 'x', 'n': 2}).status_code, 200)  # 0.50 CNY
        self.assertEqual(self.costs()[1:], [('image', 0.5, None)])

    def test_studio_videos_count_as_estimated_until_the_outcome_is_known(self):
        submitted = iter(['task-1', 'task-2'])
        def submit(**arguments):
            return SimpleNamespace(status_code=200, output=SimpleNamespace(task_id=next(submitted)))
        outcomes = {'task-1': SimpleNamespace(status_code=200, output=SimpleNamespace(task_status='SUCCEEDED', video_url=None),
                                              usage={'video_duration': 5}),
                    'task-2': SimpleNamespace(status_code=200, output=SimpleNamespace(task_status='FAILED', message='refused'))}
        with patch.object(main.VideoSynthesis, 'async_call', side_effect=submit), \
                patch.object(main.VideoSynthesis, 'fetch', side_effect=lambda task, api_key: outcomes[task.output.task_id]):
            for _ in range(2):  # Automatic length: estimated at 30 s of 720P, 21.60 CNY.
                self.assertEqual(self.client.post('/api/generate/video', json={'prompt': 'x', 'resolution': '720P', 'duration': -1}).status_code, 200)
            self.assertEqual(self.costs(), [('video', 21.6, 'task-1'), ('video', 21.6, 'task-2')])
            self.assertEqual(self.client.get('/api/tasks/task-1').json()['status'], 'SUCCEEDED')
            self.assertEqual(self.client.get('/api/tasks/task-2').json()['status'], 'FAILED')
        self.assertEqual(self.costs(), [('video', 3.6, 'task-1'), ('video', 0.0, 'task-2')])

    def test_embeddings_are_recorded_or_charged_to_the_agent_turn(self):
        with patch.object(main.TextEmbedding, 'call', side_effect=embeddings):
            main.get_embeddings(['a', 'b'])  # The chat page: 2,000 tokens at 0.5 CNY per million.
            self.assertEqual(self.costs(), [('embedding', 0.001, None)])
            path = self.root / 'report.txt'
            path.write_text('Revenue grew 12% in 2026, and costs fell by a third over the same year.', encoding='utf-8')
            charged = []
            with patch.object(main, 'file_store', {'doc1': {'filename': 'report.txt', 'type': 'text', 'path': path}}):
                passages = asyncio.run(main.agent_services.search_documents('revenue', ['doc1'], 3, charged.append))
        self.assertEqual([item.file_id for item in passages], ['doc1'])
        # An agent turn's search: the document's chunk and the query, charged to the turn in one amount.
        self.assertEqual(charged, [Decimal('0.001')])
        self.assertEqual(len(self.costs()), 1)


def pdf_with_pages(*lines):
    """A minimal PDF with one line of text on each page; an empty line makes a page without text."""
    kids = ' '.join(f'{4 + 2 * index} 0 R' for index in range(len(lines)))
    objects = ['<< /Type /Catalog /Pages 2 0 R >>', f'<< /Type /Pages /Kids [{kids}] /Count {len(lines)} >>',
               '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    for index, line in enumerate(lines):
        stream = f'BT /F1 12 Tf 72 720 Td ({line}) Tj ET'
        objects.append(f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> '
                       f'/Contents {5 + 2 * index} 0 R >>')
        objects.append(f'<< /Length {len(stream)} >>\nstream\n{stream}\nendstream')
    pdf, offsets = b'%PDF-1.4\n', []
    for number, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f'{number} 0 obj\n{body}\nendobj\n'.encode('latin-1')
    table = len(pdf)
    pdf += f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'.encode() + ''.join(f'{offset:010d} 00000 n \n' for offset in offsets).encode()
    return pdf + f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{table}\n%%EOF\n'.encode()


class DocumentPages(unittest.TestCase):
    """A PDF is searched page by page, so each passage knows its page and a citation can open it."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name, value in (('configuration', Configuration(self.root)), ('rag_cache', OrderedDict())):
            patcher = patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        environment = patch.dict(os.environ, {'DASHSCOPE_API_KEY': 'offline-test-key'})
        environment.start()
        self.addCleanup(environment.stop)

    def test_pdf_passages_know_their_page(self):
        path = self.root / 'report.pdf'
        path.write_bytes(pdf_with_pages('Revenue grew by 12 percent in 2026.', '', 'Costs fell by a third.'))
        self.assertEqual(main.extract_pdf_pages(path), [(1, 'Revenue grew by 12 percent in 2026.'), (3, 'Costs fell by a third.')])
        self.assertEqual(main.extract_document_text(path, '.PDF'), 'Revenue grew by 12 percent in 2026.\nCosts fell by a third.\n')
        files = {'doc1': {'filename': 'report.pdf', 'type': 'text', 'path': path}}
        with patch.object(main.TextEmbedding, 'call', side_effect=embeddings), patch.object(main, 'file_store', files):
            passages = asyncio.run(main.agent_services.search_documents('costs', ['doc1'], 5, lambda amount: None))
        self.assertEqual(sorted((item.page, item.text) for item in passages),
                         [(1, 'Revenue grew by 12 percent in 2026.'), (3, 'Costs fell by a third.')])

    def test_a_pdf_that_cannot_be_read_has_no_pages(self):
        path = self.root / 'broken.pdf'
        path.write_bytes(b'not a pdf')
        self.assertEqual(main.extract_pdf_pages(path), [])
        self.assertEqual(main.extract_document_text(path, '.pdf'), '')


if __name__ == '__main__':
    unittest.main()
