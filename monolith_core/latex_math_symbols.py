"""monolith_core.latex_math_symbols -- the math symbols LaTeX's own
definitions make equal.

Data read from the TeX distribution (``fontmath.ltx``'s
``\\DeclareMathSymbol`` / ``\\DeclareMathDelimiter`` declarations, read as
TeX reads them, and ``amsmath.sty``) and used by ``latex_math_forms`` to
write an author's formula in the spelling the math reader reads:

* :data:`SYMBOL_ALIASES` -- a symbol command whose declaration is the same
  class, family and slot as a command the reader reads (``\\le`` is
  ``\\leq``), and ``\\ne``, defined as ``\\not=`` exactly as ``\\neq`` is;
* :data:`DELIMITER_ALIASES` -- a delimiter whose delimiter codes are those
  of one the reader reads (``\\vert`` is ``|``); and
  :data:`AMSMATH_DELIMITER_ALIASES` -- amsmath's ``\\lvert`` / ``\\rvert``
  (``\\vert``'s codes as an opening / closing delimiter) and ``\\lVert`` /
  ``\\rVert`` (``\\Vert``'s): after ``\\left`` / ``\\middle`` /
  ``\\right`` the class does not matter, the delimiter is the same;
* :data:`AMSMATH_CAPITAL_ACCENTS` -- amsmath's ``\\def\\Hat{\\hat}`` and
  its kind;
* :data:`BINARY_OR_RELATION` -- the symbols declared ``\\mathbin`` or
  ``\\mathrel``, and :data:`AMSMATH_KEYBIN` -- the characters amsmath's
  ``\\keybin@`` takes as binary or relation: what amsmath's ``\\dots``
  looks at.

Data only. Qt-free.
"""

SYMBOL_ALIASES = {
    'ge': 'geq',
    'gets': 'leftarrow',
    'land': 'wedge',
    'le': 'leq',
    'lnot': 'neg',
    'lor': 'vee',
    'ne': 'neq',
    'owns': 'ni',
    'to': 'rightarrow',
}

DELIMITER_ALIASES = {
    'Vert': '\\|',
    'vert': '|',
}

AMSMATH_DELIMITER_ALIASES = {
    'lVert': '\\|',
    'lvert': '|',
    'rVert': '\\|',
    'rvert': '|',
}

AMSMATH_CAPITAL_ACCENTS = {
    'Acute': 'acute',
    'Bar': 'bar',
    'Breve': 'breve',
    'Check': 'check',
    'Ddot': 'ddot',
    'Dot': 'dot',
    'Grave': 'grave',
    'Hat': 'hat',
    'Tilde': 'tilde',
    'Vec': 'vec',
}

BINARY_OR_RELATION = {
    '*': 'mathbin',
    '+': 'mathbin',
    '-': 'mathbin',
    ':': 'mathrel',
    '<': 'mathrel',
    '=': 'mathrel',
    '>': 'mathrel',
    '\\Leftarrow': 'mathrel',
    '\\Leftrightarrow': 'mathrel',
    '\\Rightarrow': 'mathrel',
    '\\amalg': 'mathbin',
    '\\approx': 'mathrel',
    '\\ast': 'mathbin',
    '\\asymp': 'mathrel',
    '\\bigcirc': 'mathbin',
    '\\bigtriangledown': 'mathbin',
    '\\bigtriangleup': 'mathbin',
    '\\bullet': 'mathbin',
    '\\cap': 'mathbin',
    '\\cdot': 'mathbin',
    '\\circ': 'mathbin',
    '\\cup': 'mathbin',
    '\\dagger': 'mathbin',
    '\\dashv': 'mathrel',
    '\\ddagger': 'mathbin',
    '\\diamond': 'mathbin',
    '\\div': 'mathbin',
    '\\equiv': 'mathrel',
    '\\frown': 'mathrel',
    '\\ge': 'mathrel',
    '\\geq': 'mathrel',
    '\\gets': 'mathrel',
    '\\gg': 'mathrel',
    '\\in': 'mathrel',
    '\\land': 'mathbin',
    '\\le': 'mathrel',
    '\\leftarrow': 'mathrel',
    '\\leftharpoondown': 'mathrel',
    '\\leftharpoonup': 'mathrel',
    '\\leftrightarrow': 'mathrel',
    '\\leq': 'mathrel',
    '\\lhook': 'mathrel',
    '\\ll': 'mathrel',
    '\\lor': 'mathbin',
    '\\mapstochar': 'mathrel',
    '\\mid': 'mathrel',
    '\\mp': 'mathbin',
    '\\nearrow': 'mathrel',
    '\\ni': 'mathrel',
    '\\not': 'mathrel',
    '\\nwarrow': 'mathrel',
    '\\odot': 'mathbin',
    '\\ominus': 'mathbin',
    '\\oplus': 'mathbin',
    '\\oslash': 'mathbin',
    '\\otimes': 'mathbin',
    '\\owns': 'mathrel',
    '\\parallel': 'mathrel',
    '\\perp': 'mathrel',
    '\\pm': 'mathbin',
    '\\prec': 'mathrel',
    '\\preceq': 'mathrel',
    '\\propto': 'mathrel',
    '\\rhook': 'mathrel',
    '\\rightarrow': 'mathrel',
    '\\rightharpoondown': 'mathrel',
    '\\rightharpoonup': 'mathrel',
    '\\searrow': 'mathrel',
    '\\setminus': 'mathbin',
    '\\sim': 'mathrel',
    '\\simeq': 'mathrel',
    '\\smile': 'mathrel',
    '\\sqcap': 'mathbin',
    '\\sqcup': 'mathbin',
    '\\sqsubseteq': 'mathrel',
    '\\sqsupseteq': 'mathrel',
    '\\star': 'mathbin',
    '\\subset': 'mathrel',
    '\\subseteq': 'mathrel',
    '\\succ': 'mathrel',
    '\\succeq': 'mathrel',
    '\\supset': 'mathrel',
    '\\supseteq': 'mathrel',
    '\\swarrow': 'mathrel',
    '\\times': 'mathbin',
    '\\to': 'mathrel',
    '\\triangleleft': 'mathbin',
    '\\triangleright': 'mathbin',
    '\\uplus': 'mathbin',
    '\\varbigtriangledown': 'mathbin',
    '\\varbigtriangleup': 'mathbin',
    '\\vdash': 'mathrel',
    '\\vee': 'mathbin',
    '\\wedge': 'mathbin',
    '\\wr': 'mathbin',
}

# amsmath.sty's \\keybin@: the characters it takes as binary or relation.
AMSMATH_KEYBIN = frozenset("+=<>-*:")
