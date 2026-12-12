"""Math structure value model, registry, and injected geometry protocol.

This lower Core module owns structure identity, serialization dispatch, editable
slot handles, and the shared model contract.  It has no dependency on the
concrete structure catalog or its measurement/painting implementation.
``math_layout`` installs the immutable callable protocol after defining those
services; every protocol-dependent method fails explicitly before installation.
"""

import copy as _copy
from dataclasses import dataclass, fields
from typing import Callable, ClassVar

from .math_glyph_style import ScriptRow as _ScriptRow
from .value_guards import finite_or


DEFAULT_MATH_BASELINESKIP_RATIO = 1.2

BRACKET_PAREN = "paren"
BRACKET_SQUARE = "square"
BRACKET_BRACE = "brace"
BRACKET_ABS = "abs"
BRACKET_NORM = "norm"
BRACKET_ANGLE = "angle"
BRACKET_KINDS = (
    BRACKET_PAREN, BRACKET_SQUARE, BRACKET_BRACE,
    BRACKET_ABS, BRACKET_NORM, BRACKET_ANGLE,
)


@dataclass(frozen=True)
class MathStructureServices:
    """Concrete measurement services required by the rich structure model."""

    bracket_delimiter_geometry: Callable
    row_atom_gaps_pt: Callable
    cell_has_nested_structure: Callable
    declared_script_size_pt: Callable
    glyph_effective_size_pt: Callable
    structure_at_size: Callable
    normalize_bracket_exponent: Callable
    normalize_bracket_subscript: Callable
    bracket_scripts_geometry_pt: Callable


_STRUCTURE_SERVICES = None


def install_math_structure_services(services):
    """Bind the complete concrete service protocol exactly once.

    The structure model and concrete catalog share class identities for the
    lifetime of the process, so replacing their measurement protocol after
    structures have been created would split one model across two service
    implementations.  Validate the initial value completely, then reject
    every later installation without changing the established binding.
    """
    if not isinstance(services, MathStructureServices):
        raise TypeError("services must be a MathStructureServices")
    missing = [field.name for field in fields(services)
               if not callable(getattr(services, field.name))]
    if missing:
        raise TypeError("non-callable math structure services: %s"
                        % ", ".join(missing))
    global _STRUCTURE_SERVICES
    if _STRUCTURE_SERVICES is not None:
        raise RuntimeError("math structure services are already installed")
    _STRUCTURE_SERVICES = services


def math_structure_services_ready():
    return _STRUCTURE_SERVICES is not None


def _services():
    services = _STRUCTURE_SERVICES
    if services is None:
        raise RuntimeError("math structure measurement services are not installed")
    return services


def normalized_math_size_pt(value):
    """Return the positive, finite body size used by every math entry path."""
    return finite_or(value, 12.0, floor=0.0, strict_floor=True)


class MathSlot:
    """An editable slot of a math structure: a named handle onto one
    ``list[Glyph]`` the caret can enter and edit in place.

    A slot is a LIVE view, not a copy.  ``get()`` returns the
    structure's actual glyph list (or None for an optional slot that is
    currently empty), so the editor can mutate it in place; ``set()``
    swaps the whole list (used to create an empty optional slot, clear
    one, or replace a grid cell).  Either path invalidates the
    structure's layout cache so the next remeasure recomputes geometry.

    ``optional`` marks a slot that may legitimately be absent (None) --
    e.g. a root index, a limit approach, an integral bound -- which the
    UI may render as an empty, enterable target.
    """
    __slots__ = ("slot_id", "optional", "_get", "_set")

    def __init__(self, slot_id, optional, getter, setter):
        self.slot_id = slot_id
        self.optional = bool(optional)
        self._get = getter
        self._set = setter

    def get(self):
        """The slot's live glyph list, or None when an optional slot is
        currently empty."""
        return self._get()

    def set(self, glyphs):
        """Replace the slot contents and invalidate the structure's
        layout cache.  Pass None (or []) to clear an optional slot."""
        self._set(glyphs)

    def __repr__(self):
        return "MathSlot(%r, optional=%r)" % (self.slot_id, self.optional)


class MathStructure:
    """
    Abstract base for all math structure types.

    Subclasses:
      - call _set_size(width_pt, height_pt, base_size_pt) at the end of
        __init__ once their bounding box is computed
      - implement to_latex() returning the LaTeX source string
      - implement draw(canvas, x_px, y_px, size_pt, viewport_scale,
        font_metrics) to paint themselves (the caller supplies the canvas;
        no GUI toolkit is imported here)
      - implement to_dict()/from_dict with a 'kind' field naming the subclass

    Editing model:
      Structures expose editable content as named glyph-list slots via
      editable_slots(), with optional per-window size overrides (slot_sizes).
      Editing is functional, not in-place: with_slot_edit() edits a clone and
      returns a new structure, so the prior value is preserved for undo.

    Optional brackets:
      Six of the seven structure kinds (all except Matrix and Cases,
      which carry their own brackets natively) accept an optional
      `brackets` field naming a wrapping bracket pair.  Recognised
      values are listed in BRACKET_KINDS.  Defaults to None (no
      brackets).  When set, get_size() returns a width that
      INCLUDES the bracket reservations, and draw() paints the
      brackets around the structure body.  to_latex() wraps the
      body with `\\left X` and `\\right Y` for the chosen pair.

      The brackets are stored as a string key (small fixed
      enumeration) rather than a (left, right) tuple, because the
      pair is always consistent ("paren" -> "(" and ")", never
      mixed) and a single string serialises trivially in the
      .mono format.
    """

    # Kind name used in to_dict / from_dict serialisation.  Each
    # subclass overrides.
    KIND = "abstract"

    # Declarative editable-slot table consumed by editable_slots().
    # Each entry is (slot_id, attribute_name, optional).  Empty on the
    # base; flat/optional structures override it, grid structures
    # (Matrix, Cases) override editable_slots() directly.
    _SLOT_SPEC: ClassVar[tuple[tuple[str, str, bool], ...]] = ()

    # Whether this structure cuts a strut or a row advance from the formula's
    # \baselineskip (an array's \@arstrut, an AMS alignment's rows, a \cfrac
    # level's \strut), so it carries the formula's leading itself
    # (``_baselineskip_ratio``: its constructor's ``baselineskip_ratio``).
    _BASELINESKIP_DEPENDENT: ClassVar[bool] = False

    def __init__(self):
        # The formula's \baselineskip as a multiple of this structure's size
        # (``_set_baselineskip_ratio``): the default leading until a
        # structure that reads it is given another.
        self._baselineskip_ratio = DEFAULT_MATH_BASELINESKIP_RATIO
        # Bounding box (in points) at the size_pt the structure was
        # constructed against.  Set by _set_size() in subclass __init__.
        self._w_pt = 0.0
        self._h_pt = 0.0
        # Size_pt the structure was sized against.  Used by get_size()
        # to scale up/down when a different scale is requested.
        self._base_size_pt = 0.0
        # Optional bracket wrapping (Phase A data layer; Phases B / C
        # add rendering + UI).  None = no brackets.  Recognised
        # values: see BRACKET_KINDS.  Set via _set_brackets() so the
        # subclass __init__ can decide where in the constructor it
        # makes sense (typically right after _set_size, since the
        # geometry might need updating to reserve bracket width).
        self.brackets = None
        # Optional bracket EXPONENT (group-power feature).  When the
        # structure is wrapped in brackets, an exponent may be paired
        # with the closing bracket and rendered at its top-right --
        # e.g. (3+4)^2.  Stored as a list[Glyph] (so the exponent can
        # itself carry per-glyph state) or None when absent.  Only
        # meaningful when self.brackets is set; an exponent with no
        # brackets is ignored at draw/latex time (it has nothing to
        # pair with).  Set via _set_bracket_exponent() in subclass
        # __init__ after _set_brackets.
        self.bracket_exponent = None
        # Optional bracket SUBSCRIPT (group-subscript feature).  Mirror
        # of bracket_exponent but rendered at the closing bracket's
        # BOTTOM-right -- e.g. (3+4)_2.  list[Glyph] or None.  Only
        # meaningful when self.brackets is set.  Independent of the
        # exponent: a structure may carry both at once.  Set via
        # _set_bracket_subscript() in subclass __init__ after
        # _set_brackets.
        self.bracket_subscript = None
        # Optional per-WINDOW size overrides (per-nested-window font size).
        # A dict {slot_id: ratio} where ratio is the window's size as a
        # multiple of the structure's body size, so the window scales
        # proportionally when the whole atom is resized.  Empty = every
        # window uses its natural size, so a structure without overrides
        # behaves and serialises exactly as before.  Set in a subclass
        # __init__ via _set_slot_sizes(...) BEFORE its box computation so
        # the box reflects any enlarged window.
        self.slot_sizes = {}

    def _set_size(self, w_pt, h_pt, base_size_pt):
        """Subclasses call this at the end of __init__."""
        self._w_pt = float(w_pt)
        self._h_pt = float(h_pt)
        self._base_size_pt = float(base_size_pt)

    @property
    def base_size_pt(self):
        """The immutable construction size exposed to edit protocols."""
        return float(self._base_size_pt)

    # ---- \left..\right delimiter, resolved at the DISPLAY size (WP-11.3) --
    #
    # A delimiter is NOT a linear function of the body size, on two independent
    # counts:
    #
    #   1. TeX's var_delimiter selects a DISCRETE variant.  It is a step
    #      function of the target height, not a proportion of it, so 2.083x the
    #      target does not yield 2.083x the chosen variant's height.
    #   2. The large variants come from lmex10, which omxlmex.fd declares
    #      SIZE-FIXED (<->sfixed*lmex10).  Their heights -- 12.000107,
    #      18.000168, 24.000229, 30.000290 pt -- are ABSOLUTE and must not
    #      scale with the document size at all.  MathScriptTfms.xi_pt already
    #      honours that rule for the extension font's parameters; ratio-scaling
    #      the chain's product downstream silently undoes it.
    #
    # Every bracketed structure resolves its delimiter ONCE, inside
    # _apply_geometry, at self._base_size_pt (remeasure is memoised on
    # (font_metrics, viewport_scale) -- size is not in the key -- and measures
    # at the base size, which never follows a resize).  Everything downstream
    # then rescaled that cached answer LINEARLY, which both counts above
    # forbid.
    #
    # The correction is the exact twin of _corrected_body_width_pt: the
    # delimiter becomes a DISPLAY-SIZE-RESOLVED term.  _record_delim_inputs
    # stores the build-size answer AND the inputs it came from; the selection
    # is then re-run over the REAL chain at the display size and the difference
    # from the linear carry is carried as three deltas,
    #
    #     dw(S) = w(S)            - w0 * r          -> box WIDTH
    #     dh(S) = (ot(S) + ob(S)) - (ot0 + ob0) * r -> box HEIGHT
    #     dy(S) = ot(S)           - ot0 * r         -> axis-from-box-top
    #
    # each of which is EXACTLY 0.0 at the build size, when the structure
    # carries no brackets, and when no delimiter was ever recorded -- so every
    # existing geometry stays byte-identical there.
    #
    # dy is what keeps the content fixed on the math axis while the box grows
    # upward -- the invariant every bracketed _apply_geometry documents.  Each
    # structure's axis reference (Fraction._bar_y_pt, Sqrt._radicand_y_pt,
    # Vector/Differential._ascent_pt, OverUnderBrace._content_y_pt,
    # Integral._integral_y_top_pt, Sum._sigma_y_top_pt, Product._pi_y_top_pt,
    # Limit._lim_y_top_pt, and the symmetric half-box of Matrix / Cases) BAKES
    # the build-size top overshoot ot0, so correcting the overshoot at the
    # display size invalidates that cached offset by exactly dy.

    def _record_delim_inputs(self, kind, size_pt, above_axis_pt,
                             below_axis_pt, math_metrics,
                             ot0, ob0, w0, top_off0, full_h0):
        """Record the build-size ``\\left..\\right`` answer AND the inputs it was
        derived from, so the selection can be re-run at any display size.

        ``kind`` is the structure's delimiter kind exactly as it was passed to
        _bracket_delimiter_geometry (None or an unrecognised value for a
        structure carrying no delimiter -- that path yields zeros here just as
        it does there, so a single code path covers both).  ``above_axis_pt`` /
        ``below_axis_pt`` are the CONTENT's extent about the math axis at the
        build size, BEFORE the overshoot grew the box.  ``math_metrics`` is the
        injected TFM provider; it is held so the chain can be re-walked, and is
        None on the pre-remeasure construction path (which then resolves to
        zeros, exactly as _bracket_delimiter_geometry does).

        Purely additive: the caller keeps its own attribute assignments, so a
        structure's build-size geometry is untouched by this call."""
        self._delim_build = (kind, float(size_pt), float(above_axis_pt),
                             float(below_axis_pt), math_metrics,
                             float(ot0), float(ob0), float(w0),
                             float(top_off0), float(full_h0))
        self._delim_cache = None

    def _delim_axis_extents_pt(self, size_pt):
        """The CONTENT's extent above / below the math axis at display
        ``size_pt`` -- the input var_delimiter sizes the delimiter from.

        Default: the build-size extents carried by the size ratio.  This is not
        an assumption about glyph ink; it is a consequence of this structure's
        OWN display geometry.  get_size returns ``self._h_pt * ratio`` and
        baseline_ascent_pt returns ``axis_ref * ratio``, so the box the content
        occupies at the display size is, by construction, the base box scaled
        by the ratio -- and the content's extent about the axis with it.
        Resolving the delimiter against anything else would size it to content
        the structure neither reserves nor paints.

        This is the single seam a structure overrides if its display geometry
        ever stops being linear in the ratio -- for instance if the size-fixed
        lmex10 big-operator box (BIGOP_GLYPH_TOTAL_H_PT,
        INTEGRAL_DISPLAY_GLYPH_TOTAL_H_PT: raw points, NOT per-size) is held
        fixed in the reserve and the paint rather than ratio-scaled with the
        rest of the box.  The delimiter then follows automatically, because it
        reads the structure's display geometry rather than assuming a rule."""
        build = getattr(self, "_delim_build", None)
        if build is None:
            return (0.0, 0.0)
        base_pt = build[1]
        if base_pt <= 0.0:
            return (0.0, 0.0)
        r = float(size_pt) / base_pt
        return (build[2] * r, build[3] * r)

    def _delim_terms_pt(self, size_pt):
        """``(overshoot_top, overshoot_bottom, pair_width, delim_top_offset,
        delim_full_height)`` in points, RESOLVED at display ``size_pt``.

        The selection is re-run over the real provider chain at ``size_pt`` --
        the size-matched small cut scaled by size/design, then the size-FIXED
        lmex10 large discretes, then the lmex10 extensible -- so the reserved
        height is always an ACTUAL variant height at that size, never an
        interpolated one.  Memoised on ``size_pt`` (one slot: a structure is
        drawn at one size per pass).

        Returns the stored build-size answer verbatim when ``size_pt`` IS the
        build size, and all-zeros when no delimiter was recorded, so both are
        bit-for-bit what the caller had before."""
        build = getattr(self, "_delim_build", None)
        if build is None:
            return (0.0, 0.0, 0.0, 0.0, 0.0)
        base_pt = build[1]
        s = float(size_pt)
        if s == base_pt or base_pt <= 0.0:
            return (build[5], build[6], build[7], build[8], build[9])
        cache = getattr(self, "_delim_cache", None)
        if cache is not None and cache[0] == s:
            return cache[1]
        above_pt, below_pt = self._delim_axis_extents_pt(s)
        terms = _services().bracket_delimiter_geometry(build[0], s, above_pt, below_pt,
                                            build[4])
        self._delim_cache = (s, terms)
        return terms

    def _delim_deltas_pt(self, size_pt):
        """``(dw, dh, dy)`` -- the display-size delimiter's departure from the
        linear carry, in points at ``size_pt``.  All three are exactly 0.0 at
        the build size and when no delimiter was recorded."""
        build = getattr(self, "_delim_build", None)
        if build is None:
            return (0.0, 0.0, 0.0)
        base_pt = build[1]
        s = float(size_pt)
        if base_pt <= 0.0 or s == base_pt:
            return (0.0, 0.0, 0.0)
        r = s / base_pt
        ot, ob, w = self._delim_terms_pt(s)[0:3]
        return (w - build[7] * r,
                (ot + ob) - (build[5] + build[6]) * r,
                ot - build[5] * r)

    def _delim_dy_pt(self, size_pt):
        """``dy`` alone -- how far the display-size top overshoot exceeds the
        linear carry of the build-size one.  Every cached top-relative offset
        bakes the build-size overshoot, so this is the shift that keeps the
        content fixed on the axis while the box grows upward."""
        return self._delim_deltas_pt(size_pt)[2]

    def _delim_one_side_pt(self, size_pt):
        """HALF the display-size delimiter pair footprint -- the horizontal
        points ONE side occupies at ``size_pt``, in DISPLAY points.

        Replaces the ``self._bracket_delim_width_pt / (2 * base) * size_pt``
        expression that was inlined at every prelude and draw site.  That
        expression is KEPT as the linear carry and the delta is added to it,
        rather than the resolved half being returned outright, so the result is
        bit-for-bit the previous value at the build size and for a structure
        that never recorded its build inputs -- and is ``w(S) / 2`` everywhere
        else, since ``w0/2*r + (w(S) - w0*r)/2 == w(S)/2``."""
        if self._base_size_pt <= 0:
            return 0.0
        return (getattr(self, "_bracket_delim_width_pt", 0.0)
                / (2.0 * float(self._base_size_pt))
                * float(size_pt)
                + self._delim_deltas_pt(size_pt)[0] / 2.0)

    def _display_box_height_pt(self, size_pt):
        """The structure's box HEIGHT at display ``size_pt``: the linear carry
        of the base box plus the delimiter's height delta.  The vertical twin
        of _display_body_width_pt, and byte-identical to ``self._h_pt * ratio``
        at the build size and for any structure with no delimiter."""
        if self._base_size_pt <= 0:
            return 0.0
        ratio = float(size_pt) / float(self._base_size_pt)
        return self._h_pt * ratio + self._delim_deltas_pt(size_pt)[1]

    @staticmethod
    def _gap_corrected_row_w_pt(glyphs, base_eff_pt, script_level,
                                cached_row_w_pt, ratio, after_ord=False):
        """Width in points of one gap-bearing math row when the structure is
        displayed at ``base_eff_pt * ratio`` rather than at its measured base.

        ``cached_row_w_pt`` is the row's width recorded at remeasure time: glyph
        ink PLUS the inter-atom gaps baked at ``base_eff_pt``.  The glyph-ink
        part scales linearly with size, so it is carried by ``* ratio``; the
        inter-atom gaps are removed and recomputed at the display size
        ``base_eff_pt * ratio`` so TeX's optical (fontdimen6) quad correction
        below 9.5 pt is honoured instead of being scaled linearly.

        Reduces to ``cached_row_w_pt * ratio`` EXACTLY when ``ratio == 1`` and
        whenever the base and display sizes fall in the same optical band (the
        gaps then scale linearly), so every structure stays byte-identical
        outside the sub-9.5 pt band-crossing regime this correction targets.
        ``after_ord``: the row opens after an empty Ord
        (``_row_atom_gaps_pt``)."""
        r = float(ratio)
        eff = float(base_eff_pt)
        g_base = sum(_services().row_atom_gaps_pt(glyphs, eff, script_level,
                                                after_ord=after_ord))
        g_disp = sum(_services().row_atom_gaps_pt(glyphs, eff * r, script_level,
                                                after_ord=after_ord))
        return (float(cached_row_w_pt) - g_base) * r + g_disp

    def _corrected_body_width_pt(self, size_pt, rows, aggregate):
        """Shared engine for every structure's ``_display_body_width_pt``.

        ``rows`` is a list of ``(glyphs, base_eff_pt, script_level,
        cached_row_w_pt)`` -- one entry per gap-bearing row that participates in
        the structure's width (a pure-glyph row, e.g. an operator symbol, is
        passed with an empty ``glyphs`` list so it contributes only its cached
        width, scaled linearly).  ``aggregate`` is a callable taking the list of
        per-row widths (in the SAME order as ``rows``) and returning their
        combined contribution to the box width, exactly mirroring how this
        structure's ``remeasure`` composed ``self._w_pt`` from those rows (e.g.
        ``max`` for a fraction, or a grid's sum-of-column-maxima).

        When no row crosses an optical band between its base and display size
        (``ratio == 1``, both sizes in one band, or both >= 9.5 pt) the method
        returns ``self._w_pt * ratio`` UNCHANGED -- bit-for-bit identical to the
        pre-correction path -- so every size at or above 9.5 pt and every
        in-band scaling stays byte-identical.  Otherwise it recomputes each
        row's inter-atom gaps at the display size and re-applies ``aggregate``,
        adding the difference to the linear result; the linear remainder of the
        box (padding, brackets, fixed internal gaps, pure-glyph symbols) rides
        along in ``self._w_pt * ratio`` untouched."""
        if self._base_size_pt <= 0:
            return self._w_pt
        ratio = float(size_pt) / float(self._base_size_pt)
        linear = self._w_pt * ratio
        from . import math_spacing as _ms
        needs_correction = False
        for _glyphs, base_eff, _lvl, _cw in rows:
            if (_ms.optical_band_key(base_eff)
                    != _ms.optical_band_key(base_eff * ratio)):
                needs_correction = True
                break
        # The delimiter is the OTHER size-nonlinear term in the box (see
        # _delim_deltas_pt) and, unlike the optical gaps, it is nonlinear at
        # every size rather than only across a band boundary -- so its delta is
        # added on both branches.  It is exactly 0.0 at the build size and for
        # a structure with no delimiter, leaving both returns byte-identical.
        delim_dw = self._delim_deltas_pt(size_pt)[0]
        if not needs_correction:
            return linear + delim_dw
        base_widths = [float(cw) for (_g, _e, _l, cw) in rows]
        disp_widths = [
            self._gap_corrected_row_w_pt(glyphs, base_eff, lvl, cw, ratio)
            for (glyphs, base_eff, lvl, cw) in rows]
        return (linear + delim_dw
                + (aggregate(disp_widths) - aggregate(base_widths) * ratio))

    # ---- editable-slot model (in-place math editing) ----
    # A structure exposes its editable glyph-list slots uniformly so
    # the caret/editor never hardcodes per-structure attribute names.

    def invalidate_layout(self):
        """Drop the remeasure cache so the next remeasure() recomputes.

        remeasure() is memoised on (font_metrics, viewport_scale),
        which does not depend on content; after a slot is edited the
        cache must be cleared or stale geometry would be returned."""
        self._remeasured_key = None
        # The display-size delimiter resolution is derived from the build-size
        # inputs _apply_geometry recorded, so it is stale for the same reason.
        self._delim_cache = None

    def _attr_slot(self, slot_id, attr, optional=False):
        """Build a MathSlot backed by a plain list[Glyph] attribute.  A
        nested structure the edit puts in it is built at the size this
        structure sets it at (:meth:`_rebase_nested`)."""
        def _get():
            return getattr(self, attr, None)
        def _set(glyphs):
            setattr(self, attr, glyphs)
            self._rebase_nested(self._base_size_pt)
            self.invalidate_layout()
        return MathSlot(slot_id, optional, _get, _set)

    def _set_baselineskip_ratio(self, ratio):
        """Store the formula's \\baselineskip as a multiple of this
        structure's size: a positive, finite number, else -- None, or a
        malformed save -- the default leading
        (``DEFAULT_MATH_BASELINESKIP_RATIO``).  A structure that reads it calls
        this in __init__ before it measures anything (and before
        ``_rebase_nested``, which hands it on)."""
        from .value_guards import finite_or
        value = DEFAULT_MATH_BASELINESKIP_RATIO
        if not isinstance(ratio, bool):
            value = finite_or(ratio, value, floor=0.0, strict_floor=True)
        self._baselineskip_ratio = value

    def _baselineskip_pt(self, size_pt):
        """The formula's \\baselineskip, in points, for this structure set at
        ``size_pt``."""
        return self._baselineskip_ratio * float(size_pt)

    def _baselineskip_to_dict(self, out):
        """Write the leading into ``out`` (this structure's to_dict) when it is
        not the default, so every structure without one serialises as
        before."""
        if self._baselineskip_ratio != DEFAULT_MATH_BASELINESKIP_RATIO:
            out["baselineskip_ratio"] = self._baselineskip_ratio

    def _nested_structures(self):
        """The structures nested in this one's editable slots, outermost
        first."""
        found = []
        for slot in self.editable_slots():
            for glyph in slot.get() or ():
                struct = getattr(glyph, "structure", None)
                if struct is not None and hasattr(struct, "to_dict"):
                    found.append(struct)
        return found

    def baselineskip_ratio(self):
        """The \\baselineskip this structure's formula is set under, as a
        multiple of the formula's size: this structure's own when it reads
        it, else the first nested structure's that does (outermost first),
        else the default leading.  One value for a whole tree -- a structure
        hands its ratio to every structure nested in it
        (``_rebase_nested``) -- so the export writes it as the formula's
        \\fontsize leading and every strut the canvas cut from it is the
        one TeX cuts."""
        ratio = self._tree_baselineskip_ratio()
        return DEFAULT_MATH_BASELINESKIP_RATIO if ratio is None else ratio

    def _tree_baselineskip_ratio(self):
        """The ratio of the first structure in this tree that reads one
        (this one, then its nested ones, outermost first), or None."""
        if self._BASELINESKIP_DEPENDENT:
            return self._baselineskip_ratio
        for struct in self._nested_structures():
            ratio = struct._tree_baselineskip_ratio()
            if ratio is not None:
                return ratio
        return None

    def _tree_reads_other_ratio(self, ratio):
        """Whether a structure in this tree reads a ratio other than
        ``ratio``."""
        if self._BASELINESKIP_DEPENDENT and self._baselineskip_ratio != ratio:
            return True
        return any(struct._tree_reads_other_ratio(ratio)
                   for struct in self._nested_structures())

    def _row_style(self, slot_id):
        """The style the row ``slot_id`` is set in, as ``cramped`` /
        ``display`` keywords for the row helpers
        (``Fraction._row_script_lifts_pt``): none by default -- a row set in
        text style, uncramped.  A structure whose export sets a row otherwise
        says so."""
        return {}

    def _limit_script_row_of(self, slot_id, glyphs):
        """The formula's text size for a slot set in script style -- a big
        operator's bound, a limit's approach, a root index, which the export
        writes into a script list (``_{..}`` / ``^{..}``) or \\r@@t's
        scriptscript box -- so that its own scripts are set at that formula's
        scriptscript size (``Fraction._glyph_effective_size_pt``); None for a
        slot boxed in a formula of its own (a per-window override, or a
        nested structure: ``_field_row_style``), and during construction,
        before the structure's size is set (the approximate pass remeasure
        supersedes)."""
        if self._slot_size_ratio(slot_id) or _services().cell_has_nested_structure(
                glyphs or ()):
            return None
        base = float(getattr(self, "_base_size_pt", 0.0) or 0.0)
        if base <= 0.0:
            return None
        return _ScriptRow(base, 2) if slot_id == 'index' else base

    def _field_row_style(self, slot_id, glyphs, natural, script_host):
        """Style and outer transform of the field's emitted formula."""
        nested = _services().cell_has_nested_structure(glyphs)
        ratio = self._slot_size_ratio(slot_id)
        if not ratio and nested and script_host:
            base = float(getattr(self, '_base_size_pt', 0.0) or 0.0)
            if base > 0.0:
                level = 2 if script_host == 2 else 1
                ratio = _services().declared_script_size_pt(base, level) / base
        if ratio or (nested and script_host):
            return {'display': nested, **({'row_scale': ratio} if ratio else {})}
        return natural

    def _nested_rebase_rows(self, size_pt):
        """``(glyphs, row_size_pt, script_row_of)`` for each row of this
        structure, built at ``size_pt``, for :meth:`_rebase_nested`: every
        editable slot, at ``size_pt``.  The export sets a nested structure on
        a slot's own level at the structure's size before anything scales it
        -- bare in a row at that size, or boxed at it in
        ``\\scalebox{f}{$..$}`` for a per-window override or a script host
        (``_slot_field_latex``), the canvas then drawing it scaled by the
        same factor -- and one in a script of the slot at that script's size
        (``Fraction._glyph_effective_size_pt``)."""
        rows = []
        for slot in self.editable_slots():
            glyphs = slot.get()
            if glyphs:
                rows.append((glyphs, float(size_pt), None))
        return rows

    def _rebase_nested(self, size_pt):
        """Each nested structure in the rows :meth:`_nested_rebase_rows`
        names, built at the size this structure sets it at
        (``structure_at_size``) where it was built at another, so its
        size-fixed lengths -- the rule thickness, the extension font's signs
        and spacings, \\nulldelimiterspace -- are TeX's at that size and not
        another size's scaled.  The row's glyph is replaced by a copy holding
        the rebuilt structure; the glyph itself is never changed (a
        MathContainer is immutable).  A structure already built at its size
        is kept.

        The rebuilt structures take this tree's \\baselineskip ratio
        (``baselineskip_ratio``): a formula has one \\baselineskip, so a
        structure nested in it -- moved in from another formula, say --
        cuts its struts from this formula's leading."""
        ratio = self.baselineskip_ratio()
        for glyphs, row_size_pt, script_row_of in \
                self._nested_rebase_rows(size_pt):
            if not glyphs:
                continue
            for index, glyph in enumerate(glyphs):
                struct = getattr(glyph, "structure", None)
                if struct is None or not hasattr(struct, "to_dict"):
                    continue
                eff = _services().glyph_effective_size_pt(
                    glyph, row_size_pt, script_row_of)
                if (float(getattr(struct, "_base_size_pt", 0.0)) == eff
                        and not struct._tree_reads_other_ratio(ratio)):
                    continue
                rebased = _copy.copy(glyph)
                rebased.structure = _services().structure_at_size(
                    struct, eff, baselineskip_ratio=ratio)
                glyphs[index] = rebased

    def editable_slots(self):
        """Ordered list of MathSlot (Tab/navigation order).  Default:
        built from the declarative _SLOT_SPEC.  Structures with no
        editable glyph slots (e.g. LineBreak) return []."""
        return [self._attr_slot(sid, attr, opt)
                for (sid, attr, opt) in self._SLOT_SPEC]

    # ---- per-window size overrides (per-nested-window font size) ----

    def _set_slot_sizes(self, mapping):
        """Store the per-window size overrides: a dict {slot_id: ratio},
        ratio being the window's size as a multiple of the structure's body
        size.  Only positive, FINITE ratios are kept; anything else is
        dropped defensively so a malformed save never crashes the load.
        None or an empty/!dict clears the overrides.  Subclasses call this
        in __init__ (before computing their box) and pass the value through
        to_dict / _from_dict_impl so overrides round-trip.

        Finding I-06 (2026-09-04 audit): the former `r > 0.0` comparison
        rejected NaN only by accident and let +Infinity straight through as
        a persisted math-slot size ratio; the local import of finite_or
        (matching this module's own deferred-import convention for
        monolith_core siblings, e.g. math_spacing / math_accent_faces)
        closes both via an explicit math.isfinite check."""
        from .value_guards import finite_or
        clean = {}
        if isinstance(mapping, dict):
            for k, v in mapping.items():
                if k is None:
                    continue
                r = finite_or(v, None, floor=0.0, strict_floor=True)
                if r is not None:
                    clean[str(k)] = r
        self.slot_sizes = clean

    def _slot_size_ratio(self, slot_id):
        """The size-override ratio for a window, or None if it uses its
        natural size.  Layout / draw / to_latex multiply this into the
        window's size where present."""
        return self.slot_sizes.get(slot_id)

    def _slot_sizes_to_dict(self):
        """JSON-safe overrides dict for to_dict(), or None when there are
        none -- so a structure with no overrides serialises byte-for-byte as
        before (no 'slot_sizes' key)."""
        if not self.slot_sizes:
            return None
        return {k: float(v) for k, v in sorted(self.slot_sizes.items())}

    def _set_bracket_exponent(self, exponent):
        """
        Subclasses call this in __init__ (after _set_brackets) to set
        the optional bracket-exponent.  Accepts:
          - None / empty            -> no exponent
          - str                     -> converted to a flat list[Glyph]
          - list[Glyph]             -> stored as-is
        Stores self.bracket_exponent as a non-empty list[Glyph] or
        None.  Does NOT update geometry; the structure's geometry pass
        ends with ``_stamp_bracket_scripts``, which reserves it.

        Defensive: any falsy / unrecognised input becomes None so a
        malformed save never crashes the load.
        """
        self.bracket_exponent = _services().normalize_bracket_exponent(exponent)

    def _set_bracket_subscript(self, subscript):
        """
        Subclasses call this in __init__ (after _set_bracket_exponent)
        to set the optional bracket-subscript.  Same contract as
        _set_bracket_exponent: None/empty/str/list[Glyph] -> a
        non-empty list[Glyph] or None.  Does NOT update geometry; the
        structure's geometry pass ends with ``_stamp_bracket_scripts``,
        which reserves it.
        """
        self.bracket_subscript = _services().normalize_bracket_subscript(subscript)

    def _stamp_bracket_scripts(self, size_pt, math_metrics=None):
        """Reserve the bracket exponent and subscript, the last step of a
        geometry pass: ``_bracket_scripts_geometry_pt`` on the structure's
        own box -- its baseline ascent and descent with no script reserved,
        which is the box of the bracketed group the export writes the
        scripts on -- in the structure's own style (display unless
        ``is_inline``).  Stamps the widths and the rise / fall the box gains
        (``get_size`` / ``baseline_*`` add them) and the two baselines the
        painters seat the scripts on, relative to the box's top and bottom
        (``_bracket_exp_drop_pt`` / ``_bracket_sub_seat_pt``)."""
        self._bracket_exp_extra_w_pt = 0.0
        self._bracket_exp_extra_h_pt = 0.0
        self._bracket_sub_extra_w_pt = 0.0
        self._bracket_sub_extra_h_pt = 0.0
        self._bracket_exp_drop_pt = 0.0
        self._bracket_sub_seat_pt = 0.0
        if self.brackets is None or not (self.bracket_exponent
                                         or self.bracket_subscript):
            return
        size = float(size_pt)
        box_ht = float(self.baseline_ascent_pt(size))
        box_dp = float(self.baseline_descent_pt(size))
        inline = getattr(self, "is_inline", None)
        display = not (callable(inline) and inline())
        (self._bracket_exp_extra_w_pt, self._bracket_exp_extra_h_pt,
         self._bracket_exp_drop_pt, self._bracket_sub_extra_w_pt,
         self._bracket_sub_extra_h_pt, self._bracket_sub_seat_pt) = (
            _services().bracket_scripts_geometry_pt(
                self.brackets, self.bracket_exponent, self.bracket_subscript,
                size, box_ht, box_dp, math_metrics, display=display))

    def _set_brackets(self, brackets):
        """
        Subclasses call this in __init__ (after _set_size) to set
        the optional bracket-wrap value.  Validates against the
        BRACKET_KINDS enum and clamps unknown values to None
        defensively -- a typo in a saved .mono never crashes the
        load.  Sets self.brackets to either a valid kind or None.

        Does NOT update _w_pt.  The caller is responsible for
        adding the bracket horizontal reservation to its size
        computation BEFORE calling _set_size (typically by adding
        _bracket_extra_width_pt(brackets, size_pt) to the
        structure's natural total_w).
        """
        if brackets is None:
            self.brackets = None
            return
        if brackets in BRACKET_KINDS:
            self.brackets = brackets
        else:
            # Unknown kind -> defensively no-bracket.
            self.brackets = None

    def _display_body_width_pt(self, size_pt):
        """The structure's base box width (``self._w_pt``) evaluated at display
        ``size_pt``.  Default: pure linear scaling ``self._w_pt * ratio`` -- the
        correct behaviour for a structure whose width carries no size-nonlinear
        inter-atom gaps.  Structures that DO reserve inter-atom gaps override
        this to recompute the gap portion at the display size (so the reserved
        width tracks TeX's optical fontdimen6 correction below 9.5 pt) while
        remaining byte-identical to ``self._w_pt * ratio`` at the build size and
        for any display size sharing the base's optical band."""
        if self._base_size_pt <= 0:
            return 0.0
        return (self._w_pt * (float(size_pt) / float(self._base_size_pt))
                + self._delim_deltas_pt(size_pt)[0])

    def get_size(self, size_pt, viewport_scale):
        """
        Return (width_pt, height_pt) for this structure at the given
        size.  O(1): the structure's base bounding box is cached and
        scaled linearly.

        size_pt is the body size of the surrounding text (the size_pt
        of the MathContainer Glyph that wraps this structure).
        viewport_scale is passed through for API symmetry with
        FontMetrics.measure_pt but is NOT used here -- the FlowEngine
        works entirely in points and applies viewport_scale only at
        the final pt->px conversion.
        """
        if self._base_size_pt <= 0:
            return (0.0, 0.0)
        return (self._display_body_width_pt(size_pt),
                self._display_box_height_pt(size_pt))

    def to_latex(self):
        """Subclasses override."""
        raise NotImplementedError("MathStructure.to_latex() is abstract")

    def baseline_ascent_pt(self, size_pt):
        """
        How far the structure extends ABOVE the line baseline when
        rendered at the given size.  Default: math_h_pt (full
        structure height).  The line baseline sits at the
        structure's BOTTOM edge -- standard for display-style
        structures (Sum, Product, Integral, Limit, Sqrt, Matrix,
        Cases) whose draw() formula is `top_y_px = y_baseline_px -
        h_px`.

        Subclasses with baseline-centered drawing (Fraction)
        override to return a smaller value, putting the line
        baseline at the structure's vertical center (or wherever
        the structure's typographic baseline sits).
        """
        if self._base_size_pt <= 0:
            return 0.0
        ratio = float(size_pt) / float(self._base_size_pt)
        return self._h_pt * ratio

    def baseline_descent_pt(self, size_pt):
        """
        How far the structure extends BELOW the line baseline.
        Default: 0.0 (bottom-anchored).  Subclasses with
        baseline-centered drawing return the portion of math_h
        below baseline.
        """
        return 0.0

    def draw(self, canvas, x_px, y_baseline_px, size_pt, viewport_scale,
             font_metrics, fill="white", tags=()):
        """Subclasses override."""
        raise NotImplementedError("MathStructure.draw() is abstract")

    def to_dict(self):
        """Subclasses override."""
        raise NotImplementedError("MathStructure.to_dict() is abstract")

    # -------------------------------------------------------------------
    # Polymorphic deserialisation -- factory method on the base class.
    # -------------------------------------------------------------------
    @staticmethod
    def from_dict(data):
        """
        Reconstruct a math structure from a dict produced by
        to_dict().  Dispatches on the 'kind' field.  Raises
        ValueError on missing/unknown kind.

        This factory is the single deserialisation entry point; the
        Glyph layer (MathContainer.from_dict) calls into here.
        """
        if not isinstance(data, dict):
            raise ValueError(
                f"math structure data is not a dict: {type(data).__name__}")
        kind = data.get("kind")
        if kind is None:
            raise ValueError("math structure dict missing 'kind' field")
        # Finding O-08 (2026-09-05 audit): _KIND_REGISTRY is a dict, so
        # `_KIND_REGISTRY.get(kind)` requires `kind` to be hashable -- a
        # malformed save's non-hashable "kind" (a list or an object/dict)
        # raised TypeError computing that hash, rather than the documented
        # "unknown kind" ValueError every other bad kind value already
        # produces below.
        try:
            cls = _KIND_REGISTRY.get(kind)
        except TypeError:
            cls = None
        if cls is None:
            raise ValueError(f"unknown math structure kind: {kind!r}")
        # Normalize the catalog-wide body-size field before any concrete
        # deserializer performs geometry.  JSON rejects these values at the
        # file boundary, but this factory is also used by in-memory and rich
        # clipboard paths that can supply NaN or infinity directly.
        data = dict(data)
        data["size_pt"] = normalized_math_size_pt(data.get("size_pt", 12.0))
        obj = cls._from_dict_impl(data)
        # Per-window size overrides are carried centrally so they round-trip
        # for every structure kind.  A structure that renders them also
        # reads them in its _from_dict_impl and passes them to __init__ (so
        # its box is computed WITH the overrides); this re-affirms the same
        # value and is harmless.  Absent/!dict leaves the {} default.
        ss = data.get("slot_sizes")
        if isinstance(ss, dict) and ss:
            obj._set_slot_sizes(ss)
        return obj

    @classmethod
    def _from_dict_impl(cls, data):
        """Subclasses override.  Builds an instance from the dict."""
        raise NotImplementedError(
            f"{cls.__name__}._from_dict_impl is abstract")


_KIND_REGISTRY: dict[str, type] = {}


def math_structure_types():
    """Registered native structure classes as an immutable snapshot."""
    return tuple(_KIND_REGISTRY.values())


def math_structure_type(kind):
    """Registered native structure class for ``kind``, or ``None``."""
    return _KIND_REGISTRY.get(kind)


def register_math_structure(cls):
    """Register one canonical structure class for a nonempty kind.

    Reapplying the decorator to the identical class is idempotent.  A
    different class may never replace an occupied kind because persisted
    dispatch and already-created instances must retain one class identity.
    """
    if not isinstance(cls, type) or not issubclass(cls, MathStructure):
        raise TypeError("registered math structure must subclass MathStructure")
    kind = getattr(cls, "KIND", None)
    if not isinstance(kind, str) or not kind:
        raise ValueError("registered math structure KIND must be a nonempty string")
    current = _KIND_REGISTRY.get(kind)
    if current is not None and current is not cls:
        raise ValueError("math structure kind %r is already registered" % kind)
    if current is None:
        _KIND_REGISTRY[kind] = cls
    return cls


__all__ = (
    "MathSlot", "MathStructure", "MathStructureServices",
    "install_math_structure_services", "math_structure_services_ready",
    "register_math_structure", "math_structure_types", "math_structure_type",
    "normalized_math_size_pt", "DEFAULT_MATH_BASELINESKIP_RATIO",
    "BRACKET_PAREN", "BRACKET_SQUARE", "BRACKET_BRACE", "BRACKET_ABS",
    "BRACKET_NORM", "BRACKET_ANGLE", "BRACKET_KINDS",
)
