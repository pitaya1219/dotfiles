#!/usr/bin/env python3
"""Vision encoder test bundle for a Loom image package (gemma4v). Pure Python, Windows-safe (koi).

On the GPU host (koi: gfx1151, Windows, Python 3.12 + the hrx-loom wheel + numpy):

    python run_vision_tests.py --pkg <package dir> --mmproj <real mmproj.gguf> --out <dir>

On a CPU-only builder (shape/dtype/plumbing sanity; kernels are compiled with loom-link, the NumPy
reference runs, but kernels are not executed):

    python run_vision_tests.py --pkg <package dir> --mmproj <stub mmproj.gguf> --out <dir> --stub --compile-only

What it does:
  (a) unit tests of the vision kernels the package ships (esp. the D=72 8-wide norms and
      std_affine) against NumPy, as check.case records executed by loom-test on the device;
  (b) replays the package's own vision_encode command (program/vision_encoder.loom) as a check.case
      with the real mmproj weights on deterministic synthetic images (512x512 solid red, then a
      gradient), dumping stage buffers (patch embed+pos, after layer 0, after the last layer, after
      pooling, after std_affine, after the weightless rms, and the projector output) and comparing
      each against the NumPy reference (ref_gemma4v.py, llama.cpp clip.cpp gemma4v semantics) with
      max/mean error per stage, so the first diverging stage is visible.

Writes units.loom / encoder.loom, runs loom-link (compile) and loom-test (execute, unless
--compile-only), and writes report.json + prints tables. loom-test / loom-link are found next to the
venv python (Scripts dir on Windows, bin dir on Linux) or on PATH; no shell scripts are used.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gguf_min
import ref_gemma4v as R


# --------------------------------------------------------------------------- loom tools
def find_tool(name):
    exe = name + (".exe" if os.name == "nt" else "")
    here = os.path.dirname(os.path.abspath(sys.executable))
    for c in (os.path.join(here, exe), os.path.join(here, "bin", exe), os.path.join(here, "Scripts", exe)):
        if os.path.exists(c):
            return c
    return shutil.which(name) or shutil.which(exe)


def parse_loom_test(stdout):
    try:
        res = json.loads(stdout)
        if isinstance(res, dict) and "samples" in res:
            return res
    except ValueError:
        pass
    samples = []
    for line in stdout.splitlines():
        if line.startswith('{"format'):
            continue
        try:
            res = json.loads(line)
        except ValueError:
            continue
        if isinstance(res, dict) and "samples" in res:
            samples.extend(res["samples"])
    return {"samples": samples} if samples else None


def run_loom_test(tool, module, outdir, device, case=None, timeout=1800):
    cmd = [tool, module, "--device=" + device, "--file-output-root=."]
    if case:
        cmd.append("--case=" + case)
    r = subprocess.run(cmd, cwd=outdir, capture_output=True, text=True, timeout=timeout)
    samples = parse_loom_test(r.stdout)
    if samples is None:
        diag = "\n".join(l for l in (r.stderr + r.stdout).splitlines() if not l.startswith('{"format'))[-3000:]
        return None, diag
    return samples, ""


def run_loom_link(tool, module, outdir):
    out = os.path.join(outdir, os.path.splitext(module)[0] + ".loombc")
    cmd = [tool, "--mode=merge", "--from=text", "--to=bc", "--output=" + out, module]
    r = subprocess.run(cmd, cwd=outdir, capture_output=True, text=True, timeout=600)
    return r.returncode == 0 and os.path.exists(out), (r.stderr + r.stdout)[-3000:]


# --------------------------------------------------------------------------- check.case emitter (same dialect as the starter's vision/vk_common.py)
def ty(a):
    d = {np.float32: "f32", np.int32: "i32", np.int8: "i8", np.uint8: "i8", np.float16: "f16"}[a.dtype.type]
    return "tensor<" + "x".join(str(s) for s in a.shape) + "x" + d + ">"


class Case:
    def __init__(self, name, d):
        self.name, self.d, self.lines, self.n = name, d, [], 0

    def lit(self, v, t="index"):
        self.n += 1
        nm = f"%l{self.n}"
        self.lines.append("  %s = check.literal value(%d) : %s" % (nm, int(v), t))
        return nm, t

    def arr(self, a, fn=None):
        self.n += 1
        nm = f"%a{self.n}"
        if fn is None:
            fn = "%s_%d.npy" % (self.name, self.n)
        np.save(os.path.join(self.d, fn), a if a.dtype != np.uint8 else a.view(np.int8))
        self.lines.append('  %s = check.file.read.npy path("%s") : %s' % (nm, fn, ty(a)))
        return nm, ty(a)

    def out(self, shape, dt="f32"):
        self.n += 1
        nm = f"%o{self.n}"
        t = "tensor<" + "x".join(map(str, shape)) + "x" + dt + ">"
        self.lines.append("  %s = check.generate.fill value(%s) : %s" % (nm, "0.0" if dt.startswith("f") else "0", t))
        return nm, t

    def launch(self, kern, grid, args):
        g = ", ".join(a[0] for a in grid)
        gt = ", ".join(a[1] for a in grid)
        a = ", ".join(x[0] for x in args)
        at = ", ".join(x[1] for x in args)
        self.lines.append("  kernel.launch @%s[%s](%s) : [%s](%s)" % (kern, g, a, gt, at))

    def expect(self, actual, ref, atol, rtol):
        e = self.arr(np.ascontiguousarray(ref.astype(np.float32)))
        self.lines.append("  check.expect.approximate actual(%s) expected(%s) atol(%.3e) rtol(%.3e) nan(different) : %s, %s"
                          % (actual[0], e[0], atol, rtol, actual[1], e[1]))

    def write(self, val, path):
        self.lines.append('  check.file.write.npy value(%s) path("%s") mode(always) : %s' % (val[0], path, val[1]))

    def text(self):
        return "check.case public @%s {\n" % self.name + "\n".join(self.lines) + "\n  check.return\n}\n"


# --------------------------------------------------------------------------- command replay
RE_LAUNCH = re.compile(r"^  kernel\.launch @([\w.]+)\[([^\]]*)\]\((.*)\) : \[([^\]]*)\]\((.*)\)\s*$")
RE_APPLY = re.compile(r"^  template\.apply<@([\w.]+)>\((.*)\) : \((.*)\)\s*$")
RE_PARAM = re.compile(r'^  (%\w+) = command\.parameter %\w+, "([^"]+)" : view<(\d+)xi8>\s*$')
RE_ALLOCA = re.compile(r"^  (%\w+) = buffer\.alloca<\w+> align\(\d+\) (%\w+) : buffer\s*$")
RE_SCALE = re.compile(r"^  (%\w+) = index\.scale (%\w+), (%\w+) : index, offset -> offset\s*$")
RE_IDX = re.compile(r"^  (%\w+) = index\.(constant|mul|div|add|sub) ([^:]+) : (index|offset)\s*$")
RE_CONFIG = re.compile(r"^  (%\w+) = config\.get @([\w.]+) : index\s*$")


def split_module(text):
    lines = text.splitlines()
    cut = next(i for i, l in enumerate(lines) if l.startswith("command.def"))
    return "\n".join(lines[:cut]), lines[cut:]


def replay_command(body, proc_w, proc_h, out, input_arr, input_fn, weight_files, arch, kernels_defined):
    """Replays the vision_encode command body as one check.case (one per image). Stage buffers are
    dumped inline right after the launch that produces them (buffers are reused in place)."""
    c = Case("enc", out)
    names, bufs, wmap, vals, scale_src, counts = {}, {}, {}, {}, {}, {}
    layers = len({m.group(2).split(".")[2] for l in body
                  if (m := RE_PARAM.match(l)) and m.group(2).startswith("v.blk.")})
    output = [None]

    def emit_val(ssa, v):
        nm, _ = c.lit(v)
        names[ssa] = (nm, "index")
        vals[ssa] = int(v)

    def ensure_output():
        if output[0] is None:
            n = vals["%final_n"]
            output[0] = c.out((n,), "f32")

    def arg_ref(tok):
        if tok == "%output":
            ensure_output()
            return output[0]
        if tok in names:
            return names[tok]
        if tok in bufs:
            nm, elems, dt = bufs[tok]
            return nm, "tensor<%dx%s>" % (elems, dt)
        if tok in wmap:
            nm, n = wmap[tok]
            return nm, "tensor<%dxi8>" % n
        raise KeyError("unknown SSA " + tok)

    names["%input"] = c.arr(input_arr, fn=input_fn)
    nlaunch = 0
    for l in body:
        m = RE_CONFIG.match(l)
        if m:
            emit_val(m.group(1), proc_h if m.group(2).endswith("height") else proc_w)
            continue
        m = RE_IDX.match(l)
        if m:
            ssa, op, rhs = m.group(1), m.group(2), m.group(3)
            if op == "constant":
                emit_val(ssa, int(rhs.strip()))
            else:
                a, b = [p.strip() for p in rhs.split(",")]
                emit_val(ssa, {"mul": vals[a] * vals[b], "div": vals[a] // vals[b],
                               "add": vals[a] + vals[b], "sub": vals[a] - vals[b]}[op])
            continue
        m = RE_SCALE.match(l)
        if m:
            ssa, a, b = m.groups()
            vals[ssa] = vals[a] * vals[b]
            scale_src[ssa] = (a, b)
            continue
        m = RE_ALLOCA.match(l)
        if m:
            ssa, sz = m.groups()
            a, b = scale_src[sz]
            dt = {1: "i8", 2: "f16", 4: "f32"}[vals[b]]
            nm, _ = c.out((vals[a],), dt)
            bufs[ssa] = (nm, vals[a], dt)
            continue
        m = RE_PARAM.match(l)
        if m:
            ssa, name, n = m.groups()
            arr = np.load(os.path.join(out, weight_files[name]))
            wmap[ssa] = (c.arr(arr, fn=weight_files[name])[0], int(n))
            continue
        m = RE_LAUNCH.match(l)
        if m:
            kern, grid, args = m.group(1), m.group(2), m.group(3)
            gargs = [p.strip() for p in grid.split(",")] if grid.strip() else []
            aargs = [p.strip() for p in args.split(",")] if args.strip() else []
            if arch == "gfx12" and kern + "_rdna4" in kernels_defined:
                kern += "_rdna4"
            c.launch(kern, [arg_ref(x) for x in gargs], [arg_ref(x) for x in aargs])
            nlaunch += 1
            counts[kern] = counts.get(kern, 0) + 1
            stage = None
            if kern == "v_pos_xy_1152" and counts[kern] == 1:
                stage = ("patch", aargs[3])
            elif kern == "v_ew_add" and counts[kern] == 2:
                stage = ("layer0", aargs[1])
            elif kern == "v_ew_add" and counts[kern] == 2 * layers:
                stage = ("last", aargs[1])
            elif kern == "v_avgpool3_1152" and counts[kern] == 1:
                stage = ("pool", aargs[4])
            elif kern == "v_std_affine_1152" and counts[kern] == 1:
                stage = ("std", aargs[4])
            elif kern == "v_norm_rms_1152" and counts[kern] == 1:
                stage = ("rms", aargs[2])
            elif kern == "v_copy" and counts[kern] == 1:
                stage = ("out", aargs[2])
            if stage:
                c.write(arg_ref(stage[1]), "stage_%s.npy" % stage[0])
            continue
        m = RE_APPLY.match(l)
        if m:
            sel, args = m.group(1), m.group(2)
            base = re.sub(r"^sel\d+_", "", sel)
            kern = base + ("_rdna4" if (arch == "gfx12" and base + "_rdna4" in kernels_defined) else "")
            aargs = [p.strip() for p in args.split(",")]
            c.launch(kern, [arg_ref(x) for x in aargs[:2]], [arg_ref(x) for x in aargs[2:]])
            nlaunch += 1
            counts[base] = counts.get(base, 0) + 1
            continue
        s = l.strip()
        if s == "command.return":
            info = {k: vals.get(k) for k in ("%T", "%M", "%gw", "%Tp", "%Mp", "%img_w", "%img_h", "%final_n")}
            info["layers"] = layers
            info["launches"] = nlaunch
            return c, info
        if s.startswith("command.def") or s in ("}", ""):
            continue
        raise ValueError("unhandled command line: " + l)
    raise ValueError("command body ended without command.return")


# --------------------------------------------------------------------------- unit tests
def row_scale_ref(x):
    """v_row_scale_f16: per-row e = clamp(exp(max|x|) - 127 - 13, 0, 100); scale = 2^-e, inverse = 2^e;
    x16 = f16(x * scale); sc = [scale, inverse]."""
    m = np.abs(x).max(axis=1).astype(np.float32)
    biased = ((m.view(np.uint32) >> np.uint32(23)) & np.uint32(255)).astype(np.int32)
    e = np.clip(biased - 127 - 13, 0, 100)
    scale = (np.int32(127) - e).astype(np.int32) << np.int32(23)
    scale = scale.view(np.float32)
    inverse = ((np.int32(127) + e) << np.int32(23)).view(np.float32)
    return (x * scale[:, None]).astype(np.float16), np.stack([scale, inverse], 1)


def unit_cases(kernels, out, rng, arch):
    cases = []

    def twin(nm):
        return nm + "_rdna4" if (arch == "gfx12" and nm + "_rdna4" in kernels) else nm

    def add(name, fn):
        c = Case(name, out)
        fn(c)
        cases.append(c)

    if "v_norm_rmsw_72" in kernels:
        def f(c):
            rows, W = 37, 72
            x = (rng.standard_normal((rows, W)) * 3).astype(np.float32)
            w = rng.standard_normal(W).astype(np.float32)
            r = c.lit(rows); y = c.out((rows, W))
            c.launch(twin("v_norm_rmsw_72"), [r], [r, c.arr(x), c.arr(w), y])
            c.expect(y, R.rms(x, w, 1e-6), 1e-5, 1e-5)
        add("t_norm_rmsw_72", f)
    if "v_norm_rms_72" in kernels:
        def f(c):
            rows, W = 37, 72
            x = (rng.standard_normal((rows, W)) * 3).astype(np.float32)
            r = c.lit(rows); y = c.out((rows, W))
            c.launch(twin("v_norm_rms_72"), [r], [r, c.arr(x), y])
            c.expect(y, R.rms(x, None, 1e-6), 1e-5, 1e-5)
        add("t_norm_rms_72", f)
    for W, mode in ((1152, "rmsw"), (1152, "rms")):
        nm = "v_norm_%s_%d" % (mode, W)
        if nm not in kernels:
            continue

        def f(c, W=W, mode=mode, nm=nm):
            rows = 37
            x = (rng.standard_normal((rows, W)) * 3).astype(np.float32)
            r = c.lit(rows)
            args = [r, c.arr(x)]
            ref = R.rms(x, None, 1e-6)
            if mode == "rmsw":
                w = rng.standard_normal(W).astype(np.float32)
                args.append(c.arr(w))
                ref = R.rms(x, w, 1e-6)
            y = c.out((rows, W))
            c.launch(twin(nm), [r], args + [y])
            c.expect(y, ref, 1e-5, 1e-5)
        add("t_" + nm, f)
    if "v_std_affine_1152" in kernels:
        def f(c):
            rows, N = 7, 1152
            x = rng.standard_normal((rows, N)).astype(np.float32)
            b = rng.standard_normal(N).astype(np.float32)
            s = (rng.standard_normal(N) * 0.5 + 1).astype(np.float32)
            r = c.lit(rows); y = c.out((rows, N))
            c.launch(twin("v_std_affine_1152"), [r], [r, c.arr(x), c.arr(b), c.arr(s), y])
            c.expect(y, (x - b) * s, 1e-6, 1e-6)
        add("t_std_affine", f)
    if "v_avgpool3_1152" in kernels:
        def f(c):
            E, gw, gh, k = 1152, 6, 9, 3
            T, M = gw * gh, (gw // k) * (gh // k)
            x = rng.standard_normal((T, E)).astype(np.float32)
            m = c.lit(M); t = c.lit(T); g = c.lit(gw); y = c.out((M, E))
            c.launch(twin("v_avgpool3_1152"), [m], [m, g, t, c.arr(x), y])
            ref = x.reshape(gh, gw, E)[:gh // k * k, :gw // k * k].reshape(gh // k, k, gw // k, k, E).mean((1, 3))
            c.expect(y, (ref.reshape(M, E) * np.float32(np.sqrt(E))).astype(np.float32), 1e-4, 1e-5)
        add("t_avgpool3", f)
    if "v_pos_xy_1152" in kernels:
        def f(c):
            E, npos, gh, gw = 1152, 10240, 5, 7   # the kernel views the table as a fixed 2x10240x1152
            T = gh * gw
            tab = np.zeros((2, npos, E), np.float32)
            tab[0, :gw] = rng.standard_normal((gw, E)).astype(np.float32)
            tab[1, :gh] = rng.standard_normal((gh, E)).astype(np.float32)
            y0 = rng.standard_normal((T, E)).astype(np.float32)
            n = c.lit(T); g = c.lit(gw)
            ya = c.arr(y0, fn="t_pos_xy_in.npy")
            c.launch(twin("v_pos_xy_1152"), [n], [n, g, c.arr(tab), ya])
            px = np.tile(np.arange(gw), gh); py = np.repeat(np.arange(gh), gw)
            c.expect(ya, (y0 + tab[0][px] + tab[1][py]).astype(np.float32), 1e-5, 1e-5)
        add("t_pos_xy", f)
    px_name = next((k for k in sorted(kernels) if k.startswith("v_pixels_")), None)
    if px_name:
        def f(c, px_name=px_name):
            scale2 = px_name.endswith("_x2m1")
            n = 300
            u8 = rng.integers(0, 256, n).astype(np.uint8)
            nn = c.lit(n); y = c.out((n,))
            c.launch(twin(px_name), [nn], [nn, c.arr(u8), y])
            x = u8.astype(np.float32) / 255.0
            c.expect(y, (x * 2 - 1 if scale2 else x).astype(np.float32), 1e-6, 1e-6)
        add("t_" + px_name, f)
    if "v_im2col_16_raster" in kernels:
        def f(c):
            P, E = 16, 1152
            K = 3 * P * P
            gw, gh, img_w = 6, 6, 96
            T, rows = gw * gh, 64
            img_h = gh * P
            pix = rng.standard_normal(img_h * img_w * 3).astype(np.float32)
            r = c.lit(rows); t = c.lit(T); g = c.lit(gw); iw = c.lit(img_w)
            x16 = c.out((rows, K), "f16"); sc = c.out((rows, 2))
            c.launch(twin("v_im2col_16_raster"), [r], [r, t, g, iw, c.arr(pix), x16, sc])
            ref = np.zeros((rows, K), np.float32)
            for tt in range(T):
                py, px = tt // gw, tt % gw
                for i in range(K):
                    ch, rr = i // (P * P), i % (P * P)
                    ky, kx = rr // P, rr % P
                    ref[tt, i] = pix[((py * P + ky) * img_w + px * P + kx) * 3 + ch]
            scr = np.zeros((rows, 2), np.float32)
            scr[:T] = 1.0
            c.expect(x16, ref.astype(np.float16).astype(np.float32), 1e-6, 1e-6)
            c.expect(sc, scr, 1e-6, 1e-6)
        add("t_im2col", f)
    rope_name = next((k for k in sorted(kernels) if k.startswith("v_rope_gemma_halves")), None)
    if rope_name:
        def f(c, rope_name=rope_name):
            T, gw, S, NH, D = 8, 4, 1152, 16, 72
            x = rng.standard_normal((T, S)).astype(np.float32)
            n = c.lit(T); g = c.lit(gw)
            xa = c.arr(x, fn="t_rope_in.npy")
            c.launch(twin(rope_name), [n], [n, g, xa])
            px = np.tile(np.arange(gw), T // gw); py = np.repeat(np.arange(T // gw), gw)
            ref = x.reshape(T, NH, D).transpose(1, 0, 2).copy()
            ref[..., :D // 2] = R.rope_neox(ref[..., :D // 2], px, D // 2, 100.0)
            ref[..., D // 2:] = R.rope_neox(ref[..., D // 2:], py, D // 2, 100.0)
            c.expect(xa, ref.transpose(1, 0, 2).reshape(T, S).astype(np.float32), 1e-5, 1e-5)
        add("t_rope", f)
    attn_name = next((k for k in sorted(kernels) if k.startswith("v_attn_")), None)
    if attn_name:
        def f(c, attn_name=attn_name):
            T, gw, S, NH, D = 8, 4, 1152, 16, 72
            q = rng.standard_normal((T, S)).astype(np.float32)
            k = rng.standard_normal((T, S)).astype(np.float32)
            v = rng.standard_normal((T, S)).astype(np.float32)
            n = c.lit(T); g = c.lit(gw); o = c.out((T, S))
            c.launch(twin(attn_name), [n], [n, g, c.arr(q), c.arr(k), c.arr(v), o])
            qh = q.reshape(T, NH, D).transpose(1, 0, 2)
            kh = k.reshape(T, NH, D).transpose(1, 0, 2)
            vh = v.reshape(T, NH, D).transpose(1, 0, 2)
            s = qh @ kh.transpose(0, 2, 1)          # gemma4v: no 1/sqrt(D) scaling
            s -= s.max(-1, keepdims=True)
            a = np.exp(s)
            a /= a.sum(-1, keepdims=True)
            c.expect(o, (a @ vh).transpose(1, 0, 2).reshape(T, S).astype(np.float32), 1e-4, 1e-4)
        add("t_attn", f)
    if "v_ew_add" in kernels:
        def f(c):
            n = 1000
            a = rng.standard_normal(n).astype(np.float32); b = rng.standard_normal(n).astype(np.float32)
            nn = c.lit(n); y = c.out((n,))
            c.launch(twin("v_ew_add"), [nn], [nn, c.arr(a), c.arr(b), y])
            c.expect(y, a + b, 1e-6, 1e-6)
        add("t_ew_add", f)
    if "v_ew_gate_gelu_tanh" in kernels:
        def f(c):
            n = 1000
            g = rng.standard_normal(n).astype(np.float32); f0 = rng.standard_normal(n).astype(np.float32)
            nn = c.lit(n)
            fa = c.arr(f0, fn="t_gate_in.npy")
            c.launch(twin("v_ew_gate_gelu_tanh"), [nn], [nn, c.arr(g), fa, fa])
            c.expect(fa, (R.gelu_tanh(g) * f0).astype(np.float32), 1e-5, 1e-5)
        add("t_gate", f)
    if "v_row_scale_f16" in kernels:
        def f(c):
            rows, k = 37, 72
            x = (rng.standard_normal((rows, k)) * 3).astype(np.float32)
            r = c.lit(rows); kk = c.lit(k)
            sc = c.out((rows, 2)); x16 = c.out((rows, k), "f16")
            c.launch(twin("v_row_scale_f16"), [r], [r, kk, c.arr(x), sc, x16])
            x16r, scr = row_scale_ref(x)
            c.expect(x16, x16r.astype(np.float32), 1e-6, 1e-6)
            c.expect(sc, scr, 1e-6, 1e-6)
        add("t_row_scale", f)
    for gname in sorted(k for k in kernels if re.match(r"v_gemm_(any_)?f16", k) and "rdna4" not in k):
        m = re.match(r"v_gemm_(?:any_)?f16(?:_store)?_(\d+)x(\d+)$", gname)
        if not m:
            continue
        K, N = int(m.group(1)), int(m.group(2))

        def f(c, gname=gname, K=K, N=N):
            rows = 64   # the gemm kernels assume rows a multiple of 64
            x = rng.standard_normal((rows, K)).astype(np.float32)
            w = (rng.standard_normal((N, K)) * 0.05).astype(np.float32)
            raw = np.ascontiguousarray(w.astype(np.float16)).view(np.int8).reshape(-1)
            r = c.lit(rows); kk = c.lit(K); nn = c.lit(N)
            x16 = c.arr(x.astype(np.float16))
            sca = c.arr(np.ones((rows, 2), np.float32), fn=c.name + "_sc.npy")
            y = c.out((rows, N))
            c.launch(twin(gname), [r, nn], [r, kk, nn, x16, sca, c.arr(raw), y])
            ref = (x.astype(np.float16).astype(np.float32) @ w.T).astype(np.float32)
            c.expect(y, ref, 1e-2 * max(1e-3, float(np.abs(ref).max())), 1e-2)
        add("t_" + gname, f)
    if "v_copy" in kernels:
        def f(c):
            n = 1000
            x = rng.standard_normal(n).astype(np.float32)
            nn = c.lit(n); y = c.out((n,))
            c.launch(twin("v_copy"), [nn], [nn, c.arr(x), y])
            c.expect(y, x, 0.0, 0.0)
        add("t_copy", f)
    return cases


# --------------------------------------------------------------------------- weights
def bf16_to_f32(u16):
    return (np.asarray(u16).view(np.uint16).astype(np.uint32) << 16).view(np.float32)


def raw_to_f32(raw, ttype):
    if ttype == 1:
        return np.ascontiguousarray(raw).view(np.float16).astype(np.float32)
    if ttype == 0:
        return np.ascontiguousarray(raw).view(np.float32).copy()
    if ttype == 30:
        return bf16_to_f32(np.ascontiguousarray(raw).view(np.uint16))
    raise ValueError("unsupported mmproj tensor type %d" % ttype)


def write_weight_npys(g, names, out, stub, rng):
    """name -> npy file holding the tensor's raw bytes as int8 (real data, or stub random of the
    same shape/type when --stub)."""
    files = {}
    for i, n in enumerate(sorted(names)):
        ttype, ne, _ = g.tensors[n]
        nel = 1
        for d in ne:
            nel *= int(d)
        if stub:
            v = (rng.standard_normal(nel) * 0.05).astype(np.float32)
            if ttype == 1:
                raw = np.ascontiguousarray(v.astype(np.float16)).view(np.int8)
            elif ttype == 0:
                raw = np.ascontiguousarray(v).view(np.int8)
            elif ttype == 30:
                raw = (v.view(np.uint32) >> 16).astype(np.uint16).view(np.int8)
            else:
                raise ValueError("stub: unsupported type %d" % ttype)
        else:
            raw = np.frombuffer(g.raw(n), np.int8).copy()
        fn = "w_%04d.npy" % i
        np.save(os.path.join(out, fn), raw)
        files[n] = fn
    return files


def load_ref_weights(g, names, out, weight_files):
    W = {}
    for n in names:
        ttype, ne, _ = g.tensors[n]
        raw = np.load(os.path.join(out, weight_files[n]))
        a = raw_to_f32(raw, ttype)
        W[n] = a.reshape([int(x) for x in reversed(ne)]) if len(ne) > 1 else a
    return W


# --------------------------------------------------------------------------- images
def make_image(spec, rng):
    m = re.match(r"(\d+)x(\d+):(\w+)$", spec)
    if not m:
        raise ValueError("image spec must be WxH:kind, got " + spec)
    w, h, kind = int(m.group(1)), int(m.group(2)), m.group(3)
    yy, xx = np.mgrid[0:h, 0:w]
    if kind == "red":
        img = np.zeros((h, w, 3), np.uint8); img[..., 0] = 255
    elif kind == "blue":
        img = np.zeros((h, w, 3), np.uint8); img[..., 2] = 255
    elif kind == "gradient":
        img = np.stack([(xx * 255 // max(1, w - 1)), (yy * 255 // max(1, h - 1)), ((xx * 7 + yy * 13) % 256)], -1).astype(np.uint8)
    elif kind == "random":
        img = rng.integers(0, 256, (h, w, 3)).astype(np.uint8)
    else:
        raise ValueError("unknown image kind " + kind)
    return img


def input_tensor(img, proc_w, proc_h):
    """Device input: 16 x i32 header [src_w, src_h, channels, pixel byte offset, dst_w, dst_h, ...]
    then the RGB u8 payload (this is what prepare_batch hands to vision_encode)."""
    hdr = np.zeros(16, np.int32)
    hdr[0], hdr[1], hdr[2], hdr[3], hdr[4], hdr[5] = img.shape[1], img.shape[0], 3, 64, proc_w, proc_h
    return np.concatenate([hdr.view(np.int8).reshape(-1), img.reshape(-1).view(np.int8)])


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pkg", required=True, help="package dir (program/vision_encoder.loom inside)")
    ap.add_argument("--mmproj", required=True, help="real (or stub) mmproj GGUF")
    ap.add_argument("--out", required=True)
    ap.add_argument("--stub", action="store_true", help="random weights with the mmproj's shapes (plumbing test)")
    ap.add_argument("--compile-only", action="store_true", help="compile with loom-link only; do not execute kernels")
    ap.add_argument("--device", default="amdgpu")
    ap.add_argument("--arch", default="gfx11", choices=["gfx11", "gfx12"], help="gfx12 launches the _rdna4 twins")
    ap.add_argument("--images", default="512x512:red,512x512:gradient")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--loom-test", default=None)
    ap.add_argument("--loom-link", default=None)
    ap.add_argument("--units-only", action="store_true", help="skip the encoder replay")
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    rng = np.random.default_rng(a.seed)

    text = open(os.path.join(a.pkg, "program", "vision_encoder.loom"), encoding="utf-8").read()
    header, body = split_module(text)
    kernels_defined = set(re.findall(r'kernel\.def[^\n]*?export\("([^"]+)"\)', header))

    g = gguf_min.GGUF(a.mmproj)
    KV = g.kv
    P = int(KV["clip.vision.patch_size"])
    E = int(KV["clip.vision.embedding_length"])
    OUT = int(KV["clip.vision.projection_dim"])
    param_names = [m.group(2) for l in body if (m := RE_PARAM.match(l))]
    weight_files = write_weight_npys(g, param_names, out, a.stub, rng)
    Wref = load_ref_weights(g, param_names, out, weight_files)

    loom_test = a.loom_test or find_tool("loom-test")
    loom_link = a.loom_link or find_tool("loom-link")

    report = {"pkg": os.path.abspath(a.pkg), "mmproj": os.path.abspath(a.mmproj), "stub": a.stub,
              "device": a.device, "arch": a.arch, "compile_only": a.compile_only,
              "kernels": sorted(kernels_defined), "unit": [], "encoder": [], "encoder_stages": []}

    # ---------------- unit module ----------------
    ucases = unit_cases(kernels_defined, out, rng, a.arch)
    open(os.path.join(out, "units.loom"), "w").write(header + "\n" + "".join(c.text() for c in ucases))

    # ---------------- encoder module ----------------
    enc_cases, enc_meta = [], []
    if not a.units_only:
        for spec in a.images.split(","):
            img = make_image(spec, rng)
            pre, (pw, ph) = R.preprocess(img, P)
            inp = input_tensor(img, pw, ph)
            input_fn = "input_%s.npy" % spec.replace(":", "_")
            np.save(os.path.join(out, input_fn), inp)
            c, info = replay_command(body, pw, ph, out, inp, input_fn, weight_files, a.arch, kernels_defined)
            c.name = "enc_" + spec.replace(":", "_")
            enc_cases.append(c)
            enc_meta.append({"spec": spec, "img": img, "pre": pre, "proc": (pw, ph), "info": info})
        open(os.path.join(out, "encoder.loom"), "w").write(header + "\n" + "".join(c.text() for c in enc_cases))

    # ---------------- compile check ----------------
    report["link"] = {}
    if loom_link:
        for mod in ["units.loom"] + ([] if a.units_only else ["encoder.loom"]):
            ok, diag = run_loom_link(loom_link, mod, out)
            report["link"][mod] = {"ok": ok, "diag": "" if ok else diag[-1200:]}
            print("loom-link %s: %s" % (mod, "OK" if ok else "FAIL\n" + diag[-1500:]))
    else:
        print("loom-link not found; skipping compile check")

    # ---------------- execution ----------------
    executed = False
    if not a.compile_only and loom_test:
        executed = True
        for mod, cases in (("units.loom", ucases), ("encoder.loom", enc_cases)):
            if not cases:
                continue
            samples, diag = run_loom_test(loom_test, mod, out, a.device)
            if samples is None:   # a device fault kills the run; retry case by case
                print("loom-test %s: no report, retrying case by case\n%s" % (mod, diag[-600:]))
                samples = {"samples": []}
                for c in cases:
                    s, d = run_loom_test(loom_test, mod, out, a.device, case="@" + c.name)
                    if s is None:
                        samples["samples"].append({"case": "@" + c.name, "passed": False,
                                                   "expectations": {"failures": [{"message": "no report: " + d[-300:]}]}})
                    else:
                        samples["samples"].extend(s["samples"])
            by_case = {s["case"].lstrip("@"): s for s in samples["samples"]}
            for c in cases:
                s = by_case.get(c.name)
                entry = {"case": c.name, "passed": bool(s and s.get("passed")),
                         "failures": [str(f)[:400] for f in (s or {}).get("expectations", {}).get("failures", [])[:3]]}
                (report["unit"] if mod == "units.loom" else report["encoder"]).append(entry)
    if not executed:
        print("execution skipped (--compile-only or no loom-test); no kernel results in report")

    # ---------------- encoder stage comparison vs NumPy ----------------
    for ei in enc_meta:
        stages, ref_out = R.gemma4v_stages(Wref, KV, ei["pre"])
        info = ei["info"]
        T, M = info["%T"], info["%M"]
        row = {"image": ei["spec"], "proc": list(ei["proc"]), "T": T, "M": M, "layers": info["layers"],
               "launches": info["launches"], "stages": {}}
        if executed:
            refs = {"patch": stages["patch"], "layer0": stages["layer0"], "last": stages["last"],
                    "pool": stages["pool"], "std": stages.get("std", stages["pool"]), "rms": stages["rms"],
                    "out": ref_out}
            sizes = {"patch": T * E, "layer0": T * E, "last": T * E, "pool": M * E,
                     "std": M * E, "rms": M * E, "out": M * OUT}
            for k, sz in sizes.items():
                p = os.path.join(out, "stage_%s.npy" % k)
                if not os.path.exists(p):
                    continue
                gg = np.load(p).reshape(-1)[:sz].astype(np.float64)
                rr = refs[k].reshape(-1).astype(np.float64)[:sz]
                err = np.abs(gg - rr)
                row["stages"][k] = {"max_abs": float(err.max()), "mean_abs": float(err.mean()),
                                    "max_rel": float((err / (np.abs(rr) + 1e-3)).max()),
                                    "ref_max": float(np.abs(rr).max()),
                                    "cos": float(np.dot(gg, rr) / (np.linalg.norm(gg) * np.linalg.norm(rr) + 1e-30))}
        report["encoder_stages"].append(row)

    with open(os.path.join(out, "report.json"), "w") as f:
        json.dump(report, f, indent=1)

    print("\n=== unit tests ===")
    for u in report["unit"]:
        print(("PASS " if u["passed"] else "FAIL ") + u["case"], "" if u["passed"] else " | ".join(u["failures"])[:400])
    if not report["unit"]:
        print("(not executed)")
    print("\n=== encoder replay ===")
    for e in report["encoder"]:
        print(("PASS " if e["passed"] else "FAIL ") + e["case"], "" if e["passed"] else " | ".join(e["failures"])[:300])
    print("\n=== encoder stages vs NumPy ref (max_abs / max_rel / cos per stage) ===")
    print("%-18s %6s %5s %5s" % ("image", "T", "M", "lay") + "".join("%22s" % s for s in ("patch", "layer0", "last", "pool", "std", "rms", "out")))
    for row in report["encoder_stages"]:
        line = "%-18s %6d %5d %5d" % (row["image"], row["T"], row["M"], row["layers"])
        for s in ("patch", "layer0", "last", "pool", "std", "rms", "out"):
            st = row["stages"].get(s)
            line += "%22s" % ("-" if st is None else "%.2e/%.1e/%.4f" % (st["max_abs"], st["max_rel"], st["cos"]))
        print(line)
    if not report["encoder_stages"] or not report["encoder_stages"][0]["stages"]:
        print("(not executed)")
    npass = sum(1 for u in report["unit"] if u["passed"])
    print("\nunit: %d/%d passed; report: %s" % (npass, len(report["unit"]), os.path.join(out, "report.json")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
