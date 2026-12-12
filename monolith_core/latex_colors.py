"""monolith_core.latex_colors -- the colours a LaTeX document names, as RGB.

What ``\\color`` / ``\\textcolor`` name in a source, resolved as the
``color`` and ``xcolor`` packages define it:

* the ``color`` package's eight colours (``color.sty``: black, white, red,
  green, blue, cyan, magenta, yellow), and ``xcolor``'s nineteen base colours
  with the RGB values its own multi-model sets give them (``xcolor.sty``'s
  ``\\definecolorset`` lines: brown, lime, olive, orange, pink, purple, teal,
  violet, darkgray, gray, lightgray besides);
* the named sets an option loads: ``dvipsnames`` (``dvipsnam.def``, CMYK),
  ``svgnames`` (``svgnam.def``, RGB) and ``x11names`` (``x11nam.def``, RGB),
  read verbatim from TeX Live 2023's files;
* colours the document defines (``\\definecolor{name}{model}{spec}``,
  ``\\colorlet{name}{expression}``);
* a colour given by model and values (``\\color[rgb]{1,0,0}``; the rgb, RGB,
  HTML, gray, cmyk, cmy and hsb models);
* xcolor's colour expressions -- ``red!40``, ``red!40!blue``, chains of them
  and a leading ``-`` (the complement) -- mixed as xcolor's
  ``\\@xcolor@@`` mixes them: in the first colour's model, except that a
  gray colour mixes in the other colour's model; a share of 100 keeps the
  colour, a share of 0 takes the other colour whole.

A colour reaches RGB by xcolor's conversions: CMYK channel by channel as
``1 - min(1, c + k)``, CMY as ``1 - c``, gray as its value on all three, HSB
by the hexcone.  The result is ``'#RRGGBB'``, each channel rounded to the
nearest of 256 levels.

Qt-free; no I/O.
"""

# The named sets, read from TeX Live 2023's dvipsnam.def (CMYK), svgnam.def and
# x11nam.def (RGB), each value as the file writes it.
_DVIPS_CMYK = {
    'GreenYellow': ('0.15', '0', '0.69', '0'),
    'Yellow': ('0', '0', '1', '0'),
    'Goldenrod': ('0', '0.10', '0.84', '0'),
    'Dandelion': ('0', '0.29', '0.84', '0'),
    'Apricot': ('0', '0.32', '0.52', '0'),
    'Peach': ('0', '0.50', '0.70', '0'),
    'Melon': ('0', '0.46', '0.50', '0'),
    'YellowOrange': ('0', '0.42', '1', '0'),
    'Orange': ('0', '0.61', '0.87', '0'),
    'BurntOrange': ('0', '0.51', '1', '0'),
    'Bittersweet': ('0', '0.75', '1', '0.24'),
    'RedOrange': ('0', '0.77', '0.87', '0'),
    'Mahogany': ('0', '0.85', '0.87', '0.35'),
    'Maroon': ('0', '0.87', '0.68', '0.32'),
    'BrickRed': ('0', '0.89', '0.94', '0.28'),
    'Red': ('0', '1', '1', '0'),
    'OrangeRed': ('0', '1', '0.50', '0'),
    'RubineRed': ('0', '1', '0.13', '0'),
    'WildStrawberry': ('0', '0.96', '0.39', '0'),
    'Salmon': ('0', '0.53', '0.38', '0'),
    'CarnationPink': ('0', '0.63', '0', '0'),
    'Magenta': ('0', '1', '0', '0'),
    'VioletRed': ('0', '0.81', '0', '0'),
    'Rhodamine': ('0', '0.82', '0', '0'),
    'Mulberry': ('0.34', '0.90', '0', '0.02'),
    'RedViolet': ('0.07', '0.90', '0', '0.34'),
    'Fuchsia': ('0.47', '0.91', '0', '0.08'),
    'Lavender': ('0', '0.48', '0', '0'),
    'Thistle': ('0.12', '0.59', '0', '0'),
    'Orchid': ('0.32', '0.64', '0', '0'),
    'DarkOrchid': ('0.40', '0.80', '0.20', '0'),
    'Purple': ('0.45', '0.86', '0', '0'),
    'Plum': ('0.50', '1', '0', '0'),
    'Violet': ('0.79', '0.88', '0', '0'),
    'RoyalPurple': ('0.75', '0.90', '0', '0'),
    'BlueViolet': ('0.86', '0.91', '0', '0.04'),
    'Periwinkle': ('0.57', '0.55', '0', '0'),
    'CadetBlue': ('0.62', '0.57', '0.23', '0'),
    'CornflowerBlue': ('0.65', '0.13', '0', '0'),
    'MidnightBlue': ('0.98', '0.13', '0', '0.43'),
    'NavyBlue': ('0.94', '0.54', '0', '0'),
    'RoyalBlue': ('1', '0.50', '0', '0'),
    'Blue': ('1', '1', '0', '0'),
    'Cerulean': ('0.94', '0.11', '0', '0'),
    'Cyan': ('1', '0', '0', '0'),
    'ProcessBlue': ('0.96', '0', '0', '0'),
    'SkyBlue': ('0.62', '0', '0.12', '0'),
    'Turquoise': ('0.85', '0', '0.20', '0'),
    'TealBlue': ('0.86', '0', '0.34', '0.02'),
    'Aquamarine': ('0.82', '0', '0.30', '0'),
    'BlueGreen': ('0.85', '0', '0.33', '0'),
    'Emerald': ('1', '0', '0.50', '0'),
    'JungleGreen': ('0.99', '0', '0.52', '0'),
    'SeaGreen': ('0.69', '0', '0.50', '0'),
    'Green': ('1', '0', '1', '0'),
    'ForestGreen': ('0.91', '0', '0.88', '0.12'),
    'PineGreen': ('0.92', '0', '0.59', '0.25'),
    'LimeGreen': ('0.50', '0', '1', '0'),
    'YellowGreen': ('0.44', '0', '0.74', '0'),
    'SpringGreen': ('0.26', '0', '0.76', '0'),
    'OliveGreen': ('0.64', '0', '0.95', '0.40'),
    'RawSienna': ('0', '0.72', '1', '0.45'),
    'Sepia': ('0', '0.83', '1', '0.70'),
    'Brown': ('0', '0.81', '1', '0.60'),
    'Tan': ('0.14', '0.42', '0.56', '0'),
    'Gray': ('0', '0', '0', '0.50'),
    'Black': ('0', '0', '0', '1'),
    'White': ('0', '0', '0', '0'),
}
_SVG_RGB = {
    'AliceBlue': ('.94', '.972', '1'),
    'AntiqueWhite': ('.98', '.92', '.844'),
    'Aqua': ('0', '1', '1'),
    'Aquamarine': ('.498', '1', '.83'),
    'Azure': ('.94', '1', '1'),
    'Beige': ('.96', '.96', '.864'),
    'Bisque': ('1', '.894', '.77'),
    'Black': ('0', '0', '0'),
    'BlanchedAlmond': ('1', '.92', '.804'),
    'Blue': ('0', '0', '1'),
    'BlueViolet': ('.54', '.17', '.888'),
    'Brown': ('.648', '.165', '.165'),
    'BurlyWood': ('.87', '.72', '.53'),
    'CadetBlue': ('.372', '.62', '.628'),
    'Chartreuse': ('.498', '1', '0'),
    'Chocolate': ('.824', '.41', '.116'),
    'Coral': ('1', '.498', '.312'),
    'CornflowerBlue': ('.392', '.585', '.93'),
    'Cornsilk': ('1', '.972', '.864'),
    'Crimson': ('.864', '.08', '.235'),
    'Cyan': ('0', '1', '1'),
    'DarkBlue': ('0', '0', '.545'),
    'DarkCyan': ('0', '.545', '.545'),
    'DarkGoldenrod': ('.72', '.525', '.044'),
    'DarkGray': ('.664', '.664', '.664'),
    'DarkGreen': ('0', '.392', '0'),
    'DarkGrey': ('.664', '.664', '.664'),
    'DarkKhaki': ('.74', '.716', '.42'),
    'DarkMagenta': ('.545', '0', '.545'),
    'DarkOliveGreen': ('.332', '.42', '.185'),
    'DarkOrange': ('1', '.55', '0'),
    'DarkOrchid': ('.6', '.196', '.8'),
    'DarkRed': ('.545', '0', '0'),
    'DarkSalmon': ('.912', '.59', '.48'),
    'DarkSeaGreen': ('.56', '.736', '.56'),
    'DarkSlateBlue': ('.284', '.24', '.545'),
    'DarkSlateGray': ('.185', '.31', '.31'),
    'DarkSlateGrey': ('.185', '.31', '.31'),
    'DarkTurquoise': ('0', '.808', '.82'),
    'DarkViolet': ('.58', '0', '.828'),
    'DeepPink': ('1', '.08', '.576'),
    'DeepSkyBlue': ('0', '.75', '1'),
    'DimGray': ('.41', '.41', '.41'),
    'DimGrey': ('.41', '.41', '.41'),
    'DodgerBlue': ('.116', '.565', '1'),
    'FireBrick': ('.698', '.132', '.132'),
    'FloralWhite': ('1', '.98', '.94'),
    'ForestGreen': ('.132', '.545', '.132'),
    'Fuchsia': ('1', '0', '1'),
    'Gainsboro': ('.864', '.864', '.864'),
    'GhostWhite': ('.972', '.972', '1'),
    'Gold': ('1', '.844', '0'),
    'Goldenrod': ('.855', '.648', '.125'),
    'Gray': ('.5', '.5', '.5'),
    'Green': ('0', '.5', '0'),
    'GreenYellow': ('.68', '1', '.185'),
    'Grey': ('.5', '.5', '.5'),
    'Honeydew': ('.94', '1', '.94'),
    'HotPink': ('1', '.41', '.705'),
    'IndianRed': ('.804', '.36', '.36'),
    'Indigo': ('.294', '0', '.51'),
    'Ivory': ('1', '1', '.94'),
    'Khaki': ('.94', '.9', '.55'),
    'Lavender': ('.9', '.9', '.98'),
    'LavenderBlush': ('1', '.94', '.96'),
    'LawnGreen': ('.488', '.99', '0'),
    'LemonChiffon': ('1', '.98', '.804'),
    'LightBlue': ('.68', '.848', '.9'),
    'LightCoral': ('.94', '.5', '.5'),
    'LightCyan': ('.88', '1', '1'),
    'LightGoldenrod': ('.933', '.867', '.51'),
    'LightGoldenrodYellow': ('.98', '.98', '.824'),
    'LightGray': ('.828', '.828', '.828'),
    'LightGreen': ('.565', '.932', '.565'),
    'LightGrey': ('.828', '.828', '.828'),
    'LightPink': ('1', '.712', '.756'),
    'LightSalmon': ('1', '.628', '.48'),
    'LightSeaGreen': ('.125', '.698', '.668'),
    'LightSkyBlue': ('.53', '.808', '.98'),
    'LightSlateBlue': ('.518', '.44', '1'),
    'LightSlateGray': ('.468', '.532', '.6'),
    'LightSlateGrey': ('.468', '.532', '.6'),
    'LightSteelBlue': ('.69', '.77', '.87'),
    'LightYellow': ('1', '1', '.88'),
    'Lime': ('0', '1', '0'),
    'LimeGreen': ('.196', '.804', '.196'),
    'Linen': ('.98', '.94', '.9'),
    'Magenta': ('1', '0', '1'),
    'Maroon': ('.5', '0', '0'),
    'MediumAquamarine': ('.4', '.804', '.668'),
    'MediumBlue': ('0', '0', '.804'),
    'MediumOrchid': ('.73', '.332', '.828'),
    'MediumPurple': ('.576', '.44', '.86'),
    'MediumSeaGreen': ('.235', '.7', '.444'),
    'MediumSlateBlue': ('.484', '.408', '.932'),
    'MediumSpringGreen': ('0', '.98', '.604'),
    'MediumTurquoise': ('.284', '.82', '.8'),
    'MediumVioletRed': ('.78', '.084', '.52'),
    'MidnightBlue': ('.098', '.098', '.44'),
    'MintCream': ('.96', '1', '.98'),
    'MistyRose': ('1', '.894', '.884'),
    'Moccasin': ('1', '.894', '.71'),
    'NavajoWhite': ('1', '.87', '.68'),
    'Navy': ('0', '0', '.5'),
    'NavyBlue': ('0', '0', '.5'),
    'OldLace': ('.992', '.96', '.9'),
    'Olive': ('.5', '.5', '0'),
    'OliveDrab': ('.42', '.556', '.136'),
    'Orange': ('1', '.648', '0'),
    'OrangeRed': ('1', '.27', '0'),
    'Orchid': ('.855', '.44', '.84'),
    'PaleGoldenrod': ('.932', '.91', '.668'),
    'PaleGreen': ('.596', '.985', '.596'),
    'PaleTurquoise': ('.688', '.932', '.932'),
    'PaleVioletRed': ('.86', '.44', '.576'),
    'PapayaWhip': ('1', '.936', '.835'),
    'PeachPuff': ('1', '.855', '.725'),
    'Peru': ('.804', '.52', '.248'),
    'Pink': ('1', '.752', '.796'),
    'Plum': ('.868', '.628', '.868'),
    'PowderBlue': ('.69', '.88', '.9'),
    'Purple': ('.5', '0', '.5'),
    'Red': ('1', '0', '0'),
    'RosyBrown': ('.736', '.56', '.56'),
    'RoyalBlue': ('.255', '.41', '.884'),
    'SaddleBrown': ('.545', '.27', '.075'),
    'Salmon': ('.98', '.5', '.448'),
    'SandyBrown': ('.956', '.644', '.376'),
    'SeaGreen': ('.18', '.545', '.34'),
    'Seashell': ('1', '.96', '.932'),
    'Sienna': ('.628', '.32', '.176'),
    'Silver': ('.752', '.752', '.752'),
    'SkyBlue': ('.53', '.808', '.92'),
    'SlateBlue': ('.415', '.352', '.804'),
    'SlateGray': ('.44', '.5', '.565'),
    'SlateGrey': ('.44', '.5', '.565'),
    'Snow': ('1', '.98', '.98'),
    'SpringGreen': ('0', '1', '.498'),
    'SteelBlue': ('.275', '.51', '.705'),
    'Tan': ('.824', '.705', '.55'),
    'Teal': ('0', '.5', '.5'),
    'Thistle': ('.848', '.75', '.848'),
    'Tomato': ('1', '.39', '.28'),
    'Turquoise': ('.25', '.88', '.815'),
    'Violet': ('.932', '.51', '.932'),
    'VioletRed': ('.816', '.125', '.565'),
    'Wheat': ('.96', '.87', '.7'),
    'White': ('1', '1', '1'),
    'WhiteSmoke': ('.96', '.96', '.96'),
    'Yellow': ('1', '1', '0'),
    'YellowGreen': ('.604', '.804', '.196'),
}
_X11_RGB = {
    'AntiqueWhite1': ('1', '.936', '.86'),
    'AntiqueWhite2': ('.932', '.875', '.8'),
    'AntiqueWhite3': ('.804', '.752', '.69'),
    'AntiqueWhite4': ('.545', '.512', '.47'),
    'Aquamarine1': ('.498', '1', '.83'),
    'Aquamarine2': ('.464', '.932', '.776'),
    'Aquamarine3': ('.4', '.804', '.668'),
    'Aquamarine4': ('.27', '.545', '.455'),
    'Azure1': ('.94', '1', '1'),
    'Azure2': ('.88', '.932', '.932'),
    'Azure3': ('.756', '.804', '.804'),
    'Azure4': ('.512', '.545', '.545'),
    'Bisque1': ('1', '.894', '.77'),
    'Bisque2': ('.932', '.835', '.716'),
    'Bisque3': ('.804', '.716', '.62'),
    'Bisque4': ('.545', '.49', '.42'),
    'Blue1': ('0', '0', '1'),
    'Blue2': ('0', '0', '.932'),
    'Blue3': ('0', '0', '.804'),
    'Blue4': ('0', '0', '.545'),
    'Brown1': ('1', '.25', '.25'),
    'Brown2': ('.932', '.23', '.23'),
    'Brown3': ('.804', '.2', '.2'),
    'Brown4': ('.545', '.136', '.136'),
    'Burlywood1': ('1', '.828', '.608'),
    'Burlywood2': ('.932', '.772', '.57'),
    'Burlywood3': ('.804', '.668', '.49'),
    'Burlywood4': ('.545', '.45', '.332'),
    'CadetBlue1': ('.596', '.96', '1'),
    'CadetBlue2': ('.556', '.898', '.932'),
    'CadetBlue3': ('.48', '.772', '.804'),
    'CadetBlue4': ('.325', '.525', '.545'),
    'Chartreuse1': ('.498', '1', '0'),
    'Chartreuse2': ('.464', '.932', '0'),
    'Chartreuse3': ('.4', '.804', '0'),
    'Chartreuse4': ('.27', '.545', '0'),
    'Chocolate1': ('1', '.498', '.14'),
    'Chocolate2': ('.932', '.464', '.13'),
    'Chocolate3': ('.804', '.4', '.112'),
    'Chocolate4': ('.545', '.27', '.075'),
    'Coral1': ('1', '.448', '.336'),
    'Coral2': ('.932', '.415', '.312'),
    'Coral3': ('.804', '.356', '.27'),
    'Coral4': ('.545', '.244', '.185'),
    'Cornsilk1': ('1', '.972', '.864'),
    'Cornsilk2': ('.932', '.91', '.804'),
    'Cornsilk3': ('.804', '.785', '.694'),
    'Cornsilk4': ('.545', '.532', '.47'),
    'Cyan1': ('0', '1', '1'),
    'Cyan2': ('0', '.932', '.932'),
    'Cyan3': ('0', '.804', '.804'),
    'Cyan4': ('0', '.545', '.545'),
    'DarkGoldenrod1': ('1', '.725', '.06'),
    'DarkGoldenrod2': ('.932', '.68', '.055'),
    'DarkGoldenrod3': ('.804', '.585', '.048'),
    'DarkGoldenrod4': ('.545', '.396', '.03'),
    'DarkOliveGreen1': ('.792', '1', '.44'),
    'DarkOliveGreen2': ('.736', '.932', '.408'),
    'DarkOliveGreen3': ('.635', '.804', '.352'),
    'DarkOliveGreen4': ('.43', '.545', '.24'),
    'DarkOrange1': ('1', '.498', '0'),
    'DarkOrange2': ('.932', '.464', '0'),
    'DarkOrange3': ('.804', '.4', '0'),
    'DarkOrange4': ('.545', '.27', '0'),
    'DarkOrchid1': ('.75', '.244', '1'),
    'DarkOrchid2': ('.698', '.228', '.932'),
    'DarkOrchid3': ('.604', '.196', '.804'),
    'DarkOrchid4': ('.408', '.132', '.545'),
    'DarkSeaGreen1': ('.756', '1', '.756'),
    'DarkSeaGreen2': ('.705', '.932', '.705'),
    'DarkSeaGreen3': ('.608', '.804', '.608'),
    'DarkSeaGreen4': ('.41', '.545', '.41'),
    'DarkSlateGray1': ('.592', '1', '1'),
    'DarkSlateGray2': ('.552', '.932', '.932'),
    'DarkSlateGray3': ('.475', '.804', '.804'),
    'DarkSlateGray4': ('.32', '.545', '.545'),
    'DeepPink1': ('1', '.08', '.576'),
    'DeepPink2': ('.932', '.07', '.536'),
    'DeepPink3': ('.804', '.064', '.464'),
    'DeepPink4': ('.545', '.04', '.312'),
    'DeepSkyBlue1': ('0', '.75', '1'),
    'DeepSkyBlue2': ('0', '.698', '.932'),
    'DeepSkyBlue3': ('0', '.604', '.804'),
    'DeepSkyBlue4': ('0', '.408', '.545'),
    'DodgerBlue1': ('.116', '.565', '1'),
    'DodgerBlue2': ('.11', '.525', '.932'),
    'DodgerBlue3': ('.094', '.455', '.804'),
    'DodgerBlue4': ('.064', '.305', '.545'),
    'Firebrick1': ('1', '.19', '.19'),
    'Firebrick2': ('.932', '.172', '.172'),
    'Firebrick3': ('.804', '.15', '.15'),
    'Firebrick4': ('.545', '.1', '.1'),
    'Gold1': ('1', '.844', '0'),
    'Gold2': ('.932', '.79', '0'),
    'Gold3': ('.804', '.68', '0'),
    'Gold4': ('.545', '.46', '0'),
    'Goldenrod1': ('1', '.756', '.145'),
    'Goldenrod2': ('.932', '.705', '.132'),
    'Goldenrod3': ('.804', '.608', '.112'),
    'Goldenrod4': ('.545', '.41', '.08'),
    'Green1': ('0', '1', '0'),
    'Green2': ('0', '.932', '0'),
    'Green3': ('0', '.804', '0'),
    'Green4': ('0', '.545', '0'),
    'Honeydew1': ('.94', '1', '.94'),
    'Honeydew2': ('.88', '.932', '.88'),
    'Honeydew3': ('.756', '.804', '.756'),
    'Honeydew4': ('.512', '.545', '.512'),
    'HotPink1': ('1', '.43', '.705'),
    'HotPink2': ('.932', '.415', '.655'),
    'HotPink3': ('.804', '.376', '.565'),
    'HotPink4': ('.545', '.228', '.385'),
    'IndianRed1': ('1', '.415', '.415'),
    'IndianRed2': ('.932', '.39', '.39'),
    'IndianRed3': ('.804', '.332', '.332'),
    'IndianRed4': ('.545', '.228', '.228'),
    'Ivory1': ('1', '1', '.94'),
    'Ivory2': ('.932', '.932', '.88'),
    'Ivory3': ('.804', '.804', '.756'),
    'Ivory4': ('.545', '.545', '.512'),
    'Khaki1': ('1', '.965', '.56'),
    'Khaki2': ('.932', '.9', '.52'),
    'Khaki3': ('.804', '.776', '.45'),
    'Khaki4': ('.545', '.525', '.305'),
    'LavenderBlush1': ('1', '.94', '.96'),
    'LavenderBlush2': ('.932', '.88', '.898'),
    'LavenderBlush3': ('.804', '.756', '.772'),
    'LavenderBlush4': ('.545', '.512', '.525'),
    'LemonChiffon1': ('1', '.98', '.804'),
    'LemonChiffon2': ('.932', '.912', '.75'),
    'LemonChiffon3': ('.804', '.79', '.648'),
    'LemonChiffon4': ('.545', '.536', '.44'),
    'LightBlue1': ('.75', '.936', '1'),
    'LightBlue2': ('.698', '.875', '.932'),
    'LightBlue3': ('.604', '.752', '.804'),
    'LightBlue4': ('.408', '.512', '.545'),
    'LightCyan1': ('.88', '1', '1'),
    'LightCyan2': ('.82', '.932', '.932'),
    'LightCyan3': ('.705', '.804', '.804'),
    'LightCyan4': ('.48', '.545', '.545'),
    'LightGoldenrod1': ('1', '.925', '.545'),
    'LightGoldenrod2': ('.932', '.864', '.51'),
    'LightGoldenrod3': ('.804', '.745', '.44'),
    'LightGoldenrod4': ('.545', '.505', '.298'),
    'LightPink1': ('1', '.684', '.725'),
    'LightPink2': ('.932', '.635', '.68'),
    'LightPink3': ('.804', '.55', '.585'),
    'LightPink4': ('.545', '.372', '.396'),
    'LightSalmon1': ('1', '.628', '.48'),
    'LightSalmon2': ('.932', '.585', '.448'),
    'LightSalmon3': ('.804', '.505', '.385'),
    'LightSalmon4': ('.545', '.34', '.26'),
    'LightSkyBlue1': ('.69', '.888', '1'),
    'LightSkyBlue2': ('.644', '.828', '.932'),
    'LightSkyBlue3': ('.552', '.712', '.804'),
    'LightSkyBlue4': ('.376', '.484', '.545'),
    'LightSteelBlue1': ('.792', '.884', '1'),
    'LightSteelBlue2': ('.736', '.824', '.932'),
    'LightSteelBlue3': ('.635', '.71', '.804'),
    'LightSteelBlue4': ('.43', '.484', '.545'),
    'LightYellow1': ('1', '1', '.88'),
    'LightYellow2': ('.932', '.932', '.82'),
    'LightYellow3': ('.804', '.804', '.705'),
    'LightYellow4': ('.545', '.545', '.48'),
    'Magenta1': ('1', '0', '1'),
    'Magenta2': ('.932', '0', '.932'),
    'Magenta3': ('.804', '0', '.804'),
    'Magenta4': ('.545', '0', '.545'),
    'Maroon1': ('1', '.204', '.7'),
    'Maroon2': ('.932', '.19', '.655'),
    'Maroon3': ('.804', '.16', '.565'),
    'Maroon4': ('.545', '.11', '.385'),
    'MediumOrchid1': ('.88', '.4', '1'),
    'MediumOrchid2': ('.82', '.372', '.932'),
    'MediumOrchid3': ('.705', '.32', '.804'),
    'MediumOrchid4': ('.48', '.215', '.545'),
    'MediumPurple1': ('.67', '.51', '1'),
    'MediumPurple2': ('.624', '.475', '.932'),
    'MediumPurple3': ('.536', '.408', '.804'),
    'MediumPurple4': ('.365', '.28', '.545'),
    'MistyRose1': ('1', '.894', '.884'),
    'MistyRose2': ('.932', '.835', '.824'),
    'MistyRose3': ('.804', '.716', '.71'),
    'MistyRose4': ('.545', '.49', '.484'),
    'NavajoWhite1': ('1', '.87', '.68'),
    'NavajoWhite2': ('.932', '.81', '.63'),
    'NavajoWhite3': ('.804', '.7', '.545'),
    'NavajoWhite4': ('.545', '.475', '.37'),
    'OliveDrab1': ('.752', '1', '.244'),
    'OliveDrab2': ('.7', '.932', '.228'),
    'OliveDrab3': ('.604', '.804', '.196'),
    'OliveDrab4': ('.41', '.545', '.132'),
    'Orange1': ('1', '.648', '0'),
    'Orange2': ('.932', '.604', '0'),
    'Orange3': ('.804', '.52', '0'),
    'Orange4': ('.545', '.352', '0'),
    'OrangeRed1': ('1', '.27', '0'),
    'OrangeRed2': ('.932', '.25', '0'),
    'OrangeRed3': ('.804', '.215', '0'),
    'OrangeRed4': ('.545', '.145', '0'),
    'Orchid1': ('1', '.512', '.98'),
    'Orchid2': ('.932', '.48', '.912'),
    'Orchid3': ('.804', '.41', '.79'),
    'Orchid4': ('.545', '.28', '.536'),
    'PaleGreen1': ('.604', '1', '.604'),
    'PaleGreen2': ('.565', '.932', '.565'),
    'PaleGreen3': ('.488', '.804', '.488'),
    'PaleGreen4': ('.33', '.545', '.33'),
    'PaleTurquoise1': ('.732', '1', '1'),
    'PaleTurquoise2': ('.684', '.932', '.932'),
    'PaleTurquoise3': ('.59', '.804', '.804'),
    'PaleTurquoise4': ('.4', '.545', '.545'),
    'PaleVioletRed1': ('1', '.51', '.67'),
    'PaleVioletRed2': ('.932', '.475', '.624'),
    'PaleVioletRed3': ('.804', '.408', '.536'),
    'PaleVioletRed4': ('.545', '.28', '.365'),
    'PeachPuff1': ('1', '.855', '.725'),
    'PeachPuff2': ('.932', '.796', '.68'),
    'PeachPuff3': ('.804', '.688', '.585'),
    'PeachPuff4': ('.545', '.468', '.396'),
    'Pink1': ('1', '.71', '.772'),
    'Pink2': ('.932', '.664', '.72'),
    'Pink3': ('.804', '.57', '.62'),
    'Pink4': ('.545', '.39', '.424'),
    'Plum1': ('1', '.732', '1'),
    'Plum2': ('.932', '.684', '.932'),
    'Plum3': ('.804', '.59', '.804'),
    'Plum4': ('.545', '.4', '.545'),
    'Purple1': ('.608', '.19', '1'),
    'Purple2': ('.57', '.172', '.932'),
    'Purple3': ('.49', '.15', '.804'),
    'Purple4': ('.332', '.1', '.545'),
    'Red1': ('1', '0', '0'),
    'Red2': ('.932', '0', '0'),
    'Red3': ('.804', '0', '0'),
    'Red4': ('.545', '0', '0'),
    'RosyBrown1': ('1', '.756', '.756'),
    'RosyBrown2': ('.932', '.705', '.705'),
    'RosyBrown3': ('.804', '.608', '.608'),
    'RosyBrown4': ('.545', '.41', '.41'),
    'RoyalBlue1': ('.284', '.464', '1'),
    'RoyalBlue2': ('.264', '.43', '.932'),
    'RoyalBlue3': ('.228', '.372', '.804'),
    'RoyalBlue4': ('.152', '.25', '.545'),
    'Salmon1': ('1', '.55', '.41'),
    'Salmon2': ('.932', '.51', '.385'),
    'Salmon3': ('.804', '.44', '.33'),
    'Salmon4': ('.545', '.298', '.224'),
    'SeaGreen1': ('.33', '1', '.624'),
    'SeaGreen2': ('.305', '.932', '.58'),
    'SeaGreen3': ('.264', '.804', '.5'),
    'SeaGreen4': ('.18', '.545', '.34'),
    'Seashell1': ('1', '.96', '.932'),
    'Seashell2': ('.932', '.898', '.87'),
    'Seashell3': ('.804', '.772', '.75'),
    'Seashell4': ('.545', '.525', '.51'),
    'Sienna1': ('1', '.51', '.28'),
    'Sienna2': ('.932', '.475', '.26'),
    'Sienna3': ('.804', '.408', '.224'),
    'Sienna4': ('.545', '.28', '.15'),
    'SkyBlue1': ('.53', '.808', '1'),
    'SkyBlue2': ('.494', '.752', '.932'),
    'SkyBlue3': ('.424', '.65', '.804'),
    'SkyBlue4': ('.29', '.44', '.545'),
    'SlateBlue1': ('.512', '.435', '1'),
    'SlateBlue2': ('.48', '.404', '.932'),
    'SlateBlue3': ('.41', '.35', '.804'),
    'SlateBlue4': ('.28', '.235', '.545'),
    'SlateGray1': ('.776', '.888', '1'),
    'SlateGray2': ('.725', '.828', '.932'),
    'SlateGray3': ('.624', '.712', '.804'),
    'SlateGray4': ('.424', '.484', '.545'),
    'Snow1': ('1', '.98', '.98'),
    'Snow2': ('.932', '.912', '.912'),
    'Snow3': ('.804', '.79', '.79'),
    'Snow4': ('.545', '.536', '.536'),
    'SpringGreen1': ('0', '1', '.498'),
    'SpringGreen2': ('0', '.932', '.464'),
    'SpringGreen3': ('0', '.804', '.4'),
    'SpringGreen4': ('0', '.545', '.27'),
    'SteelBlue1': ('.39', '.72', '1'),
    'SteelBlue2': ('.36', '.675', '.932'),
    'SteelBlue3': ('.31', '.58', '.804'),
    'SteelBlue4': ('.21', '.392', '.545'),
    'Tan1': ('1', '.648', '.31'),
    'Tan2': ('.932', '.604', '.288'),
    'Tan3': ('.804', '.52', '.248'),
    'Tan4': ('.545', '.352', '.17'),
    'Thistle1': ('1', '.884', '1'),
    'Thistle2': ('.932', '.824', '.932'),
    'Thistle3': ('.804', '.71', '.804'),
    'Thistle4': ('.545', '.484', '.545'),
    'Tomato1': ('1', '.39', '.28'),
    'Tomato2': ('.932', '.36', '.26'),
    'Tomato3': ('.804', '.31', '.224'),
    'Tomato4': ('.545', '.21', '.15'),
    'Turquoise1': ('0', '.96', '1'),
    'Turquoise2': ('0', '.898', '.932'),
    'Turquoise3': ('0', '.772', '.804'),
    'Turquoise4': ('0', '.525', '.545'),
    'VioletRed1': ('1', '.244', '.59'),
    'VioletRed2': ('.932', '.228', '.55'),
    'VioletRed3': ('.804', '.196', '.47'),
    'VioletRed4': ('.545', '.132', '.32'),
    'Wheat1': ('1', '.905', '.73'),
    'Wheat2': ('.932', '.848', '.684'),
    'Wheat3': ('.804', '.73', '.59'),
    'Wheat4': ('.545', '.494', '.4'),
    'Yellow1': ('1', '1', '0'),
    'Yellow2': ('.932', '.932', '0'),
    'Yellow3': ('.804', '.804', '0'),
    'Yellow4': ('.545', '.545', '0'),
    'Gray0': ('.745', '.745', '.745'),
    'Green0': ('0', '1', '0'),
    'Grey0': ('.745', '.745', '.745'),
    'Maroon0': ('.69', '.19', '.376'),
    'Purple0': ('.628', '.125', '.94'),
}


# color.sty's eight colours and xcolor.sty's base set: (model, values), as
# the xcolor multi-model sets state their RGB.
_BASE = {
    "red": ("rgb", (1.0, 0.0, 0.0)), "green": ("rgb", (0.0, 1.0, 0.0)),
    "blue": ("rgb", (0.0, 0.0, 1.0)), "black": ("gray", (0.0,)),
    "white": ("gray", (1.0,)), "cyan": ("cmyk", (1.0, 0.0, 0.0, 0.0)),
    "magenta": ("cmyk", (0.0, 1.0, 0.0, 0.0)),
    "yellow": ("cmyk", (0.0, 0.0, 1.0, 0.0)),
}
_XCOLOR_BASE = dict(_BASE, **{
    "brown": ("rgb", (0.75, 0.5, 0.25)), "lime": ("rgb", (0.75, 1.0, 0.0)),
    "orange": ("rgb", (1.0, 0.5, 0.0)), "pink": ("rgb", (1.0, 0.75, 0.75)),
    "purple": ("rgb", (0.75, 0.0, 0.25)), "teal": ("rgb", (0.0, 0.5, 0.5)),
    "violet": ("rgb", (0.5, 0.0, 0.5)),
    "olive": ("cmyk", (0.0, 0.0, 1.0, 0.5)),
    "darkgray": ("gray", (0.25,)), "gray": ("gray", (0.5,)),
    "lightgray": ("gray", (0.75,)),
})

# How many values each model takes.
_ARITY = {"rgb": 3, "RGB": 3, "gray": 1, "Gray": 1, "cmyk": 4, "cmy": 3,
          "hsb": 3}


def _number(text):
    try:
        value = float(text.strip())
    except (TypeError, ValueError):
        return None
    return value if value == value and abs(value) != float("inf") else None


def _spec(model, text):
    """``(model, values)`` the model ``model`` and its value text ``text``
    name -- the 0..255 models (RGB) and HTML normalised to rgb, Gray to
    gray -- or None for anything else."""
    model = model.strip()
    if model == "HTML":
        text = text.strip()
        if len(text) != 6 or any(c not in "0123456789abcdefABCDEF"
                                 for c in text):
            return None
        return "rgb", tuple(int(text[i:i + 2], 16) / 255.0
                            for i in (0, 2, 4))
    if model not in _ARITY:
        return None
    parts = [p for p in text.replace(" ", ",").split(",") if p != ""]
    if len(parts) != _ARITY[model]:
        return None
    values = tuple(_number(p) for p in parts)
    if None in values:
        return None
    if model == "RGB":
        return "rgb", tuple(v / 255.0 for v in values)
    if model == "Gray":
        return "gray", (values[0] / 15.0,)
    return model, values


def _rgb(model, values):
    """``values`` of ``model`` as RGB, by xcolor's conversions."""
    if model == "rgb":
        return values
    if model == "gray":
        return (values[0],) * 3
    if model == "cmyk":
        k = values[3]
        return tuple(1.0 - min(1.0, c + k) for c in values[:3])
    if model == "cmy":
        return tuple(1.0 - c for c in values)
    if model == "hsb":
        h, s, b = values
        i = int(h * 6.0) % 6
        f = h * 6.0 - int(h * 6.0)
        p, q, t = b * (1 - s), b * (1 - s * f), b * (1 - s * (1 - f))
        return ((b, t, p), (q, b, p), (p, b, t), (p, q, b), (t, p, b),
                (b, p, q))[i]
    raise ValueError("unknown colour model %r" % model)


def _convert(model, values, target):
    """``values`` of ``model`` in the model ``target`` (the mixing model)."""
    if model == target:
        return values
    r, g, b = _rgb(model, values)
    if target == "rgb":
        return (r, g, b)
    if target == "cmy":
        return (1.0 - r, 1.0 - g, 1.0 - b)
    if target == "gray":
        return (0.30 * r + 0.59 * g + 0.11 * b,)
    if target == "cmyk":
        c, m, y = 1.0 - r, 1.0 - g, 1.0 - b
        k = min(c, m, y)
        return (c - k, m - k, y - k, k)
    if target == "hsb":
        top, low = max(r, g, b), min(r, g, b)
        if top == low:
            return (0.0, 0.0, top)
        d = top - low
        if top == r:
            h = ((g - b) / d) % 6.0
        elif top == g:
            h = (b - r) / d + 2.0
        else:
            h = (r - g) / d + 4.0
        return (h / 6.0, d / top, top)
    raise ValueError("unknown colour model %r" % target)


def hex_of(model, values):
    """``'#RRGGBB'`` of ``values`` in ``model``."""
    return "#" + "".join("%02X" % int(round(max(0.0, min(1.0, v)) * 255.0))
                         for v in _rgb(model, values))


class ColorSpace:
    """The colours one document names: its packages' sets and its own
    definitions.  ``xcolor``: the xcolor package is loaded (else the color
    package's eight); ``options``: the package options that load a named set
    (dvipsnames, svgnames, x11names)."""

    def __init__(self, xcolor=True, options=()):
        self._colors = dict(_XCOLOR_BASE if xcolor else _BASE)
        options = set(options)
        if "dvipsnames" in options or "usenames" in options:
            for name, values in _DVIPS_CMYK.items():
                self._colors[name] = ("cmyk", tuple(float(v) for v in values))
        for option, table in (("svgnames", _SVG_RGB), ("x11names", _X11_RGB)):
            if option in options:
                for name, values in table.items():
                    self._colors[name] = ("rgb", tuple(float(v)
                                                       for v in values))

    def define(self, name, model, text):
        """``\\definecolor{name}{model}{text}``; whether it was understood
        (a model list ``rgb/cmyk`` takes its first model and values)."""
        model = model.split("/")[0]
        text = text.split("/")[0]
        spec = _spec(model, text)
        if spec is None or not name.strip():
            return False
        self._colors[name.strip()] = spec
        return True

    def colorlet(self, name, expression):
        """``\\colorlet{name}{expression}``; whether it was understood."""
        spec = self._expression(expression)
        if spec is None or not name.strip():
            return False
        self._colors[name.strip()] = spec
        return True

    def _expression(self, text):
        """``(model, values)`` of the colour expression ``text``, or None."""
        text = text.strip()
        complement = False
        while text.startswith("-"):
            complement = not complement
            text = text[1:].strip()
        parts = [p.strip() for p in text.split("!")]
        if not parts or not parts[0]:
            return None
        first = self._colors.get(parts[0])
        if first is None:
            return None
        model, values = first
        index = 1
        while index < len(parts):
            share = _number(parts[index])
            if share is None or not 0.0 <= share <= 100.0:
                return None
            if index + 1 < len(parts) and parts[index + 1]:
                other = self._colors.get(parts[index + 1])
                if other is None:
                    return None
                index += 2
            else:
                other = ("gray", (1.0,))
                index += 1
            if share == 100.0:
                continue
            if share == 0.0:
                # xcolor takes the other colour whole, in its own model.
                model, values = other
                continue
            if model == "gray" and other[0] != "gray":
                # xcolor mixes a gray colour in the other colour's model.
                values = _convert(model, values, other[0])
                model = other[0]
            other_values = _convert(other[0], other[1], model)
            p = share / 100.0
            values = tuple(p * a + (1.0 - p) * b
                           for a, b in zip(values, other_values))
        if complement:
            r, g, b = _rgb(model, values)
            model, values = "rgb", (1.0 - r, 1.0 - g, 1.0 - b)
        return model, values

    def resolve(self, text, model=None):
        """``'#RRGGBB'`` of the colour ``\\color{text}`` names, or -- with
        ``model`` -- of ``\\color[model]{text}``; None when it names no
        colour this space knows."""
        if model is not None:
            spec = _spec(model.split("/")[0], text.split("/")[0])
        else:
            spec = self._expression(text)
        if spec is None:
            return None
        return hex_of(*spec)


__all__ = ("ColorSpace", "hex_of")
