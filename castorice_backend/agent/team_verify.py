"""Small offline checks on text already supplied in this turn. No code evaluation or I/O."""

from __future__ import annotations

import ast
from fractions import Fraction
import json
import re
import operator

_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_LIMIT = 32000


def _calc(expr):
    if (
        len(expr) > 144
        or not re.fullmatch(r"[\d.() +*/\-]+", expr, re.ASCII)
        or re.search(r"\d{19}|\*\*|//|--", expr)
        or expr.count("(") > 8
        or not re.search(r"\d\s*[+\-*/]", expr)
    ):
        return None

    def value(node, depth=0):
        if depth > 12:
            raise ValueError
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return Fraction(ast.get_source_segment(expr, node))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            return (-1 if isinstance(node.op, ast.USub) else 1) * value(
                node.operand, depth + 1
            )
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](
                value(node.left, depth + 1), value(node.right, depth + 1)
            )
        raise ValueError

    try:
        return value(ast.parse(expr.strip(), mode="eval").body)
    except (SyntaxError, ArithmeticError, RecursionError, ValueError, TypeError):
        return None


def _result(value):
    if value is None:
        return None
    if value.denominator == 1:
        return str(value.numerator)
    for n in range(1, 11):
        if (10**n) % value.denominator == 0:
            y = str(abs(value.numerator) * 10**n // value.denominator).zfill(n + 1)
            return ("-" if value < 0 else "") + y[:-n] + "." + y[-n:]
    return None


def arithmetic_target(question):
    """Only return a checkable target for a whole unambiguous, single-result request."""
    if not isinstance(question, str) or len(question) > 260:
        return None
    q = question.strip().translate(str.maketrans("×÷−＋－＝", "*/-+-="))
    q = re.sub(
        r"[\s，,。.！!？?；;]*((?:请)?(?:只|仅)(?:需|需要)?(?:返回|说出|输出|回复|给出)(?:一个)?(?:阿拉伯)?(?:整数|数字|结果|答案|数值)(?:[，, ]*不要解释)?|(?:answer|return|output) (?:only |just )?(?:a |the )?(?:number|integer|answer)(?: only)?)\s*[。.！!？?]*$",
        "",
        q,
        flags=re.I,
    )
    q = q.strip(" ，,。！!？?；;")
    q = re.sub(
        r"^(?:请|帮我|请帮我)?(?:计算一下|计算|算一下|求值|求|算出|what is|calculate|evaluate)?[\s:：]*",
        "",
        q,
        flags=re.I,
    )
    q = re.sub(r"[\s=]*(?:等于几|等于多少|是多少|得几|是多少呢)?\s*$", "", q)
    if re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", q):
        return None
    val = _result(
        _calc(
            q.replace("加上", "+")
            .replace("减去", "-")
            .replace("乘以", "*")
            .replace("除以", "/")
        )
    )
    if val is not None:
        return val
    # Require exactly one initial count, one change and a matching item unit.
    # Avoid assumptions about prices, percentages, time, exclusions and scaling.
    if re.search(
        r"每|各|一半|折|打算|计划|预计|如果|至少|大约|以上|以下|没|不|未|负|还要|[+*/%.-]",
        q,
    ):
        return None
    m = re.fullmatch(
        r"[^\d，。；\n]{0,34}?(?:共有|原有|原来有|有|起初|库存为|现有|初始|存有)\s*(\d{1,12})\s*([件本个支块张袋箱台辆人颗只瓶套盒根枚把册份页朵条元])"
        r"[^\d，,。；\n]{0,12}[，,。；\s]*(?:又|已|随后|其中|再)?"
        r"(卖出|卖掉|售出|用掉|用去|移走|送出|送掉|借出|减少|发出|取走|拿走|买入|增加|收到|补充|购入|添入|放入|运入|进货)"
        r"(?:了)?\s*(\d{1,12})\s*\2(?:后|以后)?[，,。；\s]*(?:现在|此时|目前)?"
        r"(还剩|剩余|剩下|还有|共有|总共|一共有)(?:下)?(?:多少|几)\s*(?:\2)?(?:[\u4e00-\u9fff]{0,8})?",
        q,
    )
    if not m:
        return None
    a, b = int(m[1]), int(m[4])
    y = (
        a + b
        if m[3]
        in {"买入", "增加", "收到", "补充", "购入", "添入", "放入", "运入", "进货"}
        else a - b
    )
    return str(y) if y >= 0 else None


def _unique(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError
        out[k] = v
    return out


def _json(value):
    def bad(_):
        raise ValueError

    def real(raw):
        if len(raw) > 80 or not -1e308 <= float(raw) <= 1e308:
            raise ValueError
        return float(raw)

    return json.loads(
        value, object_pairs_hook=_unique, parse_constant=bad, parse_float=real
    )


def _report(kind, ok, detail, count=1, answer=None):
    result = dict(
        kind=kind, status="passed" if ok else "failed", detail=detail, count=count
    )
    if answer is not None:
        result["answer"] = answer
    return result


def verify_text(question, answer, kind="auto"):
    """Check math, JSON syntax, or a labelled pair of texts. Unknowns stay unknown."""
    if (
        not isinstance(question, str)
        or not isinstance(answer, str)
        or max(len(question), len(answer)) > _LIMIT
    ):
        return None
    if kind in ("math", "auto"):
        exact = arithmetic_target(question)
        if exact is not None:
            # Do not silently assign a number to a prose explanation.
            number = answer.strip()
            same = False
            if re.fullmatch(r"[-+]?\d{1,72}(?:\.\d{1,20})?", number):
                same = Fraction(exact) == Fraction(number)
            return _report(
                "math",
                same,
                "算式与答案一致" if same else "已独立复算，请核对答案与格式",
                answer=exact,
            )
    if kind in ("json", "auto") and re.search(r"\bjson\b|JSON", question, re.I):
        source = question.strip()
        explicit = re.fullmatch(
            r"(?:验证|检查|校验)\s*JSON\s*[:：]\s*(.+)", source, re.I | re.S
        )
        generated = bool(
            re.search(
                r"(?:只|仅|必须|请)?(?:返回|输出|生成|提供)[^。；\n]{0,15}JSON|(?:return|provide|generate|output) (?:only )?(?:valid )?JSON",
                source,
                re.I,
            )
        )
        if not (explicit or generated or kind == "json"):
            return None
        # Schema, grounding and semantic equality are outside syntax validation.
        try:
            _json(explicit[1] if explicit else answer)
            return _report("json", True, "JSON 语法与键唯一性已核对")
        except (SyntaxError, ValueError, OverflowError, RecursionError):
            return _report("json", False, "JSON 格式错误或包含重复键")
    if kind in ("text", "auto"):
        if not re.search(
            r"比较|核对|差异|比对|对比|相同|一致|compare|diff", question, re.I
        ):
            return None
        m = re.fullmatch(
            r"[^\n]{0,180}\n(?:A|原文|文本一|旧版)[:：] ?(.+?)\n(?:B|修订版|文本二|新版)[:：] ?(.+)",
            question,
            re.S,
        )
        if not m:
            return None
        a, b = m.groups()
        if re.search(r"\n(?:A|B|原文|旧版|新版|文本一|文本二|修订版)[:：]", a + b):
            return None
        if a == b:
            return _report("text", True, "两段原文逐字符完全一致", len(a))
        pos = next(
            (i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b))
        )
        return _report(
            "text",
            True,
            f"逐字符比对完成，首个差异在第 {pos + 1} 个字符",
            max(len(a), len(b)),
        )
    return None
