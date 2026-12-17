#!/usr/bin/env python3
"""CPU check: every GGUF tensor's on-disk byte size matches the view the generated program binds
it with (command.parameter %weights, "<name>" : view<Nxi8|x f32> in program/llm.loom).
This is the check loom-serve does at load ("weight ... requires N bytes ... but its entry has M"):
a package built for another quant layout fails it. Usage:
    check_param_views.py MODEL.gguf pkg/program/llm.loom
Uses the gguf package when importable (exact n_bytes), else parses the header with struct.
Standard library only otherwise; no GPU, no tensor data read."""
import re
import sys

VIEW_RE = re.compile(r'command\.parameter\s+%\w+,\s*"([^"]+)"\s*:\s*view<(\d+)x(i8|f32|bf16|f16)>')
VIEW_BYTES = {"i8": 1, "f32": 4, "bf16": 2, "f16": 2}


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
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = VIEW_RE.search(line)
            if m:
                out[m.group(1)] = int(m.group(2)) * VIEW_BYTES[m.group(3)]
    return out


def main():
    gguf, llm_loom = sys.argv[1], sys.argv[2]
    tensors = gguf_tensor_bytes(gguf)
    views = program_views(llm_loom)
    bad = 0
    for name, nbytes in sorted(tensors.items()):
        if name not in views:
            print(f"MISSING in program: {name} (gguf {nbytes} bytes)")
            bad += 1
        elif views[name] != nbytes:
            print(f"SIZE MISMATCH: {name}: program view {views[name]} != gguf entry {nbytes}")
            bad += 1
    for name in sorted(set(views) - set(tensors)):
        print(f"program binds a tensor the GGUF lacks: {name}")
        bad += 1
    print(f"{len(tensors)} tensors checked against {llm_loom}: {bad} problems")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
