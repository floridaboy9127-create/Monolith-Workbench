"""monolith_core.lm_design -- Latin Modern optical design-size selection.

The Latin Modern master family names, the size NFSS compares a canvas size
as (:func:`nfss_size`), and the design sizes of the typewriter and sans
families' cuts the math alphabets (``\\mathtt`` / ``\\mathsf``) are set
from (``ot1lmtt.fd`` / ``ot1lmss.fd``).  The text faces' selection --
every family, series, shape and size the text fonts are set in -- is
``monolith_core.lm_text_faces``'.

Pure data and arithmetic.  No Qt, no side effects; TeX's own reading and
printing of a length (``latex_geometry``) its one monolith_core import.
"""

import functools

from .latex_geometry import print_scaled, scan_length

__all__ = [
    "LM_ROMAN_MASTER",
    "LM_MONO_MASTER",
    "LM_SANS_MASTER",
    "TYPEWRITER_RANGES",
    "SANS_RANGES",
    "nfss_size",
    "canvas_size",
    "TEX_PT_PER_BP",
    "typewriter_design_pt",
    "sans_design_pt",
]

# Six decimals: the precision every exported \\fontsize carries
# (export_pdf_command._TEX_DECIMALS), so the size compared is the very number
# pdflatex reads.
_TEX_DECIMALS = 6
# TeX points per PostScript point: the export writes a canvas length of
# ``x`` bp as ``x * TEX_PT_PER_BP`` pt.
TEX_PT_PER_BP = 72.27 / 72.0
_TEX_PT_PER_BP = TEX_PT_PER_BP


@functools.lru_cache(maxsize=4096)
def nfss_size(size_bp):
    """The TeX-point size NFSS selects a font for when the canvas sets text at
    ``size_bp`` PostScript points: LaTeX's ``\\f@size`` under the
    ``\\fontsize`` the export writes -- the bp size times 72.27/72 at six
    decimals -- which ``\\set@fontsize`` reads as a dimension and prints
    back (``\\strip@pt``: TeX's ``print_scaled``), so 10.949997 is the 10.95
    of a class's ``\\@xipt``.  The size an fd file's ranges and
    ``\\DeclareMathSizes``' sizes (TeX points) are compared with.  A size
    TeX cannot hold as a length is the number written."""
    written = round(float(size_bp) * _TEX_PT_PER_BP, _TEX_DECIMALS)
    sp = scan_length("%.*fpt" % (_TEX_DECIMALS, written))
    if sp is None:
        return written
    return float(print_scaled(sp))


def canvas_size(size_tex_pt):
    """The canvas size, in PostScript points, of a font TeX loads at
    ``size_tex_pt`` TeX points (a script size LaTeX computed, say): the
    inverse of :func:`nfss_size`, unrounded."""
    return float(size_tex_pt) / _TEX_PT_PER_BP


# Family names the canvas treats as the Latin Modern master. Only these get
# optical cuts; any other resolved serif falls back to its single family.
LM_ROMAN_MASTER = ("Latin Modern Roman",)

# The Latin Modern typewriter and sans families -- \mathtt and \mathsf in math,
# which lmodern.sty sets from OT1 lmtt m/n and OT1 lmss m/n in the normal math
# version (bold never applies to \mathtt; \mathsf is bold only in the bold
# math version, which Monolith does not set).
LM_MONO_MASTER = ("Latin Modern Mono",)
LM_SANS_MASTER = ("Latin Modern Sans",)

# Their design sizes, from ot1lmtt.fd and ot1lmss.fd (m/n):
#   lmtt: <-8.5> 8  <8.5-9.5> 9  <9.5-11> 10  <11-> 12
#   lmss: <-8.5> 8  <8.5-9.5> 9  <9.5-11> 10  <11-15.5> 12  <15.5-> 17
TYPEWRITER_RANGES = (
    (8.5, 8), (9.5, 9), (11.0, 10), (float("inf"), 12),
)
SANS_RANGES = (
    (8.5, 8), (9.5, 9), (11.0, 10), (15.5, 12), (float("inf"), 17),
)


def _design_pt(ranges, size_pt):
    # The ranges are the .fd's, in TeX points; the size is the canvas's.
    s = nfss_size(size_pt)
    for upper, design in ranges:
        if s < upper:
            return design
    return ranges[-1][1]


def typewriter_design_pt(size_pt):
    """Latin Modern Mono m/n design size lmodern selects for canvas size
    ``size_pt`` (PostScript points, compared as :func:`nfss_size`)."""
    return _design_pt(TYPEWRITER_RANGES, size_pt)


def sans_design_pt(size_pt):
    """Latin Modern Sans m/n design size lmodern selects for canvas size
    ``size_pt`` (PostScript points, compared as :func:`nfss_size`)."""
    return _design_pt(SANS_RANGES, size_pt)
