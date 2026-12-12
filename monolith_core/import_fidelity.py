"""monolith_core.import_fidelity -- how complete a LaTeX project's editable
import is (import specification A9, "fidelity measurement").

When a project is imported as an editable document, the importer records, for
every element it read, exactly what became of it: an element is converted to
editable content (``exact``, ``normalized`` or ``approximated``) or it is kept
only as raw LaTeX / could not be placed (``preserved_raw``, ``unsupported``,
``invalid_source``) -- the import report's dispositions
(``import_report.DISPOSITIONS``), reconciled against every parsed node so none
is ever unaccounted for. This module reads that accounting and reports how
much of the document's **visible body content** became editable, so the import
preview can tell the user -- before they choose how to import -- how complete
the editable conversion is, and recommend "Pages as compiled" when too little
of it converted.

Why the body-content dispositions, and not a comparison with the compiled
PDF's text: a text comparison conflates a document's math and structure
density with its conversion completeness -- a faithfully converted math or
footnote-heavy document holds that content as structured atoms, not as plain
text, so it reads as "missing" against the PDF's rendered glyphs even though
nothing was lost. The dispositions do not: converted math is ``exact`` /
``approximated``, and only content genuinely kept as raw LaTeX or dropped
counts against completeness. This measure is therefore the honest one, it is
computed from the editable import alone (no reference build, no PDF), and it is
deterministic.

The measurement counts the document's body content -- the elements a reader
reads -- and leaves out what is not placed body content: bibliography database
records (an uncited entry is not a conversion failure), anchors and metadata
(labels, bookmarks, fields, comments), structural whitespace (breaks), the
structural containers themselves (counted through the content they hold), page
furniture (headers and footers) and whole fixed pages (a "Pages as compiled"
construct, never editable body). Everything a reader actually reads -- text
runs, paragraphs, headings, equations, citations, footnotes, margin notes,
code, cross-references, images, tables' cells, and the raw-LaTeX fragments the
importer could not convert -- is counted.

Qt-free and model-free: it depends only on an import's IR
(``import_ir.ImportIR``, for the node kinds and ids) and its delta's
dispositions (``import_delta.ImportDelta.dispositions``), both produced by the
import pipeline before anything is committed.
"""

from .import_report import DISPOSITIONS

# A disposition means the element became editable content, or it means the
# element was not converted (kept as raw LaTeX, unplaceable, or unreadable).
# ``omitted_by_user`` is neither -- it is a reading choice, not a fidelity
# outcome -- and takes no part in the measure. Every disposition in
# ``import_report.DISPOSITIONS`` is accounted for by exactly one of these sets
# or by that exclusion.
_CONVERTED = frozenset(("exact", "normalized", "approximated"))
_UNCONVERTED = frozenset(("preserved_raw", "unsupported", "invalid_source"))

# The IR node kinds that are NOT a reader's placed body content, and so take no
# part in the completeness measure (grounded against ``import_ir.KINDS``):
#   * ``bibliography_record`` -- a bibliography database entry; an uncited one
#     is "unsupported" but is no conversion failure (cited works are placed as
#     their ``citation`` nodes, which ARE counted);
#   * ``label``, ``bookmark``, ``field``, ``comment`` -- anchors and metadata,
#     not read as body;
#   * ``break`` -- structural whitespace;
#   * ``document``, ``section``, ``list``, ``list_item``, ``table``,
#     ``table_row``, ``figure``, ``quotation``, ``region_block``,
#     ``region_inline``, ``caption`` -- structural containers, whose content is
#     counted through the nodes they hold, not as content of their own;
#   * ``header``, ``footer`` -- page furniture;
#   * ``source_page`` -- a whole fixed page ("Pages as compiled"), never
#     editable body.
# Every other kind -- text ``span``, ``paragraph``, ``heading``, ``equation``,
# ``citation``, ``footnote``, ``margin_note``, ``margin_text``, ``code_block``,
# ``cross_reference``, ``image``, ``hyperlink``, ``chart``, ``chart_series``,
# ``shape``, ``diagram``, ``embedded_object``, ``text_frame``, ``table_cell``,
# and the ``raw_block`` / ``raw_inline`` fragments kept as source -- is body
# content whose conversion is measured.
_NON_BODY_KINDS = frozenset((
    "bibliography_record", "label", "bookmark", "field", "comment", "break",
    "document", "section", "list", "list_item", "table", "table_row",
    "figure", "quotation", "region_block", "region_inline", "caption",
    "header", "footer", "source_page",
))

# Fewer body elements than this is too little to judge completeness from: the
# measure is reported but marked not assessable, and no recommendation is made.
# Derived from the fidelity corpus (fidelity_latex_import_gate.py
# --measure-coverage): below it the ratio is dominated by one or two elements
# and is not a stable signal. See the L5b-1 shipment notes.
MIN_BODY_ELEMENTS = 12

# The body-content completeness (a share in [0, 1]) at or below which the
# import preview recommends "Pages as compiled" instead of the editable
# import. DERIVED, not guessed: measured across the fidelity corpus, set in the
# natural gap below the cluster of documents Monolith converts fully. See the
# L5b-1 shipment notes for the distribution and the derivation.
RECOMMEND_PAGES_AT_OR_BELOW = 0.85


class FidelityResult:
    """How complete an editable import is, from its body-content dispositions:

    * ``converted`` -- body elements that became editable content
      (``exact`` / ``normalized`` / ``approximated``);
    * ``unconverted`` -- body elements kept only as raw LaTeX or not placed
      (``preserved_raw`` / ``unsupported`` / ``invalid_source``);
    * ``body_total`` -- their sum, the body elements the measure is over;
    * ``completeness`` -- ``converted / body_total`` (a share in [0, 1]), or
      ``None`` when there is nothing to measure (``body_total`` is 0);
    * ``unconverted_by_kind`` -- a tuple of ``(kind, count)`` for the
      unconverted elements, most first, for the report;
    * ``assessable`` -- whether ``body_total`` reached
      :data:`MIN_BODY_ELEMENTS`, so the completeness is a stable signal.
    """

    __slots__ = ("converted", "unconverted", "body_total", "completeness",
                 "unconverted_by_kind", "assessable")

    def __init__(self, *, converted, unconverted, unconverted_by_kind):
        self.converted = converted
        self.unconverted = unconverted
        self.body_total = converted + unconverted
        self.completeness = (converted / self.body_total
                             if self.body_total else None)
        self.unconverted_by_kind = tuple(unconverted_by_kind)
        self.assessable = self.body_total >= MIN_BODY_ELEMENTS

    @property
    def percent(self):
        """The completeness as a whole-number percent, or ``None`` when there
        is nothing to measure."""
        if self.completeness is None:
            return None
        return int(round(self.completeness * 100))

    def recommends_pages(self):
        """Whether the preview should recommend "Pages as compiled": the
        editable conversion is assessable and its completeness is at or below
        :data:`RECOMMEND_PAGES_AT_OR_BELOW`. A document with nothing to
        measure, or too little to judge, never recommends it."""
        return (self.assessable and self.completeness is not None
                and self.completeness <= RECOMMEND_PAGES_AT_OR_BELOW)

    def to_dict(self):
        """A plain, ordered mapping of the measurement, for the report and the
        gate's recorded expectations."""
        return {
            "converted": self.converted,
            "unconverted": self.unconverted,
            "body_total": self.body_total,
            "completeness": self.completeness,
            "assessable": self.assessable,
            "unconverted_by_kind": [[kind, count]
                                    for kind, count in self.unconverted_by_kind],
        }


def measure(ir, delta):
    """Measure how complete the editable import described by ``ir`` (an
    ``import_ir.ImportIR``) and ``delta`` (its ``import_delta.ImportDelta``) is,
    as a :class:`FidelityResult`.

    Every body-content node of ``ir`` (see :data:`_NON_BODY_KINDS` for what is
    left out) is counted by its end-to-end disposition in ``delta`` as
    converted or not. A node whose disposition is ``omitted_by_user`` -- a
    reading choice, not a fidelity outcome -- is left out, as is any node for
    which ``delta`` records no disposition (the pipeline reconciles every node,
    so this does not occur for a committed delta; it is tolerated rather than
    raised, so a measurement never fails the import)."""
    dispositions = dict(delta.dispositions)
    converted = 0
    unconverted = 0
    by_kind = {}
    for node, _depth in ir.iter_nodes():
        if node.kind in _NON_BODY_KINDS:
            continue
        disposition = dispositions.get(node.node_id)
        if disposition in _CONVERTED:
            converted += 1
        elif disposition in _UNCONVERTED:
            unconverted += 1
            by_kind[node.kind] = by_kind.get(node.kind, 0) + 1
    by_kind_sorted = sorted(by_kind.items(), key=lambda kv: (-kv[1], kv[0]))
    return FidelityResult(converted=converted, unconverted=unconverted,
                          unconverted_by_kind=by_kind_sorted)


# A guard against ``import_report.DISPOSITIONS`` changing out from under the two
# sets above without this module being updated: every disposition must be
# accounted for as converted, unconverted, or the one excluded reading choice.
assert set(DISPOSITIONS) == _CONVERTED | _UNCONVERTED | {"omitted_by_user"}, (
    "import_fidelity must classify every import_report disposition")
