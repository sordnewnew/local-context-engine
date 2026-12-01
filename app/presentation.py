"""Reading-only cleanup of verified citation transport syntax; raw text is untouched."""
from __future__ import annotations

import json
import re
from bisect import bisect_right


_TRANSPORT_ID = re.compile(r'turn[0-9]+(?:search|view|news|academia|reddit|file)[0-9]+\Z')
_FILE_ID = re.compile(r'turn[0-9]+file[0-9]+\Z')
_LINE_RANGE = re.compile(r'L([1-9][0-9]*)(?:-L([1-9][0-9]*))?\Z')
_CITE_TAG = re.compile(
    r'(?:<|\\u003[cC])Cite[ \t]+'
    r'(?:ref[ \t]*=[ \t]*"(?P<ref>[^"\r\n]*)"'
    r'|refs[ \t]*=[ \t]*\{(?P<refs>\[[^\]\r\n]*\])\})[ \t]*/(?:>|\\u003[eE])')
_PUA_CITE = re.compile(r'\ue200(?P<kind>cite|filecite)\ue202(?P<refs>[^\ue200\ue201\r\n]+)\ue201')
_PUA_BLOCK = re.compile(r'\ue200[^\ue201]*\ue201')
_BARE_MEMCITE = '\ue200memcite\ue201'
_FENCE = re.compile(r'^[ \t]{0,3}(`{3,}|~{3,})([^\r\n]*)')
_BACKTICKS = re.compile(r'`+')
_RAW_HTML = re.compile(r'<(script|style|pre|code)\b[^>]*>.*?(?:</\1\s*>|\Z)', re.I | re.S)
_QUOTED = re.compile(r'''(?<![\w\\])(["'])(?:\\.|(?!\1)[^\\\r\n])*\1|“[^”\r\n]*”|‘[^’\r\n]*’|「[^」\r\n]*」|『[^』\r\n]*』''')
_QUOTED_LINE = re.compile(r'^[ \t]{0,3}>[^\r\n]*|^(?: {4}|\t)[^\r\n]*', re.M)
_MARKDOWN_LINK = re.compile(r'!?\[[^\]\r\n]*\]\((?:[^()\r\n]|\([^()\r\n]*\))*\)')


def _protected_starts(body):
    """Source examples and existing links must remain literal."""
    ranges, fence, offset = [], None, 0
    for line in body.splitlines(keepends=True):
        match = _FENCE.match(line)
        if fence:
            if match and match[1][0] == fence[0] and len(match[1]) >= fence[1] and not match[2].strip():
                ranges.append((fence[2], offset + len(line)))
                fence = None
        elif match and (match[1][0] != '`' or '`' not in match[2]):
            fence = (match[1][0], len(match[1]), offset)
        offset += len(line)
    if fence:
        ranges.append((fence[2], len(body)))
    ranges.extend(match.span() for pattern in (_RAW_HTML, _QUOTED_LINE, _MARKDOWN_LINK)
                  for match in pattern.finditer(body))
    for block in _PUA_BLOCK.finditer(body):
        citation = _PUA_CITE.fullmatch(block[0])
        if block[0] != _BARE_MEMCITE and not (citation and _pua_is_citation(citation)):
            ranges.append(block.span())
    # Match equal backtick runs, including multiline code spans. An unfinished
    # delimiter is retained conservatively together with the rest of that line.
    runs = list(_BACKTICKS.finditer(body))
    index = 0
    while index < len(runs):
        opening = runs[index]
        if any(start <= opening.start() < end for start, end in ranges):
            index += 1
            continue
        closing = next((j for j in range(index + 1, len(runs))
                        if len(runs[j][0]) == len(opening[0])
                        and not any(start <= runs[j].start() < end for start, end in ranges)), None)
        if closing is None:
            end = body.find('\n', opening.end())
            ranges.append((opening.start(), end if end >= 0 else len(body)))
            index += 1
        else:
            ranges.append((opening.start(), runs[closing].end()))
            index = closing + 1
    # A citation's own JSON string quotes do not protect the enclosing tag:
    # only the start of a token inside a quoted example is protected.
    ranges.extend(match.span() for match in _QUOTED.finditer(body))
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return [start for start, _ in merged], merged


def _tag_is_citation(match):
    if match['ref'] is not None:
        return bool(_TRANSPORT_ID.fullmatch(match['ref']))
    value = match['refs']
    # Some text adapters preserve a literal Unicode-escaped tag. Decode only
    # its array's escaped quotes, never surrounding text or arbitrary escapes.
    if match[0].startswith('\\u003'):
        value = value.replace('\\"', '"')
    try:
        refs = json.loads(value)
    except (ValueError, TypeError):
        return False
    return bool(isinstance(refs, list) and refs
                and all(isinstance(ref, str) and _TRANSPORT_ID.fullmatch(ref) for ref in refs))


def _pua_is_citation(match):
    refs = match['refs'].split('\ue202')
    if match['kind'] == 'filecite':
        if len(refs) == 2 and _FILE_ID.fullmatch(refs[0]):
            lines = _LINE_RANGE.fullmatch(refs[1])
            return bool(lines and (lines[2] is None or (len(lines[1]), lines[1]) <= (len(lines[2]), lines[2])))
        return bool(refs and all(_FILE_ID.fullmatch(ref) for ref in refs))
    return bool(refs and all(_TRANSPORT_ID.fullmatch(ref) for ref in refs))


def readable_message_body(body: str, role: str) -> str:
    """Remove known display-only citations from assistant prose, preserving examples."""
    if role != 'assistant' or not body or not any(token in body for token in ('<Cite', '\\u003', '\ue200')):
        return body
    starts, protected = _protected_starts(body)
    def keep(position):
        index = bisect_right(starts, position) - 1
        return index >= 0 and position < protected[index][1]
    removals = [match.span() for pattern, valid in ((_CITE_TAG, _tag_is_citation), (_PUA_CITE, _pua_is_citation))
                for match in pattern.finditer(body) if valid(match) and not keep(match.start())]
    removals.extend(match.span() for match in re.finditer(re.escape(_BARE_MEMCITE), body)
                    if not keep(match.start()))
    result, offset = [], 0
    for start, end in sorted(removals):
        if start < offset:
            continue
        result.append(body[offset:start])
        offset = end
    result.append(body[offset:])
    return ''.join(result)
