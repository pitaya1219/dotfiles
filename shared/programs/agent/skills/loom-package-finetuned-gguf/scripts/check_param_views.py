#!/usr/bin/env python3
"""CPU check: every GGUF tensor's on-disk byte size matches the view the generated program binds
it with (command.parameter %<scope>, "<name>" : view<Nxi8|x f32> in program/*.loom).
This is the check loom-serve does at load ("weight ... requires N bytes ... but its entry has M"):
a package built for another quant layout fails it. Two modes:
    check_param_views.py MODEL.gguf PROGRAM.loom [PROGRAM.loom ...]   # one GGUF against program file(s)
    check_param_views.py --pkg PKG_DIR                               # every parameter file listed in
        PKG_DIR/model.json (variants.<v>.services.<s>.parameters.<scope>.files, format "gguf": the text
        GGUF under "model", the vision mmproj under "vision", the speculative drafter under "draft")
        against every program/*.loom and gen/*.loom that binds it. One program file may bind
        tensors of several parameter files at once (a drafted package's program/llm.loom binds the
        model GGUF and the drafter GGUF), so each binding is assigned to every parameter file that
        contains its tensor name; every tensor of every parameter file must be bound with a
        matching size, except the draft scope's UNBOUND_OK (the DSpark confidence head, read only
        with --spec-draft-p-min > 0).
Uses the gguf package when importable (exact n_bytes), else parses the header with struct.
Standard library only otherwise; no GPU, no tensor data read."""
import glob
import json
import os
import re
import sys

VIEW_RE = re.compile(r'command\.parameter\s+(%\w+),\s*"([^"]+)"\s*:\s*view<(\d+)x(i8|f32|bf16|f16)>')
VIEW_BYTES = {"i8": 1, "f32": 4, "bf16": 2, "f16": 2}
# Drafter tensors no program binds, by design: the DSpark confidence head (conf_proj.*) only truncates drafts
# under llama.cpp's --spec-draft-p-min > 0; production runs --draft-p-min 0, so Loom ignores it (loom-kb
# topic speculative, "DSpark (Markov head)"). loom-serve only checks the tensors a program binds.
UNBOUND_OK = {"conf_proj.weight", "conf_proj.bias"}
# Parameter roots bound through a load-time weight policy, not straight from the GGUF entry: the proposals'
# Q4_0 copy of the target head (draft/prep_weights.py head_weights.loom). Their view size is the prepared
# tensor's, not the GGUF entry's, so only the tensor name is checked against the parameter file.
PREPARED_ROOTS = {"%w_phead"}


def gguf_tensor_bytes(path):
    try:
        from gguf import GGUFReader
        r = GGUFReader(path)  # memmaps the file; only the header is parsed, no tensor data read
        return {t.name: t.n_bytes for t in r.tensors}
    except ImportError:
        return _gguf_tensor_bytes_stdlib(path)


def _gguf_tensor_bytes_stdlib(path):
    import struct
    TYPE_SIZE = {0: 4, 1: 2, 2: 18, 3: 20, 6: 22, 7: 24, 8: 34, 9: 36, 10: 84, 11: 110, 12: 144,
                 13: 176, 14: 210, 15: 292, 16: 18, 17: 20, 18: 24, 19: 14, 20: 18, 21: 110, 22: 84,
                 23: 136, 30: 2}
    BLOCK = {t: 32 for t in TYPE_SIZE}
    BLOCK.update({10: 256, 11: 256, 12: 256, 13: 256, 14: 256, 15: 256, 16: 256, 17: 256, 18: 256,
                  21: 256, 22: 256, 23: 256})
    RAW = {0: 4, 1: 2, 30: 2}  # f32/f16/bf16: every value stored raw
    # GGUF metadata value types: 0..7 scalars, 8=string, 9=array, 10..12 64-bit scalars
    SCALAR = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}

    def read_value(f, vtype):
        if vtype == 8:  # string
            slen, = struct.unpack("<Q", f.read(8))
            f.read(slen)
        elif vtype == 9:  # array
            etype, = struct.unpack("<I", f.read(4))
            alen, = struct.unpack("<Q", f.read(8))
            for _ in range(alen):
                read_value(f, etype)
        else:
            f.seek(SCALAR[vtype], 1)

    with open(path, "rb") as f:
        magic, version, n_tensors, n_kv = struct.unpack("<4sIQQ", f.read(24))
        assert magic == b"GGUF", f"not a GGUF: {path}"
        for _ in range(n_kv):
            klen, = struct.unpack("<Q", f.read(8))
            f.read(klen)
            vtype, = struct.unpack("<I", f.read(4))
            read_value(f, vtype)
        out = {}
        for _ in range(n_tensors):
            nlen, = struct.unpack("<Q", f.read(8))
            name = f.read(nlen).decode()
            n_dims, = struct.unpack("<I", f.read(4))
            dims = struct.unpack(f"<{n_dims}Q", f.read(8 * n_dims))
            ttype, = struct.unpack("<I", f.read(4))
            f.read(8)  # offset
            nelem = 1
            for d in dims:
                nelem *= d
            if ttype in RAW:
                nbytes = nelem * RAW[ttype]
            else:
                full, rem = divmod(nelem, BLOCK[ttype])
                assert rem == 0, f"partial block in {name}"
                nbytes = full * TYPE_SIZE[ttype]
            out[name] = nbytes
        return out


def program_views(path):
    """{tensor name: bound view bytes} for every command.parameter line in one program file."""
    out = {}
    for root, views in program_views_by_root(path).items():
        out.update(views)
    return out


def program_views_by_root(path):
    """{parameter root: {tensor name: bound view bytes}} for every command.parameter line in one program file."""
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = VIEW_RE.search(line)
            if m:
                root, name, n, unit = m.group(1), m.group(2), int(m.group(3)), m.group(4)
                out.setdefault(root, {})[name] = n * VIEW_BYTES[unit]
    return out


def check_pair(tensors, views, gguf_label, prog_label):
    """Assert every binding in `views` exists in `tensors` with the same byte size, and every tensor is bound."""
    bad = 0
    for name, nbytes in sorted(views.items()):
        if name not in tensors:
            print(f"{prog_label}: binds a tensor the GGUF lacks: {name}")
            bad += 1
        elif tensors[name] != nbytes:
            print(f"SIZE MISMATCH: {name}: {prog_label} view {nbytes} != {gguf_label} entry {tensors[name]}")
            bad += 1
    for name in sorted(set(tensors) - set(views)):
        print(f"MISSING in {prog_label}: {name} ({gguf_label} {tensors[name]} bytes)")
        bad += 1
    return bad


def parameter_files_of_pkg(pkg):
    """[(scope, path, format)] for every parameter file model.json lists (relative paths resolved)."""
    with open(os.path.join(pkg, "model.json"), encoding="utf-8") as f:
        model = json.load(f)
    out = []
    for variant in model.get("variants", {}).values():
        for svc in variant.get("services", {}).values():
            for scope, p in (svc.get("parameters") or {}).items():
                for item in p.get("files", []):
                    out.append((scope, os.path.join(pkg, item["path"]), item.get("format", "gguf")))
    return out


def main():
    args = sys.argv[1:]
    if args and args[0] == "--pkg":
        pkg = args[1]
        all_params = parameter_files_of_pkg(pkg)
        params = [(scope, path, fmt) for scope, path, fmt in all_params if fmt == "gguf"]
        for scope, path, fmt in all_params:
            if fmt != "gguf":
                print(f"SKIP: parameter scope '{scope}' file {path}: format {fmt} not gguf")
        if not params:
            sys.exit(f"{pkg}/model.json lists no gguf parameter files")
        tables = []
        for scope, path, _ in params:
            rel = os.path.relpath(path, pkg)
            if not os.path.isfile(path):
                # the publish layout ships programs only: the GGUF is dropped into parameter/ at serve time
                print(f"parameter scope '{scope}': {rel} (not present in this tree; listed by model.json)")
                continue
            tensors = gguf_tensor_bytes(path)
            tables.append((scope, path, tensors))
            print(f"parameter scope '{scope}': {rel} ({len(tensors)} tensors)")
        if not tables:
            print(f"--pkg mode: {len(params)} gguf parameter file(s) listed, none present (publish layout): 0 problems")
            sys.exit(0)
        programs = sorted(glob.glob(os.path.join(pkg, "program", "*.loom"))
                          + glob.glob(os.path.join(pkg, "gen", "*.loom")))
        bad, checked, bound = 0, 0, {}
        for prog in programs:
            by_root = program_views_by_root(prog)
            if not by_root:
                continue
            rel = os.path.relpath(prog, pkg)
            # one program file may bind tensors of several parameter files (a drafted package's llm.loom
            # binds the model GGUF under %weights/%w_embed and the drafter GGUF under %w_draft/%w_ctx/%w_enc):
            # resolve each root to the parameter file whose tensor table covers all names bound under it
            for root, views in sorted(by_root.items()):
                covering = [t for t in tables if set(views) <= set(t[2])]
                if not covering:
                    print(f"{rel}: root {root}: {len(views)} binding(s) in no parameter file "
                          f"({sorted(set(views) - set().union(*[set(t[2]) for t in tables]))[:3]}...)")
                    bad += 1
                    continue
                if len(covering) > 1:   # several files cover the names: the one whose sizes match wins
                    exact = [t for t in covering if all(t[2][n] == b for n, b in views.items())]
                    covering = exact or covering
                scope, path, tensors = covering[0]
                for name, nbytes in sorted(views.items()):
                    if name not in tensors:
                        print(f"{rel}: root {root} binds a tensor the '{scope}' file lacks: {name}")
                        bad += 1
                    elif root in PREPARED_ROOTS:
                        print(f"{rel}: root {root} binds {name} as a load-time prepared copy "
                              f"(view {nbytes} != gguf entry {tensors[name]}); name check only")
                    elif tensors[name] != nbytes:
                        print(f"SIZE MISMATCH: {name}: {rel} root {root} view {nbytes} != "
                              f"scope '{scope}' {os.path.basename(path)} entry {tensors[name]}")
                        bad += 1
                    else:
                        bound.setdefault(scope, {})[name] = nbytes
        for scope, path, tensors in tables:
            v = bound.get(scope, {})
            missing = set(tensors) - set(v)
            skipped = {n for n in missing if scope == "draft" and n in UNBOUND_OK}
            for n in sorted(skipped):
                print(f"parameter scope 'draft': {n} not bound (known-unused drafter tensor, see UNBOUND_OK)")
            for n in sorted(missing - skipped):
                print(f"MISSING in programs: scope '{scope}' {n} ({os.path.basename(path)} {tensors[n]} bytes)")
                bad += 1
            if not v:
                print(f"parameter scope '{scope}' ({os.path.basename(path)}): no program binds its tensors")
                bad += 1
            checked += len(tensors)
        print(f"--pkg mode: {len(params)} gguf parameter file(s), {checked} tensors checked: {bad} problems")
        sys.exit(1 if bad else 0)

    if len(args) < 2:
        sys.exit(__doc__)
    gguf, programs = args[0], args[1:]
    tensors = gguf_tensor_bytes(gguf)
    views = {}
    for prog in programs:
        for name, nbytes in program_views(prog).items():
            views[name] = nbytes
    bad = check_pair(tensors, views, gguf, ", ".join(programs))
    print(f"{len(tensors)} tensors checked against {', '.join(programs)}: {bad} problems")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
