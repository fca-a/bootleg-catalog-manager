# Bootleg Catalog Manager

A desktop application for cataloging bootlegs (or any type of recording) and
exporting them as PDF and XLSX. Runs entirely offline. Built with Python
and PySide6.

The catalog holds technical metadata (read via FFprobe) and archival
fields (venue, date, source, NFT/NFTF, trade status, and so on).
Layouts are user-defined templates, so the exported document is not
fixed to anyone's format.

## Requirements

* Python 3.11+ (Python is only needed for developers and Linux/macOS users, Windows have an installer) (Linux and MacOS installer are WIP)
* FFmpeg and FFprobe on `PATH`

## Install (from source)

```powershell
python -m venv .venv
.\\.venv\\Scripts\\activate
pip install -e ".\[dev]"
python -m bootleg\_catalog.app.main
```

For a Windows build, see `scripts/build-installer.bat` and
`bootleg-catalog-manager.spec`.

## Features

* Catalogs video and audio recordings with technical and archival data
* Generates screenshots via FFmpeg and has manual imports.
* Supports multi-part recordings and DVD/Blu-ray folder rips
* Renders layouts with `{Technical Field}` / `\[Archival Field]` placeholders
* Exports PDF (via Qt's `QTextDocument`) and XLSX

## Layouts

A layout is a plain-text template. The parser recognises:

|Syntax|Meaning|
|-|-|
|`{Field}`|Technical field (gets info from FFprobe)|
|`\[Field]`|Archival field (user inputs the information)|
|`\[Screenshot:N]`|Place N screenshots at this position (N=number of screenshots)|
|`\*\*text\*\*`|Bold|
|`\*text\*`|Italic|
|`==text==`|Highlight|
|`\[mark=#RRGGBB]text\[/mark]`|Highlight with a custom color|

Layouts and page settings are stored per session, inside a `.bootleg`
file (a ZIP container). Nothing is written to the outside.

## Sessions

A `.bootleg` file bundles the catalog, layouts, page configuration, and
screenshots into one archive. It is self-contained, so a session can be
copied to another machine and opened there without dependencies beyond
the app itself.

## Development

```powershell
# Run the test suite
\& ".venv\\Scripts\\python.exe" -m pytest tests/

# Build the Windows executable
\& ".venv\\Scripts\\pyinstaller.exe" bootleg-catalog-manager.spec --noconfirm
```

The exporter lives in `src/bootleg\_catalog/core/layout\_pdf\_exporter.py`.
Page geometry is derived from `PageConfig`; the document is paginated
against that box, not against Qt's default margins. Background blocks are
HTML `<table>` elements with padded cells, and forced page breaks are
inserted as sibling paragraphs before the recording wrapper. This is
deliberate — see the module docstring for the rationale.

## License

MIT. See `LICENSE`.

