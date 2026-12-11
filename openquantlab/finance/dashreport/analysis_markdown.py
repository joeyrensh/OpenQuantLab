"""Shared formatting for Dash and Strategy Assistant analysis results."""

import re
from html import escape
from unicodedata import category

from markdown_it import MarkdownIt


_AI_AMOUNT = r"(?:[+-]\s*)?(?:(?:\\\$|[¥￥€£])\s*)?\d[\d,]*(?:\.\d+)?[%‰]?"
_AI_RANGE = rf"{_AI_AMOUNT}(?:[ \t]*[-–—~～][ \t]*{_AI_AMOUNT})?"
_AI_NUMBER_RE = re.compile(
    r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
    r"|\d{4}[./-]\d{1,2}[./-]\d{1,2}"
    rf"|{_AI_RANGE}"
)
_AI_STOCK_CODE_RE = re.compile(r"[A-Z]{1,5}\d{4,8}")
_AI_STOCK_SECTION_RE = re.compile(
    r"^\s*(?:\*\*)?[【\[](?P<label>[^】\]]+)[】\]](?:\*\*)?\s*(?P<content>.*)$"
)

_AI_MARKDOWN_LITERAL = (
    r"`+[^\n`]+`+"
    r"|!?\[[^\]]*\]\([^)]*\)"
    r"|https?://[^\s)]+"
    r"|\$\$[^\n]*?\$\$|\\\[.*?\\\]|\\\([^\n]*?\\\)"
)
# A dollar followed by another amount cannot close an inline formula. For
# math starting with a digit, avoid consuming prose between two dollar signs.
_AI_INLINE_MATH = (
    r"(?<![\\$])\$(?:"
    r"[^\d$\s](?:\\.|[^$\\\n])*?"
    r"|\d(?:\\.|(?!\*\*)[A-Za-z0-9_.,+*/=^{}()\[\]%|!&:±×÷≤≥− \t-])*?)"
    r"(?<!\s)\$(?![\d$])"
)
_AI_MARKDOWN_CURRENCY_RE = re.compile(
    rf"{_AI_MARKDOWN_LITERAL}|{_AI_INLINE_MATH}|(?P<currency>(?<![\\$])\$(?=[ \t]*\d))",
)
_AI_MARKDOWN_PROTECTED_RE = re.compile(
    rf"{_AI_MARKDOWN_LITERAL}|{_AI_INLINE_MATH}"
    r"|\*\*[^*\n]+\*\*|__[^_\n]+__"
    r"|(?<!\*)\*(?!\*)[^*\n]+\*(?!\*)"
    r"|(?<!_)_(?!_)[^_\n]+_(?!_)"
)
_AI_NUMERIC_BOLD_RE = re.compile(rf"\*\*({_AI_RANGE})\*\*")


def _numeric_bold(token, before, after):
    # Punctuation at an emphasis boundary can stop CommonMark from pairing
    # the delimiters, for example 日**+15%**收益.
    leading = " " if before.isalnum() and category(token[0])[0] in "PS" else ""
    trailing = " " if after.isalnum() and category(token[-1])[0] in "PS" else ""
    return f"{leading}**{token}**{trailing}"


def _bold_markdown_numeric_tokens(text):
    """Escape prose currency and emphasize numbers outside Markdown and math."""

    def emphasize(line, start, end):
        parts = []
        cursor = start
        for match in _AI_NUMBER_RE.finditer(line, start, end):
            left, right = match.span()
            before = line[left - 1:left] if left else ""
            after = line[right:right + 1]
            if before == "*" or after == "*":
                # A new delimiter next to existing emphasis can create ****.
                continue
            if not line[start:left].strip() and re.match(r"\d{1,9}[.)]\s", line[left:]):
                continue
            prefix = re.search(r"[A-Za-z]+$", line[:left])
            digits = re.match(r"\d+", match.group())
            if prefix and digits and _AI_STOCK_CODE_RE.fullmatch(prefix.group() + digits.group()):
                continue
            parts.extend((line[cursor:left], _numeric_bold(match.group(), before, after)))
            cursor = right
        parts.append(line[cursor:end])
        return "".join(parts)

    parts = []
    block_end = None
    for line in str(text or "").splitlines(keepends=True):
        stripped = line.strip()
        if block_end:
            parts.append(line)
            if block_end.fullmatch(stripped):
                block_end = None
            continue
        fence = re.match(r"(`{3,}|~{3,})", stripped)
        if fence or stripped in {"$$", r"\["}:
            if fence:
                marker = fence.group()
                block_end = re.compile(re.escape(marker) + re.escape(marker[0]) + "*")
            else:
                block_end = re.compile(re.escape(r"\]" if stripped == r"\[" else "$$"))
            parts.append(line)
            continue

        line = _AI_MARKDOWN_CURRENCY_RE.sub(
            lambda match: r"\$" if match.group("currency") else match.group(), line
        )
        cursor = 0
        for protected in _AI_MARKDOWN_PROTECTED_RE.finditer(line):
            parts.append(emphasize(line, cursor, protected.start()))
            token = protected.group()
            numeric = _AI_NUMERIC_BOLD_RE.fullmatch(token)
            before = line[protected.start() - 1:protected.start()] if protected.start() else ""
            after = line[protected.end():protected.end() + 1]
            parts.append(_numeric_bold(numeric[1], before, after) if numeric else token)
            cursor = protected.end()
        parts.append(emphasize(line, cursor, len(line)))
    return "".join(parts)


def _is_markdown_table_separator(line):
    cells = line.strip().strip("|").split("|")
    return len(cells) >= 2 and all(
        re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in cells
    )


def _normalize_markdown_table_spacing(text):
    """Add the blank lines GFM tables need, without changing fenced code."""
    lines = str(text or "").splitlines()
    rendered = []
    index = 0
    in_fenced_code = False

    while index < len(lines):
        line = lines[index]
        fence = re.match(r"^\s*(`{3,}|~{3,})", line)
        if in_fenced_code or fence:
            rendered.append(line)
            if fence:
                in_fenced_code = not in_fenced_code
            index += 1
            continue

        if (
            index + 1 < len(lines)
            and "|" in line
            and _is_markdown_table_separator(lines[index + 1])
        ):
            if rendered and rendered[-1].strip():
                rendered.append("")
            rendered.extend((line.lstrip(), lines[index + 1].lstrip()))
            index += 2
            while index < len(lines) and lines[index].strip() and "|" in lines[index]:
                rendered.append(lines[index].lstrip())
                index += 1
            if index < len(lines) and lines[index].strip():
                rendered.append("")
            continue

        rendered.append(line)
        index += 1

    return "\n".join(rendered)


def stock_analysis_markdown(text):
    """Turn the default analysis' bracketed section labels into compact headings."""
    rendered_lines = []
    for line in str(text or "").splitlines():
        match = _AI_STOCK_SECTION_RE.match(line)
        if not match:
            rendered_lines.append(line)
            continue

        label = match.group("label").strip()
        content = match.group("content").strip()
        rendered_lines.extend((f"### {label}", ""))
        if content:
            rendered_lines.append(content)
    return "\n".join(rendered_lines)


def prepare_analysis_markdown(text, *, stock_analysis=False):
    if stock_analysis:
        text = stock_analysis_markdown(text)
    return _bold_markdown_numeric_tokens(_normalize_markdown_table_spacing(text))


_INLINE_ANALYSIS_MATH = re.compile(
    rf"\$\$[^\n]+?\$\$|\\\[[^\n]+?\\\]|\\\([^\n]+?\\\)|{_AI_INLINE_MATH}"
)


def _inline_math(state, silent):
    if state.src[state.pos] not in {"$", "\\"}:
        return False
    match = _INLINE_ANALYSIS_MATH.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    if not silent:
        state.push("analysis_math", "span", 0).content = match.group()
    state.pos = match.end()
    return True


def _block_math(state, start, end, silent):
    opening = state.getLines(start, start + 1, state.blkIndent, False).strip()
    closing = {"$$": "$$", r"\[": r"\]"}.get(opening)
    if not closing or state.sCount[start] - state.blkIndent >= 4:
        return False
    for line in range(start + 1, end):
        if state.getLines(line, line + 1, state.blkIndent, False).strip() == closing:
            if not silent:
                token = state.push("analysis_math", "div", 0)
                token.block = True
                token.content = state.getLines(start, line + 1, state.blkIndent, False)
                state.line = line + 1
            return True
    return False


def _render_math(tokens, index, options, env):
    token = tokens[index]
    return f'<{token.tag} class="analysis-math">{escape(token.content)}</{token.tag}>'


def _open_safe_link(tokens, index, options, env):
    tokens[index].attrSet("target", "_blank")
    tokens[index].attrSet("rel", "noopener noreferrer")
    return _CHAT_MARKDOWN.renderer.renderToken(tokens, index, options, env)


_CHAT_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"]).disable("image")
_CHAT_MARKDOWN.inline.ruler.before("escape", "analysis_math", _inline_math)
_CHAT_MARKDOWN.block.ruler.before("fence", "analysis_math", _block_math, {"alt": ["paragraph"]})
_CHAT_MARKDOWN.renderer.rules["analysis_math"] = _render_math
_CHAT_MARKDOWN.renderer.rules["link_open"] = _open_safe_link


def render_analysis_html(text, *, stock_analysis=False):
    return _CHAT_MARKDOWN.render(prepare_analysis_markdown(text, stock_analysis=stock_analysis))
