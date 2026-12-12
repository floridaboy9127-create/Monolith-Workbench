"""monolith_core.latex_macros -- the macros a LaTeX document defines.

An author's ``\\newcommand{\\abs}[1]{\\lvert#1\\rvert}`` makes every later
``\\abs{x}`` stand for ``\\lvert x\\rvert``. This module holds such definitions
and performs their expansion as TeX does, so what the reader reads is what
LaTeX typesets:

* :class:`MacroTable` -- the definitions in force, scoped as TeX scopes them
  (a group or environment ends the local ones; ``\\gdef`` / ``\\global`` define
  for the whole document);
* :func:`define` -- a definition command read into the table:
  ``\\newcommand`` / ``\\renewcommand`` / ``\\providecommand`` /
  ``\\DeclareRobustCommand`` (starred or not; nine parameters at most, the
  first optional when a default is given, as the kernel's ``\\@xargdef``
  makes it), amsmath's ``\\DeclareMathOperator`` (``\\operatorname`` of its
  text, starred as ``\\operatorname*``), ``\\def`` / ``\\gdef`` with
  undelimited parameters ``#1``...``#9``, and ``\\let`` (the target's meaning
  as it stands then);
* :func:`expand` -- a piece of LaTeX with every defined macro expanded:
  each use's arguments read as TeX reads undelimited ones (spaces skipped; a
  braced group, its braces removed, or else the single next token) and an
  optional one as LaTeX does (``[...]`` at brace depth zero, or the
  default), the parameters substituted token for token, the result read
  again in front of what follows -- then written back as LaTeX, a space
  after a control word that a letter follows, so it reads as the same
  tokens.

A macro whose body is TeX programming -- a conditional, an assignment or
definition, expansion control, a catcode change, file input -- does not
mean the substitution of its parameters: it is *opaque*, and expanding a
use of it fails, as does a use missing an argument or an expansion past the
bounds (``ImportLimits.max_macro_expansion_steps`` /
``max_macro_expansion_chars``). Nothing is ever expanded partly.

Qt-free. Pure.
"""

from .latex_validate import (
    TOKEN_COMMENT,
    TOKEN_CONTROL_SYMBOL,
    TOKEN_CONTROL_WORD,
    TOKEN_GROUP_CLOSE,
    TOKEN_GROUP_OPEN,
    TOKEN_PARAMETER,
    tokenize,
)

# The engine's tokens: a control word (value its name), a control symbol
# (value its character), a group brace, a parameter character, one
# character of anything else, a space, a paragraph break.
WORD, SYMBOL, OPEN, CLOSE, PARAM, CHAR, SPACE, PAR = (
    "word", "symbol", "open", "close", "param", "char", "space", "par")

# TeX's conditionals -- the primitives that open a conditional, and \or,
# \else and \fi, which continue and close one -- as the engines themselves
# report them (each name's \meaning is itself): those both pdfTeX and XeTeX
# have (TeX's, e-TeX's \ifdefined, \ifcsname, \iffontchar, \unless, and
# \ifincsname), then each engine's own.
CONDITIONALS = frozenset((
    "if", "ifcat", "ifnum", "ifdim", "ifodd", "ifvmode", "ifhmode",
    "ifmmode", "ifinner", "ifvoid", "ifhbox", "ifvbox", "ifx", "ifeof",
    "iftrue", "iffalse", "ifcase", "or", "else", "fi", "ifdefined",
    "ifcsname", "iffontchar", "unless", "ifincsname"))
ENGINE_CONDITIONALS = {
    "pdflatex": frozenset(("ifpdfprimitive", "ifpdfabsnum", "ifpdfabsdim")),
    "xelatex": frozenset(("ifprimitive",)),
}

# TeX programming: a body using any of these does not mean the substitution
# of its parameters, so the macro is opaque.
PROGRAMMING = CONDITIONALS.union(*ENGINE_CONDITIONALS.values()) | frozenset((
    "def", "gdef", "edef", "xdef", "let", "futurelet", "global", "long",
    "outer", "protected", "expandafter", "noexpand", "csname", "endcsname",
    "the", "number", "romannumeral", "string", "meaning", "advance",
    "multiply", "divide", "afterassignment", "aftergroup", "catcode",
    "lccode", "uccode", "sfcode", "mathcode", "delcode", "uppercase",
    "lowercase", "newcommand", "renewcommand", "providecommand",
    "DeclareRobustCommand", "newenvironment", "renewenvironment",
    "NewDocumentCommand", "RenewDocumentCommand", "DeclareMathOperator",
    "makeatletter", "makeatother", "ifthenelse", "input", "include",
    "InputIfFileExists", "write", "immediate", "openout", "openin", "read",
    "scantokens", "detokenize", "unexpanded"))

# The definition commands this module reads.
LATEX_DEFINITIONS = frozenset(("newcommand", "renewcommand", "providecommand",
                               "DeclareRobustCommand", "DeclareMathOperator"))
TEX_DEFINITIONS = frozenset(("def", "gdef", "let"))
# Definitions whose meaning depends on expansion at definition time.
EXPANDING_DEFINITIONS = frozenset(("edef", "xdef"))


class MacroError(ValueError):
    """A definition or an expansion this module will not perform; the
    message says why, and ``macro`` is the macro whose use it is, when one
    is to blame."""

    def __init__(self, message, macro=None):
        super().__init__(message)
        self.macro = macro


class Macro:
    """One definition: ``arity`` parameters, the first optional with
    ``default`` (a token list) when that is not None, the ``body`` token
    list, and ``opaque`` -- why its uses are not expanded -- or None.
    ``params_read``: whether its parameters were read, so a use holds
    exactly the arguments TeX gives it; False where they were not (a
    ``\\def`` read opaque, or with delimited parameters, an ``\\edef``, a
    ``\\let`` to a command this table does not know), whose ``arity`` is then
    no signature."""

    __slots__ = ("name", "arity", "default", "body", "opaque", "params_read")

    def __init__(self, name, arity, default, body, opaque=None,
                 params_read=True):
        self.name = name
        self.arity = arity
        self.default = default
        self.body = tuple(body)
        self.opaque = opaque
        self.params_read = params_read

    @property
    def signature(self):
        """The reader's argument signature for a use of this macro."""
        if self.default is not None:
            return "[" + "{" * (self.arity - 1)
        return "{" * self.arity


class MacroTable:
    """The definitions in force, innermost scope last."""

    def __init__(self):
        self._scopes = [{}]

    def push(self):
        self._scopes.append({})

    def pop(self):
        if len(self._scopes) > 1:
            self._scopes.pop()

    def lookup(self, name):
        for scope in reversed(self._scopes):
            if name in scope:
                return scope[name]
        return None

    def __bool__(self):
        return any(self._scopes)

    def set(self, macro, global_=False):
        """Define ``macro`` in the current scope, or everywhere (a global
        assignment replaces the value at every level, as TeX's does)."""
        if global_:
            for scope in self._scopes:
                scope.pop(macro.name, None)
            self._scopes[0][macro.name] = macro
        else:
            self._scopes[-1][macro.name] = macro


# -- tokens -------------------------------------------------------------------

def tokens_of(source):
    """``source`` as the engine's tokens, as TeX reads it: comments removed,
    the spaces after a control word or a comment dropped, a run of spaces
    one space, a blank line a paragraph break."""
    out = []
    previous = None
    position = 0
    for token in tokenize(source):
        gap = source[position:token.start]
        if gap:
            out.extend(_gap(gap, previous))
        position = token.end
        if token.kind == TOKEN_COMMENT:
            previous = TOKEN_COMMENT
            continue
        previous = token.kind
        if token.kind == TOKEN_CONTROL_WORD:
            out.append((WORD, token.value))
        elif token.kind == TOKEN_CONTROL_SYMBOL:
            out.append((SYMBOL, token.value))
        elif token.kind == TOKEN_GROUP_OPEN:
            out.append((OPEN, "{"))
        elif token.kind == TOKEN_GROUP_CLOSE:
            out.append((CLOSE, "}"))
        elif token.kind == TOKEN_PARAMETER:
            out.append((PARAM, "#"))
        else:
            out.extend(_text_tokens(token.raw))
    tail = source[position:]
    if tail:
        out.extend(_gap(tail, previous))
    return out


def _text_tokens(raw):
    """A text token's characters, a whitespace run in it as TeX reads one:
    a paragraph break when it holds a blank line, else one space."""
    out = []
    index = 0
    while index < len(raw):
        if raw[index].isspace():
            end = index
            while end < len(raw) and raw[end].isspace():
                end += 1
            out.append((PAR, "\n\n") if raw[index:end].count("\n") >= 2
                       else (SPACE, " "))
            index = end
            continue
        out.append((CHAR, raw[index]))
        index += 1
    return out


def _gap(gap, previous):
    """The tokens of whitespace between two tokens."""
    if gap.count("\n") >= 2 and previous != TOKEN_COMMENT:
        return [(PAR, "\n\n")]
    if previous in (TOKEN_CONTROL_WORD, TOKEN_COMMENT):
        return []
    return [(SPACE, " ")]


def text_of(tokens, math=False):
    """Tokens written back as LaTeX that reads as the same tokens: a space
    after a control word that a letter follows, so the two stay apart. A
    space token right after a control word -- which only a substituted
    argument yields -- has no spelling the tokenizer reads back as it: in
    math, where spaces are ignored, it is dropped; in text it is a
    MacroError, never written wrongly."""
    out = []
    after_word = False
    for kind, value in tokens:
        if kind == SPACE and after_word:
            if math:
                continue
            raise MacroError("a space after a control word has no exact "
                             "spelling here")
        if kind == WORD:
            text = "\\" + value
        elif kind == SYMBOL:
            text = "\\" + value
        else:
            text = value
        if after_word and text[:1].isalpha():
            out.append(" ")
        out.append(text)
        after_word = kind == WORD
    return "".join(out)


# -- definitions --------------------------------------------------------------

def define(table, command, source, known=frozenset(), global_=False,
           opaque=None):
    """Read the definition ``source`` (the text of one ``command``: its
    arguments included) into ``table``; the defined name, or MacroError when
    the definition is not one this module reads. ``known`` names commands
    defined outside the author's document, which ``\\providecommand`` leaves
    as they are. ``opaque`` -- why the definition's tokens cannot be read
    here -- defines the name, uses of it kept as written."""
    if opaque is not None:
        return _opaque_definition(table, command, source, global_, opaque)
    tokens = tokens_of(source)
    if not tokens or tokens[0] != (WORD, command):
        raise MacroError("not a \\%s definition" % command)
    rest = _lstrip(tokens[1:])
    if command in LATEX_DEFINITIONS:
        return _latex_definition(table, command, rest, known)
    if command in ("def", "gdef"):
        return _def(table, rest, global_ or command == "gdef")
    if command == "let":
        return _let(table, rest, global_)
    if command in EXPANDING_DEFINITIONS:
        # Its meaning is its body expanded when defined, which TeX alone
        # knows: uses of it are not expanded.
        if not rest or rest[0][0] not in (WORD, SYMBOL):
            raise MacroError("\\%s without a name" % command)
        table.set(Macro(rest[0][1], 0, None, [],
                        "it is defined by \\%s" % command,
                        params_read=False),
                  global_ or command == "xdef")
        return rest[0][1]
    raise MacroError("\\%s is not read" % command)


def _lstrip(tokens):
    """``tokens`` without the spaces that lead it (between a definition's
    parts, where TeX skips them)."""
    index = 0
    while index < len(tokens) and tokens[index][0] == SPACE:
        index += 1
    return list(tokens[index:])


def _opaque_definition(table, command, source, global_, reason):
    """Define the name ``source`` defines, opaque: its parameters read (so a
    use's arguments stay with it), its body not."""
    tokens = _lstrip(tokens_of(source)[1:])
    if command in LATEX_DEFINITIONS:
        if tokens and tokens[0] == (CHAR, "*"):
            tokens = _lstrip(tokens[1:])
        if not tokens or tokens[0][0] not in (OPEN, WORD):
            raise MacroError("no command name to define")
        name, tokens = _defined_name(tokens)
        arity = 0
        default = None
        optional, tokens = _bracketed(_lstrip(tokens))
        if optional is not None and command != "DeclareMathOperator":
            digits = "".join(value for kind, value in optional)
            arity = int(digits) if digits.isdigit() and int(digits) <= 9 \
                else 0
            default, tokens = _bracketed(_lstrip(tokens))
    else:
        if not tokens or tokens[0][0] != WORD:
            raise MacroError("no command name to define")
        name, arity, default = tokens[0][1], 0, None
    table.set(Macro(name, arity, default, [], reason,
                    params_read=command in LATEX_DEFINITIONS),
              global_ or command in ("gdef", "xdef"))
    return name


def _latex_definition(table, command, tokens, known):
    # The command's star: for \\DeclareMathOperator* an operator with
    # limits (\\operatorname*); for the others, arguments without \\par.
    starred = bool(tokens) and tokens[0] == (CHAR, "*")
    if starred:
        tokens = _lstrip(tokens[1:])
    name, tokens = _defined_name(tokens)
    tokens = _lstrip(tokens)
    if command == "DeclareMathOperator":
        body, tokens = _group(tokens)
        operator = [(WORD, "operatorname")] \
            + ([(CHAR, "*")] if starred else [])
        table.set(Macro(name, 0, None,
                        operator + [(OPEN, "{")] + body + [(CLOSE, "}")]))
        return name
    arity = 0
    default = None
    optional, tokens = _bracketed(tokens)
    tokens = _lstrip(tokens)
    if optional is not None:
        digits = "".join(value for kind, value in optional)
        if not (len(optional) == 1 and digits.isdigit()
                and 0 <= int(digits) <= 9):
            raise MacroError("the parameter count %r is not 0 to 9" % digits)
        arity = int(digits)
        default, tokens = _bracketed(tokens)
        tokens = _lstrip(tokens)
        if default is not None and arity == 0:
            raise MacroError("an optional argument with no parameters")
    body, tokens = _group(tokens)
    if _lstrip(tokens):
        raise MacroError("text after the definition's body")
    if command == "providecommand" and (
            name in known or table.lookup(name) is not None):
        return name
    if command == "newcommand" and table.lookup(name) is not None:
        # LaTeX refuses to redefine with \newcommand: the first stands.
        return name
    table.set(Macro(name, arity, default, body, _opacity(body, arity)))
    return name


def _def(table, tokens, global_):
    if not tokens or tokens[0][0] not in (WORD, SYMBOL):
        raise MacroError("\\def without a name")
    name = tokens[0][1]
    tokens = tokens[1:]
    parameters = []
    while tokens and tokens[0][0] != OPEN:
        parameters.append(tokens[0])
        tokens = tokens[1:]
    body, rest = _group(tokens)
    if _lstrip(rest):
        raise MacroError("text after the definition's body")
    arity = len(parameters) // 2
    expected = []
    for index in range(1, arity + 1):
        expected += [(PARAM, "#"), (CHAR, str(index))]
    if parameters != expected or arity > 9:
        table.set(Macro(name, arity, None, body,
                        "its parameters are delimited", params_read=False),
                  global_)
        return name
    table.set(Macro(name, arity, None, body, _opacity(body, arity)), global_)
    return name


def _let(table, tokens, global_):
    if len(tokens) < 2 or tokens[0][0] not in (WORD, SYMBOL):
        raise MacroError("\\let without a name and a meaning")
    name = tokens[0][1]
    target = _lstrip(tokens[1:])
    if target and target[0] == (CHAR, "="):
        target = _lstrip(target[1:])
    while target and target[-1][0] == SPACE:
        target = target[:-1]
    if len(target) != 1:
        raise MacroError("\\let with more than one token")
    meaning = target[0]
    if meaning[0] == WORD and table.lookup(meaning[1]) is not None:
        copied = table.lookup(meaning[1])
        table.set(Macro(name, copied.arity, copied.default, copied.body,
                        copied.opaque, copied.params_read), global_)
    else:
        table.set(Macro(name, 0, None, [meaning],
                        "a brace" if meaning[0] in (OPEN, CLOSE) else None,
                        params_read=meaning[0] not in (WORD, SYMBOL)),
                  global_)
    return name


def _defined_name(tokens):
    if tokens and tokens[0][0] in (WORD, SYMBOL):
        return tokens[0][1], tokens[1:]
    if len(tokens) >= 3 and tokens[0][0] == OPEN \
            and tokens[1][0] in (WORD, SYMBOL) and tokens[2][0] == CLOSE:
        return tokens[1][1], tokens[3:]
    raise MacroError("no command name to define")


def _group(tokens):
    """``(inside, rest)`` of the braced group opening ``tokens``."""
    if not tokens or tokens[0][0] != OPEN:
        raise MacroError("a braced group was expected")
    depth = 0
    for index, token in enumerate(tokens):
        if token[0] == OPEN:
            depth += 1
        elif token[0] == CLOSE:
            depth -= 1
            if depth == 0:
                return list(tokens[1:index]), list(tokens[index + 1:])
    raise MacroError("an unclosed group")


def _bracketed(tokens):
    """``(inside, rest)`` of a ``[...]`` opening ``tokens`` (the first ``]``
    at brace depth zero closes it), or ``(None, tokens)``."""
    if not tokens or tokens[0] != (CHAR, "["):
        return None, tokens
    depth = 0
    for index in range(1, len(tokens)):
        kind, value = tokens[index]
        if kind == OPEN:
            depth += 1
        elif kind == CLOSE:
            depth -= 1
        elif (kind, value) == (CHAR, "]") and depth == 0:
            return list(tokens[1:index]), list(tokens[index + 1:])
    raise MacroError("an unclosed [")


def _opacity(body, arity):
    """Why a body is not the substitution of its parameters, or None."""
    for index, (kind, value) in enumerate(body):
        if kind == WORD and value in PROGRAMMING:
            return "its body uses \\%s" % value
        if kind == PARAM:
            following = body[index + 1] if index + 1 < len(body) else None
            if following == (PARAM, "#"):
                continue
            if index > 0 and body[index - 1] == (PARAM, "#"):
                continue
            if following is None or following[0] != CHAR \
                    or not following[1].isdigit() \
                    or not 1 <= int(following[1]) <= arity:
                return "its body has a parameter it does not take"
    return None


# -- expansion ----------------------------------------------------------------

def expand(source, table, limits, math=False):
    """``source`` (math when ``math``) with every macro defined in ``table``
    expanded, as LaTeX; None when it uses none. MacroError when a use
    cannot be expanded."""
    tokens = tokens_of(source)
    if not any(kind == WORD and table.lookup(value) is not None
               for kind, value in tokens):
        return None
    return text_of(expand_tokens(tokens, table, limits), math=math)


def expand_tokens(tokens, table, limits):
    """The token list with every defined macro expanded, TeX's way: a use
    and its arguments replaced by the body, read again in front of the
    rest."""
    pending = list(reversed(tokens))
    out = []
    steps = 0
    size = 0
    while pending:
        token = pending.pop()
        macro = table.lookup(token[1]) if token[0] == WORD else None
        if macro is None:
            out.append(token)
            size += len(token[1])
            if size > limits.max_macro_expansion_chars:
                raise MacroError("the expansion exceeds %d characters"
                                 % limits.max_macro_expansion_chars)
            continue
        if macro.opaque is not None:
            raise MacroError("\\%s is not expanded: %s"
                             % (macro.name, macro.opaque), macro)
        steps += 1
        if steps > limits.max_macro_expansion_steps:
            raise MacroError("the expansion exceeds %d steps"
                             % limits.max_macro_expansion_steps)
        arguments = _arguments(pending, macro)
        pending.extend(reversed(_substitute(macro.body, arguments)))
    return out


def _arguments(pending, macro):
    """Read a use's arguments off ``pending`` (a reversed token list)."""
    arguments = []
    if macro.default is not None:
        _skip_spaces(pending)
        if pending and pending[-1] == (CHAR, "["):
            pending.pop()
            inside = []
            depth = 0
            while True:
                if not pending:
                    raise MacroError("\\%s's [ is not closed" % macro.name)
                token = pending.pop()
                if token[0] == OPEN:
                    depth += 1
                elif token[0] == CLOSE:
                    depth -= 1
                elif token == (CHAR, "]") and depth == 0:
                    break
                inside.append(token)
            arguments.append(inside)
        else:
            arguments.append(list(macro.default))
    while len(arguments) < macro.arity:
        _skip_spaces(pending)
        if not pending or pending[-1][0] in (CLOSE, PAR):
            raise MacroError("\\%s is missing an argument" % macro.name)
        token = pending.pop()
        if token[0] == OPEN:
            inside = []
            depth = 1
            while True:
                if not pending:
                    raise MacroError("\\%s's argument is not closed"
                                     % macro.name)
                token = pending.pop()
                if token[0] == OPEN:
                    depth += 1
                elif token[0] == CLOSE:
                    depth -= 1
                    if depth == 0:
                        break
                inside.append(token)
            arguments.append(inside)
        else:
            arguments.append([token])
    return arguments


def _skip_spaces(pending):
    while pending and pending[-1][0] == SPACE:
        pending.pop()


def _substitute(body, arguments):
    """The body with ``#n`` replaced by argument ``n`` and ``##`` by ``#``."""
    out = []
    index = 0
    while index < len(body):
        token = body[index]
        if token[0] == PARAM and index + 1 < len(body):
            following = body[index + 1]
            if following == (PARAM, "#"):
                out.append((PARAM, "#"))
                index += 2
                continue
            if following[0] == CHAR and following[1].isdigit():
                out.extend(arguments[int(following[1]) - 1])
                index += 2
                continue
        out.append(token)
        index += 1
    return out
