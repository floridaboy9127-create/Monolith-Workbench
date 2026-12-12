"""Uniform math-field transforms, outside native font-size selection.

An overridden field opens a fresh formula at the containing text size and
scales its completed box. These adapters keep that transform outside the
shared native row algorithms. Unscaled calls follow those algorithms directly.
No document, glyph schema, metrics provider, or GUI ownership lives here.
"""
from functools import wraps
from inspect import signature
from math import isfinite
from .lm_design import TEX_PT_PER_BP
from .math_spacing import tex_scale_dimen, SP_PER_PT


FIELD_SCALE_DECIMALS = 12


def format_row_scale(factor):
    """The field factor consumed by both graphicx and box reservation."""
    return format(float(factor), f'.{FIELD_SCALE_DECIMALS}f').rstrip('0').rstrip('.')


def scaled_box_length(value, factor):
    """TeX graphicx's reserved box dimension, in canvas points.

    The PDF transform uses the real factor, while TeX reserves an integer
    scaled-point dimension after its decimal-times-dimension calculation.
    Keep those two roles separate instead of rounding paint positions.
    """
    native_sp = round(float(value) * TEX_PT_PER_BP * SP_PER_PT)
    return tex_scale_dimen(native_sp, factor, decimals=FIELD_SCALE_DECIMALS) / (SP_PER_PT * TEX_PT_PER_BP)


def reserved_row_width(physical_width, factor):
    """Reserve the completed width after advances and gaps were transformed."""
    if factor is None or factor == 1.0:
        return physical_width
    return scaled_box_length(float(physical_width) / float(factor), factor)


def scaled_math_row(size_parameter, *, coordinates=(), layout=False,
                    box_result=False, scalar_result=False):
    """Add an explicit ``row_scale`` port to a native row calculation.

    Numerical results are document-point lengths. Layout results contain
    source-size paint items plus pixel positions. Transform positions while
    retaining font basis; the painter applies each item's paint_scale.
    """
    def decorate(calculate):
        parameters = signature(calculate)

        @wraps(calculate)
        def scaled(*args, row_scale=1.0, **kwargs):
            if row_scale == 1.0:
                return calculate(*args, **kwargs)
            factor = float(row_scale)
            if not isfinite(factor) or factor <= 0.0:
                raise ValueError('A row scale must be positive and finite')
            call = parameters.bind(*args, **kwargs)
            values = call.arguments
            values[size_parameter] = float(values[size_parameter]) / factor
            context = values.get('script_row_of')
            if context is not None:
                resize = getattr(context, 'scaled', None)
                values['script_row_of'] = (resize(1.0 / factor) if callable(resize)
                                          else float(context) / factor)
            boxes = values.get('nucleus_boxes')
            if boxes is not None:
                values['nucleus_boxes'] = {key: tuple(v / factor for v in box)
                                           for key, box in boxes.items()}
            for name in coordinates:
                if values.get(name) is not None:
                    values[name] = float(values[name]) / factor
            if values.get('gaps') is not None:
                values['gaps'] = [gap / factor for gap in values['gaps']]
            result = calculate(*call.args, **call.kwargs)
            if result is None:
                return None
            if layout:
                items, left, width = result
                for item in items:
                    item.x_px *= factor
                    item.y_px *= factor
                    item.paint_scale *= factor
                viewport = float(values['viewport_scale'])
                reserved_width = scaled_box_length(width / viewport, factor) * viewport
                left = left * factor
                if 'inner_w_px' in coordinates:
                    correction = (width * factor - reserved_width) / 2.0
                    left += correction
                    for item in items:
                        item.x_px += correction
                return items, left, reserved_width
            transform = scaled_box_length if box_result else lambda value, scale: value * scale
            if scalar_result:
                return transform(result, factor)
            return type(result)(transform(value, factor) for value in result)

        return scaled
    return decorate
