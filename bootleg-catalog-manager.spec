# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Bootleg Catalog Manager.

Build command:
    pyinstaller bootleg-catalog-manager.spec

Output: dist/bootleg-catalog-manager/ (bootleg-catalog-manager.exe on
Windows, a .app bundle on macOS, a folder on Linux).
"""

import sys
from pathlib import Path

# Platform-specific application icon.  The .icns was generated from the
# 256x256 bcm-icon.png with Pillow (Image.save(..., format="ICNS"));
# regenerate it from the PNG if the artwork changes.  On macOS,
# `iconutil -c icns icon.iconset/` works too.  A missing file must never
# break the build: pass icon=None and PyInstaller uses its default.
_ICON_PATH: str | None = {
    "win32": "resources/icons/bcm-icon.ico",
    "darwin": "resources/icons/bcm-icon.icns",
}.get(sys.platform, "resources/icons/bcm-icon.png")
if not Path(_ICON_PATH).is_file():
    _ICON_PATH = None

a = Analysis(
    ["src/bootleg_catalog/app/main.py"],
    pathex=["src"],
    binaries=[],
    datas=[('src/bootleg_catalog/i18n/*.qm', 'bootleg_catalog/i18n')],
    hiddenimports=[
        # fpdf2's fpdf/sign.py does `from unittest.mock import patch` at
        # module level (reached from `from fpdf import FPDF` during PDF
        # export).  Without these the frozen app dies with
        # "No module named 'unittest'".  Note: hiddenimports is a no-op
        # while "unittest" is in excludes (excludes wins), so both the
        # exclude removal below and this list are required.
        "unittest",
        "unittest.mock",
        # PyMuPDF supplies the PDF outline/bookmark writer.  PyInstaller
        # ships a contrib hook named ``hook-pymupdf`` (it collects the
        # native ``_extra``/``mupdf`` libraries), but that hook only
        # fires when the *module* is imported — we import the legacy
        # ``fitz`` alias, so name both here.  ``fitz`` re-exports the
        # same extension modules, so the hook's data collection applies
        # to the shared package.
        "pymupdf",
        "fitz",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Exclude test/development modules.  "unittest" must NOT be
        # excluded: fpdf2 (fpdf/sign.py:16) imports unittest.mock at
        # module level, and excluding it broke PDF export in the .exe.
        "pytest",
        "doctest",
        # Exclude unused Qt modules to reduce size
        "PySide6.Qt3DCore",
        "PySide6.Qt3DAnimation",
        "PySide6.Qt3DExtras",
        "PySide6.Qt3DInput",
        "PySide6.Qt3DLogic",
        "PySide6.Qt3DRender",
        "PySide6.QtBluetooth",
        "PySide6.QtCharts",
        "PySide6.QtDataVisualization",
        "PySide6.QtGraphs",
        "PySide6.QtHttpServer",
        "PySide6.QtLocation",
        "PySide6.QtMultimedia",
        "PySide6.QtMultimediaWidgets",
        "PySide6.QtNfc",
        "PySide6.QtPositioning",
        "PySide6.QtRemoteObjects",
        "PySide6.QtScxml",
        "PySide6.QtSensors",
        "PySide6.QtSerialBus",
        "PySide6.QtSerialPort",
        "PySide6.QtSpatialAudio",
        "PySide6.QtSvg",
        "PySide6.QtSvgWidgets",
        "PySide6.QtTest",
        "PySide6.QtTextToSpeech",
        "PySide6.QtUiTools",
        "PySide6.QtWebChannel",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebSockets",
        "PySide6.Qt3DCore",
        "PySide6.QtPdf",
        "PySide6.QtPdfWidgets",
        "PySide6.QtOpenGL",
        "PySide6.QtOpenGLWidgets",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="bootleg-catalog-manager",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,  # GUI app — no console window
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=_ICON_PATH,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="bootleg-catalog-manager",
)

# macOS ships the COLLECT folder inside the .app bundle, so both are kept.
if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="Bootleg Catalog Manager.app",
        icon=_ICON_PATH,
        bundle_identifier="com.fca.bootleg-catalog-manager",
        info_plist={
            "NSHighResolutionCapable": True,
            "NSPrincipalClass": "NSApplication",
            "CFBundleShortVersionString": "1.2.0",
        },
    )
