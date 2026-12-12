#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monolith_core.latex_package_catalog -- the single, toolkit-agnostic source of
truth for the Package / LaTeX Block dialog's curated package picker.

The picker is a CONVENIENCE layered over the block dialog's free-text package
field (WP-PB-7): a grouped dropdown that lets a user attach common packages by
name without remembering which package provides what.  The free-text field stays
the escape hatch -- any CTAN package can still be typed -- so nothing is ever
locked out by a package's absence from this list.  The menu covers the common
cases fast; the field guarantees the expert is never blocked.

WHY THIS LIVES IN CORE.  This is pure data (group name -> packages, each with an
optional tooltip) with no Qt dependency, so it belongs on the core side of the
stack -- exactly like ``monolith_core.symbols.CATEGORIES``.  The Qt dialog
(monolith_qt.latex_block_dialog) renders it into a themed submenu; a headless
gate (test_wp_pb_dropdown_catalog.py) asserts its shape and its policy invariant
without a QApplication.  One copy, one place to change a package or a group.

POLICY (build sheet 8 -- body-local only).  A Package Block compiles as its own
standalone document, so a menu package's effect is sealed inside that one block
and cannot leak into the surrounding document.  ONLY body-local packages belong
here.  Document-global / leaking families -- page/layout (``geometry``,
``fancyhdr``, ``microtype``, ``setspace``, ``parskip``, ``titlesec``,
``background``, ``draftwatermark``) and citation/reference/document-state
(``biblatex``, ``natbib``, ``hyperref``, ``cleveref``, ``cite``) -- are forbidden
here and deliberately excluded, as are compile traps (``minted`` needs
``--shell-escape`` + Pygments; ``tabu`` is unmaintained; ``icommand`` is not a
real CTAN package).  The gate pins this exclusion so it can never drift.

No Qt.  No I/O.  No import of the document model beyond the ``PackageSpec`` value
object.  Run the self-test with ``python -m monolith_core.latex_package_catalog``.
"""

from monolith_core.models import PackageSpec


# The curated set, grouped exactly as the picker presents it (build sheet 9).
# Each group is (group_label, entries); each entry is (package_name, tooltip).
# A tooltip is "" when the package needs no note.  Forty-two packages -- SIX per
# group, every one body-local, none document-global -- see the POLICY note above
# and the gate (which pins both the six-per-group balance and the exclusion).
PACKAGE_CATALOG = (
    ("Mathematics & symbols", (
        ("amsmath", ""),
        ("amssymb", ""),
        ("mathtools", ""),
        ("amsthm", ""),
        ("bm", ""),
        ("cancel", ""),
    )),
    ("Graphics, plots & diagrams", (
        ("tikz", ""),
        ("pgfplots", ""),
        ("graphicx", ""),
        ("subcaption", ""),
        ("tikz-cd", ""),
        ("adjustbox", ""),
    )),
    ("Physics / chemistry / units", (
        ("siunitx", ""),
        ("mhchem", ""),
        ("braket", ""),
        ("upgreek", ""),
        ("tensor", ""),
        ("esvect", ""),
    )),
    ("Tables", (
        ("booktabs", ""),
        ("tabularx", ""),
        ("array", ""),
        ("multirow", ""),
        ("makecell", ""),
        ("dcolumn", ""),
    )),
    ("Code & algorithms", (
        ("listings", ""),
        ("algorithm2e", ""),
        ("algpseudocode", ""),
        ("fancyvrb", ""),
        ("verbatim", ""),
        ("alltt", ""),
    )),
    ("Colour & boxes", (
        ("xcolor", ""),
        ("colortbl", ""),
        ("tcolorbox", ""),
        ("mdframed", ""),
        ("framed", ""),
        ("soul", ""),
    )),
    ("Specialists", (
        ("physics", "Redefines \\div (\u00f7 \u2192 divergence operator) "
                    "inside this block only."),
        ("circuitikz", ""),
        ("chemfig", ""),
        ("chemmacros", ""),
        ("tikz-3dplot", ""),
        ("bytefield", ""),
    )),
)


def catalog_names():
    """Every package name on the menu, in menu order, as a tuple.  The order is
    stable (group order, then within-group order) so a caller can rely on it."""
    names = []
    for _group_label, entries in PACKAGE_CATALOG:
        for name, _tooltip in entries:
            names.append(name)
    return tuple(names)


# All curated package names as a frozenset, for fast membership tests and for the
# gate's policy assertions (no forbidden / leaking family may appear here).
CATALOG_PACKAGE_NAMES = frozenset(catalog_names())


def with_package_added(packages, name):
    """Return ``packages`` (a tuple of :class:`PackageSpec`) with ``name``
    appended as a bare :class:`PackageSpec`, UNLESS a spec of that name is
    already present -- in which case ``packages`` is returned unchanged.

    Dedup is by package NAME, not by whole spec: if the user has already declared
    ``siunitx`` with options, choosing ``siunitx`` from the menu is a no-op that
    PRESERVES those options rather than clobbering them with a bare spec.  This is
    the pure core of the picker's "add a curated package to the free-text field"
    action (the dialog renders the result back into the field via
    ``_format_packages``), kept Qt-free so it is unit-testable headlessly.

    Defensive: a non-tuple/list ``packages`` is treated as empty; a blank or
    non-string ``name`` yields ``packages`` unchanged (nothing sensible to add).
    Always returns a tuple.

    LQ-03 (Phase 2 audit): a non-string, non-None ``name`` used to fall
    through to ``str(name).strip()`` here despite this docstring's own
    "non-string name yields packages unchanged" promise. For most types
    (``int``, ``list``, ``float``, a ``tuple``) the stringified form fails
    ``PackageSpec``'s own name pattern, so this call raised ``ValueError``
    instead of returning unchanged; for ``bool`` specifically, ``str(True)
    == "True"`` happens to MATCH that pattern, so it silently added a
    package literally named "True" -- confirmed directly across all of
    these types. Checking ``isinstance(name, str)`` before any coercion
    restores the documented contract for every non-string type uniformly,
    coercing or raising for none of them. ``PackageSpec.__init__``'s own
    separate, deliberately permissive coercion (for salvaging a malformed
    saved value at load time, a different layer with a different
    documented purpose) is unrelated and untouched.
    """
    if not isinstance(packages, (list, tuple)):
        base = ()
    else:
        base = tuple(packages)
    if not isinstance(name, str):
        return base
    nm = name.strip()
    if not nm:
        return base
    for spec in base:
        if getattr(spec, "name", None) == nm:
            return base
    return base + (PackageSpec(nm),)


# ---------------------------------------------------------------------------
# Self-test -- pure data / pure logic, no Qt, no I/O.
#   python -m monolith_core.latex_package_catalog
# ---------------------------------------------------------------------------
def _selftest():
    # Structure: seven groups, SIX packages each (42 total), every name unique.
    assert len(PACKAGE_CATALOG) == 7, len(PACKAGE_CATALOG)
    for group_label, entries in PACKAGE_CATALOG:
        assert len(entries) == 6, (group_label, len(entries))
    names = catalog_names()
    assert len(names) == 42, len(names)
    assert len(set(names)) == 42, "duplicate package name in the catalog"
    assert CATALOG_PACKAGE_NAMES == set(names)

    # Every entry is a (str name, str tooltip) pair with a non-empty name.
    for group_label, entries in PACKAGE_CATALOG:
        assert isinstance(group_label, str) and group_label
        assert isinstance(entries, tuple) and entries
        for entry in entries:
            assert isinstance(entry, tuple) and len(entry) == 2, entry
            name, tooltip = entry
            assert isinstance(name, str) and name.strip(), entry
            assert isinstance(tooltip, str), entry

    # physics carries its \div tooltip; it is the only tipped entry needed.
    tips = {name: tip for _g, entries in PACKAGE_CATALOG
            for (name, tip) in entries if tip}
    assert "physics" in tips and "\\div" in tips["physics"], tips

    # with_package_added: append, dedup-by-name, option-preservation, order.
    assert with_package_added((), "amsmath") == (PackageSpec("amsmath"),)
    once = with_package_added((), "amsmath")
    assert with_package_added(once, "amsmath") == once, "duplicate not deduped"
    withopts = (PackageSpec("siunitx", ["version-2"]),)
    assert with_package_added(withopts, "siunitx") == withopts, \
        "dedup clobbered existing options"
    two = with_package_added(with_package_added((), "a"), "b")
    assert two == (PackageSpec("a"), PackageSpec("b")), two
    assert with_package_added((), "") == ()
    assert with_package_added(None, "x") == (PackageSpec("x"),)
    assert isinstance(with_package_added((), "x"), tuple)

    print("latex_package_catalog selftest: all checks passed")


if __name__ == "__main__":
    _selftest()
