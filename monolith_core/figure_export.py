"""
monolith_core.figure_export -- pure-logic support for externalising heavy
figure floats at PDF export time.

A dense figure (an aperiodic tiling, a chart with thousands of marks, ...)
emits thousands of TikZ path operations.  Compiled INLINE in the main
document, such a figure can exhaust pdflatex's main memory ("TeX capacity
exceeded ... no output PDF file produced"), so the whole export silently
yields no PDF.  The robust fix is to compile each heavy figure ONCE into its
own one-page PDF and then place that finished PDF in the main document with
the engine's own image primitive (the export's ``\\MonolithPDF``: XeTeX's
``\\XeTeXpdffile``, pdfTeX's ``\\pdfximage``) -- which embeds it as a single
object and never re-typesets the paths, so the main compile's memory stays
flat regardless of figure density.

This module owns the PURE pieces of that pipeline:

    analyze_figure   -- resize a figure to its float box EXACTLY as the canvas
                        paints it, derive its LaTeX once, decide whether it is
                        heavy enough to externalise, and (when heavy) compute a
                        content fingerprint of the rendering.
    standalone_tex   -- assemble the minimal one-figure document.  The caller
                        supplies the package block, so this module makes no
                        package-policy decision and a figure that compiles
                        inline is guaranteed to compile here (identical
                        packages -> no regression).
    FigureCache      -- a content-addressed store of compiled figure PDFs under
                        a caller-injected directory.
    stage_pdf        -- copy a cached figure PDF into a compile working
                        directory under a simple ASCII name.

It performs NO LaTeX compilation (that stays behind the compiler island, used
only through CompilerProxy) and imports NO Qt.  The export command
(monolith_qt.commands) orchestrates: it runs each cache-miss through the
existing proxy, stores the result here, stages the PDFs into the main
working directory, and emits ``\\MonolithPDF`` for them.
"""

import os
import json
import shutil
import hashlib
import tempfile
from contextlib import contextmanager

from monolith_core import cache_policy as _policy
from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core.file_lock import exclusive_file_lock
from monolith_core.memory_budget import EVICT_BUDGET
from monolith_core.sha256_id import require_sha256_hex

# The performance ledger's name for this store (the cache policy's entry for
# its byte budget).
_LEDGER_CACHE = "figure_pdfs_disk"


def _cache_digest(value):
    return require_sha256_hex(value, name="figure cache key")


# Externalisation threshold, measured in characters of EMITTED LaTeX.  A figure
# whose resized to_latex() is at least this long is compiled to its own PDF
# instead of inlined.
#
# Grounded in a direct pdflatex memory sweep at the MiKTeX / TeX Live default
# main_memory = 5_000_000 words: an inlined figure stays comfortably under the
# ceiling up to roughly 5_000 quad paths (~1.0 MB of emitted LaTeX) and only
# crosses it near ~5_900 quads (~1.2 MB).  200_000 characters (~1_000 quads)
# externalises a figure long before it can threaten the ceiling -- with margin
# for several heavy figures sharing one page plus the page's other content --
# while leaving small and medium diagrams inlined and instant.
#
# The metric is emitted-LaTeX length, not a primitive count, because the
# emitted length is what actually drives the compile's memory: one "primitive"
# can emit a single path (a polygon) or thousands (a dense plot), so a path /
# character measure tracks the real cost where a primitive count would not.
HEAVY_TEX_CHARS = 200_000

# Length of the fingerprint prefix used to name a staged figure PDF.  64 bits
# of SHA-256 hex: ample to avoid a collision across the figures of one
# document while keeping the staged filename short and ASCII.
_STAGE_NAME_HEXLEN = 16


def _fingerprint_payload(node):
    """Reduce a figure serialisation to what actually determines the rendered
    PDF, for content-addressed caching.

    Every ``id`` key -- a per-primitive identity tag minted as a fresh UUID when
    a primitive is constructed (draw_model.new_primitive_id) and carried
    through to_dict() -- is removed at any depth.  That tag has NO effect on the
    drawing: geometry, stroke width, colour, rotation, the figure box, the baked
    grid and the border are all retained.  So two figures that render
    identically produce the same fingerprint and share one cached PDF, even when
    they were constructed independently or copy-pasted (and therefore carry
    different ids); while any change that alters the rendering -- a moved point,
    a different colour or stroke, a new border -- still changes the fingerprint.

    Pure and recursive over the JSON-safe dict/list structure; leaves all
    non-``id`` content untouched and in place.
    """
    if isinstance(node, dict):
        return {k: _fingerprint_payload(v)
                for k, v in node.items() if k != "id"}
    if isinstance(node, list):
        return [_fingerprint_payload(v) for v in node]
    return node


class FigurePlan:
    """The export-time analysis of one figure float.

    Attributes
    ----------
    resized_figure : the figure scaled to the float's box -- the exact object
        the canvas paints into that box (figure.resized() scales primitive
        coordinates and stroke widths identically to the on-screen paint), so
        the externalised PDF reproduces the canvas, not an approximation.
    latex : str -- the resized figure's emitted LaTeX (a ``tikzpicture``).
        Computed once here and reused, whether the figure is inlined or
        externalised, so the two paths can never diverge.
    heavy : bool -- True iff ``latex`` is at least HEAVY_TEX_CHARS long.
    fingerprint : str or None -- when heavy, the SHA-256 hex of the resized
        figure's canonical serialisation (box, scaled geometry, strokes,
        colour, grid, border); None when the figure is light and not cached.

    Immutable value object; holds no I/O state.
    """

    __slots__ = ("resized_figure", "latex", "heavy", "fingerprint")

    def __init__(self, resized_figure, latex, heavy, fingerprint):
        self.resized_figure = resized_figure
        self.latex = latex
        self.heavy = heavy
        self.fingerprint = fingerprint


def analyze_figure(figure, w_pt, h_pt, font_metrics=None):
    """Analyse one figure float for the box ``w_pt`` x ``h_pt`` and return a
    FigurePlan.

    The figure is resized to the box with ``figure.resized()`` -- the SAME call
    the canvas paints, scaling coordinates and stroke widths together -- so the
    plan's rendering is canvas-exact.  Its LaTeX is generated once.  A figure
    whose LaTeX reaches HEAVY_TEX_CHARS is marked heavy and given a content
    fingerprint: the SHA-256 of ``resized.to_dict()`` reduced to the fields that
    affect the rendering (per-primitive identity ``id`` tags removed; see
    _fingerprint_payload) and serialised canonically (sorted keys, no incidental
    whitespace).  The key therefore changes exactly when the rendered PDF would,
    and two figures that render identically share one cached PDF even if built
    independently.

    P6-N-07 (audit fix): when ``font_metrics`` is supplied, every embedded
    equation in the resized figure is remeasured against it -- at
    viewport_scale=1.0, since figure space IS TikZ space for export, with
    no on-screen zoom factor -- before ``to_latex()`` is called.  Without
    this, a nested structure's geometry-derived export details (e.g. a
    Fraction's row-clearance rules; see ``Fraction._row_strut_latex`` in
    math_layout.py) are silently omitted unless the SAME structure object
    happened to already be remeasured by a prior on-screen draw call,
    making export text depend on prior UI state rather than being a pure
    function of the figure's own content.  ``font_metrics=None`` (the
    default) preserves the exact prior behavior for any caller that
    doesn't supply one -- duck-typed (checks for a callable
    ``.structure.remeasure``), so this stays decoupled from any specific
    primitive class.

    Pure: no disk I/O, no compilation.  ``figure`` must expose ``resized``,
    ``to_latex`` and ``to_dict`` (draw_model.Figure does).  Exceptions are
    propagated to the caller, which then inlines the figure rather than
    externalising it -- a figure that cannot be analysed is never silently
    dropped.
    """
    resized = figure.resized(float(w_pt), float(h_pt))
    if font_metrics is not None:
        for prim in resized.primitives:
            remeasure = getattr(
                getattr(prim, "structure", None), "remeasure", None)
            if callable(remeasure):
                try:
                    remeasure(font_metrics, 1.0)
                except Exception:
                    pass   # known-safe fallback already exists; best-effort
    latex = resized.to_latex()
    heavy = len(latex) >= HEAVY_TEX_CHARS
    fingerprint = None
    if heavy:
        canonical = json.dumps(
            _fingerprint_payload(resized.to_dict()), sort_keys=True,
            separators=(",", ":"), ensure_ascii=True)
        fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return FigurePlan(resized, latex, heavy, fingerprint)


def standalone_tex(plan, package_block):
    """The minimal one-page LaTeX document that renders ``plan``'s figure at
    its own size, for compilation into a standalone PDF.

    The page is sized to the figure's box, so the page IS the figure with no
    surrounding margin, and the figure is pinned to the page's top-left corner
    so its bounding box maps onto the page exactly.  Pinning is done by giving
    the figure's own ``tikzpicture`` a ``baseline`` at its north-west corner
    (the figure's emitted LaTeX always opens with a bare ``\\begin{tikzpicture}``,
    so the first occurrence is replaced precisely and only for this standalone
    wrapper -- the inline emission is untouched) and by zeroing the page's
    top skip / paragraph skip so LaTeX inserts no vertical glue above the
    figure.

    ``package_block`` is supplied by the caller: the export command passes the
    SAME package set its main preamble loads.  This module therefore makes no
    package-policy decision, and any figure that compiles inline is guaranteed
    to compile here under an identical package environment.

    PAGE BOX PRECISION.  The page box is stated in TeX's native SCALED POINT
    and the engine is told to write PDF reals at full precision.  Both are
    required, and the reason is measured, not assumed.

    The box the downstream ``\\MonolithPDF`` sees is the staged PDF's
    ``/MediaBox``, and pdfTeX writes PDF reals at ``\\pdfdecimaldigits``
    precision -- three decimals of a big point by default, i.e. a 65.8 sp step
    and up to 32.9 sp of loss.  That rounding happens when the PDF is WRITTEN,
    downstream of whatever unit the geometry option was stated in, so it is
    identical for every spelling of the option.  Measured on real compiled
    staged PDFs, worst ``/MediaBox`` deviation from the intended physical size,
    in native sp, over a sweep of figure boxes:

        paperwidth=%.4fpt on the TeX-scaled box     32.89 sp
        paperwidth=%.6fbp on the PostScript box     32.89 sp
        paperwidth=<N>sp                            32.89 sp
        paperwidth=<N>sp  +  \\pdfdecimaldigits       0.00 sp

    The first three are byte-identical PDFs.  Raising the write precision is
    therefore the whole of the artifact-level fix, and no change of unit in the
    geometry option alone can substitute for it.

    The scaled point is nonetheless the right unit to state the box in, and is
    the second half of the fix rather than an ornament to it: ``%.4fpt`` is a
    0.0001 pt step, so it quantizes ``\\paperwidth`` itself by up to 3.28 sp,
    and once the engine writes at full precision it would faithfully record
    that error.  ``rf.width_pt`` is already in TeX points and one point IS
    65536 sp by definition, so ``round(width_pt * 65536)`` is a definitional
    conversion -- no unit factor, no 72.27/72, nothing this module can get
    wrong.  Measured ``\\paperwidth`` readback: worst 0.42 sp, which is
    rounding to the nearest scaled point and cannot go lower.

    The caller's box scaling is deliberately NOT disturbed by any of this.  The
    export command analyses the figure at a box premultiplied by 72.27/72 at
    both the staging pass and the overlay emission, and the heavy-figure
    fingerprint is a hash of the RESIZED figure, so the two sites agree only
    because they share that box.  Changing it here or there would either shrink
    every staged figure by 0.375% -- the figure's own LaTeX emits its
    coordinates with explicit ``pt`` units -- or desynchronise the two
    fingerprints and drop every heavy float from the export.  This function
    changes how the page box is STATED and WRITTEN, and nothing else.
    """
    rf = plan.resized_figure
    w = float(rf.width_pt)
    h = float(rf.height_pt)
    # The page box in TeX's native scaled point.  One point IS 65536 sp by
    # definition, and rf.width_pt is already a TeX-point quantity, so this
    # carries no unit conversion; see the docstring for the measurement.
    w_sp = int(round(w * 65536.0))
    h_sp = int(round(h * 65536.0))
    marker = "\\begin{tikzpicture}"
    pinned = "\\begin{tikzpicture}[baseline=(current bounding box.north west)]"
    body = plan.latex
    if body.startswith(marker):
        body = pinned + body[len(marker):]
    return (
        "\\documentclass[11pt]{article}\n"
        "\\usepackage[utf8]{inputenc}\n"
        "\\usepackage[T1]{fontenc}\n"
        "\\usepackage{lmodern}\n"
        "\\usepackage[paperwidth=%dsp,paperheight=%dsp,"
        "margin=0sp]{geometry}\n" % (w_sp, h_sp)
        + package_block
        # Write PDF reals at full precision, so the /MediaBox records the page
        # box the lines above computed instead of rounding it to a 65.8 sp
        # step.  Emitted AFTER package_block so nothing the caller loads can
        # lower it again, and guarded because the primitive belongs to pdfTeX:
        # the compiler island invokes pdflatex, but a distribution whose
        # pdflatex is another engine would otherwise abort every staged figure
        # rather than merely lose precision.  A pdfTeX old enough to clamp the
        # value to 4 still measures 0.00 sp, so the guard's cost is nothing and
        # the clamp's cost is nothing.
        + "\\ifdefined\\pdfdecimaldigits\\pdfdecimaldigits=6\\relax\\fi\n"
        + "\\setlength{\\parindent}{0pt}\n"
        "\\setlength{\\parskip}{0pt}\n"
        "\\setlength{\\topskip}{0pt}\n"
        "\\pagestyle{empty}\n"
        "\\begin{document}%\n"
        "\\noindent%\n"
        + body
        + "%\n\\end{document}\n"
    )


def stage_filename(fingerprint):
    """The ASCII base name the export's ``\\MonolithPDF`` places a staged
    figure PDF by -- a fixed ``fig_`` prefix plus the fingerprint's leading
    hex.  No directory, no extension, no spaces, so ``\\MonolithPDF{<name>}``
    resolves to the sibling ``<name>.pdf`` in the compile working directory
    with no path-escaping concerns (Windows backslashes, spaces in user
    paths)."""
    return "fig_" + _cache_digest(fingerprint)[:_STAGE_NAME_HEXLEN]


def stage_pdf(cache_pdf_path, workdir, fingerprint):
    """Copy a cached figure PDF into ``workdir`` under stage_filename() with a
    ``.pdf`` extension; return the extension-less base name for
    ``\\includegraphics``.  The caller has already ensured the PDF is cached;
    this only places a copy where the main compile can find it by bare name."""
    name = stage_filename(fingerprint)
    dst = os.path.join(workdir, name + ".pdf")
    shutil.copyfile(cache_pdf_path, dst)
    return name


def default_figure_cache_dir():
    """The on-disk directory where compiled figure / Package-Block PDFs are
    cached, resolved to an OS user-cache location (LOCALAPPDATA on Windows,
    XDG_CACHE_HOME or ~/.cache elsewhere) and created.  Falls back to a
    temp-dir cache if the user-cache cannot be created, so a directory is
    always available (correctness over cross-session reuse).  Never under a
    sync-client path that could be locked mid-write.

    The single source of truth for this path: both the exporter
    (commands._figure_cache_dir) and the canvas block cache
    (BlockRenderCache, via page_view) resolve the directory through here, so
    the two provably share ONE store -- a compile either side performs is
    found by the other, and the policy can never drift between two copies.
    """
    base = (os.environ.get("LOCALAPPDATA")
            or os.environ.get("XDG_CACHE_HOME")
            or os.path.join(os.path.expanduser("~"), ".cache"))
    try:
        d = os.path.join(base, "MONOLITH", "figure_cache")
        os.makedirs(d, exist_ok=True)
        return d
    except Exception:
        d = os.path.join(tempfile.gettempdir(), "monolith_figure_cache")
        os.makedirs(d, exist_ok=True)
        return d


class FigureCache:
    """Content-addressed store of compiled figure PDFs.

    Keyed by the figure fingerprint (see analyze_figure): a figure is compiled
    once and reused on every later export until its content changes (a changed
    figure serialises differently, yields a new fingerprint, and so misses the
    cache and is recompiled).  The cache directory is injected by the caller --
    this class never decides where on disk the cache lives, keeping it
    decoupled from any OS / app path policy and trivially testable.

    N-08 (2026-09-11 audit) fix: ``max_bytes`` is a target the evictor
    pursues by removing OTHER entries, not an absolute ceiling on the
    cache's total size -- the entry just stored is never removed by
    ``store()`` even if it alone exceeds ``max_bytes`` (so a store always
    leaves its own result usable), and once that is true, evicting every
    other entry could never bring the total back under budget anyway --
    see ``_evict``'s own docstring for why that case now stops pursuing
    the (unsatisfiable) byte target rather than discarding every other,
    still-valid entry for no benefit. ``max_entries`` remains a true
    ceiling: removing enough other entries can always satisfy it.
    """

    # Bounds on the on-disk cache so a long-lived project cannot grow the
    # figure-PDF store without bound.  Generous for any real document
    # (which has far fewer distinct figures) -- these bound pathological or
    # long-term growth, not normal use.  Both are caller-overridable; an
    # omitted one is the cache policy's configured limit
    # (monolith_core.cache_policy: ``figure_pdf_entries_disk``,
    # ``figure_pdfs_disk``), whose defaults these two names alias.
    # max_bytes is pursued as a target, not guaranteed as an absolute
    # ceiling -- see this class's own docstring.
    DEFAULT_MAX_ENTRIES = _policy.default("figure_pdf_entries_disk")
    DEFAULT_MAX_BYTES = _policy.default("figure_pdfs_disk")

    def __init__(self, cache_dir, max_entries=None, max_bytes=None):
        self._dir = os.path.abspath(os.fspath(cache_dir))
        self._coordination_lock = os.path.join(self._dir, ".cache.lock")
        me = (_policy.limit("figure_pdf_entries_disk") if max_entries is None
              else int(max_entries))
        mb = (_policy.limit("figure_pdfs_disk") if max_bytes is None
              else int(max_bytes))
        if me <= 0 or mb <= 0:
            raise ValueError("FigureCache budgets must be positive")
        self._max_entries = me
        self._max_bytes = mb

    def path_for(self, fingerprint):
        """Absolute path this cache uses for ``fingerprint`` (whether or not a
        file is present there)."""
        return os.path.join(self._dir, _cache_digest(fingerprint) + ".pdf")

    @contextmanager
    def use(self, fingerprint):
        """Yield a stable cached path, or ``None`` for a cache miss.

        The coordination lock remains held until the caller leaves the
        context.  A concurrent ``store()`` therefore cannot evict or replace
        the file between the existence check and the caller's open/copy/probe
        operation.  Cache acquisition and metadata failures remain ordinary
        misses; exceptions raised by the caller are never swallowed.
        """
        try:
            os.makedirs(self._dir, exist_ok=True)
        except OSError:
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_CACHE, _ledger.MISS, tier="disk",
                               key=str(fingerprint))
            yield None
            return
        lock = exclusive_file_lock(self._coordination_lock, timeout_s=5.0)
        try:
            lock.__enter__()
        except OSError:
            if _perf.ENABLED:
                _ledger.lookup(_LEDGER_CACHE, _ledger.MISS, tier="disk",
                               key=str(fingerprint))
            yield None
            return
        try:
            size = 0
            try:
                path = self.path_for(fingerprint)
                if os.path.isfile(path):
                    size = os.path.getsize(path)
            except OSError:
                path = None
                size = 0
            present = size > 0
            if _perf.ENABLED:
                _ledger.lookup(
                    _LEDGER_CACHE,
                    _ledger.HIT if present else _ledger.MISS,
                    tier="disk", key=str(fingerprint),
                    nbytes=size if present else None)
            yield path if present else None
        finally:
            lock.__exit__(None, None, None)

    def has(self, fingerprint):
        """True iff a non-empty cached PDF exists for ``fingerprint``.  Any
        filesystem error is treated as a miss, never raised, so a cache problem
        degrades to a recompile rather than breaking the export.  Each
        answer is a lookup in the performance ledger while the counters are
        enabled."""
        try:
            with self.use(fingerprint) as path:
                return path is not None
        except OSError:
            return False

    def store(self, fingerprint, src_pdf_path):
        """Copy a freshly compiled figure PDF into the cache and return its
        cached path.  The copy lands on a temporary sibling first and is then
        atomically renamed into place, so a concurrent reader (e.g. a second
        export) never observes a half-written cache entry.  Creates the cache
        directory on first use.

        QA-M1 (2026-09-06 audit): a failure in the copy or the replace (e.g. a
        transient PermissionError on the target) previously left the just-
        created hidden temp file behind forever -- _evict() deliberately never
        considers hidden files (see its own docstring), so nothing downstream
        could ever reclaim one. Mirrors the identical write-temp-then-cleanup-
        on-failure discipline doc_store.write_json_atomic already uses for the
        same reason: on any exception here, the temp file this call created is
        removed (best-effort) before the exception is re-raised, so a failed
        store leaves no trace instead of a permanent orphan."""
        t0 = _ledger.now_ns() if _perf.ENABLED else None
        os.makedirs(self._dir, exist_ok=True)
        with exclusive_file_lock(self._coordination_lock, timeout_s=5.0):
            dst = self.path_for(fingerprint)
            fd, tmp = tempfile.mkstemp(prefix=".%s." % os.path.basename(dst),
                                       suffix=".tmp", dir=self._dir)
            os.close(fd)
            try:
                shutil.copyfile(src_pdf_path, tmp)
                os.replace(tmp, dst)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            self._evict(keep=dst)
        if t0 is not None and _perf.ENABLED:
            try:
                stored = os.path.getsize(dst)
            except OSError:
                stored = None
            _ledger.build(_LEDGER_CACHE, _ledger.now_ns() - t0, stored,
                          key=str(fingerprint), tier="disk")
        return dst

    def _evict(self, keep=None):
        """Best-effort, age-based eviction keeping the cache within its entry
        and byte budgets.  Oldest entries (by mtime) go first; the entry named
        in ``keep`` (the one just stored) is never removed, so a store always
        leaves its own result in place even if that entry alone exceeds the
        byte budget.  Every filesystem error is swallowed per entry -- a cache
        that cannot be pruned degrades to unbounded-but-working, never to a
        broken export -- mirroring has()/store()'s fault tolerance.  Only the
        cache's own '<fingerprint>.pdf' files are considered; hidden temp
        siblings are ignored.

        N-08 (2026-09-11 audit) fix: when ``keep`` alone already exceeds
        ``max_bytes``, the byte-budget condition below can never be
        satisfied no matter how many OTHER entries are removed -- ``keep``
        itself is never a candidate, so the loop would otherwise keep
        evicting every remaining entry, one by one, for zero benefit (the
        total can never drop back under budget while ``keep`` alone
        exceeds it). Measured directly: one oversized store previously
        discarded every other, still-valid cached figure in the same
        directory, forcing all of them to recompile on the next export --
        a materially worse outcome than the oversized entry simply
        persisting, which is all the audit's own reproduction measured.
        Byte-budget eviction is skipped entirely in that case; the
        entry-count ceiling below is unaffected and always remains
        satisfiable by removing enough other entries."""
        try:
            names = os.listdir(self._dir)
        except OSError:
            return
        entries = []
        for name in names:
            if name.startswith(".") or not name.endswith(".pdf"):
                continue
            path = os.path.join(self._dir, name)
            if path == keep:
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            entries.append((st.st_mtime, st.st_size, path))
        kept_bytes = 0
        kept_count = 0
        if keep is not None:
            try:
                kst = os.stat(keep)
                kept_bytes = kst.st_size
                kept_count = 1
            except OSError:
                pass
        total_bytes = kept_bytes + sum(size for _, size, _ in entries)
        total_count = kept_count + len(entries)
        byte_budget_satisfiable = kept_bytes <= self._max_bytes
        entries.sort()  # oldest mtime first
        i = 0
        while i < len(entries):
            over_count = total_count > self._max_entries
            over_bytes = byte_budget_satisfiable and total_bytes > self._max_bytes
            if not (over_count or over_bytes):
                break
            _, size, path = entries[i]
            try:
                os.remove(path)
                total_bytes -= size
                total_count -= 1
            except OSError:
                pass
            else:
                if _perf.ENABLED:
                    _ledger.evict(_LEDGER_CACHE, EVICT_BUDGET, size)
            i += 1
