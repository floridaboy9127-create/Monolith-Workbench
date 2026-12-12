"""monolith_core.lm_text_faces -- the Latin Modern text face pdflatex sets.

The one authority for WHICH font a run of Latin Modern text is set in: the
TFM pdflatex measures it by, its TS1 (textcomp) companion, and the OpenType
cut the canvas paints it with.  pdflatex selects a font through NFSS from the
run's encoding (T1), family, series, shape and size, as the ``lmodern``
package's font definition files declare them; this module reproduces that
selection exactly, from the same data:

* ``t1lmr.fd``, ``t1lmss.fd`` and ``t1lmtt.fd`` (lmodern 2.005, v1.6.1): every
  declared (family, series, shape), its size ranges and TFM, and the shapes it
  substitutes (``sub`` / ``ssub``) by another declared shape;
* NFSS's substitution of an UNDECLARED shape -- the series' upright (``n``),
  then the family's medium upright -- the rule pdflatex applies when a run asks
  for bold small capitals, which ``t1lmr.fd`` does not declare;
* ``latex.ltx``'s font-shape change rules (``\\DeclareFontShapeChangeRule``)
  and its merge of a requested shape with the current one
  (``\\merge@font@shape``), by which ``\\itshape`` inside ``\\scshape`` asks
  for ``scit`` and, ``lmodern`` declaring none, is set ``scsl``;
* ``lm.map`` (each TFM's PostScript font) and the OpenType files of the same
  PostScript names, read with fontconfig: the cut the canvas paints a TFM's
  glyphs with, and the family, weight and slant that select it.

A size is compared in TeX points, as NFSS compares ``\\f@size``: the canvas
works in PostScript points (bp) and the export writes every ``\\fontsize`` as
the bp size times 72.27/72 with six decimals, so :func:`nfss_size` turns a
canvas size into exactly the number pdflatex reads (a 10.96 bp run is
11.001 pt, set from ``ec-lmr12``, not ``ec-lmr10``).

Monolith's glyph shapes map to NFSS shape codes (:data:`SHAPE_CODES`); its
bold is the ``bx`` series ``\\bfseries`` selects; its family names the three
Latin Modern text families (:func:`family_code`).  Any other family is not a
Latin Modern face and is not resolved here.

Pure data and arithmetic: no Qt, no I/O.
"""

from monolith_core.lm_design import nfss_size

# The Latin Modern text families, by the NFSS code the export's
# \\fontfamily writes (export_pdf_command._FAMILY_NFSS) and the glyph family
# names that set them.  A glyph with no family is set in the document's
# serif, Latin Modern Roman.
ROMAN, SANS, MONO = "lmr", "lmss", "lmtt"
_FAMILY_CODES = {None: ROMAN, "Latin Modern Roman": ROMAN,
                 "Latin Modern Sans": SANS, "Latin Modern Mono": MONO}

# Monolith's glyph shapes and the NFSS shape each is exported as (\\itshape,
# \\slshape, \\scshape, and \\fontshape{scsl}: the small capitals' slanted cut,
# what \\itshape and \\slshape make of small capitals in Latin Modern).
SHAPE_CODES = {None: "n", "italic": "it", "slanted": "sl",
               "smallcaps": "sc", "smallcaps_slanted": "scsl"}
# The glyph shape an NFSS shape code is set as.  ``ui`` (upright italic) has
# no glyph shape of its own and is set italic; ``scit`` is declared by no
# Latin Modern family, so a run never ends in it (see merge_shape).
GLYPH_SHAPE_OF_CODE = {"n": None, "it": "italic", "sl": "slanted",
                       "sc": "smallcaps", "scsl": "smallcaps_slanted",
                       "scit": "smallcaps_slanted", "ui": "italic"}

# The NFSS shapes whose fonts are slanted (\\fontdimen1 > 0): an italic
# correction follows a run set in one.
SLANTED_SHAPES = frozenset(("it", "sl", "scsl", "scit"))

# The bold series \\bfseries selects in lmodern (\\bfdefault = bx), and the
# medium one (\\mdseries).
BOLD_SERIES, MEDIUM_SERIES = "bx", "m"

_INF = float("inf")

# The font definition files' shapes: (family, series, shape) -> either
# ("sizes", ((exclusive upper bound pt, TFM), ...)) -- a size S is set from
# the first range whose upper bound exceeds it (the fd's <lo-hi> lower bounds
# are inclusive), the last range open-ended -- or ("sub", (family, series,
# shape)): the shape is set as the one it names (fd ``sub`` / ``ssub``).
_FD = {
    # t1lmr.fd
    (ROMAN, "m", "n"): ("sizes", (
        (5.5, "ec-lmr5"), (6.5, "ec-lmr6"), (7.5, "ec-lmr7"),
        (8.5, "ec-lmr8"), (9.5, "ec-lmr9"), (11.0, "ec-lmr10"),
        (15.0, "ec-lmr12"), (_INF, "ec-lmr17"))),
    (ROMAN, "m", "sl"): ("sizes", (
        (8.5, "ec-lmro8"), (9.5, "ec-lmro9"), (11.0, "ec-lmro10"),
        (15.0, "ec-lmro12"), (_INF, "ec-lmro17"))),
    (ROMAN, "m", "it"): ("sizes", (
        (7.5, "ec-lmri7"), (8.5, "ec-lmri8"), (9.5, "ec-lmri9"),
        (11.0, "ec-lmri10"), (_INF, "ec-lmri12"))),
    (ROMAN, "m", "sc"): ("sizes", ((_INF, "ec-lmcsc10"),)),
    (ROMAN, "m", "ui"): ("sizes", ((_INF, "ec-lmu10"),)),
    (ROMAN, "m", "scsl"): ("sizes", ((_INF, "ec-lmcsco10"),)),
    (ROMAN, "b", "n"): ("sizes", ((_INF, "ec-lmb10"),)),
    (ROMAN, "b", "sl"): ("sizes", ((_INF, "ec-lmbo10"),)),
    (ROMAN, "bx", "n"): ("sizes", (
        (5.5, "ec-lmbx5"), (6.5, "ec-lmbx6"), (7.5, "ec-lmbx7"),
        (8.5, "ec-lmbx8"), (9.5, "ec-lmbx9"), (11.0, "ec-lmbx10"),
        (_INF, "ec-lmbx12"))),
    (ROMAN, "bx", "it"): ("sizes", ((_INF, "ec-lmbxi10"),)),
    (ROMAN, "bx", "sl"): ("sizes", ((_INF, "ec-lmbxo10"),)),
    (ROMAN, "b", "it"): ("sub", (ROMAN, "b", "sl")),
    # t1lmss.fd
    (SANS, "m", "n"): ("sizes", (
        (8.5, "ec-lmss8"), (9.5, "ec-lmss9"), (11.0, "ec-lmss10"),
        (15.5, "ec-lmss12"), (_INF, "ec-lmss17"))),
    (SANS, "m", "it"): ("sub", (SANS, "m", "sl")),
    (SANS, "m", "sl"): ("sizes", (
        (8.5, "ec-lmsso8"), (9.5, "ec-lmsso9"), (11.0, "ec-lmsso10"),
        (15.5, "ec-lmsso12"), (_INF, "ec-lmsso17"))),
    (SANS, "m", "sc"): ("sub", (ROMAN, "m", "sc")),
    (SANS, "b", "n"): ("sub", (SANS, "bx", "n")),
    (SANS, "b", "sl"): ("sub", (SANS, "bx", "sl")),
    (SANS, "b", "it"): ("sub", (SANS, "bx", "it")),
    (SANS, "sbc", "n"): ("sizes", ((_INF, "ec-lmssdc10"),)),
    (SANS, "sbc", "sl"): ("sizes", ((_INF, "ec-lmssdo10"),)),
    (SANS, "sbc", "it"): ("sub", (SANS, "sbc", "sl")),
    (SANS, "bx", "n"): ("sizes", ((_INF, "ec-lmssbx10"),)),
    (SANS, "bx", "sl"): ("sizes", ((_INF, "ec-lmssbo10"),)),
    (SANS, "bx", "it"): ("sub", (SANS, "bx", "sl")),
    # t1lmtt.fd (its default branch: \\lmtt@use@light@as@normal unset)
    (MONO, "m", "n"): ("sizes", (
        (8.5, "ec-lmtt8"), (9.5, "ec-lmtt9"), (11.0, "ec-lmtt10"),
        (_INF, "ec-lmtt12"))),
    (MONO, "m", "it"): ("sizes", ((_INF, "ec-lmtti10"),)),
    (MONO, "m", "sl"): ("sizes", ((_INF, "ec-lmtto10"),)),
    (MONO, "m", "sc"): ("sizes", ((_INF, "ec-lmtcsc10"),)),
    (MONO, "m", "scsl"): ("sizes", ((_INF, "ec-lmtcso10"),)),
    (MONO, "l", "n"): ("sizes", ((_INF, "ec-lmtl10"),)),
    (MONO, "l", "it"): ("sub", (MONO, "l", "sl")),
    (MONO, "l", "sl"): ("sizes", ((_INF, "ec-lmtlo10"),)),
    (MONO, "lc", "n"): ("sizes", ((_INF, "ec-lmtlc10"),)),
    (MONO, "lc", "it"): ("sub", (MONO, "lc", "sl")),
    (MONO, "lc", "sl"): ("sizes", ((_INF, "ec-lmtlco10"),)),
    (MONO, "b", "n"): ("sizes", ((_INF, "ec-lmtk10"),)),
    (MONO, "b", "it"): ("sub", (MONO, "b", "sl")),
    (MONO, "b", "sl"): ("sizes", ((_INF, "ec-lmtko10"),)),
    (MONO, "bx", "it"): ("sub", (MONO, "b", "sl")),
    (MONO, "bx", "n"): ("sub", (MONO, "b", "n")),
    (MONO, "bx", "sl"): ("sub", (MONO, "b", "sl")),
}

# The families whose fonts TeX never hyphenates (t1lmtt.fd's
# \\DeclareFontFamily sets \\hyphenchar\\font=-1).
NO_HYPHENATION = frozenset((MONO,))

# Each TFM's OpenType cut: lm.map's PostScript name for the TFM, and the
# OpenType file of that PostScript name (lmodern's otf directory), with the
# weight and slant fontconfig reads from it: (file, bold, italic) -- bold when
# its weight is bold (200), italic when its slant is italic or oblique.
_OTF = {
    "ec-lmr5": ("lmroman5-regular.otf", False, False),
    "ec-lmr6": ("lmroman6-regular.otf", False, False),
    "ec-lmr7": ("lmroman7-regular.otf", False, False),
    "ec-lmr8": ("lmroman8-regular.otf", False, False),
    "ec-lmr9": ("lmroman9-regular.otf", False, False),
    "ec-lmr10": ("lmroman10-regular.otf", False, False),
    "ec-lmr12": ("lmroman12-regular.otf", False, False),
    "ec-lmr17": ("lmroman17-regular.otf", False, False),
    "ec-lmro8": ("lmromanslant8-regular.otf", False, False),
    "ec-lmro9": ("lmromanslant9-regular.otf", False, False),
    "ec-lmro10": ("lmromanslant10-regular.otf", False, False),
    "ec-lmro12": ("lmromanslant12-regular.otf", False, False),
    "ec-lmro17": ("lmromanslant17-regular.otf", False, False),
    "ec-lmri7": ("lmroman7-italic.otf", False, True),
    "ec-lmri8": ("lmroman8-italic.otf", False, True),
    "ec-lmri9": ("lmroman9-italic.otf", False, True),
    "ec-lmri10": ("lmroman10-italic.otf", False, True),
    "ec-lmri12": ("lmroman12-italic.otf", False, True),
    "ec-lmcsc10": ("lmromancaps10-regular.otf", False, False),
    "ec-lmu10": ("lmromanunsl10-regular.otf", False, False),
    "ec-lmcsco10": ("lmromancaps10-oblique.otf", False, True),
    "ec-lmb10": ("lmromandemi10-regular.otf", False, False),
    "ec-lmbo10": ("lmromandemi10-oblique.otf", False, True),
    "ec-lmbx5": ("lmroman5-bold.otf", True, False),
    "ec-lmbx6": ("lmroman6-bold.otf", True, False),
    "ec-lmbx7": ("lmroman7-bold.otf", True, False),
    "ec-lmbx8": ("lmroman8-bold.otf", True, False),
    "ec-lmbx9": ("lmroman9-bold.otf", True, False),
    "ec-lmbx10": ("lmroman10-bold.otf", True, False),
    "ec-lmbx12": ("lmroman12-bold.otf", True, False),
    "ec-lmbxi10": ("lmroman10-bolditalic.otf", True, True),
    "ec-lmbxo10": ("lmromanslant10-bold.otf", True, False),
    "ec-lmss8": ("lmsans8-regular.otf", False, False),
    "ec-lmss9": ("lmsans9-regular.otf", False, False),
    "ec-lmss10": ("lmsans10-regular.otf", False, False),
    "ec-lmss12": ("lmsans12-regular.otf", False, False),
    "ec-lmss17": ("lmsans17-regular.otf", False, False),
    "ec-lmsso8": ("lmsans8-oblique.otf", False, True),
    "ec-lmsso9": ("lmsans9-oblique.otf", False, True),
    "ec-lmsso10": ("lmsans10-oblique.otf", False, True),
    "ec-lmsso12": ("lmsans12-oblique.otf", False, True),
    "ec-lmsso17": ("lmsans17-oblique.otf", False, True),
    "ec-lmssdc10": ("lmsansdemicond10-regular.otf", False, False),
    "ec-lmssdo10": ("lmsansdemicond10-oblique.otf", False, True),
    "ec-lmssbx10": ("lmsans10-bold.otf", True, False),
    "ec-lmssbo10": ("lmsans10-boldoblique.otf", True, True),
    "ec-lmtt8": ("lmmono8-regular.otf", False, False),
    "ec-lmtt9": ("lmmono9-regular.otf", False, False),
    "ec-lmtt10": ("lmmono10-regular.otf", False, False),
    "ec-lmtt12": ("lmmono12-regular.otf", False, False),
    "ec-lmtti10": ("lmmono10-italic.otf", False, True),
    "ec-lmtto10": ("lmmonoslant10-regular.otf", False, False),
    "ec-lmtcsc10": ("lmmonocaps10-regular.otf", False, False),
    "ec-lmtcso10": ("lmmonocaps10-oblique.otf", False, True),
    "ec-lmtl10": ("lmmonolt10-regular.otf", False, False),
    "ec-lmtlo10": ("lmmonolt10-oblique.otf", False, True),
    "ec-lmtlc10": ("lmmonoltcond10-regular.otf", False, False),
    "ec-lmtlco10": ("lmmonoltcond10-oblique.otf", False, True),
    "ec-lmtk10": ("lmmonolt10-bold.otf", True, False),
    "ec-lmtko10": ("lmmonolt10-boldoblique.otf", True, True),
}

# latex.ltx's \\DeclareFontShapeChangeRule table among the shapes Latin
# Modern declares: (current, requested) -> (shape, alternative) -- the shape
# asked for, else the alternative when the first is not declared, else the
# requested shape itself (\\merge@font@shape).  A pair with no rule asks for
# the requested shape.  ``up`` is \\upshape's \\updefault, ``ulc``
# \\ulcshape's.
_SHAPE_RULES = {
    ("n", "it"): ("it", "sl"), ("n", "sl"): ("sl", "it"),
    ("n", "ulc"): ("n", ""), ("n", "up"): ("n", ""),
    ("it", "sl"): ("sl", "it"), ("it", "sc"): ("scit", "scsl"),
    ("it", "ulc"): ("it", ""), ("it", "up"): ("n", ""),
    ("sl", "it"): ("it", "sl"), ("sl", "sc"): ("scsl", "scit"),
    ("sl", "ulc"): ("sl", ""), ("sl", "up"): ("n", ""),
    ("sc", "it"): ("scit", "scsl"), ("sc", "sl"): ("scsl", "scit"),
    ("sc", "ulc"): ("n", ""), ("sc", "up"): ("n", ""),
    ("scit", "it"): ("scit", ""), ("scit", "sl"): ("scsl", "scit"),
    ("scit", "sc"): ("scit", ""), ("scit", "ulc"): ("it", ""),
    ("scit", "up"): ("sc", ""),
    ("scsl", "it"): ("scit", "scsl"), ("scsl", "sl"): ("scsl", ""),
    ("scsl", "sc"): ("scsl", ""), ("scsl", "ulc"): ("sl", ""),
    ("scsl", "up"): ("sc", ""),
}

def family_code(family):
    """The Latin Modern NFSS family a glyph family name sets (None: the
    document serif, Latin Modern Roman), or None when it is no Latin Modern
    text family."""
    try:
        return _FAMILY_CODES.get(family)
    except TypeError:
        return None


def declared(family, series, shape):
    """Whether ``family`` / ``series`` / ``shape`` is a shape the font
    definition files declare (sized, or substituted by another)."""
    return (family, series, shape) in _FD


def merge_shape(family, series, current, requested):
    """The shape NFSS sets when ``requested`` is asked for in ``current``
    (``\\fontshape{requested}\\selectfont``), in ``family`` / ``series``:
    latex.ltx's change rule for the pair, its first shape when declared, else
    its alternative when declared, else ``requested``; with no rule,
    ``requested``.  ``up`` is ``\\upshape``; a shape that is then undeclared
    is resolved by :func:`resolve` as NFSS substitutes it."""
    rule = _SHAPE_RULES.get((current, requested))
    if rule is None:
        return "n" if requested == "up" else requested
    first, alternative = rule
    if not alternative:
        return first
    if declared(family, series, first):
        return first
    if declared(family, series, alternative):
        return alternative
    return requested


class TextFace:
    """The font a Latin Modern text run is set in: ``tfm`` (the T1 TFM's
    name, without ``.tfm``), ``ts1`` (its TS1 companion), ``otf`` (the
    OpenType file the canvas paints it with), ``qt_bold`` / ``qt_italic``
    (the weight and slant that select that file within its family),
    ``family`` / ``series`` / ``shape`` (the NFSS shape it was declared for,
    after substitution) and ``hyphenate`` (whether TeX hyphenates it)."""

    __slots__ = ("tfm", "ts1", "otf", "qt_bold", "qt_italic", "family",
                 "series", "shape", "hyphenate")

    def __init__(self, tfm, family, series, shape):
        otf, qt_bold, qt_italic = _OTF[tfm]
        set_ = object.__setattr__
        set_(self, "tfm", tfm)
        set_(self, "ts1", "ts1-" + tfm[len("ec-"):])
        set_(self, "otf", otf)
        set_(self, "qt_bold", qt_bold)
        set_(self, "qt_italic", qt_italic)
        set_(self, "family", family)
        set_(self, "series", series)
        set_(self, "shape", shape)
        set_(self, "hyphenate", family not in NO_HYPHENATION)

    def __setattr__(self, name, value):
        raise AttributeError("TextFace is immutable")

    def __eq__(self, other):
        if not isinstance(other, TextFace):
            return NotImplemented
        return self.tfm == other.tfm

    def __hash__(self):
        return hash(self.tfm)

    def __repr__(self):
        return "TextFace(%s, %s/%s/%s)" % (self.tfm, self.family,
                                           self.series, self.shape)


def _declaration(family, series, shape):
    """The sized declaration (family, series, shape, ranges) NFSS reaches
    from ``family`` / ``series`` / ``shape``: an undeclared shape as the
    series' upright, then the family's medium upright (NFSS's substitution
    order), and every ``sub`` followed."""
    key = (family, series, shape)
    if key not in _FD:
        key = (family, series, "n")
    if key not in _FD:
        key = (family, "m", "n")
    seen = set()
    while True:
        kind, value = _FD[key]
        if kind == "sizes":
            return key, value
        if key in seen:
            raise ValueError("cyclic font substitution at %r" % (key,))
        seen.add(key)
        key = value


def declaration_of(family, series, shape):
    """The declared (family, series, shape) whose sizes NFSS sets
    ``family`` / ``series`` / ``shape`` from, after substitution: two
    requests that reach the same declaration are set in the same fonts at
    every size."""
    return _declaration(family, series, shape)[0]


def resolve(family, series, shape, size_tex):
    """The :class:`TextFace` pdflatex sets ``family`` / ``series`` /
    ``shape`` in at ``size_tex`` TeX points (:func:`nfss_size`)."""
    (fam, ser, shp), ranges = _declaration(family, series, shape)
    size = float(size_tex)
    for upper, tfm in ranges:
        if size < upper:
            return TextFace(tfm, fam, ser, shp)
    return TextFace(ranges[-1][1], fam, ser, shp)


def glyph_face(family, bold, shape, size_bp):
    """The :class:`TextFace` a glyph of family name ``family``, ``bold`` and
    glyph shape ``shape`` (:data:`SHAPE_CODES`) is set in at ``size_bp``
    points, as the export emits it -- its family's \\fontfamily, then
    \\bfseries, then its shape, from the upright medium the run starts in --
    or None when ``family`` is no Latin Modern text family."""
    code = family_code(family)
    if code is None:
        return None
    series = BOLD_SERIES if bold else MEDIUM_SERIES
    shape_code = SHAPE_CODES.get(shape, "n")
    return resolve(code, series, merge_shape(code, series, "n", shape_code),
                   nfss_size(size_bp))


def all_faces():
    """Every :class:`TextFace` the font definition files can set, one per
    TFM, in a stable order: what a cache warms and a registry registers."""
    faces = []
    seen = set()
    for (fam, ser, shp), (kind, value) in _FD.items():
        if kind != "sizes":
            continue
        for _upper, tfm in value:
            if tfm not in seen:
                seen.add(tfm)
                faces.append(TextFace(tfm, fam, ser, shp))
    return tuple(faces)


__all__ = ("ROMAN", "SANS", "MONO", "SHAPE_CODES", "GLYPH_SHAPE_OF_CODE",
           "SLANTED_SHAPES",
           "BOLD_SERIES", "MEDIUM_SERIES", "NO_HYPHENATION", "TextFace",
           "nfss_size", "family_code", "declared", "merge_shape",
           "declaration_of", "resolve", "glyph_face", "all_faces")
