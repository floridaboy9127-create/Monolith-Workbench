"""Compare logical document content independently of the editor and Qt."""

from difflib import SequenceMatcher
import json

from .model_atoms import LINE_BREAK_CHARS, is_plain_glyph_dict


_EDITOR_FIELDS = {
    "active_idx", "app", "format_version", "imports", "layout_pending_from",
    "pages", "pen", "saved_at", "show_nonprinting_marks", "snapshot",
    "snapshot_reason",
}
_ATOM_LABELS = {
    "cite_key": "Citation", "cite_keys": "Citation", "eq_ref": "Equation reference",
    "figure": "Figure", "footnote": "Footnote", "latex_block": "LaTeX block",
    "margin_note": "Margin note", "math_structure": "Equation", "media": "Media",
    "table": "Table", "text_box": "Text box",
}
_BREAK_MARKS = {"\n": "¶", "\r": "␍", "\f": "␌", "\u2029": "¶",
                **dict.fromkeys(LINE_BREAK_CHARS, "↵")}
_MATCH_WORK_LIMIT = 2_000_000


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _detail(key, record):
    """A visible line for a non-prose part of the project."""
    return ((f"{key}  {_json(record)}", key),)


def _lines(payload):
    """Logical paragraphs plus readable structured content and settings."""
    rows = []
    runs = []
    parts = []
    style = None

    def flush_run():
        if parts:
            runs.append(("".join(parts), style))
            parts.clear()

    def flush_line():
        flush_run()
        if runs:
            rows.append(tuple(runs))
            runs.clear()

    def add(text, next_style):
        nonlocal style
        if style != next_style:
            flush_run()
            style = next_style
        parts.append(text)

    floats = []
    for index, page in enumerate(payload["pages"]):
        if index and not page.get("auto"):
            flush_line()
            rows.append((("— Page break —", "page-break"),))
        if "source" in page:
            flush_line()
            rows.append(_detail("Source page", page["source"]))
        for entry in page["glyphs"]:
            fields = {key: value for key, value in entry.items() if key != "char"}
            if is_plain_glyph_dict(entry):
                formatting = _json(fields)
                start = 0
                text = entry["char"]
                for end, char in enumerate(text):
                    if char in _BREAK_MARKS:
                        if start < end:
                            add(text[start:end], formatting)
                        add(_BREAK_MARKS[char], ("break", char, formatting))
                        flush_line()
                        start = end + 1
                if start < len(text):
                    add(text[start:], formatting)
            else:
                flush_line()
                rows.extend(_atom_lines(fields))
        floats.extend((index + 1, item) for item in page.get("floats", ()))
    flush_line()
    for page_number, item in floats:
        fields = {key: value for key, value in item["content"].items() if key != "char"}
        rows.append(_detail("Floating placement", {
            "page": page_number, **{key: value for key, value in item.items()
                                    if key != "content"},
        }))
        rows.extend(_atom_lines(fields))
    rows.extend(_detail(key.replace("_", " ").capitalize(), payload[key])
                for key in sorted(payload.keys() - _EDITOR_FIELDS))
    return rows


def _atom_lines(fields):
    fields = dict(fields)
    kind = next((key for key in _ATOM_LABELS if key in fields), None)
    title = _ATOM_LABELS.get(kind, "Object")
    if kind == "latex_block":
        block = dict(fields.pop(kind))
        source = block.pop("source", "")
        # The measured box is a cache of the rendered block.
        block.pop("intrinsic_w_pt", None)
        block.pop("intrinsic_h_pt", None)
        yield _detail(title, {**fields, **block})
        for line in source.split("\n"):
            shown = "".join(_BREAK_MARKS.get(ch, ch) for ch in line)
            yield ((shown or " ", "latex-source"),)
    else:
        yield _detail(title, fields)


def _opcodes(before, after):
    """Trim equal ends and cap the work of matching a changed region."""
    start = 0
    limit = min(len(before), len(after))
    while start < limit and before[start] == after[start]:
        start += 1
    if start:
        yield "equal", 0, start, 0, start
    tail = 0
    while tail < limit - start and before[-tail - 1] == after[-tail - 1]:
        tail += 1
    old_end, new_end = len(before) - tail, len(after) - tail
    old_count, new_count = old_end - start, new_end - start
    if old_count and new_count and old_count * new_count <= _MATCH_WORK_LIMIT:
        matcher = SequenceMatcher(None, before[start:old_end], after[start:new_end],
                                  autojunk=False)
        for tag, a, b, c, d in matcher.get_opcodes():
            yield tag, start + a, start + b, start + c, start + d
    elif old_count or new_count:
        yield "replace", start, old_end, start, new_end
    if tail:
        yield "equal", old_end, len(before), new_end, len(after)


def _spans(row, equal):
    return (("".join(text for text, _ in row), equal),) if row else ()


def _characters(row):
    return [(ch, style) for text, style in row for ch in text]


def _changed_row(before, after):
    if before == after:
        same = _spans(before, True)
        return same, same
    if not before or not after:
        return _spans(before, False), _spans(after, False)
    old, new = _characters(before), _characters(after)
    left, right = [], []
    for tag, a, b, c, d in _opcodes(old, new):
        if a < b:
            left.append(("".join(ch for ch, _ in old[a:b]), tag == "equal"))
        if c < d:
            right.append(("".join(ch for ch, _ in new[c:d]), tag == "equal"))
    return tuple(left), tuple(right)


def compare(before, after):
    """Yield aligned rows of (text, matches) spans for each comparison pane."""
    yield from compare_lines(source_lines(before), source_lines(after))


def source_lines(payload):
    """Produce logical runs without exposing editor or document objects."""
    return _lines(payload)


def compare_lines(old, new):
    """Align prepared logical runs using the same algorithm as local diff."""
    for tag, a, b, c, d in _opcodes(old, new):
        if tag == "equal":
            for row in old[a:b]:
                same = _spans(row, True)
                yield same, same
        else:
            for offset in range(max(b - a, d - c)):
                yield _changed_row(old[a + offset] if a + offset < b else (),
                                   new[c + offset] if c + offset < d else ())
