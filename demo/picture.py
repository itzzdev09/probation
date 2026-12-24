"""Draws docs/demo.png, the picture in the README, from a real run: python demo/picture.py

Every line of it is output of demo.py. Three dots mark where parts were left out. Needs
Chrome, Chromium or Edge. If yours isn't found, put its path in BROWSER.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
PICTURE = HERE.parent / "docs" / "demo.png"
WIDTH, TITLE, LINE, PADDING = 740, 36, 20, 20
DOTS = "  ⋮"
STYLE = f"""
    body {{ margin: 0 }}
    main {{ box-sizing: border-box; border: 1px solid #30363d; border-radius: 10px;
            background: #0d1117; color: #c9d1d9; overflow: hidden;
            font: 13.5px/{LINE}px 'Cascadia Mono', Menlo, Consolas, 'DejaVu Sans Mono', monospace }}
    header {{ height: {TITLE - 1}px; line-height: {TITLE - 1}px; padding: 0 {PADDING}px;
              background: #161b22; color: #8b949e; font-size: 12.5px }}
    pre {{ margin: 0; padding: {PADDING}px; font: inherit }}
    .command {{ color: #fff; font-weight: 600 }}
    .dots {{ color: #8b949e }}
    .place {{ color: #79c0ff }} .old {{ color: #ff7b72 }} .new {{ color: #7ee787 }}
"""  # the diff in the colours that git uses
KINDS = (("$ ", "command"), (DOTS, "dots"), ("@@", "place"), ("-", "old"), ("+", "new"))
BROWSERS = (
    os.environ.get("BROWSER", ""), "google-chrome", "chromium", "chrome", "msedge",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)  # fmt: skip


def excerpt(output: str, command: str, *wanted: str) -> str:
    """What a command printed, without the paragraphs that mention none of `wanted`."""
    text = output.partition(f"$ {command}\n")[2].partition("\n\n$ ")[0]
    parts = re.split(r"\n\n|\n(?=@@)", text)
    kept = "\n\n".join(p if any(w in p for w in wanted) else DOTS for p in parts)
    return f"$ {command}\n" + re.sub(rf"\n*({DOTS}\n*)+", f"\n{DOTS}\n", f"\n{kept}\n").strip("\n")


def draw(lines: list[str], picture: Path) -> None:
    def tag(line: str) -> str:
        kind = next((kind for start, kind in KINDS if line.startswith(start)), "")
        return f'<span class="{kind}">{escape(line)}</span>'

    page = (
        f"<!doctype html><meta charset=utf-8><style>{STYLE}</style><main>"
        f"<header>python demo/demo.py</header><pre>{'\n'.join(map(tag, lines))}</pre></main>"
    )
    height = TITLE + 2 * PADDING + LINE * len(lines) + 1
    browser = next(filter(None, map(shutil.which, filter(None, BROWSERS))), None)
    if browser is None:
        sys.exit("No browser found. Put the path of Chrome, Chromium or Edge in BROWSER.")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        source = Path(folder) / "picture.html"
        source.write_text(page, encoding="utf-8")
        command = [browser, "--headless=new", "--hide-scrollbars", "--force-device-scale-factor=2",
                   "--default-background-color=00000000", f"--window-size={WIDTH},{height}",
                   f"--user-data-dir={folder}/profile", f"--screenshot={picture}",
                   source.as_uri()]  # fmt: skip
        subprocess.run(command, check=True, capture_output=True, timeout=60)


def main() -> None:
    output = subprocess.run(
        [sys.executable, str(HERE / "demo.py")], env=os.environ | {"PYTHONIOENCODING": "utf-8"},
        check=True, stdout=subprocess.PIPE, encoding="utf-8",
    ).stdout  # fmt: skip
    result = next(line for line in output.splitlines() if line.startswith("The provider received"))
    lines = "\n\n".join((
        excerpt(output, "git show", "def charge("),
        excerpt(output, "probation status", "shop:subtotal\n", "shop:charge\n"),
        excerpt(output, "probation diffs", "shop:charge "),
        result,
    )).splitlines()  # fmt: skip
    print("\n".join(lines))
    draw(lines, PICTURE)
    print(f"\nsaved {PICTURE}")


if __name__ == "__main__":
    main()
