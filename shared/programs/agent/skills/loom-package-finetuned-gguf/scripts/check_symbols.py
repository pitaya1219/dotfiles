#!/usr/bin/env python3
"""CPU check: every @symbol referenced in a package's program/*.loom and gen/*.loom files is defined
in the same file or in a file listed under model.json programs (inputs + libraries). This is the
class of error loom-serve/Gufo reports at program compilation, e.g.
    program/llm.loom:13115:20: SYMBOL/002: symbol '@g_bf16_values' is referenced but not defined
Usage:
    check_symbols.py PKG_DIR [--sdk LOOM_ROOT]
PKG_DIR is the extracted package (contains model.json). The check uses the SDK's own toolchain from
the hrx-loom install (LOOM_ROOT, default /tmp/spark-loom/loom; re-execs its venv python when the
running interpreter lacks the `loom` package):
  1. loom-link --mode=merge of every program entry (inputs merged jointly, libraries as --library)
     to bytecode -- the same parse+verify+symbol-resolution pass the serving host runs; any
     diagnostic fails the check;
  2. the SDK Python parser (loom.format.text.parser) builds each program/*.loom and gen/*.loom into
     IR and the symbol tables are diffed: references come from op attrs whose declaration marks them
     symbol references (func.call callee, kernel.launch callee, template.apply family, *.def target,
     ...), definitions from the module symbol table (decl-only template families count as defined).
No GPU, no weight data; text programs only."""
import json
import os
import re
import subprocess
import sys
import tempfile


def sdk_layout():
    root = os.environ.get("LOOM_ROOT", "/tmp/spark-loom/loom")
    argv = sys.argv[1:]
    if "--sdk" in argv:
        root = argv[argv.index("--sdk") + 1]
    py = link = None
    for d in (os.path.join(root, ".venv", "bin"), os.path.join(root, ".tools", "bin")):
        if py is None and os.path.exists(os.path.join(d, "python")):
            py = os.path.join(d, "python")
        if link is None and os.path.exists(os.path.join(d, "loom-link")):
            link = os.path.join(d, "loom-link")
    return root, py, link


def reexec_with_sdk_python():
    import importlib.util
    if importlib.util.find_spec("loom") is not None:
        return
    _, py, _ = sdk_layout()
    if py is None:
        sys.exit("check_symbols.py: no hrx-loom SDK found (set LOOM_ROOT); cannot parse .loom with the SDK")
    os.execv(py, [py, os.path.abspath(__file__)] + sys.argv[1:])


def load_op_declarations():
    import pkgutil
    import importlib
    import loom.dialect
    import loom.target
    from loom.builtin_types import ALL_BUILTIN_TYPES
    ops, types = [], list(ALL_BUILTIN_TYPES)
    seen = set()
    for base in (loom.dialect, loom.target):
        for m in pkgutil.walk_packages(base.__path__, base.__name__ + "."):
            if m.name in seen:
                continue
            seen.add(m.name)
            try:
                mod = importlib.import_module(m.name)
            except Exception:
                continue
            for attr in dir(mod):
                if re.fullmatch(r"ALL_\w*OPS", attr):
                    ops += list(getattr(mod, attr))
                elif re.fullmatch(r"ALL_\w*TYPES", attr):
                    types += list(getattr(mod, attr))
    return ops, types


def iter_ops(module):
    from loom.ir import Block
    body = module.body
    stack = [body] if isinstance(body, Block) else list(body.blocks)
    while stack:
        b = stack.pop()
        for op in b.ops:
            yield op
            for r in op.regions:
                stack.extend(r.blocks)


def symbol_tables(parser, opdecl, path):
    """Return (defined, declared, template_declared, references{name: op names}) for one .loom file.
    `declared` holds func.decl symbols (host imports / library externs); they satisfy references in
    the same file, while definitions anywhere in the loaded program set satisfy them too."""
    from loom.ir import SymbolKind
    with open(path, encoding="utf-8") as f:
        mod = parser.parse(f.read(), path)
    defined, decls, tmpl_decl, refs = set(), set(), set(), {}
    for s in mod.symbols:
        if s.kind == SymbolKind.TEMPLATE_DECL:
            tmpl_decl.add(s.name)
        elif s.kind == SymbolKind.FUNC_DECL:
            decls.add(s.name)
        elif s.kind != SymbolKind.NONE:
            defined.add(s.name)
    for op in iter_ops(mod):
        decl = opdecl.get(op.name)
        if decl is None:
            continue
        for a in decl.attrs:
            if a.symbol_ref is None:
                continue
            v = op.attributes.get(a.name)
            for x in (v if isinstance(v, (list, tuple)) else [v]):
                if isinstance(x, str) and x:
                    refs.setdefault(x, set()).add(op.name)
    return defined, decls, tmpl_decl, refs


def model_program_entries(pkg):
    with open(os.path.join(pkg, "model.json"), encoding="utf-8") as f:
        model = json.load(f)
    entries = {}
    for name, entry in model.get("programs", {}).items():
        files = {"inputs": [], "libraries": []}
        for role in files:
            for item in entry.get(role, []):
                files[role].append(item["path"] if isinstance(item, dict) else item)
        entries[name] = files
    return entries


def check_with_sdk_parser(pkg, entries):
    from loom.format.text.parser import Parser
    ops, types = load_op_declarations()
    opdecl = {o.name: o for o in ops}
    parser = Parser()
    parser.register_ops(ops)
    parser.register_types(types)

    loaded = {}
    for name, files in entries.items():
        for rel in files["inputs"] + files["libraries"]:
            loaded[rel] = symbol_tables(parser, opdecl, os.path.join(pkg, rel))
    loaded_defs, loaded_tmpl = set(), set()
    for defined, _, tmpl, _ in loaded.values():
        loaded_defs |= defined
        loaded_tmpl |= tmpl

    targets = set(loaded)
    for sub in ("program", "gen"):
        for dp, _, fs in os.walk(os.path.join(pkg, sub)):
            for f in fs:
                if f.endswith(".loom"):
                    targets.add(os.path.relpath(os.path.join(dp, f), pkg))
    bad = 0
    for rel in sorted(targets):
        if rel in loaded:
            defined, decls, tmpl, refs = loaded[rel]
        else:
            defined, decls, tmpl, refs = symbol_tables(parser, opdecl, os.path.join(pkg, rel))
        ok = defined | decls | tmpl | loaded_defs | loaded_tmpl
        missing = sorted(set(refs) - ok)
        for name in missing:
            ops_used = ", ".join(sorted(refs[name]))
            print(f"UNDEFINED: {rel}: '@{name}' referenced ({ops_used}) but not defined in the file or any model.json program file")
            bad += 1
        state = f"{len(missing)} undefined" if missing else f"{len(defined)} defined, {len(refs)} referenced, all resolved"
        print(f"  {rel}: {state}")
    return bad


def check_with_native_link(pkg, entries, link):
    bad = 0
    with tempfile.TemporaryDirectory(prefix="loom-symbol-check-") as td:
        for name, files in entries.items():
            cmd = [link, "--mode=merge", "--from=text", "--to=bc",
                   "--output=" + os.path.join(td, name + ".loombc")]
            cmd += [os.path.join(pkg, p) for p in files["inputs"]]
            for lib in files["libraries"]:
                cmd += ["--library=" + os.path.join(pkg, lib)]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0 or "error" in (r.stderr + r.stdout):
                bad += 1
                print(f"LINK FAIL: program entry '{name}':")
                print((r.stderr + r.stdout).strip()[:4000])
            else:
                print(f"  link ok: program entry '{name}' ({len(files['inputs'])} inputs, {len(files['libraries'])} libraries)")
    return bad


def main():
    pkg = None
    skip = False
    for a in sys.argv[1:]:
        if skip:
            skip = False
        elif a == "--sdk":
            skip = True
        elif not a.startswith("--") and pkg is None:
            pkg = a
    reexec_with_sdk_python()
    if pkg is None:
        sys.exit(__doc__)
    pkg = os.path.abspath(pkg)
    entries = model_program_entries(pkg)
    if not entries:
        sys.exit(f"{pkg}/model.json lists no programs")
    root, _, link = sdk_layout()
    print(f"check_symbols.py on {pkg} (sdk root {root})")
    bad = check_with_sdk_parser(pkg, entries)
    if link:
        bad += check_with_native_link(pkg, entries, link)
    else:
        print("loom-link not found under the SDK; skipped the native link pass")
    print(f"{pkg}: {'FAIL' if bad else 'OK'} ({bad} problem(s))")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
