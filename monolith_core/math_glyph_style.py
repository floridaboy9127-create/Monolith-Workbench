"""Math leaf sizing and native TeX boxing for explicit size/color properties.

A styled leaf is an isolated math box of its original atom class. Its
scripts remain in the containing formula's style and size. Unstyled leaves
keep the existing character-nucleus path exactly.
"""
import math
import re
from functools import lru_cache
from dataclasses import dataclass
from .model_atoms import SCALE_POINTS_PT, DEFAULT_SCALE_IDX
from .lm_design import nfss_size, canvas_size
from .math_spacing import tex_scale_dimen, SP_PER_PT
from .latex_geometry import scan_length
from .math_alphabets import alphabet_command


@dataclass(frozen=True)
class ScriptRow:
    """Transient sizing context for a row already in a reduced math style."""
    text_size: float
    level: int

    def __float__(self):
        return float(self.text_size)

    def scaled(self, factor):
        return ScriptRow(self.text_size * factor, self.level)


def size_factor(glyph):
    size = getattr(glyph, 'size_pt', SCALE_POINTS_PT[DEFAULT_SCALE_IDX])
    return float(size) / SCALE_POINTS_PT[DEFAULT_SCALE_IDX]


def boxed_style(glyph):
    # Model atoms expose these as slots. Keep the permissive lookup for
    # external glyph-like values without paying four generic lookups per
    # ordinary model glyph on every width, layout and paint pass.
    try:
        scale, override, color, bold = (
            glyph.scale_idx, glyph.size_pt_override, glyph.color, glyph.bold)
    except AttributeError:
        scale = getattr(glyph, 'scale_idx', DEFAULT_SCALE_IDX)
        override = getattr(glyph, 'size_pt_override', None)
        color = getattr(glyph, 'color', None)
        bold = getattr(glyph, 'bold', False)
    if (scale == DEFAULT_SCALE_IDX and override is None
            and color is None and not bold):
        return False
    return (getattr(glyph, 'structure', None) is None and
            (size_factor(glyph) != 1.0 or glyph_color(glyph) is not None
             or (bool(getattr(glyph, 'bold', False)) and
                 alphabet_command(glyph) is None)))


def glyph_color(glyph):
    value = getattr(glyph, 'color', None)
    return _color_value(value) if isinstance(value, str) else None


@lru_cache(maxsize=256)
def _color_value(value):
    if re.fullmatch(r'#[0-9a-fA-F]{6}', value):
        return value
    from .latex_colors import ColorSpace
    # Unknown stored colors were previously ignored inside math. Keep that
    # fallback for malformed/unsupported old data; new commands validate RGB.
    return ColorSpace().resolve(value)


def resized_text_size(base, glyph):
    """Match TeX's decimal-times-dimension calculation, including rounding."""
    factor = size_factor(glyph)
    if factor == 1.0:
        return float(base)
    if not math.isfinite(factor) or factor <= 0:
        raise ValueError('Math glyph size must be positive and finite')
    dimension = scan_length(str(nfss_size(base)) + 'pt')
    scaled = tex_scale_dimen(dimension, factor, decimals=12)
    return canvas_size(scaled / SP_PER_PT)


def styled_latex(glyph, body):
    """Native box body; the layout emitter retains ownership of atom class."""
    factor = format(size_factor(glyph), '.12f')
    color = glyph_color(glyph)
    if color is not None:
        body = r'\color[HTML]{' + color[1:] + '}' + body
    branches = []
    for style in ('display', 'text', 'script', 'scriptscript'):
        branches.append(r'{\hbox{\fontsize{' + factor +
            r'\dimexpr\csname f@size\endcsname pt\relax}'
            r'{\dimexpr\ht\strutbox+\dp\strutbox\relax}\selectfont$' +
            '\\' + style + 'style ' + body + '$}}')
    # Follow amstext's mathchoice protocol: a box may select a different
    # NFSS math size, so restore the enclosing size before the next atom.
    # This also restores AMS alignment struts through the kernel's own hook.
    return (r'\mathchoice' + ''.join(branches)
            + r'\csname check@mathfonts\endcsname')
