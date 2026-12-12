from pathlib import Path
import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules


ROOT = Path(SPECPATH).resolve()
BUNDLE = ROOT.parent
SOURCE = BUNDLE
RUNTIME = BUNDLE / "runtime"
ICON = ROOT / "monolith_icon.ico"
TEX_RESOURCE_ROOT = BUNDLE / "monolith_core" / "resources" / "tex"
TEX_RESOURCE_NAMES = (
    "GUST-FONT-LICENSE.TXT",
    "ec-lmr10.tfm",
    "ec-lmr12.tfm",
    "lmroman10-regular.otf",
    "lmroman12-regular.otf",
    "ts1-lmr10.tfm",
    "ts1-lmr12.tfm",
)

required = [
    BUNDLE / "monolith_core" / "__init__.py",
    ROOT / "__init__.py",
    RUNTIME / "monolith_beta_app.py",
    RUNTIME / "monolith_beta_worker.py",
    RUNTIME / "monolith_latex_build_worker.py",
    RUNTIME / "monolith_beta" / "__init__.py",
    RUNTIME / "beta-public-config.json",
    ROOT / "collaboration-public-profile.json",
    ROOT / "monolith_icon.ico",
    ROOT / "monolith_workbench_banner.png",
    ROOT / "splash_monolith.png",
    BUNDLE / "requirements-lock.txt",
    *(TEX_RESOURCE_ROOT / name for name in TEX_RESOURCE_NAMES),
]
missing = [str(path.relative_to(BUNDLE)) for path in required if not path.is_file()]
if missing:
    raise RuntimeError(
        "The source bundle is incomplete; missing: " + ", ".join(missing))

actual_tex_resources = {
    path.name for path in TEX_RESOURCE_ROOT.iterdir() if path.is_file()
}
if actual_tex_resources != set(TEX_RESOURCE_NAMES):
    missing_tex = sorted(set(TEX_RESOURCE_NAMES) - actual_tex_resources)
    extra_tex = sorted(actual_tex_resources - set(TEX_RESOURCE_NAMES))
    raise RuntimeError(
        "The package-local TeX inventory is not exact; missing=%r extra=%r"
        % (missing_tex, extra_tex))

sys.path[:0] = [str(SOURCE), str(RUNTIME)]

if os.name == "nt":
    # Qt links to Windows' ICU shim. Build-host tool folders can contain a
    # different icuuc.dll with the same name and incompatible exports.
    windows = Path(os.environ["SystemRoot"])
    os.environ["PATH"] = os.pathsep.join([
        str(Path(sys.executable).parent), sys.base_prefix,
        str(windows / "System32"), str(windows),
    ])

from monolith_beta.collaboration_profile import PROFILE_FILE, read_profile

collaboration_profile = (ROOT / "collaboration-public-profile.json").resolve(
    strict=True)
if collaboration_profile.name != PROFILE_FILE:
    raise ValueError(f"The public collaboration profile must be named {PROFILE_FILE}.")
read_profile(collaboration_profile)

hiddenimports = sorted(set(
    collect_submodules("monolith_core")
    + collect_submodules("monolith_qt")
    + collect_submodules("monolith_beta")
    + collect_submodules("faster_whisper")
    + collect_submodules("huggingface_hub")
    + collect_submodules("tokenizers")
))

datas = [
    (str(RUNTIME / "beta-public-config.json"), "."),
    (str(collaboration_profile), "."),
    (str(ROOT / "monolith_icon.ico"), "monolith_qt"),
    (str(ROOT / "monolith_workbench_banner.png"), "monolith_qt"),
    (str(ROOT / "splash_monolith.png"), "monolith_qt"),
    *(
        (str(TEX_RESOURCE_ROOT / name), "monolith_core/resources/tex")
        for name in TEX_RESOURCE_NAMES
    ),
]
datas += collect_data_files("certifi")
datas += collect_data_files("spellchecker")

common = dict(
    pathex=[str(SOURCE), str(RUNTIME)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "pytest"],
    noarchive=False,
    optimize=0,
)

# The broker worker is a deliberately narrow Core executable.  It must not
# inherit the desktop application's Qt, speech, collaboration, or model-hub
# closure merely because all three executables are frozen by this file.
latex_worker_common = dict(
    pathex=[str(SOURCE), str(RUNTIME)],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "PySide6", "av", "ctranslate2", "faster_whisper",
        "huggingface_hub", "onnxruntime", "sounddevice", "tkinter",
        "tokenizers", "pytest",
    ],
    noarchive=False,
    optimize=0,
)

app_analysis = Analysis([str(RUNTIME / "monolith_beta_app.py")], **common)
worker_analysis = Analysis([str(RUNTIME / "monolith_beta_worker.py")], **common)
latex_worker_analysis = Analysis(
    [str(RUNTIME / "monolith_latex_build_worker.py")], **latex_worker_common)

MERGE(
    (app_analysis, "MonolithWorkbenchBeta", "MonolithWorkbenchBeta"),
    (worker_analysis, "MonolithWorker", "MonolithWorker"),
)

app_pyz = PYZ(app_analysis.pure)
worker_pyz = PYZ(worker_analysis.pure)
latex_worker_pyz = PYZ(latex_worker_analysis.pure)

app = EXE(
    app_pyz,
    app_analysis.scripts,
    [],
    exclude_binaries=True,
    name="MonolithWorkbenchBeta",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON) if os.name == "nt" else None,
)

worker = EXE(
    worker_pyz,
    worker_analysis.scripts,
    [],
    exclude_binaries=True,
    name="MonolithWorker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

latex_worker = EXE(
    latex_worker_pyz,
    latex_worker_analysis.scripts,
    [],
    exclude_binaries=True,
    name="MonolithLatexBuildWorker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON) if os.name == "nt" else None,
)

collection = COLLECT(
    app,
    worker,
    app_analysis.binaries,
    app_analysis.datas,
    worker_analysis.binaries,
    worker_analysis.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MonolithWorkbenchBeta",
)

latex_collection = COLLECT(
    latex_worker,
    latex_worker_analysis.binaries,
    latex_worker_analysis.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MonolithLatexBuildWorker",
)
