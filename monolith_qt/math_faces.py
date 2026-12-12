"""Math-face QFonts for canvas math-glyph painting (TFM-face parity).

The math advance authority (``tfm_widths.MathScriptTfms``, injected as
``font_metrics.math_metrics``) already routes each ASCII math glyph to the font
metric pdflatex sets it from -- OML math-italic ``lmmi`` for a letter, OT1 roman
``rm-lmr`` for a digit.  The PAINT path, however, historically drew every math
glyph in the roman serif with Qt's italic slant applied.  A slanted roman glyph's
ink leans RIGHT of its advance box (measured: ``x`` +12.2 %, ``3`` +10.6 % past
the advance), whereas the math faces the metric and the exported PDF use keep the
ink INSIDE the advance box (``x`` -2.3 %, ``3`` -8.6 %).  Where a rule pins the
advance-box edge -- the radical's vinculum, whose width is exactly the sum of the
radicand ``CHARWD`` values -- the trailing glyph's ink then overhangs the bar on
the canvas, a divergence from pdflatex (whose trailing radicand ink sits inside
the vinculum: box-to-box, -0.84 pt for a digit, -1.08 pt for a math letter).

This provider closes that gap at its source, by painting each math glyph in the
SAME face its advance came from: the Latin Modern Math math-italic glyph (at its
Unicode Mathematical Italic codepoint) for an ASCII letter, and the upright Latin
Modern Roman glyph for a digit.  The drawn glyph is then the TFM glyph, so its ink
is contained in the advance box exactly as in the PDF -- no shift, no scale, no
rule change.  The cursor advance and the vinculum are untouched (they remain the
TFM ``CHARWD``); only the glyph SHAPE painted inside the reserved box changes.

The provider is duck-typed and OPTIONAL.  ``resolve`` returns ``None`` whenever
the required family is not installed or the character is outside the routed
classes, and the caller then paints exactly as before (byte-for-byte).  An
environment without Latin Modern Math is therefore unchanged, and no other font
is ever substituted -- the fix only ever REPLACES a slanted-roman impostor with
its true math face, or leaves the paint as it was.
"""

from PySide6.QtGui import QFont, QRawFont

from monolith_qt.math_calligraphic_font import calligraphic_family
from monolith_qt.optical_lm import get_optical_lm

# The families the math faces resolve to.  These are the same Latin Modern master
# families the metric authority and the exported PDF use; nothing else is ever
# substituted (an unresolvable family yields None -> the caller's current path).
_MATH_ITALIC_FAMILY = "Latin Modern Math"
_ROMAN_FAMILY = "Latin Modern Roman"

# The four differential operator SYMBOLS whose Unicode point differs from the TeX
# slot pdflatex sets them from, mapped to the Latin Modern face + draw code point
# that paints the SAME glyph the exported PDF draws (its advance stays the TFM
# CHARWD the core reserves; only the painted shape changes).  Verified against the
# reference export's glyph nodes:
#   partial (U+2202) -> Latin Modern Math, drawn at U+2202 (OML/lmm partialdiff)
#   delta   (U+03B4) -> Latin Modern Math, drawn at U+1D6FF (Mathematical Italic
#                       small delta -- the math-italic lowercase Greek glyph)
#   nabla   (U+2207) -> Latin Modern Math, drawn at U+2207 (OMS/lmsy nabla)
#   Delta   (U+0394) -> UPRIGHT Latin Modern Roman at U+0394 (lmodern sets uppercase
#                       Greek from OT1/lmr, so it is the roman face, not the math
#                       one -- optical-cut-matched exactly like a roman digit)
# Structured (family, draw_str, slant) identically to the letter / digit branches
# in resolve, so the shared cut / pixel-size / cache path below handles them
# unchanged; any family not installed still yields None (caller paints as before).
_MATH_SYMBOL_FACE = {
    "\u2202": (_MATH_ITALIC_FAMILY, "\u2202", False),
    "\u03b4": (_MATH_ITALIC_FAMILY, "\U0001D6FF", False),
    "\u2207": (_MATH_ITALIC_FAMILY, "\u2207", False),
    "\u0394": (_ROMAN_FAMILY, "\u0394", False),
    # Relation symbols < > = are UPRIGHT in TeX math, not slanted letters, so the
    # default paint path (roman serif + Qt synthetic italic) is wrong for them.
    # Each maps to the exact font pdflatex sets it from, drawn upright:
    #   `<` \mathcode "313C -> class 3 (rel), family 1 -> OML lmm (Latin Modern
    #        Math), slot 60; the glyph is the upright less-than relation.
    #   `>` \mathcode "313E -> family 1 -> OML lmm, slot 62; upright greater-than.
    #   `=` \mathcode "303D -> family 0 -> OT1 lmr (Latin Modern Roman), slot 61;
    #        the upright equals, the roman face digits already use.
    # Paint-only: the glyph advance/box is measured elsewhere and is unchanged;
    # the real upright glyph sits INSIDE that advance, unlike the synthetic slant
    # it replaces, which overhangs it.
    "<": (_MATH_ITALIC_FAMILY, "<", False),
    ">": (_MATH_ITALIC_FAMILY, ">", False),
    "=": (_ROMAN_FAMILY, "=", False),
    # ASCII hyphen-minus typed as a binary operator: TeX sets `-` \mathcode "2200
    # -> family 2 -> OMS lmsy slot 0, which is the MINUS glyph (U+2212), NOT the
    # hyphen (U+002D) the roman fallback would paint.  Draw the real upright minus
    # from Latin Modern Math at U+2212.
    "-": (_MATH_ITALIC_FAMILY, "\u2212", False),
}


def _math_italic_char(ch):
    """ASCII letter -> the Unicode character whose glyph, in a unicode-math font
    such as Latin Modern Math, is the ``lmmi`` math-italic letter.

    Lowercase a-z map to U+1D44E.. and uppercase A-Z to U+1D434.. (the
    Mathematical Italic block), except lowercase ``h``: that one slot is reserved
    in the block, so Unicode places the italic ``h`` at U+210E PLANCK CONSTANT --
    the glyph unicode-math fonts carry for a math-italic ``h``.  A non-letter is
    returned unchanged (its caller never asks for the italic mapping)."""
    o = ord(ch)
    if "a" <= ch <= "z":
        if ch == "h":
            return "\u210E"
        return chr(0x1D44E + (o - 0x61))
    if "A" <= ch <= "Z":
        return chr(0x1D434 + (o - 0x41))
    return ch


# Lowercase Greek is math-ITALIC in TeX (pdflatex sets alpha, delta, the var*
# forms from OML/lmm/it), exactly like an ASCII letter -- so it is painted from
# the Mathematical Italic Greek block, never a synthetic slant.  alpha..omega
# (U+03B1..U+03C9, final sigma U+03C2 included) sit contiguously against the MI
# block U+1D6FC..; the lunate / variant forms have discrete MI symbol points.
_GREEK_VARIANT_MATH_ITALIC = {
    "\u03f5": "\U0001D716",   # varepsilon
    "\u03d1": "\U0001D717",   # vartheta
    "\u03f0": "\U0001D718",   # varkappa
    "\u03d5": "\U0001D719",   # varphi
    "\u03f1": "\U0001D71A",   # varrho
    "\u03d6": "\U0001D71B",   # varpi
}


def _math_italic_greek_char(ch):
    """Lowercase Greek letter -> the Mathematical Italic code point whose glyph,
    in Latin Modern Math, is the ``lmmi`` math-italic Greek letter pdflatex draws
    (verified: alpha, delta, and every var* form render OML/lmm/it).  Returns
    None for anything that is not lowercase Greek, so the caller's other branches
    still decide it."""
    o = ord(ch)
    if 0x03B1 <= o <= 0x03C9:                 # alpha..omega (final sigma incl.)
        return chr(0x1D6FC + (o - 0x03B1))
    return _GREEK_VARIANT_MATH_ITALIC.get(ch)


# Uppercase Greek is UPRIGHT in TeX (pdflatex sets Gamma, Delta from OT1/lmr) --
# the roman face, exactly like the Delta entry above.  U+03A2 is an unassigned
# hole in the Greek block (no letter), so it is excluded; U+03F4 (capital theta
# symbol) is the one variant capital, treated upright with the rest.
_UPPERCASE_GREEK = frozenset(
    [chr(c) for c in range(0x0391, 0x03AA) if c != 0x03A2] + ["\u03F4"]
)


# The exact set of symbols the math palette offers.  monolith_core.symbols is the
# single, toolkit-agnostic source of truth for that vocabulary (shared by the
# floating Symbol Palette and the canvas "Insert Symbol" menu), so importing it
# here -- the Qt layer depending on the core, the one-way direction the stack
# allows -- keeps this classifier and the palette from ever drifting.  It is used
# ONLY to classify a glyph's TeX italic/upright nature for the SYNTHETIC-FALLBACK
# slant (see MathFaceFonts.intended_slant); it never affects advance, face, draw
# code point or geometry.  Every palette symbol that is not a math-italic letter
# or lowercase Greek is set UPRIGHT by TeX math.  Imported defensively so this
# module stays importable even where the core symbol table cannot be reached
# (the classifier then simply yields None for those glyphs -> unchanged fallback).
try:
    from monolith_core.symbols import CATEGORIES as _PALETTE_CATEGORIES
    _PALETTE_CHARS = frozenset(
        ch for _name, _chars in _PALETTE_CATEGORIES for ch in _chars
    )
except Exception:
    _PALETTE_CHARS = frozenset()


# The math-ITALIC letterlike glyph(s) the palette offers: U+2113 SCRIPT SMALL L
# (\ell), which TeX sets in math-italic like a variable.  Every other letterlike
# palette glyph -- blackboard R/N/Z..., Fraktur Re/Im, hbar, aleph, Weierstrass p
# -- is upright, so only script-l is listed here.
_ITALIC_LETTERLIKE = frozenset(["\u2113"])


class MathFaceFonts:
    """Resolve the TFM math face + draw glyph for a single ASCII math character.

    Pixel sizing mirrors ``QtFontMetrics.get_font`` exactly
    (``max(2, round(size_pt * viewport_scale))``) so the painted glyph is the
    same true size as every other glyph on the row -- only its face/shape changes.
    Fonts are cached per (family, pixel_size, bold)."""

    def __init__(self):
        self._font_cache = {}
        self._supplies = {}

    def _really_supplies(self, family, draw_str):
        """True when Qt ACTUALLY loads ``family`` and it really carries every
        code point in ``draw_str``.  Cached per (family, string).

        This replaces a ``QFontDatabase.families()`` membership test, which was
        the wrong question in two separate ways.

        First, ``families()`` is an ENUMERATION, and a font Qt can load is not
        guaranteed to appear in it under the name Qt loads it by.  Measured on
        the Windows build machine (WP-17.0): ``families()`` returned 176 names
        and NOT ONE of them was a Latin Modern family, so every math glyph took
        the synthetic-slant fallback -- while the fallback's own ``QFont("Latin
        Modern Roman")`` resolved with ``exactMatch`` true and a Latin Modern
        optical style name.  The enumeration said absent; the font system said
        present.  ``resolve`` believed the enumeration and painted the impostor
        the whole module exists to remove, with ink overhanging the reserved
        advance box by up to 63 px at 30 pt.

        Second, the old test asked about the MASTER family and then painted from
        ``cut or family``.  Nothing checked the optical CUT, so a cut Qt could
        not supply was substituted in silence.  This asks about the family that
        is actually painted from.

        ``QRawFont`` is the authority because it reports the font Qt genuinely
        loaded rather than the one that was requested: comparing its
        ``familyName`` to the request detects substitution directly (a bogus
        family reports the system fallback, verified), and a glyph index of 0 is
        ``.notdef``, which proves the code point is not really carried.  Both
        must hold, so this can never approve a substituted face -- which matters
        because the caller paints at TFM advances, and painting a substituted
        font at another font's advances would be worse than the fallback.

        Any fault yields False, so an environment where this cannot be decided
        keeps the caller's existing path exactly as before.
        """
        key = (family, draw_str)
        cached = self._supplies.get(key)
        if cached is not None:
            return cached
        ok = False
        try:
            probe = QFont(family)
            probe.setPixelSize(64)
            raw = QRawFont.fromFont(probe)
            if raw.familyName() == family:
                indexes = raw.glyphIndexesForString(draw_str)
                ok = bool(indexes) and all(int(i) != 0 for i in indexes)
        except Exception:
            ok = False
        self._supplies[key] = ok
        return ok

    def _math_font_has(self, char):
        """True if Latin Modern Math carries a real (non-.notdef) glyph for
        ``char``.  This guards the general upright-symbol branch of ``resolve``
        so a code point the math font does not carry falls back to the caller's
        path (a synthetic-but-present glyph) instead of painting a .notdef box.

        Delegates to ``_really_supplies`` so there is ONE test in this module for
        "does this family really give me this glyph", rather than two that can
        disagree about whether a family is present."""
        # Registration is no longer a side effect of ordinary Roman text
        # resolution. Own the math-face prerequisite here, immediately before
        # the supply test that can permanently memoize its answer.
        try:
            get_optical_lm().ensure_math_face()
        except Exception:
            pass
        return self._really_supplies(_MATH_ITALIC_FAMILY, char)

    def intended_slant(self, char):
        """The italic/upright a glyph's TeX math class calls for, decided from
        the CHARACTER ALONE -- independent of whether Latin Modern Math / Roman
        is installed.  Returns:

          * ``True``  -- math-italic: an ASCII letter, lowercase Greek (incl. the
            variant forms), or script-l, all of which TeX sets in math-italic
            like a variable;
          * ``False`` -- upright: an ASCII digit, uppercase Greek, or any relation
            / operator / arrow / set-logic / punctuation math symbol (every
            palette glyph that is not one of the italic letters above), all of
            which TeX sets upright;
          * ``None``  -- out of scope: the caller keeps its own default slant.

        This is the slant a caller's SYNTHETIC fallback should apply when
        ``resolve`` cannot supply the real math face (the family is not
        installed).  It mirrors ``resolve``'s italic/upright split exactly but
        needs no font, so an upright math symbol stays upright even where Latin
        Modern Math is absent -- instead of being wrongly slanted by a blanket
        synthetic italic.  ``resolve``'s ``slant`` field is deliberately NOT
        reused: there it means "slant the resolved (already-correct) face," which
        is ``False`` for a letter because the Mathematical-Italic glyph is
        natively italic; the synthetic ROMAN fallback, by contrast, must be
        slanted ``True`` to approximate that same letter's math-italic."""
        if not char or len(char) != 1:
            return None
        # Math-italic classes (TeX sets these slanted, like variables): ASCII
        # letters, lowercase Greek incl. the var* forms, and script-l.
        if ord(char) < 128 and char.isalpha():
            return True
        if _math_italic_greek_char(char) is not None:
            return True
        if char in _ITALIC_LETTERLIKE:
            return True
        # Upright classes: ASCII digits, uppercase Greek, the upright symbol-face
        # overrides (< > = - partialdiff nabla Delta), and every other palette
        # symbol (relations / operators / arrows / set / logic / punctuation),
        # all set upright by TeX.  (Lowercase delta in _MATH_SYMBOL_FACE is caught
        # by the lowercase-Greek test above, so only upright entries reach here.)
        if ord(char) < 128 and char.isdigit():
            return False
        if char in _UPPERCASE_GREEK:
            return False
        if char in _MATH_SYMBOL_FACE:
            return False
        if char in _PALETTE_CHARS:
            return False
        return None

    def resolve(self, char, size_pt, bold, viewport_scale):
        """Return ``(QFont, draw_str)`` to paint ``char`` in its TFM math face,
        or ``None`` to fall back to the caller's default paint.

        Every math glyph is painted in its real Latin Modern face -- the one
        pdflatex sets it from -- so nothing is left to the caller's synthetic
        italic slant.  The italic / upright split follows TeX exactly (verified
        against the reference export's glyph nodes):

          * ASCII letter -> OML/lmm math-italic, via its Mathematical Italic code
            point (natively italic);
          * ASCII digit -> OT1/lmr upright roman;
          * lowercase Greek (incl. the var* forms) -> OML/lmm math-italic, via its
            Mathematical Italic Greek code point;
          * uppercase Greek -> OT1/lmr upright roman, like Delta;
          * every other symbol -- relations, operators, arrows, set / logic, big
            operators, blackboard, punctuation -> OMS/lmsy, OMX/lmex or OT1/lmr,
            all UPRIGHT: the real glyph is painted from Latin Modern Math at its
            own code point (``_MATH_SYMBOL_FACE`` overrides the handful whose draw
            point differs from their Unicode point, e.g. ``-`` -> U+2212 minus).

        The face is paint-only: the glyph's advance / box is the TFM quantity the
        core already reserves, unchanged.  A code point Latin Modern Math does not
        carry, or a missing family, returns ``None`` so the caller's existing path
        stands."""
        if not char or len(char) != 1:
            return None
        greek_italic = _math_italic_greek_char(char)
        sym = _MATH_SYMBOL_FACE.get(char)
        # A calligraphic capital is painted from its own cut's face (the cut
        # chosen by the rule its metrics use), which already carries the
        # weight: it is never emboldened again.
        calligraphic = calligraphic_family(char, size_pt, bold)
        weight_in_face = calligraphic is not None
        if calligraphic is not None:
            family, draw_str, slant = calligraphic, char, False
        elif sym is not None:
            family, draw_str, slant = sym
        elif ord(char) < 128 and char.isalpha():
            family = _MATH_ITALIC_FAMILY
            draw_str = _math_italic_char(char)
            slant = False   # the math-italic glyph is natively italic
        elif ord(char) < 128 and char.isdigit():
            family = _ROMAN_FAMILY
            draw_str = char
            slant = False   # math digits are upright roman
        elif greek_italic is not None:
            family = _MATH_ITALIC_FAMILY
            draw_str = greek_italic
            slant = False   # lowercase Greek is natively math-italic (OML/lmm)
        elif char in _UPPERCASE_GREEK:
            family = _ROMAN_FAMILY
            draw_str = char
            slant = False   # uppercase Greek is upright roman (OT1/lmr)
        elif self._math_font_has(char):
            family = _MATH_ITALIC_FAMILY
            draw_str = char
            slant = False   # relations / operators / arrows / ... are upright
        else:
            return None
        if family == _MATH_ITALIC_FAMILY:
            # Letters and the explicitly mapped math symbols do not pass
            # through _math_font_has above. Register their true face before
            # `_really_supplies` caches whether Qt can paint it.
            try:
                get_optical_lm().ensure_math_face()
            except Exception:
                pass
        try:
            pixel_size = max(2, int(round(float(size_pt) * float(viewport_scale))))
        except (TypeError, ValueError):
            return None
        # Resolve the SAME size-matched optical cut QtFontMetrics.get_font uses
        # (via optical_lm.cut_for): the Latin Modern Roman master splits into
        # design-size cuts (lmroman7/10/12/...), and picking the wrong one gives
        # the wrong advance -- the 7pt cut's digits are ~14% wider than the 12pt
        # cut's, which would push the glyph past the reserved box.  cut_for
        # returns the design cut for the roman master and None otherwise (Latin
        # Modern Math is a single optical size), so letters keep their base
        # family and digits get their size-matched cut, matching the roman glyphs
        # the rest of the row is painted with.
        try:
            cut = get_optical_lm().cut_for(family, float(size_pt), bool(bold), False)
        except Exception:
            cut = None
        draw_family = cut or family
        # Verify the family we are about to PAINT FROM -- not the master it was
        # derived from -- is really the font Qt loads and really carries the code
        # point being drawn.  The old gate tested the master against
        # QFontDatabase.families() BEFORE the cut was chosen, so it asked about
        # the wrong name and asked the wrong question; see _really_supplies.
        if not self._really_supplies(draw_family, draw_str):
            return None
        key = (draw_family, pixel_size, bool(bold))
        f = self._font_cache.get(key)
        if f is None:
            f = QFont(draw_family)
            f.setPixelSize(int(pixel_size))
            f.setBold(bool(bold) and not weight_in_face)
            f.setItalic(bool(slant))
            self._font_cache[key] = f
        return f, draw_str


    def resolve_alphabet(self, char, size_pt, viewport_scale, family):
        """``(QFont, draw_str)`` for a letter or digit of the typewriter or
        sans math alphabet (``\\mathtt`` / ``\\mathsf``): the Latin Modern
        Mono or Sans cut at lmodern's design size (``optical_lm``), upright
        and medium -- the face the advance is measured in -- or None when the
        cut is unavailable or does not carry ``char``, and the caller falls
        back."""
        try:
            pixel_size = max(2, int(round(float(size_pt)
                                          * float(viewport_scale))))
            cut = get_optical_lm().alphabet_cut_for(family, float(size_pt))
        except Exception:
            return None
        if cut is None or not self._really_supplies(cut, char):
            return None
        key = (cut, pixel_size, False)
        f = self._font_cache.get(key)
        if f is None:
            f = QFont(cut)
            f.setPixelSize(int(pixel_size))
            f.setBold(False)
            f.setItalic(False)
            self._font_cache[key] = f
        return f, char


_MATH_FACES = None


def get_math_faces():
    """Process-wide singleton, mirroring ``tfm_widths.get_math_tfms``; the router
    injects the one instance onto every metrics object it hands the core."""
    global _MATH_FACES
    if _MATH_FACES is None:
        _MATH_FACES = MathFaceFonts()
    return _MATH_FACES
