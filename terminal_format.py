"""Small, dependency-free terminal formatter for assistant responses."""

import re
import unicodedata


INLINE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)|\*\*(.+?)\*\*|`([^`]+)`")
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+)$")
LIST = re.compile(r"^(\s*)[-*+]\s+")


def cells(text):
    return sum(
        0 if unicodedata.combining(char)
        else 2 if unicodedata.east_asian_width(char) in ("W", "F")
        else 1
        for char in text
    )


def clip(text, width):
    result = []
    length = 0
    for char in text:
        char_width = cells(char)
        if length + char_width > width:
            break
        result.append(char)
        length += char_width
    return "".join(result)


def inline(text, base="body"):
    runs = []
    position = 0
    for match in INLINE.finditer(text):
        if match.start() > position:
            runs.append((text[position:match.start()], base))
        if match.group(1) is not None:
            label, url = match.group(1), match.group(2)
            runs.append((label, "link"))
            if label != url:
                runs.append((f" ({url})", "link"))
        elif match.group(3) is not None:
            runs.append((match.group(3), "bold"))
        else:
            runs.append((match.group(4), "code"))
        position = match.end()
    if position < len(text):
        runs.append((text[position:], base))
    return runs


def wrap(runs, width, preserve_whitespace=False):
    width = max(1, width)
    remaining = [(char, style) for text, style in runs for char in text]
    if not remaining:
        return [[]]
    lines = []
    while remaining:
        count = 0
        size = 0
        last_space = 0
        for char, _ in remaining:
            char_width = cells(char)
            if count and size + char_width > width:
                break
            size += char_width
            count += 1
            if char.isspace() and count > 1:
                last_space = count
        if count < len(remaining) and last_space and not preserve_whitespace:
            count = last_space
        part = remaining[:count]
        remaining = remaining[count:]
        if not preserve_whitespace and remaining:
            while part and part[-1][0].isspace():
                part.pop()
            while remaining and remaining[0][0].isspace():
                remaining.pop(0)
        line = []
        for char, style in part:
            if line and line[-1][1] == style:
                line[-1] = (line[-1][0] + char, style)
            else:
                line.append((char, style))
        lines.append(line)
    return lines


def plain(text, width, style="body"):
    lines = []
    for line in text.expandtabs(4).split("\n"):
        lines.extend(wrap([(line, style)], width, preserve_whitespace=True))
    return lines


def markdown(text, width):
    lines = []
    code = False
    for line in text.expandtabs(4).split("\n"):
        stripped = line.strip()
        if stripped.startswith("```"):
            if code:
                lines.extend(wrap([("  └", "code")], width))
            else:
                language = stripped[3:].strip()
                lines.extend(wrap([("  ┌ " + (language or "code"), "code")], width))
            code = not code
            continue
        if code:
            lines.extend(wrap([("  " + line, "code")], width, preserve_whitespace=True))
            continue
        heading = HEADING.match(line)
        if heading:
            lines.extend(wrap(inline(heading.group(1), "heading"), width))
            continue
        line = LIST.sub(r"\1• ", line)
        lines.extend(wrap(inline(line), width))
    return lines
