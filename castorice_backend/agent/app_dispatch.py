"""Policy boundary for the independent application transport. All grants are exact method names."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, TYPE_CHECKING

if TYPE_CHECKING:
    from .native_reviews import Review

from fastapi import HTTPException
from pydantic import Field

from . import host_tools, common_access as common
from .coding import CodingRequest
from .team_request import TeamOptions
from .capabilities import APP_ACTIONS, SETUP_GRANT, hub_review
from .mcp_tools import MCPTool
from .md_protocol import StrictBody
from .planning import cloud_inference, validate_local
from .tool_catalog import catalog


class AppDecision(StrictBody):
    approved: bool
    target_index: int | None = Field(default=None, ge=0, strict=True)


def approval_rows(active):
    return [dict(request_id=key, client_id=job.policy.client_id, pairing_id=job.policy.pairing_id, approval_id=approval_id,
                 tool=event.tool, summary=event.arguments_summary, targets=event.targets or [],
                 native_only=bool(job.policy.popup and job.policy.popup.provisional))
            for key, job in active.items() if job.policy
            for approval_id, event in job.reviews.items()]


def dependencies(name):
    return ['mcp_read'] if name in ('mcp_refresh', 'mcp_click') else []


def app_catalog(center, route):
    grants = set(center.application_tools())
    snapshot = center.resolve(route, 'paired', grants=grants)
    rows = snapshot.public('zh-CN')
    for row in rows:
        name = row['name']
        if hub_review(name):
            row.update(review_at='hub', confirmation='each')
            row['requires'] = sorted(set(row['requires'] + dependencies(name)))
            row['assignable'] = (row['available'] or
                                 (name.startswith('mcp_') and row['reason'] in ('runtime_missing', 'disabled')))
    rows.append(dict(name=SETUP_GRANT, title='申请安装已授权的内置 MCP', requires=[], review_at='hub',
                     available=validate_local(route) and not route.get('offline')))
    rows.append(dict(name=common.DEFAULTS, title='自动模式未指定工具时使用常用权限', requires=[],
                     available=True, policy=True))
    return rows + host_tools.settings_rows(route)


def check_app_grants(center, names, host_grants, legacy_check):
    allowed = center.application_tools()
    if len(names) != len(set(names)) or not set(names) <= set(allowed) | host_grants | {SETUP_GRANT, common.DEFAULTS}:
        raise HTTPException(422, '应用请求了未知或重复的工具权限')
    legacy_check([n for n in names if n in center.md_catalog or n in host_grants])
    for name in names:
        if name in allowed and not (set(allowed[name].requires) | set(dependencies(name))) <= set(names):
            raise HTTPException(422, '请同时选择需要的依赖工具')


@dataclass(frozen=True)
class AppPolicy:
    client_id: str
    pairing_id: str
    auto: bool
    requested: frozenset[str]
    setup: bool
    current: Callable[[], bool]
    notice: common.Notice | None = None
    direct_app: str = ''
    popup: Review | None = None
    proposals: bool = False
    bili_proposal: bool = False
    media_tools: tuple[str, ...] = ()
    request_access: bool = False
    granted: frozenset[str] = frozenset()
    coding: CodingRequest | None = None
    coding_owner: str = ""
    team: TeamOptions | None = None

    @staticmethod
    def describe(snapshot, route, grants):
        routing = route.get('routing') or {}
        enabled = bool(validate_local(route) and route.get('mode') and routing.get('enabled') is True)
        intents = () if route.get('offline') or not enabled else catalog(
            snapshot, 'zh-CN', auto_mcp=routing.get('mcp') is True)
        ordinary = [t.name for t in snapshot.registry if not isinstance(t, MCPTool)
                    and (t.default or t.name in APP_ACTIONS) and not t.native]
        auto = sorted(set(ordinary) | {i.name for i in intents})
        return {'version': 1, 'coding': 1, 'adaptive_team': 1, 'efficient_team': 1, 'team_work': int(bool(validate_local(route) or cloud_inference(route))), 'auto_tools': auto,
                'common_tools': [name for name in common.COMMON if name in auto],
                'common_defaults': common.DEFAULTS in grants,
                'semantic': enabled, 'mcp_setup': bool(SETUP_GRANT in grants and intents),
                'intent_catalog': [i.public() for i in intents],
                'languages': snapshot.languages() if 'run_host_code' in snapshot.available else []}
