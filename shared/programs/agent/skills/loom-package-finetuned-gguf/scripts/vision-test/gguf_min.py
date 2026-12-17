"""Minimal stdlib GGUF reader (header + KV + tensor bytes) for the vision test bundle.
Pure Python, Windows-safe: no numpy needed here, no external deps."""
import struct

SCALAR = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
# gguf type id -> (block size, type size in bytes); only the types an F16/F32 mmproj uses are required,
# quantized types are listed so a stub of a quantized file still reads its header.
QT = {0: (1, 4), 1: (1, 2), 2: (1, 2), 3: (1, 2), 6: (1, 4), 7: (1, 4), 8: (32, 1), 9: (32, 1),
      10: (32, 2), 11: (32, 2), 12: (256, 1), 13: (256, 1), 14: (256, 1), 15: (256, 1), 16: (32, 1),
      17: (32, 1), 18: (32, 1), 19: (32, 1), 20: (32, 4), 21: (32, 4), 22: (256, 1), 23: (256, 1),
      24: (32, 4), 25: (32, 4), 26: (1, 1), 27: (1, 1), 28: (32, 8), 29: (32, 8), 30: (1, 2), 31: (1, 2)}


class GGUF:
    def __init__(self, path):
        self.path = path
        f = open(path, "rb")
        magic, version, n_tensors, n_kv = struct.unpack("<4sIQQ", f.read(24))
        assert magic == b"GGUF", "not a GGUF file"
        self.version = version
        self.kv = {}
        for _ in range(n_kv):
            klen, = struct.unpack("<Q", f.read(8))
            k = f.read(klen).decode()
            vtype, = struct.unpack("<I", f.read(4))
            self.kv[k] = self._value(f, vtype)
        self.align = int(self.kv.get("general.alignment", 32))
        self.tensors = {}   # name -> (ttype, ne list, data offset)
        for _ in range(n_tensors):
            nlen, = struct.unpack("<Q", f.read(8))
            name = f.read(nlen).decode()
            nd, = struct.unpack("<I", f.read(4))
            ne = list(struct.unpack(f"<{nd}Q", f.read(8 * nd)))
            ttype, = struct.unpack("<I", f.read(4))
            off, = struct.unpack("<Q", f.read(8))
            self.tensors[name] = (ttype, ne, off)
        self._f = f
        self.data_start = f.tell()

    @staticmethod
    def _value(f, vtype):
        if vtype == 8:
            slen, = struct.unpack("<Q", f.read(8))
            return f.read(slen).decode()
        if vtype == 9:
            etype, = struct.unpack("<I", f.read(4))
            alen, = struct.unpack("<Q", f.read(8))
            return [GGUF._value(f, etype) for _ in range(alen)]
        raw = f.read(SCALAR[vtype])
        fmt = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?",
               10: "<Q", 11: "<q", 12: "<d"}[vtype]
        return struct.unpack(fmt, raw)[0]

    def nbytes(self, name):
        ttype, ne, _ = self.tensors[name]
        blk, ts = QT[ttype]
        n = 1
        for d in ne:
            n *= d
        return (n // blk) * ts * blk if blk > 1 else n * ts

    def raw(self, name):
        """The tensor's raw data bytes (little-endian, gguf ne0-fastest order)."""
        ttype, ne, off = self.tensors[name]
        nb = self.nbytes(name)
        self._f.seek(off)
        return self._f.read(nb)

    def meta(self, key, default=None):
        return self.kv.get(key, default)

    def close(self):
        self._f.close()
