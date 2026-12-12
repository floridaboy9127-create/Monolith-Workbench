"""Existing model operations used by a protected project's typed edit surface."""

from dataclasses import dataclass
import hashlib
import json

from .model_atoms import FloatingObject, Glyph, glyph_from_dict, glyph_runs, glyph_to_dict
from .protected_project import MAX_EDIT_FIELDS, ProtectedProjectError


@dataclass(frozen=True)
class EditField:
    key: str
    kind: str
    page: int
    start: int
    stop: int
    text: str
    record: dict

    def public(self, overlay):
        return {"id": self.key, "kind": "text" if self.kind == "t" else "latex",
                "page": self.page + 1, "text": overlay.get(self.key, self.text)}


def _field(kind, page, start, stop, text, record):
    encoded = json.dumps([kind, page, start, stop, text, record], sort_keys=True,
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    key = f"{kind}:{page}:{start}:{hashlib.sha256(encoded).hexdigest()}"
    return EditField(key, kind, page, start, stop, text, record)


def _latex_source(record):
    block = record.get("latex_block")
    if isinstance(block, dict) and isinstance(block.get("source"), str):
        return block["source"]
    return None


def fields_for_document(document):
    """Expose plain runs and LaTeX source. Structured neighbors stay in the model."""
    fields = []
    for index, page in enumerate(document.pages):
        has_prose = False
        for start, stop, first, plain in glyph_runs(page.glyphs):
            if plain:
                text = "".join(g.char for g in page.glyphs[start:stop])
                fields.append(_field("t", index, start, stop, text, first))
                has_prose = True
            else:
                source = _latex_source(first)
                if source is not None:
                    fields.append(_field("l", index, start, stop, source, first))
            if len(fields) > MAX_EDIT_FIELDS:
                raise ProtectedProjectError("This revision has too many editable sections.")
        if not has_prose:
            end = len(page.glyphs)
            fields.append(_field("t", index, end, end, "", glyph_to_dict(Glyph(" "))))
        for position, floating in enumerate(page.floats):
            record = floating.to_dict()
            source = _latex_source(record["content"])
            if source is not None:
                fields.append(_field("f", index, position, position + 1, source, record))
            if len(fields) > MAX_EDIT_FIELDS:
                raise ProtectedProjectError("This revision has too many editable sections.")
    if len(fields) > MAX_EDIT_FIELDS:
        raise ProtectedProjectError("This revision has too many editable sections.")
    return fields


def _with_latex_source(record, text):
    # Dimensions measured for the old source are a renderer cache.
    block = {k: v for k, v in record["latex_block"].items()
             if k not in ("intrinsic_w_pt", "intrinsic_h_pt")}
    return {**record, "latex_block": {**block, "source": text}}


def apply_protected_edits(document, fields, edits, policy):
    """Validate all anchors, then apply right-to-left through the model's splices."""
    by_key = {field.key: field for field in fields}
    if not edits.keys() <= by_key.keys():
        raise ProtectedProjectError("A protected edit no longer matches its original section.")
    glyphs = sum(len(page.glyphs) for page in document.pages)
    changed = []
    for key, text in edits.items():
        field = by_key[key]
        if text == field.text:
            continue
        if field.kind == "t":
            glyphs += len(text) - (field.stop - field.start)
        elif len(text) > policy.max_raw_source_chars:
            raise ProtectedProjectError("A LaTeX edit exceeds the shared source limit.")
        changed.append((field, text))
    if glyphs > policy.max_total_glyphs:
        raise ProtectedProjectError("The protected edits exceed the document's glyph limit.")
    for field, text in sorted(changed, key=lambda item: (item[0].page, item[0].start), reverse=True):
        if field.kind == "f":
            content = _with_latex_source(field.record["content"], text)
            floating = FloatingObject.from_dict({**field.record, "content": content})
            document.replace_float(field.page, field.start, floating)
        elif field.kind == "l":
            glyph = glyph_from_dict(_with_latex_source(field.record, text))
            document.replace_glyph_range(field.page, field.start, field.stop, [glyph])
        else:
            replacements = [glyph_from_dict({**field.record, "char": char}) for char in text]
            document.replace_glyph_range(field.page, field.start, field.stop, replacements)
