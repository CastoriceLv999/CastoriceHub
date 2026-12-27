"""Bounded comparison of explicitly paired, inline key/value records. No files or model-supplied tables."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

# IDs are opaque; leading zeroes, case and punctuation are significant.
_KEY = r'[\w][\w./-]{0,47}'
_CELL = re.compile(rf'({_KEY})[ \t]*[=＝][ \t]*([+-]?[0-9]{{1,18}}(?:\.[0-9]{{1,12}})?)')
_LABEL = re.compile(r'([^:=：＝]{1,256})[:：](.*)')
_DIVIDER = re.compile(r'[。；;|](?=[^=:：＝；;|。]{1,256}[:：])')
_PREFIX = re.compile(r'(?:以|(?:start|begin)(?:s|ning)? with)\s*["“‘「\x60\']([^"”’」\x60\'\n]{1,48})["”’」\x60\']',re.I)
_VALUE = re.compile(r'(?:同号|同键|对应|件数|数量|数值|值|金额|数字|库存).{0,12}(?:不符|不同|不一致|不相?等|有差异|相异)|'
                    r'(?:value|amount|count|quantit)\w*\s+(?:differ|mismatch|disagree)|(?:changed|unequal) values?', re.I)
_ONE_SIDE = re.compile(r'(?:只|仅)(?:在|出现于|出现在|有).{0,6}(?:一份|一边|一侧|一张|一个表|单边|单侧)|缺失|缺项|单侧出现|'
                       r'(?:only (?:in|on) one|one[- ]sided|missing (?:(?:on|in) one|keys?|ids?)|unmatched)', re.I)
_KEY_REQUEST = re.compile(r'(?:异常|差异|不同|不一致|不匹配|有变动).{0,8}(?:编号|单号|标识|编码|键|ID)|'
                          r'(?:mismatched|different|discrepant|affected|anomalous) (?:keys?|ids?|codes?)',re.I)
_EXCEPTIONS = re.compile(r'阈值|容差|误差|阀值|忽略大小写|不考虑|无需核对|不算|只取|仅取|不区分大小写|只看|只比较|仅比较|仅统计|不计|排除|'
                         r'百分比|大于|小于|超过|不含|最多|仅限|不包括|保留前|排前|前[0-9一二三四五六七八九十]+个|\d\s{0,8}以[上下]|按比例|四舍五入|去掉|忽略(?!顺序|次序)|除.{0,24}外|'
                         r'tolerance|ignore (?!order)|exclude|except |top [0-9]|only the first|greater than|less than|round to|case.insensitive',re.I)


@dataclass(frozen=True)
class Pair:
    records: tuple[int, ...]
    left: dict[str, Decimal]
    right: dict[str, Decimal]


def _proposed_keys(raw):
    """Accept plain lists, numeric annotations or ID: note entries, never evaluate annotations."""
    if raw in ('[]', '∅'):
        return set()
    if len(raw)>16384:
        return None
    if ':' in raw or '：' in raw:
        keys = set()
        for entry in re.split(r'[;；\n]',raw):
            match = re.fullmatch(rf'\s*({_KEY})\s*[:：][^:：]+',entry)
            if not match:
                return None
            keys.add(match[1])
        return keys
    if '=' in raw or '＝' in raw:
        cells = _cells(raw)
        return set(cells) if cells else None
    keys = re.split(r'[,，、\s]+', raw)
    if any(not re.fullmatch(_KEY, key) for key in keys):
        return None
    return set(keys)


@dataclass(frozen=True)
class Comparison:
    pairs: tuple[Pair, ...]
    prefix: str | None

    def aligned(self, records):
        """Lossless key alignment only: neither test value equality nor omit matching rows."""
        selected = set(records)
        tables = []
        for pair in self.pairs:
            if not selected.issuperset(pair.records):
                continue
            rows = []
            for key in sorted(pair.left.keys() | pair.right.keys()):
                # Use strings for exact decimals (including zero) and null for absent cells.
                left = str(pair.left[key]) if key in pair.left else None
                right = str(pair.right[key]) if key in pair.right else None
                rows.append([key, left, right])
            tables.append(dict(records=list(pair.records), columns=['key','left','right'], rows=rows))
        return tables

    def differences(self) -> list[str]:
        changed = [key for p in self.pairs for key in p.left.keys() | p.right.keys()
                   if p.left.get(key) != p.right.get(key)]
        return sorted(changed)

    def check(self, responses, lang):
        """Compare proposed sets after the real model attempts. Do not treat prose as a list of IDs."""
        expected = self.differences()
        proposed = set()
        comparable = True
        for result in responses:
            keys = _proposed_keys(result.strip().removeprefix(self.prefix or '').strip())
            if keys is None:
                comparable = False
                break
            proposed.update(keys)
        missed = len(set(expected) - proposed)
        extra = len(proposed - set(expected))
        count = sum(len(p.left.keys() | p.right.keys()) for p in self.pairs)
        detail = (f'Checked {count} keys from both originals. {len(expected)} differences, '
                  f'{missed} missed and {extra} extra in the combined reports.' if lang == 'en-US' else
                  f'对照两侧原文核查 {count} 个键，发现 {len(expected)} 项差异。合并报告漏报 {missed} 项，多报 {extra} 项。')
        if not comparable:
            # Unclear member prose prevents scoring the proposal, not checking the source records.
            detail = (f'Unable to score the proposed list. Rechecked {count} original keys and found '
                      f'{len(expected)} differences.' if lang=='en-US' else
                      f'成员清单格式不明确，未统计漏报和多报。已比对原文 {count} 个键，确认 {len(expected)} 项差异。')
        # Render only when both sorting and the exact response envelope are explicit.
        answer = self.prefix + ','.join(expected) if self.prefix is not None and expected else None
        return dict(kind='table', status='failed' if not comparable or missed or extra else 'passed',
                    detail=detail, count=count, answer=answer, keys=expected)


def _cells(value):
    value = value.strip()
    found = {}
    pos = 0
    for cell in _CELL.finditer(value):
        gap = value[pos:cell.start()]
        if (not pos and gap) or (pos and not re.fullmatch(r'[\s,，;；、]+', gap)):
            return None
        key, number = cell.groups()
        if key in found or len(found) >= 1024:
            return None
        found[key] = Decimal(number)
        pos = cell.end()
    return found if found and pos == len(value) else None


def parse_pairs(sources: dict[int, str]) -> Comparison | None:
    """Require a complete unambiguous pair on one line or on two consecutive labelled lines."""
    if len(sources) > 256 or sum(map(len, sources.values())) > 65536:
        return None
    question = '\n'.join(sources.values())
    if not (_VALUE.search(question) and _ONE_SIDE.search(question) and _KEY_REQUEST.search(question)):
        return None
    if _EXCEPTIONS.search(question):
        return None

    prefix_match = _PREFIX.search(question)
    prefix = None
    if (prefix_match and (not prefix_match[0].startswith('以') or
                          re.match(r'\s*(?:开头|为前缀|作为前缀)',question[prefix_match.end():]))
            and re.search(r'升序|ascending', question, re.I)
            and re.search(r'半角逗号|英文逗号|comma.separated|separate.{0,15}commas', question, re.I)
            and re.search(r'仅(?:报告|输出|返回|列)|只(?:报告|输出|返回|列)|(?:output|list|return) only', question, re.I)
            and not re.search(r'降序|同时|还要|并给出|解释原因|descending|also include', question, re.I)):
        prefix = prefix_match[1]
    pairs = []
    pending = None
    seen = set()
    for index, line in sources.items():
        # Do not parse a quoted output marker (e.g. "diff=") as data.
        if not re.search(r'[=＝]', _PREFIX.sub('', line)):
            if pending:
                return None
            continue
        if len(line) > 16384:
            return None
        blocks = _DIVIDER.split(line.strip().removesuffix('。'))
        if len(blocks) > 1 and not re.search(r'[=＝]',blocks[0]):
            blocks = blocks[1:]
        if len(blocks) > 2:
            return None
        if pending and (len(blocks) != 1 or index != pending[0]+1):
            return None
        for block in blocks:
            label = _LABEL.fullmatch(block)
            if not label or not label[1].strip():
                return None
            cells = _cells(label[2])
            if not cells:
                return None
            if not pending:
                pending = index, label[1].strip(), cells
                continue
            start, title, left = pending
            if title == label[1].strip() or seen.intersection(left) or seen.intersection(cells):
                return None
            seen.update(left.keys() | cells.keys())
            if len(seen) > 4096:
                return None
            pairs.append(Pair((index,) if start==index else (start,index), left, cells))
            pending = None
    if not pairs or pending:
        return None
    return Comparison(tuple(pairs), prefix)
