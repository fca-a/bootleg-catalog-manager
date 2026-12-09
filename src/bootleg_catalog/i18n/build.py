"""Dev-only helper: regenerate and compile Qt translations.

Run from the repository root:

    python src/bootleg_catalog/i18n/build.py

It is NOT packaged and never runs at application startup.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent.parent  # src/


def _tool(name: str) -> str:
    """Locate a PySide6 tool on PATH or next to the running Python."""
    found = shutil.which(name)
    if found is not None:
        return found
    candidate = Path(sys.executable).parent / f"{name}.exe"
    if candidate.is_file():
        return str(candidate)
    raise SystemExit(
        f"{name} not found. Install PySide6 (pip install PySide6) "
        "or add its Scripts directory to PATH."
    )


def main() -> int:
    lupdate = _tool("pyside6-lupdate")
    lrelease = _tool("pyside6-lrelease")

    ts_files = sorted(HERE.glob("bootleg_catalog_*.ts"))
    if not ts_files:
        print(f"No .ts files found in {HERE}")
        return 1

    sources = sorted(
        str(path) for path in (SRC / "bootleg_catalog").rglob("*.py")
    )
    for ts in ts_files:
        subprocess.run([lupdate, *sources, "-ts", str(ts)], check=True)
        subprocess.run(
            [lrelease, str(ts), "-qm", str(ts.with_suffix(".qm"))],
            check=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
