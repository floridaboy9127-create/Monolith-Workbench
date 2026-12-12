"""monolith_core.latex_intake -- gathering the files a LaTeX project reads.

``latex_project`` builds a project's source package from the files it can
tell LaTeX reads: by their type (``TEXT_EXTENSIONS``, ``GRAPHICS_EXTENSIONS``).
A source can read a file of any type -- ``\\input{chapter.inc}`` reads
``chapter.inc``, ``\\input{chapter}`` reads a file called ``chapter`` -- and
only the reader knows what a source reads. The reader runs only in the
confined import worker, never in the application, so the application asks it:
:func:`build_with_dependencies` builds the package, has the worker list the
file names the package's sources read (``import_pipeline.
source_file_references``), admits the files of the project that were left out
by type but are named there, and builds again, until the sources name nothing
more. A file admitted is held to every rule any other file is (containment,
regular files, names, collisions, nesting, the size budgets), so the project
beyond a budget is refused, never truncated, as before.

:func:`folder_overlap` is the same question for a single chosen file: how
many files of its folder does it read, of any type.

Qt-free; reads no LaTeX in this process.
"""

from . import import_pipeline, latex_project
from .import_limits import DEFAULT_IMPORT_LIMITS


def _lower_names(names):
    """The set of ``names`` in lower case: a name a source writes in other
    capitals reads the same file on a case-insensitive file system
    (``latex_reader.resolve_member``)."""
    return frozenset(name.lower() for name in names)


def build_with_dependencies(rebuild, package_path, *,
                            limits=DEFAULT_IMPORT_LIMITS, cancelled=None):
    """The :class:`~monolith_core.latex_project.PackageSummary` of the project
    package at ``package_path`` once it holds every file its sources read.

    ``rebuild(admit)`` writes the package to ``package_path`` -- from a
    folder or from an archive, with ``admit`` the member names to take
    whatever their type (``latex_project.build_package`` /
    ``build_package_from_archive``) -- and returns its summary. It is called
    with nothing admitted first. While the package's exclusions include files
    left out by type, the worker lists the names its sources read, and those
    files are admitted and the package built again; the loop ends when no
    excluded file is named, when the worker cannot answer (the import then
    goes on with the package as built, and reports what is missing), or after
    one more pass than the reader can include files deep
    (``ImportLimits.max_latex_include_depth``): each pass reads one more level
    of includes. ``cancelled`` is polled by the worker, which raises
    ``import_pipeline.ImportCancelled`` when it fires."""
    admit = frozenset()
    summary = rebuild(admit)
    for _ in range(limits.max_latex_include_depth + 1):
        left_out = [name for name, reason in summary.excluded
                    if reason == latex_project.EXCLUDED_TYPE]
        if not left_out:
            break
        references = import_pipeline.source_file_references(
            package_path, adapter="latex", options={}, limits=limits,
            cancelled=cancelled)
        if references is None:
            break
        read = _lower_names(references)
        named = frozenset(name for name in left_out if name.lower() in read)
        if not named:
            break
        admit = admit | named
        summary = rebuild(admit)
    return summary


def folder_overlap(package_path, folder_dir, *,
                   limits=DEFAULT_IMPORT_LIMITS, cancelled=None):
    """How many files of ``folder_dir`` the single-file LaTeX package at
    ``package_path`` reads, of any type: the worker's list of the names the
    file reads (``import_pipeline.source_file_references``) matched against
    the files a folder import of ``folder_dir`` would take, those it reads
    included whatever their type (``latex_project.folder_member_names``). 0
    when the file reads no existing file of its folder, or when the worker
    could not answer -- the import then goes on with the file alone. Reads no
    file content in this process; ``cancelled`` is polled by the worker."""
    references = import_pipeline.source_file_references(
        package_path, adapter="latex", options={}, limits=limits,
        cancelled=cancelled)
    if not references:
        return 0
    siblings = latex_project.folder_member_names(
        folder_dir, limits=limits, cancelled=cancelled, admit=references)
    read = _lower_names(references)
    return sum(1 for name in siblings if name.lower() in read)
