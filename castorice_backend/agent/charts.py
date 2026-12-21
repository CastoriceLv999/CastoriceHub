"""The chart tool: the model passes numbers it already has and the Agent page draws them.

`create_chart` draws nothing here. It checks the data and returns it as a `chart` artifact whose URI
holds the chart as JSON (`data:application/json;base64,...`), so the card needs no file and stays
in the stored conversation. The Agent page draws it (castorice_vue/src/components/ChartCard.vue).

The model gets back a short confirmation, not the URI. Like tools.py, this module does not import
Pydantic AI.
"""
from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, FiniteFloat, ValidationError, model_validator

from .text import text
from .tools import Media, Rendered, ToolContext, ToolSpec

CHART_VERSION = 1
CHART_URI_PREFIX = 'data:application/json;base64,'
MAX_SERIES = 8
"""The palette has eight series colors; more series would repeat a color."""
MAX_POINTS = {'bar': 40, 'line': 120, 'share': 20}
MAX_VALUE = 1e15


def _clipped(limit: int):
    """Trims a label and shortens it to `limit` characters instead of rejecting the chart."""

    def clip(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        value = ' '.join(value.split())
        return value if len(value) <= limit else value[: limit - 1] + '…'

    return BeforeValidator(clip)


Label = Annotated[str, _clipped(40)]


class ChartSeries(BaseModel):
    name: Label = Field(description='What this series measures, such as "Revenue" or "2025".')
    values: list[FiniteFloat | None] = Field(
        min_length=1, max_length=max(MAX_POINTS.values()),
        description='One number per category, in the same order. null where a value is unknown.')


class CreateChart(BaseModel):
    chart_type: Literal['bar', 'line', 'share'] = Field(default='bar', description=(
        'bar: compare amounts across categories. line: change over an ordered sequence such as dates. '
        'share: how one whole splits into parts, instead of a pie chart: one series, no negative or missing values.'))
    title: Annotated[str, _clipped(80)] = Field(min_length=1, description='What the chart shows, in the user\'s language.')
    categories: list[Label] = Field(min_length=1, max_length=max(MAX_POINTS.values()), description=(
        'The labels along the axis: dates in order for line, part names for share. At most 40 for bar, '
        '120 for line and 20 for share. For share, list the largest part first unless the parts have a natural order.'))
    series: list[ChartSeries] = Field(min_length=1, max_length=MAX_SERIES,
                                      description='One entry per thing measured; at most 8.')
    unit: Annotated[str, _clipped(16)] = Field(default='', description='The unit of every value, such as "%", "亿元" or "USD".')
    caption: Annotated[str, _clipped(300)] = Field(default='', description='Where the numbers come from, or a short note.')

    @model_validator(mode='after')
    def _check(self) -> CreateChart:
        count = len(self.categories)
        for series in self.series:
            if len(series.values) != count:
                raise ValueError(f'series "{series.name}" has {len(series.values)} values but there are {count} categories; '
                                 'give exactly one value per category, using null for an unknown value')
            if any(value is not None and abs(value) > MAX_VALUE for value in series.values):
                raise ValueError(f'series "{series.name}" has a value beyond ±{MAX_VALUE:g}; change the unit instead')
        if count > MAX_POINTS[self.chart_type]:
            raise ValueError(f'a {self.chart_type} chart takes at most {MAX_POINTS[self.chart_type]} categories, not {count}; '
                             'keep the most important ones or use a line chart for a long sequence')
        if all(value is None for series in self.series for value in series.values):
            raise ValueError('every value is null; a chart needs at least one number')
        if self.chart_type == 'share':
            if len(self.series) != 1:
                raise ValueError('a share chart takes exactly one series; use a bar chart to compare several')
            values = self.series[0].values
            if any(value is None or value < 0 for value in values):
                raise ValueError('a share chart needs a value of zero or more for every part; use a bar chart otherwise')
            if not sum(value for value in values if value is not None) > 0:
                raise ValueError('the parts of a share chart add up to zero')
        return self


def chart_spec(chart: CreateChart) -> dict[str, Any]:
    """The JSON the Agent page draws (version 1)."""
    return {'version': CHART_VERSION, **chart.model_dump(mode='json')}


def chart_uri(spec: Mapping[str, Any]) -> str:
    data = json.dumps(spec, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return CHART_URI_PREFIX + base64.b64encode(data).decode('ascii')


async def create_chart(context: ToolContext, args: CreateChart) -> dict[str, Any]:
    """What the model gets back; the chart itself reaches the user as an artifact."""
    return {'shown_to_user': True, 'title': args.title, 'chart_type': args.chart_type,
            'categories': len(args.categories), 'series': [series.name for series in args.series]}


def render_chart(output: Any, arguments: Mapping[str, Any], lang: str) -> Rendered:
    try:
        chart = CreateChart.model_validate(arguments)
    except ValidationError:  # Not reached after a successful call: the engine validated these arguments.
        return Rendered(text(lang, 'step.done'), output=output)
    return Rendered(text(lang, 'chart.done', title=chart.title),
                    media=(Media('chart', uri=chart_uri(chart_spec(chart)), title=chart.title),), output=output)


CHART_TOOL = ToolSpec(
    'create_chart', {'zh-CN': '正在绘制图表', 'en-US': 'Drawing a chart'}, {'zh-CN': '图表绘制', 'en-US': 'Chart'},
    risk='local',
    description=('Show the user a chart of numbers you already have: from the user, a document, a web page, code output '
                 'or your own calculation. Never invent or estimate numbers to fill a chart. The chart appears with '
                 'your answer automatically; describe what it shows instead of repeating every number.'),
    parameters=CreateChart, handler=create_chart, render=render_chart, timeout=10.0)
