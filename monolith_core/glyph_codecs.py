"""
monolith_core.glyph_codecs -- the four concrete-atom deserialisation
branches relocated out of model_atoms.glyph_from_dict (N-01, 2026-09-11
audit fix).

The audit's root cause: generic glyph deserialisation resolves concrete
figure, math, table, and text-box types through local imports scattered
across four inline branches inside one large function, while those
modules depend back on base models and geometry -- "an integration
boundary concentrated" in one function, per the audit's own cross-phase
theme #6 ("reduce integration-boundary concentration... publish narrow
Core interfaces").

What this fix deliberately does NOT do: it does not make the four
imports eager. A prior session actually attempted exactly that -- the
audit's own literal recommendation, a composition-owned registry
populated at a composition root -- and found it reintroduces a real,
reproduced circular import: model_atoms.py imports monolith_core.text_styles
at its own module scope, which forces monolith_core/__init__.py to run
first, which imports .models, which imports model_atoms.py back. That
cycle only resolves today because the concrete-type imports are deferred
INSIDE glyph_from_dict rather than run at module load time. This module
preserves that exact deferral: model_atoms.glyph_from_dict imports THIS
module lazily, at the identical point in its own control flow the four
inline imports previously occupied, so the timing of every real import
is byte-for-byte unchanged -- only WHERE the decoding logic lives moves.

This module itself imports model_atoms's container classes and helpers
at its own top level (not deferred) -- safe specifically because this
module is only ever loaded lazily, by model_atoms.glyph_from_dict's own
deferred import, at a point where model_atoms has already finished
loading completely (a function's body only executes after its enclosing
module is fully defined). Importing this module some OTHER way -- e.g.
an eager, module-scope import from model_atoms.py itself -- would
reintroduce the exact cycle this fix avoids; nothing does that here.

Each decode function takes the full atom dict and either returns the
real, rebuilt container or raises -- it does not itself catch and fall
back to an UnknownAtomGlyph. That tolerance policy (which exceptions are
swallowed into a lossless UnknownAtomGlyph vs. left to surface as a
programmer error) differs by atom kind -- the latex_block branch
deliberately narrows to (ValueError, TypeError, KeyError) so a missing
import still surfaces, exactly as its own original comment explains --
and staying the caller's responsibility keeps that per-kind policy
exactly where model_atoms.glyph_from_dict already owned it, rather than
duplicating or centralizing a decision that is not uniform across kinds.

``decode_figure`` is the one exception to "each function does its own
lazy import": it takes the already-imported ``Figure`` class as a
parameter instead, because model_atoms.glyph_from_dict imports it
OUTSIDE its own try/except on purpose (2026-09-07 audit, D-01) -- a
broken draw_model module must surface, not be swallowed the way every
other branch's bare ``except Exception`` would. Had this function
imported Figure itself, that import would run from INSIDE the caller's
try (the try wraps this function's CALL, not its body), silently
reintroducing exactly that swallowing -- a mistake this fix actually
made on its first pass and caught with a real regression test
(simulating a broken draw_model import and confirming it still raises
uncaught), not by inspection alone.
"""

from .model_atoms import (
    DEFAULT_SCALE_IDX,
    MathContainer,
    FigureContainer,
    TableContainer,
    LatexBlockContainer,
    TextBoxContainer,
    FootnoteContainer,
    MarginNoteContainer,
    MediaContainer,
    ImageStructure,
)
from .tex_key import tex_safe_key as _tex_safe_key


def decode_math_structure(d):
    """Rebuild the MathContainer a 'math_structure' field marks. Raises on
    any failure -- the caller (glyph_from_dict) decides the fallback."""
    # Local import to avoid a circular dependency at module load time.
    # math_engine doesn't import models, so the one-way import direction
    # stays clean.
    from .math_engine import MathStructure
    structure = MathStructure.from_dict(d["math_structure"])
    _raw_eq_key = d.get("eq_key")
    atom = MathContainer(
        structure,
        scale_idx=d.get("scale_idx", DEFAULT_SCALE_IDX),
        bold=d.get("bold", False),
        superscript_level=d.get("superscript_level", 0),
        subscript_level=d.get("subscript_level", 0),
        family=d.get("family"),
        layout_mode=d.get("layout_mode", "margin"),
        color=d.get("color"),
        align=d.get("align"),
        size_pt_override=d.get("size_pt_override"),
        underline=d.get("underline"),
        box=d.get("box"),
        bullet=d.get("bullet"),
        bullet_size=d.get("bullet_size"),
        indent=d.get("indent"),
        list_depth=d.get("list_depth"),
        list_label=d.get("list_label"),
        list_right=d.get("list_right", 0),
        list_hang=d.get("list_hang", 0),
        eq_numbered=d.get("eq_numbered", False),
        eq_key=(_tex_safe_key(_raw_eq_key) if _raw_eq_key else _raw_eq_key),
    )
    # Continuous-size math saved by the former floating-resize path could carry
    # a new Glyph size while its structure remained built at an older base size.
    # Normalize that legacy mismatch once at load, through the model-owned
    # transaction.  Ordinary/canonical atoms take the exact old path and retain
    # their structure identity and serialized bytes.
    if atom.size_pt_override is not None \
            and float(getattr(structure, "_base_size_pt", 0.0)) != atom.size_pt:
        from .math_resize import resized_math_container
        return resized_math_container(atom, atom.size_pt)
    return atom


def decode_figure(d, Figure):
    """Rebuild the FigureContainer a 'figure' field marks. Raises on any
    failure -- the caller decides the fallback.

    ``Figure`` is passed in rather than imported here, deliberately: the
    caller (model_atoms.glyph_from_dict) imports it OUTSIDE its own
    try/except, on purpose (2026-09-07 audit, D-01) -- monolith_core.draw_model
    is the ONE home of Figure, and a missing or broken subsystem module is
    a programmer error that must surface, not be swallowed into every
    figure atom in every loaded document silently becoming an
    UnknownAtomGlyph. If this function imported Figure itself, that
    import would run from INSIDE the caller's try (since the try wraps
    this function's call, not its own body), silently reintroducing
    exactly the swallowing the caller's own comment says must not happen
    -- confirmed by a real regression test that caught this exact mistake
    during this fix. Only the payload's own deserialisation
    (Figure.from_dict below) is a tolerated failure."""
    structure = Figure.from_dict(d["figure"])
    return FigureContainer(
        structure,
        scale_idx=d.get("scale_idx", DEFAULT_SCALE_IDX),
        bold=d.get("bold", False),
        superscript_level=d.get("superscript_level", 0),
        subscript_level=d.get("subscript_level", 0),
        family=d.get("family"),
        layout_mode=d.get("layout_mode", "margin"),
        color=d.get("color"),
        align=d.get("align"),
        size_pt_override=d.get("size_pt_override"),
        underline=d.get("underline"),
        box=d.get("box"),
        bullet=d.get("bullet"),
        bullet_size=d.get("bullet_size"),
        indent=d.get("indent"),
        list_depth=d.get("list_depth"),
        list_label=d.get("list_label"),
        list_right=d.get("list_right", 0),
        list_hang=d.get("list_hang", 0),
    )


def decode_media(d):
    """Rebuild the MediaContainer a 'media' field marks, over an ImageStructure.

    Raises on any failure -- the caller (model_atoms.glyph_from_dict) decides
    the fallback (an UnknownAtomGlyph that preserves the payload verbatim).
    ImageObject is imported lazily inside ``ImageStructure.from_dict``, so no
    new module-scope dependency is added to the import-sensitive model layer;
    only the payload's own deserialisation is a tolerated failure."""
    structure = ImageStructure.from_dict(d["media"])
    return MediaContainer(
        structure,
        scale_idx=d.get("scale_idx", DEFAULT_SCALE_IDX),
        bold=d.get("bold", False),
        superscript_level=d.get("superscript_level", 0),
        subscript_level=d.get("subscript_level", 0),
        family=d.get("family"),
        layout_mode=d.get("layout_mode", "margin"),
        color=d.get("color"),
        align=d.get("align"),
        size_pt_override=d.get("size_pt_override"),
        underline=d.get("underline"),
        box=d.get("box"),
        bullet=d.get("bullet"),
        bullet_size=d.get("bullet_size"),
        indent=d.get("indent"),
        list_depth=d.get("list_depth"),
        list_label=d.get("list_label"),
        list_right=d.get("list_right", 0),
        list_hang=d.get("list_hang", 0),
    )


def decode_table(d):
    """Rebuild the TableContainer a 'table' field marks, via table_model.
    Raises on any failure -- the caller decides the fallback."""
    from .table_model import TableModel
    structure = TableModel.from_dict(d["table"])
    return TableContainer(
        structure,
        scale_idx=d.get("scale_idx", DEFAULT_SCALE_IDX),
        bold=d.get("bold", False),
        superscript_level=d.get("superscript_level", 0),
        subscript_level=d.get("subscript_level", 0),
        family=d.get("family"),
        layout_mode=d.get("layout_mode", "margin"),
        color=d.get("color"),
        align=d.get("align"),
        size_pt_override=d.get("size_pt_override"),
        underline=d.get("underline"),
        box=d.get("box"),
        bullet=d.get("bullet"),
        bullet_size=d.get("bullet_size"),
        indent=d.get("indent"),
        list_depth=d.get("list_depth"),
        list_label=d.get("list_label"),
        list_right=d.get("list_right", 0),
        list_hang=d.get("list_hang", 0),
    )


def decode_latex_block(d):
    """Rebuild the LatexBlockContainer a 'latex_block' field marks, via
    model_document.LatexBlock. Raises on any failure -- the caller
    decides the fallback, and deliberately narrows which exceptions it
    tolerates (see model_atoms.glyph_from_dict's own comment on this
    branch) so a missing import still surfaces rather than being
    swallowed.

    The import is LOCAL, mirroring the figure/table/text_box branches,
    so this module (and model_atoms) need not import model_document at
    load time (which would invert the model tier's dependency order)
    while the name is still available here at call time."""
    from .model_document import LatexBlock
    structure = LatexBlock.from_dict(d["latex_block"])
    return LatexBlockContainer(
        structure,
        scale_idx=d.get("scale_idx", DEFAULT_SCALE_IDX),
        bold=d.get("bold", False),
        superscript_level=d.get("superscript_level", 0),
        subscript_level=d.get("subscript_level", 0),
        family=d.get("family"),
        layout_mode=d.get("layout_mode", "margin"),
        color=d.get("color"),
        align=d.get("align"),
        size_pt_override=d.get("size_pt_override"),
        underline=d.get("underline"),
        box=d.get("box"),
        bullet=d.get("bullet"),
        bullet_size=d.get("bullet_size"),
        indent=d.get("indent"),
        list_depth=d.get("list_depth"),
        list_label=d.get("list_label"),
        list_right=d.get("list_right", 0),
        list_hang=d.get("list_hang", 0),
    )


def decode_text_box(d):
    """Rebuild the TextBoxContainer a 'text_box' field marks, via
    text_box_model. Raises on any failure -- the caller decides the
    fallback."""
    from .text_box_model import TextBoxModel
    structure = TextBoxModel.from_dict(d["text_box"])
    return TextBoxContainer(
        structure,
        scale_idx=d.get("scale_idx", DEFAULT_SCALE_IDX),
        bold=d.get("bold", False),
        superscript_level=d.get("superscript_level", 0),
        subscript_level=d.get("subscript_level", 0),
        family=d.get("family"),
        layout_mode=d.get("layout_mode", "margin"),
        color=d.get("color"),
        align=d.get("align"),
        size_pt_override=d.get("size_pt_override"),
        underline=d.get("underline"),
        box=d.get("box"),
        bullet=d.get("bullet"),
        bullet_size=d.get("bullet_size"),
        indent=d.get("indent"),
        list_depth=d.get("list_depth"),
        list_label=d.get("list_label"),
        list_right=d.get("list_right", 0),
        list_hang=d.get("list_hang", 0),
    )


def _atom_fields(d):
    """The Glyph fields an atom's dict carries, as constructor keywords, with
    the defaults every atom decoder applies."""
    return dict(
        scale_idx=d.get("scale_idx", DEFAULT_SCALE_IDX),
        bold=d.get("bold", False),
        superscript_level=d.get("superscript_level", 0),
        subscript_level=d.get("subscript_level", 0),
        family=d.get("family"),
        layout_mode=d.get("layout_mode", "margin"),
        color=d.get("color"),
        align=d.get("align"),
        size_pt_override=d.get("size_pt_override"),
        underline=d.get("underline"),
        box=d.get("box"),
        bullet=d.get("bullet"),
        bullet_size=d.get("bullet_size"),
        indent=d.get("indent"),
        list_depth=d.get("list_depth"),
        list_label=d.get("list_label"),
        list_right=d.get("list_right", 0),
        list_hang=d.get("list_hang", 0),
    )


def decode_margin_note(d):
    """Rebuild the MarginNoteContainer a 'margin_note' field marks, via
    footnote_model. Raises on any failure -- the caller decides the
    fallback. The import is LOCAL, as every atom branch's is."""
    from .footnote_model import MarginNote
    return MarginNoteContainer(MarginNote.from_dict(d["margin_note"]),
                               **_atom_fields(d))


def decode_footnote(d):
    """Rebuild the FootnoteContainer a 'footnote' field marks, via
    footnote_model. Raises on any failure -- the caller decides the
    fallback. The import is LOCAL, as every atom branch's is."""
    from .footnote_model import FootnoteNote
    structure = FootnoteNote.from_dict(d["footnote"])
    return FootnoteContainer(structure, **_atom_fields(d))
