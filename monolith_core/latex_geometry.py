"""monolith_core.latex_geometry -- the page a LaTeX source lays its text on.

A LaTeX picture is usually sized against the text block
(``width=0.5\\textwidth``),
which LaTeX computes from the document class, its size and paper options and
the ``geometry`` package. The import cannot compile the source to ask, so this
module computes the same numbers the way TeX does -- or reports that it
cannot:

* The standard classes (``article``, ``report``, ``book``) at each of their
  size and paper options: the values pdflatex itself sets, measured in scaled
  points (:data:`CLASS_LAYOUTS`).
* ``geometry``'s documented options, computed with TeX's own integer
  arithmetic (:func:`scan_length`, :func:`scale_length`): a length is read
  the way TeX's ``scan_dimen`` reads it and a factor applied the way it
  multiplies a dimension by a decimal coefficient, so every result matches
  pdflatex to the scaled point.
* ``twocolumn``: the column is ``(\\textwidth - \\columnsep) / 2``, as the
  classes set it.

Anything else -- another class, a ``geometry`` option or unit this module
does not compute -- leaves the layout unknown, with the reason: a size
depending on it is reported, never guessed.

Lengths are integer scaled points (1/65536 TeX point) throughout;
:func:`to_bp` gives Monolith's points (PostScript points, 1/72 inch).

Qt-free.
"""

import re

from .latex_reader import key_values

SP_PER_PT = 65536

# The standard classes' layout, as pdflatex sets it for
# ``\\documentclass[<size>,<paper>,<columns>,<sides>(,landscape)]{<class>}``
# -- every combination measured, in scaled points, keyed (class, size, paper,
# onecolumn/twocolumn, portrait/landscape, oneside/twoside): (paperwidth,
# paperheight, textwidth, textheight, oddsidemargin, topmargin, headheight,
# headsep, columnsep). In two columns each column is (textwidth -
# columnsep) / 2, as measured in every case.
CLASS_LAYOUTS = {
    ("article", "10pt", "a4paper", "onecolumn", "landscape", "oneside"):
        (55380990, 39158276, 22609920, 22675456, 11599872, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "a4paper", "onecolumn", "landscape", "twoside"):
        (55380990, 39158276, 22609920, 22675456, 8323072, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "a4paper", "onecolumn", "portrait", "oneside"):
        (39158276, 55380990, 22609920, 39190528, 3473408, 1114112, 786432,
         1638400, 655360),
    ("article", "10pt", "a4paper", "onecolumn", "portrait", "twoside"):
        (39158276, 55380990, 22609920, 39190528, 1835008, 1114112, 786432,
         1638400, 655360),
    ("article", "10pt", "a4paper", "twocolumn", "landscape", "oneside"):
        (55380990, 39158276, 45219840, 22675456, 327680, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "a4paper", "twocolumn", "landscape", "twoside"):
        (55380990, 39158276, 45219840, 22675456, -655360, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "a4paper", "twocolumn", "portrait", "oneside"):
        (39158276, 55380990, 29622272, 39190528, 0, 1114112, 786432, 1638400,
         655360),
    ("article", "10pt", "a4paper", "twocolumn", "portrait", "twoside"):
        (39158276, 55380990, 29622272, 39190528, -917504, 1114112, 786432,
         1638400, 655360),
    ("article", "10pt", "a5paper", "onecolumn", "landscape", "oneside"):
        (39158276, 27597261, 22609920, 11665408, 3473408, 983040, 786432,
         1638400, 655360),
    ("article", "10pt", "a5paper", "onecolumn", "landscape", "twoside"):
        (39158276, 27597261, 22609920, 11665408, 1835008, 983040, 786432,
         1638400, 655360),
    ("article", "10pt", "a5paper", "onecolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22675456, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "10pt", "a5paper", "onecolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22675456, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "a5paper", "twocolumn", "landscape", "oneside"):
        (39158276, 27597261, 29622272, 11665408, 0, 983040, 786432, 1638400,
         655360),
    ("article", "10pt", "a5paper", "twocolumn", "landscape", "twoside"):
        (39158276, 27597261, 29622272, 11665408, -917504, 983040, 786432,
         1638400, 655360),
    ("article", "10pt", "a5paper", "twocolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22675456, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "10pt", "a5paper", "twocolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22675456, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "b5paper", "onecolumn", "landscape", "oneside"):
        (46616995, 32818364, 22609920, 16384000, 7208960, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "b5paper", "onecolumn", "landscape", "twoside"):
        (46616995, 32818364, 22609920, 16384000, 4849664, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "b5paper", "onecolumn", "portrait", "oneside"):
        (32818364, 46616995, 22609920, 30539776, 327680, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "b5paper", "onecolumn", "portrait", "twoside"):
        (32818364, 46616995, 22609920, 30539776, -589824, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "b5paper", "twocolumn", "landscape", "oneside"):
        (46616995, 32818364, 37093376, 16384000, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "10pt", "b5paper", "twocolumn", "landscape", "twoside"):
        (46616995, 32818364, 37093376, 16384000, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "b5paper", "twocolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30539776, 0, 1048576, 786432, 1638400,
         655360),
    ("article", "10pt", "b5paper", "twocolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30539776, -917504, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "executivepaper", "onecolumn", "landscape", "oneside"):
        (49731010, 34338078, 22609920, 17956864, 8781824, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "executivepaper", "onecolumn", "landscape", "twoside"):
        (49731010, 34338078, 22609920, 17956864, 6094848, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "executivepaper", "onecolumn", "portrait", "oneside"):
        (34338078, 49731010, 22609920, 33685504, 1114112, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "executivepaper", "onecolumn", "portrait", "twoside"):
        (34338078, 49731010, 22609920, 33685504, 0, 1048576, 786432, 1638400,
         655360),
    ("article", "10pt", "executivepaper", "twocolumn", "landscape", "oneside"):
        (49731010, 34338078, 40239104, 17956864, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "10pt", "executivepaper", "twocolumn", "landscape", "twoside"):
        (49731010, 34338078, 40239104, 17956864, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "10pt", "executivepaper", "twocolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33685504, 0, 1048576, 786432, 1638400,
         655360),
    ("article", "10pt", "executivepaper", "twocolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33685504, -917504, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "legalpaper", "onecolumn", "landscape", "oneside"):
        (66308014, 40258437, 22609920, 24248320, 17104896, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "legalpaper", "onecolumn", "landscape", "twoside"):
        (66308014, 40258437, 22609920, 24248320, 12713984, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "legalpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 66308014, 22609920, 50200576, 4063232, 1114112, 786432,
         1638400, 655360),
    ("article", "10pt", "legalpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 66308014, 22609920, 50200576, 2293760, 1114112, 786432,
         1638400, 655360),
    ("article", "10pt", "legalpaper", "twocolumn", "landscape", "oneside"):
        (66308014, 40258437, 45219840, 24248320, 5767168, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "legalpaper", "twocolumn", "landscape", "twoside"):
        (66308014, 40258437, 45219840, 24248320, 3670016, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "legalpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 66308014, 30736384, 50200576, 0, 1114112, 786432, 1638400,
         655360),
    ("article", "10pt", "legalpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 66308014, 30736384, 50200576, -917504, 1114112, 786432,
         1638400, 655360),
    ("article", "10pt", "letterpaper", "onecolumn", "landscape", "oneside"):
        (52099153, 40258437, 22609920, 24248320, 9961472, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "letterpaper", "onecolumn", "landscape", "twoside"):
        (52099153, 40258437, 22609920, 24248320, 7012352, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "letterpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 52099153, 22609920, 36044800, 4063232, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "letterpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 52099153, 22609920, 36044800, 2293760, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "letterpaper", "twocolumn", "landscape", "oneside"):
        (52099153, 40258437, 42598400, 24248320, 0, 1048576, 786432, 1638400,
         655360),
    ("article", "10pt", "letterpaper", "twocolumn", "landscape", "twoside"):
        (52099153, 40258437, 42598400, 24248320, -917504, 1048576, 786432,
         1638400, 655360),
    ("article", "10pt", "letterpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 52099153, 30736384, 36044800, 0, 1048576, 786432, 1638400,
         655360),
    ("article", "10pt", "letterpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 52099153, 30736384, 36044800, -917504, 1048576, 786432,
         1638400, 655360),
    ("article", "11pt", "a4paper", "onecolumn", "landscape", "oneside"):
        (55380990, 39158276, 23592960, 23003146, 11141120, 1114112, 786432,
         1638400, 655360),
    ("article", "11pt", "a4paper", "onecolumn", "landscape", "twoside"):
        (55380990, 39158276, 23592960, 23003146, 7929856, 1114112, 786432,
         1638400, 655360),
    ("article", "11pt", "a4paper", "onecolumn", "portrait", "oneside"):
        (39158276, 55380990, 23592960, 39046366, 3014656, 1179648, 786432,
         1638400, 655360),
    ("article", "11pt", "a4paper", "onecolumn", "portrait", "twoside"):
        (39158276, 55380990, 23592960, 39046366, 1441792, 1179648, 786432,
         1638400, 655360),
    ("article", "11pt", "a4paper", "twocolumn", "landscape", "oneside"):
        (55380990, 39158276, 45875200, 23003146, 0, 1114112, 786432, 1638400,
         655360),
    ("article", "11pt", "a4paper", "twocolumn", "landscape", "twoside"):
        (55380990, 39158276, 45875200, 23003146, -917504, 1114112, 786432,
         1638400, 655360),
    ("article", "11pt", "a4paper", "twocolumn", "portrait", "oneside"):
        (39158276, 55380990, 29622272, 39046366, 0, 1179648, 786432, 1638400,
         655360),
    ("article", "11pt", "a4paper", "twocolumn", "portrait", "twoside"):
        (39158276, 55380990, 29622272, 39046366, -917504, 1179648, 786432,
         1638400, 655360),
    ("article", "11pt", "a5paper", "onecolumn", "landscape", "oneside"):
        (39158276, 27597261, 23592960, 11416376, 3014656, 1114112, 786432,
         1638400, 655360),
    ("article", "11pt", "a5paper", "onecolumn", "landscape", "twoside"):
        (39158276, 27597261, 23592960, 11416376, 1441792, 1114112, 786432,
         1638400, 655360),
    ("article", "11pt", "a5paper", "onecolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 23003146, 0, 1114112, 786432, 1638400,
         655360),
    ("article", "11pt", "a5paper", "onecolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 23003146, -917504, 1114112, 786432,
         1638400, 655360),
    ("article", "11pt", "a5paper", "twocolumn", "landscape", "oneside"):
        (39158276, 27597261, 29622272, 11416376, 0, 1114112, 786432, 1638400,
         655360),
    ("article", "11pt", "a5paper", "twocolumn", "landscape", "twoside"):
        (39158276, 27597261, 29622272, 11416376, -917504, 1114112, 786432,
         1638400, 655360),
    ("article", "11pt", "a5paper", "twocolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 23003146, 0, 1114112, 786432, 1638400,
         655360),
    ("article", "11pt", "a5paper", "twocolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 23003146, -917504, 1114112, 786432,
         1638400, 655360),
    ("article", "11pt", "b5paper", "onecolumn", "landscape", "oneside"):
        (46616995, 32818364, 23592960, 16764116, 6750208, 1048576, 786432,
         1638400, 655360),
    ("article", "11pt", "b5paper", "onecolumn", "landscape", "twoside"):
        (46616995, 32818364, 23592960, 16764116, 4456448, 1048576, 786432,
         1638400, 655360),
    ("article", "11pt", "b5paper", "onecolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30133466, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "11pt", "b5paper", "onecolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30133466, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "11pt", "b5paper", "twocolumn", "landscape", "oneside"):
        (46616995, 32818364, 37093376, 16764116, 0, 1048576, 786432, 1638400,
         655360),
    ("article", "11pt", "b5paper", "twocolumn", "landscape", "twoside"):
        (46616995, 32818364, 37093376, 16764116, -917504, 1048576, 786432,
         1638400, 655360),
    ("article", "11pt", "b5paper", "twocolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30133466, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "11pt", "b5paper", "twocolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30133466, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "11pt", "executivepaper", "onecolumn", "landscape", "oneside"):
        (49731010, 34338078, 23592960, 17655406, 8323072, 1376256, 786432,
         1638400, 655360),
    ("article", "11pt", "executivepaper", "onecolumn", "landscape", "twoside"):
        (49731010, 34338078, 23592960, 17655406, 5701632, 1376256, 786432,
         1638400, 655360),
    ("article", "11pt", "executivepaper", "onecolumn", "portrait", "oneside"):
        (34338078, 49731010, 23592960, 33698626, 589824, 1048576, 786432,
         1638400, 655360),
    ("article", "11pt", "executivepaper", "onecolumn", "portrait", "twoside"):
        (34338078, 49731010, 23592960, 33698626, -393216, 1048576, 786432,
         1638400, 655360),
    ("article", "11pt", "executivepaper", "twocolumn", "landscape", "oneside"):
        (49731010, 34338078, 40239104, 17655406, 0, 1376256, 786432, 1638400,
         655360),
    ("article", "11pt", "executivepaper", "twocolumn", "landscape", "twoside"):
        (49731010, 34338078, 40239104, 17655406, -917504, 1376256, 786432,
         1638400, 655360),
    ("article", "11pt", "executivepaper", "twocolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33698626, 0, 1048576, 786432, 1638400,
         655360),
    ("article", "11pt", "executivepaper", "twocolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33698626, -917504, 1048576, 786432,
         1638400, 655360),
    ("article", "11pt", "legalpaper", "onecolumn", "landscape", "oneside"):
        (66308014, 40258437, 23592960, 23894436, 16580608, 1245184, 786432,
         1638400, 655360),
    ("article", "11pt", "legalpaper", "onecolumn", "landscape", "twoside"):
        (66308014, 40258437, 23592960, 23894436, 12320768, 1245184, 786432,
         1638400, 655360),
    ("article", "11pt", "legalpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 66308014, 23592960, 49741846, 3538944, 1310720, 786432,
         1638400, 655360),
    ("article", "11pt", "legalpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 66308014, 23592960, 49741846, 1900544, 1310720, 786432,
         1638400, 655360),
    ("article", "11pt", "legalpaper", "twocolumn", "landscape", "oneside"):
        (66308014, 40258437, 47185920, 23894436, 4784128, 1245184, 786432,
         1638400, 655360),
    ("article", "11pt", "legalpaper", "twocolumn", "landscape", "twoside"):
        (66308014, 40258437, 47185920, 23894436, 2883584, 1245184, 786432,
         1638400, 655360),
    ("article", "11pt", "legalpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 66308014, 30736384, 49741846, 0, 1310720, 786432, 1638400,
         655360),
    ("article", "11pt", "legalpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 66308014, 30736384, 49741846, -917504, 1310720, 786432,
         1638400, 655360),
    ("article", "11pt", "letterpaper", "onecolumn", "landscape", "oneside"):
        (52099153, 40258437, 23592960, 23894436, 9502720, 1245184, 786432,
         1638400, 655360),
    ("article", "11pt", "letterpaper", "onecolumn", "landscape", "twoside"):
        (52099153, 40258437, 23592960, 23894436, 6619136, 1245184, 786432,
         1638400, 655360),
    ("article", "11pt", "letterpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 52099153, 23592960, 35481206, 3538944, 1376256, 786432,
         1638400, 655360),
    ("article", "11pt", "letterpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 52099153, 23592960, 35481206, 1900544, 1376256, 786432,
         1638400, 655360),
    ("article", "11pt", "letterpaper", "twocolumn", "landscape", "oneside"):
        (52099153, 40258437, 42598400, 23894436, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "11pt", "letterpaper", "twocolumn", "landscape", "twoside"):
        (52099153, 40258437, 42598400, 23894436, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "11pt", "letterpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 52099153, 30736384, 35481206, 0, 1376256, 786432, 1638400,
         655360),
    ("article", "11pt", "letterpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 52099153, 30736384, 35481206, -917504, 1376256, 786432,
         1638400, 655360),
    ("article", "12pt", "a4paper", "onecolumn", "landscape", "oneside"):
        (55380990, 39158276, 25559040, 22642688, 10158080, 1310720, 786432,
         1638400, 655360),
    ("article", "12pt", "a4paper", "onecolumn", "landscape", "twoside"):
        (55380990, 39158276, 25559040, 22642688, 7143424, 1310720, 786432,
         1638400, 655360),
    ("article", "12pt", "a4paper", "onecolumn", "portrait", "oneside"):
        (39158276, 55380990, 25559040, 38797312, 2031616, 1310720, 786432,
         1638400, 655360),
    ("article", "12pt", "a4paper", "onecolumn", "portrait", "twoside"):
        (39158276, 55380990, 25559040, 38797312, 655360, 1310720, 786432,
         1638400, 655360),
    ("article", "12pt", "a4paper", "twocolumn", "landscape", "oneside"):
        (55380990, 39158276, 45875200, 22642688, 0, 1310720, 786432, 1638400,
         655360),
    ("article", "12pt", "a4paper", "twocolumn", "landscape", "twoside"):
        (55380990, 39158276, 45875200, 22642688, -917504, 1310720, 786432,
         1638400, 655360),
    ("article", "12pt", "a4paper", "twocolumn", "portrait", "oneside"):
        (39158276, 55380990, 29622272, 38797312, 0, 1310720, 786432, 1638400,
         655360),
    ("article", "12pt", "a4paper", "twocolumn", "portrait", "twoside"):
        (39158276, 55380990, 29622272, 38797312, -917504, 1310720, 786432,
         1638400, 655360),
    ("article", "12pt", "a5paper", "onecolumn", "landscape", "oneside"):
        (39158276, 27597261, 25559040, 11239424, 2031616, 1245184, 786432,
         1638400, 655360),
    ("article", "12pt", "a5paper", "onecolumn", "landscape", "twoside"):
        (39158276, 27597261, 25559040, 11239424, 655360, 1245184, 786432,
         1638400, 655360),
    ("article", "12pt", "a5paper", "onecolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22642688, 0, 1310720, 786432, 1638400,
         655360),
    ("article", "12pt", "a5paper", "onecolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22642688, -917504, 1310720, 786432,
         1638400, 655360),
    ("article", "12pt", "a5paper", "twocolumn", "landscape", "oneside"):
        (39158276, 27597261, 29622272, 11239424, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "12pt", "a5paper", "twocolumn", "landscape", "twoside"):
        (39158276, 27597261, 29622272, 11239424, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "12pt", "a5paper", "twocolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22642688, 0, 1310720, 786432, 1638400,
         655360),
    ("article", "12pt", "a5paper", "twocolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22642688, -917504, 1310720, 786432,
         1638400, 655360),
    ("article", "12pt", "b5paper", "onecolumn", "landscape", "oneside"):
        (46616995, 32818364, 25559040, 16941056, 5767168, 983040, 786432,
         1638400, 655360),
    ("article", "12pt", "b5paper", "onecolumn", "landscape", "twoside"):
        (46616995, 32818364, 25559040, 16941056, 3670016, 983040, 786432,
         1638400, 655360),
    ("article", "12pt", "b5paper", "onecolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30244864, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "12pt", "b5paper", "onecolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30244864, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "12pt", "b5paper", "twocolumn", "landscape", "oneside"):
        (46616995, 32818364, 37093376, 16941056, 0, 983040, 786432, 1638400,
         655360),
    ("article", "12pt", "b5paper", "twocolumn", "landscape", "twoside"):
        (46616995, 32818364, 37093376, 16941056, -917504, 983040, 786432,
         1638400, 655360),
    ("article", "12pt", "b5paper", "twocolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30244864, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "12pt", "b5paper", "twocolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30244864, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "12pt", "executivepaper", "onecolumn", "landscape", "oneside"):
        (49731010, 34338078, 25559040, 17891328, 7340032, 1245184, 786432,
         1638400, 655360),
    ("article", "12pt", "executivepaper", "onecolumn", "landscape", "twoside"):
        (49731010, 34338078, 25559040, 17891328, 4915200, 1245184, 786432,
         1638400, 655360),
    ("article", "12pt", "executivepaper", "onecolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33095680, 0, 1376256, 786432, 1638400,
         655360),
    ("article", "12pt", "executivepaper", "onecolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33095680, -917504, 1376256, 786432,
         1638400, 655360),
    ("article", "12pt", "executivepaper", "twocolumn", "landscape", "oneside"):
        (49731010, 34338078, 40239104, 17891328, 0, 1245184, 786432, 1638400,
         655360),
    ("article", "12pt", "executivepaper", "twocolumn", "landscape", "twoside"):
        (49731010, 34338078, 40239104, 17891328, -917504, 1245184, 786432,
         1638400, 655360),
    ("article", "12pt", "executivepaper", "twocolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33095680, 0, 1376256, 786432, 1638400,
         655360),
    ("article", "12pt", "executivepaper", "twocolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33095680, -917504, 1376256, 786432,
         1638400, 655360),
    ("article", "12pt", "legalpaper", "onecolumn", "landscape", "oneside"):
        (66308014, 40258437, 25559040, 23592960, 15597568, 1376256, 786432,
         1638400, 655360),
    ("article", "12pt", "legalpaper", "onecolumn", "landscape", "twoside"):
        (66308014, 40258437, 25559040, 23592960, 11534336, 1376256, 786432,
         1638400, 655360),
    ("article", "12pt", "legalpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 66308014, 25559040, 50200576, 2555904, 1114112, 786432,
         1638400, 655360),
    ("article", "12pt", "legalpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 66308014, 25559040, 50200576, 1114112, 1114112, 786432,
         1638400, 655360),
    ("article", "12pt", "legalpaper", "twocolumn", "landscape", "oneside"):
        (66308014, 40258437, 51118080, 23592960, 2818048, 1376256, 786432,
         1638400, 655360),
    ("article", "12pt", "legalpaper", "twocolumn", "landscape", "twoside"):
        (66308014, 40258437, 51118080, 23592960, 1310720, 1376256, 786432,
         1638400, 655360),
    ("article", "12pt", "legalpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 66308014, 30736384, 50200576, 0, 1114112, 786432, 1638400,
         655360),
    ("article", "12pt", "legalpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 66308014, 30736384, 50200576, -917504, 1114112, 786432,
         1638400, 655360),
    ("article", "12pt", "letterpaper", "onecolumn", "landscape", "oneside"):
        (52099153, 40258437, 25559040, 23592960, 8519680, 1376256, 786432,
         1638400, 655360),
    ("article", "12pt", "letterpaper", "onecolumn", "landscape", "twoside"):
        (52099153, 40258437, 25559040, 23592960, 5832704, 1376256, 786432,
         1638400, 655360),
    ("article", "12pt", "letterpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 52099153, 25559040, 35946496, 2555904, 1114112, 786432,
         1638400, 655360),
    ("article", "12pt", "letterpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 52099153, 25559040, 35946496, 1114112, 1114112, 786432,
         1638400, 655360),
    ("article", "12pt", "letterpaper", "twocolumn", "landscape", "oneside"):
        (52099153, 40258437, 42598400, 23592960, 0, 1376256, 786432, 1638400,
         655360),
    ("article", "12pt", "letterpaper", "twocolumn", "landscape", "twoside"):
        (52099153, 40258437, 42598400, 23592960, -917504, 1376256, 786432,
         1638400, 655360),
    ("article", "12pt", "letterpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 52099153, 30736384, 35946496, 0, 1114112, 786432, 1638400,
         655360),
    ("article", "12pt", "letterpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 52099153, 30736384, 35946496, -917504, 1114112, 786432,
         1638400, 655360),
    ("book", "10pt", "a4paper", "onecolumn", "landscape", "oneside"):
        (55380990, 39158276, 22609920, 22675456, 11599872, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "a4paper", "onecolumn", "landscape", "twoside"):
        (55380990, 39158276, 22609920, 22675456, 8323072, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "a4paper", "onecolumn", "portrait", "oneside"):
        (39158276, 55380990, 22609920, 39190528, 3473408, 1507328, 786432,
         1184071, 655360),
    ("book", "10pt", "a4paper", "onecolumn", "portrait", "twoside"):
        (39158276, 55380990, 22609920, 39190528, 1835008, 1507328, 786432,
         1184071, 655360),
    ("book", "10pt", "a4paper", "twocolumn", "landscape", "oneside"):
        (55380990, 39158276, 45219840, 22675456, 327680, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "a4paper", "twocolumn", "landscape", "twoside"):
        (55380990, 39158276, 45219840, 22675456, -655360, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "a4paper", "twocolumn", "portrait", "oneside"):
        (39158276, 55380990, 29622272, 39190528, 0, 1507328, 786432, 1184071,
         655360),
    ("book", "10pt", "a4paper", "twocolumn", "portrait", "twoside"):
        (39158276, 55380990, 29622272, 39190528, -917504, 1507328, 786432,
         1184071, 655360),
    ("book", "10pt", "a5paper", "onecolumn", "landscape", "oneside"):
        (39158276, 27597261, 22609920, 11665408, 3473408, 1376256, 786432,
         1184071, 655360),
    ("book", "10pt", "a5paper", "onecolumn", "landscape", "twoside"):
        (39158276, 27597261, 22609920, 11665408, 1835008, 1376256, 786432,
         1184071, 655360),
    ("book", "10pt", "a5paper", "onecolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22675456, 0, 1638400, 786432, 1184071,
         655360),
    ("book", "10pt", "a5paper", "onecolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22675456, -917504, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "a5paper", "twocolumn", "landscape", "oneside"):
        (39158276, 27597261, 29622272, 11665408, 0, 1376256, 786432, 1184071,
         655360),
    ("book", "10pt", "a5paper", "twocolumn", "landscape", "twoside"):
        (39158276, 27597261, 29622272, 11665408, -917504, 1376256, 786432,
         1184071, 655360),
    ("book", "10pt", "a5paper", "twocolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22675456, 0, 1638400, 786432, 1184071,
         655360),
    ("book", "10pt", "a5paper", "twocolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22675456, -917504, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "b5paper", "onecolumn", "landscape", "oneside"):
        (46616995, 32818364, 22609920, 16384000, 7208960, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "b5paper", "onecolumn", "landscape", "twoside"):
        (46616995, 32818364, 22609920, 16384000, 4849664, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "b5paper", "onecolumn", "portrait", "oneside"):
        (32818364, 46616995, 22609920, 30539776, 327680, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "b5paper", "onecolumn", "portrait", "twoside"):
        (32818364, 46616995, 22609920, 30539776, -589824, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "b5paper", "twocolumn", "landscape", "oneside"):
        (46616995, 32818364, 37093376, 16384000, 0, 1638400, 786432, 1184071,
         655360),
    ("book", "10pt", "b5paper", "twocolumn", "landscape", "twoside"):
        (46616995, 32818364, 37093376, 16384000, -917504, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "b5paper", "twocolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30539776, 0, 1441792, 786432, 1184071,
         655360),
    ("book", "10pt", "b5paper", "twocolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30539776, -917504, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "executivepaper", "onecolumn", "landscape", "oneside"):
        (49731010, 34338078, 22609920, 17956864, 8781824, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "executivepaper", "onecolumn", "landscape", "twoside"):
        (49731010, 34338078, 22609920, 17956864, 6094848, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "executivepaper", "onecolumn", "portrait", "oneside"):
        (34338078, 49731010, 22609920, 33685504, 1114112, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "executivepaper", "onecolumn", "portrait", "twoside"):
        (34338078, 49731010, 22609920, 33685504, 0, 1441792, 786432, 1184071,
         655360),
    ("book", "10pt", "executivepaper", "twocolumn", "landscape", "oneside"):
        (49731010, 34338078, 40239104, 17956864, 0, 1638400, 786432, 1184071,
         655360),
    ("book", "10pt", "executivepaper", "twocolumn", "landscape", "twoside"):
        (49731010, 34338078, 40239104, 17956864, -917504, 1638400, 786432,
         1184071, 655360),
    ("book", "10pt", "executivepaper", "twocolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33685504, 0, 1441792, 786432, 1184071,
         655360),
    ("book", "10pt", "executivepaper", "twocolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33685504, -917504, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "legalpaper", "onecolumn", "landscape", "oneside"):
        (66308014, 40258437, 22609920, 24248320, 17104896, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "legalpaper", "onecolumn", "landscape", "twoside"):
        (66308014, 40258437, 22609920, 24248320, 12713984, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "legalpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 66308014, 22609920, 50200576, 4063232, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "legalpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 66308014, 22609920, 50200576, 2293760, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "legalpaper", "twocolumn", "landscape", "oneside"):
        (66308014, 40258437, 45219840, 24248320, 5767168, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "legalpaper", "twocolumn", "landscape", "twoside"):
        (66308014, 40258437, 45219840, 24248320, 3670016, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "legalpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 66308014, 30736384, 50200576, 0, 1441792, 786432, 1184071,
         655360),
    ("book", "10pt", "legalpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 66308014, 30736384, 50200576, -917504, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "letterpaper", "onecolumn", "landscape", "oneside"):
        (52099153, 40258437, 22609920, 24248320, 9961472, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "letterpaper", "onecolumn", "landscape", "twoside"):
        (52099153, 40258437, 22609920, 24248320, 7012352, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "letterpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 52099153, 22609920, 36044800, 4063232, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "letterpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 52099153, 22609920, 36044800, 2293760, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "letterpaper", "twocolumn", "landscape", "oneside"):
        (52099153, 40258437, 42598400, 24248320, 0, 1441792, 786432, 1184071,
         655360),
    ("book", "10pt", "letterpaper", "twocolumn", "landscape", "twoside"):
        (52099153, 40258437, 42598400, 24248320, -917504, 1441792, 786432,
         1184071, 655360),
    ("book", "10pt", "letterpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 52099153, 30736384, 36044800, 0, 1441792, 786432, 1184071,
         655360),
    ("book", "10pt", "letterpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 52099153, 30736384, 36044800, -917504, 1441792, 786432,
         1184071, 655360),
    ("book", "11pt", "a4paper", "onecolumn", "landscape", "oneside"):
        (55380990, 39158276, 23592960, 23003146, 11141120, 1376256, 786432,
         1302449, 655360),
    ("book", "11pt", "a4paper", "onecolumn", "landscape", "twoside"):
        (55380990, 39158276, 23592960, 23003146, 7929856, 1376256, 786432,
         1302449, 655360),
    ("book", "11pt", "a4paper", "onecolumn", "portrait", "oneside"):
        (39158276, 55380990, 23592960, 39046366, 3014656, 1441792, 786432,
         1302449, 655360),
    ("book", "11pt", "a4paper", "onecolumn", "portrait", "twoside"):
        (39158276, 55380990, 23592960, 39046366, 1441792, 1441792, 786432,
         1302449, 655360),
    ("book", "11pt", "a4paper", "twocolumn", "landscape", "oneside"):
        (55380990, 39158276, 45875200, 23003146, 0, 1376256, 786432, 1302449,
         655360),
    ("book", "11pt", "a4paper", "twocolumn", "landscape", "twoside"):
        (55380990, 39158276, 45875200, 23003146, -917504, 1376256, 786432,
         1302449, 655360),
    ("book", "11pt", "a4paper", "twocolumn", "portrait", "oneside"):
        (39158276, 55380990, 29622272, 39046366, 0, 1441792, 786432, 1302449,
         655360),
    ("book", "11pt", "a4paper", "twocolumn", "portrait", "twoside"):
        (39158276, 55380990, 29622272, 39046366, -917504, 1441792, 786432,
         1302449, 655360),
    ("book", "11pt", "a5paper", "onecolumn", "landscape", "oneside"):
        (39158276, 27597261, 23592960, 11416376, 3014656, 1376256, 786432,
         1302449, 655360),
    ("book", "11pt", "a5paper", "onecolumn", "landscape", "twoside"):
        (39158276, 27597261, 23592960, 11416376, 1441792, 1376256, 786432,
         1302449, 655360),
    ("book", "11pt", "a5paper", "onecolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 23003146, 0, 1376256, 786432, 1302449,
         655360),
    ("book", "11pt", "a5paper", "onecolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 23003146, -917504, 1376256, 786432,
         1302449, 655360),
    ("book", "11pt", "a5paper", "twocolumn", "landscape", "oneside"):
        (39158276, 27597261, 29622272, 11416376, 0, 1376256, 786432, 1302449,
         655360),
    ("book", "11pt", "a5paper", "twocolumn", "landscape", "twoside"):
        (39158276, 27597261, 29622272, 11416376, -917504, 1376256, 786432,
         1302449, 655360),
    ("book", "11pt", "a5paper", "twocolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 23003146, 0, 1376256, 786432, 1302449,
         655360),
    ("book", "11pt", "a5paper", "twocolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 23003146, -917504, 1376256, 786432,
         1302449, 655360),
    ("book", "11pt", "b5paper", "onecolumn", "landscape", "oneside"):
        (46616995, 32818364, 23592960, 16764116, 6750208, 1310720, 786432,
         1302449, 655360),
    ("book", "11pt", "b5paper", "onecolumn", "landscape", "twoside"):
        (46616995, 32818364, 23592960, 16764116, 4456448, 1310720, 786432,
         1302449, 655360),
    ("book", "11pt", "b5paper", "onecolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30133466, 0, 1507328, 786432, 1302449,
         655360),
    ("book", "11pt", "b5paper", "onecolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30133466, -917504, 1507328, 786432,
         1302449, 655360),
    ("book", "11pt", "b5paper", "twocolumn", "landscape", "oneside"):
        (46616995, 32818364, 37093376, 16764116, 0, 1310720, 786432, 1302449,
         655360),
    ("book", "11pt", "b5paper", "twocolumn", "landscape", "twoside"):
        (46616995, 32818364, 37093376, 16764116, -917504, 1310720, 786432,
         1302449, 655360),
    ("book", "11pt", "b5paper", "twocolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30133466, 0, 1507328, 786432, 1302449,
         655360),
    ("book", "11pt", "b5paper", "twocolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30133466, -917504, 1507328, 786432,
         1302449, 655360),
    ("book", "11pt", "executivepaper", "onecolumn", "landscape", "oneside"):
        (49731010, 34338078, 23592960, 17655406, 8323072, 1638400, 786432,
         1302449, 655360),
    ("book", "11pt", "executivepaper", "onecolumn", "landscape", "twoside"):
        (49731010, 34338078, 23592960, 17655406, 5701632, 1638400, 786432,
         1302449, 655360),
    ("book", "11pt", "executivepaper", "onecolumn", "portrait", "oneside"):
        (34338078, 49731010, 23592960, 33698626, 589824, 1310720, 786432,
         1302449, 655360),
    ("book", "11pt", "executivepaper", "onecolumn", "portrait", "twoside"):
        (34338078, 49731010, 23592960, 33698626, -393216, 1310720, 786432,
         1302449, 655360),
    ("book", "11pt", "executivepaper", "twocolumn", "landscape", "oneside"):
        (49731010, 34338078, 40239104, 17655406, 0, 1638400, 786432, 1302449,
         655360),
    ("book", "11pt", "executivepaper", "twocolumn", "landscape", "twoside"):
        (49731010, 34338078, 40239104, 17655406, -917504, 1638400, 786432,
         1302449, 655360),
    ("book", "11pt", "executivepaper", "twocolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33698626, 0, 1310720, 786432, 1302449,
         655360),
    ("book", "11pt", "executivepaper", "twocolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33698626, -917504, 1310720, 786432,
         1302449, 655360),
    ("book", "11pt", "legalpaper", "onecolumn", "landscape", "oneside"):
        (66308014, 40258437, 23592960, 23894436, 16580608, 1441792, 786432,
         1302449, 655360),
    ("book", "11pt", "legalpaper", "onecolumn", "landscape", "twoside"):
        (66308014, 40258437, 23592960, 23894436, 12320768, 1441792, 786432,
         1302449, 655360),
    ("book", "11pt", "legalpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 66308014, 23592960, 49741846, 3538944, 1572864, 786432,
         1302449, 655360),
    ("book", "11pt", "legalpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 66308014, 23592960, 49741846, 1900544, 1572864, 786432,
         1302449, 655360),
    ("book", "11pt", "legalpaper", "twocolumn", "landscape", "oneside"):
        (66308014, 40258437, 47185920, 23894436, 4784128, 1441792, 786432,
         1302449, 655360),
    ("book", "11pt", "legalpaper", "twocolumn", "landscape", "twoside"):
        (66308014, 40258437, 47185920, 23894436, 2883584, 1441792, 786432,
         1302449, 655360),
    ("book", "11pt", "legalpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 66308014, 30736384, 49741846, 0, 1572864, 786432, 1302449,
         655360),
    ("book", "11pt", "legalpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 66308014, 30736384, 49741846, -917504, 1572864, 786432,
         1302449, 655360),
    ("book", "11pt", "letterpaper", "onecolumn", "landscape", "oneside"):
        (52099153, 40258437, 23592960, 23894436, 9502720, 1441792, 786432,
         1302449, 655360),
    ("book", "11pt", "letterpaper", "onecolumn", "landscape", "twoside"):
        (52099153, 40258437, 23592960, 23894436, 6619136, 1441792, 786432,
         1302449, 655360),
    ("book", "11pt", "letterpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 52099153, 23592960, 35481206, 3538944, 1572864, 786432,
         1302449, 655360),
    ("book", "11pt", "letterpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 52099153, 23592960, 35481206, 1900544, 1572864, 786432,
         1302449, 655360),
    ("book", "11pt", "letterpaper", "twocolumn", "landscape", "oneside"):
        (52099153, 40258437, 42598400, 23894436, 0, 1441792, 786432, 1302449,
         655360),
    ("book", "11pt", "letterpaper", "twocolumn", "landscape", "twoside"):
        (52099153, 40258437, 42598400, 23894436, -917504, 1441792, 786432,
         1302449, 655360),
    ("book", "11pt", "letterpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 52099153, 30736384, 35481206, 0, 1572864, 786432, 1302449,
         655360),
    ("book", "11pt", "letterpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 52099153, 30736384, 35481206, -917504, 1572864, 786432,
         1302449, 655360),
    ("book", "12pt", "a4paper", "onecolumn", "landscape", "oneside"):
        (55380990, 39158276, 25559040, 22642688, 10158080, 1441792, 786432,
         1302449, 655360),
    ("book", "12pt", "a4paper", "onecolumn", "landscape", "twoside"):
        (55380990, 39158276, 25559040, 22642688, 7143424, 1441792, 786432,
         1302449, 655360),
    ("book", "12pt", "a4paper", "onecolumn", "portrait", "oneside"):
        (39158276, 55380990, 25559040, 38797312, 2031616, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "a4paper", "onecolumn", "portrait", "twoside"):
        (39158276, 55380990, 25559040, 38797312, 655360, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "a4paper", "twocolumn", "landscape", "oneside"):
        (55380990, 39158276, 45875200, 22642688, 0, 1441792, 786432, 1302449,
         655360),
    ("book", "12pt", "a4paper", "twocolumn", "landscape", "twoside"):
        (55380990, 39158276, 45875200, 22642688, -917504, 1441792, 786432,
         1302449, 655360),
    ("book", "12pt", "a4paper", "twocolumn", "portrait", "oneside"):
        (39158276, 55380990, 29622272, 38797312, 0, 1507328, 786432, 1302449,
         655360),
    ("book", "12pt", "a4paper", "twocolumn", "portrait", "twoside"):
        (39158276, 55380990, 29622272, 38797312, -917504, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "a5paper", "onecolumn", "landscape", "oneside"):
        (39158276, 27597261, 25559040, 11239424, 2031616, 1376256, 786432,
         1302449, 655360),
    ("book", "12pt", "a5paper", "onecolumn", "landscape", "twoside"):
        (39158276, 27597261, 25559040, 11239424, 655360, 1376256, 786432,
         1302449, 655360),
    ("book", "12pt", "a5paper", "onecolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22642688, 0, 1441792, 786432, 1302449,
         655360),
    ("book", "12pt", "a5paper", "onecolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22642688, -917504, 1441792, 786432,
         1302449, 655360),
    ("book", "12pt", "a5paper", "twocolumn", "landscape", "oneside"):
        (39158276, 27597261, 29622272, 11239424, 0, 1376256, 786432, 1302449,
         655360),
    ("book", "12pt", "a5paper", "twocolumn", "landscape", "twoside"):
        (39158276, 27597261, 29622272, 11239424, -917504, 1376256, 786432,
         1302449, 655360),
    ("book", "12pt", "a5paper", "twocolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22642688, 0, 1441792, 786432, 1302449,
         655360),
    ("book", "12pt", "a5paper", "twocolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22642688, -917504, 1441792, 786432,
         1302449, 655360),
    ("book", "12pt", "b5paper", "onecolumn", "landscape", "oneside"):
        (46616995, 32818364, 25559040, 16941056, 5767168, 1114112, 786432,
         1302449, 655360),
    ("book", "12pt", "b5paper", "onecolumn", "landscape", "twoside"):
        (46616995, 32818364, 25559040, 16941056, 3670016, 1114112, 786432,
         1302449, 655360),
    ("book", "12pt", "b5paper", "onecolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30244864, 0, 1376256, 786432, 1302449,
         655360),
    ("book", "12pt", "b5paper", "onecolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30244864, -917504, 1376256, 786432,
         1302449, 655360),
    ("book", "12pt", "b5paper", "twocolumn", "landscape", "oneside"):
        (46616995, 32818364, 37093376, 16941056, 0, 1114112, 786432, 1302449,
         655360),
    ("book", "12pt", "b5paper", "twocolumn", "landscape", "twoside"):
        (46616995, 32818364, 37093376, 16941056, -917504, 1114112, 786432,
         1302449, 655360),
    ("book", "12pt", "b5paper", "twocolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30244864, 0, 1376256, 786432, 1302449,
         655360),
    ("book", "12pt", "b5paper", "twocolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30244864, -917504, 1376256, 786432,
         1302449, 655360),
    ("book", "12pt", "executivepaper", "onecolumn", "landscape", "oneside"):
        (49731010, 34338078, 25559040, 17891328, 7340032, 1441792, 786432,
         1302449, 655360),
    ("book", "12pt", "executivepaper", "onecolumn", "landscape", "twoside"):
        (49731010, 34338078, 25559040, 17891328, 4915200, 1441792, 786432,
         1302449, 655360),
    ("book", "12pt", "executivepaper", "onecolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33095680, 0, 1507328, 786432, 1302449,
         655360),
    ("book", "12pt", "executivepaper", "onecolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33095680, -917504, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "executivepaper", "twocolumn", "landscape", "oneside"):
        (49731010, 34338078, 40239104, 17891328, 0, 1441792, 786432, 1302449,
         655360),
    ("book", "12pt", "executivepaper", "twocolumn", "landscape", "twoside"):
        (49731010, 34338078, 40239104, 17891328, -917504, 1441792, 786432,
         1302449, 655360),
    ("book", "12pt", "executivepaper", "twocolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33095680, 0, 1507328, 786432, 1302449,
         655360),
    ("book", "12pt", "executivepaper", "twocolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33095680, -917504, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "legalpaper", "onecolumn", "landscape", "oneside"):
        (66308014, 40258437, 25559040, 23592960, 15597568, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "legalpaper", "onecolumn", "landscape", "twoside"):
        (66308014, 40258437, 25559040, 23592960, 11534336, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "legalpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 66308014, 25559040, 50200576, 2555904, 1245184, 786432,
         1302449, 655360),
    ("book", "12pt", "legalpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 66308014, 25559040, 50200576, 1114112, 1245184, 786432,
         1302449, 655360),
    ("book", "12pt", "legalpaper", "twocolumn", "landscape", "oneside"):
        (66308014, 40258437, 51118080, 23592960, 2818048, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "legalpaper", "twocolumn", "landscape", "twoside"):
        (66308014, 40258437, 51118080, 23592960, 1310720, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "legalpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 66308014, 30736384, 50200576, 0, 1245184, 786432, 1302449,
         655360),
    ("book", "12pt", "legalpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 66308014, 30736384, 50200576, -917504, 1245184, 786432,
         1302449, 655360),
    ("book", "12pt", "letterpaper", "onecolumn", "landscape", "oneside"):
        (52099153, 40258437, 25559040, 23592960, 8519680, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "letterpaper", "onecolumn", "landscape", "twoside"):
        (52099153, 40258437, 25559040, 23592960, 5832704, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "letterpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 52099153, 25559040, 35946496, 2555904, 1310720, 786432,
         1302449, 655360),
    ("book", "12pt", "letterpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 52099153, 25559040, 35946496, 1114112, 1310720, 786432,
         1302449, 655360),
    ("book", "12pt", "letterpaper", "twocolumn", "landscape", "oneside"):
        (52099153, 40258437, 42598400, 23592960, 0, 1507328, 786432, 1302449,
         655360),
    ("book", "12pt", "letterpaper", "twocolumn", "landscape", "twoside"):
        (52099153, 40258437, 42598400, 23592960, -917504, 1507328, 786432,
         1302449, 655360),
    ("book", "12pt", "letterpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 52099153, 30736384, 35946496, 0, 1310720, 786432, 1302449,
         655360),
    ("book", "12pt", "letterpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 52099153, 30736384, 35946496, -917504, 1310720, 786432,
         1302449, 655360),
    ("report", "10pt", "a4paper", "onecolumn", "landscape", "oneside"):
        (55380990, 39158276, 22609920, 22675456, 11599872, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "a4paper", "onecolumn", "landscape", "twoside"):
        (55380990, 39158276, 22609920, 22675456, 8323072, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "a4paper", "onecolumn", "portrait", "oneside"):
        (39158276, 55380990, 22609920, 39190528, 3473408, 1114112, 786432,
         1638400, 655360),
    ("report", "10pt", "a4paper", "onecolumn", "portrait", "twoside"):
        (39158276, 55380990, 22609920, 39190528, 1835008, 1114112, 786432,
         1638400, 655360),
    ("report", "10pt", "a4paper", "twocolumn", "landscape", "oneside"):
        (55380990, 39158276, 45219840, 22675456, 327680, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "a4paper", "twocolumn", "landscape", "twoside"):
        (55380990, 39158276, 45219840, 22675456, -655360, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "a4paper", "twocolumn", "portrait", "oneside"):
        (39158276, 55380990, 29622272, 39190528, 0, 1114112, 786432, 1638400,
         655360),
    ("report", "10pt", "a4paper", "twocolumn", "portrait", "twoside"):
        (39158276, 55380990, 29622272, 39190528, -917504, 1114112, 786432,
         1638400, 655360),
    ("report", "10pt", "a5paper", "onecolumn", "landscape", "oneside"):
        (39158276, 27597261, 22609920, 11665408, 3473408, 983040, 786432,
         1638400, 655360),
    ("report", "10pt", "a5paper", "onecolumn", "landscape", "twoside"):
        (39158276, 27597261, 22609920, 11665408, 1835008, 983040, 786432,
         1638400, 655360),
    ("report", "10pt", "a5paper", "onecolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22675456, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "10pt", "a5paper", "onecolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22675456, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "a5paper", "twocolumn", "landscape", "oneside"):
        (39158276, 27597261, 29622272, 11665408, 0, 983040, 786432, 1638400,
         655360),
    ("report", "10pt", "a5paper", "twocolumn", "landscape", "twoside"):
        (39158276, 27597261, 29622272, 11665408, -917504, 983040, 786432,
         1638400, 655360),
    ("report", "10pt", "a5paper", "twocolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22675456, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "10pt", "a5paper", "twocolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22675456, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "b5paper", "onecolumn", "landscape", "oneside"):
        (46616995, 32818364, 22609920, 16384000, 7208960, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "b5paper", "onecolumn", "landscape", "twoside"):
        (46616995, 32818364, 22609920, 16384000, 4849664, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "b5paper", "onecolumn", "portrait", "oneside"):
        (32818364, 46616995, 22609920, 30539776, 327680, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "b5paper", "onecolumn", "portrait", "twoside"):
        (32818364, 46616995, 22609920, 30539776, -589824, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "b5paper", "twocolumn", "landscape", "oneside"):
        (46616995, 32818364, 37093376, 16384000, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "10pt", "b5paper", "twocolumn", "landscape", "twoside"):
        (46616995, 32818364, 37093376, 16384000, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "b5paper", "twocolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30539776, 0, 1048576, 786432, 1638400,
         655360),
    ("report", "10pt", "b5paper", "twocolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30539776, -917504, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "executivepaper", "onecolumn", "landscape", "oneside"):
        (49731010, 34338078, 22609920, 17956864, 8781824, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "executivepaper", "onecolumn", "landscape", "twoside"):
        (49731010, 34338078, 22609920, 17956864, 6094848, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "executivepaper", "onecolumn", "portrait", "oneside"):
        (34338078, 49731010, 22609920, 33685504, 1114112, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "executivepaper", "onecolumn", "portrait", "twoside"):
        (34338078, 49731010, 22609920, 33685504, 0, 1048576, 786432, 1638400,
         655360),
    ("report", "10pt", "executivepaper", "twocolumn", "landscape", "oneside"):
        (49731010, 34338078, 40239104, 17956864, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "10pt", "executivepaper", "twocolumn", "landscape", "twoside"):
        (49731010, 34338078, 40239104, 17956864, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "10pt", "executivepaper", "twocolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33685504, 0, 1048576, 786432, 1638400,
         655360),
    ("report", "10pt", "executivepaper", "twocolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33685504, -917504, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "legalpaper", "onecolumn", "landscape", "oneside"):
        (66308014, 40258437, 22609920, 24248320, 17104896, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "legalpaper", "onecolumn", "landscape", "twoside"):
        (66308014, 40258437, 22609920, 24248320, 12713984, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "legalpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 66308014, 22609920, 50200576, 4063232, 1114112, 786432,
         1638400, 655360),
    ("report", "10pt", "legalpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 66308014, 22609920, 50200576, 2293760, 1114112, 786432,
         1638400, 655360),
    ("report", "10pt", "legalpaper", "twocolumn", "landscape", "oneside"):
        (66308014, 40258437, 45219840, 24248320, 5767168, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "legalpaper", "twocolumn", "landscape", "twoside"):
        (66308014, 40258437, 45219840, 24248320, 3670016, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "legalpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 66308014, 30736384, 50200576, 0, 1114112, 786432, 1638400,
         655360),
    ("report", "10pt", "legalpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 66308014, 30736384, 50200576, -917504, 1114112, 786432,
         1638400, 655360),
    ("report", "10pt", "letterpaper", "onecolumn", "landscape", "oneside"):
        (52099153, 40258437, 22609920, 24248320, 9961472, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "letterpaper", "onecolumn", "landscape", "twoside"):
        (52099153, 40258437, 22609920, 24248320, 7012352, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "letterpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 52099153, 22609920, 36044800, 4063232, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "letterpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 52099153, 22609920, 36044800, 2293760, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "letterpaper", "twocolumn", "landscape", "oneside"):
        (52099153, 40258437, 42598400, 24248320, 0, 1048576, 786432, 1638400,
         655360),
    ("report", "10pt", "letterpaper", "twocolumn", "landscape", "twoside"):
        (52099153, 40258437, 42598400, 24248320, -917504, 1048576, 786432,
         1638400, 655360),
    ("report", "10pt", "letterpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 52099153, 30736384, 36044800, 0, 1048576, 786432, 1638400,
         655360),
    ("report", "10pt", "letterpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 52099153, 30736384, 36044800, -917504, 1048576, 786432,
         1638400, 655360),
    ("report", "11pt", "a4paper", "onecolumn", "landscape", "oneside"):
        (55380990, 39158276, 23592960, 23003146, 11141120, 1114112, 786432,
         1638400, 655360),
    ("report", "11pt", "a4paper", "onecolumn", "landscape", "twoside"):
        (55380990, 39158276, 23592960, 23003146, 7929856, 1114112, 786432,
         1638400, 655360),
    ("report", "11pt", "a4paper", "onecolumn", "portrait", "oneside"):
        (39158276, 55380990, 23592960, 39046366, 3014656, 1179648, 786432,
         1638400, 655360),
    ("report", "11pt", "a4paper", "onecolumn", "portrait", "twoside"):
        (39158276, 55380990, 23592960, 39046366, 1441792, 1179648, 786432,
         1638400, 655360),
    ("report", "11pt", "a4paper", "twocolumn", "landscape", "oneside"):
        (55380990, 39158276, 45875200, 23003146, 0, 1114112, 786432, 1638400,
         655360),
    ("report", "11pt", "a4paper", "twocolumn", "landscape", "twoside"):
        (55380990, 39158276, 45875200, 23003146, -917504, 1114112, 786432,
         1638400, 655360),
    ("report", "11pt", "a4paper", "twocolumn", "portrait", "oneside"):
        (39158276, 55380990, 29622272, 39046366, 0, 1179648, 786432, 1638400,
         655360),
    ("report", "11pt", "a4paper", "twocolumn", "portrait", "twoside"):
        (39158276, 55380990, 29622272, 39046366, -917504, 1179648, 786432,
         1638400, 655360),
    ("report", "11pt", "a5paper", "onecolumn", "landscape", "oneside"):
        (39158276, 27597261, 23592960, 11416376, 3014656, 1114112, 786432,
         1638400, 655360),
    ("report", "11pt", "a5paper", "onecolumn", "landscape", "twoside"):
        (39158276, 27597261, 23592960, 11416376, 1441792, 1114112, 786432,
         1638400, 655360),
    ("report", "11pt", "a5paper", "onecolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 23003146, 0, 1114112, 786432, 1638400,
         655360),
    ("report", "11pt", "a5paper", "onecolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 23003146, -917504, 1114112, 786432,
         1638400, 655360),
    ("report", "11pt", "a5paper", "twocolumn", "landscape", "oneside"):
        (39158276, 27597261, 29622272, 11416376, 0, 1114112, 786432, 1638400,
         655360),
    ("report", "11pt", "a5paper", "twocolumn", "landscape", "twoside"):
        (39158276, 27597261, 29622272, 11416376, -917504, 1114112, 786432,
         1638400, 655360),
    ("report", "11pt", "a5paper", "twocolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 23003146, 0, 1114112, 786432, 1638400,
         655360),
    ("report", "11pt", "a5paper", "twocolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 23003146, -917504, 1114112, 786432,
         1638400, 655360),
    ("report", "11pt", "b5paper", "onecolumn", "landscape", "oneside"):
        (46616995, 32818364, 23592960, 16764116, 6750208, 1048576, 786432,
         1638400, 655360),
    ("report", "11pt", "b5paper", "onecolumn", "landscape", "twoside"):
        (46616995, 32818364, 23592960, 16764116, 4456448, 1048576, 786432,
         1638400, 655360),
    ("report", "11pt", "b5paper", "onecolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30133466, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "11pt", "b5paper", "onecolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30133466, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "11pt", "b5paper", "twocolumn", "landscape", "oneside"):
        (46616995, 32818364, 37093376, 16764116, 0, 1048576, 786432, 1638400,
         655360),
    ("report", "11pt", "b5paper", "twocolumn", "landscape", "twoside"):
        (46616995, 32818364, 37093376, 16764116, -917504, 1048576, 786432,
         1638400, 655360),
    ("report", "11pt", "b5paper", "twocolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30133466, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "11pt", "b5paper", "twocolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30133466, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "11pt", "executivepaper", "onecolumn", "landscape", "oneside"):
        (49731010, 34338078, 23592960, 17655406, 8323072, 1376256, 786432,
         1638400, 655360),
    ("report", "11pt", "executivepaper", "onecolumn", "landscape", "twoside"):
        (49731010, 34338078, 23592960, 17655406, 5701632, 1376256, 786432,
         1638400, 655360),
    ("report", "11pt", "executivepaper", "onecolumn", "portrait", "oneside"):
        (34338078, 49731010, 23592960, 33698626, 589824, 1048576, 786432,
         1638400, 655360),
    ("report", "11pt", "executivepaper", "onecolumn", "portrait", "twoside"):
        (34338078, 49731010, 23592960, 33698626, -393216, 1048576, 786432,
         1638400, 655360),
    ("report", "11pt", "executivepaper", "twocolumn", "landscape", "oneside"):
        (49731010, 34338078, 40239104, 17655406, 0, 1376256, 786432, 1638400,
         655360),
    ("report", "11pt", "executivepaper", "twocolumn", "landscape", "twoside"):
        (49731010, 34338078, 40239104, 17655406, -917504, 1376256, 786432,
         1638400, 655360),
    ("report", "11pt", "executivepaper", "twocolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33698626, 0, 1048576, 786432, 1638400,
         655360),
    ("report", "11pt", "executivepaper", "twocolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33698626, -917504, 1048576, 786432,
         1638400, 655360),
    ("report", "11pt", "legalpaper", "onecolumn", "landscape", "oneside"):
        (66308014, 40258437, 23592960, 23894436, 16580608, 1245184, 786432,
         1638400, 655360),
    ("report", "11pt", "legalpaper", "onecolumn", "landscape", "twoside"):
        (66308014, 40258437, 23592960, 23894436, 12320768, 1245184, 786432,
         1638400, 655360),
    ("report", "11pt", "legalpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 66308014, 23592960, 49741846, 3538944, 1310720, 786432,
         1638400, 655360),
    ("report", "11pt", "legalpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 66308014, 23592960, 49741846, 1900544, 1310720, 786432,
         1638400, 655360),
    ("report", "11pt", "legalpaper", "twocolumn", "landscape", "oneside"):
        (66308014, 40258437, 47185920, 23894436, 4784128, 1245184, 786432,
         1638400, 655360),
    ("report", "11pt", "legalpaper", "twocolumn", "landscape", "twoside"):
        (66308014, 40258437, 47185920, 23894436, 2883584, 1245184, 786432,
         1638400, 655360),
    ("report", "11pt", "legalpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 66308014, 30736384, 49741846, 0, 1310720, 786432, 1638400,
         655360),
    ("report", "11pt", "legalpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 66308014, 30736384, 49741846, -917504, 1310720, 786432,
         1638400, 655360),
    ("report", "11pt", "letterpaper", "onecolumn", "landscape", "oneside"):
        (52099153, 40258437, 23592960, 23894436, 9502720, 1245184, 786432,
         1638400, 655360),
    ("report", "11pt", "letterpaper", "onecolumn", "landscape", "twoside"):
        (52099153, 40258437, 23592960, 23894436, 6619136, 1245184, 786432,
         1638400, 655360),
    ("report", "11pt", "letterpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 52099153, 23592960, 35481206, 3538944, 1376256, 786432,
         1638400, 655360),
    ("report", "11pt", "letterpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 52099153, 23592960, 35481206, 1900544, 1376256, 786432,
         1638400, 655360),
    ("report", "11pt", "letterpaper", "twocolumn", "landscape", "oneside"):
        (52099153, 40258437, 42598400, 23894436, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "11pt", "letterpaper", "twocolumn", "landscape", "twoside"):
        (52099153, 40258437, 42598400, 23894436, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "11pt", "letterpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 52099153, 30736384, 35481206, 0, 1376256, 786432, 1638400,
         655360),
    ("report", "11pt", "letterpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 52099153, 30736384, 35481206, -917504, 1376256, 786432,
         1638400, 655360),
    ("report", "12pt", "a4paper", "onecolumn", "landscape", "oneside"):
        (55380990, 39158276, 25559040, 22642688, 10158080, 1310720, 786432,
         1638400, 655360),
    ("report", "12pt", "a4paper", "onecolumn", "landscape", "twoside"):
        (55380990, 39158276, 25559040, 22642688, 7143424, 1310720, 786432,
         1638400, 655360),
    ("report", "12pt", "a4paper", "onecolumn", "portrait", "oneside"):
        (39158276, 55380990, 25559040, 38797312, 2031616, 1310720, 786432,
         1638400, 655360),
    ("report", "12pt", "a4paper", "onecolumn", "portrait", "twoside"):
        (39158276, 55380990, 25559040, 38797312, 655360, 1310720, 786432,
         1638400, 655360),
    ("report", "12pt", "a4paper", "twocolumn", "landscape", "oneside"):
        (55380990, 39158276, 45875200, 22642688, 0, 1310720, 786432, 1638400,
         655360),
    ("report", "12pt", "a4paper", "twocolumn", "landscape", "twoside"):
        (55380990, 39158276, 45875200, 22642688, -917504, 1310720, 786432,
         1638400, 655360),
    ("report", "12pt", "a4paper", "twocolumn", "portrait", "oneside"):
        (39158276, 55380990, 29622272, 38797312, 0, 1310720, 786432, 1638400,
         655360),
    ("report", "12pt", "a4paper", "twocolumn", "portrait", "twoside"):
        (39158276, 55380990, 29622272, 38797312, -917504, 1310720, 786432,
         1638400, 655360),
    ("report", "12pt", "a5paper", "onecolumn", "landscape", "oneside"):
        (39158276, 27597261, 25559040, 11239424, 2031616, 1245184, 786432,
         1638400, 655360),
    ("report", "12pt", "a5paper", "onecolumn", "landscape", "twoside"):
        (39158276, 27597261, 25559040, 11239424, 655360, 1245184, 786432,
         1638400, 655360),
    ("report", "12pt", "a5paper", "onecolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22642688, 0, 1310720, 786432, 1638400,
         655360),
    ("report", "12pt", "a5paper", "onecolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22642688, -917504, 1310720, 786432,
         1638400, 655360),
    ("report", "12pt", "a5paper", "twocolumn", "landscape", "oneside"):
        (39158276, 27597261, 29622272, 11239424, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "12pt", "a5paper", "twocolumn", "landscape", "twoside"):
        (39158276, 27597261, 29622272, 11239424, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "12pt", "a5paper", "twocolumn", "portrait", "oneside"):
        (27597261, 39158276, 18087936, 22642688, 0, 1310720, 786432, 1638400,
         655360),
    ("report", "12pt", "a5paper", "twocolumn", "portrait", "twoside"):
        (27597261, 39158276, 18087936, 22642688, -917504, 1310720, 786432,
         1638400, 655360),
    ("report", "12pt", "b5paper", "onecolumn", "landscape", "oneside"):
        (46616995, 32818364, 25559040, 16941056, 5767168, 983040, 786432,
         1638400, 655360),
    ("report", "12pt", "b5paper", "onecolumn", "landscape", "twoside"):
        (46616995, 32818364, 25559040, 16941056, 3670016, 983040, 786432,
         1638400, 655360),
    ("report", "12pt", "b5paper", "onecolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30244864, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "12pt", "b5paper", "onecolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30244864, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "12pt", "b5paper", "twocolumn", "landscape", "oneside"):
        (46616995, 32818364, 37093376, 16941056, 0, 983040, 786432, 1638400,
         655360),
    ("report", "12pt", "b5paper", "twocolumn", "landscape", "twoside"):
        (46616995, 32818364, 37093376, 16941056, -917504, 983040, 786432,
         1638400, 655360),
    ("report", "12pt", "b5paper", "twocolumn", "portrait", "oneside"):
        (32818364, 46616995, 23330816, 30244864, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "12pt", "b5paper", "twocolumn", "portrait", "twoside"):
        (32818364, 46616995, 23330816, 30244864, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "12pt", "executivepaper", "onecolumn", "landscape", "oneside"):
        (49731010, 34338078, 25559040, 17891328, 7340032, 1245184, 786432,
         1638400, 655360),
    ("report", "12pt", "executivepaper", "onecolumn", "landscape", "twoside"):
        (49731010, 34338078, 25559040, 17891328, 4915200, 1245184, 786432,
         1638400, 655360),
    ("report", "12pt", "executivepaper", "onecolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33095680, 0, 1376256, 786432, 1638400,
         655360),
    ("report", "12pt", "executivepaper", "onecolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33095680, -917504, 1376256, 786432,
         1638400, 655360),
    ("report", "12pt", "executivepaper", "twocolumn", "landscape", "oneside"):
        (49731010, 34338078, 40239104, 17891328, 0, 1245184, 786432, 1638400,
         655360),
    ("report", "12pt", "executivepaper", "twocolumn", "landscape", "twoside"):
        (49731010, 34338078, 40239104, 17891328, -917504, 1245184, 786432,
         1638400, 655360),
    ("report", "12pt", "executivepaper", "twocolumn", "portrait", "oneside"):
        (34338078, 49731010, 24838144, 33095680, 0, 1376256, 786432, 1638400,
         655360),
    ("report", "12pt", "executivepaper", "twocolumn", "portrait", "twoside"):
        (34338078, 49731010, 24838144, 33095680, -917504, 1376256, 786432,
         1638400, 655360),
    ("report", "12pt", "legalpaper", "onecolumn", "landscape", "oneside"):
        (66308014, 40258437, 25559040, 23592960, 15597568, 1376256, 786432,
         1638400, 655360),
    ("report", "12pt", "legalpaper", "onecolumn", "landscape", "twoside"):
        (66308014, 40258437, 25559040, 23592960, 11534336, 1376256, 786432,
         1638400, 655360),
    ("report", "12pt", "legalpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 66308014, 25559040, 50200576, 2555904, 1114112, 786432,
         1638400, 655360),
    ("report", "12pt", "legalpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 66308014, 25559040, 50200576, 1114112, 1114112, 786432,
         1638400, 655360),
    ("report", "12pt", "legalpaper", "twocolumn", "landscape", "oneside"):
        (66308014, 40258437, 51118080, 23592960, 2818048, 1376256, 786432,
         1638400, 655360),
    ("report", "12pt", "legalpaper", "twocolumn", "landscape", "twoside"):
        (66308014, 40258437, 51118080, 23592960, 1310720, 1376256, 786432,
         1638400, 655360),
    ("report", "12pt", "legalpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 66308014, 30736384, 50200576, 0, 1114112, 786432, 1638400,
         655360),
    ("report", "12pt", "legalpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 66308014, 30736384, 50200576, -917504, 1114112, 786432,
         1638400, 655360),
    ("report", "12pt", "letterpaper", "onecolumn", "landscape", "oneside"):
        (52099153, 40258437, 25559040, 23592960, 8519680, 1376256, 786432,
         1638400, 655360),
    ("report", "12pt", "letterpaper", "onecolumn", "landscape", "twoside"):
        (52099153, 40258437, 25559040, 23592960, 5832704, 1376256, 786432,
         1638400, 655360),
    ("report", "12pt", "letterpaper", "onecolumn", "portrait", "oneside"):
        (40258437, 52099153, 25559040, 35946496, 2555904, 1114112, 786432,
         1638400, 655360),
    ("report", "12pt", "letterpaper", "onecolumn", "portrait", "twoside"):
        (40258437, 52099153, 25559040, 35946496, 1114112, 1114112, 786432,
         1638400, 655360),
    ("report", "12pt", "letterpaper", "twocolumn", "landscape", "oneside"):
        (52099153, 40258437, 42598400, 23592960, 0, 1376256, 786432, 1638400,
         655360),
    ("report", "12pt", "letterpaper", "twocolumn", "landscape", "twoside"):
        (52099153, 40258437, 42598400, 23592960, -917504, 1376256, 786432,
         1638400, 655360),
    ("report", "12pt", "letterpaper", "twocolumn", "portrait", "oneside"):
        (40258437, 52099153, 30736384, 35946496, 0, 1114112, 786432, 1638400,
         655360),
    ("report", "12pt", "letterpaper", "twocolumn", "portrait", "twoside"):
        (40258437, 52099153, 30736384, 35946496, -917504, 1114112, 786432,
         1638400, 655360),
}
STANDARD_CLASSES = frozenset(key[0] for key in CLASS_LAYOUTS)
CLASS_SIZES = frozenset(key[1] for key in CLASS_LAYOUTS)
CLASS_PAPERS = frozenset(key[2] for key in CLASS_LAYOUTS)
_DEFAULT_SIZE = "10pt"
_DEFAULT_PAPER = "letterpaper"
# The classes printed two-sided unless told otherwise (book.cls sets
# @twosidetrue; article and report do not).
_TWOSIDE_CLASSES = frozenset(("book",))
_ONE_INCH = 4736286  # 1in = 72.27pt, as TeX reads it

# TeX's units and their ratio to the point (tex.web section 458).
_UNITS = {"pt": None, "in": (7227, 100), "pc": (12, 1), "cm": (7227, 254),
          "mm": (7227, 2540), "bp": (7227, 7200), "dd": (1238, 1157),
          "cc": (14856, 1157), "sp": "sp"}
_LENGTH_RE = re.compile(
    r"\s*([+-]?)\s*(\d*)(?:[.,](\d*))?\s*(true)?\s*([a-z]{2})\s*\Z")
_FACTOR_RE = re.compile(r"\s*(\d*)(?:[.,](\d*))?\s*\Z")


def _round_decimals(digits):
    """TeX's ``round_decimals`` (section 102): the fraction of the decimal
    digits ``digits`` in scaled points, rounded as TeX rounds it."""
    value = 0
    for digit in reversed(digits[:17]):
        value = (value + int(digit) * 131072) // 10
    return (value + 1) // 2


def _xn_over_d(x, n, d):
    """TeX's ``xn_over_d`` (section 107): ``(x * n) // d`` and the
    remainder, for a non-negative ``x``, exactly as TeX computes them."""
    t = (x % 32768) * n
    u = (x // 32768) * n + (t // 32768)
    v = (u % d) * 32768 + (t % 32768)
    if u // d >= 32768:
        raise ValueError("a length TeX cannot hold")
    return 32768 * (u // d) + (v // d), v % d


def scan_length(text):
    """The length ``text`` names (``2cm``, ``1in``, ``12.5pt``) in scaled
    points, read as TeX's ``scan_dimen`` reads it; None for anything else --
    a unit this module does not convert (``em``, ``ex``) or a length that
    names another length."""
    match = _LENGTH_RE.match(text)
    if match is None or (not match.group(2) and not match.group(3)):
        return None
    sign, whole, fraction, _true, unit = match.groups()
    if unit not in _UNITS:
        return None
    integer = int(whole or "0")
    if _UNITS[unit] == "sp":
        value = integer
    else:
        frac = _round_decimals(fraction or "")
        if _UNITS[unit] is not None:
            num, denom = _UNITS[unit]
            integer, remainder = _xn_over_d(integer, num, denom)
            frac = (num * frac + 65536 * remainder) // denom
            integer += frac // 65536
            frac %= 65536
        if integer >= 16384:
            return None
        value = integer * SP_PER_PT + frac
    return -value if sign == "-" else value


def scan_factor(text):
    """A decimal factor (``0.8``) as ``(integer part, fraction in sp)`` the
    way TeX reads a coefficient; None for anything else."""
    match = _FACTOR_RE.match(text)
    if match is None or (not match.group(1) and not match.group(2)):
        return None
    return int(match.group(1) or "0"), _round_decimals(match.group(2) or "")


def scale_length(factor, length):
    """``factor`` (from :func:`scan_factor`) times the non-negative length
    ``length``, as TeX multiplies a dimension by a decimal coefficient
    (section 455: ``nx_plus_y(integer, v, xn_over_d(v, fraction, 65536))``)."""
    integer, fraction = factor
    part, _remainder = _xn_over_d(length, fraction, 65536)
    return integer * length + part


def print_scaled(sp):
    """The decimal TeX prints for the length ``sp`` in points, without its
    unit (``print_scaled``, section 103: the fewest digits that read back as
    the same scaled points -- ``\\the`` without ``pt``)."""
    out = []
    if sp < 0:
        out.append("-")
        sp = -sp
    out.append(str(sp // SP_PER_PT))
    out.append(".")
    s = 10 * (sp % SP_PER_PT) + 5
    delta = 10
    while True:
        if delta > SP_PER_PT:
            s = s + 0o100000 - 50000
        out.append(str(s // SP_PER_PT))
        s = 10 * (s % SP_PER_PT)
        delta *= 10
        if s <= delta:
            break
    return "".join(out)


def to_bp(sp):
    """A length in scaled points as Monolith's points (PostScript points)."""
    return sp / SP_PER_PT * 72.0 / 72.27


class PageLayout:
    """The page a source lays its text on, in scaled points: the paper, the
    text block and one column of it, and the text block's left and top edge
    on the paper. ``reasons`` names what could not be computed when a value
    is None."""

    __slots__ = ("paper_width", "paper_height", "text_width", "text_height",
                 "column_width", "left", "top", "reasons")

    def __init__(self, paper_width=None, paper_height=None, text_width=None,
                 text_height=None, column_width=None, left=None, top=None,
                 reasons=()):
        self.paper_width = paper_width
        self.paper_height = paper_height
        self.text_width = text_width
        self.text_height = text_height
        self.column_width = column_width
        self.left = left
        self.top = top
        self.reasons = tuple(reasons)


# geometry's own paper sizes for the papers the standard classes also know,
# and its default body scale and margin ratios.
_GEOMETRY_PAPERS = {
    "a4paper": ("210mm", "297mm"), "a5paper": ("148mm", "210mm"),
    "b5paper": ("176mm", "250mm"), "letterpaper": ("8.5in", "11in"),
    "legalpaper": ("8.5in", "14in"), "executivepaper": ("7.25in", "10.5in"),
}
_GEOMETRY_SCALE = scan_factor("0.7")
# geometry's keys that leave the text body where it is -- the head, foot and
# margin-note settings, which move the body only with its include* keys.
_BODY_NEUTRAL_KEYS = frozenset(("nohead", "nofoot", "noheadfoot", "headsep",
                                "headheight", "footskip", "marginparwidth",
                                "marginpar", "marginparsep", "pass",
                                "showframe", "verbose"))


def layout(document_class, class_options, geometry_options):
    """The :class:`PageLayout` of ``\\documentclass[class_options]
    {document_class}`` with ``geometry`` given ``geometry_options`` (the
    option text of every ``\\usepackage[...]{geometry}`` and
    ``\\geometry{...}``, in order; None when it is not loaded)."""
    reasons = []
    options = [key for key, _value in key_values(class_options or "")]
    size = _last(options, CLASS_SIZES, _DEFAULT_SIZE)
    paper = _last(options, CLASS_PAPERS, _DEFAULT_PAPER)
    twocolumn = _last(options, ("onecolumn", "twocolumn"),
                      "onecolumn") == "twocolumn"
    twoside = _last(options, ("oneside", "twoside"),
                    "twoside" if document_class in _TWOSIDE_CLASSES
                    else "oneside") == "twoside"
    landscape = "landscape" in options
    base = CLASS_LAYOUTS.get((
        document_class, size, paper,
        "twocolumn" if twocolumn else "onecolumn",
        "landscape" if landscape else "portrait",
        "twoside" if twoside else "oneside"))
    if base is None:
        reasons.append("class %s" % document_class)
        values = dict.fromkeys(("paperwidth", "paperheight", "textwidth",
                                "textheight", "left", "top"))
        columnsep = None
    else:
        (paperwidth, paperheight, textwidth, textheight, oddsidemargin,
         topmargin, headheight, headsep, columnsep) = base
        values = {"paperwidth": paperwidth, "paperheight": paperheight,
                  "textwidth": textwidth, "textheight": textheight,
                  "left": _ONE_INCH + oddsidemargin,
                  "top": _ONE_INCH + topmargin + headheight + headsep}
    if geometry_options is not None:
        _apply_geometry(values, geometry_options, reasons, twoside)
        if any(reason.startswith("geometry") for reason in reasons):
            # An option this module does not compute could move anything.
            return PageLayout(reasons=reasons)
    column = values["textwidth"]
    if twocolumn and column is not None:
        if columnsep is None:
            column = None
            reasons.append("column separation")
        else:
            column = (column - columnsep) // 2
    return PageLayout(values["paperwidth"], values["paperheight"],
                      values["textwidth"], values["textheight"], column,
                      values["left"], values["top"], reasons)


def _last(options, choices, default):
    """The last of ``choices`` among ``options`` (in LaTeX the last one
    given wins), else ``default``."""
    return next((o for o in reversed(options) if o in choices), default)


def _apply_geometry(values, option_texts, reasons, twoside):
    """``geometry``'s options applied to ``values`` (see :func:`layout`):
    its horizontal margin ratio is 1:1, or 2:3 (inner : outer) for a
    two-sided document; its vertical ratio 2:3 (top : bottom)."""
    given = {}
    landscape = False
    for text in option_texts:
        for key, value in key_values(text):
            if value is None and key in _GEOMETRY_PAPERS:
                width, height = _GEOMETRY_PAPERS[key]
                values["paperwidth"] = scan_length(width)
                values["paperheight"] = scan_length(height)
            elif key == "papersize" and value is not None:
                sizes = [scan_length(part.strip())
                         for part in value.split(",")]
                if len(sizes) != 2 or None in sizes:
                    reasons.append("geometry papersize=%s" % value)
                    continue
                values["paperwidth"], values["paperheight"] = sizes
            elif key in _BODY_NEUTRAL_KEYS:
                continue
            elif value is None and key == "landscape":
                landscape = True
            elif value is None and key == "portrait":
                landscape = False
            elif key in ("margin", "hmargin", "vmargin", "left", "lmargin",
                         "inner", "right", "rmargin", "outer", "top",
                         "tmargin", "bottom", "bmargin", "textwidth", "width",
                         "textheight", "height") and value is not None:
                parts = [part.strip() for part in value.split(",")]
                lengths = [scan_length(part) for part in parts]
                if None in lengths or len(lengths) > 2:
                    reasons.append("geometry %s=%s" % (key, value))
                    continue
                if key in ("margin", "hmargin", "vmargin"):
                    first = lengths[0]
                    second = lengths[1] if len(lengths) == 2 else first
                    if key in ("margin", "hmargin"):
                        given["left"], given["right"] = first, second
                    if key in ("margin", "vmargin"):
                        given["top"], given["bottom"] = first, second
                else:
                    name = {"lmargin": "left", "inner": "left",
                            "rmargin": "right", "outer": "right",
                            "tmargin": "top", "bmargin": "bottom",
                            "width": "textwidth",
                            "height": "textheight"}.get(key, key)
                    given[name] = lengths[0]
            elif key in ("scale", "hscale", "vscale") and value is not None:
                factor = scan_factor(value)
                if factor is None:
                    reasons.append("geometry %s=%s" % (key, value))
                    continue
                if key in ("scale", "hscale"):
                    given["hscale"] = factor
                if key in ("scale", "vscale"):
                    given["vscale"] = factor
            else:
                reasons.append("geometry %s" % key)
    if landscape and values["paperwidth"] is not None:
        values["paperwidth"], values["paperheight"] = \
            values["paperheight"], values["paperwidth"]
    for axis, (low, high, body, paper, scale, origin) in (
            ("h", ("left", "right", "textwidth", "paperwidth", "hscale",
                   "left")),
            ("v", ("top", "bottom", "textheight", "paperheight", "vscale",
                   "top"))):
        total = values[paper]
        if total is None:
            values[body] = values[origin] = None
            reasons.append("geometry paper")
            continue
        if body in given:
            size = given[body]
        elif low in given and high in given:
            size = total - given[low] - given[high]
        elif low in given or high in given:
            reasons.append("geometry one %s margin" % axis)
            values[body] = values[origin] = None
            continue
        else:
            size = scale_length(given.get(scale, _GEOMETRY_SCALE), total)
        values[body] = size
        if low in given:
            values[origin] = given[low]
        elif high in given:
            values[origin] = total - size - given[high]
        elif axis == "h" and not twoside:
            values[origin] = (total - size) // 2
        else:
            values[origin] = ((total - size) * 2) // 5
