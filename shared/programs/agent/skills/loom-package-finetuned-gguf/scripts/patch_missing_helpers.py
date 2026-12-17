#!/usr/bin/env python3
"""Post-build fix for generated program/llm.loom: insert the starter's value-helper definitions
(@g_<fmt>_values and friends) for every helper the generated program calls but does not define.

Root cause this patches: gen_llm.py emits COMMON helpers conditionally -- F32/F16/BF16 values helpers
only when the format appears in USED_MV/USED_GEMM (matrices) or, for BF16, in a safetensors source
(gen_llm.py ~line 8541-8546 and ~8463). A GGUF whose token_embd.weight (or tied head) is BF16/F16/F32
calls @g_<fmt>_values from g_embed / the head matvecs without any BF16 matrix being used, so the helper
is never emitted and the serving host fails program compilation with SYMBOL/002
("symbol '@g_bf16_values' is referenced but not defined"). The upstream generator fix is to add
`or EFMT == "<fmt>" or head_fmt == "<fmt>"` to those three conditions (EFMT = fmt_of("token_embd.weight"),
head_fmt = fmt_of("output.weight" or "token_embd.weight")); the starter lives in the loom plugin cache
and is not ours to edit, so this script applies the same emission to the generated file.

The helper text is taken verbatim from the starter's gen_llm.py module-level string constants (parsed
with ast, not regex), so the inserted block is byte-identical to what the fixed generator emits.
Usage:
    patch_missing_helpers.py pkg/program/llm.loom [--starter DIR]
DIR defaults to $SKILL/skills/loom-port-llm/starter. Exits 2 if a referenced symbol has no helper block
in the starter (then check_symbols.py is the gate -- do not hand-edit). Standard library only."""
import ast
import os
import re
import sys

DEF_LINE_RE = re.compile(r"^(?:low\.)?(?:func|kernel|command|template)\.def\b")
DECL_LINE_RE = re.compile(r"^\w[\w.]*\.decl\b")
TARGET_DEF_RE = re.compile(r"^[\w.]+\.target(?:<[^>]*>)?\s+@(\w+)")
REF_RES = [
    re.compile(r"func\.call\s+@(\w+)\s*\("),
    re.compile(r"kernel\.launch\s+@(\w+)\s*\["),
    re.compile(r"template\.apply<\s*@(\w+)\s*>"),
    re.compile(r"target(?:<[^>]*>)?\(\s*@(\w+)\s*\)"),
]
FIRST_KERNEL_DEF_RE = re.compile(r"^kernel\.def\b", re.M)


def defined_symbols(text):
    """Symbol names a file defines or declares: .def lines (skipping target(@...)/export("...") /
    template.def<@...> prefixes), .decl lines, and `<arch>.target<...> @name` target definitions."""
    out = set()
    for line in text.splitlines():
        m = TARGET_DEF_RE.match(line)
        if m:
            out.add(m.group(1))
            continue
        if DECL_LINE_RE.match(line):
            m = re.search(r"@(\w+)", line)
            if m:
                out.add(m.group(1))
            continue
        if not DEF_LINE_RE.match(line):
            continue
        line = re.sub(r"target(?:<[^>]*>)?\(\s*@\w+\s*\)", "", line)
        line = re.sub(r'export\("[^"]*"\)', "", line)
        line = re.sub(r"template\.def<[^>]*>", "template.def", line)
        m = re.search(r"@(\w+)", line)
        if m:
            out.add(m.group(1))
    return out


def starter_helper_blocks(starter_dir):
    """Map defined symbol name -> helper block text, from gen_llm.py's module-level string constants."""
    path = os.path.join(starter_dir, "gen_llm.py")
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    blocks = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            text = node.value.value
            for m in re.finditer(r"func\.def\s+(?:\w+\s+)*@(\w+)\s*\(", text):
                blocks.setdefault(m.group(1), text)
    return blocks


def main():
    args = sys.argv[1:]
    loom = None
    starter = None
    i = 0
    while i < len(args):
        if args[i] == "--starter":
            starter = args[i + 1]
            i += 2
        elif not args[i].startswith("--") and loom is None:
            loom = args[i]
            i += 1
        else:
            i += 1
    if loom is None:
        sys.exit(__doc__)
    if starter is None:
        skill = os.environ.get("SKILL")
        starter = os.path.join(skill, "skills/loom-port-llm/starter") if skill else None
    if starter is None or not os.path.isdir(starter):
        sys.exit("patch_missing_helpers.py: pass --starter <loom-port-llm/starter dir> or set SKILL")

    with open(loom, encoding="utf-8") as f:
        text = f.read()
    defined = defined_symbols(text)
    referenced = set()
    for rx in REF_RES:
        referenced |= set(rx.findall(text))
    missing = sorted(referenced - defined)
    if not missing:
        print(f"{loom}: all {len(referenced)} referenced symbols are defined; nothing to patch")
        return
    blocks = starter_helper_blocks(starter)
    insert = []
    unhandled = []
    for name in missing:
        if name in blocks:
            insert.append((name, blocks[name]))
        else:
            unhandled.append(name)
    if unhandled:
        print(f"{loom}: referenced but not defined, and no helper block in {starter}: "
              + ", ".join("@" + n for n in unhandled))
        print("run check_symbols.py for the full list; do not hand-edit the program")
        sys.exit(2)
    m = FIRST_KERNEL_DEF_RE.search(text)
    at = m.start() if m else len(text)
    for name, block in insert:
        text = text[:at] + block.lstrip("\n") + "\n" + text[at:]
        at += len(block) + 1
        print(f"{loom}: inserted @{name} helper from {os.path.join(starter, 'gen_llm.py')}")
    with open(loom, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"{loom}: patched {len(insert)} missing helper(s); re-run check_symbols.py")


if __name__ == "__main__":
    main()
