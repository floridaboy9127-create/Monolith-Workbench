"""Exact pure-Python reimplementation of BibTeX 0.99d.

This module reproduces the two halves of the ``bibtex`` program: the
``.bib`` database reader and the ``.bst`` style-language interpreter.
Given a style, the databases (in ``\\bibdata`` order) and the
``\\citation`` arguments (in ``.aux`` order), :func:`run_style` returns
the ``.bbl`` text byte for byte as the real program writes it, together
with the warnings and the non-fatal errors it reports.

Grounding
---------
Every algorithm is a transcription of Oren Patashnik's ``bibtex.web``
(version 0.99e of September 2025, which has no functional change from
0.99d) together with the TeX Live change file ``bibtex.ch`` that
produces the TeX Live 2023 ``bibtex`` binary.  WEB module numbers are
given in brackets.  The main correspondences are:

* character classes and the cmr10 ``char_width`` table [31]-[35], with
  the ``bibtex.ch`` extensions: bytes 128-255 are letters, carriage
  return is white space, every byte above 31 may appear in identifiers;
* line input [47]: lines end at ``\\n`` or ``\\r`` (each is a line
  terminator, so CR LF yields an extra empty line) and lose their
  trailing white space; scanning reads one line at a time, which is
  why an entry that starts on the last line of a database, after
  another entry on that line, is never read [223];
* ``.bib`` reading [236]-[275]: entry types, keys, fields, ``@string``,
  ``@preamble``, ``@comment``, white-space compression [249]-[261],
  macros, repeated entries, the ``*`` citation [272] and the
  cross-reference bookkeeping [263], [268], [277]-[285];
* ``.bst`` parsing [152]-[215] and execution [296]-[326];
* the built-in functions [345]-[454], including ``change.case$``
  [364]-[376], ``format.name$`` [382]-[418], ``purify$`` [430]-[433],
  ``substring$`` [437], ``text.prefix$`` [443]-[445], ``width$``
  [450]-[453] and the output line breaking of ``write$`` [321]-[324];
* the median-of-three quicksort with insertion sort for short runs and
  ties broken by citation order [301]-[306].

Integers are 32-bit two's-complement, as in the C translation of the
Pascal program: ``+``, ``-``, integer literals and ``int.to.str$``
wrap exactly as the real binary does.  ``entry.max$`` and
``global.max$`` (and the truncation of string variables) use the TeX
Live configuration values ``ent_str_size = 500`` and
``glob_str_size = 200000`` (:data:`ENT_STR_SIZE`, :data:`GLOB_STR_SIZE`).
TeX Live's ``bibtex`` grows its other arrays on demand, except the
string table and hash table (``max_strings = hash_size = 200000``): an
input creating that many distinct strings makes ``bibtex`` abort with
"Sorry---you've exceeded BibTeX's number of strings".  That abort is not
reproduced, because its exact threshold counts strings derived from the
``.aux`` file name, which :func:`run_style` does not receive.

Text handling
-------------
BibTeX works on bytes.  Every input ``str`` is encoded as UTF-8 with
the ``surrogateescape`` error handler and every output is decoded the
same way, so ``result.bbl.encode("utf-8", "surrogateescape")`` is the
exact byte string ``bibtex`` writes, even when a style cuts a multi-byte
character in half (``text.prefix$``, ``substring$`` and ``width$``
count bytes, exactly like ``bibtex``).

Messages
--------
``BblResult.warnings`` holds, in order, every message ``bibtex`` marks
as a warning, and ``BblResult.errors`` every message it marks as an
error (its final "(There were N ...)" count is the length of one of
these tuples).  Each message is the complete text ``bibtex`` prints for
it, lines joined by ``"\\n"`` and without a final newline.  Warnings
keep their ``Warning--`` prefix (every warning ``bibtex`` prints starts
with it) and, like errors, keep the location lines ``bibtex`` appends,
for instance ``--line 12 of file refs.bib`` or ``while
executing---line 1069 of file plain.bst``.  Database files are named
``<database_name>.bib`` (the extension is not repeated) and the style
``<style_name>.bst``.  ``BblResult.log`` is the whole transcript: the
warnings and errors interleaved in printing order, together with the
output of the debugging functions ``top$`` and ``stack$``; joined by
newlines it is the body of the ``.blg`` file, without its progress
lines, statistics and capacity-reallocation notes.

Messages about the ``.aux`` file (a case mismatch between two cite
keys, a second ``*``, a database given twice, a missing citation list
or database list) consist of their first line only, because there is
no ``.aux`` file whose name and line could be quoted.  Each citation
argument is processed as if it were the sole argument of its own
``\\citation`` line.

Errors in the style
-------------------
``bibtex`` distinguishes two kinds of syntax errors in a style.  A
token-level error [183]-[199] (a malformed integer or string literal,
an unknown function or a recursive reference inside a function body)
drops the offending token and parsing continues; these are reproduced
exactly and reported in ``errors``, so styles such as TeX Live's own
``opcit.bst``, which contains one, give the same ``.bbl``.  Every other
syntax error makes ``bibtex`` abandon the command and skip text up to
the next blank line [149]; :class:`StyleError` is raised for those, with
the message ``bibtex`` prints.  :class:`StyleError` is also raised for
the internal consistency failures ``bibtex`` reports as "this can't
happen", and when nested function execution exceeds
:data:`MAX_EXECUTION_DEPTH` frames, which only a style recursing through
``call.type$`` can reach (names in a function body must already be
defined) and for which the real program overflows its C stack.
Execution and parsing use explicit stacks, so no Python recursion
depends on the input.

Line length
-----------
``max_print_line`` follows TeX Live's ``setup_params``: values below 60
are raised to 60 before the line-breaking algorithm [323]-[324] runs.

The one behaviour that depends on BibTeX's hash-table layout, and hence
also on the name of the ``.aux`` file, is not reproduced either: when an
undefined macro used inside an ``@string`` definition happens to hash to
the end of the chain holding the macro being defined, ``bibtex`` also
reports it as "used in its own definition".
"""

import re
from dataclasses import dataclass

__all__ = ("StyleError", "BblResult", "run_style", "ENT_STR_SIZE",
           "GLOB_STR_SIZE", "MAX_EXECUTION_DEPTH")

ENT_STR_SIZE = 500
GLOB_STR_SIZE = 200000
MAX_EXECUTION_DEPTH = 100000

_MIN_PRINT_LINE = 3
_MAX_PRINT_LINE_FLOOR = 60
_SHORT_LIST = 10
_END_OFFSET = 4
_LONG_TOKEN = 3
_LONG_NAME = 3


class StyleError(Exception):
    """A fatal error in the style: ``bibtex`` would abort, crash, or
    abandon a command and skip text."""


@dataclass(frozen=True, slots=True)
class BblResult:
    """The outcome of :func:`run_style`.

    ``bbl`` is the ``.bbl`` text; ``warnings`` and ``errors`` are the
    messages described in the module docstring, in the order ``bibtex``
    prints them; ``cited`` lists the cite keys of the entries in their
    final processing order, as ``cite$`` yields them; ``log`` is the
    whole transcript in printing order: the warnings and errors
    interleaved, together with the output of ``top$`` and ``stack$``.
    """

    bbl: str
    warnings: tuple
    errors: tuple
    cited: tuple
    log: tuple


# ---------------------------------------------------------------------------
# Character classification [31]-[35] (with the bibtex.ch changes).

_ILLEGAL, _WHITE, _ALPHA, _NUMERIC, _SEP, _OTHER = range(6)


def _build_lex_class():
    table = [_OTHER] * 256
    for code in range(32):
        table[code] = _ILLEGAL
    table[127] = _ILLEGAL
    table[9] = _WHITE
    table[13] = _WHITE
    table[32] = _WHITE
    table[ord("~")] = _SEP
    table[ord("-")] = _SEP
    for code in range(ord("0"), ord("9") + 1):
        table[code] = _NUMERIC
    for code in range(ord("A"), ord("Z") + 1):
        table[code] = _ALPHA
    for code in range(ord("a"), ord("z") + 1):
        table[code] = _ALPHA
    for code in range(128, 256):
        table[code] = _ALPHA
    return tuple(table)


def _build_id_class():
    table = [True] * 256
    for code in range(32):
        table[code] = False
    for char in ' \t"#%\'(),={}':
        table[ord(char)] = False
    return tuple(table)


def _build_char_width():
    widths = {
        32: 278, 33: 278, 34: 500, 35: 833, 36: 500, 37: 833, 38: 778,
        39: 278, 40: 389, 41: 389, 42: 500, 43: 778, 44: 278, 45: 333,
        46: 278, 47: 500, 48: 500, 49: 500, 50: 500, 51: 500, 52: 500,
        53: 500, 54: 500, 55: 500, 56: 500, 57: 500, 58: 278, 59: 278,
        60: 278, 61: 778, 62: 472, 63: 472, 64: 778, 65: 750, 66: 708,
        67: 722, 68: 764, 69: 681, 70: 653, 71: 785, 72: 750, 73: 361,
        74: 514, 75: 778, 76: 625, 77: 917, 78: 750, 79: 778, 80: 681,
        81: 778, 82: 736, 83: 556, 84: 722, 85: 750, 86: 750, 87: 1028,
        88: 750, 89: 750, 90: 611, 91: 278, 92: 500, 93: 278, 94: 500,
        95: 278, 96: 278, 97: 500, 98: 556, 99: 444, 100: 556, 101: 444,
        102: 306, 103: 500, 104: 556, 105: 278, 106: 306, 107: 528,
        108: 278, 109: 833, 110: 556, 111: 500, 112: 556, 113: 528,
        114: 392, 115: 394, 116: 389, 117: 556, 118: 528, 119: 722,
        120: 528, 121: 528, 122: 444, 123: 500, 124: 1000, 125: 500,
        126: 500,
    }
    return tuple(widths.get(code, 0) for code in range(256))


_LEX = _build_lex_class()
_ID_LEGAL = _build_id_class()
_CHAR_WIDTH = _build_char_width()

_SS_WIDTH = 500
_AE_WIDTH = 722
_OE_WIDTH = 778
_UPPER_AE_WIDTH = 903
_UPPER_OE_WIDTH = 1014

_SPACE = 32
_DOUBLE_QUOTE = 34
_NUMBER_SIGN = 35
_COMMENT = 37
_SINGLE_QUOTE = 39
_LEFT_PAREN = 40
_RIGHT_PAREN = 41
_COMMA = 44
_MINUS_SIGN = 45
_PERIOD = 46
_COLON = 58
_EQUALS_SIGN = 61
_QUESTION_MARK = 63
_EXCLAMATION_MARK = 33
_AT_SIGN = 64
_BACKSLASH = 92
_LEFT_BRACE = 123
_RIGHT_BRACE = 125
_TIE = 126
# Entry strings end at this byte [216]: a DEL in a value truncates it.
_END_OF_STRING = b"\x7f"

# Control sequences of special characters [338].
_N_I, _N_J, _N_OE, _N_OE_UPPER, _N_AE, _N_AE_UPPER, _N_AA, _N_AA_UPPER, \
    _N_O, _N_O_UPPER, _N_L, _N_L_UPPER, _N_SS = range(13)
_CONTROL_SEQS = {
    b"i": _N_I, b"j": _N_J, b"oe": _N_OE, b"OE": _N_OE_UPPER,
    b"ae": _N_AE, b"AE": _N_AE_UPPER, b"aa": _N_AA, b"AA": _N_AA_UPPER,
    b"o": _N_O, b"O": _N_O_UPPER, b"l": _N_L, b"L": _N_L_UPPER,
    b"ss": _N_SS,
}

# Function classes [156].
_BUILT_IN, _WIZ_DEFINED, _INT_LITERAL, _STR_LITERAL, _FIELD, \
    _INT_ENTRY_VAR, _STR_ENTRY_VAR, _INT_GLOBAL_VAR, _STR_GLOBAL_VAR = range(9)
_FN_CLASS_NAMES = (
    "built-in", "wizard-defined", "integer-literal", "string-literal",
    "field", "integer-entry-variable", "string-entry-variable",
    "integer-global-variable", "string-global-variable",
)

# Literal-stack types [291].
_STK_INT, _STK_STR, _STK_FN, _STK_FIELD_MISSING, _STK_EMPTY = range(5)
_EMPTY_LITERAL = (_STK_EMPTY, None, False)
_NULL_LITERAL = (_STK_STR, b"", True)

# Built-in function numbers [333].
_BUILT_IN_NAMES = (
    b"=", b">", b"<", b"+", b"-", b"*", b":=", b"add.period$",
    b"call.type$", b"change.case$", b"chr.to.int$", b"cite$",
    b"duplicate$", b"empty$", b"format.name$", b"if$", b"int.to.chr$",
    b"int.to.str$", b"missing$", b"newline$", b"num.names$", b"pop$",
    b"preamble$", b"purify$", b"quote$", b"skip$", b"stack$",
    b"substring$", b"swap$", b"text.length$", b"text.prefix$", b"top$",
    b"type$", b"warning$", b"while$", b"width$", b"write$",
)
# The built-ins that execute other functions take the frame stack.
_CONTROL_BUILT_INS = frozenset(_BUILT_IN_NAMES.index(name) for name in
                               (b"call.type$", b"if$", b"while$"))

_BST_COMMANDS = (b"entry", b"execute", b"function", b"integers", b"iterate",
                 b"macro", b"read", b"reverse", b"sort", b"strings")
_N_BIB_COMMENT, _N_BIB_PREAMBLE, _N_BIB_STRING = range(3)
_BIB_COMMANDS = {b"comment": _N_BIB_COMMENT, b"preamble": _N_BIB_PREAMBLE,
                 b"string": _N_BIB_STRING}

# scan_identifier results [89].
_ID_NULL, _SPECIFIED_CHAR_ADJACENT, _OTHER_CHAR_ADJACENT, _WHITE_ADJACENT = \
    range(4)

# type_list markers [219].
_EMPTY_TYPE = object()
_UNDEFINED_TYPE = object()

_WIZ_FRAME = 0
_WHILE_FRAME = 1

_WARNING_MESSAGE, _ERROR_MESSAGE, _LOG_MESSAGE = range(3)

_LINE_END = re.compile(rb"\r|\n")
_WHITE_SPACE = re.compile(rb"[\t\r ]")


def _encode(text):
    return text.encode("utf-8", "surrogateescape")


def _decode(data):
    return bytes(data).decode("utf-8", "surrogateescape")


def _split_lines(data):
    """Split a file into the lines ``input_ln`` delivers [47]."""
    if not data:
        return []
    lines = _LINE_END.split(data)
    if data[-1] in (10, 13):
        lines.pop()
    return lines


def _wrap(value):
    """Reduce to a 32-bit two's-complement integer, as the C code does."""
    return ((value + 0x80000000) & 0xFFFFFFFF) - 0x80000000


def _c_div_mod(value, divisor):
    quotient = abs(value) // divisor
    if value < 0:
        quotient = -quotient
    return quotient, value - quotient * divisor


def _int_to_ascii(value):
    """``int_to_ASCII`` [198] with C integer semantics."""
    digits = bytearray()
    sign = b""
    if value < 0:
        sign = b"-"
        value = _wrap(-value)
    while True:
        value, digit = _c_div_mod(value, 10)
        digits.append((48 + digit) & 0xFF)
        if value == 0:
            break
    digits.reverse()
    return sign + bytes(digits)


def _lower_case(buf, start, length):
    if length > 0:
        buf[start:start + length] = bytes(buf[start:start + length]).lower()


def _upper_case(buf, start, length):
    if length > 0:
        buf[start:start + length] = bytes(buf[start:start + length]).upper()


class _Fn:
    """A hash-table entry of ``bst_fn_ilk``, ``integer_ilk`` or ``text_ilk``.

    ``info`` is ``fn_info``: the built-in number, an integer literal's or
    integer global variable's value, a string literal's text, or the index
    of a field, entry variable or string global variable.
    """

    __slots__ = ("name", "cls", "info", "body")

    def __init__(self, name, cls, info):
        self.name = name
        self.cls = cls
        self.info = info
        self.body = ()


class _BibAbort(Exception):
    """Unwinds to the database loop after a ``bib_err`` [221]."""


class _Interpreter:
    def __init__(self, style_text, bib_texts, citations, style_name,
                 max_print_line, min_crossrefs):
        self.style_lines = _split_lines(_encode(style_text))
        self.style_name = _decode(_encode(style_name))
        self.databases = [(_encode(name), _split_lines(_encode(text)))
                          for name, text in bib_texts]
        self.citations = [_encode(key) for key in citations]
        self.max_print_line = max_print_line
        self.min_crossrefs = min_crossrefs
        self.messages = []

        self.buffer = bytearray(2)
        self.last = 0
        self.buf_ptr1 = 0
        self.buf_ptr2 = 0
        self.lines = []
        self.line_index = 0
        self.scan_result = _ID_NULL
        self.token_value = 0

        self.fns = {}
        self.int_literals = {}
        self.str_literals = {}
        self.macros = {}
        for number, name in enumerate(_BUILT_IN_NAMES):
            self.fns[name] = _Fn(name, _BUILT_IN, number)
        self.b_default = self.fns[b"skip$"]
        self.fns[b"crossref"] = _Fn(b"crossref", _FIELD, 0)
        self.crossref_num = 0
        self.num_fields = 1
        self.num_pre_defined_fields = 1
        self.fns[b"sort.key$"] = _Fn(b"sort.key$", _STR_ENTRY_VAR, 0)
        self.sort_key_num = 0
        self.num_ent_strs = 1
        self.num_ent_ints = 0
        self.fns[b"entry.max$"] = _Fn(b"entry.max$", _INT_GLOBAL_VAR,
                                      ENT_STR_SIZE)
        self.fns[b"global.max$"] = _Fn(b"global.max$", _INT_GLOBAL_VAR,
                                       GLOB_STR_SIZE)
        self.glb_static = []
        self.glb_chars = []
        self.impl_fn_num = 0
        self.entry_seen = False
        self.read_seen = False
        self.bst_line_num = 0

        self.cite_list = []
        self.cite_ilk = {}
        self.lc_cite_ilk = {}
        self.all_entries = False
        self.all_marker = 0
        self.num_cites = 0
        self.old_num_cites = 0
        self.cite_ptr = 0
        self.bib_list = []

        self.type_list = []
        self.cite_info = []
        self.entry_exists = []
        self.field_info = []
        self.s_preamble = []
        self.bib_name = ""
        self.bib_line_num = 0
        self.at_bib_command = False
        self.command_num = 0
        self.cur_macro = b""
        self.right_outer_delim = _RIGHT_BRACE
        self.right_str_delim = _RIGHT_BRACE
        self.store_entry = False
        self.store_field = False
        self.field_name_fn = None
        self.entry_cite_ptr = 0
        self.lc_cite_loc = b""
        self.field_value = bytearray()

        self.entry_ints = []
        self.entry_strs = []
        self.sorted_cites = []
        self.lit_stack = []
        self.mess_with_entries = False
        self.out_buf = bytearray()
        self.out_no_white_until = 0
        self.bbl_lines = []
        self.brace_level = 0
        self.prev_colon = False
        self.name_sep_char = {}

    # ------------------------------------------------------------------
    # Messages.

    def _warning(self, text):
        self.messages.append((_WARNING_MESSAGE, text))

    def _error(self, text):
        self.messages.append((_ERROR_MESSAGE, text))

    def _log_only(self, text):
        self.messages.append((_LOG_MESSAGE, text))

    def _confusion(self, text):
        raise StyleError(text + "---this can't happen\n"
                         "*Please notify the BibTeX maintainer*")

    def _bad_input_line(self):
        """The two lines of ``print_bad_input_line`` [95]."""
        before = bytes(_SPACE if _LEX[code] == _WHITE else code
                       for code in self.buffer[:self.buf_ptr2])
        after = bytes(_SPACE if _LEX[code] == _WHITE else code
                      for code in self.buffer[self.buf_ptr2:self.last])
        text = " : " + _decode(before) + "\n : " + " " * self.buf_ptr2 \
            + _decode(after)
        if all(_LEX[code] == _WHITE for code in self.buffer[:self.buf_ptr2]):
            text += "\n(Error may have been on previous line)"
        return text

    def _token(self):
        return bytes(self.buffer[self.buf_ptr1:self.buf_ptr2])

    def _scan_char_text(self):
        return _decode(bytes((self.buffer[self.buf_ptr2],)))

    # ------------------------------------------------------------------
    # Line input and scanning [47], [83]-[94].

    def _input_ln(self):
        self.last = 0
        if self.line_index >= len(self.lines):
            return False
        line = self.lines[self.line_index]
        self.line_index += 1
        length = len(line)
        if len(self.buffer) < length + 2:
            self.buffer.extend(bytes(length + 2 - len(self.buffer)))
        self.buffer[:length] = line
        while length > 0 and _LEX[line[length - 1]] == _WHITE:
            length -= 1
        self.last = length
        return True

    def _scan_char(self):
        return self.buffer[self.buf_ptr2]

    def _scan1(self, char1):
        self.buf_ptr1 = self.buf_ptr2
        buf = self.buffer
        while buf[self.buf_ptr2] != char1 and self.buf_ptr2 < self.last:
            self.buf_ptr2 += 1
        return self.buf_ptr2 < self.last

    def _scan1_white(self, char1):
        self.buf_ptr1 = self.buf_ptr2
        buf = self.buffer
        while (_LEX[buf[self.buf_ptr2]] != _WHITE
               and buf[self.buf_ptr2] != char1
               and self.buf_ptr2 < self.last):
            self.buf_ptr2 += 1
        return self.buf_ptr2 < self.last

    def _scan2(self, char1, char2):
        self.buf_ptr1 = self.buf_ptr2
        buf = self.buffer
        while (buf[self.buf_ptr2] != char1 and buf[self.buf_ptr2] != char2
               and self.buf_ptr2 < self.last):
            self.buf_ptr2 += 1
        return self.buf_ptr2 < self.last

    def _scan2_white(self, char1, char2):
        self.buf_ptr1 = self.buf_ptr2
        buf = self.buffer
        while (buf[self.buf_ptr2] != char1 and buf[self.buf_ptr2] != char2
               and _LEX[buf[self.buf_ptr2]] != _WHITE
               and self.buf_ptr2 < self.last):
            self.buf_ptr2 += 1
        return self.buf_ptr2 < self.last

    def _scan3(self, char1, char2, char3):
        self.buf_ptr1 = self.buf_ptr2
        buf = self.buffer
        while (buf[self.buf_ptr2] != char1 and buf[self.buf_ptr2] != char2
               and buf[self.buf_ptr2] != char3
               and self.buf_ptr2 < self.last):
            self.buf_ptr2 += 1
        return self.buf_ptr2 < self.last

    def _scan_alpha(self):
        self.buf_ptr1 = self.buf_ptr2
        buf = self.buffer
        while _LEX[buf[self.buf_ptr2]] == _ALPHA and self.buf_ptr2 < self.last:
            self.buf_ptr2 += 1
        return self.buf_ptr2 > self.buf_ptr1

    def _scan_identifier(self, char1, char2, char3):
        self.buf_ptr1 = self.buf_ptr2
        buf = self.buffer
        if _LEX[buf[self.buf_ptr2]] != _NUMERIC:
            while _ID_LEGAL[buf[self.buf_ptr2]] and self.buf_ptr2 < self.last:
                self.buf_ptr2 += 1
        char = buf[self.buf_ptr2]
        if self.buf_ptr2 == self.buf_ptr1:
            self.scan_result = _ID_NULL
        elif _LEX[char] == _WHITE or self.buf_ptr2 == self.last:
            self.scan_result = _WHITE_ADJACENT
        elif char in (char1, char2, char3):
            self.scan_result = _SPECIFIED_CHAR_ADJACENT
        else:
            self.scan_result = _OTHER_CHAR_ADJACENT

    def _scan_nonneg_integer(self):
        self.buf_ptr1 = self.buf_ptr2
        self.token_value = 0
        buf = self.buffer
        while _LEX[buf[self.buf_ptr2]] == _NUMERIC and self.buf_ptr2 < self.last:
            self.token_value = _wrap(self.token_value * 10
                                     + buf[self.buf_ptr2] - 48)
            self.buf_ptr2 += 1
        return self.buf_ptr2 > self.buf_ptr1

    def _scan_integer(self):
        self.buf_ptr1 = self.buf_ptr2
        buf = self.buffer
        sign_length = 0
        if buf[self.buf_ptr2] == _MINUS_SIGN:
            sign_length = 1
            self.buf_ptr2 += 1
        self.token_value = 0
        while _LEX[buf[self.buf_ptr2]] == _NUMERIC and self.buf_ptr2 < self.last:
            self.token_value = _wrap(self.token_value * 10
                                     + buf[self.buf_ptr2] - 48)
            self.buf_ptr2 += 1
        if sign_length:
            self.token_value = _wrap(-self.token_value)
        return self.buf_ptr2 - self.buf_ptr1 != sign_length

    def _scan_white_space(self):
        buf = self.buffer
        while _LEX[buf[self.buf_ptr2]] == _WHITE and self.buf_ptr2 < self.last:
            self.buf_ptr2 += 1
        return self.buf_ptr2 < self.last

    def _lower_token(self):
        _lower_case(self.buffer, self.buf_ptr1, self.buf_ptr2 - self.buf_ptr1)

    # ------------------------------------------------------------------
    # The citation list [132]-[138] and the end-of-.aux checks [145].

    def _read_citations(self):
        citation_seen = False
        for key in self.citations:
            citation_seen = True
            if key == b"*":
                if self.all_entries:
                    self._error("Multiple inclusions of entire database")
                else:
                    self.all_entries = True
                    self.all_marker = len(self.cite_list)
                continue
            lc_key = key.lower()
            if lc_key in self.lc_cite_ilk:
                if key not in self.cite_ilk:
                    first = self.cite_list[
                        self.cite_ilk[self.lc_cite_ilk[lc_key]]]
                    self._error("Case mismatch error between cite keys "
                                + _decode(key) + " and " + _decode(first))
            else:
                self.cite_ilk[key] = len(self.cite_list)
                self.lc_cite_ilk[lc_key] = key
                self.cite_list.append(key)
        seen_names = set()
        for name, lines in self.databases:
            if name in seen_names:
                self._error("This database file appears more than once: "
                            + self._bib_file_name(name))
                continue
            seen_names.add(name)
            self.bib_list.append((name, lines))
        self.num_cites = len(self.cite_list)
        if not citation_seen:
            self._error("I found no \\citation commands")
        elif self.num_cites == 0 and not self.all_entries:
            self._error("I found no cite keys")
        if not self.databases:
            self._error("I found no \\bibdata command")

    @staticmethod
    def _bib_file_name(name):
        text = _decode(name)
        if name.endswith(b".bib"):
            return text
        return text + ".bib"

    # ------------------------------------------------------------------
    # Reading the style file [149]-[215].

    def _bst_ln_num(self):
        return "--line " + str(self.bst_line_num) + " of file " \
            + self.style_name + ".bst"

    def _bst_err(self, text):
        raise StyleError(text + "-" + self._bst_ln_num() + "\n"
                         + self._bad_input_line())

    def _eat_bst_white_space(self):
        while True:
            if self._scan_white_space() and self._scan_char() != _COMMENT:
                return True
            if not self._input_ln():
                return False
            self.bst_line_num += 1
            self.buf_ptr2 = 0

    def _eat_bst_white_and_eof_check(self, command):
        if not self._eat_bst_white_space():
            self._bst_err("Illegal end of style file in command: " + command)

    def _bst_identifier_scan(self, command):
        self._scan_identifier(_RIGHT_BRACE, _COMMENT, _COMMENT)
        if self.scan_result in (_WHITE_ADJACENT, _SPECIFIED_CHAR_ADJACENT):
            return
        if self.scan_result == _ID_NULL:
            self._bst_err('"' + self._scan_char_text()
                          + '" begins identifier, command: ' + command)
        self._bst_err('"' + self._scan_char_text()
                      + '" immediately follows identifier, command: '
                      + command)

    def _bst_get_and_check_left_brace(self, command):
        if self._scan_char() != _LEFT_BRACE:
            self._bst_err('"{" is missing in command: ' + command)
        self.buf_ptr2 += 1

    def _bst_get_and_check_right_brace(self, command):
        if self._scan_char() != _RIGHT_BRACE:
            self._bst_err('"}" is missing in command: ' + command)
        self.buf_ptr2 += 1

    def _insert_new_fn(self, cls, info):
        """Insert the current token as a new function [169]."""
        self._lower_token()
        name = self._token()
        seen = self.fns.get(name)
        if seen is not None:
            self._bst_err(_decode(name) + ' is already a type "'
                          + _FN_CLASS_NAMES[seen.cls] + '" function name\n')
        fn = _Fn(name, cls, info)
        self.fns[name] = fn
        return fn

    def _read_style(self):
        self.lines = self.style_lines
        self.line_index = 0
        self.bst_line_num = 0
        self.buf_ptr2 = self.last
        while self._eat_bst_white_space():
            self._get_bst_command_and_process()

    def _get_bst_command_and_process(self):
        if not self._scan_alpha():
            self._bst_err('"' + self._scan_char_text()
                          + "\" can't start a style-file command")
        self._lower_token()
        command = self._token()
        if command not in _BST_COMMANDS:
            self._bst_err(_decode(command)
                          + " is an illegal style-file command")
        getattr(self, "_bst_" + command.decode("ascii") + "_command")()

    def _scan_variable_list(self, command, cls, counter_name):
        self._bst_get_and_check_left_brace(command)
        self._eat_bst_white_and_eof_check(command)
        while self._scan_char() != _RIGHT_BRACE:
            self._bst_identifier_scan(command)
            number = getattr(self, counter_name)
            self._insert_new_fn(cls, number)
            setattr(self, counter_name, number + 1)
            self._eat_bst_white_and_eof_check(command)
        self.buf_ptr2 += 1

    def _bst_entry_command(self):
        if self.entry_seen:
            self._bst_err("Illegal, another entry command")
        self.entry_seen = True
        self._eat_bst_white_and_eof_check("entry")
        self._scan_variable_list("entry", _FIELD, "num_fields")
        self._eat_bst_white_and_eof_check("entry")
        if self.num_fields == self.num_pre_defined_fields:
            self._warning("Warning--I didn't find any fields"
                          + self._bst_ln_num())
        self._scan_variable_list("entry", _INT_ENTRY_VAR, "num_ent_ints")
        self._eat_bst_white_and_eof_check("entry")
        self._scan_variable_list("entry", _STR_ENTRY_VAR, "num_ent_strs")

    def _bad_argument_token(self):
        """Return the function named by the current token [177]."""
        self._lower_token()
        name = self._token()
        fn = self.fns.get(name)
        if fn is None:
            self._bst_err(_decode(name) + " is an unknown function")
        if fn.cls not in (_BUILT_IN, _WIZ_DEFINED):
            self._bst_err(_decode(name) + " has bad function type "
                          + _FN_CLASS_NAMES[fn.cls])
        return fn

    def _scan_command_argument(self, command):
        if not self.read_seen:
            self._bst_err("Illegal, " + command
                          + " command before read command")
        self._eat_bst_white_and_eof_check(command)
        self._bst_get_and_check_left_brace(command)
        self._eat_bst_white_and_eof_check(command)
        self._bst_identifier_scan(command)
        fn = self._bad_argument_token()
        self._eat_bst_white_and_eof_check(command)
        self._bst_get_and_check_right_brace(command)
        return fn

    def _bst_execute_command(self):
        fn = self._scan_command_argument("execute")
        self.lit_stack.clear()
        self.mess_with_entries = False
        self._execute(fn)
        self._check_command_execution()

    def _bst_iterate_command(self):
        fn = self._scan_command_argument("iterate")
        self.lit_stack.clear()
        self.mess_with_entries = True
        for sort_cite_ptr in range(self.num_cites):
            self.cite_ptr = self.sorted_cites[sort_cite_ptr]
            self._execute(fn)
            self._check_command_execution()

    def _bst_reverse_command(self):
        fn = self._scan_command_argument("reverse")
        self.lit_stack.clear()
        self.mess_with_entries = True
        for sort_cite_ptr in range(self.num_cites - 1, -1, -1):
            self.cite_ptr = self.sorted_cites[sort_cite_ptr]
            self._execute(fn)
            self._check_command_execution()

    def _bst_sort_command(self):
        if not self.read_seen:
            self._bst_err("Illegal, sort command before read command")
        if self.num_cites > 1:
            self._quick_sort(0, self.num_cites - 1)

    def _bst_function_command(self):
        self._eat_bst_white_and_eof_check("function")
        self._bst_get_and_check_left_brace("function")
        self._eat_bst_white_and_eof_check("function")
        self._bst_identifier_scan("function")
        wiz = self._insert_new_fn(_WIZ_DEFINED, 0)
        if wiz.name == b"default.type":
            self.b_default = wiz
        self._eat_bst_white_and_eof_check("function")
        self._bst_get_and_check_right_brace("function")
        self._eat_bst_white_and_eof_check("function")
        self._bst_get_and_check_left_brace("function")
        self._scan_fn_def(wiz)

    def _skip_token(self, text):
        """``skip_token`` [183]: a token-level error; the token is dropped
        from the definition and scanning resumes after it."""
        self._error(text + "-" + self._bst_ln_num())
        self._scan2_white(_RIGHT_BRACE, _COMMENT)

    def _literal_end_ok(self):
        char = self._scan_char()
        if (_LEX[char] != _WHITE and self.buf_ptr2 < self.last
                and char != _RIGHT_BRACE and char != _COMMENT):
            self._skip_token('"' + self._scan_char_text()
                             + "\" can't follow a literal")
            return False
        return True

    def _lookup_defined_fn(self, wiz):
        """[192], [199]: the named function, or None after a skip."""
        self._scan2_white(_RIGHT_BRACE, _COMMENT)
        self._lower_token()
        name = self._token()
        fn = self.fns.get(name)
        if fn is None:
            self._skip_token(_decode(name) + " is an unknown function")
        elif fn is wiz:
            self._skip_token("Curse you, wizard, before you recurse me:\n"
                             "function " + _decode(name)
                             + " is illegal in its own definition\n")
            return None
        return fn

    def _scan_fn_def(self, wiz):
        """``scan_fn_def`` [187]-[200] with an explicit stack of the
        functions being defined (implicit functions nest)."""
        stack = [(wiz, [])]
        self._eat_bst_white_and_eof_check("function")
        while True:
            fn, body = stack[-1]
            char = self._scan_char()
            if char == _RIGHT_BRACE:
                fn.body = tuple(body)
                self.buf_ptr2 += 1
                stack.pop()
                if not stack:
                    return
            elif char == _NUMBER_SIGN:
                self.buf_ptr2 += 1
                if not self._scan_integer():
                    self._skip_token("Illegal integer in integer literal")
                else:
                    text = self._token()
                    literal = self.int_literals.get(text)
                    if literal is None:
                        literal = _Fn(text, _INT_LITERAL, self.token_value)
                        self.int_literals[text] = literal
                    if self._literal_end_ok():
                        body.append((False, literal))
            elif char == _DOUBLE_QUOTE:
                self.buf_ptr2 += 1
                if not self._scan1(_DOUBLE_QUOTE):
                    self._skip_token("No `\"' to end string literal")
                else:
                    literal = self._str_literal(self._token())
                    self.buf_ptr2 += 1
                    if self._literal_end_ok():
                        body.append((False, literal))
            elif char == _SINGLE_QUOTE:
                self.buf_ptr2 += 1
                target = self._lookup_defined_fn(wiz)
                if target is not None:
                    body.append((True, target))
            elif char == _LEFT_BRACE:
                name = b"'" + str(self.impl_fn_num).encode("ascii")
                implicit = _Fn(name, _WIZ_DEFINED, 0)
                self.fns[name] = implicit
                self.impl_fn_num += 1
                body.append((True, implicit))
                self.buf_ptr2 += 1
                stack.append((implicit, []))
            else:
                target = self._lookup_defined_fn(wiz)
                if target is not None:
                    body.append((False, target))
            self._eat_bst_white_and_eof_check("function")

    def _str_literal(self, text):
        literal = self.str_literals.get(text)
        if literal is None:
            literal = _Fn(text, _STR_LITERAL, text)
            self.str_literals[text] = literal
        return literal

    def _bst_integers_command(self):
        self._eat_bst_white_and_eof_check("integers")
        self._bst_get_and_check_left_brace("integers")
        self._eat_bst_white_and_eof_check("integers")
        while self._scan_char() != _RIGHT_BRACE:
            self._bst_identifier_scan("integers")
            self._insert_new_fn(_INT_GLOBAL_VAR, 0)
            self._eat_bst_white_and_eof_check("integers")
        self.buf_ptr2 += 1

    def _bst_strings_command(self):
        self._eat_bst_white_and_eof_check("strings")
        self._bst_get_and_check_left_brace("strings")
        self._eat_bst_white_and_eof_check("strings")
        while self._scan_char() != _RIGHT_BRACE:
            self._bst_identifier_scan("strings")
            self._insert_new_fn(_STR_GLOBAL_VAR, len(self.glb_static))
            self.glb_static.append(None)
            self.glb_chars.append(b"")
            self._eat_bst_white_and_eof_check("strings")
        self.buf_ptr2 += 1

    def _bst_macro_command(self):
        if self.read_seen:
            self._bst_err("Illegal, macro command after read command")
        self._eat_bst_white_and_eof_check("macro")
        self._bst_get_and_check_left_brace("macro")
        self._eat_bst_white_and_eof_check("macro")
        self._bst_identifier_scan("macro")
        self._lower_token()
        name = self._token()
        if name in self.macros:
            self._bst_err(_decode(name) + " is already defined as a macro")
        self._eat_bst_white_and_eof_check("macro")
        self._bst_get_and_check_right_brace("macro")
        self._eat_bst_white_and_eof_check("macro")
        self._bst_get_and_check_left_brace("macro")
        self._eat_bst_white_and_eof_check("macro")
        if self._scan_char() != _DOUBLE_QUOTE:
            self._bst_err('A macro definition must be "-delimited')
        self.buf_ptr2 += 1
        if not self._scan1(_DOUBLE_QUOTE):
            self._bst_err("There's no `\"' to end macro definition")
        self.macros[name] = self._str_literal(self._token()).info
        self.buf_ptr2 += 1
        self._eat_bst_white_and_eof_check("macro")
        self._bst_get_and_check_right_brace("macro")

    def _bst_read_command(self):
        if self.read_seen:
            self._bst_err("Illegal, another read command")
        self.read_seen = True
        if not self.entry_seen:
            self._bst_err("Illegal, read command before entry command")
        saved_ptr1 = self.buf_ptr2
        saved_ptr2 = self.last
        saved_text = bytes(self.buffer[saved_ptr1:saved_ptr2])
        saved_lines = self.lines
        saved_index = self.line_index
        self._read_databases()
        self.lines = saved_lines
        self.line_index = saved_index
        self.buf_ptr2 = saved_ptr1
        self.last = saved_ptr2
        self.buffer[saved_ptr1:saved_ptr2] = saved_text

    # ------------------------------------------------------------------
    # Reading the database files [223]-[285].

    def _bib_ln_num(self):
        return "--line " + str(self.bib_line_num) + " of file " \
            + self.bib_name

    def _bib_err(self, text):
        self._error(text + "-" + self._bib_ln_num() + "\n"
                    + self._bad_input_line()
                    + "\nI'm skipping whatever remains of this "
                    + ("command" if self.at_bib_command else "entry"))
        raise _BibAbort

    def _bib_warn_newline(self, text):
        self._warning(text + "\n" + self._bib_ln_num())

    def _macro_name_warning(self, text):
        self._bib_warn_newline('Warning--string name "' + _decode(self._token())
                               + '" is ' + text)

    def _eat_bib_white_space(self):
        while not self._scan_white_space():
            if not self._input_ln():
                return False
            self.bib_line_num += 1
            self.buf_ptr2 = 0
        return True

    def _eat_bib_white_and_eof_check(self):
        if not self._eat_bib_white_space():
            self._bib_err("Illegal end of database file")

    def _bib_one_of_two_expected_err(self, char1, char2):
        self._bib_err("I was expecting a `" + chr(char1) + "' or a `"
                      + chr(char2) + "'")

    def _bib_identifier_scan_check(self, what):
        if self.scan_result in (_WHITE_ADJACENT, _SPECIFIED_CHAR_ADJACENT):
            return
        if self.scan_result == _ID_NULL:
            self._bib_err("You're missing " + what)
        self._bib_err('"' + self._scan_char_text() + '" immediately follows '
                      + what)

    def _ensure_cite(self, index):
        while len(self.cite_list) <= index:
            self.cite_list.append(b"")
        while len(self.type_list) <= index:
            self.type_list.append(_EMPTY_TYPE)
            self.cite_info.append(0)
            self.entry_exists.append(False)
            self.field_info.append([None] * self.num_fields)

    def _add_database_cite(self, cite_loc):
        """``add_database_cite`` [265]; returns the new cite number."""
        new_cite = self.cite_ptr
        self._ensure_cite(new_cite)
        self.cite_list[new_cite] = cite_loc
        self.cite_ilk[cite_loc] = new_cite
        self.lc_cite_ilk[self.lc_cite_loc] = cite_loc
        self.cite_ptr += 1
        return new_cite

    def _read_databases(self):
        self.old_num_cites = self.num_cites
        self.type_list = [_EMPTY_TYPE] * self.num_cites
        self.cite_info = [0] * self.num_cites
        self.entry_exists = [False] * self.num_cites
        self.field_info = [[None] * self.num_fields
                           for _ in range(self.num_cites)]
        if self.all_entries:
            for cite in range(self.all_marker, self.old_num_cites):
                self.cite_info[cite] = self.cite_list[cite]
            self.cite_ptr = self.all_marker
        else:
            self.cite_ptr = self.num_cites
        for name, lines in self.bib_list:
            self.bib_name = self._bib_file_name(name)
            self.lines = lines
            self.line_index = 0
            self.bib_line_num = 0
            self.buf_ptr2 = self.last
            while self.line_index < len(self.lines):
                try:
                    self._get_bib_command_or_entry_and_process()
                except _BibAbort:
                    pass
        self.num_cites = self.cite_ptr
        self._ensure_cite(max(self.num_cites, self.old_num_cites) - 1)
        self._finish_cite_list()

    def _get_bib_command_or_entry_and_process(self):
        self.at_bib_command = False
        while not self._scan1(_AT_SIGN):
            if not self._input_ln():
                return
            self.bib_line_num += 1
            self.buf_ptr2 = 0
        self.buf_ptr2 += 1
        self._eat_bib_white_and_eof_check()
        self._scan_identifier(_LEFT_BRACE, _LEFT_PAREN, _LEFT_PAREN)
        self._bib_identifier_scan_check("an entry type")
        self._lower_token()
        name = self._token()
        command = _BIB_COMMANDS.get(name)
        if command is not None:
            self.at_bib_command = True
            self.command_num = command
            if command == _N_BIB_PREAMBLE:
                self._bib_preamble_command()
            elif command == _N_BIB_STRING:
                self._bib_string_command()
            return
        entry_type = self.fns.get(name)
        if entry_type is not None and entry_type.cls != _WIZ_DEFINED:
            entry_type = None
        self._eat_bib_white_and_eof_check()
        self._scan_entry_key(entry_type)
        self._eat_bib_white_and_eof_check()
        self._scan_entry_fields()

    def _scan_left_outer_delim(self):
        char = self._scan_char()
        if char == _LEFT_BRACE:
            self.right_outer_delim = _RIGHT_BRACE
        elif char == _LEFT_PAREN:
            self.right_outer_delim = _RIGHT_PAREN
        else:
            self._bib_one_of_two_expected_err(_LEFT_BRACE, _LEFT_PAREN)
        self.buf_ptr2 += 1

    def _bib_preamble_command(self):
        self._eat_bib_white_and_eof_check()
        self._scan_left_outer_delim()
        self._eat_bib_white_and_eof_check()
        self.store_field = True
        self._scan_and_store_the_field_value_and_eat_white()
        if self._scan_char() != self.right_outer_delim:
            self._bib_err('Missing "' + chr(self.right_outer_delim)
                          + '" in preamble command')
        self.buf_ptr2 += 1

    def _bib_string_command(self):
        self._eat_bib_white_and_eof_check()
        self._scan_left_outer_delim()
        self._eat_bib_white_and_eof_check()
        self._scan_identifier(_EQUALS_SIGN, _EQUALS_SIGN, _EQUALS_SIGN)
        self._bib_identifier_scan_check("a string name")
        self._lower_token()
        self.cur_macro = self._token()
        self.macros[self.cur_macro] = self.cur_macro
        self._eat_bib_white_and_eof_check()
        if self._scan_char() != _EQUALS_SIGN:
            self._bib_err('I was expecting an "="')
        self.buf_ptr2 += 1
        self._eat_bib_white_and_eof_check()
        self.store_field = True
        self._scan_and_store_the_field_value_and_eat_white()
        if self._scan_char() != self.right_outer_delim:
            self._bib_err('Missing "' + chr(self.right_outer_delim)
                          + '" in string command')
        self.buf_ptr2 += 1

    def _scan_and_store_the_field_value_and_eat_white(self):
        self.field_value = bytearray()
        self._scan_a_field_token_and_eat_white()
        while self._scan_char() == _NUMBER_SIGN:
            self.buf_ptr2 += 1
            self._eat_bib_white_and_eof_check()
            self._scan_a_field_token_and_eat_white()
        if self.store_field:
            self._store_field_value()

    def _scan_a_field_token_and_eat_white(self):
        char = self._scan_char()
        if char == _LEFT_BRACE:
            self.right_str_delim = _RIGHT_BRACE
            self._scan_balanced_braces()
        elif char == _DOUBLE_QUOTE:
            self.right_str_delim = _DOUBLE_QUOTE
            self._scan_balanced_braces()
        elif _LEX[char] == _NUMERIC:
            self._scan_nonneg_integer()
            if self.store_field:
                self.field_value += self.buffer[self.buf_ptr1:self.buf_ptr2]
        else:
            self._scan_macro_name()
        self._eat_bib_white_and_eof_check()

    def _check_for_and_compress_bib_white_space(self):
        if (_LEX[self._scan_char()] == _WHITE
                or self.buf_ptr2 == self.last):
            self.field_value.append(_SPACE)
            while not self._scan_white_space():
                if not self._input_ln():
                    self._bib_err("Illegal end of database file")
                self.bib_line_num += 1
                self.buf_ptr2 = 0

    def _scan_balanced_braces(self):
        self.buf_ptr2 += 1
        self._check_for_and_compress_bib_white_space()
        value = self.field_value
        if len(value) > 1 and value[-1] == _SPACE and value[-2] == _SPACE:
            del value[-1]
        delim = self.right_str_delim
        if self.store_field:
            while self._scan_char() != delim:
                char = self._scan_char()
                if char == _RIGHT_BRACE:
                    self._bib_err("Unbalanced braces")
                value.append(char)
                self.buf_ptr2 += 1
                self._check_for_and_compress_bib_white_space()
                if char == _LEFT_BRACE:
                    level = 1
                    while level > 0:
                        char = self._scan_char()
                        if char == _RIGHT_BRACE:
                            level -= 1
                        elif char == _LEFT_BRACE:
                            level += 1
                        value.append(char)
                        self.buf_ptr2 += 1
                        self._check_for_and_compress_bib_white_space()
        else:
            while self._scan_char() != delim:
                char = self._scan_char()
                if char == _LEFT_BRACE:
                    level = 1
                    self.buf_ptr2 += 1
                    self._eat_bib_white_and_eof_check()
                    while level > 0:
                        char = self._scan_char()
                        if char == _RIGHT_BRACE:
                            level -= 1
                            self.buf_ptr2 += 1
                            self._eat_bib_white_and_eof_check()
                        elif char == _LEFT_BRACE:
                            level += 1
                            self.buf_ptr2 += 1
                            self._eat_bib_white_and_eof_check()
                        else:
                            self.buf_ptr2 += 1
                            if not self._scan2(_RIGHT_BRACE, _LEFT_BRACE):
                                self._eat_bib_white_and_eof_check()
                elif char == _RIGHT_BRACE:
                    self._bib_err("Unbalanced braces")
                else:
                    self.buf_ptr2 += 1
                    if not self._scan3(delim, _LEFT_BRACE, _RIGHT_BRACE):
                        self._eat_bib_white_and_eof_check()
        self.buf_ptr2 += 1

    def _scan_macro_name(self):
        self._scan_identifier(_COMMA, self.right_outer_delim, _NUMBER_SIGN)
        self._bib_identifier_scan_check("a field part")
        if not self.store_field:
            return
        self._lower_token()
        name = self._token()
        definition = self.macros.get(name)
        store_token = True
        if (self.at_bib_command and self.command_num == _N_BIB_STRING
                and name == self.cur_macro):
            store_token = False
            self._macro_name_warning("used in its own definition")
        if definition is None:
            store_token = False
            self._macro_name_warning("undefined")
        if store_token:
            value = self.field_value
            start = 0
            end = len(definition)
            if not value and end > 0 and _LEX[definition[0]] == _WHITE:
                value.append(_SPACE)
                start = 1
                while start < end and _LEX[definition[start]] == _WHITE:
                    start += 1
            for char in definition[start:end]:
                if _LEX[char] != _WHITE:
                    value.append(char)
                elif value[-1] != _SPACE:
                    value.append(_SPACE)

    def _store_field_value(self):
        value = self.field_value
        if not self.at_bib_command and value and value[-1] == _SPACE:
            del value[-1]
        start = 0
        if not self.at_bib_command and value and value[0] == _SPACE:
            start = 1
        text = bytes(value[start:])
        if self.at_bib_command:
            if self.command_num == _N_BIB_PREAMBLE:
                self.s_preamble.append(text)
            else:
                self.macros[self.cur_macro] = text
            return
        row = self.field_info[self.entry_cite_ptr]
        field_number = self.field_name_fn.info
        if row[field_number] is not None:
            self._bib_warn_newline(
                "Warning--I'm ignoring "
                + _decode(self.cite_list[self.entry_cite_ptr]) + "'s extra \""
                + _decode(self.field_name_fn.name) + '" field')
            return
        row[field_number] = text
        if field_number == self.crossref_num and not self.all_entries:
            self.lc_cite_loc = text.lower()
            cite_loc = self.lc_cite_ilk.get(self.lc_cite_loc)
            if cite_loc is not None:
                parent = self.cite_ilk[cite_loc]
                if parent >= self.old_num_cites:
                    self.cite_info[parent] += 1
            else:
                new_cite = self._add_database_cite(text)
                self.cite_info[new_cite] = 1

    def _scan_entry_key(self, entry_type):
        self._scan_left_outer_delim()
        self._eat_bib_white_and_eof_check()
        if self.right_outer_delim == _RIGHT_PAREN:
            self._scan1_white(_COMMA)
        else:
            self._scan2_white(_COMMA, _RIGHT_BRACE)
        key = self._token()
        lc_key = key.lower()
        self.lc_cite_loc = lc_key
        cite_loc = self.lc_cite_ilk.get(lc_key)
        found = cite_loc is not None
        if found:
            self.entry_cite_ptr = self.cite_ilk[cite_loc]
            self._check_duplicate_entry(key, lc_key)
        self.store_entry = True
        if self.all_entries:
            self._put_cite_key_in_its_place(key, found)
        elif not found:
            self.store_entry = False
        if self.store_entry:
            if entry_type is not None:
                self.type_list[self.entry_cite_ptr] = entry_type
            else:
                self.type_list[self.entry_cite_ptr] = _UNDEFINED_TYPE
                self._bib_warn_newline('Warning--entry type for "'
                                       + _decode(key)
                                       + "\" isn't style-file defined")

    def _check_duplicate_entry(self, key, lc_key):
        """[267]-[270]."""
        cite = self.entry_cite_ptr
        if (not self.all_entries or cite < self.all_marker
                or cite >= self.old_num_cites):
            if self.type_list[cite] is _EMPTY_TYPE:
                if not self.all_entries and cite >= self.old_num_cites:
                    if key not in self.cite_ilk:
                        self.lc_cite_ilk[lc_key] = key
                        self.cite_ilk[key] = cite
                        self.cite_list[cite] = key
                return
        elif not self.entry_exists[cite]:
            if self.cite_info[cite].lower() == lc_key:
                return
        if self.type_list[cite] is _EMPTY_TYPE:
            self._confusion("The cite list is messed up")
        self._bib_err("Repeated entry")

    def _put_cite_key_in_its_place(self, key, found):
        """[272]."""
        if found:
            if self.entry_cite_ptr < self.all_marker:
                return
            self.entry_exists[self.entry_cite_ptr] = True
            cite_loc = self.lc_cite_ilk[self.lc_cite_loc]
        else:
            cite_loc = key
        self.entry_cite_ptr = self._add_database_cite(cite_loc)

    def _scan_entry_fields(self):
        delim = self.right_outer_delim
        while self._scan_char() != delim:
            if self._scan_char() != _COMMA:
                self._bib_one_of_two_expected_err(_COMMA, delim)
            self.buf_ptr2 += 1
            self._eat_bib_white_and_eof_check()
            if self._scan_char() == delim:
                break
            self._scan_identifier(_EQUALS_SIGN, _EQUALS_SIGN, _EQUALS_SIGN)
            self._bib_identifier_scan_check("a field name")
            self.store_field = False
            if self.store_entry:
                self._lower_token()
                fn = self.fns.get(self._token())
                if fn is not None and fn.cls == _FIELD:
                    self.store_field = True
                    self.field_name_fn = fn
            self._eat_bib_white_and_eof_check()
            if self._scan_char() != _EQUALS_SIGN:
                self._bib_err('I was expecting an "="')
            self.buf_ptr2 += 1
            self._eat_bib_white_and_eof_check()
            self._scan_and_store_the_field_value_and_eat_white()
        self.buf_ptr2 += 1

    def _find_cite_locs(self, cite_str):
        """``find_cite_locs_for_this_cite_key`` [278]: the lower-case key
        and whether it is on the cite list."""
        lc_key = cite_str.lower()
        return lc_key, lc_key in self.lc_cite_ilk

    def _bad_cross_reference(self, child, parent):
        return ('--entry "' + _decode(self.cite_list[child]) + '"\n'
                + 'refers to entry "' + _decode(parent))

    def _finish_cite_list(self):
        """[276]-[290]."""
        fields = self.field_info
        crossref = self.crossref_num
        for cite in range(self.num_cites):
            value = fields[cite][crossref]
            if value is None:
                continue
            lc_key, found = self._find_cite_locs(value)
            if not found:
                continue
            cite_loc = self.lc_cite_ilk[lc_key]
            fields[cite][crossref] = cite_loc
            row = fields[cite]
            parent_row = fields[self.cite_ilk[cite_loc]]
            for field in range(self.num_pre_defined_fields, self.num_fields):
                if row[field] is None:
                    row[field] = parent_row[field]
        for cite in range(self.num_cites):
            value = fields[cite][crossref]
            if value is None:
                continue
            lc_key, found = self._find_cite_locs(value)
            if not found:
                self._error("A bad cross reference-"
                            + self._bad_cross_reference(cite, value)
                            + "\", which doesn't exist")
                fields[cite][crossref] = None
                continue
            parent = self.cite_ilk[self.lc_cite_ilk[lc_key]]
            if self.type_list[parent] is _EMPTY_TYPE:
                self._error("A bad cross reference-"
                            + self._bad_cross_reference(cite, value)
                            + "\", which doesn't exist")
                fields[cite][crossref] = None
                continue
            if fields[parent][crossref] is not None:
                self._warning("Warning--you've nested cross references"
                              + self._bad_cross_reference(
                                  cite, self.cite_list[parent])
                              + '", which also refers to something')
            if (not self.all_entries and parent >= self.old_num_cites
                    and self.cite_info[parent] < self.min_crossrefs):
                fields[cite][crossref] = None
        cite_xptr = 0
        for cite in range(self.num_cites):
            if self.type_list[cite] is _EMPTY_TYPE:
                self._warning("Warning--I didn't find a database entry for \""
                              + _decode(self.cite_list[cite]) + '"')
            elif (self.all_entries or cite < self.old_num_cites
                  or self.cite_info[cite] >= self.min_crossrefs):
                if cite > cite_xptr:
                    self.cite_list[cite_xptr] = self.cite_list[cite]
                    self.type_list[cite_xptr] = self.type_list[cite]
                    self.cite_ilk[self.cite_list[cite]] = cite_xptr
                    fields[cite_xptr] = list(fields[cite])
                cite_xptr += 1
        self.num_cites = cite_xptr
        if self.all_entries:
            for cite in range(self.all_marker, self.old_num_cites):
                if not self.entry_exists[cite]:
                    self._warning("Warning--I didn't find a database entry "
                                  'for "' + _decode(self.cite_info[cite])
                                  + '"')
        self.entry_ints = [[0] * self.num_ent_ints
                           for _ in range(self.num_cites)]
        self.entry_strs = [[b""] * self.num_ent_strs
                           for _ in range(self.num_cites)]
        self.sorted_cites = list(range(self.num_cites))

    # ------------------------------------------------------------------
    # Sorting [301]-[306].

    def _sort_key(self, cite):
        return self.entry_strs[cite][self.sort_key_num].partition(
            _END_OF_STRING)[0]

    def _less_than(self, arg1, arg2):
        key1 = self._sort_key(arg1)
        key2 = self._sort_key(arg2)
        if key1 == key2:
            if arg1 == arg2:
                self._confusion("Duplicate sort key")
            return arg1 < arg2
        return key1 < key2

    def _quick_sort(self, left_end, right_end):
        cites = self.sorted_cites
        less = self._less_than
        pending = [(left_end, right_end)]
        while pending:
            left_end, right_end = pending.pop()
            if right_end - left_end < _SHORT_LIST:
                for insert_ptr in range(left_end + 1, right_end + 1):
                    for right in range(insert_ptr, left_end, -1):
                        if less(cites[right - 1], cites[right]):
                            break
                        cites[right - 1], cites[right] = \
                            cites[right], cites[right - 1]
                continue
            left = left_end + _END_OFFSET
            middle = (left_end + right_end) // 2
            right = right_end - _END_OFFSET
            if less(cites[left], cites[middle]):
                if less(cites[middle], cites[right]):
                    median = middle
                elif less(cites[left], cites[right]):
                    median = right
                else:
                    median = left
            elif less(cites[right], cites[middle]):
                median = middle
            elif less(cites[right], cites[left]):
                median = right
            else:
                median = left
            cites[left_end], cites[median] = cites[median], cites[left_end]
            partition = cites[left_end]
            left = left_end + 1
            right = right_end
            while True:
                while less(cites[left], partition):
                    left += 1
                while less(partition, cites[right]):
                    right -= 1
                if left < right:
                    cites[left], cites[right] = cites[right], cites[left]
                    left += 1
                    right -= 1
                if left == right + 1:
                    break
            cites[left_end], cites[right] = cites[right], cites[left_end]
            pending.append((left, right_end))
            pending.append((left_end, right - 1))

    # ------------------------------------------------------------------
    # Execution [290]-[332].

    def _ex_warn(self, text):
        """``bst_ex_warn`` [293]: an error while executing."""
        if self.mess_with_entries:
            text += " for entry " + _decode(self.cite_list[self.cite_ptr])
        self._error(text + "\nwhile executing-" + self._bst_ln_num())

    def _mild_ex_warn(self, text, tail=""):
        """``bst_mild_ex_warn`` [294]: a warning while executing."""
        if self.mess_with_entries:
            text += " for entry " + _decode(self.cite_list[self.cite_ptr])
        self._warning(text + "\nwhile executing" + self._bst_ln_num() + tail)

    def _cant_mess_with_entries(self):
        self._ex_warn("You can't mess with entries here")

    def _braces_unbalanced_complaint(self, string):
        self._mild_ex_warn('Warning--"' + _decode(string)
                           + "\" isn't a brace-balanced string")

    @staticmethod
    def _stk_lit_text(literal):
        kind, value, _ = literal
        if kind == _STK_INT:
            return str(value) + " is an integer literal"
        if kind == _STK_STR:
            return '"' + _decode(value) + '" is a string literal'
        if kind == _STK_FN:
            return "`" + _decode(value.name) + "' is a function literal"
        return "`" + _decode(value) + "' is a missing field"

    def _wrong_literal(self, literal, expected):
        """``print_wrong_stk_lit`` [312]."""
        if literal[0] == _STK_EMPTY:
            return
        if expected == _STK_INT:
            what = ", not an integer,"
        elif expected == _STK_STR:
            what = ", not a string,"
        else:
            what = ", not a function,"
        self._ex_warn(self._stk_lit_text(literal) + what)

    def _pop(self):
        if not self.lit_stack:
            self._ex_warn("You can't pop an empty literal stack")
            return _EMPTY_LITERAL
        return self.lit_stack.pop()

    def _push_int(self, value):
        self.lit_stack.append((_STK_INT, value, False))

    def _push_temp(self, value):
        self.lit_stack.append((_STK_STR, bytes(value), False))

    def _pop_and_print_text(self):
        literal = self._pop()
        kind, value, _ = literal
        if kind == _STK_EMPTY:
            return "Empty literal"
        if kind == _STK_INT:
            return str(value)
        if kind == _STK_FN:
            return _decode(value.name)
        return _decode(value)

    def _check_command_execution(self):
        if self.lit_stack:
            lines = ["ptr=" + str(len(self.lit_stack)) + ", stack="]
            while self.lit_stack:
                lines.append(self._pop_and_print_text())
            self._ex_warn("\n".join(lines)
                          + "\n---the literal stack isn't empty")

    def _execute(self, fn):
        frames = []
        self._execute_fn(fn, frames)
        while frames:
            if len(frames) > MAX_EXECUTION_DEPTH:
                raise StyleError("function calls nested more than "
                                 + str(MAX_EXECUTION_DEPTH)
                                 + " deep while executing-"
                                 + self._bst_ln_num())
            frame = frames[-1]
            if frame[0] == _WIZ_FRAME:
                body = frame[1]
                position = frame[2]
                if position == len(body):
                    frames.pop()
                    continue
                frame[2] = position + 1
                quoted, target = body[position]
                if quoted:
                    self.lit_stack.append((_STK_FN, target, False))
                else:
                    self._execute_fn(target, frames)
            elif frame[3]:
                frame[3] = False
                literal = self._pop()
                if literal[0] != _STK_INT:
                    self._wrong_literal(literal, _STK_INT)
                    frames.pop()
                elif literal[1] > 0:
                    self._execute_fn(frame[1], frames)
                else:
                    frames.pop()
            else:
                frame[3] = True
                self._execute_fn(frame[2], frames)

    def _execute_fn(self, fn, frames):
        """``execute_fn`` [325]; wizard functions, ``if$``, ``while$`` and
        ``call.type$`` continue on ``frames`` instead of recursing."""
        cls = fn.cls
        if cls == _BUILT_IN:
            if fn.info in _CONTROL_BUILT_INS:
                _BUILT_IN_TABLE[fn.info](self, frames)
            else:
                _BUILT_IN_TABLE[fn.info](self)
        elif cls == _WIZ_DEFINED:
            frames.append([_WIZ_FRAME, fn.body, 0])
        elif cls == _INT_LITERAL or cls == _INT_GLOBAL_VAR:
            self._push_int(fn.info)
        elif cls == _STR_LITERAL:
            self.lit_stack.append((_STK_STR, fn.info, True))
        elif cls == _FIELD:
            if not self.mess_with_entries:
                self._cant_mess_with_entries()
            else:
                value = self.field_info[self.cite_ptr][fn.info]
                if value is None:
                    self.lit_stack.append((_STK_FIELD_MISSING, fn.name, False))
                else:
                    self.lit_stack.append((_STK_STR, value, True))
        elif cls == _INT_ENTRY_VAR:
            if not self.mess_with_entries:
                self._cant_mess_with_entries()
            else:
                self._push_int(self.entry_ints[self.cite_ptr][fn.info])
        elif cls == _STR_ENTRY_VAR:
            if not self.mess_with_entries:
                self._cant_mess_with_entries()
            else:
                self._push_temp(self.entry_strs[self.cite_ptr][fn.info]
                                .partition(_END_OF_STRING)[0])
        else:
            static = self.glb_static[fn.info]
            if static is not None:
                self.lit_stack.append((_STK_STR, static, True))
            else:
                self._push_temp(self.glb_chars[fn.info])

    # ------------------------------------------------------------------
    # Built-in functions [345]-[454].

    def _x_if(self, frames):
        literal1 = self._pop()
        literal2 = self._pop()
        literal3 = self._pop()
        if literal1[0] != _STK_FN:
            self._wrong_literal(literal1, _STK_FN)
        elif literal2[0] != _STK_FN:
            self._wrong_literal(literal2, _STK_FN)
        elif literal3[0] != _STK_INT:
            self._wrong_literal(literal3, _STK_INT)
        elif literal3[1] > 0:
            self._execute_fn(literal2[1], frames)
        else:
            self._execute_fn(literal1[1], frames)

    def _x_while(self, frames):
        literal1 = self._pop()
        literal2 = self._pop()
        if literal1[0] != _STK_FN:
            self._wrong_literal(literal1, _STK_FN)
        elif literal2[0] != _STK_FN:
            self._wrong_literal(literal2, _STK_FN)
        else:
            frames.append([_WHILE_FRAME, literal1[1], literal2[1], False])

    def _x_call_type(self, frames):
        if not self.mess_with_entries:
            self._cant_mess_with_entries()
            return
        entry_type = self.type_list[self.cite_ptr]
        if entry_type is _UNDEFINED_TYPE:
            self._execute_fn(self.b_default, frames)
        elif entry_type is not _EMPTY_TYPE:
            self._execute_fn(entry_type, frames)

    def _x_equals(self):
        literal1 = self._pop()
        literal2 = self._pop()
        if literal1[0] != literal2[0]:
            if literal1[0] != _STK_EMPTY and literal2[0] != _STK_EMPTY:
                self._ex_warn(self._stk_lit_text(literal1) + ", "
                              + self._stk_lit_text(literal2)
                              + "\n---they aren't the same literal types")
            self._push_int(0)
        elif literal1[0] != _STK_INT and literal1[0] != _STK_STR:
            if literal1[0] != _STK_EMPTY:
                self._ex_warn(self._stk_lit_text(literal1)
                              + ", not an integer or a string,")
            self._push_int(0)
        else:
            self._push_int(1 if literal1[1] == literal2[1] else 0)

    def _pop_two_ints(self):
        literal1 = self._pop()
        literal2 = self._pop()
        if literal1[0] != _STK_INT:
            self._wrong_literal(literal1, _STK_INT)
            return None
        if literal2[0] != _STK_INT:
            self._wrong_literal(literal2, _STK_INT)
            return None
        return literal2[1], literal1[1]

    def _x_greater_than(self):
        values = self._pop_two_ints()
        self._push_int(1 if values is not None and values[0] > values[1]
                       else 0)

    def _x_less_than(self):
        values = self._pop_two_ints()
        self._push_int(1 if values is not None and values[0] < values[1]
                       else 0)

    def _x_plus(self):
        values = self._pop_two_ints()
        self._push_int(0 if values is None else _wrap(values[0] + values[1]))

    def _x_minus(self):
        values = self._pop_two_ints()
        self._push_int(0 if values is None else _wrap(values[0] - values[1]))

    def _x_concatenate(self):
        """[350]-[353]: the result is a static (pre-existing) string
        exactly when the pool-pointer code pushes an operand itself."""
        literal1 = self._pop()
        literal2 = self._pop()
        if literal1[0] != _STK_STR:
            self._wrong_literal(literal1, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
        elif literal2[0] != _STK_STR:
            self._wrong_literal(literal2, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
        else:
            first, second = literal2, literal1
            if not first[2]:
                static = second[2] and not first[1]
            elif not second[2]:
                static = bool(first[1]) and not second[1]
            else:
                static = not first[1] or not second[1]
            self.lit_stack.append((_STK_STR, first[1] + second[1], static))

    def _string_size_exceeded(self, size, which):
        self._mild_ex_warn("Warning--you've exceeded " + str(size) + ", the "
                           + which + "-string-size,",
                           "\n*Please notify the bibstyle designer*")

    def _x_gets(self):
        literal1 = self._pop()
        literal2 = self._pop()
        if literal1[0] != _STK_FN:
            self._wrong_literal(literal1, _STK_FN)
            return
        fn = literal1[1]
        cls = fn.cls
        if not self.mess_with_entries and cls in (_STR_ENTRY_VAR,
                                                  _INT_ENTRY_VAR):
            self._cant_mess_with_entries()
        elif cls == _INT_ENTRY_VAR:
            if literal2[0] != _STK_INT:
                self._wrong_literal(literal2, _STK_INT)
            else:
                self.entry_ints[self.cite_ptr][fn.info] = literal2[1]
        elif cls == _STR_ENTRY_VAR:
            if literal2[0] != _STK_STR:
                self._wrong_literal(literal2, _STK_STR)
            else:
                value = literal2[1]
                if len(value) > ENT_STR_SIZE:
                    self._string_size_exceeded(ENT_STR_SIZE, "entry")
                    value = value[:ENT_STR_SIZE]
                self.entry_strs[self.cite_ptr][fn.info] = value
        elif cls == _INT_GLOBAL_VAR:
            if literal2[0] != _STK_INT:
                self._wrong_literal(literal2, _STK_INT)
            else:
                fn.info = literal2[1]
        elif cls == _STR_GLOBAL_VAR:
            if literal2[0] != _STK_STR:
                self._wrong_literal(literal2, _STK_STR)
            elif literal2[2]:
                self.glb_static[fn.info] = literal2[1]
            else:
                self.glb_static[fn.info] = None
                value = literal2[1]
                if len(value) > GLOB_STR_SIZE:
                    self._string_size_exceeded(GLOB_STR_SIZE, "global")
                    value = value[:GLOB_STR_SIZE]
                self.glb_chars[fn.info] = value
        else:
            self._ex_warn("You can't assign to type " + _FN_CLASS_NAMES[cls]
                          + ", a nonvariable function class")

    def _x_add_period(self):
        literal = self._pop()
        if literal[0] != _STK_STR:
            self._wrong_literal(literal, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
            return
        value = literal[1]
        if not value:
            self.lit_stack.append(_NULL_LITERAL)
            return
        position = len(value)
        while position > 0:
            position -= 1
            if value[position] != _RIGHT_BRACE:
                break
        if value[position] in (_PERIOD, _QUESTION_MARK, _EXCLAMATION_MARK):
            self.lit_stack.append(literal)
        else:
            self._push_temp(value + b".")

    def _x_change_case(self):
        literal1 = self._pop()
        literal2 = self._pop()
        if literal1[0] != _STK_STR:
            self._wrong_literal(literal1, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
            return
        if literal2[0] != _STK_STR:
            self._wrong_literal(literal2, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
            return
        spec = literal1[1]
        conversion = "bad"
        if len(spec) == 1:
            conversion = {b"t": "t", b"T": "t", b"l": "l", b"L": "l",
                          b"u": "u", b"U": "u"}.get(spec, "bad")
        if conversion == "bad":
            self._ex_warn(_decode(spec) + " is an illegal case-conversion string")
        buf = bytearray(literal2[1])
        length = len(buf)
        self.brace_level = 0
        ptr = 0
        while ptr < length:
            char = buf[ptr]
            if char == _LEFT_BRACE:
                self.brace_level += 1
                if (self.brace_level == 1 and ptr + 4 <= length
                        and buf[ptr + 1] == _BACKSLASH
                        and not (conversion == "t" and (
                            ptr == 0 or (self.prev_colon
                                         and _LEX[buf[ptr - 1]] == _WHITE)))):
                    ptr, length = self._convert_special_char(
                        buf, ptr, length, conversion)
                self.prev_colon = False
            elif char == _RIGHT_BRACE:
                self._decr_brace_level(literal2[1])
                self.prev_colon = False
            elif self.brace_level == 0:
                if conversion == "t":
                    if not (ptr == 0 or (self.prev_colon
                                         and _LEX[buf[ptr - 1]] == _WHITE)):
                        _lower_case(buf, ptr, 1)
                    if buf[ptr] == _COLON:
                        self.prev_colon = True
                    elif _LEX[buf[ptr]] != _WHITE:
                        self.prev_colon = False
                elif conversion == "l":
                    _lower_case(buf, ptr, 1)
                elif conversion == "u":
                    _upper_case(buf, ptr, 1)
            ptr += 1
        self._check_brace_level(literal2[1])
        self._push_temp(buf[:length])

    def _convert_special_char(self, buf, ptr, length, conversion):
        """[371]-[375]; returns the new position and length."""
        ptr += 1
        while ptr < length and self.brace_level > 0:
            ptr += 1
            xptr = ptr
            while ptr < length and _LEX[buf[ptr]] == _ALPHA:
                ptr += 1
            code = _CONTROL_SEQS.get(bytes(buf[xptr:ptr]))
            if code is not None:
                if conversion in ("t", "l"):
                    if code in (_N_L_UPPER, _N_O_UPPER, _N_OE_UPPER,
                                _N_AE_UPPER, _N_AA_UPPER):
                        _lower_case(buf, xptr, ptr - xptr)
                elif conversion == "u":
                    if code in (_N_L, _N_O, _N_OE, _N_AE, _N_AA):
                        _upper_case(buf, xptr, ptr - xptr)
                    elif code in (_N_I, _N_J, _N_SS):
                        _upper_case(buf, xptr, ptr - xptr)
                        while xptr < ptr:
                            buf[xptr - 1] = buf[xptr]
                            xptr += 1
                        xptr -= 1
                        while ptr < length and _LEX[buf[ptr]] == _WHITE:
                            ptr += 1
                        shift = ptr - xptr
                        for tmp in range(ptr, length):
                            buf[tmp - shift] = buf[tmp]
                        length -= shift
                        ptr = xptr
            xptr = ptr
            while (ptr < length and self.brace_level > 0
                   and buf[ptr] != _BACKSLASH):
                if buf[ptr] == _RIGHT_BRACE:
                    self.brace_level -= 1
                elif buf[ptr] == _LEFT_BRACE:
                    self.brace_level += 1
                ptr += 1
            if conversion in ("t", "l"):
                _lower_case(buf, xptr, ptr - xptr)
            elif conversion == "u":
                _upper_case(buf, xptr, ptr - xptr)
        return ptr - 1, length

    def _decr_brace_level(self, string):
        if self.brace_level == 0:
            self._braces_unbalanced_complaint(string)
        else:
            self.brace_level -= 1

    def _check_brace_level(self, string):
        if self.brace_level > 0:
            self._braces_unbalanced_complaint(string)

    def _x_chr_to_int(self):
        literal = self._pop()
        if literal[0] != _STK_STR:
            self._wrong_literal(literal, _STK_STR)
            self._push_int(0)
        elif len(literal[1]) != 1:
            self._ex_warn('"' + _decode(literal[1])
                          + "\" isn't a single character")
            self._push_int(0)
        else:
            self._push_int(literal[1][0])

    def _x_cite(self):
        if not self.mess_with_entries:
            self._cant_mess_with_entries()
        else:
            self.lit_stack.append((_STK_STR, self.cite_list[self.cite_ptr],
                                   True))

    def _x_duplicate(self):
        literal = self._pop()
        self.lit_stack.append(literal)
        self.lit_stack.append(literal)

    def _x_empty(self):
        literal = self._pop()
        kind = literal[0]
        if kind == _STK_STR:
            self._push_int(0 if any(_LEX[char] != _WHITE
                                    for char in literal[1]) else 1)
        elif kind == _STK_FIELD_MISSING:
            self._push_int(1)
        elif kind == _STK_EMPTY:
            self._push_int(0)
        else:
            self._ex_warn(self._stk_lit_text(literal)
                          + ", not a string or missing field,")
            self._push_int(0)

    def _name_scan_for_and(self, buf, ptr, string):
        """``name_scan_for_and`` [384]; returns the new position."""
        length = len(buf)
        self.brace_level = 0
        preceding_white = False
        and_found = False
        while not and_found and ptr < length:
            char = buf[ptr]
            if char == 97 or char == 65:
                ptr += 1
                if (preceding_white and ptr <= length - 3
                        and buf[ptr] in (110, 78) and buf[ptr + 1] in (100, 68)
                        and _LEX[buf[ptr + 2]] == _WHITE):
                    ptr += 2
                    and_found = True
                preceding_white = False
            elif char == _LEFT_BRACE:
                self.brace_level += 1
                ptr += 1
                while self.brace_level > 0 and ptr < length:
                    if buf[ptr] == _RIGHT_BRACE:
                        self.brace_level -= 1
                    elif buf[ptr] == _LEFT_BRACE:
                        self.brace_level += 1
                    ptr += 1
                preceding_white = False
            elif char == _RIGHT_BRACE:
                self._decr_brace_level(string)
                ptr += 1
                preceding_white = False
            else:
                ptr += 1
                preceding_white = _LEX[char] == _WHITE
        self._check_brace_level(string)
        return ptr

    def _x_format_name(self):
        literal1 = self._pop()
        literal2 = self._pop()
        literal3 = self._pop()
        if literal1[0] != _STK_STR:
            self._wrong_literal(literal1, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
            return
        if literal2[0] != _STK_INT:
            self._wrong_literal(literal2, _STK_INT)
            self.lit_stack.append(_NULL_LITERAL)
            return
        if literal3[0] != _STK_STR:
            self._wrong_literal(literal3, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
            return
        names = literal3[1]
        which = literal2[1]
        parts = self._split_name(names, which)
        self._push_temp(self._format_name(literal1[1], parts))

    def _split_name(self, names, which):
        """[383]-[401]: isolate name ``which`` of ``names`` and find the
        token ranges of its parts."""
        buf = names
        length = len(buf)
        ptr = 0
        xptr = 0
        num_names = 0
        while num_names < which and ptr < length:
            num_names += 1
            xptr = ptr
            ptr = self._name_scan_for_and(buf, ptr, names)
        if ptr < length:
            ptr -= 4
        if num_names < which:
            if which == 1:
                text = 'There is no name in "'
            else:
                text = "There aren't " + str(which) + ' names in "'
            self._ex_warn(text + _decode(names) + '"')
        while ptr > xptr:
            char = buf[ptr - 1]
            if _LEX[char] == _WHITE or _LEX[char] == _SEP:
                ptr -= 1
            elif char == _COMMA:
                self._ex_warn("Name " + str(which) + ' in "' + _decode(names)
                              + '" has a comma at the end')
                ptr -= 1
            else:
                break
        name_buf = bytearray()
        name_tok = {}
        name_sep_char = self.name_sep_char
        num_commas = 0
        comma1 = comma2 = 0
        num_tokens = 0
        token_starting = True
        while xptr < ptr:
            char = buf[xptr]
            if char == _COMMA:
                if num_commas == 2:
                    self._ex_warn("Too many commas in name " + str(which)
                                  + ' of "' + _decode(names) + '"')
                else:
                    num_commas += 1
                    if num_commas == 1:
                        comma1 = num_tokens
                    else:
                        comma2 = num_tokens
                    name_sep_char[num_tokens] = _COMMA
                xptr += 1
                token_starting = True
            elif char == _LEFT_BRACE:
                self.brace_level += 1
                if token_starting:
                    name_tok[num_tokens] = len(name_buf)
                    num_tokens += 1
                name_buf.append(char)
                xptr += 1
                while self.brace_level > 0 and xptr < ptr:
                    if buf[xptr] == _RIGHT_BRACE:
                        self.brace_level -= 1
                    elif buf[xptr] == _LEFT_BRACE:
                        self.brace_level += 1
                    name_buf.append(buf[xptr])
                    xptr += 1
                token_starting = False
            elif char == _RIGHT_BRACE:
                if token_starting:
                    name_tok[num_tokens] = len(name_buf)
                    num_tokens += 1
                self._ex_warn("Name " + str(which) + ' of "' + _decode(names)
                              + "\" isn't brace balanced")
                xptr += 1
                token_starting = False
            elif _LEX[char] == _WHITE:
                if not token_starting:
                    name_sep_char[num_tokens] = _SPACE
                xptr += 1
                token_starting = True
            elif _LEX[char] == _SEP:
                if not token_starting:
                    name_sep_char[num_tokens] = char
                xptr += 1
                token_starting = True
            else:
                if token_starting:
                    name_tok[num_tokens] = len(name_buf)
                    num_tokens += 1
                name_buf.append(char)
                xptr += 1
                token_starting = False
        name_tok[num_tokens] = len(name_buf)

        def von_token_found(start, end):
            return _von_token_found(name_buf, start, end)

        if num_commas == 0:
            first_start = 0
            last_end = num_tokens
            jr_end = last_end
            von_start = 0
            von_end = None
            while von_start < last_end - 1:
                if von_token_found(name_tok.get(von_start, 0),
                                   name_tok.get(von_start + 1, 0)):
                    von_end = self._von_end(name_tok, von_token_found,
                                            von_start, last_end)
                    break
                von_start += 1
            if von_end is None:
                while von_start > 0:
                    sep = name_sep_char.get(von_start, 0)
                    if _LEX[sep] != _SEP or sep == _TIE:
                        break
                    von_start -= 1
                von_end = von_start
            first_end = von_start
        else:
            von_start = 0
            last_end = comma1
            jr_end = comma1 if num_commas == 1 else comma2
            first_start = jr_end
            first_end = num_tokens
            von_end = self._von_end(name_tok, von_token_found, von_start,
                                    last_end)
        return (name_buf, name_tok, first_start, first_end, von_start, von_end,
                last_end, jr_end)

    @staticmethod
    def _von_end(name_tok, von_token_found, von_start, last_end):
        """``von_name_ends_and_last_name_starts_stuff`` [401]."""
        von_end = last_end - 1
        while von_end > von_start:
            if von_token_found(name_tok.get(von_end - 1, 0),
                               name_tok.get(von_end, 0)):
                return von_end
            von_end -= 1
        return von_end

    def _enough_text_chars(self, out, start, enough):
        """``enough_text_chars`` [418]; uses the global brace level."""
        num_text_chars = 0
        yptr = start
        end = len(out)
        while yptr < end and num_text_chars < enough:
            yptr += 1
            char = out[yptr - 1]
            if char == _LEFT_BRACE:
                self.brace_level += 1
                if self.brace_level == 1 and yptr < end \
                        and out[yptr] == _BACKSLASH:
                    yptr += 1
                    while yptr < end and self.brace_level > 0:
                        if out[yptr] == _RIGHT_BRACE:
                            self.brace_level -= 1
                        elif out[yptr] == _LEFT_BRACE:
                            self.brace_level += 1
                        yptr += 1
            elif char == _RIGHT_BRACE:
                self.brace_level -= 1
            num_text_chars += 1
        return num_text_chars >= enough

    def _skip_at_level_above_one(self, fmt, ptr, level):
        end = len(fmt)
        while level > 1 and ptr < end:
            if fmt[ptr] == _RIGHT_BRACE:
                level -= 1
            elif fmt[ptr] == _LEFT_BRACE:
                level += 1
            ptr += 1
        return ptr, level

    def _brace_lvl_one_letters_complaint(self, fmt):
        self._ex_warn('The format string "' + _decode(fmt)
                      + '" has an illegal brace-level-1 letter')

    def _format_name(self, fmt, parts):
        """``figure_out_the_formatted_name`` [402]-[418]."""
        (name_buf, name_tok, first_start, first_end, von_start, von_end,
         last_end, jr_end) = parts
        name_sep_char = self.name_sep_char
        out = bytearray()
        end = len(fmt)
        ptr = 0
        level = 0
        while ptr < end:
            char = fmt[ptr]
            if char == _RIGHT_BRACE:
                self._braces_unbalanced_complaint(fmt)
                ptr += 1
                continue
            if char != _LEFT_BRACE:
                out.append(char)
                ptr += 1
                continue
            level += 1
            ptr += 1
            group_start = ptr
            alpha_found = False
            double_letter = False
            end_of_group = False
            to_be_written = True
            cur_token = last_token = 0
            while not end_of_group and ptr < end:
                char = fmt[ptr]
                if _LEX[char] == _ALPHA:
                    ptr += 1
                    if alpha_found:
                        self._brace_lvl_one_letters_complaint(fmt)
                        to_be_written = False
                    else:
                        letter = char | 0x20 if 65 <= char <= 90 else char
                        following = fmt[ptr] if ptr < end else 0
                        if letter in (102, 118, 108, 106):
                            cur_token, last_token = {
                                102: (first_start, first_end),
                                118: (von_start, von_end),
                                108: (von_end, last_end),
                                106: (last_end, jr_end),
                            }[letter]
                            if cur_token == last_token:
                                to_be_written = False
                            if following in (letter, letter - 32):
                                double_letter = True
                        else:
                            self._brace_lvl_one_letters_complaint(fmt)
                            to_be_written = False
                        if double_letter:
                            ptr += 1
                    alpha_found = True
                elif char == _RIGHT_BRACE:
                    level -= 1
                    ptr += 1
                    end_of_group = True
                elif char == _LEFT_BRACE:
                    level += 1
                    ptr += 1
                    ptr, level = self._skip_at_level_above_one(fmt, ptr, level)
                else:
                    ptr += 1
            if not (end_of_group and to_be_written):
                continue
            part_start = len(out)
            sptr = group_start
            slevel = 1
            while slevel > 0:
                char = fmt[sptr]
                if _LEX[char] == _ALPHA and slevel == 1:
                    sptr += 1
                    if double_letter:
                        sptr += 1
                    use_default = True
                    sep_start = sep_end = sptr
                    if fmt[sptr] == _LEFT_BRACE:
                        use_default = False
                        slevel += 1
                        sptr += 1
                        sep_start = sptr
                        sptr, slevel = self._skip_at_level_above_one(
                            fmt, sptr, slevel)
                        sep_end = sptr - 1
                    while cur_token < last_token:
                        token_start = name_tok.get(cur_token, 0)
                        token_end = name_tok.get(cur_token + 1, 0)
                        if double_letter:
                            out += name_buf[token_start:token_end]
                        else:
                            _abbreviate_token(name_buf, token_start, token_end,
                                              out)
                        cur_token += 1
                        if cur_token < last_token:
                            if use_default:
                                if not double_letter:
                                    out.append(_PERIOD)
                                sep = name_sep_char.get(cur_token, 0)
                                if _LEX[sep] == _SEP:
                                    out.append(sep)
                                elif (cur_token == last_token - 1
                                      or not self._enough_text_chars(
                                          out, part_start, _LONG_TOKEN)):
                                    out.append(_TIE)
                                else:
                                    out.append(_SPACE)
                            else:
                                out += fmt[sep_start:sep_end]
                    if not use_default:
                        sptr = sep_end + 1
                elif char == _RIGHT_BRACE:
                    slevel -= 1
                    sptr += 1
                    if slevel > 0:
                        out.append(_RIGHT_BRACE)
                elif char == _LEFT_BRACE:
                    slevel += 1
                    sptr += 1
                    out.append(_LEFT_BRACE)
                else:
                    out.append(char)
                    sptr += 1
            if out and out[-1] == _TIE:
                del out[-1]
                if not (out and out[-1] == _TIE):
                    if self._enough_text_chars(out, part_start, _LONG_NAME):
                        out.append(_SPACE)
                    else:
                        out.append(_TIE)
        if level > 0:
            self._braces_unbalanced_complaint(fmt)
        return out

    def _x_int_to_chr(self):
        literal = self._pop()
        if literal[0] != _STK_INT:
            self._wrong_literal(literal, _STK_INT)
            self.lit_stack.append(_NULL_LITERAL)
        elif literal[1] < 0 or literal[1] > 127:
            self._ex_warn(str(literal[1]) + " isn't valid ASCII")
            self.lit_stack.append(_NULL_LITERAL)
        else:
            self._push_temp(bytes((literal[1],)))

    def _x_int_to_str(self):
        literal = self._pop()
        if literal[0] != _STK_INT:
            self._wrong_literal(literal, _STK_INT)
            self.lit_stack.append(_NULL_LITERAL)
        else:
            self._push_temp(_int_to_ascii(literal[1]))

    def _x_missing(self):
        literal = self._pop()
        if not self.mess_with_entries:
            self._cant_mess_with_entries()
        elif literal[0] != _STK_STR and literal[0] != _STK_FIELD_MISSING:
            if literal[0] != _STK_EMPTY:
                self._ex_warn(self._stk_lit_text(literal)
                              + ", not a string or missing field,")
            self._push_int(0)
        else:
            self._push_int(1 if literal[0] == _STK_FIELD_MISSING else 0)

    def _x_newline(self):
        self._output_bbl_line()

    def _x_num_names(self):
        literal = self._pop()
        if literal[0] != _STK_STR:
            self._wrong_literal(literal, _STK_STR)
            self._push_int(0)
            return
        names = literal[1]
        ptr = 0
        num_names = 0
        while ptr < len(names):
            ptr = self._name_scan_for_and(names, ptr, names)
            num_names += 1
        self._push_int(num_names)

    def _x_pop(self):
        self._pop()

    def _x_preamble(self):
        self._push_temp(b"".join(self.s_preamble))

    def _x_purify(self):
        literal = self._pop()
        if literal[0] != _STK_STR:
            self._wrong_literal(literal, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
            return
        buf = bytearray(literal[1])
        length = len(buf)
        self.brace_level = 0
        xptr = 0
        ptr = 0
        while ptr < length:
            char = buf[ptr]
            kind = _LEX[char]
            if kind == _WHITE or kind == _SEP:
                buf[xptr] = _SPACE
                xptr += 1
            elif kind == _ALPHA or kind == _NUMERIC:
                buf[xptr] = char
                xptr += 1
            elif char == _LEFT_BRACE:
                self.brace_level += 1
                if (self.brace_level == 1 and ptr + 1 < length
                        and buf[ptr + 1] == _BACKSLASH):
                    ptr, xptr = self._purify_special_char(buf, ptr, xptr,
                                                          length)
            elif char == _RIGHT_BRACE and self.brace_level > 0:
                self.brace_level -= 1
            ptr += 1
        self._push_temp(buf[:xptr])

    def _purify_special_char(self, buf, ptr, xptr, length):
        """[432]-[433]."""
        ptr += 1
        while ptr < length and self.brace_level > 0:
            ptr += 1
            yptr = ptr
            while ptr < length and _LEX[buf[ptr]] == _ALPHA:
                ptr += 1
            code = _CONTROL_SEQS.get(bytes(buf[yptr:ptr]))
            if code is not None:
                buf[xptr] = buf[yptr]
                xptr += 1
                if code in (_N_OE, _N_OE_UPPER, _N_AE, _N_AE_UPPER, _N_SS):
                    buf[xptr] = buf[yptr + 1]
                    xptr += 1
            while (ptr < length and self.brace_level > 0
                   and buf[ptr] != _BACKSLASH):
                char = buf[ptr]
                if _LEX[char] == _ALPHA or _LEX[char] == _NUMERIC:
                    buf[xptr] = char
                    xptr += 1
                elif char == _RIGHT_BRACE:
                    self.brace_level -= 1
                elif char == _LEFT_BRACE:
                    self.brace_level += 1
                ptr += 1
        return ptr - 1, xptr

    def _x_quote(self):
        self._push_temp(b'"')

    def _x_skip(self):
        return

    def _x_stack(self):
        while self.lit_stack:
            self._log_only(self._pop_and_print_text())

    def _x_substring(self):
        literal1 = self._pop()
        literal2 = self._pop()
        literal3 = self._pop()
        if literal1[0] != _STK_INT:
            self._wrong_literal(literal1, _STK_INT)
            self.lit_stack.append(_NULL_LITERAL)
            return
        if literal2[0] != _STK_INT:
            self._wrong_literal(literal2, _STK_INT)
            self.lit_stack.append(_NULL_LITERAL)
            return
        if literal3[0] != _STK_STR:
            self._wrong_literal(literal3, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
            return
        value = literal3[1]
        sp_length = len(value)
        count = literal1[1]
        start = literal2[1]
        if count >= sp_length and (start == 1 or start == -1):
            self.lit_stack.append(literal3)
            return
        if count <= 0 or start == 0 or start > sp_length \
                or start < -sp_length:
            self.lit_stack.append(_NULL_LITERAL)
            return
        if start > 0:
            if count > sp_length - (start - 1):
                count = sp_length - (start - 1)
            sp_ptr = start - 1
            sp_end = sp_ptr + count
        else:
            start = -start
            if count > sp_length - (start - 1):
                count = sp_length - (start - 1)
            sp_end = sp_length - (start - 1)
            sp_ptr = sp_end - count
        self._push_temp(value[sp_ptr:sp_end])

    def _x_swap(self):
        literal1 = self._pop()
        literal2 = self._pop()
        self.lit_stack.append(literal1)
        self.lit_stack.append(literal2)

    def _x_text_length(self):
        literal = self._pop()
        if literal[0] != _STK_STR:
            self._wrong_literal(literal, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
            return
        self._push_int(_text_chars(literal[1], len(literal[1]),
                                   len(literal[1]))[0])

    def _x_text_prefix(self):
        literal1 = self._pop()
        literal2 = self._pop()
        if literal1[0] != _STK_INT:
            self._wrong_literal(literal1, _STK_INT)
            self.lit_stack.append(_NULL_LITERAL)
        elif literal2[0] != _STK_STR:
            self._wrong_literal(literal2, _STK_STR)
            self.lit_stack.append(_NULL_LITERAL)
        elif literal1[1] <= 0:
            self.lit_stack.append(_NULL_LITERAL)
        else:
            value = literal2[1]
            _, end, level = _text_chars(value, len(value), literal1[1])
            self._push_temp(value[:end] + b"}" * level)

    def _x_top_stack(self):
        self._log_only(self._pop_and_print_text())

    def _x_type(self):
        if not self.mess_with_entries:
            self._cant_mess_with_entries()
            return
        entry_type = self.type_list[self.cite_ptr]
        if entry_type is _UNDEFINED_TYPE or entry_type is _EMPTY_TYPE:
            self.lit_stack.append(_NULL_LITERAL)
        else:
            self.lit_stack.append((_STK_STR, entry_type.name, True))

    def _x_warning(self):
        literal = self._pop()
        if literal[0] != _STK_STR:
            self._wrong_literal(literal, _STK_STR)
        else:
            self._warning("Warning--" + _decode(literal[1]))

    def _x_width(self):
        literal = self._pop()
        if literal[0] != _STK_STR:
            self._wrong_literal(literal, _STK_STR)
            self._push_int(0)
            return
        buf = literal[1]
        length = len(buf)
        width = 0
        self.brace_level = 0
        ptr = 0
        while ptr < length:
            char = buf[ptr]
            if char == _LEFT_BRACE:
                self.brace_level += 1
                if (self.brace_level == 1 and ptr + 1 < length
                        and buf[ptr + 1] == _BACKSLASH):
                    ptr, width = self._special_char_width(buf, ptr, length,
                                                          width)
                else:
                    width += _CHAR_WIDTH[_LEFT_BRACE]
            elif char == _RIGHT_BRACE:
                self._decr_brace_level(buf)
                width += _CHAR_WIDTH[_RIGHT_BRACE]
            else:
                width += _CHAR_WIDTH[char]
            ptr += 1
        self._check_brace_level(buf)
        self._push_int(_wrap(width))

    def _special_char_width(self, buf, ptr, length, width):
        """[452]-[453]."""
        ptr += 1
        while ptr < length and self.brace_level > 0:
            ptr += 1
            xptr = ptr
            while ptr < length and _LEX[buf[ptr]] == _ALPHA:
                ptr += 1
            if ptr < length and ptr == xptr:
                ptr += 1
            else:
                code = _CONTROL_SEQS.get(bytes(buf[xptr:ptr]))
                if code == _N_SS:
                    width += _SS_WIDTH
                elif code == _N_AE:
                    width += _AE_WIDTH
                elif code == _N_OE:
                    width += _OE_WIDTH
                elif code == _N_AE_UPPER:
                    width += _UPPER_AE_WIDTH
                elif code == _N_OE_UPPER:
                    width += _UPPER_OE_WIDTH
                elif code is not None:
                    width += _CHAR_WIDTH[buf[xptr]]
            while ptr < length and _LEX[buf[ptr]] == _WHITE:
                ptr += 1
            while (ptr < length and self.brace_level > 0
                   and buf[ptr] != _BACKSLASH):
                char = buf[ptr]
                if char == _RIGHT_BRACE:
                    self.brace_level -= 1
                elif char == _LEFT_BRACE:
                    self.brace_level += 1
                else:
                    width += _CHAR_WIDTH[char]
                ptr += 1
        return ptr - 1, width

    def _x_write(self):
        literal = self._pop()
        if literal[0] != _STK_STR:
            self._wrong_literal(literal, _STK_STR)
        else:
            self._add_out_pool(literal[1])

    # ------------------------------------------------------------------
    # Output [321]-[324].

    def _output_bbl_line(self):
        out = self.out_buf
        self.out_no_white_until = 0
        if out:
            length = len(out)
            while length > 0 and _LEX[out[length - 1]] == _WHITE:
                length -= 1
            if length == 0:
                out.clear()
                return
            self.bbl_lines.append(bytes(out[:length]))
        else:
            self.bbl_lines.append(b"")
        out.clear()

    def _add_out_pool(self, value):
        """``add_out_pool`` [322]-[324].  ``out_no_white_until`` records how
        far past ``max_print_line`` the buffer is known to hold no white
        space, so an unbreakable tail is not rescanned on every call."""
        out = self.out_buf
        out += value
        max_print_line = self.max_print_line
        unbreakable_tail = False
        while len(out) > max_print_line and not unbreakable_tail:
            end_ptr = len(out)
            ptr = max_print_line
            while _LEX[out[ptr]] != _WHITE and ptr >= _MIN_PRINT_LINE:
                ptr -= 1
            break_pt_found = True
            if ptr == _MIN_PRINT_LINE - 1:
                found = _WHITE_SPACE.search(
                    out, max(max_print_line + 1, self.out_no_white_until))
                if found is None:
                    unbreakable_tail = True
                    break_pt_found = False
                    self.out_no_white_until = end_ptr
                else:
                    ptr = found.start()
                    while ptr + 1 < end_ptr and _LEX[out[ptr + 1]] == _WHITE:
                        ptr += 1
            if break_pt_found:
                rest = bytes(out[ptr + 1:end_ptr])
                del out[ptr:]
                self._output_bbl_line()
                out += b"  "
                out += rest

    # ------------------------------------------------------------------

    def run(self):
        self._read_citations()
        self._read_style()
        cited = tuple(_decode(self.cite_list[cite])
                      for cite in self.sorted_cites)
        return BblResult(
            bbl=_decode(b"".join(line + b"\n" for line in self.bbl_lines)),
            warnings=tuple(text for kind, text in self.messages
                           if kind == _WARNING_MESSAGE),
            errors=tuple(text for kind, text in self.messages
                         if kind == _ERROR_MESSAGE),
            cited=cited,
            log=tuple(text for _, text in self.messages),
        )


def _von_token_found(name_buf, ptr, end):
    """``von_token_found`` [397]-[400]."""
    nm_brace_level = 0
    while ptr < end:
        char = name_buf[ptr]
        if 65 <= char <= 90:
            return False
        if 97 <= char <= 122:
            return True
        if char == _LEFT_BRACE:
            nm_brace_level += 1
            ptr += 1
            if ptr + 2 < end and name_buf[ptr] == _BACKSLASH:
                ptr += 1
                yptr = ptr
                while ptr < end and _LEX[name_buf[ptr]] == _ALPHA:
                    ptr += 1
                code = _CONTROL_SEQS.get(bytes(name_buf[yptr:ptr]))
                if code is not None:
                    return code not in (_N_OE_UPPER, _N_AE_UPPER, _N_AA_UPPER,
                                        _N_O_UPPER, _N_L_UPPER)
                while ptr < end and nm_brace_level > 0:
                    char = name_buf[ptr]
                    if 65 <= char <= 90:
                        return False
                    if 97 <= char <= 122:
                        return True
                    if char == _RIGHT_BRACE:
                        nm_brace_level -= 1
                    elif char == _LEFT_BRACE:
                        nm_brace_level += 1
                    ptr += 1
                return False
            while nm_brace_level > 0 and ptr < end:
                if name_buf[ptr] == _RIGHT_BRACE:
                    nm_brace_level -= 1
                elif name_buf[ptr] == _LEFT_BRACE:
                    nm_brace_level += 1
                ptr += 1
        else:
            ptr += 1
    return False


def _abbreviate_token(name_buf, ptr, end, out):
    """[415]-[416]: append the first letter or special character."""
    while ptr < end:
        char = name_buf[ptr]
        if _LEX[char] == _ALPHA:
            out.append(char)
            return
        if char == _LEFT_BRACE and ptr + 1 < end \
                and name_buf[ptr + 1] == _BACKSLASH:
            out.append(_LEFT_BRACE)
            out.append(_BACKSLASH)
            ptr += 2
            level = 1
            while ptr < end and level > 0:
                char = name_buf[ptr]
                if char == _RIGHT_BRACE:
                    level -= 1
                elif char == _LEFT_BRACE:
                    level += 1
                out.append(char)
                ptr += 1
            return
        ptr += 1


def _text_chars(value, end, limit):
    """Count text characters [442], [445] until ``limit`` are seen.

    Returns the count, the position reached and the brace level there.
    """
    num_text_chars = 0
    level = 0
    ptr = 0
    while ptr < end and num_text_chars < limit:
        ptr += 1
        char = value[ptr - 1]
        if char == _LEFT_BRACE:
            level += 1
            if level == 1 and ptr < end and value[ptr] == _BACKSLASH:
                ptr += 1
                while ptr < end and level > 0:
                    if value[ptr] == _RIGHT_BRACE:
                        level -= 1
                    elif value[ptr] == _LEFT_BRACE:
                        level += 1
                    ptr += 1
                num_text_chars += 1
        elif char == _RIGHT_BRACE:
            if level > 0:
                level -= 1
        else:
            num_text_chars += 1
    return num_text_chars, ptr, level


_BUILT_IN_TABLE = tuple(
    getattr(_Interpreter, "_x_" + name)
    for name in (
        "equals", "greater_than", "less_than", "plus", "minus",
        "concatenate", "gets", "add_period", "call_type", "change_case",
        "chr_to_int", "cite", "duplicate", "empty", "format_name", "if",
        "int_to_chr", "int_to_str", "missing", "newline", "num_names", "pop",
        "preamble", "purify", "quote", "skip", "stack", "substring", "swap",
        "text_length", "text_prefix", "top_stack", "type", "warning",
        "while", "width", "write",
    )
)


def run_style(style_text, bib_texts, citations, *, style_name="",
              max_print_line=79, min_crossrefs=2):
    """Run a BibTeX style and return what ``bibtex`` would produce.

    ``style_text`` is the ``.bst`` source; ``bib_texts`` a sequence of
    ``(database_name, text)`` pairs in ``\\bibdata`` order;
    ``citations`` the ``\\citation`` arguments in ``.aux`` order, each a
    cite key or ``"*"``.  ``style_name`` and the database names appear
    only in messages.  ``max_print_line`` and ``min_crossrefs`` are the
    ``bibtex`` parameters of the same names (TeX Live defaults 79 and 2);
    like TeX Live's ``setup_params``, a ``max_print_line`` below 60 is
    raised to 60.
    """
    interpreter = _Interpreter(style_text, list(bib_texts), list(citations),
                               style_name,
                               max(max_print_line, _MAX_PRINT_LINE_FLOOR),
                               min_crossrefs)
    return interpreter.run()
