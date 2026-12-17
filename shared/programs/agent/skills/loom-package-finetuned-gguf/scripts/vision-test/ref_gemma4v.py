"""NumPy reference for the gemma4v vision tower (llama.cpp clip.cpp semantics), with per-stage
intermediates for the Loom package test, plus the llama.cpp mtmd preprocessing (size rule +
Pillow-compatible bicubic). Self-contained: no gguf import, weights arrive as a dict name ->
float32 array already reshaped to the ggml "reversed-ne" view (see weights_from_gguf in
run_vision_tests.py)."""
import math
import numpy as np

# ---- size rule (llama.cpp mtmd, gemma4v: tokens 70..1120, align 48, bicubic, half away from zero) ----
FAMILY = dict(merge=3, tokens=(70, 1120), filt="bicubic", half_even=False)


def target_size(w, h, patch, merge, tmin, tmax, half_even):
    f = patch * merge
    area = f * f
    mn, mx = tmin * area, tmax * area

    def rnd(x):
        q = np.float32(x) / np.float32(f)
        return int(np.rint(q) if half_even else math.floor(q + 0.5)) * f

    wb, hb = max(f, rnd(w)), max(f, rnd(h))
    if hb * wb > mx:
        beta = np.float32(math.sqrt(np.float32(h) * w / mx))
        hb = max(f, int(math.floor(np.float32(h / beta) / f)) * f)
        wb = max(f, int(math.floor(np.float32(w / beta) / f)) * f)
    elif hb * wb < mn:
        beta = np.float32(math.sqrt(np.float32(mn) / (np.float32(h) * w)))
        hb = int(math.ceil(np.float32(h * beta) / f)) * f
        wb = int(math.ceil(np.float32(w * beta) / f)) * f
    return wb, hb


def _filter(name):
    if name == "bilinear":
        return 1.0, lambda x: max(0.0, 1.0 - abs(x))
    a = -0.5

    def cubic(x):
        x = abs(x)
        if x < 1:
            return ((a + 2) * x - (a + 3)) * x * x + 1
        if x < 2:
            return (((x - 5) * x + 8) * x - 4) * a
        return 0.0
    return 2.0, cubic


def weights(n_in, n_out, filt):
    """Pillow precompute_weights: (xmin, xcnt, ksize, int32 weights[n_out, ksize])."""
    support0, fn = _filter(filt)
    scale = n_in / n_out
    fs = max(scale, 1.0)
    support = support0 * fs
    ksize = int(math.ceil(support)) * 2 + 1
    xmin = np.zeros(n_out, np.int32)
    xcnt = np.zeros(n_out, np.int32)
    W = np.zeros((n_out, ksize), np.int32)
    for xx in range(n_out):
        c = (xx + 0.5) * scale
        lo = max(0, int(c - support + 0.5))
        hi = min(n_in, int(c + support + 0.5))
        cnt = hi - lo
        w = [fn((x + lo - c + 0.5) / fs) for x in range(cnt)]
        s = sum(w)
        if s != 0:
            w = [v / s for v in w]
        for x, v in enumerate(w):
            W[xx, x] = int(v * (1 << 22) + (-0.5 if v < 0 else 0.5))
        xmin[xx], xcnt[xx] = lo, cnt
    return xmin, xcnt, ksize, W


def _pass(img, axis, n_out, filt):
    n_in = img.shape[axis]
    xmin, xcnt, k, W = weights(n_in, n_out, filt)
    src = np.moveaxis(img, axis, 0).astype(np.int64)
    out = np.empty((n_out,) + src.shape[1:], np.uint8)
    for o in range(n_out):
        acc = np.full(src.shape[1:], 1 << 21, np.int64)
        for x in range(xcnt[o]):
            acc += src[xmin[o] + x] * int(W[o, x])
        out[o] = np.clip(acc >> 22, 0, 255)
    return np.moveaxis(out, 0, axis)


def resize(img_u8, w, h, filt="bicubic"):
    if img_u8.shape[1] != w:
        img_u8 = _pass(img_u8, 1, w, filt)
    if img_u8.shape[0] != h:
        img_u8 = _pass(img_u8, 0, h, filt)
    return img_u8


def preprocess(img_u8, patch=16):
    """uint8 [H, W, 3] -> float32 [h, w, 3] in [0, 1] at the processed size."""
    F = FAMILY
    w, h = target_size(img_u8.shape[1], img_u8.shape[0], patch, F["merge"], *F["tokens"], F["half_even"])
    return resize(img_u8, w, h, F["filt"]).astype(np.float32) / 255.0, (w, h)


# ---- reference ops (ref_vit.py semantics) ----
def rms(x, w=None, eps=1e-6):
    y = x / np.sqrt((x.astype(np.float64) ** 2).mean(-1, keepdims=True) + eps).astype(np.float32)
    return y * w if w is not None else y


def gelu_tanh(x):
    return 0.5 * x * (1 + np.tanh(math.sqrt(2 / math.pi) * (x + 0.044715 * x ** 3)))


def rope_neox(x, pos, n_dims, theta):
    h = n_dims // 2
    inv = theta ** (-np.arange(h, dtype=np.float64) * 2 / n_dims)
    ang = pos[:, None].astype(np.float64) * inv[None]
    c, s = np.cos(ang).astype(np.float32), np.sin(ang).astype(np.float32)
    a, b = x[..., :h], x[..., h:n_dims]
    out = x.copy()
    out[..., :h] = a * c - b * s
    out[..., h:n_dims] = a * s + b * c
    return out


def gemma4v_stages(W, KV, img):
    """img: float32 [H, W, 3] in [0, 1] at the processed size. Returns (stages, out):
    stages = {patch, layer0, last, pool, std, rms, } each [rows, E or out] float32, out [M, out]."""
    P = KV["clip.vision.patch_size"]
    E = KV["clip.vision.embedding_length"]
    NH = KV["clip.vision.attention.head_count"]
    eps = KV.get("clip.vision.attention.layer_norm_epsilon", 1e-6)
    D = E // NH
    merge = 3
    x = img * 2 - 1
    Hh, Ww = x.shape[0] // P, x.shape[1] // P
    patches = x.reshape(Hh, P, Ww, P, 3).transpose(0, 2, 4, 1, 3).reshape(Hh * Ww, 3 * P * P)
    pw = W["v.patch_embd.weight"].reshape(E, 3 * P * P)
    h = patches @ pw.T
    px = np.tile(np.arange(Ww), Hh)
    py = np.repeat(np.arange(Hh), Ww)
    pe = W["v.position_embd.weight"]                    # [2, npos, E]
    h = h + pe[0][px] + pe[1][py]
    stages = {"patch": h.copy()}
    nb = len({k.split(".")[2] for k in W if k.startswith("v.blk.")})
    for i in range(nb):
        p = f"v.blk.{i}."
        cur = rms(h, W[p + "ln1.weight"], eps)
        q = (cur @ W[p + "attn_q.weight"].T).reshape(-1, NH, D)
        k = (cur @ W[p + "attn_k.weight"].T).reshape(-1, NH, D)
        v = (cur @ W[p + "attn_v.weight"].T).reshape(-1, NH, D)
        q = rms(q, W[p + "attn_q_norm.weight"], eps)
        k = rms(k, W[p + "attn_k_norm.weight"], eps)
        v = rms(v, None, eps)
        q, k, v = (t.transpose(1, 0, 2) for t in (q, k, v))           # [NH, n, D]

        def pos2d(t):
            t = t.copy()
            t[..., :D // 2] = rope_neox(t[..., :D // 2], px, D // 2, 100.0)
            t[..., D // 2:] = rope_neox(t[..., D // 2:], py, D // 2, 100.0)
            return t

        q, k = pos2d(q), pos2d(k)
        s = q @ k.transpose(0, 2, 1)                                  # no 1/sqrt(D) for gemma4v
        s = s - s.max(-1, keepdims=True)
        a = np.exp(s)
        a /= a.sum(-1, keepdims=True)
        o = (a @ v).transpose(1, 0, 2).reshape(-1, E)
        o = o @ W[p + "attn_out.weight"].T
        o = rms(o, W[p + "attn_post_norm.weight"], eps)
        h = h + o
        cur = rms(h, W[p + "ln2.weight"], eps)
        f = gelu_tanh(cur @ W[p + "ffn_gate.weight"].T) * (cur @ W[p + "ffn_up.weight"].T)
        f = f @ W[p + "ffn_down.weight"].T
        f = rms(f, W[p + "ffn_post_norm.weight"], eps)
        h = h + f
        if i == 0:
            stages["layer0"] = h.copy()
    stages["last"] = h.copy()
    g = h.reshape(Hh, Ww, E)
    oy, ox = Hh // merge, Ww // merge
    g = g[:oy * merge, :ox * merge].reshape(oy, merge, ox, merge, E).mean((1, 3)).reshape(oy * ox, E) * math.sqrt(E)
    stages["pool"] = g.copy()
    if "v.std_bias" in W:
        g = (g - W["v.std_bias"]) * W["v.std_scale"]
        stages["std"] = g.copy()
    g = rms(g, None, eps)
    stages["rms"] = g.copy()
    out = g @ W["mm.input_projection.weight"].T
    return stages, out.astype(np.float32)
