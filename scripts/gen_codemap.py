"""Generate the file tree of docs/CODEMAP.md: path, line count and first docstring/header line.

    python scripts/gen_codemap.py --write   rewrite the block between the codemap markers
    python scripts/gen_codemap.py --check   exit 1 if the block is out of date

Python files use the first line of the module docstring; TypeScript and JavaScript files use
the first line of the leading block comment. Paths are printed as in the real repository
(backend/..., frontend/...) even when the workspace folders are called be/ and fe/.
Standard library only.
"""

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODEMAP = ROOT / "docs" / "CODEMAP.md"
START, END = "<!-- codemap:start -->", "<!-- codemap:end -->"


def first_existing(*names: str) -> Path:
    for name in names:
        if (ROOT / name).is_dir():
            return ROOT / name
    raise SystemExit(f"none of {names} found under {ROOT}")


BACKEND = first_existing("backend", "be")
FRONTEND = first_existing("frontend", "fe")


def one_line(paragraph: list[str]) -> str:
    """First sentence of a paragraph, joined on one line and capped at 120 characters."""
    text = " ".join(part.strip() for part in paragraph)
    match = re.search(r"\.(\s|$)", text)
    if match and match.start() > 15:
        text = text[: match.start() + 1]
    return text if len(text) <= 120 else text[:117].rstrip() + "..."


def py_summary(path: Path) -> str:
    if path.stat().st_size == 0:
        return "(empty package marker)"
    doc = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8")))
    if not doc:
        return "(no module docstring)"
    return one_line(doc.strip().split("\n\n")[0].splitlines())


def js_summary(path: Path) -> str:
    text = path.read_text(encoding="utf-8").lstrip()
    match = re.match(r"/\*\*?(.*?)\*/", text, re.S)
    if not match:
        return "(no header comment)"
    lines = [raw.strip().lstrip("*").strip() for raw in match.group(1).splitlines()]
    paragraph: list[str] = []
    for line in lines:
        if line:
            paragraph.append(line)
        elif paragraph:
            break
    return one_line(paragraph) if paragraph else "(no header comment)"


def summary(path: Path) -> str:
    text = py_summary(path) if path.suffix == ".py" else js_summary(path)
    return text.replace("|", "\\|")


def line_count(path: Path) -> int:
    return path.read_bytes().count(b"\n")


def sections() -> list[tuple[str, list[Path], Path, str]]:
    """(heading, files, real-repo prefix source dir, real-repo prefix)."""
    out = []
    app = BACKEND / "app"
    dirs = [app, *sorted(p for p in app.rglob("*") if p.is_dir() and p.name != "__pycache__")]
    for d in dirs:
        files = sorted(d.glob("*.py"))
        if files:
            out.append((d, files, BACKEND, "backend"))
    web = FRONTEND / "src" / "app"
    for d in [web, *sorted(p for p in web.rglob("*") if p.is_dir())]:
        files = sorted(d.glob("*.ts"))
        if files:
            out.append((d, files, FRONTEND, "frontend"))
    sw = FRONTEND / "public" / "sw.js"
    if sw.exists():
        out.append((sw.parent, [sw], FRONTEND, "frontend"))
    return out


def render() -> str:
    lines = [START, ""]
    for directory, files, base, prefix in sections():
        rel = f"{prefix}/{directory.relative_to(base).as_posix()}"
        lines += [f"### `{rel}`", "", "| File | Lines | What it is |", "| --- | ---: | --- |"]
        for f in files:
            name = f"{prefix}/{f.relative_to(base).as_posix()}"
            lines.append(f"| `{name}` | {line_count(f)} | {summary(f)} |")
        lines.append("")
    lines.append(END)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()

    current = CODEMAP.read_text(encoding="utf-8")
    if START not in current or END not in current:
        print(f"{CODEMAP}: codemap markers not found", file=sys.stderr)
        return 1
    head, rest = current.split(START, 1)
    tail = rest.split(END, 1)[1]
    new = head + render() + tail
    if args.write:
        CODEMAP.write_text(new, encoding="utf-8")
        print(f"wrote {CODEMAP.relative_to(ROOT)}")
        return 0
    if new != current:
        print("docs/CODEMAP.md is out of date: run python scripts/gen_codemap.py --write",
              file=sys.stderr)
        return 1
    print("docs/CODEMAP.md: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
