"""Authoritative discovery and construction of existing native math templates.

This catalog describes operations, not another math model. Qt binds dialog IDs;
callers supply size and short-lived nested-carrier policy explicitly.
"""

from dataclasses import dataclass
from types import MappingProxyType
import unicodedata

from . import math_layout as ml
from .model_atoms import Glyph, MathContainer
from .math_syntax import ellipsis_matrix_cells, nested_radical_level_index


@dataclass(frozen=True, slots=True)
class MathTemplate:
    id: str
    label: str
    model_type: type
    initial_slot: str | None
    direct: bool
    aliases: tuple
    keywords: tuple
    defaults: tuple
    palette_order: int | None = None
    wrap: str | None = None
    document_only: bool = False
    palette_label: str = ""
    palette_keywords: str = ""

    @property
    def command_id(self):
        return "INSERT_" + self.id.upper()

    @property
    def dialog_id(self):
        return self.id

    @property
    def figure_tool(self):
        return None if self.document_only else "math_" + self.id

    def parameters(self):
        return dict(self.defaults)

    @property
    def search_text(self):
        return " ".join((self.label, *self.aliases, *self.keywords))


def normalize_query(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


_BRACKETS = (
    ("brackets", None),
    ("bracket_exponent", None),
    ("bracket_subscript", None),
)
_BOUNDS = (("lower", None), ("upper", None))


def _entry(
    id,
    label,
    model,
    slot,
    direct,
    aliases,
    keywords,
    defaults,
    palette=None,
    wrap=None,
    document_only=False,
):
    order, palette_label, palette_keywords = (
        palette if palette is not None else (None, "", "")
    )
    return MathTemplate(
        id,
        label,
        model,
        slot,
        direct,
        tuple(aliases),
        tuple(keywords),
        tuple(defaults),
        order,
        wrap,
        document_only,
        palette_label,
        palette_keywords,
    )


_TEMPLATES = (
    _entry(
        "fraction",
        "Fraction",
        ml.Fraction,
        "numerator",
        True,
        ("frac", "fraction"),
        ("divide", "ratio", "over"),
        (("numerator", ""), ("denominator", "")) + _BRACKETS,
        (0, "Insert Fraction", "frac divide ratio over"),
        "fraction",
    ),
    _entry(
        "continued_fraction",
        "Continued Fraction",
        ml.Fraction,
        "numerator",
        False,
        ("cfrac", "continued fraction"),
        ("nested", "fraction"),
        (("terms", None),) + _BRACKETS,
    ),
    _entry(
        "sqrt",
        "Radical (Square Root)",
        ml.Sqrt,
        "radicand",
        True,
        ("sqrt", "square root", "radical", "√"),
        ("root", "surd"),
        (("radicand", ""), ("index", None)) + _BRACKETS,
        (1, "Insert Square Root", "radical root surd"),
        "sqrt",
    ),
    _entry(
        "nested_radical",
        "Nested Radical",
        ml.Sqrt,
        "radicand",
        False,
        ("nested radical", "continued root"),
        ("root", "radical"),
        (("terms", None),) + _BRACKETS,
    ),
    _entry(
        "integral",
        "Integral",
        ml.Integral,
        "integrand",
        True,
        ("integral", "integrate", "∫"),
        ("area", "bounds"),
        (("integrand", ""),)
        + _BOUNDS
        + (("variant", None),)
        + _BRACKETS
        + (("inline", False),),
        (4, "Insert Integral", "integrate area"),
    ),
    _entry(
        "sum",
        "Sum",
        ml.Sum,
        "summand",
        True,
        ("sum", "summation", "sigma", "∑"),
        ("series", "bounds"),
        (("summand", ""),) + _BOUNDS + _BRACKETS + (("op", "sum"), ("inline", False)),
        (2, "Insert Summation", "sigma sum series"),
    ),
    _entry(
        "product",
        "Product",
        ml.Product,
        "multiplicand",
        True,
        ("product", "prod", "∏"),
        ("pi", "bounds"),
        (("multiplicand", ""),)
        + _BOUNDS
        + _BRACKETS
        + (("op", "prod"), ("inline", False)),
        (3, "Insert Product", "pi product"),
    ),
    _entry(
        "limit",
        "Limit",
        ml.Limit,
        "function",
        True,
        ("limit", "lim"),
        ("approach",),
        (("function", ""), ("approach", None))
        + _BRACKETS
        + (("op", "lim"), ("inline", False)),
        (5, "Insert Limit", "lim approach"),
    ),
    _entry(
        "matrix",
        "Matrix",
        ml.Matrix,
        "cell:0:0",
        False,
        ("matrix",),
        ("grid", "cells"),
        (("cells", None), ("bracket", "square"), ("align", None)),
    ),
    _entry(
        "ellipsis_matrix",
        "General Matrix",
        ml.Matrix,
        "cell:0:0",
        False,
        ("general matrix", "ellipsis matrix"),
        ("matrix", "grid", "ellipsis"),
        (("rows", 3), ("cols", 3), ("symbol", "a"), ("bracket", "square")),
    ),
    _entry(
        "array",
        "Array",
        ml.Array,
        "cell:0:0",
        False,
        ("array",),
        ("matrix", "grid", "rules"),
        (
            ("cells", None),
            ("bracket", "none"),
            ("align", None),
            ("col_rules", None),
            ("row_rules", None),
        ),
    ),
    _entry(
        "cases",
        "Cases",
        ml.Cases,
        "value:0",
        False,
        ("cases", "piecewise"),
        ("condition", "rows"),
        (("rows", None), ("align", None), ("brace_side", None)),
    ),
    _entry(
        "aligned",
        "Aligned",
        ml.Aligned,
        "left:0",
        False,
        ("aligned",),
        ("equations", "rows", "alignment"),
        (("rows", None),),
    ),
    _entry(
        "gathered",
        "Gathered",
        ml.Gathered,
        "row:0",
        False,
        ("gathered",),
        ("equations", "rows", "center"),
        (("rows", None),),
    ),
    _entry(
        "vector",
        "Vector",
        ml.Vector,
        "content",
        True,
        ("vector", "vec"),
        ("arrow", "accent"),
        (("content", ""), ("accent", None), ("extra", None)) + _BRACKETS,
        (6, "Insert Vector", "arrow vec"),
        "vector",
    ),
    _entry(
        "brace",
        "Brace",
        ml.OverUnderBrace,
        "content",
        True,
        ("brace", "overbrace"),
        ("underbrace", "group", "annotation"),
        (("content", ""), ("orientation", None), ("label", None)) + _BRACKETS,
        (7, "Insert Brace", "overbrace underbrace group"),
        "brace",
    ),
    _entry(
        "differential",
        "Differential",
        ml.Differential,
        "operand",
        True,
        ("differential", "derivative"),
        ("dx", "partial"),
        (("operand", ""), ("op", None)) + _BRACKETS,
        (8, "Insert Differential", "derivative dx differential"),
    ),
    _entry(
        "line_break",
        "Line Break",
        ml.LineBreak,
        None,
        False,
        ("line break", "rule"),
        ("column", "separator"),
        (
            ("style", "solid-rule"),
            ("thickness_pt", 0.5),
            ("space_pt", 12.0),
            ("color", None),
        ),
        document_only=True,
    ),
)


class MathTemplateRegistry:
    def __init__(self, entries=_TEMPLATES):
        rows = tuple(entries)
        by_id = {}
        aliases = {}
        keywords = {}
        for entry in rows:
            if type(entry) is not MathTemplate or entry.id in by_id:
                raise ValueError("Invalid or duplicate math template ID")
            if ml.math_structure_type(entry.model_type.KIND) is not entry.model_type:
                raise ValueError("A template requires a registered native model")
            by_id[entry.id] = entry
            for text in entry.aliases:
                name = normalize_query(text)
                if not name or name in aliases:
                    raise ValueError(
                        "Duplicate normalized math template alias: " + name
                    )
                aliases[name] = entry.id
            for text in entry.keywords:
                keywords.setdefault(normalize_query(text), []).append(entry.id)
        self.entries = rows
        self.by_id = MappingProxyType(by_id)
        self.aliases = MappingProxyType(aliases)
        self.keyword_index = MappingProxyType(
            {k: tuple(v) for k, v in keywords.items()}
        )
        self.model_only = MappingProxyType(
            {c.KIND: c for c in (ml.Stack, ml.SizedDelimiter)}
        )
        if {e.model_type for e in rows} | set(self.model_only.values()) != set(
            ml.math_structure_types()
        ):
            raise ValueError(
                "Math catalog does not cover all registered structure kinds"
            )

    def get(self, template_id):
        return self.by_id.get(template_id)

    def for_command(self, command_id):
        return next((e for e in self.entries if e.command_id == command_id), None)

    def menu_entries(self):
        return tuple(e for e in self.entries if not e.document_only)

    def palette_entries(self):
        return tuple(
            sorted(
                (e for e in self.entries if e.palette_order is not None),
                key=lambda e: e.palette_order,
            )
        )


MATH_TEMPLATES = MathTemplateRegistry()


class TemplateBuildError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def ellipsis_cells(rows, cols, symbol):
    return [
        [[Glyph(ch) for ch in text] for text in row]
        for row in ellipsis_matrix_cells(rows, cols, symbol)
    ]


def build_template(
    template_id, fields, size_pt, *, nested_carrier=MathContainer, column_width=400.0
):
    entry = MATH_TEMPLATES.get(template_id)
    if entry is None:
        raise ValueError("Unknown math template: " + str(template_id))
    size_pt = ml.normalized_math_size_pt(size_pt)
    values = entry.parameters()
    values.update(fields)
    if template_id in ("continued_fraction", "nested_radical"):
        terms = values.pop("terms")
        if not terms:
            raise TemplateBuildError("no_terms")
        inner = None
        for level in reversed(terms[1:]):
            if template_id == "continued_fraction":
                num = list(level.get("num", []))
                den = list(level.get("den", []))
                inner = ml.Fraction(
                    num,
                    den + ([nested_carrier(inner)] if inner is not None else []),
                    size_pt=size_pt,
                )
            else:
                term = list(level.get("term", []))
                index = nested_radical_level_index(level)
                inner = ml.Sqrt(
                    term + ([nested_carrier(inner)] if inner is not None else []),
                    index=index,
                    size_pt=size_pt,
                )
        top = terms[0]
        if template_id == "continued_fraction":
            return ml.Fraction(
                list(top.get("num", [])),
                list(top.get("den", []))
                + ([nested_carrier(inner)] if inner is not None else []),
                size_pt=size_pt,
                **values,
            )
        return ml.Sqrt(
            list(top.get("term", []))
            + ([nested_carrier(inner)] if inner is not None else []),
            index=nested_radical_level_index(top),
            size_pt=size_pt,
            **values,
        )
    if template_id == "ellipsis_matrix":
        try:
            rows = int(values.pop("rows"))
            cols = int(values.pop("cols"))
        except (TypeError, ValueError):
            raise TemplateBuildError("invalid_dimensions") from None
        if rows < 3 or cols < 3:
            raise TemplateBuildError("dimensions_too_small")
        symbol = (values.pop("symbol") or "a").strip() or "a"
        return ml.Matrix(ellipsis_cells(rows, cols, symbol), size_pt=size_pt, **values)
    if template_id in ("matrix", "array") and not values.get("cells"):
        raise TemplateBuildError("no_cells")
    if template_id in ("cases", "aligned", "gathered") and not values.get("rows"):
        raise TemplateBuildError("no_rows")
    if template_id == "line_break":
        values.pop("color", None)
        values["thickness_pt"] = float(values["thickness_pt"])
        values["space_pt"] = float(values["space_pt"])
        return ml.LineBreak(width_pt=column_width, size_pt=size_pt, **values)
    omitted = {
        "vector": "accent",
        "brace": "orientation",
        "integral": "variant",
        "differential": "op",
    }.get(template_id)
    if omitted is not None and values.get(omitted) is None:
        values.pop(omitted, None)
    if "inline" in values:
        values["inline"] = bool(values["inline"])
    return entry.model_type(size_pt=size_pt, **values)
