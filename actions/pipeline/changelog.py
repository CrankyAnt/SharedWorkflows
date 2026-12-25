"""Convert Markdown release notes to a plain-text changelog with one line per list item or paragraph.

``plain_text(notes, version)`` removes the Markdown syntax that GitHub renders in release notes and keeps its text. It
follows CommonMark for blocks, links and emphasis, so that a character stays when GitHub shows it as text. Tables and
raw HTML other than comments get no conversion.
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from html.entities import html5
from typing import Literal

# The heading and the start of the last line of the release notes that GitHub generates.
GENERATED_HEADING = "What's Changed"
GENERATED_LAST_LINE = "**Full Changelog**: "

# Blocks. An indent of four spaces or more is no block start.
QUOTE = re.compile(r" {0,3}> ?")
ITEM = re.compile(r"( {0,3})([-+*]|(\d{1,9})[.)])( +|$)")
MARKER = re.compile(r" {0,3}(?:>|[-+*]|\d{1,9}[.)])(?=[ \t]*\t)")
TASK_BOX = re.compile(r"\[[ xX]\] +(?=\S)")
FENCE = re.compile(r"( {0,3})(`{3,}(?=[^`]*$)|~{3,})")
HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*))?$")
UNDERLINE = re.compile(r" {0,3}(=+|-+)[ \t]*$")
SEPARATOR = re.compile(r" {0,3}([-_*])(?:[ \t]*\1){2,}[ \t]*$")
COMMENT_START = re.compile(r" {0,3}<!--")

# Inline syntax.
TITLE = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\))"""
LABEL = r"\[((?:\\.|[^\[\]\\])*)\]"
PARENTHESES = r"\((?:\\.|[^\s()\\]|\((?:\\.|[^\s()\\])*\))*\)"
TARGET = re.compile(rf"\(\s*+(?:<[^<>\n]*>|(?!<)(?:\\.|[^\s()\\]|{PARENTHESES})*+)(?:\s++{TITLE})?+\s*+\)", re.DOTALL)
REFERENCE = re.compile(LABEL, re.DOTALL)
DEFINITION = re.compile(rf"\[(?!\^)((?:\\.|[^\[\]\\])*[^\s\[\]\\])\]:\s*(?:<[^<>\n]*>|[^\s<]\S*)(?:\s+{TITLE})? *(?:\n|$)", re.DOTALL)
COMMENT = re.compile(r"<!--(?:-?>|.*?-->)", re.DOTALL)
ANGLE_ADDRESS = re.compile(r"<([A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*|[^\s<>@\\]+@[A-Za-z0-9.-]+)>")
HTML_TAG = re.compile(r"""</?[A-Za-z][A-Za-z0-9-]*(?:\s+[A-Za-z_:][\w.:-]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*\s*/?>""")
BARE_ADDRESS = re.compile(r"https?://(?:(?!\*\*|~~)[^\s<\]`])+")
ENTITY = re.compile(r"&(?:(#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6})|[A-Za-z][A-Za-z0-9]*);")
TRAILING_ENTITY = re.compile(r"&[A-Za-z0-9]+;\Z")
ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")
PLAIN = re.compile(r"[^\\`<!\[\]*_~&h]+")

REMOVED = "\0"  # stands for a removed image or comment until the text is complete
LINE_BREAKS = re.compile(r"[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]+")


@dataclass
class Block:
    kind: Literal["heading", "text", "code"]
    text: str
    level: int = 0


@dataclass
class Run:
    """A run of ``*``, ``_`` or ``~`` that may open or close emphasis; ``left`` characters of it are still text."""

    character: str
    length: int
    opens: bool
    closes: bool
    left: int
    active: bool = True  # no pass has looked for its partner yet

    def __str__(self) -> str:
        return self.character * self.left


@dataclass
class Bracket:
    node: int
    start: int
    image: bool
    active: bool = True


def plain_text(notes: str, version: str) -> str:
    """The changelog of ``notes``: each line under a heading starts with that heading, apart from the title of the notes,
    a heading that names ``version`` and the heading that GitHub generates. GitHub's line "Full Changelog" stands alone."""
    blocks, definitions = _blocks(notes.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").replace(REMOVED, ""))
    unprefixed = {"", version, f"v{version}", GENERATED_HEADING}
    lines, prefix = [], ""
    for block in blocks:
        text = block.text if block.kind == "code" else _inline(block.text, definitions)
        text = LINE_BREAKS.sub(" ", text).rstrip()
        if block.kind == "heading":
            prefix = "" if block.level == 1 or text in unprefixed else text.removesuffix(":") + ": "
        elif text:
            stands_alone = block.kind == "text" and block.text.startswith(GENERATED_LAST_LINE)
            lines.append(text if stands_alone else prefix + text)
    return "\n".join(lines)


# --- blocks ---------------------------------------------------------------------------------------------------------


def _indent(text: str) -> int:
    return len(text) - len(text.lstrip(" "))


def _spaces(text: str, column: int) -> str:
    """``text``, which starts at ``column``, with the tabs of its indent and after its first marker as spaces;
    empty when it holds nothing else."""
    text = _expanded(text, column)
    if marker := MARKER.match(text):
        return marker[0] + (_expanded(text[marker.end():], column + marker.end()) or " ")
    return text


def _expanded(text: str, column: int) -> str:
    body = text.lstrip(" \t")
    if not body:
        return ""
    width = column
    for character in text[: len(text) - len(body)]:
        width += 4 - width % 4 if character == "\t" else 1
    return " " * (width - column) + body


def _content(line: str, containers: list[int]) -> tuple[str, int, int]:
    """What ``line`` holds inside the open ``containers``, the column where that starts and how many of them hold it."""
    column = matched = 0
    for width in containers:
        spaced = _spaces(line, column)
        if width:
            if spaced and _indent(spaced) < width:
                break
            end = width
        else:
            quote = QUOTE.match(spaced)
            if not quote:
                break
            end = quote.end()
        line = spaced[end:]
        column += end
        matched += 1
    return line, column, matched


def _blocks(notes: str) -> tuple[list[Block], set[str]]:
    """The headings, paragraphs and code lines of ``notes`` in their order, and the labels of its link definitions."""
    blocks: list[Block] = []
    definitions: set[str] = set()
    containers: list[int] = []  # the width of each open list item, 0 for a quote
    paragraph: list[str] = []
    fence: tuple[int, str] | None = None
    comment = False
    empty_item = False  # the last line opened a list item without content

    def close_paragraph(level: int = 0) -> None:
        text = "\n".join(paragraph)
        paragraph.clear()
        while found := DEFINITION.match(text):
            definitions.add(_label(found[1]))
            text = text[found.end():]
        if text:
            blocks.append(Block("heading" if level else "text", text, level))

    for line in notes.split("\n"):
        rest, column, matched = _content(line, containers)
        inside = matched == len(containers)
        if fence and inside:
            indent, marker = fence
            if re.fullmatch(rf" {{0,3}}{re.escape(marker[0])}{{{len(marker)},}}[ \t]*", rest):
                fence = None
            elif rest.strip():
                blocks.append(Block("code", rest[min(indent, _indent(rest)):]))
            continue
        if comment and inside:
            before, end, rest = rest.partition("-->")
            if not end:
                continue
            comment = False
            if not rest.strip():
                continue
        fence, comment = None, False

        started = task = False
        was_empty, empty_item = empty_item, False
        while True:
            rest = _spaces(rest, column)
            if not rest or _indent(rest) >= 4:
                break
            interrupts = bool(paragraph) and inside and not started
            if interrupts and (underline := UNDERLINE.match(rest)):
                close_paragraph(1 if underline[1][0] == "=" else 2)
                rest = ""
                break
            if quote := QUOTE.match(rest):
                opened, end = 0, quote.end()
            elif SEPARATOR.match(rest):
                opened, end = None, len(rest)
            elif (item := ITEM.match(rest)) and not (interrupts and (item.end() == len(rest) or item[3] not in (None, "1"))):
                # A marker followed by an empty line or by indented code takes one space.
                padding = len(item[4]) if 1 <= len(item[4]) <= 4 and item.end() < len(rest) else 1
                opened = item.end(2) + padding
                end = min(opened, len(rest))
            elif found := FENCE.match(rest):
                fence = len(found[1]), found[2]
                opened, end = None, len(rest)
            elif heading := HEADING.match(rest):
                close_paragraph()
                title = (heading[2] or "").rstrip()
                if (unclosed := title.rstrip("#")) == "" or unclosed[-1] in " \t":
                    title = unclosed.rstrip()
                blocks.append(Block("heading", title, len(heading[1])))
                opened, end = None, len(rest)
            elif start := COMMENT_START.match(rest):
                # `<!-->` and `<!--->` are complete comments.
                close = rest.find("-->", start.end() - 2)
                comment = close < 0
                opened, end = None, len(rest) if comment else close + 3
            else:
                break
            close_paragraph()
            if not started:
                del containers[matched:]
            started = True
            if opened is not None:
                containers.append(opened)
            task = bool(opened)
            rest = rest[end:]
            column += end
            empty_item = task and not rest.strip()
            if task and (box := TASK_BOX.match(rest)):
                rest = rest[box.end():]
                break

        if not rest.strip():
            if not started:
                close_paragraph()
                del containers[matched:]
                if was_empty and inside:  # a blank line ends such an item
                    containers.pop()
        elif paragraph:
            paragraph.append(rest.lstrip())
        else:
            if not started:
                del containers[matched:]
            if _indent(rest) >= 4:
                blocks.append(Block("code", rest[4:]))
            else:
                paragraph.append(rest.lstrip())
    close_paragraph()
    return blocks, definitions


# --- inline text ----------------------------------------------------------------------------------------------------


def _label(text: str) -> str:
    return " ".join(text.split()).casefold()


def _inline(text: str, definitions: set[str]) -> str:
    """``text`` without the syntax of emphasis, code spans, links, images, comments, escapes and entities."""
    nodes: list[str | Run] = []
    brackets: list[Bracket] = []
    position = 0
    while position < len(text):
        character = text[position]
        end = position + 1
        node: str | Run = character
        if found := PLAIN.match(text, position):
            node, end = re.sub(r"(?<! ) +\n|\n", " ", found[0]), found.end()
        elif character == "\\":
            if found := ESCAPE.match(text, position):
                node, end = found[1], found.end()
            elif text.startswith("\n", end):
                node = ""
        elif character == "`":
            end = position + len(text[position:]) - len(text[position:].lstrip("`"))
            ticks = text[position:end]
            node = ticks
            if closing := re.compile(rf"(?<!`){ticks}(?!`)").search(text, end):
                node = text[end:closing.start()].replace("\n", " ")
                if node.strip(" ") and node[0] == node[-1] == " ":
                    node = node[1:-1]
                end = closing.end()
        elif character == "<":
            if found := COMMENT.match(text, position):
                node, end = REMOVED, found.end()
            elif found := ANGLE_ADDRESS.match(text, position):
                node, end = found[1], found.end()
            elif found := HTML_TAG.match(text, position):
                node, end = found[0], found.end()
        elif character == "&":
            if (found := ENTITY.match(text, position)) and (found[1] or found[0][1:] in html5):
                node, end = html.unescape(found[0]), found.end()
        elif character == "h":
            if found := BARE_ADDRESS.match(text, position):
                node = _address(found[0])
                end = position + len(node)
        elif character in "*_~":
            while text.startswith(character, end):
                end += 1
            node = _run(text, position, end)
        elif character == "[" or text.startswith("![", position):
            image = character == "!"
            end += image
            node = text[position:end]
            brackets.append(Bracket(len(nodes), end, image))
        elif character == "]" and brackets:
            bracket = brackets.pop()
            target = _link_end(text, bracket.start, position, definitions) if bracket.active else None
            if target is not None:
                node, end = "", target
                if bracket.image:
                    del nodes[bracket.node:]
                    node = REMOVED
                else:
                    nodes[bracket.node] = ""
                    _emphasis(nodes, bracket.node)
                    for outer in brackets:  # a link holds no other link
                        outer.active = outer.active and outer.image
        nodes.append(node)
        position = end
    _emphasis(nodes, 0)
    joined = "".join(map(str, nodes))
    return re.sub(rf"(?:^|(?<=[ \n])){REMOVED}+[ \n]+", "", joined).replace(REMOVED, "").strip()


def _link_end(text: str, start: int, close: int, definitions: set[str]) -> int | None:
    """Where the link or image ends whose text runs from ``start`` to the bracket at ``close``; None when it is none."""
    if target := TARGET.match(text, close + 1):
        return target.end()
    reference = REFERENCE.match(text, close + 1)
    label = reference[1] if reference and reference[1] else text[start:close]
    if _label(label) not in definitions:
        return None
    return reference.end() if reference else close + 1


def _address(text: str) -> str:
    """``text`` without the punctuation, the entities and the unbalanced parentheses after the address at its start."""
    while True:
        address = TRAILING_ENTITY.sub("", text).rstrip("?!.,:;*_~'\"")
        if address.endswith(")") and address.count(")") > address.count("("):
            address = address[:-1]
        if address == text:
            return address
        text = address


def _run(text: str, start: int, end: int) -> str | Run:
    character, length = text[start], end - start
    if character == "~" and length > 2:
        return text[start:end]
    before, after = text[start - 1 : start] or " ", text[end : end + 1] or " "
    marks = [unicodedata.category(neighbour)[0] in "PS" for neighbour in (before, after)]
    left = not after.isspace() and (not marks[1] or before.isspace() or marks[0])
    right = not before.isspace() and (not marks[0] or after.isspace() or marks[1])
    if character == "_":
        return Run(character, length, left and (not right or marks[0]), right and (not left or marks[1]), length)
    return Run(character, length, left, right, length)


def _pairs(opener: Run, closer: Run) -> bool:
    if opener.character != closer.character:
        return False
    if closer.character == "~":
        return opener.length == closer.length
    both_ways = opener.closes or closer.opens
    return not (both_ways and (opener.length + closer.length) % 3 == 0 and opener.length % 3)


def _emphasis(nodes: list[str | Run], start: int) -> None:
    """Remove the markers of the emphasis that ``nodes`` holds from ``start`` on; the other markers stay as text."""
    openers: list[Run] = []
    for run in nodes[start:]:
        if not isinstance(run, Run) or not run.active:
            continue
        run.active = False
        while run.closes and run.left:
            number = next((number for number in range(len(openers) - 1, -1, -1) if _pairs(openers[number], run)), None)
            if number is None:
                break
            del openers[number + 1:]
            used = min(openers[number].left, run.left, 2)
            openers[number].left -= used
            run.left -= used
            if not openers[number].left:
                openers.pop()
        if run.opens and run.left:
            openers.append(run)
