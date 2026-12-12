"""monolith_core.latex_head -- the lexical state of the head of a LaTeX file.

Two decisions about a LaTeX file are made from its first bytes, before it is
parsed: whether it is a root (it holds a ``\\documentclass``, and a
``% !TEX root`` / ``% !TEX program`` editor comment may name the project's
root or engine), and which encoding it is written in (an ``inputenc``
declaration). Each must read only ACTIVE text: a ``\\documentclass`` or an
``inputenc`` declaration inside a comment, a verbatim region or the
replacement text of a definition (``\\def\\sample{ ... }``,
``\\newcommand{\\sample}{ ... }``: TeX stores it and runs it only where
``\\sample`` is used) is not one, and a ``% !TEX`` line inside a verbatim
environment is not a directive.

This module is the single home of that rule. :func:`scan_head` finds the
comments and blanks every comment, every verbatim region and every
definition out of a text, keeping its length and its line ends, so a caller
matches an ordinary pattern against the code that is left and maps a match
back to the original text by position.

Why it is not the reader's tokenizer (``latex_validate.tokenize``). The
tokenizer is the one LaTeX tokenizer of the reader, and its verbatim regions
are this module's: the environment names are its
:data:`VERBATIM_ENVIRONMENTS`, and a comment, a control symbol (``\\%``) and
``\\verb`` end where it ends them. But the tokenizer re-reads the rest of its
source for every unclosed brace or bracket it meets and builds a token and a
line/column for every character run, which is right for the confined worker
(a time budget bounds it) and wrong for the application process, which reads
the head of every candidate root of a folder. This scan is two forward passes
(the comments and verbatim regions, then the definitions, whose groups are
matched once for the whole text and each definition consumed once), takes
only the regions the two decisions above depend on, and its cost is
proportional to the text. It does not give the arguments of ``\\url``,
``\\href``, ``\\path``, ``\\lstinline`` and ``\\mintinline`` the catcodes
their commands do, so a percent sign inside one of those arguments is read
here as the comment it would be elsewhere; the tokenizer reads it as part of
the argument. That differs only inside such an argument, and a decision here
rests on a line's first non-blank text (a ``\\documentclass`` that begins its
line, a comment that begins its line).

A line ends at a line feed. :func:`normalize_line_ends` makes the other end
TeX reads, a carriage return alone, one; the head decoder and the reader both
apply it, so every reader of a file sees the same lines.

Qt-free; reads no file and executes nothing.
"""

import re
from bisect import bisect_left
from collections import namedtuple

from .latex_validate import VERBATIM_ENVIRONMENTS


# The next thing that starts a comment or a command: a percent sign, a control
# word (group 1: its letters), or a control symbol (a backslash and the one
# character after it; ``\\%`` is a symbol, not a comment).
_SPECIAL = re.compile(r"%|\\(?:([A-Za-z]+)|[\s\S]?)")
# ``\begin`` 's argument, as the tokenizer reads it.
_BEGIN_NAME = re.compile(r"[ \t]*\{([A-Za-z]+\*?)\}")
_NOT_NEWLINE = re.compile(r"[^\n]")
_LONE_CARRIAGE_RETURN = re.compile(r"\r(?!\n)")
_BYTE_ORDER_MARK = "\ufeff"

# What follows a definition command, as steps (see :func:`_definition_end`):
# TeX's ``\def`` family reads a parameter text up to the first ``{`` and then
# that group (the replacement text); a LaTeX command definition an optional
# ``*``, the command's name (a control sequence, bare or in braces), up to two
# optional ``[...]`` arguments (the number of parameters, the default of the
# first) and the replacement text; an environment definition instead takes a
# braced textual environment name, with the end code as a further group; the
# document-command definitions of the
# LaTeX kernel (``\NewDocumentCommand`` and its relatives) the name, the
# argument specification and the replacement text, and their environment
# forms the begin and the end code.
_PARAMETERS, _STAR, _NAME, _ENVIRONMENT_NAME, _OPTIONAL, _GROUP = (
    "parameters", "star", "name", "environment_name", "optional", "group")
_DEFINITION_STEPS = {}
_DEFINITION_STEPS.update(dict.fromkeys(
    ("def", "gdef", "edef", "xdef"), (_PARAMETERS,)))
_DEFINITION_STEPS.update(dict.fromkeys(
    ("newcommand", "renewcommand", "providecommand", "DeclareRobustCommand"),
    (_STAR, _NAME, _OPTIONAL, _OPTIONAL, _GROUP)))
_DEFINITION_STEPS.update(dict.fromkeys(
    ("newenvironment", "renewenvironment"),
    (_STAR, _ENVIRONMENT_NAME, _OPTIONAL, _OPTIONAL, _GROUP, _GROUP)))
_DEFINITION_STEPS.update(dict.fromkeys(
    ("NewDocumentCommand", "RenewDocumentCommand", "ProvideDocumentCommand",
     "DeclareDocumentCommand"),
    (_NAME, _GROUP, _GROUP)))
_DEFINITION_STEPS.update(dict.fromkeys(
    ("NewDocumentEnvironment", "RenewDocumentEnvironment",
     "ProvideDocumentEnvironment", "DeclareDocumentEnvironment"),
    (_ENVIRONMENT_NAME, _GROUP, _GROUP, _GROUP)))
# The next definition command (group 1: its name) or the control symbol that
# hides one (``\\def`` is a control symbol and the letters ``def``, not the
# command). A control word that is none of them is passed over as a symbol.
_DEFINITION_COMMAND = re.compile(
    r"\\(?:(" + "|".join(sorted(_DEFINITION_STEPS)) + r")(?![A-Za-z])|[\s\S])")
# The braces and square brackets that shape a definition, and the control
# symbols that are not them (``\{``, ``\}``, ``\[``, ``\]``, ``\\``).
_STRUCTURE = re.compile(r"\\[{}\[\]\\]|[{}\[\]]")
_WHITE_SPACE = re.compile(r"\s*")
# A control sequence: a control word, or a control symbol.
_CONTROL_SEQUENCE = re.compile(r"\\(?:[A-Za-z]+|[\s\S])")

# The shape of a text's groups, matched once (see :func:`_structure`):
# ``group_end`` maps the index of every ``{`` that is closed to the index
# just past its ``}``, ``square_end`` the index of every ``[`` that a ``]``
# closes in its own group to the index just past that ``]``, ``braces`` lists
# the index of every brace in order.
_Structure = namedtuple("_Structure", "group_end square_end braces")


def normalize_line_ends(text):
    """``text`` with every carriage return that no line feed follows made a
    line feed. TeX ends a line at a line feed, at a carriage return and at a
    carriage return with a line feed, so a file written with carriage returns
    alone (a classic Mac editor's) is as valid as one written with either of
    the others; the tokenizer, the reader and this module end a line at a
    line feed, so such a return is made one. A carriage return with its line
    feed is left alone. One character for one character: every offset and
    length stays, and the lines are the ones TeX reads."""
    return _LONE_CARRIAGE_RETURN.sub("\n", text)


def decode_head(raw):
    """The text of the bytes ``raw`` read from the start of a file: UTF-8,
    undecodable bytes replaced, a leading byte-order mark dropped and lone
    carriage returns made line feeds (:func:`normalize_line_ends`). A mark is
    not text, and the reader drops it from the whole file; the one head
    decoder every root and directive scan uses, so a folder, an archive and
    the reader agree on what a file begins with."""
    text = raw.decode("utf-8", "replace")
    if text.startswith(_BYTE_ORDER_MARK):
        text = text[1:]
    return normalize_line_ends(text)


def _verb_end(text, index):
    """The index just past the ``\\verb`` whose name ends at ``index``, or
    None when it holds no complete one on its line: spaces after the name are
    skipped, ``*`` may follow, then a delimiter -- not a space, a line end or
    a letter -- and the verbatim text up to the delimiter's next occurrence
    on the same line (what the tokenizer, and TeX, accept)."""
    length = len(text)
    while index < length and text[index] in " \t":
        index += 1
    if index < length and text[index] == "*":
        index += 1
    if index >= length:
        return None
    delimiter = text[index]
    if delimiter in " \t\r\n" or delimiter.isalpha():
        return None
    newline = text.find("\n", index + 1)
    close = text.find(delimiter, index + 1, length if newline == -1
                      else newline)
    if close == -1:
        return None
    return close + 1


def _structure(code):
    """The :class:`_Structure` of ``code``, a text whose comments and verbatim
    regions are already blanked: one forward pass with a stack of open groups.

    A ``{`` is closed by the next ``}`` that no group opened after it closes;
    a ``}`` that closes nothing is ignored. A ``[`` is closed by the first
    ``]`` after it in the same group (an optional argument, as LaTeX reads
    one: a ``]`` inside a braced group does not end it, and a ``[`` inside it
    does not nest); a ``[`` left open when its group ends, or at the end of the
    text, has no entry. A control symbol (``\\{``, ``\\]``, ``\\\\`` ...) is
    not a brace or a bracket."""
    group_end = {}
    square_end = {}
    braces = []
    groups = []
    pending = []
    for match in _STRUCTURE.finditer(code):
        token = match.group()
        if len(token) == 2:
            continue
        index = match.start()
        if token == "{":
            braces.append(index)
            groups.append((index, pending))
            pending = []
        elif token == "}":
            braces.append(index)
            if groups:
                opened, pending = groups.pop()
                group_end[opened] = index + 1
        elif token == "[":
            pending.append(index)
        else:
            for opened in pending:
                square_end[opened] = index + 1
            pending = []
    return _Structure(group_end, square_end, braces)


def _definition_end(code, index, steps, structure):
    """The index just past the definition whose command ends at ``index`` in
    ``code``, reading the arguments ``steps`` name (:data:`_DEFINITION_STEPS`)
    with ``structure`` (:func:`_structure` of ``code``); None when the
    arguments do not have that shape -- a name that is no control sequence, a
    replacement text that is no group, a group or an optional argument that
    is never closed, a parameter text that no ``{`` ends -- so that text is
    not a definition. White space (a comment is blank by now) may stand before
    every argument. Each step is a lookup, so reading a definition costs the
    length of the white space it holds."""
    length = len(code)
    for step in steps:
        index = _WHITE_SPACE.match(code, index).end()
        if step == _STAR:
            if index < length and code[index] == "*":
                index += 1
        elif step == _NAME:
            if index >= length:
                return None
            if code[index] == "{":
                end = structure.group_end.get(index)
                if end is None:
                    return None
                # A LaTeX command definition names one control sequence,
                # optionally enclosed in braces. A merely braced word is not
                # a command name and does not make the following text an
                # inactive replacement body.
                name_at = _WHITE_SPACE.match(code, index + 1).end()
                name = _CONTROL_SEQUENCE.match(code, name_at)
                if name is None or _WHITE_SPACE.match(
                        code, name.end()).end() != end - 1:
                    return None
                index = end
            else:
                name = _CONTROL_SEQUENCE.match(code, index)
                if name is None:
                    return None
                index = name.end()
        elif step == _ENVIRONMENT_NAME:
            if index >= length or code[index] != "{":
                return None
            end = structure.group_end.get(index)
            if end is None or not code[index + 1:end - 1].strip():
                return None
            index = end
        elif step == _OPTIONAL:
            if index < length and code[index] == "[":
                index = structure.square_end.get(index)
                if index is None:
                    return None
        elif step == _PARAMETERS:
            at = bisect_left(structure.braces, index)
            if at == len(structure.braces):
                return None
            index = structure.braces[at]
            if code[index] != "{":
                return None
            index = structure.group_end.get(index)
            if index is None:
                return None
        else:
            if index >= length or code[index] != "{":
                return None
            index = structure.group_end.get(index)
            if index is None:
                return None
    return index


def _blank_definitions(code):
    """``code`` with every definition (:data:`_DEFINITION_STEPS`: the command
    through the end of its last argument) replaced by spaces, line ends kept.
    The replacement text of a definition is stored, not run -- TeX reads it
    again only where the defined command is used -- so what it holds is not
    active text. Definitions are read left to right and one that is read is
    passed over whole, so a definition inside another is part of it; text that
    does not have a definition's shape is left as it is. ``code`` must have its
    comments and verbatim regions blanked already, so a brace in either is
    not read."""
    structure = None
    pieces = []
    copied = 0
    index = 0
    while True:
        match = _DEFINITION_COMMAND.search(code, index)
        if match is None:
            break
        index = match.end()
        name = match.group(1)
        if name is None:
            continue
        if structure is None:
            structure = _structure(code)
        end = _definition_end(code, index, _DEFINITION_STEPS[name], structure)
        if end is None:
            continue
        pieces.append(code[copied:match.start()])
        pieces.append(_NOT_NEWLINE.sub(" ", code[match.start():end]))
        copied = end
        index = end
    if not pieces:
        return code
    pieces.append(code[copied:])
    return "".join(pieces)


def scan_head(text):
    """``(code, comments)`` of ``text``: ``code`` is ``text`` with every
    comment, every verbatim region (an inline ``\\verb``, a
    :data:`VERBATIM_ENVIRONMENTS` environment from its ``\\begin`` through its
    ``\\end``, or to the end of the text when it is never closed) and every
    definition (:func:`_blank_definitions`: a ``\\def``, ``\\newcommand``,
    ``\\newenvironment``, ``\\NewDocumentCommand`` ... whole, its replacement
    text with it) replaced by spaces, line ends kept, so ``code`` and ``text``
    have the same length and the same lines; ``comments`` lists
    ``(start, end)`` of each comment, from its percent sign to its line end,
    in order -- the comments of a definition among them, for an editor reads
    a magic comment wherever it stands in the lines it looks at, and a
    comment in a verbatim region is text, not a comment."""
    length = len(text)
    pieces = []
    comments = []
    copied = 0
    index = 0
    while True:
        match = _SPECIAL.search(text, index)
        if match is None:
            break
        start = match.start()
        index = match.end()
        if text[start] == "%":
            end = text.find("\n", start)
            if end == -1:
                end = length
            comments.append((start, end))
            region_end = end
        else:
            name = match.group(1)
            region_end = None
            if name == "verb":
                region_end = _verb_end(text, index)
            elif name == "begin":
                named = _BEGIN_NAME.match(text, index)
                if named is not None \
                        and named.group(1) in VERBATIM_ENVIRONMENTS:
                    closing = "\\end{%s}" % named.group(1)
                    found = text.find(closing, named.end())
                    region_end = length if found == -1 \
                        else found + len(closing)
            if region_end is None:
                continue
        pieces.append(text[copied:start])
        pieces.append(_NOT_NEWLINE.sub(" ", text[start:region_end]))
        copied = region_end
        index = region_end
    pieces.append(text[copied:])
    return _blank_definitions("".join(pieces)), comments
