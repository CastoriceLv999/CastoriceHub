"""Data-only checks for the paired, user-approved Monty sandbox.

The test worker supplies arguments, never executable tests. Expectations are
hypotheses. A disagreement can trigger review, but is not a process failure.
"""

from __future__ import annotations

import ast
import json
import keyword
import math
import re
from dataclasses import dataclass

_MAX_CASES = 6
_UNKNOWN = object()
_CALL = re.compile(
    r"(?<![A-Za-z0-9_.])([A-Za-z][A-Za-z0-9_]{0,60})\s*\(([^()\n]{0,2000})\)"
)
_DECLARATION = re.compile(r"(?:\bdef|\bfunction|函数)\s*[\x60‘“]?\s*$", re.I)
_ONLY = re.compile(
    r"(?:只|仅)(?:需|需要)?(?:打印|输出)(?:一行|一个数|一个整数|[^。；，、\n]{0,80}(?:总数|总额|合计|的\w?数)(?=[。，；！\n]|$))"
    r"|(?:print|output) (?:only |just )?(?:a )?(?:single|one) (?:line|integer|number)\b",
    re.I,
)
_UNCHANGED = re.compile(
    r"原样|原封不动|(?:仅|只)(?:需|需要)?运行|不改动|不要(?:修改|改动)|不加测试"
    r"|as[- ]is|without (?:changes|tests)|do not (?:edit|modify|change)|only run|run only",
    re.I,
)
_REQUEST = re.compile(
    r"(?:函数|实现|编写|重构|修复|定义|\bfunction|\bimplement|\bdefine|\brefactor|\bfix)"
    r"(?:\s+(?:called|named))?\s*[:：]?\s*[\x60‘“]?\s*$",
    re.I,
)
_PARSE_ERRORS = (ValueError, TypeError, SyntaxError, OverflowError, RecursionError)


@dataclass(frozen=True)
class Example:
    args: list
    expected: object = _UNKNOWN


@dataclass(frozen=True)
class Contract:
    name: str
    cases: tuple[Example, ...]


def _plain(value, depth=0):
    if depth > 4:
        return False
    if type(value) is str:
        return len(value) <= 120 and value.isprintable()
    if type(value) is list:
        return len(value) <= 20 and all(_plain(v, depth + 1) for v in value)
    return value is None or (
        type(value) in (int, float, bool) and abs(value) < 1e13 and math.isfinite(value)
    )


def _signature(question):
    """Infer arity and literal argument shapes only from the user's own text."""
    calls = [m for m in _CALL.finditer(question) if not keyword.iskeyword(m[1])]
    if not calls:
        return None
    primary = next(
        (
            m
            for m in calls
            if _DECLARATION.search(question[max(0, m.start() - 24) : m.start()])
        ),
        calls[0],
    )
    name, count = primary[1], None
    if name in ("print", "repr", "len", "eval", "exec"):
        return None
    for m in calls:
        if m[1] != name:
            continue
        try:
            call = ast.parse(f"f({m[2]})", mode="eval").body
            if not isinstance(call, ast.Call) or call.keywords or len(call.args) > 5:
                continue
            if count is None:
                count = len(call.args)
            sample = [ast.literal_eval(v) for v in call.args]
            if len(sample) == count and _plain(sample):
                return name, count, sample
        except _PARSE_ERRORS:
            continue
    return (name, count, None) if count is not None else None


def signature_hint(question):
    """Shape-only hint: do not copy untrusted strings into an instruction."""

    def shape(v):
        if type(v) is list:
            return [shape(e) for e in v[:3]]
        return {str: "text", int: 1, float: 1.0, bool: True}.get(type(v))

    sig = _signature(question)
    if not sig:
        return ""
    name, count, sample = sig
    hint = f'function="{name}". Each args array must contain {count} positional argument(s).'
    if sample is not None:
        hint += " Example argument shape: " + json.dumps(
            [shape(v) for v in sample], separators=(",", ":")
        )
    return hint


def _matches(value, sample):
    if type(sample) is not type(value):
        return False
    if type(sample) is list and sample:
        return all(any(_matches(v, x) for x in sample) for v in value)
    return True


def _normalize(args, count, sample):
    # Only undo a redundant wrapper or restore a missing wrapper if the
    # user's literal call disambiguates the shape. Never convert scalar types.
    if not _plain(args):
        return None
    candidates = [args]
    if sample is not None and count == 1:
        candidates.append([args])
        if type(args) is list and len(args) == 1 and type(args[0]) is list:
            candidates.append(args[0])
    for values in candidates:
        if type(values) is list and len(values) == count and _plain(values):
            if sample is None or all(_matches(v, s) for v, s in zip(values, sample)):
                return values
    return None


def _rows(raw, name):
    text = raw.strip()[:16384]
    decoder = json.JSONDecoder()
    try:
        root, _ = decoder.raw_decode(text, text.index("{"))
    except _PARSE_ERRORS:
        # A single incomplete row should not destroy all the other cases.
        # Recover only complete JSON objects in the named cases array.
        start = re.search(
            r'\{\s*"function"\s*:\s*"([A-Za-z0-9_]+)"\s*,\s*"cases"\s*:\s*\[', text
        )
        if not start or start[1] != name or text.count('"function"') != 1:
            return
        for match in re.compile(r'\{\s*"(?:args|expected)"\s*:').finditer(
            text, start.end()
        ):
            try:
                case, _ = decoder.raw_decode(text, match.start())
            except _PARSE_ERRORS:
                continue
            yield case
        return
    if (
        isinstance(root, dict)
        and root.get("function") == name
        and isinstance(root.get("cases"), list)
    ):
        yield from root["cases"]


def _equal(a, b):
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    return a == b


def contract(raw, question):
    if not isinstance(raw, str) or _UNCHANGED.search(question):
        return None
    sig = _signature(question)
    if not sig:
        return None
    name, count, sample = sig
    cases = {}
    size = 0
    for row in _rows(raw, name):
        if not isinstance(row, dict) or "args" not in row:
            continue
        args = _normalize(row["args"], count, sample)
        expected = row.get("expected", _UNKNOWN)
        if args is None or (expected is not _UNKNOWN and not _plain(expected)):
            continue
        key = repr(args)
        if key in cases:
            if not _equal(cases[key].expected, expected):
                cases[key] = Example(args)
            continue
        if len(key) + size > 2000:
            continue
        cases[key] = Example(args, expected)
        size += len(key)
        if len(cases) == _MAX_CASES:
            break
    return Contract(name, tuple(cases.values())) if cases else None


def _defined(code, name):
    try:
        return any(
            isinstance(node, ast.FunctionDef) and node.name == name
            for node in ast.parse(code).body
        )
    except _PARSE_ERRORS:
        return False


def _trailer(pair):
    # Monty reports the final expression separately from stdout. No test
    # expectation appears in the program. Only validated Python literals and
    # the original requested function name are substituted.
    inputs = [case.args for case in pair.cases]
    return f"""

# Castorice: independent checks
_castorice_print = print
print = lambda *_args, **_kwargs: None
_castorice_checks = []
for _castorice_args in {inputs!r}:
    try:
        _castorice_value = repr({pair.name}(*_castorice_args))
        _castorice_checks.append(_castorice_value if len(_castorice_value) <= 1024 else None)
    except Exception:
        _castorice_checks.append(None)
print = _castorice_print
_castorice_checks
"""


def with_tests(pair, arguments):
    code = arguments.get("code")
    if not pair or not isinstance(code, str) or not _defined(code, pair.name):
        return arguments
    trailer = _trailer(pair)
    if code.endswith(trailer) or len(code) + len(trailer) > 12000:
        return arguments
    return {**arguments, "code": code + trailer}


def strip_checks(pair, code):
    """Discard only the exact generated suffix, preserving user literals and comments."""
    if not pair or not isinstance(code, str):
        return code
    return code.removesuffix(_trailer(pair))


def _results(pair, raw, stats):
    if not isinstance(raw, str) or len(raw) > 16384:
        return
    try:
        values = ast.literal_eval(raw)
    except _PARSE_ERRORS:
        return
    if type(values) is not list or len(values) != len(pair.cases):
        return
    for case, value in zip(pair.cases, values):
        if type(value) is not str or len(value) > 1024:
            continue
        try:
            actual = ast.literal_eval(value)
        except _PARSE_ERRORS:
            continue
        if not _plain(actual):
            continue
        stats["checked"] += 1
        if case.expected is not _UNKNOWN:
            stats["compared"] += 1
            if not _equal(actual, case.expected):
                stats["conflicts"] += 1
    stats["missing"] = stats["checked"] != len(pair.cases)


def verify_output(session, output, code):
    """Keep the probe values local and discard them before rendering or export."""
    pair = session.contract
    stats = session.probe = dict(checked=0, compared=0, conflicts=0, missing=True)
    if not isinstance(output, dict) or not isinstance(code, str):
        return output
    if pair and code.endswith(_trailer(pair)):
        output = output.copy()
        raw = output.pop("result", "")
        if output.get("status") == "ok":
            _results(pair, raw, stats)
    if output.get("status") != "ok" or _UNCHANGED.search(session.question):
        return output
    name = (
        pair.name
        if pair
        else next(
            (
                m[1]
                for m in _CALL.finditer(session.question)
                if not keyword.iskeyword(m[1])
                and _REQUEST.search(
                    session.question[max(0, m.start() - 60) : m.start()]
                )
            ),
            None,
        )
    )
    if name and not _defined(code, name):
        message = (
            f"未定义要求的顶层函数 {name}。请保留函数接口并重新运行。"
            if session.lang == "zh-CN"
            else f"Define the requested top-level function {name} and rerun."
        )
    elif (
        _ONLY.search(session.question)
        and len(output.get("stdout", "").splitlines()) != 1
    ):
        message = (
            "输出校验失败。程序应只打印一行结果，请移除额外的测试输出。"
            if session.lang == "zh-CN"
            else "Output check failed. Print one result line only. Remove debug prints."
        )
    else:
        return output
    return {**output, "validation_error": message, "result": message}
