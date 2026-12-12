# -*- coding: utf-8 -*-
"""The table atom: a grid of cells embedded in the document flow.

A table mirrors the embeddable-atom contract used by the figure and math atoms
-- ``get_size`` / ``baseline_ascent_pt`` / ``baseline_descent_pt`` / ``draw`` /
``to_latex`` / ``to_dict`` / ``from_dict`` -- so it flows, paints, serialises
and exports through exactly the same document seams.

It is kept in its own module, deliberately decoupled from ``draw_model``: a
table is a layout grid of atoms, not a drawing in figure space, so it shares
none of the ``DrawPrimitive`` machinery (different coordinate space, different
draw signature, different export).

Cell sizing is estimated from the document font size and the character count
(the same metrics-free approach the figure text primitive uses), so the model
stays pure-Python -- no Qt, no font metrics object -- and ``get_size`` and
``draw`` compute identical geometry, keeping painted cells inside the reserved
box.  Geometry scales with ``size_pt`` so a table grows with the surrounding
text, like a math atom (unlike a fixed-point-size figure).
"""

import math
import uuid

from .latex_escape import escape_latex
from .value_guards import finite_or, strict_bool, valid_text

# Geometry, as fractions of the document font size (points).
_TABLE_CHAR_W_FRAC = 0.5        # estimated advance per character
_TABLE_MIN_CELL_W_FRAC = 1.2    # minimum cell content width (very short text)
_TABLE_LINE_H_FRAC = 1.2        # text line height
_TABLE_PAD_FRAC = 0.35          # padding inside a cell, each side
# Border stroke width, in document points (scaled by the viewport at draw time).
# NOT a fitted value: a table rule is not a glyph, so no TFM governs it -- its
# authority is the LaTeX kernel dimension \arrayrulewidth, which the `tabular`
# the export emits strokes every \hline and every `|` column rule at.  Measured
# under the export's own class and font (article 10pt + T1 + lmodern):
#     \the\arrayrulewidth   -> 0.4pt
#     \number\arrayrulewidth -> 26214 sp   (0.4pt scans to the same 26214 sp)
# The prior 0.6 was a fitted constant with no source; at 39322 sp it stood
# 13108 sp clear of the rule the exported tabular actually draws.
TABLE_RULE_PT = 0.4

# --- Table-cell text metrics port ----------------------------------------
# Legacy process-wide compatibility provider of routed-serif cell metrics.
# Production selects this through an immutable MetricsContext; this value
# remains for headless/external callers of the historical setter.  The
# the Qt-free table model can size, paint and caret every text cell from the SAME
# EC-LM TFM run layout create_text_runs paints -- the converted metric the PDF
# renders in lmodern -- instead of a char-count estimate.  When neither a
# context nor this compatibility value is installed --
# headless render, LaTeX export, tests, a legacy load -- the model falls back to
# its char-count estimate, byte-for-byte as before.  The provider exposes a
# single method ``cell_text(text, size_pt) -> (advance_width_pt, advances_pt)
# | None`` where advance_width_pt is the total advance width (figure points) and
# advances_pt is the per-character advance (kern included) in glyph order.
_TABLE_CELL_METRICS = None

# How many sizes one table keeps its measured geometry for (TableModel._layout):
# a table is laid out at its body size, and at a few more while a zoom or a
# scaled export measures it -- kept small, since a table is a value object
# replaced on every edit.
_TABLE_LAYOUT_MEMO_SIZES = 8


def set_table_cell_metrics(provider):
    """Install (or clear) the legacy process-wide compatibility provider.

    Production application composition uses :class:`MetricsContext`; this
    setter remains for external/headless integrations and is Qt-free.
    """
    global _TABLE_CELL_METRICS
    _TABLE_CELL_METRICS = provider


def get_table_cell_metrics():
    """The currently installed table-cell text metrics provider, or None when the
    model is running on its char-count estimate (no provider installed)."""
    from .metrics_scope import current_metrics_context
    context = current_metrics_context()
    if context is not None:
        return context.table_cell_metrics
    return _TABLE_CELL_METRICS


def _measured_cell_text(text, size_pt, context=None):
    """The REAL ``(advance_width_pt, advances_pt)`` of ``text`` drawn at
    ``size_pt`` from the installed table-cell metrics provider, or ``None`` when
    no provider is installed or the measurement is unavailable / degenerate -- in
    which case the caller uses its char-count estimate.  Fully guarded: a
    provider fault, a non-finite or non-positive width, an advance list whose
    length does not match the text, or a non-finite / negative advance can never
    reach the geometry, so a bad measurement degrades to the estimate rather than
    mis-sizing a cell or mis-placing a caret.

    M-04 (2026-09-11 audit) fix, stage two: ``context``, when given, is an
    explicit metrics source consulted INSTEAD OF the process-wide
    ``_TABLE_CELL_METRICS`` singleton -- any object exposing a
    ``table_cell_metrics`` attribute with the same ``cell_text(text,
    size_pt) -> (advance_width_pt, advances_pt) | None`` contract as the
    installed provider (a ``monolith_core.metrics_context.MetricsContext``
    snapshot is the intended one, but nothing here imports or requires
    that exact type -- duck-typed, exactly like ``draw_primitives``'s
    identical fix). Every existing caller passes no ``context`` and is
    completely unaffected -- this default preserves today's
    process-wide-singleton behavior exactly."""
    provider = (context.table_cell_metrics if context is not None
                else get_table_cell_metrics())
    if provider is None:
        return None
    if not text:
        return None
    try:
        sp = float(size_pt)
    except (TypeError, ValueError):
        return None
    if not (sp > 0.0):
        return None
    try:
        res = provider.cell_text(text, sp)
    except Exception:
        return None
    if res is None:
        return None
    try:
        width = float(res[0])
        advances = [float(a) for a in res[1]]
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if len(advances) != len(text):
        return None
    if not math.isfinite(width) or width <= 0.0:
        return None
    for a in advances:
        if not math.isfinite(a) or a < 0.0:
            return None
    return (width, advances)


def _new_table_id():
    """A short, stable id (mirrors the drawing primitives' id scheme without
    importing from that module, so the two stay decoupled)."""
    return uuid.uuid4().hex[:10]


class TableCell:
    """One cell's content: plain text, or a nested embeddable atom.

    `kind` is "text" | "math" | "figure" | "unknown".  A "text" cell carries
    `text`; a "math" or "figure" cell carries `structure` -- any object
    implementing the embeddable contract (get_size / draw / to_latex /
    to_dict). An "unknown" cell (DP-N-01 audit fix) carries `source_dict` --
    a corrupted or future-format structured cell's ORIGINAL entry, preserved
    verbatim so it round-trips losslessly on every subsequent save instead
    of being silently replaced with empty text, mirroring UnknownAtomGlyph's
    role for a top-level atom this build cannot reconstruct. The kind is
    stored explicitly (never inferred) so export $-wrapping and reconstruction
    dispatch are unambiguous.  A structured cell with no structure degrades to
    empty text, so a malformed cell can never crash sizing / paint / export.
    """
    __slots__ = ("kind", "text", "structure", "scale", "source_dict")

    def __init__(self, kind="text", text="", structure=None, scale=1.0,
                 source_dict=None):
        k = kind if kind in ("text", "math", "figure", "unknown") else "text"
        if k in ("math", "figure") and structure is None:
            k = "text"
        if k == "unknown" and not isinstance(source_dict, dict):
            k = "text"
        self.kind = k
        # QA-H1 (2026-09-06 audit): a lone UTF-16 surrogate reaching this
        # constructor was stored verbatim and only failed much later, at the
        # strict JSON writer's UTF-8 encode; valid_text closes that gap the
        # same way every other reused text field in this codebase already
        # does, falling back to "" (the same default model_document.py's
        # own plain-string fields use).
        self.text = valid_text(str(text), "") if k == "text" else ""
        self.structure = structure if k in ("math", "figure") else None
        # Shallow copy (JSON-derived data, never a live object), isolating
        # this cell's payload from whatever dict the caller passed in --
        # the same treatment UnknownAtomGlyph.__init__ gives source_dict.
        self.source_dict = dict(source_dict) if k == "unknown" else None
        # Per-cell font size as a RATIO to the table body size (1.0 = no
        # override).  The cell analogue of a math window's slot_sizes; it
        # composes when the whole table is resized.
        #
        # QA-H1 (2026-09-06 audit): the previous try/float()/else-1.0 form
        # rejected non-positive values only by accident of the `s > 0`
        # comparison always being False for NaN, but `float('inf') > 0.0` is
        # True, so positive infinity passed straight through. finite_or's
        # explicit math.isfinite check closes that gap while leaving every
        # already-accepted finite value unchanged.
        self.scale = finite_or(scale, 1.0, floor=0.0, strict_floor=True)

    @classmethod
    def make_text(cls, text=""):
        return cls("text", text=text)

    @classmethod
    def make_math(cls, structure):
        return cls("math", structure=structure)

    @classmethod
    def make_figure(cls, structure):
        return cls("figure", structure=structure)

    @classmethod
    def make_unknown(cls, source_dict):
        """A cell preserving a corrupted/future-format entry verbatim
        (DP-N-01 audit fix) -- see the class docstring."""
        return cls("unknown", source_dict=source_dict)

    def with_scale(self, scale):
        """A copy of this cell with its per-cell font scale set to `scale`
        (a ratio to the table body size); the content is unchanged.  The
        cell analogue of cloning a math atom with a window override."""
        if self.kind == "text":
            return TableCell("text", text=self.text, scale=scale)
        if self.kind == "unknown":
            return TableCell("unknown", source_dict=self.source_dict,
                             scale=scale)
        return TableCell(self.kind, structure=self.structure, scale=scale)

    def is_empty(self):
        return self.kind == "text" and self.text == ""

    def to_serialisable(self):
        """A bare str for a text cell (byte-compatible with the original text-only
        on-disk form); the ORIGINAL entry verbatim for an unknown cell
        (DP-N-01 audit fix -- it already carries whatever 'cell_kind' /
        'structure' / 'scale' fields it arrived with, so re-emitting it as-is
        is what makes the round-trip lossless); else a dict carrying the
        kind + the nested structure's own dict."""
        if self.kind == "text":
            if self.scale == 1.0:
                return self.text
            return {"cell_kind": "text", "text": self.text,
                    "scale": self.scale}
        if self.kind == "unknown":
            return dict(self.source_dict)
        out = {"cell_kind": self.kind,
               "structure": self.structure.to_dict()}
        if self.scale != 1.0:
            out["scale"] = self.scale
        return out

    @classmethod
    def from_serialisable(cls, entry):
        """Rebuild from a stored entry: a str -> text cell (back-compat); a dict
        -> reconstruct the nested structure by kind via local imports (so this
        module stays importable without draw_model / math_engine, mirroring
        glyph_from_dict's one-way dependency).

        DP-N-01 (audit fix): an unrecoverable structure, or an unrecognised
        'cell_kind', now falls back to an UNKNOWN cell carrying the original
        entry verbatim -- not an empty text cell -- so a corrupted or
        future-format cell round-trips losslessly instead of being silently
        replaced (a single such cell no longer needs to lose its own data;
        every OTHER cell in the table was already, and remains, decoded
        independently of it)."""
        if isinstance(entry, dict):
            ck = entry.get("cell_kind")
            sd = entry.get("structure")
            sc = entry.get("scale", 1.0)
            try:
                if ck == "figure":
                    from .draw_model import Figure
                    return cls("figure", structure=Figure.from_dict(sd),
                               scale=sc)
                if ck == "math":
                    from .math_engine import MathStructure
                    return cls("math",
                               structure=MathStructure.from_dict(sd),
                               scale=sc)
                if ck == "text":
                    return cls("text", text=entry.get("text", ""),
                               scale=sc)
            except Exception:
                return cls("unknown", source_dict=entry, scale=sc)
            return cls("unknown", source_dict=entry, scale=sc)
        return cls("text", text="" if entry is None else str(entry))

    def __eq__(self, other):
        if not isinstance(other, TableCell):
            return NotImplemented
        if self.kind != other.kind:
            return False
        if self.scale != other.scale:
            return False
        if self.kind == "text":
            return self.text == other.text
        if self.kind == "unknown":
            return self.source_dict == other.source_dict
        try:
            return self.structure.to_dict() == other.structure.to_dict()
        except Exception:
            return self.structure is other.structure

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self):
        if self.kind == "text":
            return "TableCell(text=%r)" % self.text
        return "TableCell(kind=%r)" % self.kind


class TableModel:
    """A rows x cols grid of cells.  Each cell holds text or a nested embeddable
    atom (a math or figure structure).

    An embeddable document atom itself: it reserves its box via ``get_size()``,
    paints via the canvas-adapter primitives (delegating to a nested structure's
    own draw() for non-text cells), and exports a LaTeX ``tabular``.
    """

    KIND = "table"

    # Absolute per-table safety ceiling on rows*cols, enforced BEFORE the grid
    # is materialised.  An independent backstop for any direct construction
    # path (a load that bypassed the document resource validator, or a
    # programmatic build); the validator remains the primary gate on the
    # untrusted-load path.  Set to twice the default document-wide rich-cell
    # budget (2,000,000) so a single legitimate table can never reach it, while
    # a declared 1e6 x 1e6 grid is refused before it can exhaust memory.
    MAX_CELLS = 4_000_000

    def __init__(self, rows=1, cols=1, cells=None, show_border=True, id=None,
                 max_width_pt=None):
        # Finding EXT-02 (2026-09-04 audit): `int(rows)` / `int(cols)` with
        # no guard raised a raw, undocumented TypeError for a list or dict
        # value (e.g. a corrupted or adversarial `from_dict` payload)
        # instead of degrading like every other coerced field in this
        # class already does. Mirrors the `try/float(...)/except
        # (TypeError, ValueError)` idiom used throughout this codebase's
        # other value objects, falling back to the same default this
        # parameter already documents.
        try:
            rows = int(rows)
        except (TypeError, ValueError):
            rows = 1
        try:
            cols = int(cols)
        except (TypeError, ValueError):
            cols = 1
        self.rows = max(1, rows)
        self.cols = max(1, cols)
        if self.rows * self.cols > self.MAX_CELLS:
            raise ValueError(
                "table dimensions exceed the maximum cell count: "
                "%d x %d = %d > %d"
                % (self.rows, self.cols,
                   self.rows * self.cols, self.MAX_CELLS))
        # C19-M-02 (2026-09-19 audit) fix: strict_bool accepts an already-real
        # bool unchanged (every live caller already passes one) and falls
        # back to the documented default (True) for anything else, so a
        # malformed persisted value (e.g. the string "false") can never be
        # accepted as truthy.
        self.show_border = strict_bool(show_border, True)
        self.cells = self._normalize_cells(cells)
        self.id = id or _new_table_id()
        # Transient LAYOUT CONSTRAINT, not content: the maximum OUTER width in
        # document points this table may occupy -- the document's printable
        # column, stamped by the model_document float sink (`_contain_float`).
        # None means unconstrained, which reproduces the historical geometry
        # exactly (an inline table, a headless render, a unit test, or any path
        # that never stamps a budget).  It is DELIBERATELY excluded from
        # __eq__-style content identity (the class has none -- it is identity-
        # compared) and from to_dict/from_dict: it is re-derived from the live
        # document margins on every float pass and on load, so persisting it
        # would risk a stale budget when a document is opened under different
        # margins.  Every structural copy (`_replaced`, the row/column edits,
        # `with_max_width`) carries it forward like `id`, so an in-cell edit that
        # rebuilds the table keeps wrapping to the same column before the sink
        # re-stamps it.
        self.max_width_pt = None
        if max_width_pt is not None:
            try:
                _mw = float(max_width_pt)
                if math.isfinite(_mw) and _mw > 0.0:
                    self.max_width_pt = _mw
            except (TypeError, ValueError):
                self.max_width_pt = None

    def _normalize_cells(self, cells):
        """A rows x cols grid of TableCell, always rectangular.  Each input
        entry may be a TableCell, a bare string (text), a serialised dict
        (a structured cell), or None -> empty; missing entries become empty
        text and extra rows/columns are dropped.

        Finding EXT-02 (2026-09-04 audit): `cells or []` only rescues a
        FALSY value -- a non-list truthy value (a string, a number, a
        dict) previously survived it and reached `len(src)` /
        indexing, raising an uncontrolled TypeError instead of degrading
        to the documented "missing entries become empty" behaviour. `src`
        and each `row_src` are now validated as actual lists before any
        length check or indexing touches them, so a malformed `cells`
        payload -- at either the outer (rows) or inner (row) level --
        degrades to empty exactly like an absent one already did."""
        src = cells if isinstance(cells, list) else []
        grid = []
        for r in range(self.rows):
            row_src = src[r] if r < len(src) else []
            row_src = row_src if isinstance(row_src, list) else []
            row = []
            for c in range(self.cols):
                entry = row_src[c] if c < len(row_src) else None
                if isinstance(entry, TableCell):
                    row.append(entry)
                else:
                    row.append(TableCell.from_serialisable(entry))
            grid.append(row)
        return grid

    def cell(self, r, c):
        """The TableCell at (r, c)."""
        return self.cells[r][c]

    def _replaced(self, r, c, new_cell):
        """A copy with cell (r, c) replaced (immutable-style update, like the
        primitives' translated/scaled), preserving the id and all other cells."""
        new = [row[:] for row in self.cells]
        if 0 <= r < self.rows and 0 <= c < self.cols:
            new[r][c] = new_cell
        return TableModel(self.rows, self.cols, new, self.show_border, self.id,
                          self.max_width_pt)

    def set_cell(self, r, c, text):
        """A copy with cell (r, c) set to plain `text`."""
        return self._replaced(r, c, TableCell.make_text(text))

    def set_cell_math(self, r, c, structure):
        """A copy with cell (r, c) set to a nested math atom."""
        return self._replaced(r, c, TableCell.make_math(structure))

    def set_cell_figure(self, r, c, structure):
        """A copy with cell (r, c) set to a nested figure atom."""
        return self._replaced(r, c, TableCell.make_figure(structure))

    def with_cell_scale(self, r, c, scale):
        """A copy with cell (r, c)'s per-cell font scale set to `scale` (a
        ratio to the table body size).  Immutable, like set_cell -- the
        table analogue of a math window's set_window_scale.  Out-of-range,
        or a scale that (after TableCell's own finite_or normalization)
        already matches the cell's current one -- P2-N-11, 2026-09-12
        audit fix -- -> the SAME table (identity preserved), like the
        other defensive edits, so the caller can detect the no-op."""
        if not (0 <= r < self.rows and 0 <= c < self.cols):
            return self
        current = self.cells[r][c]
        new_cell = current.with_scale(scale)
        if new_cell.scale == current.scale:
            return self
        return self._replaced(r, c, new_cell)

    def has_cell_override(self):
        """True iff any cell carries a per-cell font override (scale !=
        1.0).  The table analogue of a structure's slot_sizes truthiness:
        the PDF preamble queries it (through the document scan) to load
        graphicx only when a \\scalebox is actually emitted."""
        for row in self.cells:
            for cell in row:
                if getattr(cell, "scale", 1.0) != 1.0:
                    return True
        return False

    def with_max_width(self, max_width_pt):
        """A copy whose wrap budget -- the maximum OUTER width in document
        points -- is ``max_width_pt`` (``None`` clears it).  Returns the SAME
        table (identity preserved) when the budget is unchanged, so the float
        sink can skip a needless new instance and its no-op check still holds.
        The budget is a transient layout constraint, not content: it is excluded
        from serialisation, and every structural copy carries it forward like the
        id (see ``__init__``).  Mirrors the identity-preserving no-op contract of
        the other immutable edits (``with_cell_scale``, ``delete_row`` on a
        single row), so a caller can compare identity to detect no change."""
        if max_width_pt is None:
            new = None
        else:
            try:
                _mw = float(max_width_pt)
                new = _mw if (math.isfinite(_mw) and _mw > 0.0) else None
            except (TypeError, ValueError):
                new = None
        if new == self.max_width_pt:
            return self
        return TableModel(self.rows, self.cols,
                          [row[:] for row in self.cells],
                          self.show_border, self.id, new)

    # -- structural edits (immutable, like the cell setters) ---------------
    #
    # Each returns a NEW TableModel, preserving the id and every surviving
    # cell object (text and nested math / figure cells alike), so an edit
    # REPLACES the table rather than mutating it -- the same undo-safe
    # contract _replaced / set_cell use.  Inserted cells are empty text.  A
    # delete that would empty the grid is refused: a table keeps at least one
    # row and one column, so delete_row / delete_col return the SAME object
    # (identity preserved) when only one row / column remains, letting the
    # caller detect the no-op.  Indices are clamped to the valid range so a
    # slightly-off index never raises, matching the model's defensive style.

    def insert_row(self, at):
        """A copy with an empty row inserted at index `at` (0..rows, clamped);
        `at == rows` appends a row at the bottom."""
        at = max(0, min(int(at), self.rows))
        new_row = [TableCell.make_text("") for _ in range(self.cols)]
        new_cells = [row[:] for row in self.cells]
        new_cells.insert(at, new_row)
        return TableModel(self.rows + 1, self.cols, new_cells,
                          self.show_border, self.id, self.max_width_pt)

    def delete_row(self, at):
        """A copy with row `at` removed (index clamped).  A no-op (returns the
        same table) when only one row remains."""
        if self.rows <= 1:
            return self
        at = max(0, min(int(at), self.rows - 1))
        new_cells = [row[:] for i, row in enumerate(self.cells) if i != at]
        return TableModel(self.rows - 1, self.cols, new_cells,
                          self.show_border, self.id, self.max_width_pt)

    def insert_col(self, at):
        """A copy with an empty column inserted at index `at` (0..cols,
        clamped); `at == cols` appends a column at the right edge."""
        at = max(0, min(int(at), self.cols))
        new_cells = []
        for row in self.cells:
            new_row = row[:]
            new_row.insert(at, TableCell.make_text(""))
            new_cells.append(new_row)
        return TableModel(self.rows, self.cols + 1, new_cells,
                          self.show_border, self.id, self.max_width_pt)

    def delete_col(self, at):
        """A copy with column `at` removed (index clamped).  A no-op (returns
        the same table) when only one column remains."""
        if self.cols <= 1:
            return self
        at = max(0, min(int(at), self.cols - 1))
        new_cells = [[cell for j, cell in enumerate(row) if j != at]
                     for row in self.cells]
        return TableModel(self.rows, self.cols - 1, new_cells,
                          self.show_border, self.id, self.max_width_pt)

    # -- geometry (text estimated metrics-free; structures via get_size) ---

    def _cell_content_size(self, cell, size_pt):
        """(w_pt, h_pt) of a cell's content.  For a text cell the width is the
        REAL routed-serif advance width when a table-cell metrics provider is
        installed (the converted metric the PDF sets in lmodern), else the
        char-count estimate; the height is the uniform text line height (matching
        the PDF node's leading).  A nested structure uses its own get_size, and a
        structure that fails to size falls back to a single text line."""
        eff = size_pt * getattr(cell, "scale", 1.0)
        if cell.kind == "text":
            min_w = eff * _TABLE_MIN_CELL_W_FRAC
            measured = _measured_cell_text(cell.text, eff)
            if measured is not None:
                return (max(min_w, measured[0]), eff * _TABLE_LINE_H_FRAC)
            char_w = eff * _TABLE_CHAR_W_FRAC
            return (max(min_w, len(cell.text) * char_w),
                    eff * _TABLE_LINE_H_FRAC)
        try:
            w, h = cell.structure.get_size(eff, 1.0)
            return (float(w), float(h))
        except Exception:
            return (eff * _TABLE_MIN_CELL_W_FRAC,
                    eff * _TABLE_LINE_H_FRAC)

    def _wrap_budget_inner(self, size_pt):
        """The width available to the COLUMNS (the sum of outer column widths),
        in document points, or ``None`` when the table is unconstrained.  The
        stroked frame overhangs the column box by half a rule on each side (see
        ``to_tikz``'s natural-size note and ``draw``'s edge strokes), so the
        budget reserves one full ``TABLE_RULE_PT`` from the printable column so
        the painted frame itself stays inside the margins.  Floored so a single
        column can always seat its minimum, so a pathologically narrow page never
        yields a non-positive budget."""
        if self.max_width_pt is None:
            return None
        pad = size_pt * _TABLE_PAD_FRAC
        floor = size_pt * _TABLE_MIN_CELL_W_FRAC + 2.0 * pad
        return max(self.max_width_pt - TABLE_RULE_PT, floor)

    def _widest_char_pt(self, cell, size_pt):
        """The widest single-character advance in a TEXT cell, in document
        points -- the unbreakable floor a column holding this cell must keep so
        that character-level wrapping can always place at least one character per
        line (a cell of one very long word wraps rather than overflowing).  Uses
        the real routed-serif advances when a provider is installed, else the
        char-count estimate, consistent with every other measurement here."""
        eff = size_pt * getattr(cell, "scale", 1.0)
        text = cell.text
        if not text:
            return eff * _TABLE_CHAR_W_FRAC
        measured = _measured_cell_text(text, eff)
        if measured is not None:
            _tot, advances = measured
            return max(advances) if advances else eff * _TABLE_CHAR_W_FRAC
        return eff * _TABLE_CHAR_W_FRAC

    def _single_line(self, text, eff):
        """The one-line form ``[(text, total_w, advances)]`` of a text cell --
        the unwrapped layout, used when the table is unconstrained or the cell
        already fits.  An empty cell yields one empty line, so the caret still
        has a position.  Real advances when a provider is installed, else the
        char-count estimate."""
        if text == "":
            return [("", 0.0, [])]
        measured = _measured_cell_text(text, eff)
        if measured is not None:
            return [(text, measured[0], list(measured[1]))]
        cw = eff * _TABLE_CHAR_W_FRAC
        return [(text, len(text) * cw, [cw] * len(text))]

    def _wrap_cell_lines(self, text, eff, content_w):
        """Partition ``text`` into consecutive lines each of measured advance
        width <= ``content_w`` (a column's content width), returning
        ``[(line_text, line_w, line_advances), ...]`` whose concatenation is
        EXACTLY ``text`` -- every character, including a break space, belongs to
        exactly one line and keeps its original index, so the caret helpers map
        an index into the source text without an off-by-one.  Breaks at the last
        space that fits (the space stays as the trailing character of the line it
        ends, standard word wrap); when a single word is itself wider than the
        column it is broken at a character boundary so nothing ever overflows.  A
        line always keeps at least one character, so the loop always advances.
        Real advances when a provider is installed, else the char-count
        estimate."""
        if text == "":
            return [("", 0.0, [])]
        measured = _measured_cell_text(text, eff)
        if measured is not None:
            _tot, advances = measured
        else:
            cw = eff * _TABLE_CHAR_W_FRAC
            advances = [cw] * len(text)
        n = len(text)
        lines = []
        i = 0
        while i < n:
            acc = 0.0
            last_space = -1
            j = i
            while j < n:
                a = advances[j]
                if j > i and acc + a > content_w:
                    break
                acc += a
                if text[j] == " ":
                    last_space = j
                j += 1
            if j >= n:
                end = n
            elif last_space >= i:
                # Break after the last space that fits: the space is the trailing
                # character of THIS line, so indices stay contiguous.
                end = last_space + 1
            else:
                # No space to break on -- hard character break (at least one
                # character, since the first character is always accepted).
                end = max(i + 1, j)
            seg = text[i:end]
            adv = advances[i:end]
            lines.append((seg, sum(adv), adv))
            i = end
        return lines

    def _fit_columns(self, nat_outer, min_outer, budget):
        """Distribute ``budget`` (the inner column budget) across the columns by
        MAX-MIN FAIR sharing: a column narrower than its fair share keeps its
        natural width and its surplus is shared among the wider ones, iterated to
        a fixed point; a column that still exceeds the share is given the share,
        never below its own minimum (the widest-character floor).  The result
        sums to at most ``budget``.

        CQ20-M-01 (2026-09-20 audit) fix: when even the minimums cannot fit
        (an extreme page, or a column count whose per-character/per-structure
        floor sum exceeds the printable width), the floor is now returned
        UNSCALED rather than shrunk proportionally below itself. The prior
        behaviour -- ``scale = budget / min_sum; return [m * scale for m in
        min_outer]`` -- produced a column narrower than the one character (or
        structure) it was computed to guarantee room for, so
        ``_wrap_cell_lines``'s own "a line always keeps at least one
        character" rule then rendered that character wider than its column's
        content width: a 30-column and a 50-column table with a single
        ``W`` per cell, constrained to a 396pt page, measured 30/30 and
        50/50 overflowing cells respectively, and a structured (figure/math)
        cell -- whose floor is its own real content size, not a
        character-width estimate -- overflowed by hundreds of points the
        same way. A table whose columns cannot all meet their floor within
        the budget now honestly reports a width larger than the budget
        instead of a false, corrupted fit -- the floor is the one invariant
        this method exists to guarantee, so it is preserved even when the
        result exceeds ``budget``. Every other path (the normal max-min
        fair-share case below, reached whenever the minimums DO fit) is
        unchanged."""
        n = len(nat_outer)
        if n == 0:
            return []
        min_sum = sum(min_outer)
        if min_sum >= budget:
            if min_sum <= 0.0:
                return [budget / n] * n
            return list(min_outer)
        result = [None] * n
        remaining = budget
        free = list(range(n))
        changed = True
        while free and changed:
            changed = False
            share = remaining / len(free)
            for c in list(free):
                if nat_outer[c] <= share:
                    result[c] = nat_outer[c]
                    remaining -= nat_outer[c]
                    free.remove(c)
                    changed = True
        if free:
            share = remaining / len(free)
            for c in free:
                result[c] = max(min_outer[c], share)
        total = sum(result)
        if total > budget:
            excess = total - budget
            slack = [result[c] - min_outer[c] for c in range(n)]
            slack_sum = sum(s for s in slack if s > 0.0)
            if slack_sum > 0.0:
                for c in range(n):
                    if slack[c] > 0.0:
                        result[c] -= excess * (slack[c] / slack_sum)
        return result

    def _layout(self, size_pt):
        """The SINGLE authoritative geometry pass shared by ``get_size``,
        ``cell_box``, the caret helpers, ``draw`` and ``to_tikz`` so every
        consumer agrees cell for cell.  Returns ``(col_w, row_h, cell_lines)``:

          ``col_w``      outer width of each column (content + 2*pad), points
          ``row_h``      outer height of each row  (content + 2*pad), points
          ``cell_lines`` ``{(r, c): [(line_text, line_w, line_advances), ...]}``
                         for every TEXT cell -- the wrapped lines with their
                         total advance widths and per-character advances; a cell
                         that fits is a single entry.  Structured (math / figure)
                         cells are absent (they never wrap; their box comes from
                         ``_cell_content_size``).

        When ``max_width_pt`` is None -- or the natural table already fits the
        budget -- the columns take their natural single-line widths and every
        text cell is one unwrapped line, so the geometry is byte-for-byte the
        historical ``_col_widths`` / ``_row_heights``.  When a budget is set and
        the natural table would exceed it, the columns are fit to the budget by
        ``_fit_columns`` and each text cell is wrapped to its column's content
        width, so the row grows DOWNWARD by the line count and the table's total
        width never exceeds the printable column.

        Measured once per size (build sheet Phase 5.3): a table never changes
        -- every edit builds a new one (``_replaced``, the row / column edits,
        ``with_max_width``) -- so its geometry is a function of the size and
        of the installed table-cell metrics provider it was measured with, and
        is kept on the table by both.  A flow, a paint and the caret helpers
        asking again are served the same result; an edit measures only its new
        table, every unchanged cell's text answered by the provider's own
        per-text memo.  The result is shared, and every consumer only reads
        it."""
        key = (float(size_pt), get_table_cell_metrics())
        memo = self.__dict__.get("_layout_memo")
        if memo is not None:
            hit = memo.get(key)
            if hit is not None:
                return hit
        result = self._measure_layout(size_pt)
        if memo is None or len(memo) >= _TABLE_LAYOUT_MEMO_SIZES:
            memo = {}
            self._layout_memo = memo
        memo[key] = result
        return result

    def _measure_layout(self, size_pt):
        """The geometry ``_layout`` returns, measured (see ``_layout``)."""
        pad = size_pt * _TABLE_PAD_FRAC
        n = self.cols
        nat = []
        for c in range(n):
            nat.append(max(
                (self._cell_content_size(self.cells[r][c], size_pt)[0]
                 for r in range(self.rows)),
                default=size_pt * _TABLE_MIN_CELL_W_FRAC))
        nat_outer = [w + 2.0 * pad for w in nat]

        budget_inner = self._wrap_budget_inner(size_pt)
        if budget_inner is None or sum(nat_outer) <= budget_inner:
            col_w = list(nat_outer)
            wrapped = False
        else:
            floor = []
            for c in range(n):
                fc = 0.0
                for r in range(self.rows):
                    cell = self.cells[r][c]
                    if cell.kind == "text":
                        fw = self._widest_char_pt(cell, size_pt)
                    else:
                        fw = self._cell_content_size(cell, size_pt)[0]
                    if fw > fc:
                        fc = fw
                floor.append(fc)
            min_outer = [floor[c] + 2.0 * pad for c in range(n)]
            col_w = self._fit_columns(nat_outer, min_outer, budget_inner)
            wrapped = True

        content_w = [max(0.0, col_w[c] - 2.0 * pad) for c in range(n)]
        cell_lines = {}
        row_h = []
        for r in range(self.rows):
            heights = []
            for c in range(n):
                cell = self.cells[r][c]
                if cell.kind == "text":
                    eff = size_pt * getattr(cell, "scale", 1.0)
                    line_h = eff * _TABLE_LINE_H_FRAC
                    if wrapped:
                        lines = self._wrap_cell_lines(cell.text, eff,
                                                      content_w[c])
                    else:
                        lines = self._single_line(cell.text, eff)
                    cell_lines[(r, c)] = lines
                    heights.append(max(1, len(lines)) * line_h)
                else:
                    heights.append(self._cell_content_size(cell, size_pt)[1])
            row_h.append(max(heights, default=size_pt * _TABLE_LINE_H_FRAC)
                         + 2.0 * pad)
        return (col_w, row_h, cell_lines)

    def _col_widths(self, size_pt):
        """Outer column widths (content + padding), constrained to the wrap
        budget when one is set.  Delegates to the single ``_layout`` pass so the
        widths can never disagree with the wrapped heights or the painted
        cells."""
        return self._layout(size_pt)[0]

    def _row_heights(self, size_pt):
        """Outer row heights (content + padding); a wrapped text cell grows its
        row by its line count.  Delegates to the single ``_layout`` pass."""
        return self._layout(size_pt)[1]

    def get_size(self, size_pt, viewport_scale):
        """The reserved box (w_pt, h_pt) in document points."""
        return (sum(self._col_widths(size_pt)), sum(self._row_heights(size_pt)))

    def baseline_ascent_pt(self, size_pt):
        """Height above the line baseline: the table's FULL height. The base
        sits on the line baseline -- the same bottom-anchored seat every
        inline atom without its own override gets -- so the table reads as
        part of the line it's typed on instead of straddling it."""
        return self.get_size(size_pt, 1.0)[1]

    def baseline_descent_pt(self, size_pt):
        """Depth below the line baseline: zero. The table's full height sits
        above the baseline (see baseline_ascent_pt), so nothing extends
        below it."""
        return 0.0

    # -- cell geometry for in-cell editing (table-local space) -------------
    #
    # These expose the SAME per-cell rectangles draw() lays out, expressed in
    # table-local points: the origin (0, 0) is the table's top-left corner, x
    # runs right, y runs down.  The cell editor (page_view) maps a screen
    # click into this local space to find the clicked cell and maps a caret
    # index back out to position the in-cell caret -- so the clickable cells
    # and the painted cells can never drift apart, the same way the math slot
    # boxes share layout() with the math painter.  Geometry is metrics-free
    # (estimated from the character count), consistent with get_size / draw;
    # the caret therefore tracks the model's own text estimate, not Qt's exact
    # glyph advances, which is this atom's deliberate, self-contained contract.

    @staticmethod
    def _index_in_spans(spans, v):
        """The index of the span containing offset ``v`` (with ``0 <= v <=
        sum(spans)``); the shared edge between two spans, and the trailing
        edge, belong to the earlier / last span.  ``None`` when there are no
        spans (an impossible state for a >=1x1 grid, guarded defensively)."""
        if not spans:
            return None
        acc = 0.0
        for i, s in enumerate(spans):
            acc += s
            if v <= acc:
                return i
        return len(spans) - 1

    def cell_box(self, size_pt, r, c):
        """``(x_pt, y_pt, w_pt, h_pt)`` of cell ``(r, c)`` in table-local
        points (origin = the table's top-left).  Raises ``IndexError`` for an
        out-of-range cell, matching list indexing.  The boxes tile the table
        exactly: they are contiguous and sum to ``get_size``."""
        if not (0 <= r < self.rows and 0 <= c < self.cols):
            raise IndexError("cell (%r, %r) out of range" % (r, c))
        col_w = self._col_widths(size_pt)
        row_h = self._row_heights(size_pt)
        return (sum(col_w[:c]), sum(row_h[:r]), col_w[c], row_h[r])

    def cell_at_local(self, size_pt, lx_pt, ly_pt):
        """The ``(r, c)`` of the cell containing the local point
        ``(lx_pt, ly_pt)``, or ``None`` when the point lies outside the table
        box.  Local space is the one ``cell_box`` returns (origin = top-left,
        +x right, +y down)."""
        col_w = self._col_widths(size_pt)
        row_h = self._row_heights(size_pt)
        if lx_pt < 0.0 or ly_pt < 0.0:
            return None
        if lx_pt > sum(col_w) or ly_pt > sum(row_h):
            return None
        c = self._index_in_spans(col_w, lx_pt)
        r = self._index_in_spans(row_h, ly_pt)
        if r is None or c is None:
            return None
        return (r, c)

    def _cell_text_for_edit(self, r, c):
        """The editable text of cell ``(r, c)`` -- the cell's text for a text
        cell, ``''`` for a structured cell (which has no editable text).
        Centralised so the caret helpers and the editor agree on
        what 'the text' is."""
        cell = self.cells[r][c]
        return cell.text if cell.kind == "text" else ""

    def cell_text_caret_local(self, size_pt, r, c, caret):
        """The caret segment ``(x_pt, y_top_pt, y_bot_pt)`` in table-local
        points for caret index ``caret`` within text cell ``(r, c)``.

        Positioned to match ``draw``: a text cell is painted centred in its
        box, so the caret is measured from the centred text's left edge using
        the same metrics-free advance the model sizes text with.  A non-text
        or empty cell yields the cell's centre insertion point."""
        col_w, row_h, cell_lines = self._layout(size_pt)
        cx = sum(col_w[:c])
        cy = sum(row_h[:r])
        cw = col_w[c]
        rh = row_h[r]
        eff = size_pt * getattr(self.cells[r][c], "scale", 1.0)
        line_h = eff * _TABLE_LINE_H_FRAC
        text = self._cell_text_for_edit(r, c)
        n = len(text)
        k = max(0, min(int(caret), n))
        lines = cell_lines.get((r, c)) or self._single_line(text, eff)
        # Locate the line holding caret index k.  Lines partition the text
        # exactly, so k lands in the first line whose running end exceeds it; the
        # final index sits at the end of the last line.
        acc = 0
        li = 0
        within = k
        for idx, (seg, _lw, _adv) in enumerate(lines):
            seg_len = len(seg)
            if k < acc + seg_len or idx == len(lines) - 1:
                li = idx
                within = k - acc
                break
            acc += seg_len
        seg, seg_w, seg_adv = lines[li]
        within = max(0, min(within, len(seg)))
        left = cx + cw / 2.0 - seg_w / 2.0
        if seg_adv:
            x = left + sum(seg_adv[:within])
        else:
            x = cx + cw / 2.0
        if len(lines) == 1:
            # Exact historical single-line centre (byte-for-byte the pre-wrap
            # arithmetic), so an unwrapped cell's caret is unchanged.
            mid_y = cy + rh / 2.0
        else:
            block_h = len(lines) * line_h
            top0 = cy + max(0.0, (rh - block_h) / 2.0)
            mid_y = top0 + li * line_h + line_h / 2.0
        return (x, mid_y - line_h / 2.0, mid_y + line_h / 2.0)

    def cell_caret_at_local(self, size_pt, r, c, lx_pt, ly_pt=None):
        """The caret index ``0..len`` in text cell ``(r, c)`` nearest the local
        point ``(lx_pt, ly_pt)`` -- the click-to-position rule, the inverse of
        ``cell_text_caret_local``.  With wrapped lines ``ly_pt`` selects the line
        and ``lx_pt`` the index within it; ``ly_pt`` None (or an unwrapped cell)
        selects the first line, reducing to the historical single-line
        behaviour.  ``0`` for a non-text or empty cell."""
        col_w, row_h, cell_lines = self._layout(size_pt)
        cx = sum(col_w[:c])
        cy = sum(row_h[:r])
        cw = col_w[c]
        rh = row_h[r]
        text = self._cell_text_for_edit(r, c)
        n = len(text)
        if n == 0:
            return 0
        eff = size_pt * getattr(self.cells[r][c], "scale", 1.0)
        line_h = eff * _TABLE_LINE_H_FRAC
        lines = cell_lines.get((r, c)) or self._single_line(text, eff)
        block_h = max(1, len(lines)) * line_h
        top0 = cy + max(0.0, (rh - block_h) / 2.0)
        if ly_pt is None or line_h <= 0.0:
            li = 0
        else:
            li = int((float(ly_pt) - top0) // line_h)
            li = max(0, min(li, len(lines) - 1))
        start = 0
        for idx in range(li):
            start += len(lines[idx][0])
        seg, seg_w, seg_adv = lines[li]
        left = cx + cw / 2.0 - seg_w / 2.0
        if seg_adv:
            best_k = 0
            best_d = abs(lx_pt - left)
            acc = 0.0
            for i in range(len(seg)):
                acc += seg_adv[i]
                d = abs(lx_pt - (left + acc))
                if d < best_d:
                    best_d = d
                    best_k = i + 1
            within = best_k
        else:
            within = 0
        return max(0, min(start + within, n))

    def cell_caret_line_move(self, size_pt, r, c, caret, delta):
        """Move the caret one wrapped VISUAL LINE up (``delta`` < 0) or down
        (``delta`` > 0) within text cell ``(r, c)``, holding its horizontal x,
        and return ``(new_caret, moved)``.

        ``moved`` is True when the caret changed line WITHIN this cell.  It is
        False when the caret is already on the cell's first line (moving up) or
        last line (moving down), or the cell has a single visual line -- the
        signal for the caller to cross into the adjacent grid row instead (the
        vertical analogue of ``cell_caret_at_local``'s line selection and of the
        Left/Right cross-cell rule in the editors).  A non-text or empty cell
        never moves within itself: it returns the clamped caret and False.

        The move reuses the two existing caret primitives so the wrapped-line
        geometry lives in exactly one place: ``cell_text_caret_local`` gives the
        caret's current x and locates its visual line the same way this method
        does; ``cell_caret_at_local`` maps that x, at the TARGET line's y-centre,
        back to the nearest caret index.  The target line's y is computed with
        the SAME multi-line block-centring arithmetic those two methods use, so a
        line step lands where the caret is actually drawn.  Pure geometry,
        metrics-free, Qt-free -- consistent with the rest of this atom."""
        col_w, row_h, cell_lines = self._layout(size_pt)
        text = self._cell_text_for_edit(r, c)
        n = len(text)
        k = max(0, min(int(caret), n))
        if n == 0:
            return (0, False)
        eff = size_pt * getattr(self.cells[r][c], "scale", 1.0)
        line_h = eff * _TABLE_LINE_H_FRAC
        lines = cell_lines.get((r, c)) or self._single_line(text, eff)
        if len(lines) <= 1 or line_h <= 0.0:
            return (k, False)
        # Current visual line of caret k -- located exactly as
        # cell_text_caret_local does (first line whose running end exceeds k;
        # the final index sits on the last line).
        acc = 0
        li = 0
        for idx, (seg, _lw, _adv) in enumerate(lines):
            seg_len = len(seg)
            if k < acc + seg_len or idx == len(lines) - 1:
                li = idx
                break
            acc += seg_len
        ti = li + (1 if delta > 0 else -1)
        if ti < 0 or ti >= len(lines):
            return (k, False)
        # Caret's current x in table-local points (single source of truth: the
        # forward caret->geometry method).
        x_pt, _y0, _y1 = self.cell_text_caret_local(size_pt, r, c, k)
        # Target line's y-centre, mirroring the multi-line block centring shared
        # by cell_text_caret_local / cell_caret_at_local so the same x on the
        # target line resolves to the visually-aligned caret.
        cy = sum(row_h[:r])
        rh = row_h[r]
        block_h = len(lines) * line_h
        top0 = cy + max(0.0, (rh - block_h) / 2.0)
        target_y = top0 + ti * line_h + line_h / 2.0
        new_caret = self.cell_caret_at_local(size_pt, r, c, x_pt, target_y)
        return (new_caret, True)

    # -- paint -------------------------------------------------------------

    def draw(self, canvas, x_px, y_baseline_px, size_pt, viewport_scale,
             font_metrics=None, fill="white", tags=()):
        """Paint the grid via the canvas-adapter primitives.  x_px is the left
        edge; the line baseline sits at the table's bottom, so the top edge is
        y_baseline_px - baseline_ascent_pt (the axis-centred seat, so the table
        shares the line's math baseline with inline math).  A text cell is
        drawn centred; a structured cell delegates to its own draw(), centred in
        the cell.  Positions come from the same estimate as get_size(), so cells
        stay inside the reserved box.  A single bad cell is skipped, never
        aborting the whole table (like the figure's per-primitive guard)."""
        try:
            vs = float(viewport_scale)
        except (TypeError, ValueError):
            vs = 1.0
        col_w, row_h, cell_lines = self._layout(size_pt)
        w_px = sum(col_w) * vs
        h_px = sum(row_h) * vs
        top_y_px = y_baseline_px - self.baseline_ascent_pt(size_pt) * vs
        pad_px = (size_pt * _TABLE_PAD_FRAC) * vs
        rule = max(0.4, TABLE_RULE_PT * vs)

        cy = top_y_px
        for r in range(self.rows):
            row_h_px = row_h[r] * vs
            cx = x_px
            for c in range(self.cols):
                cw_px = col_w[c] * vs
                cell = self.cells[r][c]
                try:
                    if cell.kind == "text":
                        # Wrapped lines from the single _layout pass -- one entry
                        # for an unwrapped cell, so the block below reduces to the
                        # historical single centred line.  The line block is
                        # centred vertically in the cell and each line centred
                        # horizontally, matching to_tikz cell for cell.
                        lines = cell_lines.get((r, c))
                        if lines is None:
                            lines = self._single_line(
                                cell.text,
                                size_pt * getattr(cell, "scale", 1.0))
                        cell_scale = getattr(cell, "scale", 1.0)
                        if len(lines) == 1:
                            # Exact historical single-line centre (byte-for-byte
                            # the pre-wrap arithmetic, so an unwrapped cell paints
                            # identically).
                            centers = [(lines[0][0], cy + row_h_px / 2.0)]
                        else:
                            line_h_px = (size_pt * cell_scale
                                         * _TABLE_LINE_H_FRAC) * vs
                            block_h_px = len(lines) * line_h_px
                            top0 = cy + max(0.0, (row_h_px - block_h_px) / 2.0)
                            centers = [
                                (lines[li][0],
                                 top0 + li * line_h_px + line_h_px / 2.0)
                                for li in range(len(lines))]
                        has_provider = get_table_cell_metrics() is not None
                        for line_text, line_cy in centers:
                            if not line_text:
                                continue
                            if has_provider:
                                canvas.create_text_runs(
                                    cx + cw_px / 2.0, line_cy,
                                    [(line_text, 0)],
                                    base_size_pt=size_pt * cell_scale,
                                    viewport_scale=vs, anchor="center",
                                    fill=fill, tags=tags)
                            else:
                                canvas.create_text(
                                    cx + cw_px / 2.0, line_cy,
                                    text=line_text, anchor="center", fill=fill,
                                    tags=tags,
                                    font_size_pt=size_pt * cell_scale * vs)
                    else:
                        sw_pt, sh_pt = self._cell_content_size(cell, size_pt)
                        sw_px, sh_px = sw_pt * vs, sh_pt * vs
                        # Centre the structure's box within the cell.
                        avail_w = max(0.0, cw_px - 2.0 * pad_px)
                        avail_h = max(0.0, row_h_px - 2.0 * pad_px)
                        left = cx + pad_px + max(0.0, (avail_w - sw_px) / 2.0)
                        top = cy + pad_px + max(0.0, (avail_h - sh_px) / 2.0)
                        # Position the structure by its OWN line baseline: the
                        # baseline sits `ascent` below the box top, so a
                        # baseline-centred atom (e.g. a fraction, whose
                        # baseline_ascent_pt is less than its height) keeps its
                        # descent INSIDE the reserved box instead of spilling
                        # past the bottom edge.  A bottom-anchored atom (a
                        # figure, or any structure without the ascent hook)
                        # reports ascent == height, so the baseline lands at the
                        # box bottom exactly as before.
                        cell_eff = size_pt * getattr(cell, "scale", 1.0)
                        asc_pt = sh_pt
                        try:
                            asc_pt = float(
                                cell.structure.baseline_ascent_pt(cell_eff))
                        except Exception:
                            asc_pt = sh_pt
                        cell.structure.draw(
                            canvas, left, top + asc_pt * vs, cell_eff, vs,
                            font_metrics, fill=fill, tags=tags)
                except Exception:
                    pass
                cx += cw_px
            cy += row_h_px

        if self.show_border:
            x = x_px
            for c in range(self.cols + 1):
                canvas.create_line(x, top_y_px, x, top_y_px + h_px,
                                   fill=fill, width=rule, tags=tags)
                if c < self.cols:
                    x += col_w[c] * vs
            y = top_y_px
            for r in range(self.rows + 1):
                canvas.create_line(x_px, y, x_px + w_px, y,
                                   fill=fill, width=rule, tags=tags)
                if r < self.rows:
                    y += row_h[r] * vs

    def cell_operator_glyph_box(self, r, c, x_px, y_baseline_px, size_pt,
                                viewport_scale):
        """Screen-space (x0, y0, x1, y1) of the operator glyph of the math
        cell at (r, c), given the TABLE atom's own draw origin (x_px is the
        table's left edge, y_baseline_px its bottom line baseline -- the same
        pair draw() receives).  Returns None unless (r, c) is an in-range math
        cell whose nested structure exposes a swappable operator glyph.

        The per-cell centring and baseline below are a verbatim mirror of
        draw()'s structured-cell branch (same col / row widths, same pad, same
        baseline_ascent_pt anchor with the figure-style sh_pt fallback), so a
        hit-test of this rectangle lines up with the painted operator.  A test
        pins this origin to draw()'s, so the two cannot silently drift."""
        if not (0 <= r < self.rows and 0 <= c < self.cols):
            return None
        cell = self.cells[r][c]
        if cell.kind != "math" or cell.structure is None:
            return None
        box_fn = getattr(cell.structure, "operator_glyph_box", None)
        if box_fn is None:
            return None
        try:
            vs = float(viewport_scale)
        except (TypeError, ValueError):
            vs = 1.0
        col_w = self._col_widths(size_pt)
        row_h = self._row_heights(size_pt)
        top_y_px = y_baseline_px - self.baseline_ascent_pt(size_pt) * vs
        pad_px = (size_pt * _TABLE_PAD_FRAC) * vs
        cx = x_px + sum(col_w[:c]) * vs
        cy = top_y_px + sum(row_h[:r]) * vs
        cw_px = col_w[c] * vs
        row_h_px = row_h[r] * vs
        sw_pt, sh_pt = self._cell_content_size(cell, size_pt)
        sw_px, sh_px = sw_pt * vs, sh_pt * vs
        avail_w = max(0.0, cw_px - 2.0 * pad_px)
        avail_h = max(0.0, row_h_px - 2.0 * pad_px)
        left = cx + pad_px + max(0.0, (avail_w - sw_px) / 2.0)
        top = cy + pad_px + max(0.0, (avail_h - sh_px) / 2.0)
        cell_eff = size_pt * getattr(cell, "scale", 1.0)
        asc_pt = sh_pt
        try:
            asc_pt = float(cell.structure.baseline_ascent_pt(cell_eff))
        except Exception:
            asc_pt = sh_pt
        return box_fn(left, top + asc_pt * vs, cell_eff, vs)

    # -- export ------------------------------------------------------------

    def requires_tikz(self):
        """Always True: a table ALWAYS exports as a tikzpicture, so the PDF
        preamble must always load tikz for it.

        This used to return True only when a cell held a nested atom that
        itself required tikz (a figure cell), because a table's own emission
        was then a plain ``tabular`` on the inline path and needed no package.
        That is no longer the case on EITHER path: a float table emits
        ``to_tikz`` (scaled to the float box by the overlay), and an inline
        table now emits ``to_tikz`` too, in a box whose advance is the canvas
        reserve.  Both are ``tikzpicture`` environments.

        Leaving the old per-cell walk here shipped a text-only inline table
        into a preamble with no tikz, which failed the whole export with
        "Environment tikzpicture undefined" -- the emission had been changed
        without changing the declaration that governs the preamble.  The walk
        is subsumed rather than removed: returning True already covers every
        case it used to detect, including a figure nested in a cell.

        The float path independently forces tikz through the exporter's
        float detection, and the preamble never double-loads a package, so a
        document whose only table is a float is unaffected."""
        return True

    def _cell_body_latex(self, cell, size_pt=None):
        """The LaTeX for ONE cell's content, with no geometry: a text cell is
        escaped, a math cell wrapped in ``$...$``, a figure cell emits its
        block-level ``tikzpicture``; a cell whose nested structure fails to
        serialise becomes empty.  A per-cell font override wraps the result in
        ``\\scalebox`` (scale == 1.0 leaves it untouched).  Shared verbatim by
        ``to_latex`` (the tabular path) and ``to_tikz`` (the geometry-faithful
        grid) so the two can never disagree on how a cell renders.
        ``size_pt`` is the table's model size when the caller lays it out as
        the canvas does (``to_tikz``); a text cell's characters are then
        measured at the cell's effective size, as the canvas measured them,
        so one pdflatex cannot set is pinned to its canvas advance
        (``latex_escape.encoding_scripts``). None for the ``tabular``
        fallback, which does not reproduce the canvas geometry."""
        if cell.kind == "text":
            scale = float(getattr(cell, "scale", 1.0))
            body = escape_latex(
                cell.text,
                size_pt=None if size_pt is None else size_pt * scale,
                scale=scale)
        else:
            try:
                body = cell.structure.to_latex()
            except Exception:
                body = ""
            if cell.kind == "math":
                body = "$" + body + "$"
            # figure: block-level, no $...$
        # Per-cell font override -> wrap in \scalebox (needs graphicx, loaded by
        # the preamble when a table has any cell override).  scale == 1.0 -> body
        # unchanged, so a table with no overrides exports byte-for-byte as
        # before.
        return self._apply_cell_scalebox(body, getattr(cell, "scale", 1.0))

    @staticmethod
    def _apply_cell_scalebox(body, scale):
        """Wrap ``body`` in a ``\\scalebox`` for a per-cell font override;
        ``scale == 1.0`` leaves it untouched, so a table with no overrides
        exports byte-for-byte as before.  Shared by ``_cell_body_latex`` (the
        tabular / single-line path) and ``to_tikz``'s wrapped multi-line node so
        the two apply the override identically."""
        sc = float(scale)
        if sc != 1.0:
            fs = ("%.4f" % sc).rstrip("0").rstrip(".")
            return "\\scalebox{" + fs + "}{" + body + "}"
        return body

    def to_latex(self):
        """A block-level ``tabular`` (NOT wrapped in $...$ -- a table is not
        inline math).  A text cell is escaped; a math cell is wrapped in $...$;
        a figure cell emits its block-level tikzpicture.  A cell whose nested
        structure fails to serialise becomes empty rather than breaking the
        export."""
        if self.show_border:
            spec = "|" + "|".join("c" for _ in range(self.cols)) + "|"
        else:
            spec = "".join("c" for _ in range(self.cols))
        lines = ["\\begin{tabular}{%s}" % spec]
        if self.show_border:
            lines.append("\\hline")
        for r in range(self.rows):
            cells_tex = []
            for c in range(self.cols):
                cells_tex.append(self._cell_body_latex(self.cells[r][c]))
            lines.append(" & ".join(cells_tex) + " \\\\")
            if self.show_border:
                lines.append("\\hline")
        lines.append("\\end{tabular}")
        return "\n".join(lines)

    def to_tikz(self, size_pt, frame_options=None, length_unit="pt",
                font_size_pt=None):
        """A geometry-faithful TikZ rendering that reproduces the canvas's own
        ``draw()``: each cell's content is centred in a node occupying exactly
        the cell's (column width x row height) rectangle taken from
        ``_col_widths`` / ``_row_heights`` at ``size_pt``, and the grid is
        stroked at ``TABLE_RULE_PT``.  This matches the canvas cell-for-cell by
        construction, unlike a content-sized ``tabular`` that ``\\resizebox``
        then stretches to the float box (which distorts every cell and glyph).

        Coordinates are the model's own document points in a picture whose
        origin is the table's BOTTOM-left with y measured UP; row 0 sits at the
        TOP.  ``size_pt`` is the table's body point size (its container's
        ``size_pt``); cell text is set at that size so its scale relative to the
        cells matches the canvas.

        NATURAL SIZE (measured, correcting an earlier claim in this docstring).
        The picture's natural box is NOT ``get_size(size_pt)``.  TikZ centres a
        stroke on its path, so the outer rectangle drawn at the grid boundary
        extends half of ``TABLE_RULE_PT`` beyond that boundary on every side:
        the natural box is ``get_size(size_pt)`` PLUS ONE FULL ``TABLE_RULE_PT``
        on each axis.  Measured on a 2x2 grid at ``size_pt = 10.0`` (nominal box
        38 x 38 pt, rule 0.4 pt): ``get_size`` = 2490368 sp, emitted picture
        ``\\wd`` = 2516582 sp, difference 26214 sp -- exactly one rule width.

        The GEOMETRY is nonetheless correct: the overhang is symmetric, and the
        canvas overhangs its own reserved box identically (``draw`` strokes each
        rule centred on the box boundary at ``width=rule``), so the grid lines
        land where the canvas paints them.  Each caller accounts for the
        overhang in the way its own placement requires -- the float overlay
        asks for the PostScript-point forms below and places the picture at its
        natural size (it used to wrap it in a compensating ``\\scalebox``), and
        the inline emitter sets the enclosing box's ``\\wd`` / ``\\ht`` /
        ``\\dp`` to the canvas reserve explicitly and lets the rule ink bleed
        outside it, exactly as the canvas does.

        ``frame_options`` is the option list of the ``tikzpicture`` environment
        and ``length_unit`` the unit suffix written on every stroke width; both
        default to the TeX-point form this method has always emitted, so the
        default return value is byte-for-byte unchanged.  A caller that places
        the picture WITHOUT a surrounding uniform rescale must pass the
        PostScript-point forms (``x=1bp,y=1bp,...`` and ``"bp"``), because the
        numbers written here are the model's own PostScript points (1/72 in)
        while a bare ``pt`` is a TeX point (1/72.27 in) -- a 72/72.27 shortfall
        in both position and size.  ``font_size_pt`` likewise overrides the
        number handed to ``\\fontsize`` (whose argument is unitless and read as
        TeX pt, where ``bp`` is not available, so a true-size caller passes the
        already-converted value); it defaults to ``size_pt``, and the leading is
        derived from it by ``_TABLE_LINE_H_FRAC`` exactly as before.  The cell
        GEOMETRY is always computed from ``size_pt`` and never from
        ``font_size_pt``: the grid stays in the model's own units, and only the
        font selection is converted.

        Pure string assembly: no Qt and no font metrics -- the geometry is the
        model's own estimate, exactly as ``draw`` and ``get_size`` use it."""
        col_w, row_h, cell_lines = self._layout(size_pt)
        total_w = sum(col_w)
        total_h = sum(row_h)
        opts = "x=1pt,y=1pt" if frame_options is None else str(frame_options)
        unit = str(length_unit)
        font_pt = size_pt if font_size_pt is None else float(font_size_pt)
        leading = font_pt * _TABLE_LINE_H_FRAC
        out = ["\\begin{tikzpicture}[%s]" % opts]
        # Cell content -- a centred node at each cell's centre.  y is measured up
        # from the bottom; row 0 is at the TOP, so its centre is total_h minus
        # half its height, stepping downward for each subsequent row.  An empty
        # cell emits no node (nothing to centre), matching the canvas, which
        # paints text only for a non-empty cell.
        y_top = total_h
        for r in range(self.rows):
            x_left = 0.0
            for c in range(self.cols):
                cell = self.cells[r][c]
                lines = cell_lines.get((r, c))
                if (cell.kind == "text" and lines is not None
                        and len(lines) > 1):
                    # A WRAPPED text cell: emit the exact lines the canvas broke,
                    # joined by TeX line breaks in a centred node, so the PDF
                    # wraps identically instead of re-flowing to its own width.
                    # align=center is required for the ``\\`` breaks; the leading
                    # already matches the canvas line height, and the per-cell
                    # override is applied by the SAME helper the tabular path
                    # uses.  Every line is escaped exactly as a single-line body
                    # would be.
                    scale = float(getattr(cell, "scale", 1.0))
                    inner = "\\\\".join(
                        escape_latex(seg, size_pt=size_pt * scale,
                                     scale=scale)
                        for seg, _lw, _adv in lines)
                    body = self._apply_cell_scalebox(
                        inner, getattr(cell, "scale", 1.0))
                    cx = x_left + col_w[c] / 2.0
                    cy = y_top - row_h[r] / 2.0
                    out.append(
                        "\\node[anchor=center,inner sep=0pt,align=center] "
                        "at (%.4f,%.4f) "
                        "{\\fontsize{%.4f}{%.4f}\\selectfont %s};"
                        % (cx, cy, font_pt, leading, body))
                else:
                    # Unwrapped text, math or figure cell: the historical single
                    # centred node, byte-for-byte unchanged.
                    body = self._cell_body_latex(cell, size_pt)
                    if body:
                        cx = x_left + col_w[c] / 2.0
                        cy = y_top - row_h[r] / 2.0
                        out.append(
                            "\\node[anchor=center,inner sep=0pt] at (%.4f,%.4f) "
                            "{\\fontsize{%.4f}{%.4f}\\selectfont %s};"
                            % (cx, cy, font_pt, leading, body))
                x_left += col_w[c]
            y_top -= row_h[r]
        # Grid rules (only when the table shows a border), stroked at the canvas
        # width: the outer rectangle, the internal verticals at the column
        # boundaries, and the internal horizontals at the row boundaries.
        if self.show_border:
            rule = TABLE_RULE_PT
            out.append(
                "\\draw[line width=%.4f%s] (0,0) rectangle (%.4f,%.4f);"
                % (rule, unit, total_w, total_h))
            x = 0.0
            for c in range(self.cols - 1):
                x += col_w[c]
                out.append(
                    "\\draw[line width=%.4f%s] (%.4f,0) -- (%.4f,%.4f);"
                    % (rule, unit, x, x, total_h))
            y = total_h
            for r in range(self.rows - 1):
                y -= row_h[r]
                out.append(
                    "\\draw[line width=%.4f%s] (0,%.4f) -- (%.4f,%.4f);"
                    % (rule, unit, y, total_w, y))
        out.append("\\end{tikzpicture}")
        return "\n".join(out)

    # -- serialisation -----------------------------------------------------

    def to_dict(self):
        return {
            "kind": self.KIND,
            "rows": self.rows,
            "cols": self.cols,
            "cells": [[cell.to_serialisable() for cell in row]
                      for row in self.cells],
            "show_border": self.show_border,
            "id": self.id,
        }

    @classmethod
    def from_dict(cls, data):
        """Reconstruct a TableModel from to_dict().  Defensive: a non-dict or
        wrong-kind payload raises; missing fields fall back to defaults."""
        if not isinstance(data, dict):
            raise ValueError(
                "table data is not a dict: %s" % type(data).__name__)
        if data.get("kind") != cls.KIND:
            raise ValueError(
                "table dict has wrong kind: %r" % (data.get("kind"),))
        return cls(
            rows=data.get("rows", 1),
            cols=data.get("cols", 1),
            cells=data.get("cells"),
            show_border=data.get("show_border", True),
            id=data.get("id"),
        )


def with_cell_text_edit(table, r, c, caret, insert=None, delete=False):
    """Apply ONE text edit to cell ``(r, c)`` of ``table``, returning
    ``(new_table, new_caret)``.

    The table analogue of ``math_engine.with_slot_edit``: it never mutates
    ``table`` -- ``set_cell`` returns a fresh ``TableModel``, leaving the
    original immutable for the undo snapshot -- and it edits only text cells.

    ``insert`` inserts that string at the caret (advancing the caret past it);
    ``delete`` removes the single character before the caret (Backspace).  A
    no-op -- neither argument given, a Backspace at the start of the text, a
    non-text cell, or an out-of-range cell -- returns the *original* table
    object (identity preserved) with the caret clamped, so the caller can
    compare identity to detect that nothing changed (mirroring ``with_slot_edit``
    returning the same structure on a no-op).
    """
    if not (0 <= r < table.rows and 0 <= c < table.cols):
        return (table, caret)
    cell = table.cell(r, c)
    if cell.kind != "text":
        return (table, caret)
    text = cell.text
    k = max(0, min(int(caret), len(text)))
    if insert:
        new_text = text[:k] + insert + text[k:]
        return (table.set_cell(r, c, new_text), k + len(insert))
    if delete:
        if k == 0:
            return (table, 0)
        new_text = text[:k - 1] + text[k:]
        return (table.set_cell(r, c, new_text), k - 1)
    return (table, k)
