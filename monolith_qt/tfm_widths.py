"""monolith_qt.tfm_widths -- compatibility re-export of monolith_core.tfm_widths.

M-16 (2026-09-07 audit): this module used to be a 1,307-line near-copy of
monolith_core.tfm_widths (54 insertions / 19 deletions of drift between the
two), carrying its own private ``_kpsewhich`` / ``_kpsewhich_many`` wrappers
that called ``subprocess.run(["kpsewhich", ...])`` directly -- bypassing the
shared, timeout-bounded, output-suppressed locator every other TeX-invoking
module in this project goes through (``monolith_core.tex_locate``). No
importer of ``monolith_qt.tfm_widths`` was found anywhere in either package
(grep-confirmed across every ``.py`` file in both monolith_core and
monolith_qt, repository-wide, before this fix was written) -- every real
consumer already reaches for ``monolith_core.tfm_widths`` directly
(``qt_metrics.py``, ``math_render.py``, ``math_delimiter_faces.py``,
``page_view.py``, ``commands.py``, ``math_dialogs.py``, ``app.py``). That made
the duplicate reachable only by direct, deliberate import of this exact
module path -- unused today, but importable, and therefore free to silently
drift further from the authority it copied, exactly as the audit warned.

Rather than deleting the module outright (which would raise ImportError for
an external caller still using ``monolith_qt.tfm_widths``), this file now
re-exports the Core authority's explicit public contract. Private helpers and
cache state are intentionally not mirrored across the Core/Qt boundary.

This satisfies the audit's own recommended remediation directly: "remove the
Qt copy or replace it with an explicit compatibility re-export of the Core
authority." A single source of truth for TFM metrics now exists; this module
can no longer drift from it because it no longer contains an independent
implementation to drift.
"""

from monolith_core.tfm_widths import (
    store_scaled,
    read_tfm_bytes,
    TfmMetrics,
    LmTfmCache,
    FaceTfm,
    get_tfm_lm,
    BULLET_MARKER_SLOTS,
    bullet_marker_cut,
    DELIMITER_OP_BANDS,
    DELIMITER_SY_BANDS,
    DELIMITER_SMALL_METRICS,
    DELIMITER_VARIANT_CHAIN,
    delimiter_cut_band,
    MathScriptTfms,
    get_math_tfms,
)

__all__ = [
    "store_scaled",
    "read_tfm_bytes",
    "TfmMetrics",
    "LmTfmCache",
    "FaceTfm",
    "get_tfm_lm",
    "BULLET_MARKER_SLOTS",
    "bullet_marker_cut",
    "DELIMITER_OP_BANDS",
    "DELIMITER_SY_BANDS",
    "DELIMITER_SMALL_METRICS",
    "DELIMITER_VARIANT_CHAIN",
    "delimiter_cut_band",
    "MathScriptTfms",
    "get_math_tfms",
]
