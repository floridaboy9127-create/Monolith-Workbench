# -*- coding: utf-8 -*-
"""monolith_core.latex_classes -- the standard LaTeX classes' type sizes and
spacing, as pdflatex reports them.

For the ``article``, ``report`` and ``book`` classes at their 10, 11 and
12 pt options: what each size command (``\\tiny`` ... ``\\Huge``) sets --
its font size and ``\\baselineskip`` (``\\@setfontsize``) -- and the
class's own lengths and glues: ``\\parindent``, ``\\topskip``,
``\\footskip``, ``\\parskip``, the list margins, the footnote and margin-note
settings, the display skips and the rest.  Every value was MEASURED by
compiling the class at the option with real pdflatex and writing ``\\f@size``,
``\\f@baselineskip`` and ``\\the`` of each length (the class files are
``size1X.clo`` for ``article`` and ``report``, ``bk1X.clo`` for ``book``); a
length is kept as TeX printed it, which TeX reads back to the same scaled
point, and is read here with ``latex_geometry.scan_length`` -- TeX's own
``scan_dimen``.

The list and display skips each size command that sets them sets --
``\\normalsize``, ``\\small`` and ``\\footnotesize`` define ``\\@listi``
(``\\topsep``, ``\\parsep``, ``\\itemsep``) and the four display skips;
``\\@listii`` and ``\\@listiii`` (with its ``\\partopsep``) are the
class's at every size -- were measured the same way, at each size option
(``report`` and ``book`` set the same as ``article``): ``list_skips``,
``deeper_list_skips`` and ``display_skips``.

``\\baselineskip`` under a stretch -- ``\\linespread``, or setspace's
``\\setstretch`` / ``\\onehalfspacing`` / ``\\doublespacing`` with their
size-dependent values -- is TeX's product of the decimal factor and the
class's value (``latex_geometry.scale_length``), as ``\\selectfont`` forms it.

A class's ``\\marginparwidth`` is its own arithmetic on the CLASS's paper (the
class computes it as it loads; the geometry package keeps it): the class's
text width -- the paper less 2 in, at most 345 / 360 / 390 pt, set to a whole
point -- then half (one-sided) or six tenths (two-sided) of what remains, less
``\\marginparsep`` and 0.8 in (0.4 in two-sided), at most 2 in, set to a whole
point (``size1X.clo`` / ``bk1X.clo``).

Qt-free; depends only on ``latex_geometry``'s TeX arithmetic.
"""

from .latex_geometry import (
    SP_PER_PT, scale_length, scan_factor, scan_length)

# The size commands, smallest to largest, as the class files name them.
SIZE_COMMANDS = ("tiny", "scriptsize", "footnotesize", "small",
                 "normalsize", "large", "Large", "LARGE", "huge", "Huge")

# Measured with pdflatex (TeX Live 2023): see the module docstring.
_MEASURED = {
    ('article', '10pt'): {
        "sizes": {
            'tiny': ('5pt', '6.0pt'),
            'scriptsize': ('7pt', '8.0pt'),
            'footnotesize': ('8pt', '9.5pt'),
            'small': ('9pt', '11.0pt'),
            'normalsize': ('10pt', '12.0pt'),
            'large': ('12pt', '14.0pt'),
            'Large': ('14.4pt', '18.0pt'),
            'LARGE': ('17.28pt', '22.0pt'),
            'huge': ('20.74pt', '25.0pt'),
            'Huge': ('24.88pt', '30.0pt'),
        },
        "lengths": {
            'parindent': '15.0pt',
            'topskip': '10.0pt',
            'footskip': '30.0pt',
            'parskip': '0.0pt plus 1.0pt',
            'labelsep': '5.0pt',
            'leftmargini': '25.00003pt',
            'leftmarginii': '22.0pt',
            'leftmarginiii': '18.69997pt',
            'leftmarginiv': '16.99998pt',
            'leftmarginv': '10.00002pt',
            'leftmarginvi': '10.00002pt',
            'footnotesep': '6.65pt',
            'skipfootins': '9.0pt plus 4.0pt minus 2.0pt',
            'marginparsep': '11.0pt',
            'marginparpush': '5.0pt',
            'columnsep': '10.0pt',
            'abovedisplayskip': '10.0pt plus 2.0pt minus 5.0pt',
            'belowdisplayskip': '10.0pt plus 2.0pt minus 5.0pt',
            'abovedisplayshortskip': '0.0pt plus 3.0pt',
            'belowdisplayshortskip': '6.0pt plus 3.0pt minus 3.0pt',
            'topsep': '8.0pt plus 2.0pt minus 4.0pt',
            'partopsep': '2.0pt plus 1.0pt minus 1.0pt',
            'itemsep': '4.0pt plus 2.0pt minus 1.0pt',
            'parsep': '4.0pt plus 2.0pt minus 1.0pt',
            'smallskipamount': '3.0pt plus 1.0pt minus 1.0pt',
            'medskipamount': '6.0pt plus 2.0pt minus 2.0pt',
            'bigskipamount': '12.0pt plus 4.0pt minus 4.0pt',
            'lineskip': '1.0pt',
            'tabcolsep': '6.0pt',
            'arraycolsep': '5.0pt',
            'jot': '3.0pt',
            'fboxsep': '3.0pt',
            'fboxrule': '0.4pt',
            'arrayrulewidth': '0.4pt',
            'doublerulesep': '2.0pt',
        },
    },
    ('article', '11pt'): {
        "sizes": {
            'tiny': ('6pt', '7.0pt'),
            'scriptsize': ('8pt', '9.5pt'),
            'footnotesize': ('9pt', '11.0pt'),
            'small': ('10pt', '12.0pt'),
            'normalsize': ('10.95pt', '13.6pt'),
            'large': ('12pt', '14.0pt'),
            'Large': ('14.4pt', '18.0pt'),
            'LARGE': ('17.28pt', '22.0pt'),
            'huge': ('20.74pt', '25.0pt'),
            'Huge': ('24.88pt', '30.0pt'),
        },
        "lengths": {
            'parindent': '17.0pt',
            'topskip': '11.0pt',
            'footskip': '30.0pt',
            'parskip': '0.0pt plus 1.0pt',
            'labelsep': '5.475pt',
            'leftmargini': '27.37506pt',
            'leftmarginii': '24.09003pt',
            'leftmarginiii': '20.47649pt',
            'leftmarginiv': '18.615pt',
            'leftmarginv': '10.95003pt',
            'leftmarginvi': '10.95003pt',
            'footnotesep': '7.7pt',
            'skipfootins': '10.0pt plus 4.0pt minus 2.0pt',
            'marginparsep': '10.0pt',
            'marginparpush': '5.0pt',
            'columnsep': '10.0pt',
            'abovedisplayskip': '11.0pt plus 3.0pt minus 6.0pt',
            'belowdisplayskip': '11.0pt plus 3.0pt minus 6.0pt',
            'abovedisplayshortskip': '0.0pt plus 3.0pt',
            'belowdisplayshortskip': '6.5pt plus 3.5pt minus 3.0pt',
            'topsep': '9.0pt plus 3.0pt minus 5.0pt',
            'partopsep': '3.0pt plus 1.0pt minus 1.0pt',
            'itemsep': '4.5pt plus 2.0pt minus 1.0pt',
            'parsep': '4.5pt plus 2.0pt minus 1.0pt',
            'smallskipamount': '3.0pt plus 1.0pt minus 1.0pt',
            'medskipamount': '6.0pt plus 2.0pt minus 2.0pt',
            'bigskipamount': '12.0pt plus 4.0pt minus 4.0pt',
            'lineskip': '1.0pt',
            'tabcolsep': '6.0pt',
            'arraycolsep': '5.0pt',
            'jot': '3.0pt',
            'fboxsep': '3.0pt',
            'fboxrule': '0.4pt',
            'arrayrulewidth': '0.4pt',
            'doublerulesep': '2.0pt',
        },
    },
    ('article', '12pt'): {
        "sizes": {
            'tiny': ('6pt', '7.0pt'),
            'scriptsize': ('8pt', '9.5pt'),
            'footnotesize': ('10pt', '12.0pt'),
            'small': ('10.95pt', '13.6pt'),
            'normalsize': ('12pt', '14.5pt'),
            'large': ('14.4pt', '18.0pt'),
            'Large': ('17.28pt', '22.0pt'),
            'LARGE': ('20.74pt', '25.0pt'),
            'huge': ('24.88pt', '30.0pt'),
            'Huge': ('24.88pt', '30.0pt'),
        },
        "lengths": {
            'parindent': '17.62482pt',
            'topskip': '12.0pt',
            'footskip': '30.0pt',
            'parskip': '0.0pt plus 1.0pt',
            'labelsep': '5.87494pt',
            'leftmargini': '29.3747pt',
            'leftmarginii': '25.84969pt',
            'leftmarginiii': '21.97221pt',
            'leftmarginiv': '19.97475pt',
            'leftmarginv': '11.74988pt',
            'leftmarginvi': '11.74988pt',
            'footnotesep': '8.4pt',
            'skipfootins': '10.8pt plus 4.0pt minus 2.0pt',
            'marginparsep': '10.0pt',
            'marginparpush': '7.0pt',
            'columnsep': '10.0pt',
            'abovedisplayskip': '12.0pt plus 3.0pt minus 7.0pt',
            'belowdisplayskip': '12.0pt plus 3.0pt minus 7.0pt',
            'abovedisplayshortskip': '0.0pt plus 3.0pt',
            'belowdisplayshortskip': '6.5pt plus 3.5pt minus 3.0pt',
            'topsep': '10.0pt plus 4.0pt minus 6.0pt',
            'partopsep': '3.0pt plus 2.0pt minus 2.0pt',
            'itemsep': '5.0pt plus 2.5pt minus 1.0pt',
            'parsep': '5.0pt plus 2.5pt minus 1.0pt',
            'smallskipamount': '3.0pt plus 1.0pt minus 1.0pt',
            'medskipamount': '6.0pt plus 2.0pt minus 2.0pt',
            'bigskipamount': '12.0pt plus 4.0pt minus 4.0pt',
            'lineskip': '1.0pt',
            'tabcolsep': '6.0pt',
            'arraycolsep': '5.0pt',
            'jot': '3.0pt',
            'fboxsep': '3.0pt',
            'fboxrule': '0.4pt',
            'arrayrulewidth': '0.4pt',
            'doublerulesep': '2.0pt',
        },
    },
    ('book', '10pt'): {
        "sizes": {
            'tiny': ('5pt', '6.0pt'),
            'scriptsize': ('7pt', '8.0pt'),
            'footnotesize': ('8pt', '9.5pt'),
            'small': ('9pt', '11.0pt'),
            'normalsize': ('10pt', '12.0pt'),
            'large': ('12pt', '14.0pt'),
            'Large': ('14.4pt', '18.0pt'),
            'LARGE': ('17.28pt', '22.0pt'),
            'huge': ('20.74pt', '25.0pt'),
            'Huge': ('24.88pt', '30.0pt'),
        },
        "lengths": {
            'parindent': '15.0pt',
            'topskip': '10.0pt',
            'footskip': '25.29494pt',
            'parskip': '0.0pt plus 1.0pt',
            'labelsep': '5.0pt',
            'leftmargini': '25.00003pt',
            'leftmarginii': '22.0pt',
            'leftmarginiii': '18.69997pt',
            'leftmarginiv': '16.99998pt',
            'leftmarginv': '10.00002pt',
            'leftmarginvi': '10.00002pt',
            'footnotesep': '6.65pt',
            'skipfootins': '9.0pt plus 4.0pt minus 2.0pt',
            'marginparsep': '7.0pt',
            'marginparpush': '5.0pt',
            'columnsep': '10.0pt',
            'abovedisplayskip': '10.0pt plus 2.0pt minus 5.0pt',
            'belowdisplayskip': '10.0pt plus 2.0pt minus 5.0pt',
            'abovedisplayshortskip': '0.0pt plus 3.0pt',
            'belowdisplayshortskip': '6.0pt plus 3.0pt minus 3.0pt',
            'topsep': '8.0pt plus 2.0pt minus 4.0pt',
            'partopsep': '2.0pt plus 1.0pt minus 1.0pt',
            'itemsep': '4.0pt plus 2.0pt minus 1.0pt',
            'parsep': '4.0pt plus 2.0pt minus 1.0pt',
            'smallskipamount': '3.0pt plus 1.0pt minus 1.0pt',
            'medskipamount': '6.0pt plus 2.0pt minus 2.0pt',
            'bigskipamount': '12.0pt plus 4.0pt minus 4.0pt',
            'lineskip': '1.0pt',
            'tabcolsep': '6.0pt',
            'arraycolsep': '5.0pt',
            'jot': '3.0pt',
            'fboxsep': '3.0pt',
            'fboxrule': '0.4pt',
            'arrayrulewidth': '0.4pt',
            'doublerulesep': '2.0pt',
        },
    },
    ('book', '11pt'): {
        "sizes": {
            'tiny': ('6pt', '7.0pt'),
            'scriptsize': ('8pt', '9.5pt'),
            'footnotesize': ('9pt', '11.0pt'),
            'small': ('10pt', '12.0pt'),
            'normalsize': ('10.95pt', '13.6pt'),
            'large': ('12pt', '14.0pt'),
            'Large': ('14.4pt', '18.0pt'),
            'LARGE': ('17.28pt', '22.0pt'),
            'huge': ('20.74pt', '25.0pt'),
            'Huge': ('24.88pt', '30.0pt'),
        },
        "lengths": {
            'parindent': '17.0pt',
            'topskip': '11.0pt',
            'footskip': '27.46295pt',
            'parskip': '0.0pt plus 1.0pt',
            'labelsep': '5.475pt',
            'leftmargini': '27.37506pt',
            'leftmarginii': '24.09003pt',
            'leftmarginiii': '20.47649pt',
            'leftmarginiv': '18.615pt',
            'leftmarginv': '10.95003pt',
            'leftmarginvi': '10.95003pt',
            'footnotesep': '7.7pt',
            'skipfootins': '10.0pt plus 4.0pt minus 2.0pt',
            'marginparsep': '7.0pt',
            'marginparpush': '5.0pt',
            'columnsep': '10.0pt',
            'abovedisplayskip': '11.0pt plus 3.0pt minus 6.0pt',
            'belowdisplayskip': '11.0pt plus 3.0pt minus 6.0pt',
            'abovedisplayshortskip': '0.0pt plus 3.0pt',
            'belowdisplayshortskip': '6.5pt plus 3.5pt minus 3.0pt',
            'topsep': '9.0pt plus 3.0pt minus 5.0pt',
            'partopsep': '3.0pt plus 1.0pt minus 1.0pt',
            'itemsep': '4.5pt plus 2.0pt minus 1.0pt',
            'parsep': '4.5pt plus 2.0pt minus 1.0pt',
            'smallskipamount': '3.0pt plus 1.0pt minus 1.0pt',
            'medskipamount': '6.0pt plus 2.0pt minus 2.0pt',
            'bigskipamount': '12.0pt plus 4.0pt minus 4.0pt',
            'lineskip': '1.0pt',
            'tabcolsep': '6.0pt',
            'arraycolsep': '5.0pt',
            'jot': '3.0pt',
            'fboxsep': '3.0pt',
            'fboxrule': '0.4pt',
            'arrayrulewidth': '0.4pt',
            'doublerulesep': '2.0pt',
        },
    },
    ('book', '12pt'): {
        "sizes": {
            'tiny': ('6pt', '7.0pt'),
            'scriptsize': ('8pt', '9.5pt'),
            'footnotesize': ('10pt', '12.0pt'),
            'small': ('10.95pt', '13.6pt'),
            'normalsize': ('12pt', '14.5pt'),
            'large': ('14.4pt', '18.0pt'),
            'Large': ('17.28pt', '22.0pt'),
            'LARGE': ('20.74pt', '25.0pt'),
            'huge': ('24.88pt', '30.0pt'),
            'Huge': ('24.88pt', '30.0pt'),
        },
        "lengths": {
            'parindent': '17.62482pt',
            'topskip': '12.0pt',
            'footskip': '30.0pt',
            'parskip': '0.0pt plus 1.0pt',
            'labelsep': '5.87494pt',
            'leftmargini': '29.3747pt',
            'leftmarginii': '25.84969pt',
            'leftmarginiii': '21.97221pt',
            'leftmarginiv': '19.97475pt',
            'leftmarginv': '11.74988pt',
            'leftmarginvi': '11.74988pt',
            'footnotesep': '8.4pt',
            'skipfootins': '10.8pt plus 4.0pt minus 2.0pt',
            'marginparsep': '7.0pt',
            'marginparpush': '7.0pt',
            'columnsep': '10.0pt',
            'abovedisplayskip': '12.0pt plus 3.0pt minus 7.0pt',
            'belowdisplayskip': '12.0pt plus 3.0pt minus 7.0pt',
            'abovedisplayshortskip': '0.0pt plus 3.0pt',
            'belowdisplayshortskip': '6.5pt plus 3.5pt minus 3.0pt',
            'topsep': '10.0pt plus 4.0pt minus 6.0pt',
            'partopsep': '3.0pt plus 2.0pt minus 2.0pt',
            'itemsep': '5.0pt plus 2.5pt minus 1.0pt',
            'parsep': '5.0pt plus 2.5pt minus 1.0pt',
            'smallskipamount': '3.0pt plus 1.0pt minus 1.0pt',
            'medskipamount': '6.0pt plus 2.0pt minus 2.0pt',
            'bigskipamount': '12.0pt plus 4.0pt minus 4.0pt',
            'lineskip': '1.0pt',
            'tabcolsep': '6.0pt',
            'arraycolsep': '5.0pt',
            'jot': '3.0pt',
            'fboxsep': '3.0pt',
            'fboxrule': '0.4pt',
            'arrayrulewidth': '0.4pt',
            'doublerulesep': '2.0pt',
        },
    },
    ('report', '10pt'): {
        "sizes": {
            'tiny': ('5pt', '6.0pt'),
            'scriptsize': ('7pt', '8.0pt'),
            'footnotesize': ('8pt', '9.5pt'),
            'small': ('9pt', '11.0pt'),
            'normalsize': ('10pt', '12.0pt'),
            'large': ('12pt', '14.0pt'),
            'Large': ('14.4pt', '18.0pt'),
            'LARGE': ('17.28pt', '22.0pt'),
            'huge': ('20.74pt', '25.0pt'),
            'Huge': ('24.88pt', '30.0pt'),
        },
        "lengths": {
            'parindent': '15.0pt',
            'topskip': '10.0pt',
            'footskip': '30.0pt',
            'parskip': '0.0pt plus 1.0pt',
            'labelsep': '5.0pt',
            'leftmargini': '25.00003pt',
            'leftmarginii': '22.0pt',
            'leftmarginiii': '18.69997pt',
            'leftmarginiv': '16.99998pt',
            'leftmarginv': '10.00002pt',
            'leftmarginvi': '10.00002pt',
            'footnotesep': '6.65pt',
            'skipfootins': '9.0pt plus 4.0pt minus 2.0pt',
            'marginparsep': '11.0pt',
            'marginparpush': '5.0pt',
            'columnsep': '10.0pt',
            'abovedisplayskip': '10.0pt plus 2.0pt minus 5.0pt',
            'belowdisplayskip': '10.0pt plus 2.0pt minus 5.0pt',
            'abovedisplayshortskip': '0.0pt plus 3.0pt',
            'belowdisplayshortskip': '6.0pt plus 3.0pt minus 3.0pt',
            'topsep': '8.0pt plus 2.0pt minus 4.0pt',
            'partopsep': '2.0pt plus 1.0pt minus 1.0pt',
            'itemsep': '4.0pt plus 2.0pt minus 1.0pt',
            'parsep': '4.0pt plus 2.0pt minus 1.0pt',
            'smallskipamount': '3.0pt plus 1.0pt minus 1.0pt',
            'medskipamount': '6.0pt plus 2.0pt minus 2.0pt',
            'bigskipamount': '12.0pt plus 4.0pt minus 4.0pt',
            'lineskip': '1.0pt',
            'tabcolsep': '6.0pt',
            'arraycolsep': '5.0pt',
            'jot': '3.0pt',
            'fboxsep': '3.0pt',
            'fboxrule': '0.4pt',
            'arrayrulewidth': '0.4pt',
            'doublerulesep': '2.0pt',
        },
    },
    ('report', '11pt'): {
        "sizes": {
            'tiny': ('6pt', '7.0pt'),
            'scriptsize': ('8pt', '9.5pt'),
            'footnotesize': ('9pt', '11.0pt'),
            'small': ('10pt', '12.0pt'),
            'normalsize': ('10.95pt', '13.6pt'),
            'large': ('12pt', '14.0pt'),
            'Large': ('14.4pt', '18.0pt'),
            'LARGE': ('17.28pt', '22.0pt'),
            'huge': ('20.74pt', '25.0pt'),
            'Huge': ('24.88pt', '30.0pt'),
        },
        "lengths": {
            'parindent': '17.0pt',
            'topskip': '11.0pt',
            'footskip': '30.0pt',
            'parskip': '0.0pt plus 1.0pt',
            'labelsep': '5.475pt',
            'leftmargini': '27.37506pt',
            'leftmarginii': '24.09003pt',
            'leftmarginiii': '20.47649pt',
            'leftmarginiv': '18.615pt',
            'leftmarginv': '10.95003pt',
            'leftmarginvi': '10.95003pt',
            'footnotesep': '7.7pt',
            'skipfootins': '10.0pt plus 4.0pt minus 2.0pt',
            'marginparsep': '10.0pt',
            'marginparpush': '5.0pt',
            'columnsep': '10.0pt',
            'abovedisplayskip': '11.0pt plus 3.0pt minus 6.0pt',
            'belowdisplayskip': '11.0pt plus 3.0pt minus 6.0pt',
            'abovedisplayshortskip': '0.0pt plus 3.0pt',
            'belowdisplayshortskip': '6.5pt plus 3.5pt minus 3.0pt',
            'topsep': '9.0pt plus 3.0pt minus 5.0pt',
            'partopsep': '3.0pt plus 1.0pt minus 1.0pt',
            'itemsep': '4.5pt plus 2.0pt minus 1.0pt',
            'parsep': '4.5pt plus 2.0pt minus 1.0pt',
            'smallskipamount': '3.0pt plus 1.0pt minus 1.0pt',
            'medskipamount': '6.0pt plus 2.0pt minus 2.0pt',
            'bigskipamount': '12.0pt plus 4.0pt minus 4.0pt',
            'lineskip': '1.0pt',
            'tabcolsep': '6.0pt',
            'arraycolsep': '5.0pt',
            'jot': '3.0pt',
            'fboxsep': '3.0pt',
            'fboxrule': '0.4pt',
            'arrayrulewidth': '0.4pt',
            'doublerulesep': '2.0pt',
        },
    },
    ('report', '12pt'): {
        "sizes": {
            'tiny': ('6pt', '7.0pt'),
            'scriptsize': ('8pt', '9.5pt'),
            'footnotesize': ('10pt', '12.0pt'),
            'small': ('10.95pt', '13.6pt'),
            'normalsize': ('12pt', '14.5pt'),
            'large': ('14.4pt', '18.0pt'),
            'Large': ('17.28pt', '22.0pt'),
            'LARGE': ('20.74pt', '25.0pt'),
            'huge': ('24.88pt', '30.0pt'),
            'Huge': ('24.88pt', '30.0pt'),
        },
        "lengths": {
            'parindent': '17.62482pt',
            'topskip': '12.0pt',
            'footskip': '30.0pt',
            'parskip': '0.0pt plus 1.0pt',
            'labelsep': '5.87494pt',
            'leftmargini': '29.3747pt',
            'leftmarginii': '25.84969pt',
            'leftmarginiii': '21.97221pt',
            'leftmarginiv': '19.97475pt',
            'leftmarginv': '11.74988pt',
            'leftmarginvi': '11.74988pt',
            'footnotesep': '8.4pt',
            'skipfootins': '10.8pt plus 4.0pt minus 2.0pt',
            'marginparsep': '10.0pt',
            'marginparpush': '7.0pt',
            'columnsep': '10.0pt',
            'abovedisplayskip': '12.0pt plus 3.0pt minus 7.0pt',
            'belowdisplayskip': '12.0pt plus 3.0pt minus 7.0pt',
            'abovedisplayshortskip': '0.0pt plus 3.0pt',
            'belowdisplayshortskip': '6.5pt plus 3.5pt minus 3.0pt',
            'topsep': '10.0pt plus 4.0pt minus 6.0pt',
            'partopsep': '3.0pt plus 2.0pt minus 2.0pt',
            'itemsep': '5.0pt plus 2.5pt minus 1.0pt',
            'parsep': '5.0pt plus 2.5pt minus 1.0pt',
            'smallskipamount': '3.0pt plus 1.0pt minus 1.0pt',
            'medskipamount': '6.0pt plus 2.0pt minus 2.0pt',
            'bigskipamount': '12.0pt plus 4.0pt minus 4.0pt',
            'lineskip': '1.0pt',
            'tabcolsep': '6.0pt',
            'arraycolsep': '5.0pt',
            'jot': '3.0pt',
            'fboxsep': '3.0pt',
            'fboxrule': '0.4pt',
            'arrayrulewidth': '0.4pt',
            'doublerulesep': '2.0pt',
        },
    },
}


# The quad (\\fontdimen6, an ``em``) and x-height (\\fontdimen5, an ``ex``) of
# the body font each size option sets -- the same at every class -- under
# Computer Modern (the default OT1 cmr10 / cmr12) and under Latin Modern
# (T1, lmodern: ec-lmr10 / ec-lmr12), measured with pdflatex as TeX printed
# them (``\\the\\fontdimen6\\font``): what a length in ems or exes measures in
# the preamble, where the body font is in force.
_BODY_EM_EX = {
    ("cm", "10pt"): ("10.00002pt", "4.30554pt"),
    ("cm", "11pt"): ("10.95003pt", "4.71457pt"),
    ("cm", "12pt"): ("11.74988pt", "5.16667pt"),
    ("lm", "10pt"): ("10.0pt", "4.3055pt"),
    ("lm", "11pt"): ("10.95pt", "4.71451pt"),
    ("lm", "12pt"): ("11.74983pt", "5.16667pt"),
}

# The list and display skips (size1X.clo / bk1X.clo, measured with pdflatex
# as the lengths above are; report and book measure the same as article):
# for each size option, under each size command that sets them -- \\normalsize,
# \\small and \\footnotesize define \\@listi and set the display skips --
# \\@listi's \\topsep, \\parsep and \\itemsep and the four display skips
# (\\abovedisplayskip, \\belowdisplayskip and the short ones); and
# \\@listii's, and \\@listiii's with the \\partopsep it sets (the deeper
# depths set none).
_VERTICAL_SKIPS = {
    '10pt': {
        'normalsize': {
            'listi': (
                '8.0pt plus 2.0pt minus 4.0pt',
                '4.0pt plus 2.0pt minus 1.0pt',
                '4.0pt plus 2.0pt minus 1.0pt',
            ),
            'displays': (
                '10.0pt plus 2.0pt minus 5.0pt',
                '10.0pt plus 2.0pt minus 5.0pt',
                '0.0pt plus 3.0pt',
                '6.0pt plus 3.0pt minus 3.0pt',
            ),
        },
        'small': {
            'listi': (
                '4.0pt plus 2.0pt minus 2.0pt',
                '2.0pt plus 1.0pt minus 1.0pt',
                '2.0pt plus 1.0pt minus 1.0pt',
            ),
            'displays': (
                '8.5pt plus 3.0pt minus 4.0pt',
                '8.5pt plus 3.0pt minus 4.0pt',
                '0.0pt plus 2.0pt',
                '4.0pt plus 2.0pt minus 2.0pt',
            ),
        },
        'footnotesize': {
            'listi': (
                '3.0pt plus 1.0pt minus 1.0pt',
                '2.0pt plus 1.0pt minus 1.0pt',
                '2.0pt plus 1.0pt minus 1.0pt',
            ),
            'displays': (
                '6.0pt plus 2.0pt minus 4.0pt',
                '6.0pt plus 2.0pt minus 4.0pt',
                '0.0pt plus 1.0pt',
                '3.0pt plus 1.0pt minus 2.0pt',
            ),
        },
        'listii': (
            '4.0pt plus 2.0pt minus 1.0pt',
            '2.0pt plus 1.0pt minus 1.0pt',
            '2.0pt plus 1.0pt minus 1.0pt',
        ),
        'listiii': (
            '2.0pt plus 1.0pt minus 1.0pt',
            '0.0pt',
            '2.0pt plus 1.0pt minus 1.0pt',
            '1.0pt minus 1.0pt',
        ),
    },
    '11pt': {
        'normalsize': {
            'listi': (
                '9.0pt plus 3.0pt minus 5.0pt',
                '4.5pt plus 2.0pt minus 1.0pt',
                '4.5pt plus 2.0pt minus 1.0pt',
            ),
            'displays': (
                '11.0pt plus 3.0pt minus 6.0pt',
                '11.0pt plus 3.0pt minus 6.0pt',
                '0.0pt plus 3.0pt',
                '6.5pt plus 3.5pt minus 3.0pt',
            ),
        },
        'small': {
            'listi': (
                '6.0pt plus 2.0pt minus 2.0pt',
                '3.0pt plus 2.0pt minus 1.0pt',
                '3.0pt plus 2.0pt minus 1.0pt',
            ),
            'displays': (
                '10.0pt plus 2.0pt minus 5.0pt',
                '10.0pt plus 2.0pt minus 5.0pt',
                '0.0pt plus 3.0pt',
                '6.0pt plus 3.0pt minus 3.0pt',
            ),
        },
        'footnotesize': {
            'listi': (
                '4.0pt plus 2.0pt minus 2.0pt',
                '2.0pt plus 1.0pt minus 1.0pt',
                '2.0pt plus 1.0pt minus 1.0pt',
            ),
            'displays': (
                '8.0pt plus 2.0pt minus 4.0pt',
                '8.0pt plus 2.0pt minus 4.0pt',
                '0.0pt plus 1.0pt',
                '4.0pt plus 2.0pt minus 2.0pt',
            ),
        },
        'listii': (
            '4.5pt plus 2.0pt minus 1.0pt',
            '2.0pt plus 1.0pt minus 1.0pt',
            '2.0pt plus 1.0pt minus 1.0pt',
        ),
        'listiii': (
            '2.0pt plus 1.0pt minus 1.0pt',
            '0.0pt',
            '2.0pt plus 1.0pt minus 1.0pt',
            '1.0pt minus 1.0pt',
        ),
    },
    '12pt': {
        'normalsize': {
            'listi': (
                '10.0pt plus 4.0pt minus 6.0pt',
                '5.0pt plus 2.5pt minus 1.0pt',
                '5.0pt plus 2.5pt minus 1.0pt',
            ),
            'displays': (
                '12.0pt plus 3.0pt minus 7.0pt',
                '12.0pt plus 3.0pt minus 7.0pt',
                '0.0pt plus 3.0pt',
                '6.5pt plus 3.5pt minus 3.0pt',
            ),
        },
        'small': {
            'listi': (
                '9.0pt plus 3.0pt minus 5.0pt',
                '4.5pt plus 2.0pt minus 1.0pt',
                '4.5pt plus 2.0pt minus 1.0pt',
            ),
            'displays': (
                '11.0pt plus 3.0pt minus 6.0pt',
                '11.0pt plus 3.0pt minus 6.0pt',
                '0.0pt plus 3.0pt',
                '6.5pt plus 3.5pt minus 3.0pt',
            ),
        },
        'footnotesize': {
            'listi': (
                '6.0pt plus 2.0pt minus 2.0pt',
                '3.0pt plus 2.0pt minus 1.0pt',
                '3.0pt plus 2.0pt minus 1.0pt',
            ),
            'displays': (
                '10.0pt plus 2.0pt minus 5.0pt',
                '10.0pt plus 2.0pt minus 5.0pt',
                '0.0pt plus 3.0pt',
                '6.0pt plus 3.0pt minus 3.0pt',
            ),
        },
        'listii': (
            '5.0pt plus 2.5pt minus 1.0pt',
            '2.5pt plus 1.0pt minus 1.0pt',
            '2.5pt plus 1.0pt minus 1.0pt',
        ),
        'listiii': (
            '2.5pt plus 1.0pt minus 1.0pt',
            '0.0pt',
            '2.5pt plus 1.0pt minus 1.0pt',
            '1.0pt minus 1.0pt',
        ),
    },
}

# The size commands that set the list and display skips in force.
SKIP_SIZES = ("normalsize", "small", "footnotesize")

# The classes and size options the table measures.
CLASSES = ("article", "report", "book")
SIZE_OPTIONS = ("10pt", "11pt", "12pt")
DEFAULT_SIZE_OPTION = "10pt"

# The text width each size option's class caps \textwidth at (size1X.clo /
# bk1X.clo: \@tempdimb), and the two-sided classes (book prints two-sided
# unless told otherwise).
_TEXTWIDTH_CAP = {"10pt": "345pt", "11pt": "360pt", "12pt": "390pt"}
_TWOSIDE_DEFAULT = frozenset(("book",))

# setspace.sty's size-dependent stretches (\@ptsize 0 / 1 / 2).
_SETSPACE = {
    "onehalfspacing": {"10pt": "1.25", "11pt": "1.213", "12pt": "1.241"},
    "doublespacing": {"10pt": "1.667", "11pt": "1.618", "12pt": "1.655"},
}


def _glue(text):
    """``(natural, stretch, shrink)`` scaled points of a glue as TeX prints
    it (``8.0pt plus 2.0pt minus 4.0pt``); stretch and shrink are 0 when
    absent.  None for anything else."""
    parts = text.split()
    natural = scan_length(parts[0]) if parts else None
    if natural is None:
        return None
    stretch = shrink = 0
    rest = parts[1:]
    while rest:
        if len(rest) < 2 or rest[0] not in ("plus", "minus"):
            return None
        value = scan_length(rest[1])
        if value is None:
            return None
        if rest[0] == "plus":
            stretch = value
        else:
            shrink = value
        rest = rest[2:]
    return (natural, stretch, shrink)


class ClassMetrics:
    """One class at one size option: its size commands and lengths, in
    scaled points."""

    __slots__ = ("document_class", "size_option", "_sizes", "_glues",
                 "_skips")

    def __init__(self, document_class, size_option, measured):
        self.document_class = document_class
        self.size_option = size_option
        self._sizes = {name: (scan_length(size), scan_length(skip))
                       for name, (size, skip) in measured["sizes"].items()}
        self._glues = {name: _glue(value)
                       for name, value in measured["lengths"].items()}
        self._skips = _VERTICAL_SKIPS[size_option]

    def size(self, command):
        """``(font size, \\baselineskip)`` in scaled points that size
        command ``command`` (one of SIZE_COMMANDS) sets."""
        return self._sizes[command]

    def body(self):
        """``\\normalsize``'s ``(font size, \\baselineskip)``, scaled
        points."""
        return self._sizes["normalsize"]

    def length(self, name):
        """The natural width, in scaled points, of the class's length or
        glue ``name`` (a key of the measured table)."""
        return self._glues[name][0]

    def glue(self, name):
        """``(natural, stretch, shrink)`` scaled points of the class's glue
        ``name``."""
        return self._glues[name]

    def list_skips(self, size="normalsize"):
        """\\@listi's ``(\\topsep, \\parsep, \\itemsep)`` under the size
        command ``size`` (one of SKIP_SIZES), each ``(natural, stretch,
        shrink)`` scaled points."""
        return tuple(_glue(value)
                     for value in self._skips[size]["listi"])

    def deeper_list_skips(self):
        """\\@listii's ``(\\topsep, \\parsep, \\itemsep)`` and
        \\@listiii's ``(\\topsep, \\parsep, \\itemsep, \\partopsep)``,
        each glue ``(natural, stretch, shrink)`` scaled points."""
        return (tuple(_glue(value) for value in self._skips["listii"]),
                tuple(_glue(value) for value in self._skips["listiii"]))

    def display_skips(self, size="normalsize"):
        """The display skips the size command ``size`` (one of SKIP_SIZES)
        sets: ``(\\abovedisplayskip, \\belowdisplayskip,
        \\abovedisplayshortskip, \\belowdisplayshortskip)``, each
        ``(natural, stretch, shrink)`` scaled points."""
        return tuple(_glue(value)
                     for value in self._skips[size]["displays"])

    def sizes(self):
        """Every size command's ``(name, font size, \\baselineskip)``,
        smallest first, in scaled points."""
        return tuple((name,) + self._sizes[name] for name in SIZE_COMMANDS)

    def twoside_default(self):
        """Whether the class prints two-sided unless told otherwise."""
        return self.document_class in _TWOSIDE_DEFAULT

    def marginpar_width_sp(self, paper_width_sp, twoside):
        """The class's ``\\marginparwidth`` on paper ``paper_width_sp`` wide,
        one- or two-sided, by the class's own arithmetic (module
        docstring)."""
        tempdima = paper_width_sp - scan_length("2in")
        cap = scan_length(_TEXTWIDTH_CAP[self.size_option])
        textwidth = _settopoint(cap if tempdima > cap else tempdima)
        rest = paper_width_sp - textwidth
        factor = scan_factor(".6" if twoside else ".5")
        width = (scale_length(factor, rest) if rest >= 0
                 else -scale_length(factor, -rest))
        width -= self.length("marginparsep")
        width -= scan_length("0.4in")
        if not twoside:
            width -= scan_length(".4in")
        if width > scan_length("2in"):
            width = scan_length("2in")
        return _settopoint(width)


def _settopoint(length_sp):
    """LaTeX's ``\\@settopoint``: divide by 1pt (TeX truncates toward zero)
    and multiply back."""
    whole = abs(length_sp) // SP_PER_PT * SP_PER_PT
    return whole if length_sp >= 0 else -whole


_CACHE = {}


def class_metrics(document_class, size_option=None):
    """The ClassMetrics of ``document_class`` at ``size_option`` (the class's
    default, 10pt, when None), or None for a class or option the table does
    not hold."""
    size_option = size_option or DEFAULT_SIZE_OPTION
    key = (document_class, size_option)
    if key not in _MEASURED:
        return None
    found = _CACHE.get(key)
    if found is None:
        found = _CACHE[key] = ClassMetrics(document_class, size_option,
                                           _MEASURED[key])
    return found


def body_em_ex_sp(size_option=None, latin_modern=False):
    """``(em, ex)`` scaled points of the body font a class sets at
    ``size_option`` (its default, 10pt, when None), in Latin Modern
    (``latin_modern``: the source loads lmodern) or Computer Modern; None for
    an option the table does not hold."""
    found = _BODY_EM_EX.get(("lm" if latin_modern else "cm",
                             size_option or DEFAULT_SIZE_OPTION))
    if found is None:
        return None
    return scan_length(found[0]), scan_length(found[1])


def setspace_stretch(command, size_option=None):
    """The ``\\baselinestretch`` setspace's ``\\onehalfspacing`` or
    ``\\doublespacing`` sets at ``size_option`` (a decimal string), or None
    for another command."""
    table = _SETSPACE.get(command)
    if table is None:
        return None
    return table.get(size_option or DEFAULT_SIZE_OPTION, table["10pt"])


def stretched_sp(baselineskip_sp, stretch):
    """``\\baselineskip`` under the decimal stretch ``stretch`` (a string, as
    \\linespread or \\setstretch is given it), as ``\\selectfont`` forms it;
    None when ``stretch`` is not a decimal factor."""
    factor = scan_factor(str(stretch))
    if factor is None:
        return None
    return scale_length(factor, baselineskip_sp)


__all__ = ("SIZE_COMMANDS", "SKIP_SIZES", "CLASSES", "SIZE_OPTIONS",
           "DEFAULT_SIZE_OPTION",
           "ClassMetrics", "class_metrics", "body_em_ex_sp",
           "setspace_stretch", "stretched_sp")
