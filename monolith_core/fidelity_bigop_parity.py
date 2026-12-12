"""monolith_core.fidelity_bigop_parity -- byte-level differential gate for the
big-operator structures (``Integral``, ``Sum``, ``Product``).

Purpose
-------
The 2026-09-07 audit (D-06) hoisted the four methods the three big-operator
classes carried verbatim (``_bound_latex``, ``get_size``,
``_geometry_prelude``, ``_coerce_bound``) into one intermediate base,
``_BigOperator``.  A refactor of protected-grade layout code is accepted only
with PROOF of unchanged behaviour, and pdflatex parity (``fidelity_math``,
``fidelity_parity``) needs a TeX install.  This module supplies the half that
needs nothing but Python: it drives every observable of the three classes
through a deterministic metrics stub, from a BASELINE copy of
``math_layout.py`` and from the LIVE module, and reports every difference.

It is a harness in the ``fidelity_*`` family: pure, Qt-free, side-effect free,
never imported by the application.

Usage
-----
    python -m monolith_core.fidelity_bigop_parity /path/to/pristine/math_layout.py

Exit status 0 with ``PARITY: 0 differences`` is the gate.  ``record()`` and
``compare()`` are importable for the test-suite.

How the baseline is loaded
--------------------------
``math_layout.py`` uses package-relative imports (``from .math_spacing
import ...``), so the pristine file is loaded as a sibling module INSIDE this
package (``monolith_core._math_layout_baseline``) via ``importlib``; its
relative imports then resolve against the same, already-imported siblings the
live module uses, so the ONLY variable between the two runs is the
``math_layout`` source itself.
"""

import importlib.util
import json
import math
import os
import sys

from monolith_core.fonts import FontMetricsBase
from monolith_core.models import Glyph

__all__ = [
    "DeterministicMetrics",
    "corpus",
    "record",
    "compare",
    "load_baseline_math_layout",
    "main",
]

_BASELINE_MODULE_NAME = "monolith_core._math_layout_baseline"

# Point sizes / viewport scales every observable is sampled at.  They cover
# the optical bands (5..17 cuts), the display/script transitions, and two
# non-integer zooms so no integer rounding path is skipped.
SIZES_PT = (8.0, 10.0, 12.0, 17.0, 24.0)
VIEWPORT_SCALES = (1.0, 1.5, 2.25)
BRACKETS = (None, "round", "square")


class DeterministicMetrics(FontMetricsBase):
    """A ``FontMetricsBase`` whose advances are a pure function of the
    character, weight and pixel size -- stable across runs and machines, so
    a baseline recorded on one host compares on another.

    Widths are proportional to pixel size with a per-character factor from
    the character's code point (0.42..0.68 of the em, bold +6%), which keeps
    every rounding path in the structures exercised with realistic, unequal
    advances rather than one flat width."""

    def _installed_families(self):
        return {"Deterministic Serif"}

    def _default_family(self):
        return "Deterministic Serif"

    def _make_font(self, family, pixel_size, bold, italic):
        return (family, int(pixel_size), bool(bold), bool(italic))

    def _measure_raw(self, font, char):
        _family, pixel_size, bold, _italic = font
        cp = ord(char[0]) if char else 0
        factor = 0.42 + 0.26 * ((cp * 2654435761) % 1000) / 999.0
        if bold:
            factor *= 1.06
        return float(pixel_size) * factor


def _glyphs(text):
    return [Glyph(ch) for ch in text]


def corpus(ml):
    """Every (label, structure) pair the gate exercises, built from the
    module ``ml`` (the live or the baseline ``math_layout``)."""
    specs = (
        ("Integral", ml.Integral, "integrand", _glyphs("f(x)dx")),
        ("Sum", ml.Sum, "summand", _glyphs("k^2")),
        ("Product", ml.Product, "multiplicand", _glyphs("a_k")),
    )
    bound_cases = (
        ("both", _glyphs("k=1"), _glyphs("n")),
        ("upper_only", None, _glyphs("n")),
        ("lower_only", _glyphs("0"), None),
        ("none", None, None),
        ("placeholders", [], []),
        ("str_bounds", "k=1", "n"),
        ("empty_str", "", ""),
    )
    out = []
    for name, cls, body_kw, body in specs:
        for size in (10.0, 12.0, 17.0):
            for br in BRACKETS:
                for inline in (False, True):
                    for bname, lower, upper in bound_cases:
                        kwargs = {body_kw: list(body), "lower": lower,
                                  "upper": upper, "size_pt": size,
                                  "brackets": br, "inline": inline}
                        label = "%s|size=%g|br=%s|inline=%s|bounds=%s" % (
                            name, size, br, inline, bname)
                        out.append((label, cls(**kwargs)))
    return out


def _num(v):
    """JSON-stable scalar: floats are rounded to 12 significant digits (so
    an identical computation is identical text) and non-finite values are
    spelled out rather than emitted as bare NaN/Infinity."""
    if isinstance(v, bool) or v is None or isinstance(v, (str, int)):
        return v
    if isinstance(v, float):
        if math.isnan(v):
            return "nan"
        if math.isinf(v):
            return "inf" if v > 0 else "-inf"
        return float("%.12g" % v)
    if isinstance(v, (list, tuple)):
        return [_num(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _num(x) for k, x in v.items()}
    return repr(v)


def _observe(structure, ml, metrics):
    """Every observable of one structure instance."""
    rec = {}
    rec["type"] = type(structure).__name__
    rec["mro"] = [c.__name__ for c in type(structure).__mro__]
    rec["to_latex"] = structure.to_latex()
    rec["to_dict"] = _num(structure.to_dict())
    rec["is_inline"] = bool(structure.is_inline())
    rec["roundtrip_latex"] = ml.MathStructure.from_dict(
        structure.to_dict()).to_latex()
    for vs in VIEWPORT_SCALES:
        structure.remeasure(metrics, vs)
        for s in SIZES_PT:
            key = "vs=%g|size=%g" % (vs, s)
            rec[key + "|get_size"] = _num(structure.get_size(s, vs))
            rec[key + "|ascent"] = _num(structure.baseline_ascent_pt(s))
            rec[key + "|descent"] = _num(structure.baseline_descent_pt(s))
            rec[key + "|prelude"] = _num(
                structure._geometry_prelude(3.0, 97.0, s, vs))
            rec[key + "|layout"] = _num(
                structure.layout(3.0, 97.0, s, vs, metrics))
            rec[key + "|opbox"] = _num(
                structure.operator_glyph_box(3.0, 97.0, s, vs))
    if structure.upper is not None:
        rec["bound_latex_upper"] = structure._bound_latex(
            structure.upper, "upper")
    if structure.lower is not None:
        rec["bound_latex_lower"] = structure._bound_latex(
            structure.lower, "lower")
    # The coercer's error text is part of the contract (it names the class).
    try:
        structure._coerce_bound(3.5, "upper")
        rec["coerce_error"] = None
    except TypeError as ex:
        rec["coerce_error"] = str(ex)
    return rec


def record(ml):
    """``{label: observables}`` for the whole corpus under module ``ml``."""
    metrics = DeterministicMetrics()
    out = {}
    for label, structure in corpus(ml):
        out[label] = _observe(structure, ml, metrics)
    return out


def compare(baseline, live):
    """List of ``(label, key, baseline_value, live_value)`` differences."""
    diffs = []
    for label in sorted(set(baseline) | set(live)):
        b = baseline.get(label)
        l = live.get(label)
        if b is None or l is None:
            diffs.append((label, "<record>", b is not None, l is not None))
            continue
        for key in sorted(set(b) | set(l)):
            if key == "mro":
                continue   # the ONE intended difference: the base class
            if json.dumps(b.get(key), sort_keys=True) != json.dumps(
                    l.get(key), sort_keys=True):
                diffs.append((label, key, b.get(key), l.get(key)))
    return diffs


def load_baseline_math_layout(path):
    """Import a pristine ``math_layout.py`` from ``path`` as a sibling of the
    live module inside this package, so its relative imports resolve."""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    spec = importlib.util.spec_from_file_location(_BASELINE_MODULE_NAME, path)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "monolith_core"
    sys.modules[_BASELINE_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(_BASELINE_MODULE_NAME, None)
        raise
    return module


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        sys.stderr.write(
            "usage: python -m monolith_core.fidelity_bigop_parity "
            "/path/to/pristine/math_layout.py\n")
        return 2
    from monolith_core import math_layout as live
    baseline = load_baseline_math_layout(argv[0])
    base_rec = record(baseline)
    live_rec = record(live)
    diffs = compare(base_rec, live_rec)
    n_obs = sum(len(v) for v in live_rec.values())
    if diffs:
        for label, key, b, l in diffs[:50]:
            sys.stdout.write("DIFF %s :: %s\n   baseline=%r\n   live=%r\n"
                             % (label, key, b, l))
        sys.stdout.write("PARITY: %d differences across %d records / %d "
                         "observables\n" % (len(diffs), len(live_rec), n_obs))
        return 1
    sys.stdout.write("PARITY: 0 differences across %d records / %d "
                     "observables\n" % (len(live_rec), n_obs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
