"""Use a fixed MiKTeX installation with separate writable state on Windows."""

import os
from html import escape
from pathlib import Path
import shutil
import stat
from tempfile import NamedTemporaryFile


TOOLS = Path("tools/PreviewMiKTeX-v2")
INSTALL = TOOLS / "texmfs/install"
ENGINE = INSTALL / "miktex/bin/x64"
_SEED = TOOLS / "monolith-tex-seed-v2"
_SEED_FILES = (
    "startup.ini",
    "config/fontconfig/config/fonts.conf",
    "config/fontconfig/config/localfonts.conf",
    "config/fontconfig/config/localfonts2.conf",
    "config/miktex/config/miktex.ini",
    "config/miktex/data/le/texmf.fndb-5",
    "config/miktex/data/le/texmf.fndb-5.log",
    "config/tex/generic/config/language.dat",
    "config/tex/generic/config/language.dat.lua",
    "config/tex/generic/config/language.def",
    "config/tex/generic/config/pdftexconfig.tex",
    "data/fonts/map/dvipdfmx/kanjix.map",
    "data/fonts/map/dvips/builtin35.map",
    "data/fonts/map/dvips/download35.map",
    "data/fonts/map/dvips/ps2pk.map",
    "data/fonts/map/dvips/psfonts_pk.map",
    "data/fonts/map/dvips/psfonts_t1.map",
    "data/fonts/map/dvips/psfonts.map",
    "data/fonts/map/pdftex/pdftex_dl14.map",
    "data/fonts/map/pdftex/pdftex_ndl14.map",
    "data/fonts/map/pdftex/pdftex.map",
    "data/miktex/data/le/texmf.fndb-5",
    "data/miktex/data/le/texmf.fndb-5.log",
)
_SEED_TEXT = {
    "startup.ini": b"[Auto]\r\nConfig=Portable\r\n\r\n[Setup]\r\nVersion=26.5\r\n",
    "config/miktex/config/miktex.ini": b"[MPM]\r\nAutoInstall=0\r\n",
}


def ordinary_entry(path, expected_type):
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not expected_type(info.st_mode)):
        raise ValueError(f"Unexpected Windows runtime entry: {path}")


def _package_entry(root, relative, expected_type):
    path = root
    for part in relative.parts[:-1]:
        path /= part
        ordinary_entry(path, stat.S_ISDIR)
    path /= relative.name
    ordinary_entry(path, expected_type)
    return path


def _seed_file(source, destination):
    if os.path.lexists(destination):
        ordinary_entry(destination, stat.S_ISREG)
        return
    temporary = None
    try:
        with NamedTemporaryFile(dir=destination.parent, prefix=".seed-", delete=False) as stream:
            temporary = Path(stream.name)
            with source.open("rb") as seed:
                shutil.copyfileobj(seed, stream)
        # Windows rename atomically publishes the file without replacing another launch's copy.
        temporary.rename(destination)
    except FileExistsError:
        ordinary_entry(destination, stat.S_ISREG)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _seed_bytes(destination, content):
    """Publish one generated seed file without exposing a partial write."""
    if os.path.lexists(destination):
        ordinary_entry(destination, stat.S_ISREG)
        with destination.open("rb") as stream:
            if stream.read() == content:
                return
    temporary = None
    try:
        with NamedTemporaryFile(dir=destination.parent, prefix=".seed-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        os.replace(temporary, destination)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _fontconfig_local(font_root):
    """Point fontconfig at this relocatable runtime's reviewed OpenType tree."""
    directory = escape(str(font_root), quote=False)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\r\n'
        '<fontconfig>\r\n'
        f'  <dir>{directory}</dir>\r\n'
        '</fontconfig>\r\n'
    ).encode("utf-8")


def prepare_environment(runtime, state, *, reuse=False):
    """Copy only the packaged seed files and pin all MiKTeX startup roots."""
    runtime, state = Path(runtime).absolute(), Path(state).absolute()
    if (runtime.resolve(strict=True) != runtime or state.resolve() != state
            or state.is_relative_to(runtime) or runtime.is_relative_to(state)):
        raise ValueError("The Windows TeX installation and writable state must be separate ordinary paths.")
    return prepare_private_environment(runtime / TOOLS, state, reuse=reuse)


def prepare_private_environment(tools, state, *, reuse=False):
    """Prepare scratch state for one reviewed private MiKTeX tree.

    Source runs may point at the same installer-built tool tree as a packaged
    Workbench.  The tree remains read-only; only its reviewed seed files are
    copied into the job's writable state.
    """
    tools, state = Path(tools).absolute(), Path(state).absolute()
    if (tools.resolve(strict=True) != tools or state.resolve() != state
            or state.is_relative_to(tools) or tools.is_relative_to(state)):
        raise ValueError("The Windows TeX installation and writable state must be separate ordinary paths.")
    install = Path("texmfs/install")
    seed_relative = Path("monolith-tex-seed-v2")
    _package_entry(tools, install / "miktex/bin/x64/pdflatex.exe", stat.S_ISREG)
    _package_entry(tools, install / "miktex/bin/x64/xelatex.exe", stat.S_ISREG)
    _package_entry(tools, install / "miktex/data/le/xetex/xelatex.fmt", stat.S_ISREG)
    font_root = _package_entry(tools, install / "fonts/opentype", stat.S_ISDIR)
    seed_root = _package_entry(tools, seed_relative, stat.S_ISDIR)
    seed = {}
    for relative in _SEED_FILES:
        source = _package_entry(seed_root, Path(relative), stat.S_ISREG)
        expected = _SEED_TEXT.get(relative)
        if expected is not None:
            with source.open("rb") as stream:
                if stream.read(len(expected) + 1) != expected:
                    raise ValueError("Unexpected bundled Windows TeX configuration.")
        seed[relative] = source

    state.mkdir(parents=reuse, exist_ok=reuse)
    ordinary_entry(state, stat.S_ISDIR)
    temp = state / "temp"
    temp.mkdir(exist_ok=True)
    ordinary_entry(temp, stat.S_ISDIR)
    for relative, source in seed.items():
        path = state
        for part in Path(relative).parts[:-1]:
            path /= part
            path.mkdir(exist_ok=True)
            ordinary_entry(path, stat.S_ISDIR)
        destination = state / relative
        if relative == "config/fontconfig/config/localfonts2.conf":
            # The packaged seed's relative path names a sibling install tree.
            # Writable preview state is deliberately separate from that tree,
            # so generate the one location-dependent include for this launch.
            _seed_bytes(destination, _fontconfig_local(font_root))
        elif reuse:
            _seed_file(source, destination)
        else:
            shutil.copyfile(source, destination)

    roots = {"CONFIG": state / "config", "DATA": state / "data", "INSTALL": tools / install,
             "STARTUPFILE": state / "startup.ini"}
    return {f"MIKTEX_{scope}{name}": str(path) for scope in ("COMMON", "USER") for name, path in roots.items()} | {
        "MIKTEX_MIKTEX_CORE_COMMONLOGDIRECTORY": str(state / "data/miktex/log"),
        "MIKTEX_MIKTEX_CORE_USERLOGDIRECTORY": str(state / "data/miktex/log"),
        "MIKTEX_MIKTEX_CORE_TEMPDIR": str(temp),
        "MIKTEX_MIKTEX_MPM_AUTOINSTALL": "false",
    }
