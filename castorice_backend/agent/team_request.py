"""Per-turn coordination is independent from host tool permissions."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TeamOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    version: int = Field(ge=1, le=1)
    mode: Literal["on", "auto", "off"]
    max_members: int = Field(default=4, ge=2, le=4)
    max_calls: int = Field(default=8, ge=4, le=12)
    max_tokens: int = Field(default=8192, ge=2048, le=32768)
    concurrency: int = Field(default=2, ge=1, le=2)

    def disclosure(self, lang: str) -> str:
        if lang == "zh-CN":
            return (
                f"本轮团队上限为 {self.max_members} 位成员，同时最多 {self.concurrency} 位。"
                f"模型最多请求 {self.max_calls} 次，共输出至多 {self.max_tokens} Token。"
                "输入另计。本机运行与诊断回传仍需单独确认。"
            )
        return (
            f"Up to {self.max_members} members, {self.concurrency} in parallel, "
            f"{self.max_calls} requests and {self.max_tokens} output tokens. Input is billed separately. "
            "Local execution and diagnostic transfers have separate reviews."
        )


def member_count(options: TeamOptions, prompt: str, coding: bool, calls: int) -> int:
    """Bound fan-out before any paid work. Small automatic turns use one ordinary response."""
    if options.mode == "auto" and re.search(
        r"不要(?:拆分|协作|分工|组队|并发|并行)|独自完成|取消团队|单人完成|撤销|无需协作|团队协作是什么|什么是多\s*agent|do not delegate|undo ",
        prompt,
        re.I,
    ):
        return 0
    # Admission is a ceiling only. The coordinator decides how much of it to use.
    if (
        options.mode == "auto"
        and not coding
        and re.fullmatch(
            r"(?:你好|嗨|谢谢|hello|hi|thanks)[!！。 .]*", prompt.strip(), re.I
        )
    ):
        return 0
    # Reserve a planning call and (for analysis) room for synthesis.
    ceiling = min(
        options.max_members,
        calls - (1 if coding else 2),
        max(2, options.max_tokens // 1024),
    )
    return max(0, ceiling) if ceiling >= 2 else 0
