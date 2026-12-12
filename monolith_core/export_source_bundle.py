"""Write the portable source of a completed PDF export."""

import json
import os
from contextlib import ExitStack
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from .compile_workspace import file_sha256
from .doc_store import write_file_atomic
from .figure_export import stage_filename
from .latex_project import LatexPackage
from .passthrough_export import block_compile_inputs, block_engine
from .zip_guard import PackageError
from .import_limits import ImportLimitError


def source_with_blocks(source, blocks):
    """Append a readable, inert copy of each original block to the main TeX."""
    if not blocks:
        return source
    appendix = ["", "% Monolith Workbench Package / LaTeX Block source"]
    for fingerprint, block in blocks.items():
        appendix.extend((
            "%",
            f"% Block {fingerprint}",
            f"% Build files: blocks/{fingerprint}/",
            f"% Engine: {block_engine(block)}",
        ))
        for package in block.packages:
            options = ",".join(package.options)
            appendix.append(f"% Package: {package.name} [{options}]")
        if block.context is not None:
            appendix.append("% Context preamble:")
            appendix.extend("% " + line for line in block.context.preamble.splitlines())
            if block.context.state:
                appendix.append("% Context state:")
                appendix.extend("% " + line for line in block.context.state.splitlines())
        appendix.append("% Block body:")
        appendix.extend("% " + line for line in block.source.splitlines())
    return source + "\n".join(appendix) + "\n"


def _write_block(archive, fingerprint, block, open_asset, staged_name):
    folder = f"blocks/{fingerprint}"
    archive.writestr(f"{folder}/original.json", json.dumps(
        block.to_dict(), ensure_ascii=False, indent=2) + "\n")
    record = {
        "id": fingerprint,
        "engine": block_engine(block),
        "pdf": (staged_name or stage_filename(fingerprint)) + ".pdf",
        "rendered": staged_name is not None,
    }
    try:
        source, _, package_id = block_compile_inputs(block)
    except ValueError as exc:
        record["problem"] = str(exc)
        return record

    # Choose a name that cannot overwrite a member of an imported project.
    entry = "document.tex"
    build_folder = f"{folder}/build"
    if package_id is not None:
        with ExitStack() as resources:
            try:
                if open_asset is None:
                    raise OSError("The original source package is unavailable")
                stream = resources.enter_context(open_asset(block.context.source_asset))
                package = resources.enter_context(LatexPackage.open_stream(stream))
            except (KeyError, OSError, PackageError, ImportLimitError) as exc:
                record["problem"] = f"Original source package: {exc}"
            else:
                names = {name.split("/", 1)[0].casefold() for name in package.members}
                while entry.casefold() in names:
                    entry = "monolith-" + entry
                for name in sorted(package.members):
                    try:
                        content = package.read(name)
                    except (OSError, PackageError, ImportLimitError) as exc:
                        record["problem"] = f"Original source package, {name}: {exc}"
                        break
                    archive.writestr(f"{build_folder}/{name}", content)
    archive.writestr(f"{build_folder}/{entry}", source)
    record["source"] = f"{build_folder}/{entry}"
    return record


def write_source_bundle(path, *, source, engine, passes, pdf_path, blocks,
                        workdir, staged_figures, staged_media, open_asset):
    """Publish one ZIP from the final source and its still-live staged inputs.

    Returns the block records requiring attention. The archive records which
    exported PDF it belongs to, even when a previous export used the same name.
    """
    dependencies = sorted({name + ".pdf" for name in staged_figures.values()}
                          | {entry[0] for entry in staged_media.values()})
    issues = []

    def write(handle):
        with ZipFile(handle, "w", compression=ZIP_DEFLATED, compresslevel=3) as archive:
            archive.writestr("main.tex", source)
            for name in dependencies:
                archive.write(os.path.join(workdir, name), name, compress_type=ZIP_STORED)
            records = []
            for fingerprint, block in blocks.items():
                record = _write_block(archive, fingerprint, block, open_asset,
                                      staged_figures.get(fingerprint))
                records.append(record)
                if not record["rendered"] or "problem" in record:
                    issues.append(record)
            manifest = {
                "main": "main.tex", "engine": engine, "passes": passes,
                "exported_pdf_sha256": file_sha256(pdf_path),
                "dependencies": dependencies, "blocks": records,
            }
            archive.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
            instructions = [
                "Monolith Workbench source export",
                "",
                "Extract the whole ZIP into one folder. In that folder, run:",
                f"  {engine} -no-shell-escape -halt-on-error -interaction=nonstopmode main.tex",
                f"Run the command {passes} time(s) with the same working directory.",
                "Use a TeX installation with the packages and fonts requested by the sources.",
                "",
                "To edit a block, open its editable source below. Run the command from",
                "the block's own directory, then copy its document.pdf over the named",
                "PDF at the ZIP root and rebuild main.tex.",
                "Each block folder's original.json holds its LaTeX, options and context.",
            ]
            for record in records:
                instructions.extend(("", f"Block {record['id']}"))
                if "source" in record:
                    entry = record["source"].rsplit("/", 1)[-1]
                    instructions.extend((
                        f"  Editable source: {record['source']}",
                        f"  {record['engine']} -no-shell-escape -halt-on-error "
                        f"-interaction=nonstopmode -jobname=document {entry}",
                        f"  Destination at ZIP root: {record['pdf']}",
                    ))
                if not record["rendered"]:
                    instructions.append(
                        "  No rendered PDF in this export. The main source has no "
                        "reference to this block PDF.")
                if "problem" in record:
                    instructions.append(f"  Source issue: {record['problem']}")
            archive.writestr("README.txt", "\n".join(instructions) + "\n")

    write_file_atomic(path, write)
    return issues
