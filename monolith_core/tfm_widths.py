"""Latin Modern TFM advance metrics for the canvas (F-series WIDTH gap).

optical_lm.py already makes the canvas measure the SAME size-matched Latin
Modern optical cut that ``lmodern`` selects, so the canvas and the exported PDF
agree on WHICH font is set.  A sub-font-unit residual still remains, however:
the canvas reads advances from Qt's QFontMetricsF off the Latin Modern *OTF*
(a 1000-unit design grid), while pdflatex reads them off the EC-encoded Latin
Modern *TFM* (a different, independently rounded width source).  The two were
quantised separately, so they disagree by a sub-font-unit amount per glyph --
the F2 census WIDTH row -- which accumulates past the 0.5 pt parity bar on a
full-column line.

This module closes that residual AT ITS SOURCE: it reads the advances from the
exact metric pdflatex uses -- the EC-LM ``.tfm`` -- BY PARSING THE TFM BINARY
DIRECTLY.  pdflatex positions every glyph from the TFM's own ``CHARWD`` /
interword-space (fontdimen 2) / ``KRN`` values, so reading those same bytes
makes the canvas word-anchors equal the PDF word positions by construction, on
every platform.  The binary is the single, fixed, documented TFM format (Knuth)
and is byte-identical across TeX distributions (TeX Live, MiKTeX, ...), so this
deliberately does NOT depend on the ``tftopl`` text re-serialisation, whose
output formatting and rounding vary between distributions.

The file is still LOCATED with ``kpsewhich`` (reliable for location on every
distribution); only the metric extraction moved from a subprocess text tool to
a direct read of the located bytes.

Which TFM a run of text is measured by -- its family, series, shape and
optical design size -- is NOT decided here: ``monolith_core.lm_text_faces``
reproduces the selection pdflatex makes from ``t1lmr.fd`` / ``t1lmss.fd`` /
``t1lmtt.fd`` (sizes compared in TeX points, as NFSS compares them), and the
canvas paints from the same face (``monolith_qt.optical_lm`` registers its
OpenType cut), so the canvas and the TFM can never disagree on which font is
in force.  This module is Qt-free and lives in monolith_core; the Qt layer is
one of its consumers, not its host.

Fail-safe, exactly like optical_lm: any failure -- no TeX tree, file not found,
an unreadable / malformed TFM, or a glyph the TFM does not carry at the EC slot
-- yields None and the caller falls back to the existing Qt measurement, so the
canvas is never worse off than today and non-Latin-Modern families are
completely untouched.

The binary reader (``read_tfm_bytes``) is pure and independently unit-tested;
the only environment dependency is the ``kpsewhich`` location step, isolated in
the cache's locator / reader hooks so the parser can be exercised without a TeX
install.
"""

import struct
from threading import RLock

# The optical design-size tables are the shared monolith_core.lm_design tables
# (the same ones monolith_qt.optical_lm registers cuts from), so the metric read
# here and the face drawn on the canvas select the same design size by
# construction.  The TeX-tree locator is the shared, timeout-bounded
# monolith_core.tex_locate; this module carries no private kpsewhich wrapper.
from monolith_core.lm_design import (
    canvas_size,
    nfss_size,
    typewriter_design_pt,
    sans_design_pt,
    LM_MONO_MASTER,
    LM_SANS_MASTER,
    TYPEWRITER_RANGES,
    SANS_RANGES,
)
from monolith_core.lm_text_faces import all_faces, glyph_face
from monolith_core.tex_locate import kpsewhich, kpsewhich_many
from monolith_core.fixed_spaces import EM_SHARE_SPACES
from monolith_core.math_spacing import tex_scale_dimen
from monolith_core.lig_kern import KERN_FLAG, LigKernFont, LigKernProgram


# --------------------------------------------------------------------------
# Binary TFM parsing (pure) -- the exact metric pdflatex positions glyphs from.
#
# TFM layout (each "word" is 4 bytes, big-endian; fix_word = int32 / 2**20,
# a design-size-relative ratio).  The 12 halfword file directory is:
#   lf lh bc ec nw nh nd ni nl nk ne np
# followed by header[lh], char_info[ec-bc+1], width[nw], height[nh], depth[nd],
# italic[ni], lig_kern[nl], kern[nk], exten[ne], param[np].
#   * designsize  = header word 1 (fix_word, in points).
#   * interword space = param 2 (fix_word, design-relative).
#   * char width  = width[ char_info(c).width_index ] (fix_word, design-relative).
#   * pair kern   = walking each char's lig/kern program for KRN ops.
# --------------------------------------------------------------------------



def _fix_word(data, offset):
    """Read a 4-byte big-endian TFM fix_word at ``offset`` as a float ratio."""
    return struct.unpack_from(">i", data, offset)[0] / float(1 << 20)


def _fix_word_raw(data, offset):
    """Read a 4-byte big-endian TFM fix_word at ``offset`` as its exact signed
    int32 (the raw fixed-point value, radix point after 12 bits: value =
    int / 2**20).  Kept as an integer -- rather than collapsed to a float ratio --
    so a design-relative length can be scaled to a set size by TeX's own integer
    routine (``store_scaled``) and land on the exact scaled point (sp) pdflatex
    seats it from, instead of the nearest float."""
    return struct.unpack_from(">i", data, offset)[0]


def _z_sp(size_pt):
    """The set size ``size_pt`` (points) as an integer scaled point (sp;
    1 sp = 1/65536 pt) -- the unit TeX loads a font ``at`` and scales its
    fix_words against."""
    return int(round(float(size_pt) * 65536.0))


def store_scaled(fix_word, z_sp):
    """Scale a TFM ``fix_word`` (signed int32, design-relative) to an absolute
    length in scaled points, at set size ``z_sp`` (sp), EXACTLY as TeX does when
    it loads a font ``at`` that size.

    This is TeX's ``store_scaled`` recipe (tex.web ``@<Read box dimensions@>``,
    the same arithmetic the font loader applies to every width / height / depth /
    italic / kern / fontdimen): the set size ``z`` is range-reduced into
    ``(alpha, beta)`` and the fix_word's four bytes are folded in with two
    intermediate ``//256`` truncations and a final ``//beta``, the negative case
    (high byte 255) closed by subtracting ``alpha``.  Working in integers on the
    original bytes -- not ``(int / 2**20) * size`` in float -- is what makes the
    result bit-identical to pdflatex down to the last sp; the float product can
    round to the neighbouring sp.  Returns an integer number of sp."""
    u = fix_word & 0xFFFFFFFF
    a = (u >> 24) & 0xFF
    b = (u >> 16) & 0xFF
    c = (u >> 8) & 0xFF
    d = u & 0xFF
    z = int(z_sp)
    alpha = 16
    while z >= 0x800000:                     # 2**23: range-reduce large set sizes
        z //= 2
        alpha += alpha
    beta = 256 // alpha
    alpha = alpha * z
    sw = (((((d * z) // 256) + (c * z)) // 256) + (b * z)) // beta
    if a == 255:                             # negative fix_word (two's-complement)
        sw -= alpha
    return sw


def read_tfm_bytes(data):
    """Parse a TFM byte string into a TfmMetrics.  Pure: no I/O.

    Reads the design size, the interword space (fontdimen 2), every character's
    width, and the lig/kern program: the whole program as TeX loads it
    (``lig_kern.LigKernProgram``: every instruction, each character's start,
    the kern array, the boundary character), from which the main loop and
    the hyphenation's reconstitution run (``monolith_core.lig_kern``); and,
    read off it, each pair the program kerns or ligates -- the step TeX takes
    for a character followed by another is the FIRST of its program that
    names that character (sec.1039).  Characters are keyed by their EC slot
    as a Unicode code point (which is the actual character for the ASCII
    range and the common Latin-1 accented range); a glyph whose code point
    differs from its EC slot is simply absent and the caller falls back to Qt
    for it."""
    if len(data) < 24:
        raise ValueError("TFM too short for directory")
    lf, lh, bc, ec, nw, nh, nd, ni, nl, nk, ne, np_ = struct.unpack_from(
        ">12H", data, 0)
    # L-23 (2026-09-07 audit): bc > ec (empty/malformed char range -- e.g.
    # bc=1, ec=0) was previously accepted: char_info's own size,
    # (ec - bc + 1) * 4, comes out to 0 bytes, so the parser "succeeds"
    # with an empty widths/heights/depths table and a designsize computed
    # from whatever garbage bytes happen to sit at the header offset --
    # confirmed directly: a hand-built bc=1/ec=0 TFM parses to a non-None
    # TfmMetrics carrying a fabricated designsize of 0.0, which would
    # then sit in LmTfmCache as if it were a genuine design's data. Every
    # other malformed-directory shape in this function already raises
    # (see the length check above and the one below); this closes the
    # one gap that let a corrupt/wrong file slip through as a nominally
    # "successful" parse instead.
    if bc > ec:
        raise ValueError(
            "TFM directory has bc > ec (bc=%d, ec=%d): empty or "
            "malformed character range" % (bc, ec))

    pos = 24
    header = pos;            pos += lh * 4
    char_info = pos;         pos += (ec - bc + 1) * 4
    width = pos;             pos += nw * 4
    # The width reader now also reads the HEIGHT and DEPTH sections (consumed by
    # the per-glyph box below); italic / exten remain located but unused, so a
    # future reader can seek them without recomputing the walk.
    height = pos;            pos += nh * 4
    depth = pos;             pos += nd * 4
    # The reader now also consumes the ITALIC-correction section (per-glyph
    # CHARIC, the horizontal correction TeX applies after a slanted glyph -- e.g.
    # before a superscript) and the full PARAM / fontdimen table (the math-font
    # sigma / xi parameters TeX's mlist->hlist rules read); exten remains located
    # but unused, so a future reader can seek it without recomputing the walk.
    italic = pos;            pos += ni * 4
    lig_kern = pos;          pos += nl * 4
    kern = pos;              pos += nk * 4
    pos += ne * 4                             # exten table: located, unused
    param = pos              # np_ words follow

    if param + np_ * 4 > len(data):
        raise ValueError("TFM directory exceeds file length")

    designsize = _fix_word(data, header + 4) if lh >= 2 else None
    space = _fix_word_raw(data, param + 1 * 4) if np_ >= 2 else None
    # Every fontdimen, design-relative, indexed as TeX numbers them: parameter N
    # (1-based) is stored at word N-1, so params[N-1] is fontdimen N.  This is the
    # same mapping the `space` read above uses (fontdimen 2 == param + 1 word),
    # generalised so the caller can reach the math parameters (lmsy NUM1..AXIS,
    # lmex DEFAULTRULETHICKNESS..) by their TeX numbers.  Stored as raw int32
    # fix_words so param_pt can scale them to a set size by TeX's own routine.
    params = [_fix_word_raw(data, param + i * 4) for i in range(np_)]

    # Character widths, heights and depths.  The char_info word packs the
    # width_index (b0) and, in b1, the height_index (high nibble) and
    # depth_index (low nibble); each indexes its own fix_word table.  Index 0 of
    # the height/depth tables is 0.0 by the TFM convention, so a glyph with no
    # height or depth reads as zero.  The three dicts are filled for the same
    # glyphs widths are (b0 != 0 == char present), so they share one key set.
    # The char_info byte b2 packs the italic_index (high 6 bits) and the
    # lig/kern tag (low 2 bits): italic_index = b2 >> 2.  Index 0 of the italic
    # table is 0.0 by the TFM convention, so a glyph with no correction reads as
    # zero.  italics is filled for the same glyphs widths are, so it shares the
    # one key set.
    info = []
    widths = {}
    heights = {}
    depths = {}
    italics = {}
    for i in range(ec - bc + 1):
        o = char_info + i * 4
        b0, b1, b2, b3 = data[o], data[o + 1], data[o + 2], data[o + 3]
        info.append((b0, b1, b2, b3))
        if b0 != 0:                       # width_index 0 == char not present
            ch = chr(bc + i)
            widths[ch] = _fix_word_raw(data, width + b0 * 4)
            heights[ch] = _fix_word_raw(data, height + (b1 >> 4) * 4)
            depths[ch] = _fix_word_raw(data, depth + (b1 & 0x0F) * 4)
            italics[ch] = _fix_word_raw(data, italic + (b2 >> 2) * 4)

    # The lig/kern program, whole (tex.web sec.545, sec.573): every
    # instruction, the start of each character's program, the kern array.
    instructions = [tuple(data[lig_kern + k * 4:lig_kern + k * 4 + 4])
                    for k in range(nl)]
    kern_words = [_fix_word_raw(data, kern + k * 4) for k in range(nk)]
    char_tags = {}
    char_widths = {}
    for i, (b0, b1, b2, b3) in enumerate(info):
        if b0 == 0:
            continue
        char_tags[bc + i] = (b2 & 0x3, b3)
        char_widths[bc + i] = _fix_word_raw(data, width + b0 * 4)
    program = LigKernProgram.from_tfm(instructions, char_tags, kern_words,
                                      char_widths)
    # Each pair the program kerns or ligates: the step the main loop takes
    # for the character and the one after it (LigKernProgram.first_steps,
    # sec.1039) -- a KRN (op_byte at least |kern_flag|) its kern, a LIG its
    # fusion.
    kerns = {}
    ligatures = set()
    for code in program.starts:
        c = chr(code)
        for nxt, op, rem in program.first_steps(code):
            if op >= KERN_FLAG:
                kerns[(c, chr(nxt))] = kern_words[256 * (op - KERN_FLAG)
                                                  + rem]
            else:
                ligatures.add((c, chr(nxt)))

    return TfmMetrics(designsize, space, widths, heights, depths, kerns,
                      frozenset(ligatures), italics=italics, params=params,
                      program=program)


class TfmMetrics:
    """Parsed EC-LM TFM for one design size.

    CHARWD, the interword SPACE (fontdimen 2), the KRN values and the fontdimens
    are stored as raw int32 fix_words exactly as the TFM carries them (design-
    relative).  An advance / length at a requested point size is that fix_word run
    through TeX's own integer scaling routine (``store_scaled``) at the set size,
    which is precisely how TeX realises a TFM value when the cut is set at
    ``size`` -- and lands on the exact scaled point pdflatex seats it from, rather
    than the nearest float.

    ``em_shares`` maps a fixed-width space to the share of an em it is wide
    (``fixed_spaces.EM_SHARE_SPACES``: the share as LaTeX writes it): it has
    no glyph, and its advance is that share of the cut's quad (fontdimen 6)
    -- TeX's em -- realised as TeX realises ``<share>em``.

    ``sequences`` maps a character LaTeX sets as a sequence of this cut's
    glyphs and kerns, not as one glyph (``\\textellipsis``), to that
    sequence: each item a character of the cut, or a fontdimen number (a
    ``\\kern\\fontdimen<n>\\font``).  Its advance is the sum of the items,
    each realised at the size as TeX realises it; its height and depth the
    largest of its glyphs'; it kerns with nothing (a kern ends TeX's kerning,
    and the command that sets it begins it anew), and has no italic
    correction (\\/ after a kern adds none)."""

    __slots__ = ("designsize", "space", "_wd", "_ht", "_dp", "_krn",
                 "ligatures", "_ic", "_params", "_em", "_seq", "program",
                 "_lk_codes", "_lk_texts", "_lk_fonts")

    def __init__(self, designsize, space, widths, heights, depths, kerns,
                 ligatures=frozenset(), italics=None, params=None,
                 em_shares=None, sequences=None, program=None,
                 lig_kern_codes=None, lig_kern_texts=None):
        self.designsize = designsize
        self.space = space
        self._wd = widths           # char -> CHARWD (design-relative int32 fix_word)
        self._ht = heights          # char -> CHARHT (design-relative int32 fix_word)
        self._dp = depths           # char -> CHARDP (design-relative int32 fix_word)
        self._krn = kerns           # (char1, char2) -> KRN (design-relative int32 fix_word)
        self.ligatures = ligatures  # frozenset of (char1, char2) pairs the font fuses
        self._ic = italics or {}    # char -> CHARIC (design-relative int32 fix_word)
        self._params = params or []  # fontdimens as int32 fix_words, params[N-1] == fontdimen N
        self._em = em_shares or {}  # fixed-width space -> its share of the em, as LaTeX writes it
        self._seq = sequences or {}  # char -> its glyphs and fontdimen kerns, as LaTeX sets it
        # The font's lig/kern program (lig_kern.LigKernProgram, by code) and,
        # for a metrics keyed by character, which characters the program's
        # font sets at which code and how a code reads as text; None for a
        # metrics with no program.
        self.program = program
        self._lk_codes = lig_kern_codes
        self._lk_texts = lig_kern_texts
        self._lk_fonts = {}

    def width_pt(self, char, size_pt):
        """Advance of ``char`` at ``size_pt`` in document points, or None if the
        TFM does not carry the character (caller falls back to Qt). A
        fixed-width space of :attr:`_em` advances by its share of the em: the
        quad at ``size_pt`` times the share, by TeX's scaled multiply
        (``math_spacing.tex_scale_dimen``) -- the width TeX gives
        ``\\hskip<share>em`` in this cut; None when the cut has no quad."""
        w = self._wd.get(char)
        if w is not None:
            return store_scaled(w, _z_sp(size_pt)) / 65536.0
        sequence = self._seq.get(char)
        if sequence is not None:
            z = _z_sp(size_pt)
            total = 0
            for item in sequence:
                if isinstance(item, int):
                    total += store_scaled(self._params[item - 1], z)
                else:
                    total += store_scaled(self._wd[item], z)
            return total / 65536.0
        share = self._em.get(char)
        if share is None:
            return None
        quad = self.param_sp(6, size_pt)
        if quad is None:
            return None
        places = len(share.partition(".")[2])
        return tex_scale_dimen(quad, float(share), places) / 65536.0

    def height_pt(self, char, size_pt):
        """Height ABOVE the baseline (CHARHT) of ``char`` at ``size_pt`` in
        document points, or None if the TFM does not carry the character.  This
        is the exact quantity TeX uses to set a glyph's box height, so a canvas
        text box built from it matches the exported PDF node box."""
        h = self._ht.get(char)
        if h is None:
            sequence = self._seq.get(char)
            if sequence is None:
                return None
            h = max(self._ht[item] for item in sequence
                    if not isinstance(item, int))
        return store_scaled(h, _z_sp(size_pt)) / 65536.0

    def depth_pt(self, char, size_pt):
        """Depth BELOW the baseline (CHARDP) of ``char`` at ``size_pt`` in
        document points, or None if the TFM does not carry the character.  The
        exact quantity TeX uses to set a glyph's box depth, so a canvas text box
        built from it matches the exported PDF node box."""
        d = self._dp.get(char)
        if d is None:
            sequence = self._seq.get(char)
            if sequence is None:
                return None
            d = max(self._dp[item] for item in sequence
                    if not isinstance(item, int))
        return store_scaled(d, _z_sp(size_pt)) / 65536.0

    def space_pt(self, size_pt):
        """Interword space (fontdimen 2) at ``size_pt`` in points, or None."""
        if self.space is None:
            return None
        return store_scaled(self.space, _z_sp(size_pt)) / 65536.0

    def sequence_pt(self, char, size_pt):
        """The glyphs LaTeX sets ``char`` with when it is a sequence of this
        cut's glyphs and kerns (``sequences``), each ``(glyph, x_pt)`` -- the
        glyph and its offset from the sequence's start at ``size_pt``, each
        item realised as TeX realises it -- or None for a character set as
        one glyph (or not carried)."""
        sequence = self._seq.get(char)
        if sequence is None:
            return None
        z = _z_sp(size_pt)
        placed = []
        at = 0
        for item in sequence:
            if isinstance(item, int):
                at += store_scaled(self._params[item - 1], z)
            else:
                placed.append((item, at / 65536.0))
                at += store_scaled(self._wd[item], z)
        return tuple(placed)

    def lig_kern_font(self, size_pt):
        """This font at ``size_pt`` as TeX's main loop reads it
        (``lig_kern.LigKernFont``): its lig/kern program, the characters it
        sets at their codes, how its codes read as text, its hyphen
        character -- or None for a metrics with no program or none mapped
        to characters."""
        if self.program is None or self._lk_codes is None:
            return None
        z = _z_sp(size_pt)
        font = self._lk_fonts.get(z)
        if font is None:
            hyphen = self._lk_codes.get("-")
            font = LigKernFont(self.program, z, self._lk_codes,
                               self._lk_texts or {}, store_scaled,
                               hyphen_char=hyphen)
            self._lk_fonts[z] = font
        return font

    def kern_pt(self, char1, char2, size_pt):
        """Pair kern (char1 then char2) at ``size_pt`` in points.  Authoritative
        when the TFM is loaded: a pair the table does not list kerns by 0, which
        is exactly what TeX does for an unlisted pair."""
        raw = self._krn.get((char1, char2))
        if raw is None:
            return 0.0
        return store_scaled(raw, _z_sp(size_pt)) / 65536.0

    def italic_pt(self, char, size_pt):
        """Italic correction (CHARIC) of ``char`` at ``size_pt`` in document
        points, or None if the TFM does not carry the character.  This is the
        horizontal correction TeX adds after a slanted glyph -- e.g. between a
        math-italic letter and a following superscript -- so a script seated with
        it lands where the exported (native-TeX) math places it.  A present glyph
        with no correction reads as 0.0, exactly as its zero-index italic slot."""
        ic = self._ic.get(char)
        if ic is None:
            return 0.0 if char in self._seq else None
        return store_scaled(ic, _z_sp(size_pt)) / 65536.0

    def param_raw(self, index):
        """Fontdimen ``index`` (1-based, TeX's own numbering) as its raw
        design-relative value (float ratio), or None when the font carries fewer
        than ``index`` parameters.  Design-relative means: a length parameter
        realised at set size ``s`` is that parameter scaled to ``s`` (see
        ``param_pt``); the slant parameter (index 1) is a dimensionless ratio and
        is used as-is."""
        if index < 1 or index > len(self._params):
            return None
        return self._params[index - 1] / float(1 << 20)

    def param_pt(self, index, size_pt):
        """Fontdimen ``index`` (1-based) realised at ``size_pt`` in document
        points, or None when the font lacks it.  Every length parameter is a
        design-relative fix_word scaled to the set size by TeX's own integer
        routine (``store_scaled``), exactly as TeX realises a fontdimen when the
        font is set at ``size_pt`` -- so the result lands on the exact sp pdflatex
        seats it from.  EXCEPT fontdimen 1 (slant), which is a dimensionless ratio
        and is returned as-is (TeX likewise never scales the slant by the set
        size).  This is the accessor the math layout reads for the symbol-font
        sigma parameters (NUM1..DENOM2, AXISHEIGHT from lmsy) and the extension-
        font xi parameters (DEFAULTRULETHICKNESS.. from lmex)."""
        if index < 1 or index > len(self._params):
            return None
        if index == 1:                    # slant: dimensionless ratio, not a length
            return self._params[0] / float(1 << 20)
        return store_scaled(self._params[index - 1], _z_sp(size_pt)) / 65536.0

    def param_sp(self, index, size_pt):
        """Fontdimen ``index`` (1-based, TeX's numbering) realised at ``size_pt``
        as an integer number of SCALED POINTS (sp) -- the value BEFORE the
        ``/65536`` that ``param_pt`` applies, so a caller doing TeX's own integer
        arithmetic (the interword-glue space-factor multiply, ``xn_over_d``) keeps
        full sp precision instead of round-tripping through a float pt.  ``None``
        when the font carries fewer than ``index`` parameters, or for fontdimen 1
        (slant), which is a dimensionless ratio with no scaled-point form."""
        if index < 1 or index > len(self._params) or index == 1:
            return None
        return store_scaled(self._params[index - 1], _z_sp(size_pt))

    def space_sp(self, size_pt):
        """Interword space (fontdimen 2) at ``size_pt`` in sp, or None.  The sp
        companion of ``space_pt``; ``space_pt`` remains for existing callers."""
        return self.param_sp(2, size_pt)

    def space_stretch_sp(self, size_pt):
        """Interword-space STRETCH (fontdimen 3) at ``size_pt`` in sp, or None.
        The stretchability TeX gives each interword glue -- the amount a line's
        spaces may grow when the paragraph is justified."""
        return self.param_sp(3, size_pt)

    def space_shrink_sp(self, size_pt):
        """Interword-space SHRINK (fontdimen 4) at ``size_pt`` in sp, or None.
        The amount a line's interword spaces may shrink when the paragraph is
        justified and the natural line is a touch too wide."""
        return self.param_sp(4, size_pt)

    def extra_space_sp(self, size_pt):
        """EXTRA space (fontdimen 7) at ``size_pt`` in sp, or None when the font
        omits it.  TeX adds this to the interword natural width after
        sentence-ending punctuation (space factor >= 2000); an absent parameter
        means no sentence extra, which the caller represents by passing 0."""
        return self.param_sp(7, size_pt)


# --------------------------------------------------------------------------
# The glyph pdflatex sets each text character with
#
# A TFM numbers its glyphs by slot, in its font encoding; the canvas measures
# characters. The export hands pdflatex every character it can set as text --
# printable ASCII (a special through its escape), the measured
# latex_escape._PDFLATEX_TEXT_RANGES and the text entries of SYMBOL_LATEX --
# under its preamble (inputenc utf8, fontenc T1, lmodern, textcomp), and
# pdflatex sets each with ONE glyph: of the EC (T1) cut, or of its TS1
# companion. These tables give that glyph's slot for every such character.
# They were read off the engine, not written from memory: each character, as
# latex_escape.escape_latex writes it, was set in an \hbox under that preamble
# (pdflatex, LaTeX 2023-11-01, lmodern 2.005) upright and bold, and \showbox
# reported the box's one glyph -- its font's encoding and its slot; upright and
# bold agree on every slot. A character pdflatex sets otherwise -- a math
# symbol (\ensuremath), an accent built over a letter (\accent), or several
# glyphs -- is in neither table, and the canvas measures it as before.
#
# The T1 slots: the characters whose slot is their own code point (printable
# ASCII and most Latin-1 letters), then those set at another slot.
_T1_SAME_SLOT = ((0x0021, 0x007E), (0x00C0, 0x00D6), (0x00D8, 0x00DE),
                 (0x00E0, 0x00F6), (0x00F8, 0x00FE))
_T1_OTHER_SLOT = {
    0x00A1: 0xBD, 0x00A3: 0xBF, 0x00A7: 0x9F, 0x00AB: 0x13, 0x00BB: 0x14,
    0x00BF: 0xBE, 0x00DF: 0xFF, 0x00FF: 0xB8, 0x0102: 0x80, 0x0103: 0xA0,
    0x0104: 0x81, 0x0105: 0xA1, 0x0106: 0x82, 0x0107: 0xA2, 0x010C: 0x83,
    0x010D: 0xA3, 0x010E: 0x84, 0x010F: 0xA4, 0x0110: 0xD0, 0x0111: 0x9E,
    0x0118: 0x86, 0x0119: 0xA6, 0x011A: 0x85, 0x011B: 0xA5, 0x011E: 0x87,
    0x011F: 0xA7, 0x0130: 0x9D, 0x0131: 0x19, 0x0132: 0x9C, 0x0133: 0xBC,
    0x0139: 0x88, 0x013A: 0xA8, 0x013D: 0x89, 0x013E: 0xA9, 0x0141: 0x8A,
    0x0142: 0xAA, 0x0143: 0x8B, 0x0144: 0xAB, 0x0147: 0x8C, 0x0148: 0xAC,
    0x014A: 0x8D, 0x014B: 0xAD, 0x0150: 0x8E, 0x0151: 0xAE, 0x0152: 0xD7,
    0x0153: 0xF7, 0x0154: 0x8F, 0x0155: 0xAF, 0x0158: 0x90, 0x0159: 0xB0,
    0x015A: 0x91, 0x015B: 0xB1, 0x015E: 0x93, 0x015F: 0xB3, 0x0160: 0x92,
    0x0161: 0xB2, 0x0162: 0x95, 0x0163: 0xB5, 0x0164: 0x94, 0x0165: 0xB4,
    0x016E: 0x97, 0x016F: 0xB7, 0x0170: 0x96, 0x0171: 0xB6, 0x0178: 0x98,
    0x0179: 0x99, 0x017A: 0xB9, 0x017B: 0x9B, 0x017C: 0xBB, 0x017D: 0x9A,
    0x017E: 0xBA, 0x0237: 0x1A, 0x02C6: 0x02, 0x02DC: 0x03, 0x2010: 0x2D, 0x2012: 0x15, 0x2013: 0x15,
    0x2014: 0x16, 0x2015: 0x16, 0x2018: 0x60, 0x2019: 0x27, 0x201A: 0x0D,
    0x201C: 0x10, 0x201D: 0x11, 0x201E: 0x12, 0x2039: 0x0E, 0x203A: 0x0F,
}
T1_TEXT_SLOTS = {chr(code): code for low, high in _T1_SAME_SLOT
                 for code in range(low, high + 1)}
T1_TEXT_SLOTS.update((chr(code), slot)
                     for code, slot in _T1_OTHER_SLOT.items())
# What each T1 slot reads as (the slot a ligature makes, as Unicode
# writes it): every slot of T1_TEXT_SLOTS its character -- the en and em
# dash slots the dashes, not the figure dash and the horizontal bar set
# there too -- and the f-ligatures (slots 0x1B-0x1F: ff, fi, fl, ffi,
# ffl) Unicode's presentation forms of them, U+FB00-U+FB04.
T1_SLOT_TEXTS = {}
for _char, _slot in T1_TEXT_SLOTS.items():
    T1_SLOT_TEXTS.setdefault(_slot, _char)
T1_SLOT_TEXTS[0x15] = "\u2013"
T1_SLOT_TEXTS[0x16] = "\u2014"
T1_SLOT_TEXTS.update({0x1B: "\ufb00", 0x1C: "\ufb01", 0x1D: "\ufb02",
                      0x1E: "\ufb03", 0x1F: "\ufb04"})
del _char, _slot
# The TS1 (textcomp) slots.
TS1_TEXT_SLOTS = {chr(code): slot for code, slot in {
    0x00A2: 0xA2, 0x00A4: 0xA4, 0x00A5: 0xA5, 0x00A6: 0xA6, 0x00A8: 0xA8,
    0x00A9: 0xA9, 0x00AA: 0xAA, 0x00AE: 0xAE, 0x00AF: 0xAF, 0x00B0: 0xB0,
    0x00B2: 0xB2, 0x00B3: 0xB3, 0x00B4: 0xB4, 0x00B5: 0xB5, 0x00B6: 0xB6,
    0x00B7: 0xB7, 0x00B9: 0xB9, 0x00BA: 0xBA, 0x00BC: 0xBC, 0x00BD: 0xBD,
    0x00BE: 0xBE,
    0x0192: 0x8C, 0x2016: 0x86, 0x2020: 0x84, 0x2021: 0x85, 0x2022: 0x88,
    0x2030: 0x87, 0x2031: 0x98, 0x203B: 0xB8, 0x203D: 0x94, 0x2044: 0x2F,
    0x204E: 0x2A, 0x2052: 0x9C, 0x20AC: 0xBF, 0x2122: 0x97,
}.items()}


# The no-break space (LaTeX's ``~``).
NO_BREAK_SPACE = "\u00a0"
# The horizontal ellipsis (LaTeX's ``\\ldots`` / ``\\dots`` in text:
# \\textellipsis).
ELLIPSIS = "\u2026"


def lm_text_metrics(t1, ts1=None):
    """The metrics of the text characters pdflatex sets with the EC cut ``t1``
    (a :class:`TfmMetrics` keyed by slot) and its TS1 companion ``ts1`` (the
    same, or None when it could not be read), as one :class:`TfmMetrics` keyed
    by CHARACTER: each character of :data:`T1_TEXT_SLOTS` /
    :data:`TS1_TEXT_SLOTS` the cut carries, with its glyph's width, height,
    depth and italic correction (and each ligature's correction, by its
    text); the cut's kerns and ligatures between the
    characters set from it (TeX kerns and ligates only within one font, so a
    TS1 character kerns with nothing); ``t1``'s design size, interword
    space and fontdimens; and the fixed-width spaces that are a share of the
    em (``fixed_spaces.EM_SHARE_SPACES``), each that share of ``t1``'s quad,
    as TeX sets ``<share>em`` in it; the no-break space, the cut's interword
    space. A character in none of these is absent -- its caller measures it
    as before."""
    widths, heights, depths, italics = {}, {}, {}, {}
    chars_at = {}           # T1 slot character -> the characters set with it
    for metrics, table in ((t1, T1_TEXT_SLOTS), (ts1, TS1_TEXT_SLOTS)):
        if metrics is None:
            continue
        for char, slot in table.items():
            glyph = chr(slot)
            width = metrics._wd.get(glyph)
            if width is None:
                continue
            widths[char] = width
            heights[char] = metrics._ht[glyph]
            depths[char] = metrics._dp[glyph]
            italics[char] = metrics._ic.get(glyph, 0)
            if metrics is t1:
                chars_at.setdefault(glyph, []).append(char)
    # The italic correction of each ligature the cut's program forms, by the
    # text its slot reads as (T1_SLOT_TEXTS: U+FB00-U+FB04): what \\/ after
    # the ligature sets, when a run TeX's main loop translates ends in one
    # (lig_kern).  Only its correction: no character of the text is set
    # with the ligature's slot.
    for slot, text in T1_SLOT_TEXTS.items():
        glyph = chr(slot)
        if text not in widths and glyph in t1._wd:
            italics[text] = t1._ic.get(glyph, 0)
    # The no-break space has no glyph: pdflatex sets it as \\nobreakspace --
    # a penalty and the font's interword glue (``\\ ``, the normal space,
    # whatever the space factor) -- so its natural width is the cut's
    # interword space (fontdimen 2).
    if t1.space is not None:
        widths[NO_BREAK_SPACE] = t1.space
        heights[NO_BREAK_SPACE] = depths[NO_BREAK_SPACE] = 0
        italics[NO_BREAK_SPACE] = 0
    kerns = {}
    for (first, second), kern in t1._krn.items():
        for a in chars_at.get(first, ()):
            for b in chars_at.get(second, ()):
                kerns[(a, b)] = kern
    ligatures = frozenset((a, b) for first, second in t1.ligatures
                          for a in chars_at.get(first, ())
                          for b in chars_at.get(second, ()))
    # The ellipsis: LaTeX's \textellipsis (latex.ltx), three periods each
    # followed by \kern\fontdimen3\font -- measured with pdflatex: 13.33324pt
    # in ec-lmr10, the three kerns 1.66666pt each.
    sequences = {}
    if "." in widths and len(t1._params) >= 3:
        sequences[ELLIPSIS] = (".", 3, ".", 3, ".", 3)
    # TeX's lig/kern program of the EC cut, and which characters it sets at
    # which slot (only the T1 characters: a TS1 character is another font,
    # which TeX's main loop never joins to it).
    codes = {char: ord(glyph) for glyph, chars in chars_at.items()
             for char in chars}
    return TfmMetrics(t1.designsize, t1.space, widths, heights, depths, kerns,
                      ligatures, italics=italics, params=list(t1._params),
                      em_shares=EM_SHARE_SPACES, sequences=sequences,
                      program=t1.program, lig_kern_codes=codes,
                      lig_kern_texts=T1_SLOT_TEXTS)


# --------------------------------------------------------------------------
# TFM location + caching (the only environment-dependent part)
# --------------------------------------------------------------------------

def _tfm_file(name):
    """The file name of the TFM ``name`` (an ``lm_text_faces`` face's
    ``tfm`` or ``ts1``)."""
    return name + ".tfm"


def _read_bytes(path):
    """Read the located TFM file's raw bytes; None on any failure."""
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except Exception:
        return None


class LmTfmCache:
    """Maps a Latin Modern text face (``lm_text_faces.TextFace``) -> the text
    TfmMetrics of its EC cut and TS1 companion (:func:`lm_text_metrics`:
    keyed by the characters pdflatex sets with them), loading each lazily via
    the locator + byte reader.  A failed load of the EC cut caches None, so a
    missing TeX tree is probed only once per face; a missing TS1 companion
    leaves its characters out.  Locator / reader are injectable so the binary
    parser is testable without a TeX install."""

    def __init__(self, locator=None, reader=None, locator_many=None):
        self._locate = locator or kpsewhich
        if locator_many is not None:
            self._locate_many = locator_many
        elif locator is not None:
            self._locate_many = self._locate_each
        else:
            self._locate_many = kpsewhich_many
        self._read = reader or _read_bytes
        self._cache = {}            # face TFM name -> TfmMetrics or None
        # File name -> located path or None.  Presence is the completion
        # marker, including an authoritative miss; this lets a first canvas
        # locate only its two faces without making every later face look
        # permanently absent.  One lock covers path publication and parsing,
        # so a background all-face warm and first feature use cannot race into
        # duplicate lookup/parse work or observe a half-published batch.
        self._paths = {}
        self._lock = RLock()

    def _locate_each(self, filenames):
        """Adapt an injected single-file locator to the batch contract."""
        found = {}
        for filename in filenames:
            path = self._locate(filename)
            if path:
                found[filename] = path
        return found

    def _parse(self, path):
        """Read + parse a located TFM into TfmMetrics; None on any failure
        (missing path, unreadable file, malformed binary) -> Qt fallback."""
        if not path:
            return None
        data = self._read(path)
        if not data:
            return None
        try:
            return read_tfm_bytes(data)
        except Exception:
            return None

    def warm(self):
        """Locate every face's TFM files, merging with targeted warmups.

        A fresh provider still resolves the complete set in one locator call.
        If :meth:`warm_faces` or a first-use lookup already completed a subset,
        only the remaining names are requested and existing positive *or
        missing* answers remain authoritative.
        """
        names = []
        for face in all_faces():
            names.append(_tfm_file(face.tfm))
            names.append(_tfm_file(face.ts1))
        self._ensure_paths(names)

    def warm_faces(self, faces):
        """Locate and parse only ``faces`` and their TS1 companions.

        ``faces`` contains :class:`lm_text_faces.TextFace` values selected by
        the same public face resolver layout uses.  No filename policy is
        duplicated at the composition root.  The method is idempotent and may
        safely overlap callers of :meth:`warm` or :meth:`for_face`.
        """
        selected = []
        seen = set()
        for face in faces or ():
            if face is None or face.tfm in seen:
                continue
            seen.add(face.tfm)
            selected.append(face)
        names = []
        for face in selected:
            names.extend((_tfm_file(face.tfm), _tfm_file(face.ts1)))
        self._ensure_paths(names)
        for face in selected:
            self.for_face(face)

    def _warm(self):
        """Backward-compatible private alias for the complete warm."""
        self.warm()

    def _ensure_paths(self, filenames):
        """Publish paths (including misses) for exactly ``filenames`` once."""
        wanted = tuple(dict.fromkeys(
            name for name in (filenames or ()) if isinstance(name, str) and name))
        if not wanted:
            return
        with self._lock:
            missing = [name for name in wanted if name not in self._paths]
            if not missing:
                return
            try:
                found = dict(self._locate_many(missing) or {})
            except Exception:
                found = {}
            # Publish the whole claimed batch only after the locator returns.
            # A missing key is a completed miss for this provider, just as the
            # old one-shot map treated an absent result.
            for name in missing:
                self._paths[name] = found.get(name)

    def for_face(self, face):
        """The TfmMetrics of the face ``face`` (an ``lm_text_faces.TextFace``)
        -- its EC cut and TS1 companion -- or None when it cannot be read (or
        ``face`` is None): the caller falls back to Qt."""
        if face is None:
            return None
        with self._lock:
            if face.tfm in self._cache:
                return self._cache[face.tfm]
            ec_name = _tfm_file(face.tfm)
            ts1_name = _tfm_file(face.ts1)
            self._ensure_paths((ec_name, ts1_name))
            tfm = self._text_metrics(
                self._paths.get(ec_name), self._paths.get(ts1_name))
            self._cache[face.tfm] = tfm
            return tfm

    def for_size(self, base_family, size_pt, bold, italic, shape=None):
        """The TfmMetrics of the face pdflatex sets text of family
        ``base_family`` (the canvas's resolved family: Latin Modern Roman,
        Sans or Mono -- ``lm_text_faces.family_code``), ``bold`` and glyph
        shape ``shape`` in at ``size_pt``, else None (fall back to Qt): any
        other family, and ``italic`` -- the math italic the math layout asks
        the text metrics for, which no text face measures."""
        if italic:
            return None
        return self.for_face(glyph_face(base_family, bool(bold), shape,
                                        size_pt))

    def _text_metrics(self, ec_path, ts1_path):
        """The text metrics (:func:`lm_text_metrics`) of the EC cut located at
        ``ec_path`` and its TS1 companion at ``ts1_path``; None when the EC cut
        cannot be read (-> Qt fallback), its TS1 characters left out when the
        companion cannot."""
        t1 = self._parse(ec_path)
        if t1 is None:
            return None
        return lm_text_metrics(t1, self._parse(ts1_path))

    def ligatures_for(self, face):
        """Ligature pairs the face ``face`` (an ``lm_text_faces.TextFace``)
        forms, for the EXPORT to break: the canvas never ligates, so exactly
        these pairs are broken in the emitted text.  Returns an empty
        frozenset for no face or on any failure -> the export simply emits the
        text unbroken (fail-safe)."""
        tfm = self.for_face(face)
        return tfm.ligatures if tfm is not None else frozenset()


class FaceTfm:
    """The text TFM provider of one glyph shape: ``for_size(base_family,
    size_pt, bold, italic)`` -- the call ``QtFontMetrics`` makes -- answered
    for the face of ``shape`` (``lm_text_faces.SHAPE_CODES``) from the shared
    cache, so a metrics object bound to it measures italic, slanted or
    small-capital text by its own TFM."""

    __slots__ = ("_cache", "_shape")

    def __init__(self, cache, shape):
        self._cache = cache
        self._shape = shape

    def for_size(self, base_family, size_pt, bold, italic):
        return self._cache.for_size(base_family, size_pt, bold, italic,
                                    shape=self._shape)


_SHARED = None
_SHARED_LOCK = RLock()


def get_tfm_lm():
    """Process-wide shared EC-LM TFM cache (one set of kpsewhich probes)."""
    global _SHARED
    if _SHARED is None:
        with _SHARED_LOCK:
            if _SHARED is None:
                _SHARED = LmTfmCache()
    return _SHARED


# --------------------------------------------------------------------------
# Math SCRIPT TFM cache (OverUnderBrace / \limits label boxes)
#
# An \overbrace / \underbrace label is a math \limits script.  TeX sets it from
# the OML math-italic font (lmmi*, \textfont1) for italic LETTERS and from the
# OT1 roman font (rm-lmr* / rm-lmbx*, \fam0) for digits and other operator-
# family characters -- choosing the optical cut by size exactly as lmodern's
# omllmm.fd and ot1lmr.fd declare.  The label box HEIGHT / DEPTH the big-op
# limit rule in math_engine seats on is NOT in the EC-LM body TFM (LmTfmCache)
# nor in Qt's whole-font ascent/descent, so this cache reads it straight from
# those math TFM binaries -- reusing the SAME pure parser (read_tfm_bytes ->
# TfmMetrics, which already carries per-glyph height_pt / depth_pt), the same
# kpsewhich locator and the same byte reader the width cache uses.  Fail-safe
# throughout: any miss yields None and the core falls back to the row-block
# split, so a missing TeX tree can never break a render or an export.

# omllmm.fd (OML / Latin Modern math italic) and ot1lmr.fd (OT1 / Latin Modern
# roman) design-size cuts, as (upper_bound_pt_exclusive, tfm_basename): the cut
# for a size is the FIRST whose upper bound exceeds it (the last is open-ended).
# These are the .fd's own <lo-hi> ranges, the exact selection TeX makes -- not
# invented here (the sibling of lm_text_faces' .fd tables).
_OML_ITALIC_CUTS = (
    (5.5, "lmmi5"), (6.5, "lmmi6"), (7.5, "lmmi7"), (8.5, "lmmi8"),
    (9.5, "lmmi9"), (11.0, "lmmi10"), (float("inf"), "lmmi12"),
)
_OML_BOLD_ITALIC_CUTS = (
    (6.0, "lmmib5"), (8.0, "lmmib7"), (float("inf"), "lmmib10"),
)
_OT1_ROMAN_CUTS = (
    (5.5, "rm-lmr5"), (6.5, "rm-lmr6"), (7.5, "rm-lmr7"), (8.5, "rm-lmr8"),
    (9.5, "rm-lmr9"), (11.0, "rm-lmr10"), (15.0, "rm-lmr12"),
    (float("inf"), "rm-lmr17"),
)
_OT1_BOLD_ROMAN_CUTS = (
    (5.5, "rm-lmbx5"), (6.5, "rm-lmbx6"), (7.5, "rm-lmbx7"), (8.5, "rm-lmbx8"),
    (9.5, "rm-lmbx9"), (11.0, "rm-lmbx10"), (float("inf"), "rm-lmbx12"),
)


def _cut_for(cuts, size_pt):
    """Return the basename from a design-size cut table for the canvas size
    ``size_pt`` (PostScript points): the first entry whose exclusive upper bound
    exceeds the size NFSS compares (``lm_design.nfss_size``: the TeX-point size
    the export sets it at) -- the last entry is open-ended.  The tables are
    ``(upper_bound_pt_exclusive, basename)`` exactly as the lmodern ``.fd``
    files declare their ``<lo-hi>`` ranges, in TeX points."""
    s = nfss_size(size_pt)
    for upper, name in cuts:
        if s < upper:
            return name
    return cuts[-1][1]


def _math_cut_name(size_pt, bold, italic_letter):
    """The math TFM basename lmodern selects for a label glyph at ``size_pt``:
    an OML math-italic cut for an italic LETTER, else an OT1 roman cut (digits
    and other operator-family glyphs are roman in math mode)."""
    if italic_letter:
        cuts = _OML_BOLD_ITALIC_CUTS if bold else _OML_ITALIC_CUTS
    else:
        cuts = _OT1_BOLD_ROMAN_CUTS if bold else _OT1_ROMAN_CUTS
    return _cut_for(cuts, size_pt)


# omslmsy.fd (OMS / Latin Modern math SYMBOL, \textfont2) and omxlmex.fd (OMX /
# Latin Modern math EXTENSION, \textfont3) design-size selection, read from the
# real .fd files -- not invented here (the sibling of the OML/OT1 tables above).
#   OMS medium: <-5.5>lmsy5 <5.5-6.5>lmsy6 <6.5-7.5>lmsy7 <7.5-8.5>lmsy8
#               <8.5-9.5>lmsy9 <9.5->lmsy10
#   OMS bold:   <-6>lmbsy5 <6-8>lmbsy7 <8->lmbsy10
# The symbol parameters SCALE with the math size (\textfont2 is the OMS cut set
# at the document's math size): verified against live TeX, \fontdimen22\textfont2
# (axis) is 2.5pt in a 10pt document and 3.0pt in a 12pt one.
_OMS_SYMBOL_CUTS = (
    (5.5, "lmsy5"), (6.5, "lmsy6"), (7.5, "lmsy7"), (8.5, "lmsy8"),
    (9.5, "lmsy9"), (float("inf"), "lmsy10"),
)
_OMS_BOLD_SYMBOL_CUTS = (
    (6.0, "lmbsy5"), (8.0, "lmbsy7"), (float("inf"), "lmbsy10"),
)
# OMX declares a single SIZE-FIXED cut: <->sfixed*lmex10.  The extension
# parameters therefore do NOT scale with the document size -- verified against
# live TeX, \fontdimen8\textfont3 (default_rule_thickness) is 0.4pt in a 10pt AND
# a 12pt document -- so they are read at the lmex10 design size (10pt).
_OMX_EXTENSION_TFM = "lmex10"
_OMX_EXTENSION_DESIGN_PT = 10.0


# Because the AMS symbol fonts are text-family-independent, the advance
# read here is identical whether the document body is Computer Modern or Latin
# Modern -- the metric transfers verbatim.  Verified box-to-box against pdflatex
# (amssymb, sizes 8/10/12/16/20): the glyph advance TeX sets \\subsetneq /
# \\therefore / \\mathbb{R} etc. by equals store_scaled(CHARWD, set size) to 0 sp.
_AMSA_SYMBOL_TFM = "msam10"
_AMSB_SYMBOL_TFM = "msbm10"


def _oms_cut_name(size_pt, bold):
    """The OMS symbol-font TFM basename lmodern's \\textfont2 uses at
    ``size_pt`` (omslmsy.fd)."""
    return _cut_for(_OMS_BOLD_SYMBOL_CUTS if bold else _OMS_SYMBOL_CUTS, size_pt)


def oms_cut_name(size_pt, bold):
    """The OMS cut (``lmsy10``, ``lmbsy7`` ...) lmodern sets a math symbol
    from at ``size_pt``: the one rule the metrics read their TFM by and the
    canvas's calligraphic face paints by."""
    return _oms_cut_name(size_pt, bold)


# ---------------------------------------------------------------------------
# TEXT-encoding optical cuts -- TS1 (text companion) and T1 (EC).
#
# The OML / OT1 / OMS tables above cover the MATH families.  A bullet marker is
# not always a math glyph: \textbullet and \textopenbullet are TS1 symbols and
# \textendash is a T1 symbol, so the marker's advance must come from the TEXT cut
# lmodern sets those from, not from a math family.
#
# The band boundaries were read from live pdflatex + lmodern (\fontname\font
# sampled either side of every boundary, medium and bold): the TS1 and T1 tables
# select on EXACTLY the boundaries _OT1_ROMAN_CUTS / _OT1_BOLD_ROMAN_CUTS already
# use -- medium runs 5/6/7/8/9/10/12/17, bold stops at 12 because lmodern ships no
# ts1-lmbx17 / ec-lmbx17 (verified absent on disk, and TeX itself scales
# ts1-lmbx12 / ec-lmbx12 up past 12pt rather than selecting a 17pt bold cut).
# They are written out in full rather than derived from the OT1 tables because
# the basenames differ, and a table read from the real .fd behaviour is the same
# kind of sourced data the OMS / OMX tables above are.
_TS1_TEXT_CUTS = (
    (5.5, "ts1-lmr5"), (6.5, "ts1-lmr6"), (7.5, "ts1-lmr7"), (8.5, "ts1-lmr8"),
    (9.5, "ts1-lmr9"), (11.0, "ts1-lmr10"), (15.0, "ts1-lmr12"),
    (float("inf"), "ts1-lmr17"),
)
_TS1_BOLD_TEXT_CUTS = (
    (5.5, "ts1-lmbx5"), (6.5, "ts1-lmbx6"), (7.5, "ts1-lmbx7"),
    (8.5, "ts1-lmbx8"), (9.5, "ts1-lmbx9"), (11.0, "ts1-lmbx10"),
    (float("inf"), "ts1-lmbx12"),
)
_T1_TEXT_CUTS = (
    (5.5, "ec-lmr5"), (6.5, "ec-lmr6"), (7.5, "ec-lmr7"), (8.5, "ec-lmr8"),
    (9.5, "ec-lmr9"), (11.0, "ec-lmr10"), (15.0, "ec-lmr12"),
    (float("inf"), "ec-lmr17"),
)
_T1_BOLD_TEXT_CUTS = (
    (5.5, "ec-lmbx5"), (6.5, "ec-lmbx6"), (7.5, "ec-lmbx7"), (8.5, "ec-lmbx8"),
    (9.5, "ec-lmbx9"), (11.0, "ec-lmbx10"), (float("inf"), "ec-lmbx12"),
)


def _text_cut_name(encoding, size_pt, bold):
    """The TEXT-encoding TFM basename lmodern selects for ``encoding`` ('TS1' or
    'T1') at ``size_pt``, or None for any other encoding.  Uses the same
    first-that-exceeds band walk (_cut_for) every other cut table here uses, so
    a text marker and a math glyph pick their optical cut by one shared rule."""
    if encoding == "TS1":
        cuts = _TS1_BOLD_TEXT_CUTS if bold else _TS1_TEXT_CUTS
    elif encoding == "T1":
        cuts = _T1_BOLD_TEXT_CUTS if bold else _T1_TEXT_CUTS
    else:
        return None
    return _cut_for(cuts, size_pt)


# ---------------------------------------------------------------------------
# Bullet marker glyph identity -- text_styles bullet key -> (encoding, TeX slot).
#
# A bulleted line hangs its marker in the left gutter on the canvas and emits
# text_styles.bullet_prefix_latex's zero-width \makebox on export.  For the two
# to place the marker identically, the canvas must reserve the marker's REAL
# advance -- the CHARWD pdflatex sets the \makebox content from -- rather than
# Qt's advance for a visually similar Unicode character.
#
# Every (encoding, slot) below was sourced from the ENGINE, not from memory:
# \meaning of each token in text_styles._BULLET_TOKEN was read out of a live
# pdflatex run with lmodern + textcomp + amssymb loaded, and the math family
# numbers were resolved in that same run (\number\symAMSa == 4, \number\symsymbols
# == 2), so a \mathchar"3449 is decoded to AMSa slot "49 from the document's own
# family assignment rather than an assumed amssymb load order.  The text symbols
# resolved through their encoding-specific definitions
# (TS1\textbullet -> \char"88, TS1\textopenbullet -> \char"9E, T1\textendash ->
# \char"15).
#
# Every advance was then proven box-to-box against real pdflatex \wd at sizes
# 8 / 10 / 12 / 17.28 / 20.74 -- 50 measurements, worst deviation 1 sp (pdflatex's
# own decimal print rounding), no failures.
#
# Note \textbullet and \textopenbullet share an advance in the TS1 lm cuts
# (CHARWD 0.7778 for both, verified directly in ts1-lmr10.tfm); that is the real
# metric, not a fallback artefact.
BULLET_MARKER_SLOTS = {
    "disc":     ("TS1", 0x88),   # \textbullet          TS1 "88
    "circle":   ("TS1", 0x9E),   # \textopenbullet      TS1 "9E
    "dash":     ("T1", 0x15),    # \textendash          T1  "15
    "square":   ("AMSa", 0x04),  # \blacksquare         \mathchar"404
    "box":      ("AMSa", 0x03),  # \square              \mathchar"403
    "diamond":  ("AMSa", 0x07),  # \blacklozenge        \mathchar"407
    "triangle": ("AMSa", 0x49),  # \blacktriangleright  \mathchar"3449
    "arrow":    ("OMS", 0x21),   # \rightarrow          \mathchar"3221
    "star":     ("AMSa", 0x46),  # \bigstar             \mathchar"446
    "check":    ("AMSa", 0x58),  # \checkmark           \mathhexbox{4}58
}


def bullet_marker_cut(style, size_pt, bold):
    """The base TFM cut basename the bullet marker's glyph is drawn from at
    ``size_pt`` -- the SAME optical cut ``bullet_marker_width_pt`` measures the
    marker's advance from, so the reserved gutter and the canvas contour read one
    selection.  Returns e.g. ``'msam10'``, ``'lmr12'``, ``'lmbx10'``, ``'lmsy10'``,
    ``'lmbsy10'``, or ``None`` for an unknown style or a non-positive size (the
    caller then keeps its Unicode-stand-in fallback).

    The returned name is the base ``.pfb`` basename -- the AMS symbol cut for the
    six size-free AMSa markers, the ``_oms_cut_name`` cut for the OMS arrow, and,
    for the TS1 / T1 text markers, the ``lmr`` / ``lmbx`` base of the encoded
    ``ts1-`` / ``ec-`` cut (whose glyph the contour is the outline of).  The cut
    tables are NOT duplicated here: this reuses ``_oms_cut_name`` / ``_text_cut_name``
    and the size-free AMS constant, the identical selection the width path runs.
    """
    entry = BULLET_MARKER_SLOTS.get(style)
    if entry is None:
        return None
    encoding, _slot = entry
    try:
        sp = float(size_pt)
    except (TypeError, ValueError):
        return None
    if not (sp > 0.0):
        return None
    b = bool(bold)
    if encoding == "AMSa":
        return _AMSA_SYMBOL_TFM
    if encoding == "AMSb":
        return _AMSB_SYMBOL_TFM
    if encoding == "OMS":
        return _oms_cut_name(sp, b)
    if encoding in ("TS1", "T1"):
        name = _text_cut_name(encoding, sp, b)
        if name is None:
            return None
        return name.split("-", 1)[1] if "-" in name else name
    return None


# ---------------------------------------------------------------------------
# \left..\right delimiter variant metrics -- the var_delimiter candidate chains.
#
# The real lmodern delimiter metrics: the size-matched small cut (rm-lmr / lmsy)
# design boxes, and the size-fixed lmex10 large + extensible recipes, extracted
# from the installed cuts.  They live here in the math-metrics authority because
# BOTH the reserve path (MathScriptTfms.delimiter_chain, which select_delimiter
# walks) and the paint path (math_delimiter_faces, which imports these) must size
# a \left..\right from the SAME numbers, or the reserved footprint and the drawn
# glyph disagree.  math_delimiter_faces owns only the outline contours and the
# assembly; these metrics are metric-authority data.
# ---------------------------------------------------------------------------
# Optical size bands for the size-matched small cut, mirroring tfm_widths
# _OT1_ROMAN_CUTS / _OMS_SYMBOL_CUTS (medium series): (upper_pt, cut, design_pt).
DELIMITER_OP_BANDS = (
    (5.5, 'rm-lmr5', 5.000000),
    (6.5, 'rm-lmr6', 6.000000),
    (7.5, 'rm-lmr7', 7.000000),
    (8.5, 'rm-lmr8', 8.000000),
    (9.5, 'rm-lmr9', 9.000000),
    (11.0, 'rm-lmr10', 10.000000),
    (15.0, 'rm-lmr12', 12.000000),
    (float('inf'), 'rm-lmr17', 17.279999),
)
DELIMITER_SY_BANDS = (
    (5.5, 'lmsy5', 5.000000),
    (6.5, 'lmsy6', 6.000000),
    (7.5, 'lmsy7', 7.000000),
    (8.5, 'lmsy8', 8.000000),
    (9.5, 'lmsy9', 9.000000),
    (float('inf'), 'lmsy10', 10.000000),
)

# Small glyph design metrics 'cut:slot' -> (height+depth_pt, advance_pt) at the
# cut's own design size (the size-matched box tfm_widths selects from).
DELIMITER_SMALL_METRICS = {
    'lmsy10:102': (10.000000, 5.000015),
    'lmsy10:103': (10.000000, 5.000015),
    'lmsy10:104': (10.000000, 3.888901),
    'lmsy10:105': (10.000000, 3.888901),
    'lmsy10:106': (10.000000, 2.777786),
    'lmsy10:107': (10.000000, 5.000015),
    'lmsy5:102': (5.000000, 3.680588),
    'lmsy5:103': (5.000000, 3.680588),
    'lmsy5:104': (5.000000, 2.986145),
    'lmsy5:105': (5.000000, 2.986145),
    'lmsy5:106': (5.000000, 2.291687),
    'lmsy5:107': (5.000000, 3.680588),
    'lmsy6:102': (6.000000, 3.833313),
    'lmsy6:103': (6.000000, 3.833313),
    'lmsy6:104': (6.000000, 3.055542),
    'lmsy6:105': (6.000000, 3.055542),
    'lmsy6:106': (6.000000, 2.277756),
    'lmsy6:107': (6.000000, 3.833313),
    'lmsy7:102': (7.000000, 4.097229),
    'lmsy7:103': (7.000000, 4.097229),
    'lmsy7:104': (7.000000, 3.236115),
    'lmsy7:105': (7.000000, 3.236115),
    'lmsy7:106': (7.000000, 2.375000),
    'lmsy7:107': (7.000000, 4.097229),
    'lmsy8:102': (8.000000, 4.250061),
    'lmsy8:103': (8.000000, 4.250061),
    'lmsy8:104': (8.000000, 3.305603),
    'lmsy8:105': (8.000000, 3.305603),
    'lmsy8:106': (8.000000, 2.361145),
    'lmsy8:107': (8.000000, 4.250061),
    'lmsy9:102': (9.000000, 4.624969),
    'lmsy9:103': (9.000000, 4.624969),
    'lmsy9:104': (9.000000, 3.597198),
    'lmsy9:105': (9.000000, 3.597198),
    'lmsy9:106': (9.000000, 2.569427),
    'lmsy9:107': (9.000000, 4.624969),
    'rm-lmr10:40': (10.000000, 3.889008),
    'rm-lmr10:41': (10.000000, 3.889008),
    'rm-lmr10:91': (10.000000, 2.827744),
    'rm-lmr10:93': (10.000000, 2.777756),
    'rm-lmr12:40': (12.000000, 4.569336),
    'rm-lmr12:41': (12.000000, 4.569336),
    'rm-lmr12:91': (12.000000, 3.333328),
    'rm-lmr12:93': (12.000000, 3.263992),
    'rm-lmr17:40': (17.249481, 6.119507),
    'rm-lmr17:41': (17.249481, 6.119507),
    'rm-lmr17:91': (17.249481, 4.540955),
    'rm-lmr17:93': (17.249481, 4.313995),
    'rm-lmr5:40': (5.000000, 2.708328),
    'rm-lmr5:41': (5.000000, 2.708328),
    'rm-lmr5:91': (5.000000, 2.014008),
    'rm-lmr5:93': (5.000000, 2.014008),
    'rm-lmr6:40': (6.000000, 2.889008),
    'rm-lmr6:41': (6.000000, 2.889008),
    'rm-lmr6:91': (6.000000, 2.110992),
    'rm-lmr6:93': (6.000000, 2.110992),
    'rm-lmr7:40': (7.000000, 3.124985),
    'rm-lmr7:41': (7.000000, 3.124985),
    'rm-lmr7:91': (7.000000, 2.264008),
    'rm-lmr7:93': (7.000000, 2.264008),
    'rm-lmr8:40': (8.000000, 3.305664),
    'rm-lmr8:41': (8.000000, 3.305664),
    'rm-lmr8:91': (8.000000, 2.390244),
    'rm-lmr8:93': (8.000000, 2.361160),
    'rm-lmr9:40': (9.000000, 3.597000),
    'rm-lmr9:41': (9.000000, 3.597000),
    'rm-lmr9:91': (9.000000, 2.607986),
    'rm-lmr9:93': (9.000000, 2.569504),
}

# Per (kind, side): the var_delimiter candidate chain with glyph identity.
#   'small': (role, slot)            role 'op'->rm-lmr cut, 'sy'->lmsy cut
#   'large': [(slot, hd_pt, wd_pt)]  lmex10 discretes, design 10pt, ascending
#   'ext'  : {top,mid,bot: (slot,hd_pt)|None, rep:(slot,hd_pt), rep_wd,
#             fixed_hd, has_mid} | None   lmex10 extensible build
DELIMITER_VARIANT_CHAIN = {
    ('paren', 'L'): {
        'small': ('op', 40),
        'large': [(0, 12.000107, 4.583359), (16, 18.000168, 5.972229), (18, 24.000229, 7.361145), (32, 30.000290, 7.916687)],
        'ext': {'top': (48, 18.000168), 'mid': None, 'bot': (64, 18.000168), 'rep': (66, 6.000061),
                'rep_wd': 8.750015, 'fixed_hd': 36.000336, 'has_mid': False},
    },
    ('paren', 'R'): {
        'small': ('op', 41),
        'large': [(1, 12.000107, 4.583359), (17, 18.000168, 5.972229), (19, 24.000229, 7.361145), (33, 30.000290, 7.916687)],
        'ext': {'top': (49, 18.000168), 'mid': None, 'bot': (65, 18.000168), 'rep': (67, 6.000061),
                'rep_wd': 8.750015, 'fixed_hd': 36.000336, 'has_mid': False},
    },
    ('square', 'L'): {
        'small': ('op', 91),
        'large': [(2, 12.000107, 4.166687), (104, 18.000168, 4.722229), (20, 24.000229, 5.277802), (34, 30.000290, 5.833359)],
        'ext': {'top': (50, 18.000168), 'mid': None, 'bot': (52, 18.000168), 'rep': (54, 6.000061),
                'rep_wd': 6.666687, 'fixed_hd': 36.000336, 'has_mid': False},
    },
    ('square', 'R'): {
        'small': ('op', 93),
        'large': [(3, 12.000107, 4.166687), (105, 18.000168, 4.722229), (21, 24.000229, 5.277802), (35, 30.000290, 5.833359)],
        'ext': {'top': (51, 18.000168), 'mid': None, 'bot': (53, 18.000168), 'rep': (55, 6.000061),
                'rep_wd': 6.666687, 'fixed_hd': 36.000336, 'has_mid': False},
    },
    ('brace', 'L'): {
        'small': ('sy', 102),
        'large': [(8, 12.000107, 5.833359), (110, 18.000168, 6.666687), (26, 24.000229, 7.500015), (40, 30.000290, 8.055588)],
        'ext': {'top': (56, 9.000092), 'mid': (60, 18.000183), 'bot': (58, 9.000092), 'rep': (62, 3.000031),
                'rep_wd': 8.888901, 'fixed_hd': 36.000366, 'has_mid': True},
    },
    ('brace', 'R'): {
        'small': ('sy', 103),
        'large': [(9, 12.000107, 5.833359), (111, 18.000168, 6.666687), (27, 24.000229, 7.500015), (41, 30.000290, 8.055588)],
        'ext': {'top': (57, 9.000092), 'mid': (61, 18.000183), 'bot': (59, 9.000092), 'rep': (62, 3.000031),
                'rep_wd': 8.888901, 'fixed_hd': 36.000366, 'has_mid': True},
    },
    ('angle', 'L'): {
        'small': ('sy', 104),
        'large': [(10, 12.000107, 4.722229), (68, 18.000168, 6.111115), (28, 24.000229, 7.500015), (42, 30.000290, 8.055588)],
        'ext': None,
    },
    ('angle', 'R'): {
        'small': ('sy', 105),
        'large': [(11, 12.000107, 4.722229), (69, 18.000168, 6.111115), (29, 24.000229, 7.500015), (43, 30.000290, 8.055588)],
        'ext': None,
    },
    ('abs', 'L'): {
        'small': ('sy', 106),
        'large': [],
        'ext': {'top': None, 'mid': None, 'bot': None, 'rep': (12, 6.000061),
                'rep_wd': 3.333328, 'fixed_hd': 0.000000, 'has_mid': False},
    },
    ('abs', 'R'): {
        'small': ('sy', 106),
        'large': [],
        'ext': {'top': None, 'mid': None, 'bot': None, 'rep': (12, 6.000061),
                'rep_wd': 3.333328, 'fixed_hd': 0.000000, 'has_mid': False},
    },
    ('norm', 'L'): {
        'small': ('sy', 107),
        'large': [],
        'ext': {'top': None, 'mid': None, 'bot': None, 'rep': (13, 6.000061),
                'rep_wd': 5.555573, 'fixed_hd': 0.000000, 'has_mid': False},
    },
    ('norm', 'R'): {
        'small': ('sy', 107),
        'large': [],
        'ext': {'top': None, 'mid': None, 'bot': None, 'rep': (13, 6.000061),
                'rep_wd': 5.555573, 'fixed_hd': 0.000000, 'has_mid': False},
    },
}


def math_tfm_names():
    """Every TFM basename MathScriptTfms can ask for, in a fixed order: each
    cut of the OML / OT1 / OMS math tables, of the TS1 / T1 text tables (the
    bullet markers), the OMX extension and the two AMS symbol fonts, and the
    typewriter and sans cuts of ``\\mathtt`` / ``\\mathsf`` at each of their
    design sizes (lm_design) -- read from the very tables the accessors select
    by, so the warm locates exactly what they can request."""
    names = []
    for cuts in (_OML_ITALIC_CUTS, _OML_BOLD_ITALIC_CUTS, _OT1_ROMAN_CUTS,
                 _OT1_BOLD_ROMAN_CUTS, _OMS_SYMBOL_CUTS, _OMS_BOLD_SYMBOL_CUTS,
                 _TS1_TEXT_CUTS, _TS1_BOLD_TEXT_CUTS, _T1_TEXT_CUTS,
                 _T1_BOLD_TEXT_CUTS):
        names.extend(name for _upper, name in cuts)
    names.extend((_OMX_EXTENSION_TFM, _AMSA_SYMBOL_TFM, _AMSB_SYMBOL_TFM))
    names.extend("rm-lmtt%d" % design for _upper, design in TYPEWRITER_RANGES)
    names.extend("rm-lmss%d" % design for _upper, design in SANS_RANGES)
    out = []
    seen = set()
    for name in names:
        if name not in seen:
            seen.add(name)
            out.append(name)
    return tuple(out)


def _delim_cut_band(bands, size_pt):
    """The optical cut basename and its design size for ``size_pt`` from a
    delimiter small-cut band table ``(upper_pt_exclusive, cut, design_pt)`` --
    the same first-that-exceeds selection ``_cut_for`` makes, but returning the
    design size too (the small variant is scaled by size/design).  Mirrors
    math_delimiter_faces (which imports it) so the reserved small variant is the painted
    one.  ``size_pt`` is the canvas's, compared as ``lm_design.nfss_size``
    with the bands' TeX-point bounds."""
    s = nfss_size(size_pt)
    for upper, cut, design in bands:
        if s < upper:
            return cut, design
    return bands[-1][1], bands[-1][2]


def delimiter_cut_band(bands, size_pt):
    """Public delimiter optical-cut selection protocol."""
    return _delim_cut_band(bands, size_pt)


from collections import OrderedDict
from functools import wraps
from types import MethodType as _MathCacheMethodType
_MATH_CACHE_NO_RECEIVER = object()

def _evaluate_math_result(compute, receiver, args, kwargs):
    if receiver is _MATH_CACHE_NO_RECEIVER:
        return compute()
    return compute(receiver, *args, **(kwargs if kwargs is not None else {}))

def _legacy_cached_math_query(port, key, method, receiver, args, kwargs):
    return port(key, lambda: method(receiver, *args, **kwargs))

class _MathResultCache:
    def __init__(self, capacity=4096):
        self.capacity = capacity
        self.values = OrderedDict()
        self.lock = RLock()

    def get_or_compute(self, key, compute, *, receiver=_MATH_CACHE_NO_RECEIVER,
                       args=(), kwargs=None):
        try:
            hash(key)
        except TypeError:
            return _evaluate_math_result(compute, receiver, args, kwargs)
        with self.lock:
            if key in self.values:
                self.values.move_to_end(key)
                return self.values[key]
        value = _evaluate_math_result(compute, receiver, args, kwargs)
        with self.lock:
            self.values[key] = value
            self.values.move_to_end(key)
            while len(self.values) > self.capacity:
                self.values.popitem(last=False)
        return value

_native_math_get_or_compute = _MathResultCache.get_or_compute

def _memoized_math_result(method):
    @wraps(method)
    def query(self, *args, **kwargs):
        cache = getattr(self, '_result_cache', None)
        if cache is None:
            cache = self._result_cache = _MathResultCache()
        key = method.__name__, args, tuple(sorted(kwargs.items())) if kwargs else ()
        port = cache.get_or_compute
        if (type(cache) is _MathResultCache and type(port) is _MathCacheMethodType
                and port.__func__ is _native_math_get_or_compute
                and port.__self__ is cache):
            return port(key, method, receiver=self, args=args, kwargs=kwargs)
        return _legacy_cached_math_query(port, key, method, self, args, kwargs)
    return query


class MathScriptTfms:
    """The math-metrics authority.  Maps a math glyph to the real Latin Modern
    math-font metric TeX sets it from -- OML math-italic (lmmi*) for an ASCII
    italic LETTER, OT1 roman (rm-lmr* / rm-lmbx*) for digits and operator-family
    glyphs -- and exposes the OMS symbol (lmsy* / lmbsy*, \\textfont2) and OMX
    extension (lmex10, \\textfont3) parameters TeX's mlist->hlist rules read.
    Each cut is located and parsed lazily on first use; :meth:`warm` locates
    every still-untouched cut in one batch when a complete prewarm is wanted.
    A failed locate or load caches None so a missing cut is probed once.
    Locator / reader are injectable so the
    provider is testable without a TeX install (an injected single-name
    ``locator`` without ``locator_many`` locates the warm's names one by one
    through it).  Every accessor is fail-safe: any fault or a glyph / parameter
    the cut does not carry yields None and the caller falls back to its
    existing path."""

    def __init__(self, locator=None, reader=None, locator_many=None):
        self._locate = locator or kpsewhich
        if locator_many is not None:
            self._locate_many = locator_many
        elif locator is not None:
            self._locate_many = self._locate_each
        else:
            self._locate_many = kpsewhich_many
        self._read = reader or _read_bytes
        self._result_cache = _MathResultCache()
        self._cache = {}            # tfm basename -> TfmMetrics or None
        # TFM basename -> located path or None.  As with LmTfmCache, membership
        # means resolution completed, so an incremental first use can coexist
        # with a later all-name warm without turning untouched cuts into misses.
        self._paths = {}
        self._path_lock = RLock()

    def cached_math_result(self, namespace, key, compute):
        """Bounded pure results over this provider's once-loaded font data.

        The parsed font cache already fixes the source for this provider's
        lifetime. A new provider represents another font source. Callers must
        include every semantic input in the key and retain immutable results.
        No document, viewport, or widget state is owned here.
        """
        cache = getattr(self, '_result_cache', None)
        if cache is None:
            cache = self._result_cache = _MathResultCache()
        return cache.get_or_compute((namespace, key), compute)

    def _locate_each(self, filenames):
        """``kpsewhich_many``'s contract through the injected single-name
        locator: ``{filename: path}`` for every file it finds."""
        found = {}
        for filename in filenames:
            path = self._locate(filename)
            if path:
                found[filename] = path
        return found

    def warm(self):
        """Locate every cut, merging with any incremental first-use paths."""
        self._ensure_names(math_tfm_names())

    def _ensure_names(self, names):
        """Publish paths (including misses) for exactly ``names`` once."""
        wanted = tuple(dict.fromkeys(
            name for name in (names or ()) if isinstance(name, str) and name))
        if not wanted:
            return
        with self._path_lock:
            missing = [name for name in wanted if name not in self._paths]
            if not missing:
                return
            filenames = [name + ".tfm" for name in missing]
            try:
                found = dict(self._locate_many(filenames) or {})
            except Exception:
                found = {}
            for name, filename in zip(missing, filenames):
                self._paths[name] = found.get(filename)

    def _tfm(self, name):
        """Locate and parse ``name`` once, caching failures as well as data.

        The same lock covers path resolution, reading, parsing, and cache
        publication, so concurrent first-use and warm callers cannot duplicate
        work or observe a partial result.
        """
        with self._path_lock:
            if name in self._cache:
                return self._cache[name]
            self._ensure_names((name,))
            tfm = None
            path = self._paths.get(name)
            if path:
                data = self._read(path)
                if data:
                    try:
                        tfm = read_tfm_bytes(data)
                    except Exception:
                        tfm = None
            self._cache[name] = tfm
            return tfm

    def _glyph_tfm(self, char, size_pt, bold, italic, family=None):
        """The (TfmMetrics, size_pt) the OML/OT1 math family sets ``char`` from
        at ``size_pt``: math-italic (lmmi) for an ASCII italic LETTER, else roman
        (rm-lmr).  Returns (None, None) for empty / multi-char input, a
        non-positive size, or a cut that could not be loaded.  Single source of
        the family + cut selection shared by char_box_pt / width_pt / italic_pt,
        so the three can never disagree on which cut a glyph came from.
        ``family`` is the glyph's math alphabet: the typewriter or sans family
        (``lm_design``) selects that family's cut, at lmodern's design size,
        whatever the weight -- lmodern sets ``\\mathtt`` and ``\\mathsf``
        medium in the normal math version."""
        if not char or len(char) != 1:
            return None, None
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return None, None
        if not (sp > 0.0):
            return None, None
        if family in LM_MONO_MASTER:
            # \mathtt: OT1 lmtt m/n at every weight (lmodern.sty).
            return self._tfm("rm-lmtt%d" % typewriter_design_pt(sp)), sp
        if family in LM_SANS_MASTER:
            # \mathsf: OT1 lmss m/n in the normal math version (lmodern.sty).
            return self._tfm("rm-lmss%d" % sans_design_pt(sp)), sp
        italic_letter = bool(italic) and char.isalpha() and ord(char) < 128
        return self._tfm(_math_cut_name(sp, bool(bold), italic_letter)), sp

    @_memoized_math_result
    def skew_pt(self, char, size_pt, bold, italic, family=None):
        """The skew TeX gives an accent over ``char`` alone (tex.web 741): its
        kern with the \\skewchar of the cut it is set from -- char 127 in the
        math-italic cut (lmmi), which sets an ASCII italic letter -- or 0.0 for
        a glyph of a cut with no \\skewchar (roman, typewriter, sans: a digit,
        an upright or alphabet letter) or one whose cut cannot be read."""
        if family is not None or not (bool(italic) and len(char or "") == 1
                                      and char.isalpha() and ord(char) < 128):
            return 0.0
        tfm, sp = self._glyph_tfm(char, size_pt, bold, italic)
        if tfm is None:
            return 0.0
        try:
            return float(tfm.kern_pt(char, chr(127), sp) or 0.0)
        except Exception:
            return 0.0

    @_memoized_math_result
    def char_box_pt(self, char, size_pt, bold, italic, family=None):
        """The glyph's ``(height_pt, depth_pt)`` at ``size_pt`` from the math cut
        lmodern would set, or None (a fault, or a glyph the cut does not carry).
        A LETTER is math-italic when ``italic`` is set (OML lmmi); a digit or
        symbol is always roman (OT1 rm-lmr), matching TeX's math-mode families."""
        tfm, sp = self._glyph_tfm(char, size_pt, bold, italic, family)
        if tfm is None:
            return None
        ht = tfm.height_pt(char, sp)
        dp = tfm.depth_pt(char, sp)
        if ht is None or dp is None:
            return None
        return (ht, dp)

    @_memoized_math_result
    def width_pt(self, char, size_pt, bold, italic, family=None):
        """The glyph's advance (CHARWD) at ``size_pt`` from the math cut lmodern
        would set, or None.  This is the advance TeX positions a math variable
        (lmmi) or a math digit / operator glyph (rm-lmr) from -- the metric the
        canvas must use for the horizontal geometry of an equation to equal the
        native-emitted PDF, since Qt's OTF advance is a different width source."""
        tfm, sp = self._glyph_tfm(char, size_pt, bold, italic, family)
        if tfm is None:
            return None
        return tfm.width_pt(char, sp)

    @_memoized_math_result
    def native_math_width_pt(self, char, size_pt, bold, italic, family=None):
        """Math advance on TeX's native grid, then converted to canvas points.

        Select the existing math cut at the original canvas size, load it at
        the export's NFSS size in TeX points, and convert the realized length
        once. Rounding each advance on a canvas-point grid first accumulates
        a width discrepancy in long fields. The general width interface and
        ordinary text measurements retain their existing behavior.
        """
        tfm, basis = self._glyph_tfm(char, size_pt, bold, italic, family)
        if tfm is None:
            return None
        width = tfm.width_pt(char, nfss_size(basis))
        return None if width is None else canvas_size(width)

    @_memoized_math_result
    def italic_pt(self, char, size_pt, bold, italic, family=None):
        """The glyph's italic correction (CHARIC) at ``size_pt`` from the math
        cut lmodern would set, or None.  This is the horizontal correction TeX
        applies after the slanted glyph -- e.g. before a superscript -- so a
        script seated with it lands where the exported math places it.  A present
        glyph with no correction returns 0.0; an absent glyph returns None."""
        tfm, sp = self._glyph_tfm(char, size_pt, bold, italic, family)
        if tfm is None:
            return None
        return tfm.italic_pt(char, sp)

    @_memoized_math_result
    def text_kern_pt(self, char1, char2, size_pt, bold, italic,
                     family=None):
        """The pair kern TeX sets between ``char1`` and ``char2`` when both
        come from the one math cut lmodern sets them from (tex.web 752: two
        characters of one font become a ``math_text_char`` and take the font's
        kern) -- 0.0 for a pair the cut lists no kern for -- or None when they
        come from different cuts (TeX forms no ``math_text_char``) or a cut
        cannot be loaded."""
        tfm, sp = self._glyph_tfm(char1, size_pt, bold, italic,
                                   family)
        if tfm is None:
            return None
        other, _sp = self._glyph_tfm(char2, size_pt, bold, italic,
                                     family)
        if other is not tfm:
            return None
        return tfm.kern_pt(char1, char2, sp)

    @_memoized_math_result
    def is_text_cut(self, char, size_pt, bold, italic, family=None):
        """Whether the math cut ``char`` is set from is a text font -- its
        interword space is positive -- inside whose ``math_text_char`` runs
        TeX drops the italic correction (tex.web 755); False for a math
        font (space 0) or a cut that cannot be loaded."""
        tfm, sp = self._glyph_tfm(char, size_pt, bold, italic, family)
        if tfm is None:
            return False
        return tfm.space_pt(sp) > 0.0

    @_memoized_math_result
    def symbol_metrics_pt(self, encoding, slot, size_pt, bold):
        """Advance ``(CHARWD + CHARIC)`` and box ``(height_pt, depth_pt)`` of the
        math SYMBOL at TeX ``encoding`` / ``slot`` at ``size_pt``, as a triple
        ``(advance, height, depth)``, or None on any fault or a cut / slot the
        font does not carry.

        A math symbol whose Unicode code point differs from the TeX slot pdflatex
        sets it from -- partial (U+2202 vs lmmi slot 64), nabla (U+2207 vs lmsy
        slot 114) -- cannot be reached by the code-indexed ``width_pt`` /
        ``char_box_pt`` above, which look the glyph up by its own ordinal in the
        roman cut.  This accessor names the real cut set explicitly and reads the
        byte-indexed TFM at ``chr(slot)``:
          * ``'OML'`` -> the math-italic lmmi cut (\\textfont1): partial, lowercase
            Greek -- an italic face, so the advance carries the italic correction;
          * ``'OMS'`` -> the symbol lmsy cut (\\textfont2): nabla and the relations;
          * ``'OT1'`` -> the roman lmr cut: uppercase Greek, which lmodern sets
            UPRIGHT from the roman font (verified by the reference export's glyph
            node ``OT1/lmr`` for Delta, not the lmmi its \\meaning names);
          * ``'AMSa'`` -> the amsfonts msam10 symbol font (amssymb's ``AMSa``);
          * ``'AMSb'`` -> the amsfonts msbm10 symbol font (amssymb's ``AMSb``):
            the blackboard letters (\\mathbb) and the extra relations / negations.
            The AMS symbol fonts are a single size-free design (umsa.fd / umsb.fd
            declare ``<->msam10`` / ``<->msbm10``), set at every math size scaled
            to the set size; they are UPRIGHT, so CHARIC is 0 and the advance is
            plain CHARWD.  They are also text-family-independent, so this metric
            is identical under a Computer Modern or a Latin Modern body.
          * ``'OMX'`` -> the extension lmex10 cut (\\textfont3): the in-row
            (textstyle) big operators summationtext / producttext / coproducttext.
            OMX is declared SIZE-FIXED (omxlmex.fd: ``<->sfixed*lmex10``), so the
            glyph is lmex10 at its 10pt design in a document of ANY body size --
            the advance does NOT scale with ``size_pt``; it is read at
            ``_OMX_EXTENSION_DESIGN_PT`` (10pt), the same fixed basis xi_pt and
            the display-integral / display big-op metrics already use.
        The advance is CHARWD + CHARIC because a math glyph's italic correction is
        part of the advance it takes before the following atom (measured against
        pdflatex: ``partial 1`` = CHARWD + CHARIC + width(1)); an upright glyph's
        CHARIC is 0, so the same expression is exact for both faces.  Additive and
        fail-safe: existing accessors and their callers are untouched, and any
        fault yields None so the caller keeps its current path."""
        tfm, read_sp = self._symbol_tfm(encoding, size_pt, bold)
        if tfm is None:
            return None
        code_char = chr(slot)
        w = tfm.width_pt(code_char, read_sp)
        ic = tfm.italic_pt(code_char, read_sp)
        ht = tfm.height_pt(code_char, read_sp)
        dp = tfm.depth_pt(code_char, read_sp)
        if w is None or ic is None or ht is None or dp is None:
            return None
        return (w + ic, ht, dp)

    @_memoized_math_result
    def symbol_italic_pt(self, encoding, slot, size_pt, bold):
        """The italic correction (CHARIC) of the math SYMBOL at TeX
        ``encoding`` / ``slot`` at ``size_pt`` -- the part of
        :meth:`symbol_metrics_pt`'s advance TeX takes back before a subscript
        (tex.web 749/755: a character nucleus with a subscript is set without
        its correction, its superscript past it) -- read from the cut that
        method reads; None on any fault or a slot the cut does not carry."""
        tfm, read_sp = self._symbol_tfm(encoding, size_pt, bold)
        if tfm is None:
            return None
        return tfm.italic_pt(chr(slot), read_sp)

    def _symbol_tfm(self, encoding, size_pt, bold):
        """``(TfmMetrics, size_pt)`` of the cut :meth:`symbol_metrics_pt` reads
        ``encoding`` from at ``size_pt`` -- the size it is read at, lmex10's
        fixed design for OMX -- or ``(None, None)`` for a fault, a
        non-positive size or an encoding it does not name."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return None, None
        if not (sp > 0.0):
            return None, None
        b = bool(bold)
        read_sp = sp
        if encoding == "OMS":
            tfm = self._tfm(_oms_cut_name(sp, b))
        elif encoding == "OT1":
            tfm = self._tfm(_math_cut_name(sp, b, False))
        elif encoding == "OML":
            tfm = self._tfm(_math_cut_name(sp, b, True))
        elif encoding == "AMSa":
            tfm = self._tfm(_AMSA_SYMBOL_TFM)
        elif encoding == "AMSb":
            tfm = self._tfm(_AMSB_SYMBOL_TFM)
        elif encoding == "OMX":
            # Extension font is size-fixed (<->sfixed*lmex10): read at the lmex10
            # design size regardless of the document's math size, so the in-row
            # big operator has the same advance in a 10pt and a 12pt document --
            # its design size in TeX points, the canvas size every other cut is
            # read at here (lm_design.canvas_size: TeX's 10pt is 9.9626 of the
            # canvas's PostScript points).
            tfm = self._tfm(_OMX_EXTENSION_TFM)
            read_sp = canvas_size(_OMX_EXTENSION_DESIGN_PT)
        else:
            return None, None
        if tfm is None:
            return None, None
        return tfm, read_sp

    @_memoized_math_result
    def sigma_pt(self, index, size_pt, bold=False):
        """OMS symbol-font parameter ``index`` (TeX's sigma) realised at the math
        size ``size_pt``, or None.  The OMS cut is chosen by size per omslmsy.fd
        and the parameter scales with the set size, matching \\textfont2 in a
        document of that math size.  These carry the fraction / script geometry:
        NUM1..NUM3 (8..10), DENOM1..DENOM2 (11..12), SUP/SUB (13..17),
        AXISHEIGHT (22)."""
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return None
        if not (sp > 0.0):
            return None
        tfm = self._tfm(_oms_cut_name(sp, bool(bold)))
        if tfm is None:
            return None
        return tfm.param_pt(index, sp)

    def extension_design_size_pt(self):
        """The size, in the canvas's points, the extension font's characters
        are read at (:meth:`symbol_metrics_pt`'s OMX branch) and painted at:
        lmex10's design, which omxlmex.fd sets in a document of any size
        (``<->sfixed*lmex10``)."""
        return canvas_size(_OMX_EXTENSION_DESIGN_PT)

    @_memoized_math_result
    def xi_pt(self, index):
        """OMX extension-font parameter ``index`` (TeX's xi) at the lmex10 design
        size, or None.  omxlmex.fd sets the extension SIZE-FIXED
        (<->sfixed*lmex10), so these do NOT scale with the document size:
        DEFAULTRULETHICKNESS (8) is 0.4pt in a 10pt and a 12pt document alike,
        and BIGOPSPACING1..5 (9..13) likewise.  No size argument, by design.
        In the canvas's points, as every length it is read in: read at the
        design size in them (extension_design_size_pt), 0.4 TeX points
        0.39851 of the canvas's."""
        tfm = self._tfm(_OMX_EXTENSION_TFM)
        if tfm is None:
            return None
        return tfm.param_pt(index, canvas_size(_OMX_EXTENSION_DESIGN_PT))

    def delimiter_chain(self, kind, side, size_pt):
        r"""The var_delimiter candidate chain for a ``\left..\right`` delimiter
        of ``kind`` (paren/square/brace/angle/abs/norm) and ``side`` ("L"/"R") at
        ``size_pt``, in the node format math_spacing._var_delimiter_pick consumes:
        discrete variants ``("d", height_plus_depth_sp, advance_sp)`` smallest-
        first, then -- when the kind has one -- a single extensible node
        ``("e", assembled_sp, rep_piece_sp, rep_advance_sp, has_mid)``.

        The candidates are the SAME real lmodern delimiter metrics the delimiter
        FACE paints from (DELIMITER_VARIANT_CHAIN / DELIMITER_SMALL_METRICS, which
        math_delimiter_faces imports): the size-matched small cut glyph scaled by
        ``size/design``, then the size-fixed lmex10 large discretes at design
        10pt, then the lmex10 extensible -- these two at lmex10's 10 TeX
        points, in the canvas's points (lm_design.canvas_size).  Because the
        paint path reproduces _var_delimiter_pick over these very numbers, the
        variant this reserve selects is the variant the canvas draws.

        Pure integer arithmetic on the extracted design-pt metrics -- no font
        I/O.  Returns [] for an unrecognised (kind, side) or a non-positive size,
        so select_delimiter yields (0.0, 0.0) and a bad input never grows a
        structure.
        """
        entry = DELIMITER_VARIANT_CHAIN.get((kind, side))
        if entry is None:
            return []
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return []
        if not (sp > 0.0):
            return []

        chain = []
        small = entry.get("small")
        if small is not None:
            role, slot = small
            bands = DELIMITER_OP_BANDS if role == "op" else DELIMITER_SY_BANDS
            cut, design = _delim_cut_band(bands, sp)
            m = DELIMITER_SMALL_METRICS.get("%s:%d" % (cut, slot))
            if m is not None and design > 0.0:
                scale = sp / design
                chain.append((
                    "d",
                    int(round(m[0] * scale * 65536.0)),
                    int(round(m[1] * scale * 65536.0)),
                ))
        for slot, hd_pt, wd_pt in entry.get("large", ()):
            chain.append((
                "d",
                int(round(canvas_size(hd_pt) * 65536.0)),
                int(round(canvas_size(wd_pt) * 65536.0)),
            ))
        ext = entry.get("ext")
        if ext is not None:
            chain.append((
                "e",
                int(round(canvas_size(ext["fixed_hd"]) * 65536.0)),
                int(round(canvas_size(ext["rep"][1]) * 65536.0)),
                int(round(canvas_size(ext["rep_wd"]) * 65536.0)),
                bool(ext["has_mid"]),
            ))
        return chain

    def bullet_marker_width_pt(self, style, size_pt, bold):
        r"""The real advance (points) of the bullet marker for a text_styles
        bullet ``style`` at ``size_pt``, or None.

        This is the CHARWD pdflatex sets the exported marker from -- the content
        of text_styles.bullet_prefix_latex's zero-width ``\makebox`` -- so the
        canvas can hang the marker in the left gutter at exactly the offset the
        PDF places it, instead of reserving Qt's advance for a visually similar
        Unicode character.

        The glyph identity comes from :data:`BULLET_MARKER_SLOTS` (sourced from
        the engine's own ``\meaning`` and family numbering; see the table's
        note).  Six markers are AMSa symbols, one is an OMS symbol -- all seven
        are served by the existing ``symbol_metrics_pt``, whose advance is
        ``CHARWD + CHARIC``; these glyphs are upright so their CHARIC is 0 and
        that expression is the plain CHARWD, verified against pdflatex.  The
        remaining three are TEXT symbols (TS1 / T1) read from the text cut via
        ``_text_cut_name``; a text symbol takes no italic correction, so its
        advance is CHARWD alone.

        Fail-safe on the same contract as every other accessor here: an unknown
        style, a non-numeric or non-positive size, an unloadable cut, or a slot
        the cut does not carry all yield None, and the caller keeps its existing
        fallback path (the canvas then measures the marker with Qt, exactly as
        it did before this accessor existed)."""
        entry = BULLET_MARKER_SLOTS.get(style)
        if entry is None:
            return None
        encoding, slot = entry
        try:
            sp = float(size_pt)
        except (TypeError, ValueError):
            return None
        if not (sp > 0.0):
            return None
        b = bool(bold)
        if encoding in ("TS1", "T1"):
            name = _text_cut_name(encoding, sp, b)
            if name is None:
                return None
            tfm = self._tfm(name)
            if tfm is None:
                return None
            return tfm.width_pt(chr(slot), sp)
        metrics = self.symbol_metrics_pt(encoding, slot, sp, b)
        if metrics is None:
            return None
        return metrics[0]


_MATH_TFMS = None
_MATH_TFMS_LOCK = RLock()


def get_math_tfms():
    """Process-wide shared math-script TFM cache (OML / OT1 label boxes)."""
    global _MATH_TFMS
    if _MATH_TFMS is None:
        with _MATH_TFMS_LOCK:
            if _MATH_TFMS is None:
                _MATH_TFMS = MathScriptTfms()
    return _MATH_TFMS


__all__ = (
    "store_scaled", "read_tfm_bytes", "TfmMetrics", "LmTfmCache",
    "FaceTfm", "get_tfm_lm", "BULLET_MARKER_SLOTS",
    "bullet_marker_cut", "DELIMITER_OP_BANDS", "DELIMITER_SY_BANDS",
    "DELIMITER_SMALL_METRICS", "DELIMITER_VARIANT_CHAIN",
    "delimiter_cut_band", "MathScriptTfms", "get_math_tfms",
    "math_tfm_names", "oms_cut_name",
)
