"""monolith_core.import_registry -- the document import adapters this build
ships, and the choice of exactly one for a source (pipeline step 2: "detect
format and select one adapter").

A separate module from the contract (``import_adapter``) so the import graph
stays acyclic: every adapter imports the contract, and this module imports the
adapters. The supervised worker imports it at start-up, BEFORE it confines
itself, so every adapter -- and everything each one imports -- is loaded
before further imports are refused.

Qt-free.
"""

from .import_adapter_docx import DocxAdapter
from .import_adapter_ir_json import IrJsonAdapter
from .import_adapter_latex import LatexAdapter
from .import_adapter_markdown import MarkdownAdapter
from .import_adapter_odt import OdtAdapter
from .import_adapter_pdf import PdfAdapter
from .import_adapter_text import TextAdapter


# The closed, ordered registry. Adding a format means adding its adapter here.
ADAPTERS = (IrJsonAdapter(), DocxAdapter(), OdtAdapter(), PdfAdapter(),
            LatexAdapter(), MarkdownAdapter(), TextAdapter())


def adapter_named(name):
    """The registered adapter called ``name``; ``ValueError`` for any other
    name, so a request can never run code outside the registry."""
    for adapter in ADAPTERS:
        if adapter.NAME == name:
            return adapter
    raise ValueError("no import adapter named %r" % (name,))


def supported_extensions(names=None):
    """Every file extension a registered adapter's files carry -- of the
    adapters ``names`` names, when given -- sorted and de-duplicated: the file
    picker's filter, which therefore offers exactly what this build imports
    (the formats offered to the user, ``import_release``)."""
    return tuple(sorted({ext for adapter in ADAPTERS
                         if names is None or adapter.NAME in names
                         for ext in adapter.EXTENSIONS}))


def select_adapter(header, filename, path, limits):
    """The :class:`~monolith_core.import_adapter.ProbeResult` of the ONE
    adapter that recognizes the source -- its ``header``, and the staged file
    at ``path``, read within ``limits`` -- with the highest confidence, or
    None when none does. Two adapters claiming the source at the same highest
    confidence is refused (``ValueError``): the choice must never depend on
    registry order."""
    results = []
    for adapter in ADAPTERS:
        result = adapter.probe(header, filename, path, limits)
        if result is not None:
            if result.adapter != adapter.NAME:
                raise ValueError("adapter %r reported itself as %r"
                                 % (adapter.NAME, result.adapter))
            results.append(result)
    if not results:
        return None
    best = max(r.confidence for r in results)
    top = [r for r in results if r.confidence == best]
    if len(top) > 1:
        raise ValueError("the source is claimed equally by the import "
                         "adapters %s" % ", ".join(sorted(r.adapter
                                                          for r in top)))
    return top[0]
