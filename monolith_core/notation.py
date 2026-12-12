"""
monolith_core.notation -- notation-consistency lint (Greek variant pairs).

Pure stdlib + monolith_core.symbols: no PySide6, no document-model import, no
side effects.  It catches the one notation inconsistency that is *provable* and
carries zero false-positive risk: a document that uses BOTH a Greek letter and
its variant glyph form for the SAME letter -- e.g. ``ε`` (U+03B5) in one place
and ``ϵ`` (U+03F5, the lunate-epsilon SYMBOL form) in another.  These are the
same letter; the difference is purely the glyph, and standard practice is to
pick one.  Mixing them is almost always accidental and is nearly impossible to
catch by eye, which is exactly what makes a lint worth it.

Deliberately NARROW.  Pairs whose two characters can mean DIFFERENT things --
``×``/``·`` (cross vs dot product), ``…``/``⋯`` (baseline vs centred ellipsis),
a plain ``R`` vs ``ℝ`` -- are NOT included, because flagging them would
manufacture false positives in the one phase whose entire point is trust.  Every
pair here is a same-letter glyph variant with no semantic distinction, so a flag
is always a real inconsistency.

The seven variant forms are the "Variant Greek" category of
``monolith_core.symbols.CATEGORIES`` (the symbol-palette vocabulary) MINUS final
sigma (``ς``, U+03C2) -- ``_selftest``'s drift guard asserts exactly that
relationship and fails loudly if the palette or this table drifts apart from it
any other way.  Final sigma is deliberately excluded (P2-N-13, 2026-09-12 audit
fix): unlike the other seven pairs, sigma and final sigma are POSITION-DEPENDENT
orthographic forms -- Greek orthography REQUIRES final sigma at the end of a
word and medial sigma everywhere else, so an ordinary correctly-spelled word
(e.g. ``κόσμος``, one medial ``σ`` and one final ``ς``) legitimately uses both.
That is a semantic (position) distinction this lint's own "no semantic
distinction" criterion above excludes, exactly like ``×``/``·`` -- flagging it
would manufacture a false positive recommending an actual misspelling, not catch
a real inconsistency.  The palette still lists final sigma under "Variant
Greek" for INSERTION purposes (a UI/vocabulary concern this lint does not
share), so it is not removed there -- only excluded from this consistency
check.

Input is plain data so the module is unit-testable with no glyph objects or
display:

  pages_glyphs
      a list, one entry per page, of ``(glyph_idx, chars, is_math)`` tuples --
      one per top-level glyph.  A plain text glyph contributes its single
      character; a math atom contributes EVERY character inside its structure
      (so Greek buried in a fraction or root is covered), anchored to the whole
      atom; citations / figures / tables contribute nothing.  The caller does
      the extraction; this module stays free of the document model.

Output is a list of ``NotationFinding`` in document order (page, then glyph
index), each anchored to the single offending glyph so it rides the same canvas
overlay / panel the compiler-diagnostics feature uses.  Run the self-test with
``python -m monolith_core.notation``.
"""

from monolith_core.symbols import CATEGORIES

# Severity ranks shared with the findings panel's sort (error < warning < info).
# Every notation finding is a warning: a real inconsistency worth attention, but
# not a compile error.
_SEVERITY_RANK = {"error": 0, "warning": 1, "info": 2}

# (variant_char, base_char, human_name).  variant is the glyph-variant SYMBOL
# form; base is the ordinary letter.  Both are insertable from the symbol palette
# (Variant Greek vs Greek lowercase / uppercase), so a document can mix them.
# Transcribed against the confirmed Unicode code points; the self-test pins the
# variant column to the palette's Variant Greek category, minus final sigma
# (excluded -- see the module docstring and _selftest's drift guard for why),
# so this can never drift any other way.
_VARIANT_GROUPS = (
    ("\u03f5", "\u03b5", "epsilon"),         # ϵ -> ε
    ("\u03d1", "\u03b8", "theta"),           # ϑ -> θ
    ("\u03d6", "\u03c0", "pi"),              # ϖ -> π
    ("\u03f1", "\u03c1", "rho"),             # ϱ -> ρ
    ("\u03d5", "\u03c6", "phi"),             # ϕ -> φ
    ("\u03f0", "\u03ba", "kappa"),           # ϰ -> κ
    ("\u03f4", "\u0398", "capital theta"),   # ϴ -> Θ
)

# Flat set of every character that participates in some group, so the tally pass
# can cheaply ignore everything else.
_ALL_FORMS = frozenset(
    c for (v, b, _n) in _VARIANT_GROUPS for c in (v, b))


class NotationFinding:
    """One flagged occurrence of the non-preferred form of a Greek letter.

    The attribute surface intentionally matches what the findings panel and the
    canvas overlay consume (``severity`` / ``message`` / ``page_idx`` /
    ``glyph_idxs`` / ``anchored`` / ``severity_rank``), so the existing display
    machinery shows it with no special-casing.  ``glyph_idxs`` is the single
    offending glyph; ``char`` is the form found here; ``preferred`` is the form
    used elsewhere."""

    __slots__ = ("severity", "message", "page_idx", "glyph_idxs",
                 "char", "preferred")

    def __init__(self, severity, message, page_idx, glyph_idxs,
                 char, preferred):
        self.severity = severity
        self.message = message
        self.page_idx = page_idx
        self.glyph_idxs = glyph_idxs
        self.char = char
        self.preferred = preferred

    @property
    def anchored(self):
        """True when this finding has a canvas position to jump to (always true
        for a notation finding -- it is anchored to a real glyph)."""
        return self.page_idx is not None and bool(self.glyph_idxs)

    def severity_rank(self):
        return _SEVERITY_RANK.get(self.severity, 3)

    def __repr__(self):
        return ("NotationFinding(%r->%r, page_idx=%r, glyph_idxs=%r)"
                % (self.char, self.preferred, self.page_idx, self.glyph_idxs))


def scan(pages_glyphs):
    """Scan the document for mixed Greek variant forms, across BOTH plain text
    and the characters inside math expressions.

    ``pages_glyphs`` is a list, one entry per page, of
    ``(glyph_idx, chars, is_math)`` tuples -- one per top-level glyph, table
    cell group, or floating object's content:

      * a plain text glyph contributes its single character, ``is_math=False``;
      * a math atom contributes EVERY character inside its structure (at any
        nesting depth), ``is_math=True`` -- anchored to the whole atom, since the
        canvas underline targets the top-level glyph, not a sub-character;
      * a table's cells and a text box's label/body contribute their own
        characters the same way, anchored to that container's own top-level
        glyph index when it has one;
      * everything else (citations, figures) contributes nothing.

    ``glyph_idx`` is ``None`` for content with no such position -- P2-N-14
    (2026-09-12 audit fix): a floating object (``Page.floats``, a list
    parallel to ``Page.glyphs``, not reachable by any index into it) can
    still contribute characters to the tally and still be flagged, but the
    resulting finding has no source glyph to anchor to.  Its
    ``NotationFinding.glyph_idxs`` is then the empty tuple, so
    ``.anchored`` correctly reports False -- the SAME mechanism the
    findings panel already uses for a diagnostic with no source location
    (it lists the finding and shows "no source location for this item" on
    click, rather than dropping it or attempting a misleading jump).

    For each (variant, base) pair the whole-document occurrence counts decide the
    intended form (majority; ties resolve to the base letter); then every
    top-level glyph that CONTAINS the other form is flagged once for that letter.
    A pair with only one form present -- or neither -- is consistent and yields
    nothing.  Returns the findings in document order (page, then glyph index,
    with unanchored findings ordered after every anchored one on the same
    page, since they have no glyph index to order by)."""
    # 1. Whole-document tally of each participating character.
    tally = {}
    for page in (pages_glyphs or []):
        for entry in (page or []):
            _gidx, chars, _is_math = entry
            for ch in (chars or ()):
                if ch in _ALL_FORMS:
                    tally[ch] = tally.get(ch, 0) + 1

    # 2. Per group: inconsistent only when BOTH forms appear. Decide the
    #    non-preferred form (the minority; tie -> the variant, since the base
    #    letter is the conventional default).
    nonpreferred = {}   # variant_char-or-base_char -> (preferred, desc)
    for (variant, base, name) in _VARIANT_GROUPS:
        v = tally.get(variant, 0)
        b = tally.get(base, 0)
        if v == 0 or b == 0:
            continue
        if b >= v:
            nonpreferred[variant] = (base, "variant " + name)
        else:
            nonpreferred[base] = (variant, name)
    if not nonpreferred:
        return []

    # 3. Flag every top-level glyph that contains a non-preferred form (once per
    #    letter, so a math atom with several offending characters is flagged
    #    once per letter, not once per character).
    findings = []
    for page_idx, page in enumerate(pages_glyphs or []):
        for entry in (page or []):
            gidx, chars, is_math = entry
            present = set(chars or ())
            for odd_char in sorted(present & set(nonpreferred)):
                preferred, desc = nonpreferred[odd_char]
                where = "in a math expression here" if is_math else "here"
                msg = ("'%s' (%s) %s; '%s' is used elsewhere in the document "
                       "\u2014 possible inconsistency."
                       % (odd_char, desc, where, preferred))
                glyph_idxs = (gidx,) if gidx is not None else ()
                findings.append(NotationFinding(
                    "warning", msg, page_idx, glyph_idxs, odd_char, preferred))
    findings.sort(key=lambda f: (
        f.page_idx, f.glyph_idxs[0] if f.glyph_idxs else float("inf")))
    return findings


def counts(findings):
    """Tally findings by severity into ``(errors, warnings, infos)`` for a panel
    header / status line (notation findings are all warnings, but the shape
    matches the diagnostics counter for a uniform caller)."""
    e = w = i = 0
    for f in (findings or []):
        if f.severity == "error":
            e += 1
        elif f.severity == "warning":
            w += 1
        elif f.severity == "info":
            i += 1
    return (e, w, i)


# ----------------------------------------------------------------------------
# Headless self-test:  python -m monolith_core.notation
# ----------------------------------------------------------------------------

def _variant_greek_set():
    for (cat_name, chars) in CATEGORIES:
        if cat_name == "Variant Greek":
            return set(chars)
    return set()


def _selftest():
    # Drift guard: every variant in our table must be exactly a palette
    # "Variant Greek" character EXCEPT final sigma (P2-N-13, 2026-09-12 audit
    # fix -- see the module docstring for why sigma is deliberately excluded
    # from this consistency lint despite living in that palette category for
    # insertion purposes).  Still fails loudly on any OTHER mismatch, so the
    # lint can never flag a form the editor cannot insert, and a palette
    # change is caught here, not in production.
    _sigma_final = "\u03c2"   # ς
    palette_variants = _variant_greek_set()
    assert palette_variants, "Variant Greek category missing from symbols"
    assert _sigma_final in palette_variants, (
        "expected final sigma in the palette's Variant Greek category; "
        "update this guard if the palette changed")
    table_variants = {v for (v, _b, _n) in _VARIANT_GROUPS}
    expected = palette_variants - {_sigma_final}
    assert table_variants == expected, (
        "variant table drifted from palette (excluding sigma, deliberately "
        "omitted): %r vs %r" % (sorted(table_variants), sorted(expected)))

    eps = "\u03b5"   # ε
    veps = "\u03f5"  # ϵ
    phi = "\u03c6"   # φ
    vphi = "\u03d5"  # ϕ

    def T(idx, ch):
        return (idx, (ch,), False)        # a plain text glyph

    def M(idx, chars):
        return (idx, tuple(chars), True)  # a math atom holding `chars`

    # Mixed epsilon in TEXT: majority ε (3) vs minority ϵ (1) -> flag the ϵ.
    pages = [
        [T(0, eps), T(1, "x"), T(2, veps), T(3, eps)],
        [T(0, eps), T(1, "y")],
    ]
    f = scan(pages)
    assert len(f) == 1, f
    assert f[0].char == veps and f[0].preferred == eps, f
    assert f[0].page_idx == 0 and f[0].glyph_idxs == (2,), f
    assert f[0].severity == "warning" and f[0].anchored, f

    # Mixed epsilon where the minority is INSIDE a math atom: ε x3 in text, one
    # ϵ buried in a fraction -> flag the whole atom, message says 'math'.
    pages = [[T(0, eps), T(1, eps), T(2, eps), M(3, [veps, "2"])]]
    f = scan(pages)
    assert len(f) == 1 and f[0].char == veps and f[0].glyph_idxs == (3,), f
    assert "math expression" in f[0].message, f[0].message

    # A math atom containing BOTH ε and ϵ, with ε the majority overall: the atom
    # is flagged ONCE for ϵ (not once per character).
    pages = [[T(0, eps), T(1, eps), M(2, [eps, veps, veps])]]
    f = scan(pages)
    assert len(f) == 1 and f[0].glyph_idxs == (2,) and f[0].char == veps, f

    # Consistent (only ε) -> nothing; consistent (only ϵ) -> nothing.
    assert scan([[T(0, eps), M(1, [eps])]]) == []
    assert scan([[T(0, veps), M(1, [veps])]]) == []

    # Tie (1 ε, 1 ϵ) -> base wins, the variant ϵ is flagged.
    f = scan([[T(0, eps), T(1, veps)]])
    assert len(f) == 1 and f[0].char == veps and f[0].preferred == eps, f

    # Variant in the majority (3 ϵ vs 1 ε) -> the lone base ε is flagged.
    f = scan([[T(0, veps), T(1, veps), T(2, veps), T(3, eps)]])
    assert len(f) == 1 and f[0].char == eps and f[0].preferred == veps, f

    # Two independent letters mixed at once -> one finding each, doc order.
    pages = [
        [T(0, eps), T(1, veps)],            # epsilon tie -> flag ϵ at p0 g1
        [T(0, phi), T(1, phi), M(2, [vphi])],  # phi majority -> flag ϕ atom p1 g2
    ]
    f = scan(pages)
    assert len(f) == 2, f
    assert (f[0].page_idx, f[0].glyph_idxs) == (0, (1,)), f
    assert (f[1].page_idx, f[1].glyph_idxs) == (1, (2,)), f
    assert counts(f) == (0, 2, 0), counts(f)

    # P2-N-13 (2026-09-12 audit fix): an ordinary, correctly-spelled Greek
    # word using both sigma forms in their required positions -- kappa,
    # omicron-with-tonos, medial sigma, mu, omicron, final sigma
    # (kappa-omicron-sigma-mu-omicron-sigma, "kosmos") -- produces NO
    # finding.  This is the audit's own reproduction: sigma is no longer in
    # the variant table at all, so it is never tallied or flagged.
    kosmos = ("\u03ba", "\u03cc", "\u03c3", "\u03bc", "\u03bf", "\u03c2")
    assert scan([[T(i, ch) for i, ch in enumerate(kosmos)]]) == []

    # Isolated-symbol controls: a lone sigma (either form), or both forms
    # together with nothing else, participate in no group at all now and
    # are silently ignored -- matching every other single/no-participant
    # control above.
    assert scan([[T(0, "\u03c2")]]) == []
    assert scan([[T(0, "\u03c3")]]) == []
    assert scan([[T(0, "\u03c3"), T(1, "\u03c2")]]) == []

    # Punctuation and a combining mark interleaved with a genuine
    # epsilon/lunate-epsilon mixture: neither participates in any variant
    # group, so they are silently skipped and the real finding is
    # unaffected -- the intended consistency check still works.
    greek_question_mark = "\u037e"   # ; (Greek question mark)
    combining_acute = "\u0301"       # combining acute accent
    f = scan([[T(0, eps), T(1, greek_question_mark),
               T(2, combining_acute), T(3, veps)]])
    assert len(f) == 1 and f[0].char == veps and f[0].preferred == eps, f

    # Non-Greek text and the math sentinel are ignored entirely.
    assert scan([[T(0, "a"), T(1, "b"), T(2, "="), M(3, ["\u2588", "1"])]]) == []

    # Empty / None inputs are safe.
    assert scan([]) == []
    assert scan(None) == []
    assert scan([[], None]) == []

    print("notation selftest: all checks passed")


if __name__ == "__main__":
    _selftest()
