# naval_sem.spec
# PyInstaller spec for NAVAL-SEM
# Usage: pyinstaller naval_sem.spec

import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

block_cipher = None

# Collect all hidden imports that PyInstaller misses for these packages
hiddenimports = [
    # FastAPI / Starlette
    "fastapi", "fastapi.middleware", "fastapi.middleware.cors",
    "fastapi.responses", "fastapi.staticfiles",
    "starlette", "starlette.middleware", "starlette.middleware.cors",
    "starlette.middleware.base", "starlette.staticfiles", "starlette.responses",
    # Uvicorn
    "uvicorn", "uvicorn.logging", "uvicorn.loops", "uvicorn.loops.auto",
    "uvicorn.loops.asyncio", "uvicorn.protocols", "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto", "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets", "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan", "uvicorn.lifespan.on",
    # Pydantic
    "pydantic", "pydantic.v1", "pydantic_core",
    # Python multipart
    "multipart",
    # semopy and its deps
    "semopy", "semopy.model", "semopy.stats",
    # scipy, numpy, pandas
    "scipy", "scipy.optimize", "scipy.linalg", "scipy.stats",
    "numpy", "pandas",
    "openpyxl", "xlrd",
    # pyreadstat (SPSS)
    "pyreadstat",
    # pywebview
    "webview",
    # h11 (uvicorn http)
    "h11",
    # anyio
    "anyio", "anyio._backends._asyncio",
    # NOTE: "email_validator" was listed here but is not in uv.lock, so
    # PyInstaller silently skipped it on every build. Nothing in app/ uses
    # pydantic EmailStr, so the entry was dead. If email validation is ever
    # added, declare pydantic[email] in pyproject.toml and restore it here.
    # matplotlib — imported lazily inside app/engine_ipma.py (not at module
    # level) to avoid blocking server startup on its first-run font-cache
    # build. Listed explicitly here rather than relying on PyInstaller's
    # static analyzer to find it, since matplotlib.use("Agg") loads its
    # backend by string name (matplotlib.backends.backend_agg), which is
    # exactly the kind of dynamic import static analysis can miss.
    "matplotlib", "matplotlib.backends.backend_agg", "matplotlib.font_manager",
    # ReportLab
    "reportlab",
    "reportlab.platypus",
    "reportlab.platypus.flowables",
    "reportlab.graphics.shapes",
    "reportlab.graphics.charts.barcharts",
    "reportlab.pdfbase.ttfonts",
    "reportlab.lib.styles",
    "PIL", "PIL.Image",   # Pillow — reportlab dependency
    "opentimestamps", "opentimestamps.calendar", "opentimestamps.core.notary",
    "opentimestamps.core.op", "opentimestamps.core.serialize", "opentimestamps.core.timestamp",
    "Cryptodome", "Cryptodome.Hash.keccak",
    "bitcoin", "bitcoin.core",
    # python-docx is imported lazily inside app/export_docx.py, so PyInstaller's
    # static scan never sees it and the bundle shipped without it
    # ("No module named 'docx'" on every Word export).
    *collect_submodules("docx"),
    "lxml", "lxml.etree", "lxml._elementpath",
    "certifi",
]

a = Analysis(
    ["launcher.py"],
    pathex=[str(Path(".").resolve())],
    binaries=[],
    datas=[
        # Bundle the static HTML frontend
        ("static", "static"),
        # Bundle the app package
        ("app", "app"),
        # DejaVu fonts for Unicode PDF output (Greek, arrows, checkmarks)
        # Bundled in repo under fonts/ — works on Windows, macOS and Linux CI
        *[
            (str(p), "fonts")
            for p in Path("fonts").glob("*.ttf")
        ],
        # python-docx needs its default template (docx/templates/default.docx)
        # at runtime; without it Document() fails even when the module imports.
        *collect_data_files("docx"),
        *collect_data_files("certifi"),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Exclude heavy stuff we don't need
        "tkinter", "IPython",
        "jupyter", "notebook", "test", "tests",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# ── Single-file EXE (--onefile) ───────────────────────────────────────────────
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="NAVAL-SEM",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,           # compress with UPX if installed (reduces size ~30%)
    upx_exclude=["*Cryptodome*", "*Crypto*"],
    runtime_tmpdir=None,
    console=False,      # no console window — set True while debugging
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    # Windows icon (place a naval_sem.ico in the project root)
    icon="naval_sem.ico" if Path("naval_sem.ico").exists() else None,
)

# ── macOS .app bundle ─────────────────────────────────────────────────────────
# Without this BUNDLE() step, EXE() alone produces a bare Unix executable on
# macOS, not a double-clickable .app — which used to make build_macos.sh fall
# back to a second, hand-rolled `pyinstaller launcher.py ...` invocation that
# carried none of the hiddenimports/datas above (notably the app/ and static/
# folders), silently shipping a build whose backend could never start.
if sys.platform == "darwin":
    import re as _re
    _m = _re.search(r'^_DEFAULT_APP_VERSION = "([^"]+)"',
                    Path("app/version.py").read_text(), _re.M)
    _APP_VERSION = _m.group(1) if _m else "0.0.0"
    app = BUNDLE(
        exe,
        name="NAVAL-SEM.app",
        icon="naval_sem.icns" if Path("naval_sem.icns").exists() else None,
        bundle_identifier="io.naval-sem.app",
        info_plist={
            "CFBundleShortVersionString": _APP_VERSION,
            "CFBundleVersion": _APP_VERSION,
            "NSHighResolutionCapable": True,
            "LSApplicationCategoryType": "public.app-category.education",
        },
    )
