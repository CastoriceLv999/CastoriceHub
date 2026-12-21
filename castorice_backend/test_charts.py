"""Offline tests for the chart tool (agent/charts.py): checks on the data, the chart artifact, what the
model gets back, and the stored chart.

The model is the fake DashScope server from test_dashscope_responses.py, so no network or API quota is used.
"""
import base64
import json
import unittest

from pydantic import ValidationError

from agent.charts import CHART_TOOL, CHART_URI_PREFIX, CreateChart
from agent.engine import Turn
from agent.tools import BUILTIN_TOOLS, ToolRegistry
from storage import AgentLog, Database
from test_agent_engine import answer, call, collect, kinds, of, outputs
from test_dashscope_responses import FakeDashScope

REVENUE = {'chart_type': 'bar', 'title': '营收', 'categories': ['2024', '2025'],
           'series': [{'name': '营收', 'values': [10, 12.5]}], 'unit': '亿元'}


def decode(uri):
    if not uri.startswith(CHART_URI_PREFIX):
        raise AssertionError(f'not a chart URI: {uri[:40]}')
    return json.loads(base64.b64decode(uri[len(CHART_URI_PREFIX):]).decode('utf-8'))


def chart(**changes):
    return CreateChart.model_validate({**REVENUE, **changes})


class ChartArgumentTests(unittest.TestCase):
    def test_every_series_has_one_value_per_category(self):
        with self.assertRaises(ValidationError) as caught:
            chart(series=[{'name': '营收', 'values': [10]}])
        self.assertIn('has 1 values but there are 2 categories', str(caught.exception))
        self.assertEqual(chart(series=[{'name': '营收', 'values': [None, 3]}]).series[0].values, [None, 3.0])

    def test_a_share_chart_is_one_series_of_parts(self):
        share = {'chart_type': 'share', 'title': 'Market share', 'categories': ['A', 'B']}
        for series, message in (
                ([{'name': 'x', 'values': [1, 2]}, {'name': 'y', 'values': [1, 2]}], 'exactly one series'),
                ([{'name': 'x', 'values': [3, -1]}], 'zero or more'),
                ([{'name': 'x', 'values': [3, None]}], 'zero or more'),
                ([{'name': 'x', 'values': [0, 0]}], 'add up to zero')):
            with self.subTest(message), self.assertRaises(ValidationError) as caught:
                chart(**share, series=series)
            self.assertIn(message, str(caught.exception))
        self.assertEqual(chart(**share, series=[{'name': 'x', 'values': [3, 0]}]).chart_type, 'share')

    def test_numbers_and_sizes_have_limits(self):
        for values in ([float('nan'), 1], [float('inf'), 1], [None, None], [2e15, 1]):
            with self.subTest(values), self.assertRaises(ValidationError):
                chart(series=[{'name': 'x', 'values': values}])
        years = [str(year) for year in range(1990, 2031)]
        with self.assertRaises(ValidationError) as caught:
            chart(categories=years, series=[{'name': 'x', 'values': [1] * len(years)}])
        self.assertIn('at most 40 categories', str(caught.exception))
        self.assertEqual(len(chart(chart_type='line', categories=years, series=[{'name': 'x', 'values': [1] * len(years)}]).categories), 41)
        with self.assertRaises(ValidationError):
            chart(series=[{'name': str(index), 'values': [1, 2]} for index in range(9)])

    def test_long_labels_are_shortened_instead_of_rejected(self):
        drawn = chart(categories=['  a  very\nlong ' + 'x' * 60, '2025'], unit='u' * 30)
        self.assertEqual(len(drawn.categories[0]), 40)
        self.assertTrue(drawn.categories[0].startswith('a very long x'))
        self.assertTrue(drawn.categories[0].endswith('…'))
        self.assertEqual(len(drawn.unit), 16)
        with self.assertRaises(ValidationError):
            chart(title='   ')


class ChartTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_chart_reaches_the_user_as_an_artifact(self):
        fake = FakeDashScope(call('call_1', REVENUE, name='create_chart'), answer('营收从 10 亿元增长到 12.5 亿元。'))
        tools = ToolRegistry([*BUILTIN_TOOLS, CHART_TOOL]).select(['create_chart'])
        events = await collect(Turn(fake.model(), '画出营收', tools=tools))

        self.assertEqual(kinds(events), ['message.start', 'step.start', 'artifact', 'step.end', 'text.delta', 'usage', 'message.end'])
        self.assertEqual(events[1].label, '正在绘制图表')
        artifact = events[2]
        self.assertEqual((artifact.kind, artifact.title), ('chart', '营收'))
        self.assertEqual(decode(artifact.uri), {
            'version': 1, 'chart_type': 'bar', 'title': '营收', 'categories': ['2024', '2025'],
            'series': [{'name': '营收', 'values': [10.0, 12.5]}], 'unit': '亿元', 'caption': ''})
        end = events[3]
        self.assertEqual((end.status, end.summary, end.artifacts), ('completed', '已绘制图表：营收', ['a1']))
        # The model learns that the chart is shown, without the data URI.
        returned = outputs(fake.requests[1])[0]['output']
        self.assertIn('shown_to_user', returned)
        self.assertNotIn(CHART_URI_PREFIX, returned)
        self.assertEqual(events[-1].status, 'completed')

    async def test_data_that_does_not_fit_goes_back_to_the_model(self):
        mismatched = {**REVENUE, 'series': [{'name': '营收', 'values': [10]}]}
        fake = FakeDashScope(call('call_1', mismatched, name='create_chart'), call('call_2', REVENUE, name='create_chart'),
                             answer('Done.'))
        events = await collect(Turn(fake.model(), 'Chart the revenue', lang='en-US', tools=[CHART_TOOL]))
        self.assertEqual([end.status for end in of(events, 'step.end')], ['failed', 'completed'])
        retry = json.dumps(fake.requests[1]['body']['input'], ensure_ascii=False)
        self.assertIn('has 1 values but there are 2 categories', retry)
        self.assertEqual([item.kind for item in of(events, 'artifact')], ['chart'])
        self.assertEqual(of(events, 'step.end')[1].summary, 'Chart drawn: 营收')

    async def test_the_stored_conversation_keeps_the_chart(self):
        database = Database(':memory:')
        self.addCleanup(database.close)
        log = AgentLog(database)
        fake = FakeDashScope(call('call_1', REVENUE, name='create_chart'), answer('Here it is.'))
        turn = Turn(fake.model(), '画出营收', tools=[CHART_TOOL])
        record = log.start_turn(conversation_id='conv_1', message_id=turn.message_id, prompt='画出营收')
        try:
            await collect(turn, record.record)
        finally:
            record.close()
        stored = log.conversation('conv_1')['messages'][1]['artifacts'][0]
        self.assertEqual((stored['kind'], stored['title']), ('chart', '营收'))
        self.assertEqual(decode(stored['uri'])['series'][0]['values'], [10.0, 12.5])

    def test_the_chart_tool_is_offered_by_default(self):
        registry = ToolRegistry([*BUILTIN_TOOLS, CHART_TOOL])
        self.assertIn('create_chart', [tool.name for tool in registry.select(None)])
        self.assertEqual((CHART_TOOL.risk, CHART_TOOL.approval), ('local', 'auto'))


if __name__ == '__main__':
    unittest.main()
