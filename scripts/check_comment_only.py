#!/usr/bin/env python3
"""Check that changes since a baseline snapshot are comment/docstring-only.

Usage: python scripts/check_comment_only.py --base /tmp/base --backend be --frontend fe

Python (app/**/*.py): ast.dump of base vs current with module/class/function docstrings
removed, EXCEPT for functions decorated with mcp.tool (docstring must stay identical).
In app/main.py and app/api/*.py the OpenAPI metadata kwargs (summary, description, ...)
of calls are also ignored. Adding/removing files in app/ fails.
TS/JS (src/**/*.ts|js and sw.js): printer output with comments removed must match.
Exit 0 if only comments changed, 1 otherwise.
"""
from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
import tempfile
from pathlib import Path

OPENAPI_KWARGS = {
    "summary", "description", "response_description", "responses", "tags",
    "openapi_tags", "title", "version", "contact", "license_info",
}
DOC_NODES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
FN_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


def is_mcp_tool(fn) -> bool:
    for d in fn.decorator_list:
        t = d.func if isinstance(d, ast.Call) else d
        if isinstance(t, ast.Attribute) and t.attr == "tool":
            return True
    return False


class Normalizer(ast.NodeTransformer):
    def __init__(self, strip_kwargs: bool):
        self.strip_kwargs = strip_kwargs

    def _strip_doc(self, node):
        if isinstance(node, FN_NODES) and is_mcp_tool(node):
            return
        body = node.body
        if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            node.body = body[1:] or [ast.Pass()]

    def visit(self, node):
        if isinstance(node, DOC_NODES):
            self._strip_doc(node)
        if self.strip_kwargs and isinstance(node, ast.Call):
            node.keywords = [k for k in node.keywords if k.arg not in OPENAPI_KWARGS]
        return self._visit_children(node)

    def _visit_children(self, node):
        for field, old in ast.iter_fields(node):
            if isinstance(old, list):
                new = []
                for v in old:
                    if isinstance(v, ast.AST):
                        v = self.visit(v)
                        if v is None:
                            continue
                    new.append(v)
                old[:] = new
            elif isinstance(old, ast.AST):
                setattr(node, field, self.visit(old))
        return node


def normalized(path: Path, strip_kwargs: bool):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return Normalizer(strip_kwargs).visit(tree)


def first_diff(a, b, path="module"):
    """Return (lineno, description) of the first differing node, or None."""
    if type(a) is not type(b):
        return getattr(b, "lineno", getattr(a, "lineno", 0)), f"{path}: {type(a).__name__} -> {type(b).__name__}"
    if isinstance(a, ast.AST):
        for f in a._fields:
            r = first_diff(getattr(a, f, None), getattr(b, f, None), f"{path}.{type(a).__name__}.{f}")
            if r:
                return (r[0] or getattr(b, "lineno", 0)), r[1]
        return None
    if isinstance(a, list):
        for i in range(max(len(a), len(b))):
            if i >= len(a) or i >= len(b):
                x = (b if i < len(b) else a)[i]
                return getattr(x, "lineno", 0), f"{path}: list length {len(a)} -> {len(b)}"
            r = first_diff(a[i], b[i], f"{path}[{i}]")
            if r:
                return r
        return None
    if a != b:
        return 0, f"{path}: {a!r} -> {b!r}"
    return None


def py_files(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*.py") if "__pycache__" not in p.parts}


def check_python(base_app: Path, cur_app: Path):
    changed, errors = [], []
    bf, cf = py_files(base_app), py_files(cur_app)
    for rel in sorted(cf - bf):
        errors.append(f"app/{rel}: archivo agregado (no permitido)")
    for rel in sorted(bf - cf):
        errors.append(f"app/{rel}: archivo eliminado (no permitido)")
    for rel in sorted(bf & cf):
        bp, cp = base_app / rel, cur_app / rel
        if bp.read_bytes() == cp.read_bytes():
            continue
        strip = rel == "main.py" or rel.startswith("api/")
        try:
            a, b = normalized(bp, strip), normalized(cp, strip)
        except SyntaxError as e:
            errors.append(f"app/{rel}: error de sintaxis: {e}")
            continue
        if ast.dump(a) == ast.dump(b):
            changed.append(f"app/{rel}")
        else:
            d = first_diff(a, b)
            errors.append(f"app/{rel}:{d[0] if d else '?'}: primer nodo distinto: {d[1] if d else ''}")
    return changed, errors


def check_ts(base: Path, backend_dummy, fe: Path, scripts: Path):
    changed, errors = [], []
    pairs = []
    exts = {".ts", ".tsx", ".js", ".mjs"}
    bsrc, csrc = base / "src", fe / "src"
    rels = set()
    for root in (bsrc, csrc):
        if root.exists():
            rels |= {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and p.suffix in exts}
    for rel in sorted(rels):
        b, c = bsrc / rel, csrc / rel
        pairs.append({"rel": f"src/{rel}", "base": str(b) if b.exists() else None,
                      "cur": str(c) if c.exists() else None})
    bsw, csw = base / "sw.js", fe / "public" / "sw.js"
    if bsw.exists() or csw.exists():
        pairs.append({"rel": "sw.js", "base": str(bsw) if bsw.exists() else None,
                      "cur": str(csw) if csw.exists() else None})
    tsdir = (fe / "node_modules").resolve()
    if not (tsdir / "typescript").exists():
        return changed, ["typescript no encontrado en " + str(tsdir)]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(pairs, f)
        pf = f.name
    r = subprocess.run(["node", str(scripts / "check_comment_only.mjs"), str(tsdir), pf],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return changed, ["node falló: " + r.stderr.strip()[:500]]
    for res in json.loads(r.stdout):
        s = res["status"]
        if s == "comments":
            changed.append(res["rel"])
        elif s == "missing":
            errors.append(f"{res['rel']}: archivo agregado o eliminado (no permitido)")
        elif s == "diff":
            errors.append(f"{res['rel']}:{res['line']}: primer nodo distinto:\n    base: {res['base'].strip()}\n    actual: {res['cur'].strip()}")
    return changed, errors


def pick(root: Path, names):
    for n in names:
        if (root / n).is_dir():
            return root / n
    return root / names[0]


def main() -> int:
    here = Path(__file__).resolve().parent
    root = here.parent
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default="/tmp/base")
    ap.add_argument("--backend", default=None)
    ap.add_argument("--frontend", default=None)
    a = ap.parse_args()
    be = Path(a.backend) if a.backend else pick(root, ["backend", "be"])
    fe = Path(a.frontend) if a.frontend else pick(root, ["frontend", "fe"])
    if not be.is_absolute() and not be.exists():
        be = root / be
    if not fe.is_absolute() and not fe.exists():
        fe = root / fe
    base = Path(a.base)
    ch1, er1 = check_python(base / "app", be / "app")
    ch2, er2 = check_ts(base, None, fe, here)
    for c in ch1 + ch2:
        print(f"{c}: solo comentarios: OK")
    for e in er1 + er2:
        print(f"FALLA {e}")
    if er1 or er2:
        return 1
    print(f"OK: {len(ch1) + len(ch2)} archivos cambiados, todos solo comentarios")
    return 0


if __name__ == "__main__":
    sys.exit(main())
