#!/usr/bin/env python3
"""Формирует человекочитаемый отзыв редколлегии для pull request."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

MARKER = "<!-- humanizer-russian-review -->"
PUBLIC_TITLE = "Отзыв редколлегии"
CYRILLIC = re.compile(r"[А-Яа-яЁё]")
STYLE_ID = "rslive_content"
REGISTER = "general"
EVIDENCE_REQUEST = "auto"
MAX_ITEMS_TOTAL = 40
FRONTMATTER_DELIMITER = "---"

EDITORS = (
    ("russian", "📚", "Русский язык", "Замечание по русскому языку"),
    ("native", "💬", "Живой русский", "Замечание по живому русскому"),
    ("chukovsky", "🪶", "Корней Чуковский", "Стилистическое замечание"),
    ("gal", "✒️", "Нора Галь", "Стилистическое замечание"),
    ("ilyakhov", "✂️", "Максим Ильяхов и Людмила Сарычева", "Редакторское замечание"),
    ("visson", "🌍", "Линн Виссон", "Замечание по естественности русской речи"),
    ("rosenthal", "📐", "Д. Э. Розенталь", "Замечание по русскому языку и стилю"),
    ("golub", "🔎", "И. Б. Голуб", "Стилистическое замечание"),
)
EDITOR_INDEX = {editor_id: item for item in EDITORS for editor_id in [item[0]]}

KNOWN_TITLES = {
    "russian.foreign_word_in_russian_prose": "Иностранное слово в русском тексте",
    "russian.unmarked_heading_candidate": "Возможный неразмеченный заголовок",
    "russian.list_case_punctuation_alignment": "Пунктуация в списке",
    "editing.action_hidden_in_nominalization": "Тяжёлая конструкция",
    "native.context_undercompression": "Повтор уже названной информации",
}

KNOWN_REASONS = {
    "editing.action_hidden_in_nominalization": (
        "В предложении несколько существительных, обозначающих действия. "
        "Проверьте, не станет ли фраза легче, если вернуть часть действий в глаголы."
    ),
    "native.context_undercompression": (
        "Соседние предложения повторяют одни и те же смысловые слова. "
        "Проверьте, можно ли сделать повтор компактнее, опираясь на уже сказанное."
    ),
}


def load_humanizer(root: Path):
    scripts = root / "scripts"
    review_path = scripts / "review.py"
    if not review_path.is_file():
        raise RuntimeError(f"Не найден humanizer_russian review.py в {root}")
    sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location("humanizer_russian_review", review_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Не удалось загрузить humanizer_russian из {review_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def normalize_excerpt(text: str) -> str:
    return re.sub(r"\s+", " ", str(text).strip()).lower()[:180]


def finding_signature(finding: dict) -> tuple[str, ...]:
    return (
        str(finding.get("library_id") or ""),
        str(finding.get("rule_id") or ""),
        str(finding.get("phenomenon_id") or ""),
        str(finding.get("project_class") or ""),
        str(finding.get("automation_level") or ""),
        str(finding.get("verdict") or ""),
        normalize_excerpt(finding.get("excerpt", "")),
    )


def split_frontmatter(raw: str) -> tuple[str, str, bool]:
    """Возвращает служебный YAML, основной текст и признак наличия YAML-блока."""
    lines = raw.splitlines()
    if not lines or lines[0].strip() != FRONTMATTER_DELIMITER:
        return "", raw, False
    for index in range(1, len(lines)):
        if lines[index].strip() == FRONTMATTER_DELIMITER:
            frontmatter = "\n".join(lines[1:index])
            body = "\n".join(lines[index + 1 :]).lstrip("\n")
            return frontmatter, body, True
    return "", raw, False


def _decode_scalar(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    if value.startswith('"') and value.endswith('"'):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value[1:-1]
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def extract_frontmatter_text(frontmatter: str, key: str) -> str:
    """Извлекает одно текстовое поле верхнего уровня без YAML-зависимости."""
    lines = frontmatter.splitlines()
    pattern = re.compile(rf"^{re.escape(key)}:\s*(.*)$")
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        tail = match.group(1).strip()
        if tail not in {"|", "|-", "|+", ">", ">-", ">+"}:
            return _decode_scalar(tail)

        block: list[str] = []
        for following in lines[index + 1 :]:
            if following and not following[0].isspace():
                break
            if not following.strip():
                block.append("")
                continue
            block.append(following.lstrip())
        if tail.startswith(">"):
            return re.sub(r"\s+", " ", " ".join(block)).strip()
        return "\n".join(block).strip()
    return ""


DEFAULT_VISIBLE_PROPS = frozenset(
    {"title", "label", "caption", "description", "note", "alt", "aria-label"}
)
COMPONENT_VISIBLE_PROPS = {
    "SmartTable": frozenset({"loadingLabel", "emptyLabel"}),
    "Countdown": frozenset({"doneLabel"}),
}

def _mask_span(chars: list[str], start: int, end: int) -> None:
    """Маскирует технический MDX-фрагмент, сохраняя переносы строк."""
    for index in range(start, min(end, len(chars))):
        if chars[index] != "\n":
            chars[index] = " "


# A contact or a network address is not a lexical borrowing. Keep punctuation
# and line/column offsets; do not hide the human-readable Markdown link label.
_EMAIL_RE = re.compile(
    r"(?<![\w@])(?:mailto:)?[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,63}(?![A-Za-z0-9-])",
    re.I,
)
_WEB_ADDRESS_RE = re.compile(
    r"""(?<![\w@])(?:https?://|www\.)[^\s<>\[\]{}"'«»]+"""
    r"|(?<![\w@])(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+"
    r"(?:[a-z]{2}|com|org|net|gov|edu|info|biz|online|site|app|dev|travel|museum)"
    r"""(?![\w-]|\.[a-z0-9])(?::[0-9]+)?(?:[/?#][^\s<>\[\]{}"'«»]*)?""",
    re.I,
)


def _mask_markdown_destinations(chars: list[str], text: str) -> None:
    """Scan each line once; mask only closed, balanced link destinations."""
    stack: list[tuple[int, bool]] = []
    intervals: list[tuple[int, int]] = []
    escaped = False
    previous_unescaped_bracket = False
    for index, char in enumerate(text):
        if char == "\n":
            stack.clear()
            escaped = False
            previous_unescaped_bracket = False
            continue
        if escaped:
            escaped = False
            previous_unescaped_bracket = False
            continue
        if char == "\\":
            escaped = True
            previous_unescaped_bracket = False
            continue
        if char == "(":
            stack.append((index + 1, previous_unescaped_bracket))
        elif char == ")" and stack:
            start, is_destination = stack.pop()
            if is_destination:
                intervals.append((start, index))
        previous_unescaped_bracket = char == "]"
    # Merge nested closed ranges before masking; avoid rescanning a nested
    # destination once per opener. An unclosed opener cannot hide body prose.
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    for start, end in merged:
        _mask_span(chars, start, end)


def mask_editorial_addresses(text: str) -> str:
    chars = list(text)
    _mask_markdown_destinations(chars, text)
    for regex in (_EMAIL_RE, _WEB_ADDRESS_RE):
        # Do not rescan a masked Markdown destination; it must not swallow
        # ordinary visible prose immediately following the closing parenthesis.
        masked_text = "".join(chars)
        for match in regex.finditer(masked_text):
            value = match.group(0).rstrip(".,;:!?")
            # Keep unmatched closing parentheses and terminal punctuation.
            # Count once; even a long, malformed URL is processed linearly.
            excess = max(0, value.count(")") - value.count("("))
            trailing = len(value) - len(value.rstrip(")"))
            end = match.start() + len(value) - min(excess, trailing)
            _mask_span(chars, match.start(), end)
    return "".join(chars)


def _standalone_title_line(chars: list[str], source: str, start: int, end: int) -> int | None:
    """Identify a line whose only reader-visible text is a static component title."""
    if "\n" in source[start:end]:
        return None
    line_start = source.rfind("\n", 0, start) + 1
    line_end = source.find("\n", end)
    if line_end == -1:
        line_end = len(source)
    if "".join(chars[line_start:start]).strip() or "".join(chars[end:line_end]).strip():
        return None
    return source.count("\n", 0, line_start) + 1


def _restore_ranges(
    chars: list[str],
    source: str,
    ranges: list[tuple[int, int]],
) -> int:
    """Возвращает статический читательский текст в уже замаскированный диапазон."""
    restored = 0
    for start, end in ranges:
        if start < 0 or end <= start or start >= len(chars):
            continue
        end = min(end, len(chars))
        chars[start:end] = source[start:end]
        restored += end - start
    return restored


def _scan_braced_expression(text: str, start: int) -> int:
    """Возвращает позицию после сбалансированного MDX/JS-выражения { ... }."""
    depth = 0
    quote_char = ""
    escaped = False
    index = start

    while index < len(text):
        char = text[index]

        if quote_char:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote_char:
                quote_char = ""
            index += 1
            continue

        if text.startswith("//", index):
            newline = text.find("\n", index + 2)
            if newline == -1:
                return len(text)
            index = newline
            continue

        if text.startswith("/*", index):
            closing = text.find("*/", index + 2)
            if closing == -1:
                return start + 1
            index = closing + 2
            continue

        if char in {"'", '"', chr(96)}:
            quote_char = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1

        index += 1

    return start + 1


def _looks_like_mdx_tag(text: str, start: int) -> bool:
    if text.startswith("<>", start) or text.startswith("</>", start):
        return True
    return bool(
        re.match(
            r"</?[A-Za-z][A-Za-z0-9_.:-]*(?=[\s/>])",
            text[start:],
        )
    )


def _scan_mdx_tag(text: str, start: int) -> int:
    """Возвращает позицию после MDX/JSX-тега, не путаясь в props и строках."""
    quote_char = ""
    escaped = False
    index = start + 1

    while index < len(text):
        char = text[index]

        if quote_char:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote_char:
                quote_char = ""
            index += 1
            continue

        if char in {"'", '"', chr(96)}:
            quote_char = char
            index += 1
            continue

        if char == "{":
            expression_end = _scan_braced_expression(text, index)
            if expression_end > index + 1:
                index = expression_end
                continue

        if char == ">":
            return index + 1

        index += 1

    return start + 1


def _tag_name(text: str, start: int, end: int) -> str:
    match = re.match(r"</?([A-Za-z][A-Za-z0-9_.:-]*)", text[start:end])
    return match.group(1) if match else ""


def _tag_attributes(
    text: str,
    start: int,
    end: int,
) -> list[tuple[str, int | None, int | None, str]]:
    """Разбирает только границы атрибутов; JS внутри выражений не вычисляется."""
    fragment = text[start:end]
    head = re.match(r"</?[A-Za-z][A-Za-z0-9_.:-]*", fragment)
    if head is None or fragment.startswith("</"):
        return []

    result: list[tuple[str, int | None, int | None, str]] = []
    index = start + head.end()

    while index < end:
        while index < end and text[index].isspace():
            index += 1
        if index >= end or text.startswith("/>", index) or text[index] == ">":
            break

        name_match = re.match(r"[A-Za-z_:][A-Za-z0-9_.:-]*", text[index:end])
        if name_match is None:
            index += 1
            continue

        name = name_match.group(0)
        index += len(name)

        while index < end and text[index].isspace():
            index += 1
        if index >= end or text[index] != "=":
            result.append((name, None, None, "boolean"))
            continue

        index += 1
        while index < end and text[index].isspace():
            index += 1
        if index >= end:
            break

        if text[index] in {"'", '"'}:
            quote_char = text[index]
            value_start = index + 1
            index += 1
            escaped = False
            while index < end:
                char = text[index]
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote_char:
                    break
                index += 1
            value_end = index
            if index < end:
                index += 1
            result.append((name, value_start, value_end, "quoted"))
            continue

        if text[index] == "{":
            value_start = index
            value_end = _scan_braced_expression(text, index)
            result.append((name, value_start, value_end, "expression"))
            index = value_end
            continue

        value_start = index
        while (
            index < end
            and not text[index].isspace()
            and text[index] not in "/>"
        ):
            index += 1
        result.append((name, value_start, index, "bare"))

    return result


def _static_string_ranges(
    text: str,
    start: int,
    end: int,
    *,
    require_cyrillic: bool = True,
) -> list[tuple[int, int]]:
    """Находит статические части JS-строк, не включая template-интерполяции."""
    result: list[tuple[int, int]] = []
    index = start

    def append_range(value_start: int, value_end: int) -> None:
        value = text[value_start:value_end]
        if value and (not require_cyrillic or CYRILLIC.search(value)):
            result.append((value_start, value_end))

    while index < end:
        if text[index] not in {"'", '"', chr(96)}:
            index += 1
            continue

        quote_char = text[index]
        segment_start = index + 1
        index += 1
        escaped = False

        while index < end:
            char = text[index]
            if escaped:
                escaped = False
                index += 1
                continue
            if char == "\\":
                escaped = True
                index += 1
                continue

            if quote_char == chr(96) and text.startswith("${", index):
                append_range(segment_start, index)
                expression_end = _scan_braced_expression(text, index + 1)
                if expression_end <= index + 2:
                    index += 2
                    segment_start = index
                    continue
                index = expression_end
                segment_start = index
                continue

            if char == quote_char:
                append_range(segment_start, index)
                index += 1
                break

            index += 1
        else:
            append_range(segment_start, end)

    return result


def _property_literal_ranges(
    text: str,
    start: int,
    end: int,
    names: set[str] | frozenset[str] | None = None,
    *,
    require_cyrillic: bool = True,
) -> list[tuple[str, int, int]]:
    """Находит статические строковые значения свойств JS-object literal."""
    result: list[tuple[str, int, int]] = []
    index = start

    while index < end:
        if text.startswith("//", index):
            newline = text.find("\n", index + 2, end)
            index = end if newline == -1 else newline + 1
            continue
        if text.startswith("/*", index):
            closing = text.find("*/", index + 2, end)
            index = end if closing == -1 else closing + 2
            continue

        key = ""
        key_end = index

        if text[index] in {"'", '"'}:
            quote_char = text[index]
            key_start = index + 1
            cursor = key_start
            escaped = False
            while cursor < end:
                char = text[cursor]
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote_char:
                    break
                cursor += 1
            key = text[key_start:cursor]
            key_end = min(cursor + 1, end)
        else:
            match = re.match(r"[A-Za-z_$][A-Za-z0-9_$-]*", text[index:end])
            if match is None:
                index += 1
                continue
            key = match.group(0)
            key_end = index + len(key)

        cursor = key_end
        while cursor < end and text[cursor].isspace():
            cursor += 1
        if cursor >= end or text[cursor] != ":":
            index = max(key_end, index + 1)
            continue

        cursor += 1
        while cursor < end and text[cursor].isspace():
            cursor += 1

        if names is not None and key not in names:
            index = max(cursor, index + 1)
            continue
        if cursor >= end or text[cursor] not in {"'", '"', chr(96)}:
            index = max(cursor, index + 1)
            continue

        quote_char = text[cursor]
        value_start = cursor + 1
        cursor += 1
        escaped = False

        while cursor < end:
            char = text[cursor]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote_char:
                break
            cursor += 1

        value_end = cursor
        if quote_char == chr(96):
            result.extend(
                (key, item_start, item_end)
                for item_start, item_end in _static_string_ranges(
                    text,
                    value_start - 1,
                    min(cursor + 1, end),
                    require_cyrillic=require_cyrillic,
                )
            )
        else:
            value = text[value_start:value_end]
            if value and (not require_cyrillic or CYRILLIC.search(value)):
                result.append((key, value_start, value_end))

        index = min(cursor + 1, end)

    return result


def _attribute_text_ranges(
    text: str,
    value_start: int | None,
    value_end: int | None,
    kind: str,
) -> list[tuple[int, int]]:
    if value_start is None or value_end is None:
        return []
    if kind == "quoted":
        value = text[value_start:value_end]
        return [(value_start, value_end)] if CYRILLIC.search(value) else []
    if kind == "expression":
        return _static_string_ranges(text, value_start, value_end)
    return []


def _visible_prop_ranges(
    text: str,
    component: str,
    attributes: list[tuple[str, int | None, int | None, str]],
) -> list[tuple[int, int]]:
    """Возвращает только статический текст props, который реально видит читатель."""
    result: list[tuple[int, int]] = []
    visible_props = DEFAULT_VISIBLE_PROPS | COMPONENT_VISIBLE_PROPS.get(
        component, frozenset()
    )
    by_name = {item[0]: item for item in attributes}

    for name, value_start, value_end, kind in attributes:
        if name in visible_props:
            result.extend(
                _attribute_text_ranges(text, value_start, value_end, kind)
            )

    point = by_name.get("point")
    if component == "MapEmbed" and point and point[3] == "expression":
        _name, start, end, _kind = point
        if start is not None and end is not None:
            result.extend(
                (value_start, value_end)
                for _key, value_start, value_end in _property_literal_ranges(
                    text,
                    start,
                    end,
                    frozenset({"title", "description"}),
                )
            )

    return sorted(set(result))


def editorial_mdx_text(text: str, heading_lines: set[int] | None = None) -> tuple[str, int]:
    """Маскирует MDX/JSX-код, сохраняя видимый статический текст компонентов."""
    chars = list(text)
    visible_prop_chars = 0
    static_titles: list[tuple[int, int]] = []
    index = 0

    while index < len(text):
        if text.startswith("<!--", index):
            closing = text.find("-->", index + 4)
            end = closing + 3 if closing != -1 else index + 1
            _mask_span(chars, index, end)
            index = end
            continue

        if text[index] == "<" and _looks_like_mdx_tag(text, index):
            end = _scan_mdx_tag(text, index)
            component = _tag_name(text, index, end)
            attributes = _tag_attributes(text, index, end)
            keep = _visible_prop_ranges(text, component, attributes)
            _mask_span(chars, index, end)
            visible_prop_chars += _restore_ranges(chars, text, keep)
            # Only an already visible, quoted title can be a structural heading.
            # Delay until the line is fully scanned (e.g. adjacent closing tag).
            static_titles.extend(
                (value_start, value_end)
                for name, value_start, value_end, kind in attributes
                if name == "title" and kind == "quoted"
                and value_start is not None and value_end is not None
                and (value_start, value_end) in keep
            )
            index = end
            continue

        if text[index] == "{":
            end = _scan_braced_expression(text, index)
            _mask_span(chars, index, end)
            index = end
            continue

        index += 1

    if heading_lines is not None:
        for start, end in static_titles:
            line = _standalone_title_line(chars, text, start, end)
            if line is not None:
                heading_lines.add(line)
    return "".join(chars), visible_prop_chars


def editorial_input(raw: str) -> tuple[str, dict]:
    """Готовит title, description и читательский текст MDX без технического синтаксиса."""
    frontmatter, body, had_frontmatter = split_frontmatter(raw)
    title = extract_frontmatter_text(frontmatter, "title") if had_frontmatter else ""
    description = (
        extract_frontmatter_text(frontmatter, "description") if had_frontmatter else ""
    )

    body_heading_lines: set[int] = set()
    review_body, visible_prop_chars = editorial_mdx_text(body, body_heading_lines)

    parts: list[str] = []
    structural_heading_lines: set[int] = set()
    if title:
        # Keep the actual prose for all eight reviewers. Markdown H1 syntax
        # would make the pinned Ilyakhov library skip legitimate title findings.
        structural_heading_lines.update(range(1, title.count("\n") + 2))
        parts.extend([title, ""])
    if description:
        parts.extend([description, ""])
    body_offset = sum(part.count("\n") + 1 for part in parts)
    structural_heading_lines.update(body_offset + line for line in body_heading_lines)
    parts.append(review_body.rstrip())
    combined = "\n".join(parts)
    stripped_prefix_lines = combined[:len(combined) - len(combined.lstrip())].count("\n")
    structural_heading_lines = {
        line - stripped_prefix_lines for line in structural_heading_lines
        if line > stripped_prefix_lines
    }
    text = mask_editorial_addresses(combined.strip()) + "\n"

    return text, {
        "scope": "whole_article",
        "structural_heading_lines": sorted(structural_heading_lines),
        "frontmatter_excluded": had_frontmatter,
        "mdx_syntax_excluded": review_body != body,
        "visible_prop_chars": visible_prop_chars,
        "title_included": bool(title),
        "description_included": bool(description),
        "title_chars": len(title),
        "description_chars": len(description),
        "body_chars": len(body),
        "review_chars": len(text),
    }


def is_russian_page(path: str, raw: str) -> bool:
    normalized = path.replace("\\", "/")
    if normalized.startswith("src/content/docs/en/") or normalized.startswith(
        "src/content/docs/sr/"
    ):
        return False
    text, _scope = editorial_input(raw)
    return len(CYRILLIC.findall(text)) >= 20


def safe_inline(text: str, limit: int = 220) -> str:
    value = re.sub(r"\s+", " ", str(text).strip()).replace("`", "ˋ")
    if len(value) > limit:
        value = value[: limit - 1].rstrip() + "…"
    return value


def quote(text: str, limit: int = 360) -> list[str]:
    value = safe_inline(text, limit)
    return [f"> {value}"] if value else []


def humanizer_sha(root: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return "unknown"


def read_paths(path: Path) -> list[str]:
    if not path.exists():
        return []
    seen: set[str] = set()
    result: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        item = line.strip()
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def run_report(humanizer, text: str, scope: dict | None = None) -> dict:
    report = humanizer.run_review(
        text,
        style_id=STYLE_ID,
        evidence_ids=EVIDENCE_REQUEST,
        register=REGISTER,
    )
    # The adapter knows the actual AST/MDX structure. Suppress only the
    # pseudoheading rule on explicitly identified titles, not any other rule,
    # and not the same finding on actual unmarked body text.
    structural = set((scope or {}).get("structural_heading_lines", []))
    report["findings"] = [
        finding for finding in report.get("findings", [])
        if not (
            finding.get("rule_id") == "RU-STYLE-UNMARKED-HEADING"
            and finding.get("line") in structural
        )
    ]
    return report


def delta_findings(head_report: dict, base_report: dict | None) -> list[dict]:
    base_counts = Counter(
        finding_signature(item) for item in (base_report or {}).get("findings", [])
    )
    result: list[dict] = []
    for finding in head_report.get("findings", []):
        signature = finding_signature(finding)
        if base_counts[signature]:
            base_counts[signature] -= 1
        else:
            result.append(finding)
    return result


def plural(number: int, forms: tuple[str, str, str]) -> str:
    n = abs(number) % 100
    n1 = n % 10
    if 10 < n < 20:
        return forms[2]
    if n1 == 1:
        return forms[0]
    if 2 <= n1 <= 4:
        return forms[1]
    return forms[2]


def finding_editor_id(finding: dict) -> str:
    return str(finding.get("reviewer_id") or finding.get("library_id") or "")


def visible_title(finding: dict, editor_id: str) -> str:
    title = str(finding.get("display_rule_ru") or "").strip()
    if title and CYRILLIC.search(title):
        return safe_inline(title, 140)
    phenomenon = str(finding.get("phenomenon_id") or "")
    if phenomenon in KNOWN_TITLES:
        return KNOWN_TITLES[phenomenon]
    return EDITOR_INDEX.get(editor_id, ("", "", "", "Редакторское замечание"))[3]


def visible_reason(finding: dict) -> str:
    phenomenon = str(finding.get("phenomenon_id") or "")
    if phenomenon in KNOWN_REASONS:
        return KNOWN_REASONS[phenomenon]
    reason = str(finding.get("reason") or "").strip()
    if reason and CYRILLIC.search(reason):
        return safe_inline(reason, 420)
    return "Перечитайте этот фрагмент в контексте и решите, делает ли правка текст точнее или легче."


def render_finding(record: dict, editor_id: str, show_path: bool) -> list[str]:
    finding = record["finding"]
    lines = [f"**{visible_title(finding, editor_id)}**", ""]
    if show_path:
        lines.extend([f"_Файл: `{record['path']}`_", ""])
    line = int(finding.get("line", 0) or 0)
    if line:
        lines.extend([f"_Строка: {line}_", ""])
    lines.extend(quote(finding.get("excerpt", "")))
    if finding.get("excerpt"):
        lines.append("")
    lines.append(visible_reason(finding))
    return lines


def render_editor_section(
    number: int,
    editor: tuple[str, str, str, str],
    records: list[dict],
    total_count: int,
    show_path: bool,
) -> str:
    editor_id, emoji, name, _fallback = editor
    lines = [f"### {number}. {emoji} {name}", ""]
    if total_count == 0:
        lines.append("Замечаний нет. ✅")
        return "\n".join(lines)

    lines.append(
        f"Найдено {total_count} {plural(total_count, ('замечание', 'замечания', 'замечаний'))}."
    )
    if len(records) < total_count:
        lines.append(f"Ниже показаны первые {len(records)}.")
    lines.append("")

    for index, record in enumerate(records, 1):
        if total_count > 1:
            lines.extend([f"#### {index}", ""])
        lines.extend(render_finding(record, editor_id, show_path))
        lines.append("")
    return "\n".join(lines).rstrip()


def scope_line(path: str, scope: dict) -> str:
    title = "да" if scope["title_included"] else "нет"
    description = "да" if scope["description_included"] else "нет"
    yaml_note = "исключены" if scope["frontmatter_excluded"] else "не обнаружены"
    mdx_note = "исключён" if scope["mdx_syntax_excluded"] else "не обнаружен"
    return (
        f"- `{path}` — заголовок: {title}; описание: {description}; "
        f"основной текст: {scope['body_chars']} символов; "
        f"всего проверено: {scope['review_chars']} символов; "
        f"прочие служебные поля YAML: {yaml_note}; "
        f"MDX/JSX-синтаксис: {mdx_note}; "
        f"видимый текст props: {scope['visible_prop_chars']} символов."
    )


def locate_inline_line(raw: str, reviewed: str, excerpt: str) -> int | None:
    """Only anchor an exact, unique excerpt visible in the reviewed input.

    Finding.line refers to a synthetic title/description/body document and
    cannot be used directly as a GitHub MDX line number.
    """
    needle = str(excerpt or "").strip()
    if len(needle) < 12 or "\n" in needle or "\r" in needle:
        return None
    if reviewed.casefold().count(needle.casefold()) != 1:
        return None
    if raw.casefold().count(needle.casefold()) != 1:
        return None
    folded_raw = raw.casefold()
    index = folded_raw.find(needle.casefold())
    return folded_raw.count("\n", 0, index) + 1


def inline_suggestion(path: str, finding: dict, raw: str, reviewed: str) -> dict | None:
    line = locate_inline_line(raw, reviewed, finding.get("excerpt", ""))
    if line is None:
        return None
    editor = finding_editor_id(finding)
    title = visible_title(finding, editor)
    excerpt = safe_inline(finding.get("excerpt", ""), 220)
    reason = visible_reason(finding)
    fingerprint = hashlib.sha256(
        (path + "\0" + editor + "\0" + str(finding.get("rule_id", "")) +
         "\0" + re.sub(r"\s+", " ", str(finding.get("excerpt", "")).strip()).casefold()).encode("utf-8")
    ).hexdigest()[:20]
    return {
        "path": path,
        "line": line,
        "id": fingerprint,
        "body": (
            f"**{title}**\n\n> {excerpt}\n\n{reason}"
        ),
    }


def build_comment(
    humanizer,
    humanizer_root: Path,
    base_root: Path,
    head_root: Path,
    files_path: Path,
    inline_out: list[dict] | None = None,
) -> str:
    files = read_paths(files_path)
    sha = humanizer_sha(humanizer_root)
    checked: list[str] = []
    skipped: list[str] = []
    scopes: dict[str, dict] = {}
    libraries_seen: set[str] = set()
    records: list[dict] = []
    board_summaries: list[dict] = []

    for rel in files:
        head_path = head_root / rel
        if not head_path.is_file():
            continue
        head_raw = head_path.read_text(encoding="utf-8")
        if not is_russian_page(rel, head_raw):
            skipped.append(rel)
            continue

        checked.append(rel)
        head_text, head_scope = editorial_input(head_raw)
        scopes[rel] = head_scope
        head_report = run_report(humanizer, head_text, head_scope)
        libraries_seen.update(head_report.get("metrics", {}).keys())

        base_path = base_root / rel
        base_report = None
        if base_path.is_file():
            base_raw = base_path.read_text(encoding="utf-8")
            base_text, _base_scope = editorial_input(base_raw)
            base_report = run_report(humanizer, base_text, _base_scope)

        new_findings = delta_findings(head_report, base_report)
        board = humanizer.build_board(
            new_findings,
            head_report["style"],
            evidence=head_report.get("evidence", []),
        )
        board_summaries.append(
            {
                "path": rel,
                "guardrails": len(board.get("guardrails", [])),
                "groups": len(board.get("groups", [])),
                "board": board,
            }
        )
        for finding in new_findings:
            records.append({"path": rel, "finding": finding})
            if inline_out is not None:
                note = inline_suggestion(rel, finding, head_raw, head_text)
                if note is not None:
                    inline_out.append(note)

    body = [MARKER, f"## 📝 {PUBLIC_TITLE}", ""]

    if not checked:
        body.extend(
            [
                "Изменённых русскоязычных MDX-страниц для проверки нет.",
                "",
                "<details>",
                "<summary>🔧 Технические сведения о проверке</summary>",
                "",
                f"Версия: [`Antiokh/humanizer_russian@{sha[:7]}`](https://github.com/Antiokh/humanizer_russian/commit/{sha}).",
                "",
                "</details>",
            ]
        )
        return "\n".join(body).rstrip() + "\n"

    counts = Counter(finding_editor_id(record["finding"]) for record in records)
    active_editors = sum(1 for editor_id, *_rest in EDITORS if counts[editor_id])
    total_findings = sum(counts[editor_id] for editor_id, *_rest in EDITORS)

    if len(checked) == 1:
        body.append("Редколлегия проверила всю изменённую русскоязычную статью.")
    else:
        body.append(
            f"Редколлегия проверила все изменённые русскоязычные страницы ({len(checked)})."
        )
    body.append(
        f"Замечания оставили {active_editors} из {len(EDITORS)} редакторов. "
        f"Всего — {total_findings} "
        f"{plural(total_findings, ('замечание', 'замечания', 'замечаний'))}."
    )
    body.append("")

    for number, editor in enumerate(EDITORS, 1):
        editor_id, emoji, name, _fallback = editor
        count = counts[editor_id]
        status = (
            f"{count} {plural(count, ('замечание', 'замечания', 'замечаний'))}"
            if count
            else "замечаний нет"
        )
        body.append(f"{number}. {emoji} **{name}** — {status}.")
    body.append("")

    visible_records = records[:MAX_ITEMS_TOTAL]
    records_by_editor: dict[str, list[dict]] = {editor_id: [] for editor_id, *_ in EDITORS}
    for record in visible_records:
        editor_id = finding_editor_id(record["finding"])
        if editor_id in records_by_editor:
            records_by_editor[editor_id].append(record)

    show_path = len(checked) > 1
    for number, editor in enumerate(EDITORS, 1):
        editor_id, emoji, name, _fallback = editor
        count = counts[editor_id]
        status = (
            f"{count} {plural(count, ('замечание', 'замечания', 'замечаний'))}"
            if count else "замечаний нет"
        )
        body.extend([
            "<details>",
            f"<summary>{number}. {emoji} {name} — {status}</summary>",
            "",
            render_editor_section(
                number, editor, records_by_editor[editor_id],
                count, show_path,
            ),
            "",
            "</details>",
            "",
        ])

    omitted = max(0, len(records) - len(visible_records))
    if omitted:
        body.extend(
            [
                f"Ещё {omitted} {plural(omitted, ('замечание', 'замечания', 'замечаний'))} "
                "не показано, чтобы комментарий оставался читаемым.",
                "",
            ]
        )

    repo_link = "https://github.com/Antiokh/humanizer_russian"
    body.extend(
        [
            "<details>",
            "<summary>🔧 Технические сведения о проверке</summary>",
            "",
            f"Проверено по [`Antiokh/humanizer_russian@{sha[:7]}`]({repo_link}/commit/{sha}).",
            f"Внутренний режим: `{STYLE_ID}` / `editorial_board`; регистр: `{REGISTER}`; дополнительные данные: `{EVIDENCE_REQUEST}`.",
            "Для каждого изменённого MDX отдельно проверяются полные версии до и после изменения. "
            "В отзыв попадают только новые находки, поэтому старый редакционный долг не приписывается текущему PR.",
            "",
            "**Область проверки:**",
            "",
        ]
    )
    body.extend(scope_line(path, scopes[path]) for path in checked)

    if libraries_seen:
        body.extend(
            [
                "",
                "**Активные внутренние библиотеки:** "
                + ", ".join(f"`{item}`" for item in sorted(libraries_seen))
                + ".",
            ]
        )

    if skipped:
        body.extend(
            [
                "",
                "Пропущены английские, сербские или нерусские MDX-файлы: "
                + ", ".join(f"`{path}`" for path in skipped[:8])
                + ("…" if len(skipped) > 8 else "")
                + ".",
            ]
        )

    body.extend(["", "**Машинные идентификаторы находок:**", ""])
    if not records:
        body.append("Новых машинных находок относительно базовой версии нет.")
    else:
        for record in records[:MAX_ITEMS_TOTAL]:
            finding = record["finding"]
            body.append(
                "- "
                f"`{record['path']}` · "
                f"`{finding.get('library_id')}` · "
                f"`{finding.get('rule_id')}` · "
                f"`{finding.get('phenomenon_id')}` · "
                f"`{finding.get('project_class')}` · "
                f"`{finding.get('verdict')}`"
            )

    body.extend(["", "**Внутренние решения коллегии:**", ""])
    any_groups = False
    for summary in board_summaries:
        board = summary["board"]
        for group in board.get("groups", [])[:MAX_ITEMS_TOTAL]:
            any_groups = True
            body.append(
                "- "
                f"`{summary['path']}` · "
                f"`{group.get('phenomenon_id')}` · "
                f"`{group.get('status')}` → `{group.get('recommendation')}`"
            )
    if not any_groups:
        body.append("Новых редакционных групп относительно базовой версии нет.")

    body.extend(
        [
            "",
            "Это редакторская проверка текста. Она не определяет авторство и не оценивает вероятность использования ИИ.",
            "",
            "</details>",
        ]
    )
    return "\n".join(body).rstrip() + "\n"


def self_test(humanizer, root: Path) -> dict:
    clean_body = (
        "Команда проводит проверку документов. "
        "Результат публикуют после проверки фактов."
    )
    title_case = f"""---
title: "Командой осуществляется проведение проверки документов."
description: "Краткое описание."
ogSticker: "passport"
sidebar:
  order: 99
live: "https://example.invalid/"
---

{clean_body}
"""
    description_case = f"""---
title: "Проверка документов"
description: "Командой осуществляется проведение проверки документов."
ogSticker: "passport"
sidebar:
  order: 99
---

{clean_body}
"""
    metadata_case = f"""---
title: "Проверка документов"
description: "Краткое описание."
hiddenNote: "Командой осуществляется проведение проверки документов."
ogSticker: "passport"
---

{clean_body}
"""

    trigger = "Командой осуществляется проведение проверки документов."
    technical_props_case = """---
title: "Проверка документов"
description: "Краткое описание."
---

<MapEmbed
  src="https://example.invalid/map"
  title="Карта"
  regions={['__TRIGGER__']}
/>

<SmartTable
  id="test"
  columns={[
    { key: '__TRIGGER__', label: 'Название' },
  ]}
  rows={[
    { hidden: '__TRIGGER__' },
  ]}
/>

__BODY__
""".replace("__TRIGGER__", trigger).replace("__BODY__", clean_body)

    visible_props_case = """---
title: "Проверка документов"
description: "Краткое описание."
---

<AccordionItem title="__TRIGGER__">
Видимый дочерний текст компонента.
</AccordionItem>

<AccordionItem title={`Видимый ${runtimeLabel} заголовок`}>
Статический текст под динамическим заголовком.
</AccordionItem>

<SmartTable
  id="test"
  title="Видимая таблица"
  columns={[
    { key: 'name', label: 'Видимая колонка' },
  ]}
  rows={[
    { name: 'Видимая ячейка таблицы', hidden: 'Скрытая служебная строка' },
  ]}
/>

<MapEmbed
  src="https://example.invalid/map"
  title="Карта"
  point={{
    // title: 'Скрытая закомментированная точка',
    title: 'Видимая точка',
    description: 'Видимое описание точки',
    latitude: 44.8,
    longitude: 20.4,
  }}
/>

__BODY__
""".replace("__TRIGGER__", trigger).replace("__BODY__", clean_body)

    title_text, title_scope = editorial_input(title_case)
    description_text, description_scope = editorial_input(description_case)
    metadata_text, metadata_scope = editorial_input(metadata_case)
    technical_props_text, technical_props_scope = editorial_input(technical_props_case)
    visible_props_text, visible_props_scope = editorial_input(visible_props_case)

    assert "title:" not in title_text
    assert "description:" not in title_text
    assert "ogSticker" not in title_text
    assert "sidebar" not in title_text
    assert "live:" not in title_text
    assert "hiddenNote" not in metadata_text
    assert trigger not in technical_props_text
    assert "MapEmbed" not in technical_props_text
    assert "regions" not in technical_props_text
    assert trigger in visible_props_text
    assert "Видимый дочерний текст компонента." in visible_props_text
    assert "Видимая таблица" in visible_props_text
    assert "Видимая колонка" not in visible_props_text
    assert "Видимая ячейка таблицы" not in visible_props_text
    assert "Скрытая служебная строка" not in visible_props_text
    assert "Видимый " in visible_props_text
    assert " заголовок" in visible_props_text
    assert "runtimeLabel" not in visible_props_text
    assert "${runtimeLabel}" not in visible_props_text
    assert "Видимая точка" in visible_props_text
    assert "Видимое описание точки" in visible_props_text
    assert "Скрытая закомментированная точка" not in visible_props_text
    assert "AccordionItem" not in visible_props_text
    assert "{ key:" not in visible_props_text
    assert title_scope["scope"] == "whole_article"
    assert title_scope["frontmatter_excluded"]
    assert title_scope["title_included"]
    assert title_scope["description_included"]
    assert title_scope["body_chars"] == len(clean_body)
    assert description_scope["body_chars"] == len(clean_body)
    assert metadata_scope["body_chars"] == len(clean_body)
    assert technical_props_scope["mdx_syntax_excluded"]
    assert visible_props_scope["mdx_syntax_excluded"]
    assert technical_props_scope["visible_prop_chars"] > 0
    assert visible_props_scope["visible_prop_chars"] > 0

    clean_report = run_report(
        humanizer,
        editorial_input(
            f"""---
title: "Проверка документов"
description: "Краткое описание."
ogSticker: "Командой осуществляется проведение проверки документов."
---

{clean_body}
"""
        )[0],
    )
    title_report = run_report(humanizer, title_text, title_scope)
    description_report = run_report(humanizer, description_text, description_scope)
    metadata_report = run_report(humanizer, metadata_text, metadata_scope)
    technical_props_report = run_report(humanizer, technical_props_text, technical_props_scope)
    visible_props_report = run_report(humanizer, visible_props_text, visible_props_scope)

    assert title_report.get("mode") == "editorial_board"
    assert title_report.get("style", {}).get("id") == STYLE_ID
    assert title_report.get("evidence_request") == EVIDENCE_REQUEST
    libraries = sorted(title_report.get("metrics", {}).keys())
    assert len(libraries) == 8, libraries

    title_delta = delta_findings(title_report, clean_report)
    description_delta = delta_findings(description_report, clean_report)
    metadata_delta = delta_findings(metadata_report, clean_report)
    technical_props_delta = delta_findings(technical_props_report, clean_report)
    visible_props_delta = delta_findings(visible_props_report, clean_report)

    assert any(item.get("rule_id") == "ILY-M01" for item in title_delta), title_delta
    assert any(
        item.get("rule_id") == "ILY-M01" for item in description_delta
    ), description_delta
    assert not any(
        item.get("rule_id") == "ILY-M01" for item in metadata_delta
    ), metadata_delta
    assert not any(
        item.get("rule_id") == "ILY-M01" for item in technical_props_delta
    ), technical_props_delta
    assert any(
        item.get("rule_id") == "ILY-M01" for item in visible_props_delta
    ), visible_props_delta

    # Regression from #684: Starlight frontmatter and an Aside title
    # are already structured; the same words in ordinary prose still count.
    structural_case = """---
title: Волонтёрство на EXPO 2027 в Белграде
description: Описание программы и условия участия.
---

## Направления работы

Волонтёрство на EXPO 2027 в Белграде
Здесь находится достаточно длинная фраза для проверки заголовка.

<Aside type="caution" title="Выбор процедуры">
  Здесь можно найти порядок обращения в государственные органы.
</Aside>

- Электронная почта: playmakers+test@expobelgrade2027.org.
- Сведения доступны на kosibreti.rs и example.org/volontiranju.
- [Видимый текст workshop](/guide/hidden(term)/).
- [Контакт](mailto:playmakers@expobelgrade2027.org).
- [Описание программы](https://example.org/volontiranju).
- Запись на приём: https://example.org/appointments.
"""
    structural_text, structural_scope = editorial_input(structural_case)
    structural_report = run_report(humanizer, structural_text, structural_scope)
    false_heading_candidates = [
        f for f in structural_report["findings"]
        if f["rule_id"] == "RU-STYLE-UNMARKED-HEADING"
    ]
    assert [f["excerpt"] for f in false_heading_candidates] == [
        "Волонтёрство на EXPO 2027 в Белграде"
    ], false_heading_candidates
    assert false_heading_candidates[0]["line"] not in structural_scope["structural_heading_lines"]
    latin_candidates = [
        f["excerpt"] for f in structural_report["findings"]
        if f["rule_id"] == "RU-LEX-LATIN-IN-RUSSIAN"
    ]
    assert latin_candidates == ["workshop"], latin_candidates
    assert "Видимый текст workshop" in structural_text
    assert "playmakers" not in structural_text
    assert "kosibreti" not in structural_text
    assert "hidden(term)" not in structural_text
    masked = mask_editorial_addresses(
        "Почта: name+alias@example.org.\nСайт: (https://example.org/a(b)), далее."
    )
    assert masked == (
        "Почта: " + " " * len("name+alias@example.org")
        + ".\nСайт: (" + " " * len("https://example.org/a(b)") + "), далее."
    ), repr(masked)
    adjacent = "[ссылка](https://example.org)workshop — обычное слово."
    assert mask_editorial_addresses(adjacent) == (
        "[ссылка](" + " " * len("https://example.org") + ")workshop — обычное слово."
    )
    malformed = "](" * 10000 + "видимый текст"
    assert mask_editorial_addresses(malformed) == malformed
    assert mask_editorial_addresses("[текст](/a(b(c))/)следом") == (
        "[текст](" + " " * len("/a(b(c))/") + ")следом"
    )
    # If a title shares a line with actual prose it is not an isolated rubric.
    shared_text, shared_scope = editorial_input(
        '<Aside title="Выбор процедуры">Текст в той же строке.</Aside>'
    )
    assert not shared_scope["structural_heading_lines"], shared_scope
    assert "Текст в той же строке." in shared_text

    sample = {
        "path": "src/content/docs/test/index.mdx",
        "finding": {
            "reviewer_id": "chukovsky",
            "library_id": "chukovsky",
            "rule_id": "CHUK-TEST",
            "phenomenon_id": "editing.action_hidden_in_nominalization",
            "display_rule_ru": "Тяжёлая конструкция",
            "excerpt": "Проведение проверки осуществляется комиссией.",
            "reason": "Проверьте, можно ли заменить существительное действием.",
            "verdict": "REVIEW",
        },
    }
    rendered = render_editor_section(
        3,
        EDITOR_INDEX["chukovsky"],
        [sample],
        1,
        False,
    )
    assert "### 3. 🪶 Корней Чуковский" in rendered
    assert locate_inline_line("Служебный текст.\nФраза для проверки 123.\n", "Фраза для проверки 123.", "Фраза для проверки 123.") == 2
    assert locate_inline_line("Фраза для проверки 123.\nФраза для проверки 123.", "Фраза для проверки 123.", "Фраза для проверки 123.") is None
    assert locate_inline_line("ß" * 40 + "\nФраза для проверки 123.\nТретья строка.", "Фраза для проверки 123.", "Фраза для проверки 123.") == 2
    common = "Начало длинного замечания " * 10
    notes = []
    for suffix in ("первое", "второе"):
        snippet = common + suffix
        notes.append(inline_suggestion(
            "src/content/docs/example.mdx",
            {**sample["finding"], "excerpt": snippet},
            snippet, snippet,
        ))
    assert notes[0]["id"] != notes[1]["id"]
    literal = r"Текст с литералом \n в примере."
    note = inline_suggestion("src/content/docs/example.mdx",
        {**sample["finding"], "excerpt": literal}, literal, literal)
    assert literal in note["body"]
    assert "Тяжёлая конструкция" in rendered
    assert "SINGLE_REVIEW" not in rendered
    assert "→ REVIEW" not in rendered

    return {
        "humanizer_sha": humanizer_sha(root),
        "mode": title_report.get("mode"),
        "style": title_report.get("style", {}).get("id"),
        "register": title_report.get("register"),
        "evidence_request": title_report.get("evidence_request"),
        "libraries": libraries,
        "scope": title_scope["scope"],
        "frontmatter_excluded": title_scope["frontmatter_excluded"],
        "detected_rule": "ILY-M01",
        "title_test_rule": "ILY-M01",
        "description_test_rule": "ILY-M01",
        "structured_heading_false_positive": False,
        "address_false_positive": False,
        "unmarked_body_heading_preserved": True,
        "visible_link_text_preserved": True,
        "metadata_false_positive": False,
        "mdx_syntax_excluded": visible_props_scope["mdx_syntax_excluded"],
        "technical_props_false_positive": False,
        "visible_props_included": True,
        "component_children_included": True,
        "smarttable_content_excluded": True,
        "template_expression_excluded": True,
        "js_comments_ignored": True,
        "body_chars_checked": title_scope["body_chars"],
        "review_title": PUBLIC_TITLE,
        "editor_count": len(EDITORS),
        "public_machine_status_exposed": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--humanizer-root", type=Path, required=True)
    parser.add_argument("--base-root", type=Path)
    parser.add_argument("--head-root", type=Path)
    parser.add_argument("--files", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--inline-output", type=Path)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    humanizer = load_humanizer(args.humanizer_root)
    if args.self_test:
        print(json.dumps(self_test(humanizer, args.humanizer_root), ensure_ascii=False, indent=2))
        return 0

    missing = [
        name
        for name in ("base_root", "head_root", "files", "output")
        if getattr(args, name) is None
    ]
    if missing:
        parser.error(
            "обязательные параметры вне --self-test: "
            + ", ".join("--" + name.replace("_", "-") for name in missing)
        )

    inline: list[dict] = []
    comment = build_comment(
        humanizer,
        args.humanizer_root,
        args.base_root,
        args.head_root,
        args.files,
        inline,
    )
    args.output.write_text(comment, encoding="utf-8")
    if args.inline_output is not None:
        args.inline_output.write_text(
            json.dumps(inline, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
