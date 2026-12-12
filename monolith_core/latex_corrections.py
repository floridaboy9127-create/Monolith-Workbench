"""monolith_core.latex_corrections -- the reference build's corrections.

A LaTeX project that leaves one construct open at the end of a file -- an
environment never ended, a group never closed -- stops pdflatex with an error,
so its reference build (``latex_build``) produces nothing, while the editable
import reads it perfectly well (the construct is kept and reported). This
module proves, from the reader's own structure, the ONE edit that closes such a
construct, so the build can compile a corrected COPY. The source itself, the
preserved original and the editable import never see a correction: the
editable import reads the original, and the build applies an edit only to the
copy it extracts into its own folder (import specification A10, section 4.2).

**The whitelist.** Exactly two rules, each with a stable id and version
(:data:`RULES`):

``close_unclosed_environment``
    The reader reports exactly one structural problem in the whole project --
    an environment left open (``latex_reader.PROBLEM_UNCLOSED_ENVIRONMENT``) --
    and nothing but whitespace follows it to the end of the file that opened
    it. The edit appends ``\\end{name}`` at the end of that file.

``close_unclosed_group``
    The reader reports exactly one structural problem in the whole project --
    a group left open (``latex_reader.PROBLEM_UNCLOSED_GROUP``) -- and nothing
    but whitespace follows it to the end of the file that opened it. The edit
    appends ``}`` at the end of that file.

**The proof.** A rule's precondition is the reader's structure, never a text
pattern: the reader's problem list (:data:`STRUCTURAL_PROBLEMS`, the five
codes that describe how a project's braces, environments and math nest), the
problem's node and its exact span. The edit is then made in memory and the
WHOLE project is read again: the correction stands only when that reading
reports no structural problem at all. Two open constructs, a group whose
closer could go in more than one place (one cut off by an ``\\end`` before the
end of its file), and anything that does not read cleanly afterwards are
refused -- no edit is guessed. A re-read that exceeds an import budget is
refused too.

**The edit.** The closer goes on its own line at the very end of the file: a
line end first when the file does not already end in one (so a trailing
comment cannot swallow it -- TeX ends every line, the last included, with its
end-of-line character, so the line end added is the one TeX already read
there), then the closer and a line end. The inserted text is printable ASCII,
so it is the same bytes in every encoding a LaTeX source is read in; the
before and after SHA-256 of the file are recorded, so the build applies the
edit only to the exact bytes it was proven on. Applying a rule to the corrected
copy proves nothing more -- the copy reads cleanly -- so each rule is
idempotent.

Qt-free; it reads only the source package it is given, so it runs in the
confined import worker (``import_adapter_latex``), and it starts nothing.
"""

from .import_adapter import RepairLedgerEntry
from .import_limits import ImportLimitError
from .import_report import SourceSpan
from .latex_reader import (
    PROBLEM_UNCLOSED_ENVIRONMENT,
    PROBLEM_UNCLOSED_GROUP,
    PROBLEM_UNCLOSED_MATH,
    PROBLEM_UNMATCHED_CLOSE,
    PROBLEM_UNMATCHED_END,
    read_package,
)
from .media_model import AssetId


RULE_CLOSE_ENVIRONMENT = "close_unclosed_environment"
RULE_CLOSE_GROUP = "close_unclosed_group"
# The whitelist: each rule's stable id and its version. A build applies no
# correction a rule outside this table proposed.
RULES = {RULE_CLOSE_ENVIRONMENT: 1, RULE_CLOSE_GROUP: 1}

# The reader's problems that describe how the project's structure nests: a
# corrected copy must report none of them.
STRUCTURAL_PROBLEMS = frozenset((
    PROBLEM_UNMATCHED_CLOSE,
    PROBLEM_UNCLOSED_GROUP,
    PROBLEM_UNCLOSED_ENVIRONMENT,
    PROBLEM_UNMATCHED_END,
    PROBLEM_UNCLOSED_MATH,
))

# The rule that closes each problem a correction may close.
_RULE_FOR_PROBLEM = {
    PROBLEM_UNCLOSED_ENVIRONMENT: RULE_CLOSE_ENVIRONMENT,
    PROBLEM_UNCLOSED_GROUP: RULE_CLOSE_GROUP,
}

# What may follow a construct that runs to the end of its file: whitespace.
_TRAILING_WHITESPACE = " \t\r\n"
# Characters an environment's name may not hold for ``\end{name}`` to be
# written back as one token sequence: braces, the escape and comment
# characters, and anything that is not printable ASCII.
_NAME_FORBIDDEN = frozenset("{}\\%")


def structural_problems(document):
    """The structural problems (:data:`STRUCTURAL_PROBLEMS`) the reader
    recorded for ``document`` (a ``latex_reader.LatexDocument``), as its
    ``(code, node, detail)`` entries, in reading order."""
    return [problem for problem in document.problems
            if problem[0] in STRUCTURAL_PROBLEMS]


class _AmendedPackage:
    """A read-only view of a source package with one member's bytes replaced
    -- the corrected copy, read in memory to prove a correction. It offers
    exactly what the reader uses: ``root``, ``members`` and ``read``."""

    __slots__ = ("_package", "_member", "_data", "root", "members")

    def __init__(self, package, member, data):
        self._package = package
        self._member = member
        self._data = data
        self.root = package.root
        self.members = package.members

    def read(self, name):
        if name == self._member:
            return self._data
        return self._package.read(name)


def _closer(code, detail):
    """The text that closes the construct the problem ``code`` describes --
    ``\\end{detail}`` for an environment named ``detail``, ``}`` for a group --
    or None when it cannot be written as printable ASCII that reads back as
    that one closer."""
    if code == PROBLEM_UNCLOSED_GROUP:
        return "}"
    name = detail or ""
    if (not name or not name.isascii() or not name.isprintable()
            or any(char in _NAME_FORBIDDEN for char in name)
            or name != name.strip()):
        return None
    return "\\end{%s}" % name


def propose(package, document, limits):
    """The corrections the whitelist proves for the source ``package`` (an
    open ``latex_project.LatexPackage``) whose reading is ``document`` (its
    ``latex_reader.LatexDocument``, read under ``limits``): a tuple of at most
    one :class:`~monolith_core.import_adapter.RepairLedgerEntry`, empty when no
    rule's precondition holds or its edit does not leave the project reading
    with no structural problem (see the module docstring). Deterministic: the
    same source gives the same entry on every machine."""
    problems = structural_problems(document)
    if len(problems) != 1:
        return ()
    code, node, detail = problems[0]
    rule = _RULE_FOR_PROBLEM.get(code)
    if rule is None or node is None or node.part not in package.members:
        return ()
    text = document.sources.get(node.part)
    if text is None or text[node.end:].strip(_TRAILING_WHITESPACE):
        # Not at the end of the file that opened it: where the closer would
        # go is not proven, so nothing is guessed.
        return ()
    closer = _closer(code, detail)
    if closer is None:
        return ()
    original = package.read(node.part)
    lead = "" if original.endswith((b"\n", b"\r")) else "\n"
    inserted = lead + closer + "\n"
    if len(inserted) > RepairLedgerEntry.MAX_INSERTED_CHARS:
        return ()
    corrected = original + inserted.encode("ascii")
    if len(corrected) > limits.max_archive_entry_bytes:
        return ()
    try:
        reread = read_package(_AmendedPackage(package, node.part, corrected),
                              limits)
    except ImportLimitError:
        return ()
    if structural_problems(reread):
        return ()
    return (RepairLedgerEntry(
        rule=rule, rule_version=RULES[rule],
        span=SourceSpan(part=node.part, start=len(original),
                        end=len(original), unit="byte"),
        inserted=inserted,
        before_sha256=AssetId.from_bytes(original).hex,
        after_sha256=AssetId.from_bytes(corrected).hex),)
