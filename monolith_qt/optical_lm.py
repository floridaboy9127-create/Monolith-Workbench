"""Latin Modern cuts for the canvas: the OpenType face pdflatex's font is.

lmodern typesets each run with a size-specific Latin Modern optical design --
wide at small sizes, tight at large ones -- in its own series and shape (the
italic, slanted, small-capital, bold cuts, and the sans and typewriter
families), while Qt sees only what is registered with it. This module loads
the OpenType cut of every Latin Modern text face (located in the user's TeX
tree via kpsewhich, the same install the export already requires) and reports
the Qt family that selects it, so the canvas paints each glyph in the very
font the PDF sets it in.

WHICH face a run is set in is ``monolith_core.lm_text_faces``': the selection
pdflatex makes from lmodern's font definition files (sizes compared in TeX
points, as NFSS compares them). The TFM metrics read the same face
(``monolith_core.tfm_widths``), so the canvas's advances and its ink agree
with the PDF by construction.

Each OpenType cut registers two family names with Qt: the shared master
("Latin Modern Roman", "Latin Modern Sans", ...: every design size under it)
and its own ("LM Roman 10", "LM Roman Slanted 12", "LM Sans 10", ...). Only the
own name selects the cut, so it is the one reported; within it the face's
weight and slant (``TextFace.qt_bold`` / ``qt_italic``) pick the file -- the
italic of a design is a style of its upright's family, its bold a weight.

Text faces are located and registered when first asked for. A caller may prime
selected paths and immutable font bytes on a Qt-free worker, while registration
stays on the GUI/requesting thread. Registering the already-read bytes removes
cold filesystem I/O from that GUI boundary; if a read or byte registration
fails, the established path registration remains the exact fallback. The full
warm merges into the same per-name cache; a face omitted from an earlier subset
is never mistaken for a missing face. On any failure (no TeX tree, a file Qt
cannot load) a face reports None and the caller falls back to the family it
resolved, so the canvas is never worse off.
"""

import threading

# The design sizes of the math alphabets' cuts, and the TeX-tree locator,
# are shared (monolith_core.lm_design, monolith_core.tex_locate); the text
# faces are monolith_core.lm_text_faces'.
from monolith_core.lm_design import (
    TYPEWRITER_RANGES as _TYPEWRITER_RANGES,
    SANS_RANGES as _SANS_RANGES,
    LM_MONO_MASTER,
    LM_SANS_MASTER,
    typewriter_design_pt,
    sans_design_pt,
)
from monolith_core.lm_text_faces import all_faces, glyph_face
from monolith_core.tex_locate import kpsewhich_many


# The typewriter and sans masters' design cuts (\mathtt / \mathsf in math):
# (master family, its lm_design ranges, its design-size selector, OTF name).
_ALPHABET_CUTS = (
    (LM_MONO_MASTER[0], _TYPEWRITER_RANGES, typewriter_design_pt,
     "lmmono%d-regular.otf"),
    (LM_SANS_MASTER[0], _SANS_RANGES, sans_design_pt,
     "lmsans%d-regular.otf"),
)


# The Latin Modern MATH face, a single design with no optical cuts (unicode-math
# ships one file).  math_faces.resolve requires this family by name for every
# math letter, lowercase Greek and most symbols.
_MATH_OTF = "latinmodern-math.otf"

# The prefix every Latin Modern master family name carries: an own family
# name ("LM Roman 10") is any other.
_MASTER_PREFIX = "Latin Modern"
_UNRESOLVED = object()
_MAX_PRIMED_FONT_BYTES = 32 * 1024 * 1024


def optical_font_names():
    """Every OpenType filename this provider can register."""
    alphabet_names = [
        pattern % d
        for _master, ranges, _select, pattern in _ALPHABET_CUTS
        for d in sorted({d for _upper, d in ranges})]
    return tuple(sorted(set(
        [face.otf for face in all_faces()] + [_MATH_OTF] + alphabet_names)))


def _register(path):
    """Register the OpenType file at ``path`` with Qt; its family names, or
    () on any failure (no path, no Qt, or a file Qt could not load)."""
    if not path:
        return ()
    try:
        from PySide6.QtGui import QFontDatabase
        fid = QFontDatabase.addApplicationFont(path)
        if fid < 0:
            return ()
        return tuple(QFontDatabase.applicationFontFamilies(fid))
    except Exception:
        return ()


def _register_data(data):
    """Register immutable OpenType ``data`` with Qt; its family names, or ()."""
    if not data:
        return ()
    try:
        from PySide6.QtGui import QFontDatabase
        fid = QFontDatabase.addApplicationFontFromData(data)
        if fid < 0:
            return ()
        return tuple(QFontDatabase.applicationFontFamilies(fid))
    except Exception:
        return ()


def _read_font_data(path):
    """Read one located font as immutable bytes without importing Qt."""
    if not path:
        return None
    try:
        with open(path, "rb") as handle:
            data = handle.read(_MAX_PRIMED_FONT_BYTES + 1)
    except (OSError, TypeError, ValueError):
        return None
    if not data or len(data) > _MAX_PRIMED_FONT_BYTES:
        return None
    return bytes(data)


def _own_family(families, master=None):
    """The family name among ``families`` (one file's) that selects THAT
    cut: the one that is not a Latin Modern master's; ``master`` (or None)
    when the file names no other."""
    own = [f for f in families if not f.startswith(_MASTER_PREFIX)]
    if own:
        return own[0]
    return master if master in families else None


class OpticalLM:
    """Incremental Latin Modern discovery plus on-demand registration.

    Location and immutable byte reads are Qt-free and safe to prime on a worker.
    Registration happens only in the explicit ``ensure_*``/face-resolution
    methods, on their caller's thread. A completed missing value is cached for
    the exact requested name; an unrequested name remains absent and can still
    be resolved later.
    """

    def __init__(self, locator_many=None, registrar=None, *,
                 data_registrar=None, data_reader=None):
        self._locate_many = locator_many or kpsewhich_many
        self._registrar = registrar or _register
        self._data_registrar = data_registrar or _register_data
        self._read_data = data_reader or _read_font_data
        self._paths = {}             # requested OTF name -> path or None
        self._font_data = {}         # requested OTF name -> immutable bytes/None
        self._lock = threading.RLock()
        self._face_family = {}       # text OTF -> own family or None
        self._face_specs = {}
        self._alphabet_fam = {}      # (master, design) -> family or None
        self._math_families = _UNRESOLVED

    def _locate_names(self, names, *, preload_data=False):
        """Locate exactly the uncompleted names and publish them atomically.

        The lock spans the locator call deliberately: a concurrent resolver
        joins the same result instead of launching a duplicate query or seeing
        half a result. A locator exception publishes nothing, so it remains
        retryable. This method imports or calls no Qt API.
        """
        wanted = tuple(dict.fromkeys(
            name for name in (names or ()) if isinstance(name, str) and name))
        if not wanted:
            return {}
        with self._lock:
            missing = [name for name in wanted if name not in self._paths]
            if missing:
                found = dict(self._locate_many(missing))
                for name in missing:
                    self._paths[name] = found.get(name)
            if preload_data:
                unread = [name for name in wanted
                          if name not in self._font_data]
                for name in unread:
                    path = self._paths.get(name)
                    try:
                        raw_data = self._read_data(path)
                        data = bytes(raw_data) if raw_data else None
                    except Exception:
                        data = None
                    self._font_data[name] = data
            return {name: self._paths.get(name) for name in wanted}

    def _register_name(self, name):
        """Register one completed name from bytes, then its exact path.

        This runs only from the existing ensure/face-resolution boundaries, so
        all Qt calls retain their requesting-thread ownership. The worker-safe
        prime performs only location and ordinary binary file reads.
        """
        data = self._font_data.get(name)
        if data:
            try:
                families = tuple(self._data_registrar(data))
            except Exception:
                families = ()
            if families:
                return families
        return tuple(self._registrar(self._paths.get(name)))

    def locate_faces(self, faces):
        """Qt-free path/byte prime for the supplied ``TextFace`` objects."""
        return self._locate_names(
            (face.otf for face in (faces or ()) if face is not None),
            preload_data=True,
        )

    def locate_all(self):
        """Qt-free path prime for every OTF this provider can request."""
        return self._locate_names(optical_font_names())

    @staticmethod
    def _alphabet_files():
        return tuple(
            (master, design, pattern % design)
            for master, ranges, _select, pattern in _ALPHABET_CUTS
            for design in sorted({value for _upper, value in ranges})
        )

    def ensure_serif_master(self):
        """Register only the Roman 10pt face that establishes its master."""
        return self.face_family(glyph_face(None, False, None, 10.0))

    def ensure_math_face(self):
        """Register Latin Modern Math on its first relevant use."""
        with self._lock:
            if self._math_families is _UNRESOLVED:
                self._locate_names((_MATH_OTF,))
                self._math_families = self._register_name(_MATH_OTF)
            return self._math_families

    def _ensure_alphabet_cut(self, master, design, name):
        key = (master, design)
        with self._lock:
            if key not in self._alphabet_fam:
                self._locate_names((name,))
                self._alphabet_fam[key] = _own_family(
                    self._register_name(name), master)
            return self._alphabet_fam[key]

    def _ensure(self):
        """Backward-compatible full locate and eager auxiliary registration.

        As before, this establishes the Roman master, Latin Modern Math, and
        every math-alphabet cut. Text faces other than the master remain
        registered when requested. Repeated calls are idempotent.
        """
        self.locate_all()
        self.ensure_serif_master()
        self.ensure_math_face()
        for master, design, name in self._alphabet_files():
            self._ensure_alphabet_cut(master, design, name)

    def face_family(self, face):
        """Register and return the own family of exactly ``face``."""
        if face is None:
            return None
        with self._lock:
            if face.otf not in self._face_family:
                self._locate_names((face.otf,))
                self._face_family[face.otf] = _own_family(
                    self._register_name(face.otf))
            return self._face_family[face.otf]

    def face_spec(self, face):
        """An exact registered face, including a style for master-only backends.

        Windows exposes an optical cut's own family; some Qt backends expose
        only the shared master and a design-specific style such as '8 Italic'.
        Both representations must select the same existing OTF file.
        """
        if face is None:
            return None
        with self._lock:
            if face.otf in self._face_specs:
                return self._face_specs[face.otf]
            family = self.face_family(face)
            result = None
            if family is not None:
                result = (family, face.qt_bold, face.qt_italic, None)
            else:
                path = self._paths.get(face.otf)
                data = self._font_data.get(face.otf)
                if path or data:
                    try:
                        from PySide6.QtGui import QFont, QFontDatabase, QRawFont
                        raw = QRawFont(
                            data if data else path,
                            64.0,
                            QFont.PreferNoHinting,
                        )
                        if raw.isValid():
                            family, style = raw.familyName(), raw.styleName()
                            if (family and style
                                    and style in QFontDatabase.styles(family)):
                                result = (family, face.qt_bold,
                                          face.qt_italic, style)
                    except Exception:
                        pass
            self._face_specs[face.otf] = result
            return result

    def cut_for(self, base_family, size_pt, bold, italic):
        """The registered text cut lmodern selects for this run.

        Only that text face is located and registered. Latin Modern Math is
        explicitly owned by ``math_faces`` and is not pulled into ordinary text
        measurement.
        """
        if italic:
            return None
        return self.face_family(glyph_face(base_family, bool(bold), None,
                                           size_pt))

    def alphabet_cut_for(self, family, size_pt):
        """Register only the requested typewriter/sans math-alphabet cut."""
        for master, _ranges, select, pattern in _ALPHABET_CUTS:
            if family == master:
                design = select(size_pt)
                return self._ensure_alphabet_cut(
                    master, design, pattern % design)
        return None


_SHARED = None
_SHARED_LOCK = threading.Lock()


def get_optical_lm():
    """Process-wide shared loader (cuts register once into QFontDatabase)."""
    global _SHARED
    if _SHARED is None:
        with _SHARED_LOCK:
            if _SHARED is None:
                _SHARED = OpticalLM()
    return _SHARED
