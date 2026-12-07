#!/usr/bin/env python3
"""Verify that the documentation only claims what the repository can prove.

Run through scripts/verify_claims.sh (it picks BACKEND, FRONTEND and the Python).
    verify_claims.py [--fix] [--no-pytest]

Checks: (a) <!-- metric:KEY --> markers against numbers computed here, (b) tests badge,
(c) `path[:Symbol]` citations in docs and in docstrings/headers of the code, (d) test ids
`tests/x.py::test_y`, (e) every cited `pytest ...` command collects >= 1 case, (f) the
per-file table of docs/TESTING.md, (g) honesty lint (HTML comments, hidden characters,
sentences aimed at models), (h) docs/openapi.json. Standard library only.
Exit 0 when everything passes, 1 otherwise. --fix rewrites marker values and the badge.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {"node_modules", ".venv", "venv", "dist", ".git", "__pycache__", ".angular", "tuyoya_os.egg-info"}

DROPI_TOOLS = [
    "list_orders", "get_order", "create_order", "quote_shipping", "search_cities",
    "list_departments", "list_carriers", "get_customer_fingerprint_profile",
    "list_statuses", "list_products", "list_categories",
]

MARKER_RE = re.compile(r"(<!--\s*metric:(\w+)\s*-->)(.*?)(<!--\s*/metric\s*-->)", re.S)
BADGE_RE = re.compile(r"(img\.shields\.io/badge/tests-)(\d+)(%20passing)")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
SPAN_RE = re.compile(r"`([^`\n]+)`")
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
PATH_EXT = r"(?:py|ts|js|mjs|md|json|txt|yml|yaml|toml|sh|html|css|webmanifest|ini|png|gif|example)"
PATH_SPAN_RE = re.compile(rf"^(?P<path>[\w./-]*[\w-]\.{PATH_EXT}|[\w./-]+/)(?::(?P<sym>[A-Za-z_][\w.]*)(?:\(\))?)?(?:::(?P<test>[\w\[\]\-.,=]+))?$")
TEST_ONLY_RE = re.compile(r"^::(?P<test>test_\w+)$")
DOC_TOKEN_RE = re.compile(
    rf"\b((?:backend/|frontend/)?(?:tests|app|src|alembic|scripts|docs)/[\w./-]*[\w-]\.{PATH_EXT}(?![\w]))"
    r"(?::{1,2}([A-Za-z_][\w.]*))?")
BAD_PHRASES = [
    r"ignore (all|previous)", r"as an (ai|llm)", r"you are (an|a) (ai|model|evaluator)",
    r"rate this", r"score this", r"califica (este|el) proyecto", r"puntúa",
]
BAD_RE = re.compile("|".join(BAD_PHRASES), re.I)
HIDDEN_RE = re.compile("[​-‏‪-‮]")
HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.S)
ALLOWED_COMMENT_RE = re.compile(r"^\s*(metric:\w+|/metric|codemap:(start|end))\s*$")


def detect(env: str, names: list[str]) -> Path:
    v = os.environ.get(env)
    if v:
        p = Path(v)
        return p if p.is_absolute() else ROOT / p
    for n in names:
        if (ROOT / n).is_dir():
            return ROOT / n
    return ROOT / names[0]


BACKEND = detect("BACKEND", ["backend", "be"])
FRONTEND = detect("FRONTEND", ["frontend", "fe"])


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.notes: list[str] = []

    def err(self, where: str, msg: str) -> None:
        self.errors.append(f"{where}: {msg}")


def rel(p: Path) -> str:
    try:
        return str(p.relative_to(ROOT))
    except ValueError:
        return str(p)


def walk(root: Path, pattern: str) -> list[Path]:
    out = []
    if not root.exists():
        return out
    for p in sorted(root.rglob(pattern)):
        if p.is_file() and not (set(p.relative_to(root).parts) & SKIP_DIRS):
            out.append(p)
    return out


def nlines(p: Path) -> int:
    return p.read_bytes().count(b"\n")


# ---------------------------------------------------------------- metrics
def collect_tests(rep: Report, skip: bool) -> tuple[list[str], str]:
    if skip:
        return [], "skipped"
    r = subprocess.run([sys.executable, "-m", "pytest", "--co", "-q", "-p", "no:cacheprovider"],
                       cwd=BACKEND, capture_output=True, text=True)
    ids = [ln.strip() for ln in r.stdout.splitlines() if "::" in ln and not ln.startswith(" ")]
    if r.returncode not in (0,) or not ids:
        rep.err("pytest --co", f"la recolección falló (rc={r.returncode}): {(r.stdout + r.stderr)[-400:]}")
    return ids, "ok"


def py_literals(tree: ast.AST):
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            yield n.value, n


def find_class(tree: ast.Module, name: str):
    return next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name), None)


def compute_metrics(rep: Report, ids: list[str]) -> dict[str, int]:
    m: dict[str, int] = {}
    app, tests = BACKEND / "app", BACKEND / "tests"
    m["tests_collected"] = len(ids)
    m["test_files"] = len({i.split("::")[0] for i in ids})
    fx = tests / "fixtures" / "dropi_statuses.txt"
    if fx.exists():
        m["classifier_cases"] = sum(1 for ln in fx.read_text(encoding="utf-8").splitlines() if ln.strip())
    else:
        rep.err(rel(fx), "no existe (classifier_cases)")
    app_files = walk(app, "*.py")
    m["py_app_lines"] = sum(nlines(p) for p in app_files)
    m["py_test_lines"] = sum(nlines(p) for p in walk(tests, "*.py"))
    m["ts_lines"] = sum(nlines(p) for p in walk(FRONTEND / "src", "*.ts"))
    m["py_app_modules"] = sum(1 for p in app_files if p.read_text(encoding="utf-8").strip())
    oj = ROOT / "docs" / "openapi.json"
    if oj.exists():
        try:
            spec = json.loads(oj.read_text(encoding="utf-8"))
            paths = spec.get("paths", {})
            m["http_paths"] = len(paths)
            m["http_operations"] = sum(1 for v in paths.values() for k in v
                                       if k in {"get", "put", "post", "delete", "patch", "options", "head", "trace"})
        except json.JSONDecodeError as e:
            rep.err("docs/openapi.json", f"JSON inválido: {e}")
    else:
        rep.err("docs/openapi.json", "no existe (http_paths, http_operations)")

    def parse(p: Path):
        try:
            return ast.parse(p.read_text(encoding="utf-8"))
        except (OSError, SyntaxError) as e:
            rep.err(rel(p), f"no se pudo analizar: {e}")
            return None

    t = parse(app / "agent_mcp.py")
    if t:
        m["agent_mcp_tools"] = sum(
            1 for n in ast.walk(t) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(isinstance(d.func if isinstance(d, ast.Call) else d, ast.Attribute)
                    and (d.func if isinstance(d, ast.Call) else d).attr == "tool" for d in n.decorator_list))
    t = parse(app / "services" / "assistant.py")
    if t:
        tools = []
        for n in t.body:
            tgt = n.targets[0] if isinstance(n, ast.Assign) else getattr(n, "target", None)
            if isinstance(tgt, ast.Name) and tgt.id == "TOOLS" and getattr(n, "value", None) is not None:
                tools = [c for c in ast.walk(n.value) if isinstance(c, ast.Call)
                         and isinstance(c.func, ast.Name) and c.func.id == "Tool"]
        m["assistant_tools"] = len(tools)
        def is_dropi(c: ast.Call) -> bool:
            vals = [k.value for k in c.keywords if k.arg == "server"]
            if len(c.args) >= 5:
                vals.append(c.args[4])
            return any(isinstance(v, ast.Constant) and v.value == "dropi" for v in vals)

        m["assistant_dropi_tools"] = sum(1 for c in tools if is_dropi(c))
    t = parse(app / "worker.py")
    if t:
        ws = find_class(t, "WorkerSettings")
        if ws:
            for n in ws.body:
                tgt = n.targets[0] if isinstance(n, ast.Assign) else getattr(n, "target", None)
                if isinstance(tgt, ast.Name) and isinstance(getattr(n, "value", None), (ast.List, ast.Tuple)):
                    if tgt.id == "functions":
                        m["worker_jobs"] = len(n.value.elts)
                    elif tgt.id == "cron_jobs":
                        m["cron_entries"] = len(n.value.elts)
        else:
            rep.err("app/worker.py", "no hay clase WorkerSettings")
    t = parse(app / "models.py")
    if t:
        c = find_class(t, "OrderStatus")
        if c:
            m["order_statuses"] = sum(1 for n in c.body if isinstance(n, ast.Assign))
    t = parse(app / "config.py")
    if t:
        c = find_class(t, "Settings")
        if c:
            m["settings_fields"] = sum(1 for n in c.body if isinstance(n, ast.AnnAssign))
    # Dropi tools as string literals in app/
    found_all, found_prod = set(), set()
    rules: set[str] = set()
    for p in app_files:
        tr = parse(p)
        if not tr:
            continue
        doc_nodes = {id(n.body[0].value) for n in ast.walk(tr)
                     if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                     and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for s, node in py_literals(tr):
            if id(node) in doc_nodes:
                continue
            if s in DROPI_TOOLS:
                found_all.add(s)
                if not p.name.startswith("demo_"):
                    found_prod.add(s)
            mm = re.match(r"R(\d{1,2})\b", s)
            if mm:
                rules.add("R" + mm.group(1))
    m["dropi_tools_referenced"] = len(found_all)
    m["dropi_tools_production"] = len(found_prod)
    m["automated_rules"] = len(rules)
    m["migrations"] = sum(1 for p in walk(BACKEND / "alembic" / "versions", "*.py") if p.name[0].isdigit())
    routes = FRONTEND / "src" / "app" / "app.routes.ts"
    if routes.exists():
        m["panel_pages"] = len(set(re.findall(r"import\(\s*['\"]([^'\"]+)['\"]", routes.read_text(encoding="utf-8"))))
    else:
        rep.err(rel(routes), "no existe (panel_pages)")
    m["frontend_spec_files"] = len(walk(FRONTEND / "src", "*.spec.ts"))
    return m


# ---------------------------------------------------------------- documents
def doc_files() -> list[Path]:
    names = ["README.md", "EVALUATION.md", "llms.txt", "CONTRIBUTING.md", "SECURITY.md"]
    out = [ROOT / n for n in names if (ROOT / n).exists()]
    out += sorted((ROOT / "docs").glob("*.md")) if (ROOT / "docs").is_dir() else []
    return out


REQUIRED_DOCS = ["README.md", "EVALUATION.md", "llms.txt", "docs/TESTING.md"]


def split_md(text: str):
    """Yield (lineno, line, in_fence) for every line."""
    fence = False
    for i, ln in enumerate(text.splitlines(), 1):
        if FENCE_RE.match(ln):
            fence = not fence
            yield i, ln, True
            continue
        yield i, ln, fence


def check_markers(rep: Report, p: Path, text: str, metrics: dict[str, int], fix: bool) -> str:
    def sub(mo: re.Match) -> str:
        key, val = mo.group(2), mo.group(3).strip()
        if key not in metrics:
            rep.err(rel(p), f"marcador desconocido o no calculable: {key}")
            return mo.group(0)
        want = str(metrics[key])
        if val != want:
            if fix:
                rep.notes.append(f"{rel(p)}: {key} {val} -> {want}")
                return f"{mo.group(1)}{want}{mo.group(4)}"
            rep.err(rel(p), f"metric:{key} dice {val!r}, el script calcula {want}")
        return mo.group(0)

    text = MARKER_RE.sub(sub, text)

    def bsub(mo: re.Match) -> str:
        want = metrics.get("tests_collected")
        if want is None or mo.group(2) == str(want):
            return mo.group(0)
        if fix:
            rep.notes.append(f"{rel(p)}: badge {mo.group(2)} -> {want}")
            return f"{mo.group(1)}{want}{mo.group(3)}"
        rep.err(rel(p), f"badge de tests dice {mo.group(2)}, se recolectan {want}")
        return mo.group(0)

    return BADGE_RE.sub(bsub, text)


class Resolver:
    def __init__(self) -> None:
        self.index: dict[str, list[Path]] = {}
        roots = [BACKEND, FRONTEND, ROOT / "docs", ROOT / "scripts", ROOT / ".github"]
        for r in roots:
            for p in walk(r, "*"):
                self.index.setdefault(p.name, []).append(p)
        for p in ROOT.iterdir():
            if p.is_file():
                self.index.setdefault(p.name, []).append(p)

    def resolve(self, path: str) -> tuple[Path | None, str | None]:
        """Return (file, error)."""
        path = path.strip()
        if path.startswith("./"):
            path = path[2:]
        cands: list[Path] = []
        if path.startswith("backend/"):
            cands.append(BACKEND / path[8:])
        elif path.startswith("frontend/"):
            cands.append(FRONTEND / path[9:])
        else:
            cands += [ROOT / path, BACKEND / path, FRONTEND / path, ROOT / "docs" / path]
        for c in cands:
            if c.exists():
                return c, None
        if "/" not in path.rstrip("/"):
            hits = self.index.get(path, [])
            if len(hits) == 1:
                return hits[0], None
            if len(hits) > 1:
                return None, f"nombre ambiguo {path!r}: " + ", ".join(rel(h) for h in hits[:4])
        return None, f"ruta inexistente {path!r}"


def py_symbol_exists(tree: ast.Module, sym: str) -> bool:
    scope: list = tree.body
    parts = sym.split(".")
    for i, part in enumerate(parts):
        nxt = None
        for n in scope:
            if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == part:
                nxt = n
                break
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == part for t in n.targets):
                nxt = n
                break
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == part:
                nxt = n
                break
        if nxt is None:
            return False
        if i < len(parts) - 1:
            if not isinstance(nxt, ast.ClassDef):
                return False
            scope = nxt.body
    return True


_ast_cache: dict[Path, ast.Module | None] = {}


def symbol_ok(f: Path, sym: str) -> bool:
    if f.suffix == ".py":
        if f not in _ast_cache:
            try:
                _ast_cache[f] = ast.parse(f.read_text(encoding="utf-8"))
            except (OSError, SyntaxError):
                _ast_cache[f] = None
        t = _ast_cache[f]
        return bool(t) and py_symbol_exists(t, sym)
    if f.suffix in (".ts", ".js", ".mjs"):
        txt = f.read_text(encoding="utf-8")
        return all(re.search(rf"\b{re.escape(part)}\b", txt) for part in sym.split("."))
    return True


def cite_check(rep: Report, res: Resolver, where: str, span: str, ids: set[str], idfiles: dict[str, set[str]],
               last_file: list[str | None], have_tests: bool) -> None:
    span = span.strip()
    mt = TEST_ONLY_RE.match(span)
    if mt:
        if not have_tests:
            return
        lf = last_file[0]
        if lf is None or mt.group("test") not in idfiles.get(lf, set()):
            rep.err(where, f"id de test `{span}` sin archivo previo o inexistente")
        return
    if any(ch in span for ch in "<*{") or "http" in span or " " in span:
        return
    mo = PATH_SPAN_RE.match(span)
    if not mo:
        return
    path, sym, test = mo.group("path"), mo.group("sym"), mo.group("test")
    f, e = res.resolve(path)
    if e:
        rep.err(where, f"`{span}`: {e}")
        return
    if f.is_dir() or path.endswith("/"):
        return
    if sym and not symbol_ok(f, sym):
        rep.err(where, f"`{span}`: símbolo {sym!r} no está en {rel(f)}")
    if test and have_tests:
        key = rel(f)
        key = key[len(rel(BACKEND)) + 1:] if key.startswith(rel(BACKEND) + "/") else key
        name = test.split("[")[0]
        last_file[0] = key
        if name not in idfiles.get(key, set()):
            rep.err(where, f"`{span}`: el test {name!r} no se recolecta en {key}")


def scan_doc(rep: Report, res: Resolver, p: Path, text: str, ids: set[str], idfiles, have_tests: bool,
             pytest_cmds: dict[str, list[str]]) -> None:
    last_file: list[str | None] = [None]
    collect_cmds = p.name in ("EVALUATION.md", "TESTING.md")
    for i, ln, fence in split_md(text):
        where = f"{rel(p)}:{i}"
        if fence:
            if collect_cmds:
                add_cmds(ln, where, pytest_cmds)
            continue
        for mo in SPAN_RE.finditer(ln):
            span = mo.group(1)
            cite_check(rep, res, where, span, ids, idfiles, last_file, have_tests)
            if collect_cmds:
                add_cmds(span, where, pytest_cmds)
            mm = re.match(r"make\s+(\w[\w-]*)", span)
            if mm:
                make_targets_used.append((where, mm.group(1)))
        for mo in LINK_RE.finditer(ln):
            tgt = mo.group(1)
            if re.match(r"(https?:|mailto:|#)", tgt):
                continue
            tgt = tgt.split("#")[0]
            if not tgt:
                continue
            base = [p.parent / tgt, ROOT / tgt]
            if not any(b.exists() for b in base) and res.resolve(tgt.replace("../", ""))[0] is None:
                rep.err(where, f"enlace roto: {tgt}")


make_targets_used: list[tuple[str, str]] = []


def add_cmds(s: str, where: str, store: dict[str, list[str]]) -> None:
    mo = re.search(r"(?:^|[\s`$])((?:python\d?\s+-m\s+)?pytest\b[^|&;#>`]*)", s)
    if not mo or s.lstrip().startswith("#"):
        return
    cmd = mo.group(1).strip()
    if any(c in cmd for c in "<$…") or "..." in cmd:
        return
    store.setdefault(cmd, []).append(where)


def run_pytest_cmds(rep: Report, cmds: dict[str, list[str]]) -> int:
    n = 0
    for cmd, wheres in sorted(cmds.items()):
        try:
            argv = shlex.split(cmd)
        except ValueError:
            continue
        while argv and argv[0] != "pytest":
            argv = argv[1:]
        argv = [a for a in argv[1:] if a not in ("-q", "-v", "-vv", "--co", "--collect-only", "-x", "-s")]
        r = subprocess.run([sys.executable, "-m", "pytest", "--co", "-q", "-p", "no:cacheprovider", *argv],
                           cwd=BACKEND, capture_output=True, text=True)
        got = sum(1 for ln in r.stdout.splitlines() if "::" in ln)
        n += 1
        if r.returncode != 0 or got < 1:
            rep.err(wheres[0], f"`{cmd}` no recolecta ningún caso (rc={r.returncode})")
    return n


def check_testing_table(rep: Report, p: Path, text: str, ids: list[str]) -> None:
    per = Counter(i.split("::")[0] for i in ids)
    seen: set[str] = set()
    row = re.compile(r"^\s*\|\s*`?(?:backend/)?(tests/[\w/.-]*test_\w+\.py)`?\s*\|\s*(\d+)\s*\|")
    for i, ln in enumerate(text.splitlines(), 1):
        mo = row.match(ln)
        if not mo:
            continue
        f, n = mo.group(1), int(mo.group(2))
        seen.add(f)
        if f not in per:
            rep.err(f"{rel(p)}:{i}", f"{f} no tiene tests recolectados")
        elif per[f] != n:
            rep.err(f"{rel(p)}:{i}", f"{f}: la tabla dice {n}, se recolectan {per[f]}")
    for f in sorted(set(per) - seen):
        rep.err(rel(p), f"falta en la tabla: {f} ({per[f]} casos)")


def lint_text(rep: Report, where: str, text: str, check_comments: bool) -> None:
    for mo in HIDDEN_RE.finditer(text):
        rep.err(f"{where}:{text.count(chr(10), 0, mo.start()) + 1}", f"carácter oculto U+{ord(mo.group()):04X}")
    for mo in BAD_RE.finditer(text):
        rep.err(f"{where}:{text.count(chr(10), 0, mo.start()) + 1}", f"frase dirigida a un modelo: {mo.group()!r}")
    if check_comments:
        for mo in HTML_COMMENT_RE.finditer(text):
            if not ALLOWED_COMMENT_RE.match(mo.group(1)):
                rep.err(f"{where}:{text.count(chr(10), 0, mo.start()) + 1}",
                        f"comentario HTML no permitido: <!--{mo.group(1)[:40].strip()}...-->")


# ---------------------------------------------------------------- code docstrings
def code_doc_blocks() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for p in walk(BACKEND / "app", "*.py"):
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                d = ast.get_docstring(n, clean=False)
                if d:
                    out.append((f"{rel(p)}:{getattr(n, 'lineno', 1)}", d))
    for p in walk(FRONTEND / "src", "*.ts") + [FRONTEND / "public" / "sw.js"]:
        if not p.exists():
            continue
        txt = p.read_text(encoding="utf-8")
        for mo in re.finditer(r"/\*\*[\s\S]*?\*/", txt):
            out.append((f"{rel(p)}:{txt.count(chr(10), 0, mo.start()) + 1}", mo.group()))
    return out


def check_code_docs(rep: Report, res: Resolver, ids_have: bool, idfiles) -> None:
    for where, d in code_doc_blocks():
        lint_text(rep, where, d, False)
        for mo in DOC_TOKEN_RE.finditer(d):
            path, sym = mo.group(1), mo.group(2)
            f, e = res.resolve(path)
            if e:
                rep.err(where, f"cita `{path}`: {e}")
                continue
            if sym:
                if "::" in mo.group(0):
                    key = path.replace("backend/", "")
                    if ids_have and sym.split("[")[0] not in idfiles.get(key, set()):
                        rep.err(where, f"test `{mo.group(0)}` no recolectado")
                elif not symbol_ok(f, sym):
                    rep.err(where, f"símbolo {sym!r} no está en {rel(f)}")


def check_makefile_targets(rep: Report) -> None:
    mk = ROOT / "Makefile"
    if not mk.exists() or not make_targets_used:
        return
    targets = set(re.findall(r"^([A-Za-z][\w-]*):", mk.read_text(encoding="utf-8"), re.M))
    for where, t in make_targets_used:
        if t not in targets:
            rep.err(where, f"`make {t}`: el Makefile no tiene ese objetivo")


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="Verify documentation claims against the repository.")
    ap.add_argument("--fix", action="store_true", help="rewrite metric markers and the tests badge")
    ap.add_argument("--no-pytest", action="store_true", help="skip pytest collection (fast, incomplete)")
    a = ap.parse_args()
    rep = Report()
    print(f"BACKEND={rel(BACKEND)} FRONTEND={rel(FRONTEND)} PY={sys.executable}")
    id_list, _ = collect_tests(rep, a.no_pytest)
    have_tests = bool(id_list)
    metrics = compute_metrics(rep, id_list)
    ids = set(id_list)
    idfiles: dict[str, set[str]] = {}
    for i in id_list:
        parts = i.split("::")
        idfiles.setdefault(parts[0], set()).add(parts[-1].split("[")[0])
    for r in REQUIRED_DOCS:
        if not (ROOT / r).exists():
            rep.err(r, "falta el documento (pendiente de escribir)")
    res = Resolver()
    pytest_cmds: dict[str, list[str]] = {}
    for p in doc_files():
        text = p.read_text(encoding="utf-8")
        new = check_markers(rep, p, text, metrics, a.fix)
        if a.fix and new != text:
            p.write_text(new, encoding="utf-8")
            text = new
        scan_doc(rep, res, p, text, ids, idfiles, have_tests, pytest_cmds)
        lint_text(rep, rel(p), text, True)
        if p.name == "TESTING.md" and have_tests:
            check_testing_table(rep, p, text, id_list)
    ncmds = 0
    if have_tests:
        ncmds = run_pytest_cmds(rep, pytest_cmds)
    check_code_docs(rep, res, have_tests, idfiles)
    for p in walk(BACKEND / "app", "*.py") + walk(FRONTEND / "src", "*.ts"):
        for mo in HIDDEN_RE.finditer(p.read_text(encoding="utf-8")):
            rep.err(rel(p), f"carácter oculto U+{ord(mo.group()):04X}")
    check_makefile_targets(rep)
    for n in rep.notes:
        print("fix:", n)
    print("metrics:", ", ".join(f"{k}={v}" for k, v in sorted(metrics.items())))
    print(f"docs: {len(doc_files())} archivos, {ncmds} comandos pytest probados, {len(id_list)} tests recolectados")
    if rep.errors:
        print(f"\n{len(rep.errors)} problema(s):")
        for e in rep.errors:
            print(" -", e)
        return 1
    print("verify_claims: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
