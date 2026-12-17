#!/usr/bin/env python3
"""Build a header-only sparse stub of a GGUF: valid metadata + tensor table, tensor data zeros,
the real file size (sparse, so it costs nothing on disk). Enough for every CPU-side Loom step
(inspect_gguf.py, pick_gguf.py, build.py sizing, check_param_views.py); NOT enough for anything
that reads weight values (kernel tests, serving).
Usage: stub_from_gguf.py MODEL.gguf STUB.gguf
Standard library only; the source's header bytes are copied verbatim, then the file is extended
to the source's size with ftruncate (sparse holes)."""
import os
import struct
import sys


def header_size(path):
    """Byte length of the GGUF header (magic..tensor infos, aligned to 32) = start of tensor data."""
    with open(path, "rb") as f:
        magic, version, n_tensors, n_kv = struct.unpack("<4sIQQ", f.read(24))
        if magic != b"GGUF":
            sys.exit(f"not a GGUF: {path}")
        SCALAR = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}

        def read_value(vtype):
            if vtype == 8:  # string
                slen, = struct.unpack("<Q", f.read(8))
                f.read(slen)
            elif vtype == 9:  # array
                etype, = struct.unpack("<I", f.read(4))
                alen, = struct.unpack("<Q", f.read(8))
                for _ in range(alen):
                    read_value(etype)
            else:
                f.seek(SCALAR[vtype], 1)

        for _ in range(n_kv):
            klen, = struct.unpack("<Q", f.read(8))
            f.read(klen)
            vtype, = struct.unpack("<I", f.read(4))
            read_value(vtype)
        for _ in range(n_tensors):
            nlen, = struct.unpack("<Q", f.read(8))
            f.read(nlen)
            n_dims, = struct.unpack("<I", f.read(4))
            f.seek(8 * n_dims + 4 + 8, 1)  # dims, type, offset
        pos = f.tell()
    return (pos + 31) & ~31  # GGUF aligns the tensor data to 32 bytes


def main():
    src, dst = sys.argv[1], sys.argv[2]
    size = os.path.getsize(src)
    hdr = header_size(src)
    with open(src, "rb") as f, open(dst, "wb") as out:
        out.write(f.read(hdr))
        out.truncate(size)  # sparse: tensor data reads as zeros, no disk cost
    os.chmod(dst, 0o664)
    blocks = os.stat(dst).st_blocks * 512
    print(f"{dst}: header {hdr} bytes copied verbatim, size {size} ({size / 2**30:.2f} GiB), "
          f"on-disk {blocks / 2**20:.1f} MiB (sparse)")


if __name__ == "__main__":
    main()
