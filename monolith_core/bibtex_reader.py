"""monolith_core.bibtex_reader -- a BibTeX database read as data.

Reads the entries of a ``.bib`` file the way BibTeX reads them: an entry is
``@type{key, name = value, ...}`` (or with parentheses); a value is a braced
or quoted string, a number, or a macro name, joined by ``#``; ``@string``
defines a macro; ``@preamble`` and ``@comment`` hold no entry; text between
entries is ignored. A macro the database does not define takes the value the
bibliography style predefines (:data:`STYLE_MACROS`, read from the standard
styles' own MACRO commands); one no one defines is recorded as a problem and
reads as empty, as BibTeX reads it. An entry's ``crossref`` names another
entry whose fields it takes where it has none of its own (BibTeX's rule).

Values are returned as the LaTeX text the database holds, whitespace
collapsed as BibTeX collapses it; turning that LaTeX into characters is the
LaTeX importer's work. Iterative, and bounded by the text it is given.

Qt-free.
"""

import re

# The macros the standard bibliography styles predefine: plain.bst's
# (identical in alpha.bst and unsrt.bst) and abbrv.bst's.
_PLAIN_MACROS = {
    'jan': 'January',
    'feb': 'February',
    'mar': 'March',
    'apr': 'April',
    'may': 'May',
    'jun': 'June',
    'jul': 'July',
    'aug': 'August',
    'sep': 'September',
    'oct': 'October',
    'nov': 'November',
    'dec': 'December',
    'acmcs': 'ACM Computing Surveys',
    'acta': 'Acta Informatica',
    'cacm': 'Communications of the ACM',
    'ibmjrd': 'IBM Journal of Research and Development',
    'ibmsj': 'IBM Systems Journal',
    'ieeese': 'IEEE Transactions on Software Engineering',
    'ieeetc': 'IEEE Transactions on Computers',
    'ieeetcad': ('IEEE Transactions on Computer-Aided Design of Integrated '
        'Circuits'),
    'ipl': 'Information Processing Letters',
    'jacm': 'Journal of the ACM',
    'jcss': 'Journal of Computer and System Sciences',
    'scp': 'Science of Computer Programming',
    'sicomp': 'SIAM Journal on Computing',
    'tocs': 'ACM Transactions on Computer Systems',
    'tods': 'ACM Transactions on Database Systems',
    'tog': 'ACM Transactions on Graphics',
    'toms': 'ACM Transactions on Mathematical Software',
    'toois': 'ACM Transactions on Office Information Systems',
    'toplas': 'ACM Transactions on Programming Languages and Systems',
    'tcs': 'Theoretical Computer Science',
}

_ABBRV_MACROS = {
    'jan': 'Jan.',
    'feb': 'Feb.',
    'mar': 'Mar.',
    'apr': 'Apr.',
    'may': 'May',
    'jun': 'June',
    'jul': 'July',
    'aug': 'Aug.',
    'sep': 'Sept.',
    'oct': 'Oct.',
    'nov': 'Nov.',
    'dec': 'Dec.',
    'acmcs': 'ACM Comput. Surv.',
    'acta': 'Acta Inf.',
    'cacm': 'Commun. ACM',
    'ibmjrd': 'IBM J. Res. Dev.',
    'ibmsj': 'IBM Syst.~J.',
    'ieeese': 'IEEE Trans. Softw. Eng.',
    'ieeetc': 'IEEE Trans. Comput.',
    'ieeetcad': 'IEEE Trans. Comput.-Aided Design Integrated Circuits',
    'ipl': 'Inf. Process. Lett.',
    'jacm': 'J.~ACM',
    'jcss': 'J.~Comput. Syst. Sci.',
    'scp': 'Sci. Comput. Programming',
    'sicomp': 'SIAM J. Comput.',
    'tocs': 'ACM Trans. Comput. Syst.',
    'tods': 'ACM Trans. Database Syst.',
    'tog': 'ACM Trans. Gr.',
    'toms': 'ACM Trans. Math. Softw.',
    'toois': 'ACM Trans. Office Inf. Syst.',
    'toplas': 'ACM Trans. Prog. Lang. Syst.',
    'tcs': 'Theoretical Comput. Sci.',
}

STYLE_MACROS = {"plain": _PLAIN_MACROS, "alpha": _PLAIN_MACROS,
                "unsrt": _PLAIN_MACROS, "abbrv": _ABBRV_MACROS}

PROBLEM_SYNTAX = "syntax"
PROBLEM_UNDEFINED_MACRO = "undefined_macro"
PROBLEM_DUPLICATE_KEY = "duplicate_key"
PROBLEM_MISSING_CROSSREF = "missing_crossref"

_IDENTIFIER = re.compile(r"[^\s\"#%'(),={}]+")
_SPACE = re.compile(r"\s+")
_DIGITS = re.compile(r"\d+")


class BibEntry:
    """One entry: ``entry_type`` (lower-case), ``key``, ``fields`` (field
    name, lower-case -> its LaTeX value) in the database's order, and
    ``offset`` (where its ``@`` is in the text); ``key_span`` (where its key
    is in the text, ``(start, end)``) and ``crossref_span`` (where the key
    its own ``crossref`` field names is, when that value is one braced or
    quoted string; else None)."""

    __slots__ = ("entry_type", "key", "fields", "offset", "key_span",
                 "crossref_span")

    def __init__(self, entry_type, key, fields, offset, key_span=None,
                 crossref_span=None):
        self.entry_type = entry_type
        self.key = key
        self.fields = fields
        self.offset = offset
        self.key_span = key_span
        self.crossref_span = crossref_span


class BibDatabase:
    """A database's entries (:attr:`entries`, in order, each key once), its
    ``@preamble`` values and the problems met, ``(code, offset, detail)``."""

    __slots__ = ("entries", "preambles", "problems")

    def __init__(self):
        self.entries = []
        self.preambles = []
        self.problems = []

    def entry(self, key):
        """The entry whose key is ``key`` -- compared case-insensitively, as
        BibTeX compares keys -- or None."""
        folded = key.lower()
        return next((e for e in self.entries if e.key.lower() == folded),
                    None)


class _Scanner:

    def __init__(self, text, macros, database):
        self.text = text
        self.at = 0
        self.macros = macros
        self.database = database

    def skip_space(self):
        match = _SPACE.match(self.text, self.at)
        if match:
            self.at = match.end()

    def problem(self, code, detail=""):
        self.database.problems.append((code, self.at, detail))

    def identifier(self):
        self.skip_space()
        match = _IDENTIFIER.match(self.text, self.at)
        if match is None:
            return None
        self.at = match.end()
        return match.group(0)

    def expect(self, char):
        self.skip_space()
        if self.text.startswith(char, self.at):
            self.at += 1
            return True
        return False

    def consume_balanced(self, opener):
        """Consume one balanced braced/parenthesized comment body.

        The cursor must point at ``opener``.  Delimiters inside quoted text do
        not affect nesting.  Returns False, with the cursor at EOF, if the
        closing delimiter is missing.
        """
        closer = "}" if opener == "{" else ")"
        if self.text[self.at:self.at + 1] != opener:
            return False
        depth = 1
        quoted = False
        escaped = False
        index = self.at + 1
        while index < len(self.text):
            char = self.text[index]
            if quoted:
                if char == "\\" and not escaped:
                    escaped = True
                else:
                    if char == '"' and not escaped:
                        quoted = False
                    escaped = False
            elif char == '"':
                quoted = True
            elif char == opener:
                depth += 1
            elif char == closer:
                depth -= 1
                if depth == 0:
                    self.at = index + 1
                    return True
            index += 1
        self.at = len(self.text)
        return False

    def delimited(self, opener):
        """The text inside the braces or quotes opening at the cursor (a
        quote ends a string only outside braces); None when the text ends
        first or a brace closes one never opened."""
        depth = 0
        start = self.at + 1
        index = start
        text = self.text
        while index < len(text):
            char = text[index]
            if char == "{":
                depth += 1
            elif char == "}":
                if depth == 0:
                    if opener == "{":
                        self.at = index + 1
                        return text[start:index]
                    return None
                depth -= 1
            elif char == "\"" and opener == "\"" and depth == 0:
                self.at = index + 1
                return text[start:index]
            index += 1
        return None

    def value(self):
        """A value: its parts joined by ``#``; None on a syntax error."""
        parts = []
        while True:
            self.skip_space()
            if self.at >= len(self.text):
                return None
            char = self.text[self.at]
            if char in "{\"":
                part = self.delimited(char)
                if part is None:
                    return None
                parts.append(part)
            elif char.isdigit():
                match = _DIGITS.match(self.text, self.at)
                parts.append(match.group(0))
                self.at = match.end()
            else:
                name = self.identifier()
                if name is None:
                    return None
                folded = name.lower()
                if folded in self.macros:
                    parts.append(self.macros[folded])
                else:
                    self.problem(PROBLEM_UNDEFINED_MACRO, name)
                    parts.append("")
            if not self.expect("#"):
                return _SPACE.sub(" ", "".join(parts)).strip()


def _string_span(text, start, end, value):
    """Where the string of a value read from ``text[start:end]`` is, when the
    value is one braced or quoted string holding exactly ``value``; else
    None."""
    raw = text[start:end].rstrip()
    if len(raw) < 2 or raw[0] not in "{\"":
        return None
    closer = "}" if raw[0] == "{" else "\""
    inner = raw[1:-1]
    if raw[-1] != closer or inner.strip() != value:
        return None
    lead = len(inner) - len(inner.lstrip())
    return start + 1 + lead, start + 1 + lead + len(value)


def rename_keys(text, renames):
    """``text`` (a database) with every entry whose key ``renames`` names
    -- a mapping of lower-case keys (BibTeX compares keys ignoring case) to
    new keys -- renamed: the entry's own key and every ``crossref`` naming
    it; the rest of the text as it is."""
    edits = []
    for entry in read_bib(text).entries:
        new = renames.get(entry.key.lower())
        if new is not None and entry.key_span is not None:
            edits.append((entry.key_span, new))
        span = entry.crossref_span
        if span is not None:
            target = renames.get(text[span[0]:span[1]].lower())
            if target is not None:
                edits.append((span, target))
    for (start, end), new in sorted(edits, reverse=True):
        text = text[:start] + new + text[end:]
    return text


def read_bib(text, style=None):
    """The :class:`BibDatabase` in ``text``, a macro it does not define
    taking the value the bibliography style ``style`` (``plain``,
    ``alpha``, ``unsrt``, ``abbrv``; None for any other) predefines."""
    database = BibDatabase()
    macros = dict(STYLE_MACROS.get(style, {}))
    scanner = _Scanner(text, macros, database)
    seen = set()
    while True:
        start = text.find("@", scanner.at)
        if start == -1:
            break
        scanner.at = start + 1
        entry_type = scanner.identifier()
        if entry_type is None:
            continue
        entry_type = entry_type.lower()
        if entry_type == "comment":
            scanner.skip_space()
            opener = text[scanner.at:scanner.at + 1]
            if opener not in ("{", "(") or not scanner.consume_balanced(opener):
                scanner.problem(PROBLEM_SYNTAX, "@comment")
            continue
        scanner.skip_space()
        opener = text[scanner.at:scanner.at + 1]
        if opener not in ("{", "("):
            scanner.problem(PROBLEM_SYNTAX, "@" + entry_type)
            continue
        closer = "}" if opener == "{" else ")"
        scanner.at += 1
        if entry_type == "preamble":
            value = scanner.value()
            if value is None or not scanner.expect(closer):
                scanner.problem(PROBLEM_SYNTAX, "@preamble")
                continue
            database.preambles.append(value)
            continue
        if entry_type == "string":
            name = scanner.identifier()
            if name is None or not scanner.expect("="):
                scanner.problem(PROBLEM_SYNTAX, "@string")
                continue
            value = scanner.value()
            if value is None or not scanner.expect(closer):
                scanner.problem(PROBLEM_SYNTAX, "@string " + name)
                continue
            macros[name.lower()] = value
            continue
        scanner.skip_space()
        key_start = key_end = scanner.at
        while key_end < len(text) and text[key_end] not in ", \t\r\n" \
                and text[key_end] != closer:
            key_end += 1
        key = text[scanner.at:key_end]
        scanner.at = key_end
        fields = {}
        crossref_span = None
        broken = False
        while True:
            if scanner.expect(closer):
                break
            if not scanner.expect(","):
                broken = True
                break
            if scanner.expect(closer):
                break
            name = scanner.identifier()
            if name is None or not scanner.expect("="):
                broken = True
                break
            scanner.skip_space()
            value_start = scanner.at
            value = scanner.value()
            if value is None:
                broken = True
                break
            if name.lower() == "crossref" and "crossref" not in fields:
                crossref_span = _string_span(text, value_start, scanner.at,
                                             value)
            fields.setdefault(name.lower(), value)
        if broken or not key:
            scanner.problem(PROBLEM_SYNTAX, key or "@" + entry_type)
            continue
        if key.lower() in seen:
            scanner.problem(PROBLEM_DUPLICATE_KEY, key)
            continue
        seen.add(key.lower())
        database.entries.append(BibEntry(entry_type, key, fields, start,
                                         (key_start, key_end),
                                         crossref_span))
    for entry in database.entries:
        parent_key = entry.fields.get("crossref")
        if parent_key is None:
            continue
        parent = database.entry(parent_key)
        if parent is None:
            database.problems.append((PROBLEM_MISSING_CROSSREF, entry.offset,
                                      parent_key))
            continue
        for name, value in parent.fields.items():
            entry.fields.setdefault(name, value)
    return database
