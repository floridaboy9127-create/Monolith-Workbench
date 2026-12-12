"""
monolith_core.persist_json -- the persistence JSON encodings, with each
document page encoded once and reused until the page changes (Phase 6 of the
infinite-document build sheet).  Qt-free.

Three encodings of a document payload are written:

  INDENTED   the project file (doc_store.write_json_atomic):
             ``json.dumps(payload, indent=2, ensure_ascii=False,
             allow_nan=False)``;
  CANONICAL  the content fingerprint (doc_store.document_revision):
             ``json.dumps(payload, sort_keys=True, ensure_ascii=False,
             allow_nan=False)``;
  PACKAGED   a package's document.json (project_package.write_package):
             ``json.dumps(payload, sort_keys=True, indent=2,
             ensure_ascii=False, allow_nan=False)``.

``encode(value, sort_keys, indent)`` gives exactly the text the json module
gives for those arguments -- the same characters -- with one difference in
how it gets there: a ``FrozenJSONDict`` anywhere in the value is encoded once
per (encoding, nesting level) and the text kept on it, so encoding the same
payload again, or a later payload sharing it, costs only the parts that are
new.  Everything that is not a frozen dict or a container holding one is
handed to the json module itself, unchanged; the containers around frozen
dicts are laid out here exactly as the json module lays them out:

  a dict is ``{}`` when empty, else ``{`` + its items + ``}``, each item
  ``key + ": " + value``; a list ``[]`` when empty, else ``[`` + its items +
  ``]``.  Without indentation the items are separated by ``", "``.  With
  indentation ``n`` at nesting level ``L`` (the outermost value at level 0)
  each item is preceded by a newline and ``n * (L + 1)`` spaces, items are
  separated by ``","``, and the closing bracket is preceded by a newline and
  ``n * L`` spaces.  Keys are converted as the json module converts them (a
  str as itself; a float, True, False, None or int as its JSON text; any
  other key is a TypeError), and with ``sort_keys`` the items are taken in
  ``sorted(dict.items())`` order.

``iter_encode`` gives the same text as consecutive pieces, never joined --
each frozen dict's kept text is one piece -- for a caller that hashes or
writes a document one page at a time (doc_store.document_revision,
write_indented).

A value's text at level ``L`` is its text at level 0 with every newline
followed by ``n * L`` more spaces: the json module never puts a raw newline
inside an encoded string (it escapes it), so every newline in the text is
layout.

FROZEN DICTS.  A ``FrozenJSONDict`` is a dict that refuses every change after
construction, so its kept encodings -- and any other pure function of it a
caller keeps on it (``derived``) -- can never go stale; nothing nested inside
it may be changed either (it is the caller's contract -- Document.to_dict's
page records are built here and handed out read-only).  It copies and pickles
as a plain dict.  Its encodings are kept per (sort_keys, indent, level); they
are computed on whichever thread first asks (the GUI thread, or a background
writer) -- computing one twice is harmless, as every computation gives the
same text.
"""

import json

__all__ = ("FrozenJSONDict", "encode", "iter_encode", "write_indented",
           "INDENTED", "CANONICAL", "PACKAGED")

# The three encodings, as (sort_keys, indent) -- the one place each is
# defined (see the module docstring).
INDENTED = (False, 2)
CANONICAL = (True, None)
PACKAGED = (True, 2)


def _json(value, sort_keys, indent):
    return json.dumps(value, sort_keys=sort_keys, indent=indent,
                      ensure_ascii=False, allow_nan=False)


def _reindent(text, indent, level):
    """``text`` (a value's encoding at level 0) at nesting level
    ``level``."""
    if not indent or not level or "\n" not in text:
        return text
    return text.replace("\n", "\n" + " " * (indent * level))


_MISSING = object()


def _immutable(*_args, **_kwargs):
    raise TypeError("a FrozenJSONDict cannot be changed")


class FrozenJSONDict(dict):
    """A dict whose encodings are kept (see FROZEN DICTS)."""

    __slots__ = ("_texts", "_derived")

    def __init__(self, *args, **kwargs):
        dict.__init__(self, *args, **kwargs)
        self._texts = {}
        self._derived = {}

    __setitem__ = _immutable
    __delitem__ = _immutable
    __ior__ = _immutable
    clear = _immutable
    pop = _immutable
    popitem = _immutable
    setdefault = _immutable
    update = _immutable

    def __reduce__(self):
        return (dict, (dict(self),))

    def __copy__(self):
        return dict(self)

    def __deepcopy__(self, memo):
        import copy
        return copy.deepcopy(dict(self), memo)

    def derived(self, name, compute):
        """``compute(self)``, kept under ``name``: a pure function of this
        dict's (unchangeable) contents, computed once -- for a caller that
        asks the same question of an unchanged page at every save
        (asset_manifest.AssetManifest.referenced_by)."""
        value = self._derived.get(name, _MISSING)
        if value is _MISSING:
            value = compute(self)
            self._derived[name] = value
        return value

    def is_encoded(self, sort_keys, indent, level):
        """Whether this dict's text in the encoding (sort_keys, indent) at
        nesting level ``level`` is kept already (``encoded`` then costs a
        lookup)."""
        return (bool(sort_keys), indent, level) in self._texts

    def encoded(self, sort_keys, indent, level):
        """This dict's text in the encoding (sort_keys, indent) at nesting
        level ``level``, kept."""
        key = (bool(sort_keys), indent, level)
        text = self._texts.get(key)
        if text is None:
            # Only the text asked for is kept (a page is only ever asked
            # for at its one level), derived from the level-0 text.
            base = self._texts.get((bool(sort_keys), indent, 0))
            if base is None:
                base = _encode(dict(self), bool(sort_keys), indent, 0)
            text = _reindent(base, indent, level)
            self._texts[key] = text
        return text


def _holds_frozen(value):
    """Whether ``value`` is, or is a dict or list holding at any depth, a
    FrozenJSONDict."""
    if isinstance(value, FrozenJSONDict):
        return True
    if isinstance(value, dict):
        return any(_holds_frozen(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_holds_frozen(v) for v in value)
    return False


def _key_text(key):
    """A dict key as the json module writes it."""
    if isinstance(key, str):
        return _json(key, False, None)
    if isinstance(key, float) or key is True or key is False or key is None:
        return _json(_json(key, False, None), False, None)
    if isinstance(key, int):
        return _json(int.__repr__(key), False, None)
    raise TypeError("keys must be str, int, float, bool or None, not %s"
                    % type(key).__name__)


def _pieces(value, sort_keys, indent, level):
    """``value``'s text at nesting level ``level``, as consecutive pieces:
    a frozen dict, or a value holding none, is one piece; a container
    holding frozen dicts yields its brackets and separators and each item's
    pieces in turn."""
    if isinstance(value, FrozenJSONDict):
        yield value.encoded(sort_keys, indent, level)
        return
    if not _holds_frozen(value):
        yield _reindent(_json(value, sort_keys, indent), indent, level)
        return
    # A container holding a frozen dict is not empty.
    if isinstance(value, dict):
        items = sorted(value.items()) if sort_keys else value.items()
        entries = ((_key_text(k) + ": ", v) for k, v in items)
        open_, close = "{", "}"
    else:
        entries = (("", v) for v in value)
        open_, close = "[", "]"
    if indent is None:
        first_sep, sep, tail = "", ", ", close
    else:
        inner = "\n" + " " * (indent * (level + 1))
        first_sep, sep = inner, "," + inner
        tail = "\n" + " " * (indent * level) + close
    yield open_
    first = True
    for prefix, item in entries:
        yield (first_sep if first else sep) + prefix
        first = False
        yield from _pieces(item, sort_keys, indent, level + 1)
    yield tail


def _encode(value, sort_keys, indent, level):
    return "".join(_pieces(value, sort_keys, indent, level))


def encode(value, sort_keys=False, indent=None):
    """``value``'s text, exactly ``json.dumps(value, sort_keys=sort_keys,
    indent=indent, ensure_ascii=False, allow_nan=False)`` (see the module
    docstring), reusing the encodings kept on its frozen dicts."""
    if indent is not None:
        indent = int(indent)
    return _encode(value, bool(sort_keys), indent, 0)


def iter_encode(value, sort_keys=False, indent=None):
    """``encode(value, sort_keys, indent)`` as consecutive pieces of text,
    never joined: each frozen dict's kept text is one piece, so a caller
    hashing or writing a document's encoding handles one page at a time."""
    if indent is not None:
        indent = int(indent)
    return _pieces(value, bool(sort_keys), indent, 0)


def write_indented(value, fileobj):
    """Write ``value``'s INDENTED encoding to the text file ``fileobj``,
    piece by piece (iter_encode), so a document is never joined into one
    string."""
    sort_keys, indent = INDENTED
    for piece in iter_encode(value, sort_keys=sort_keys, indent=indent):
        fileobj.write(piece)
