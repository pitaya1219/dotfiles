# vision-test: pure-Python gemma4v encoder test bundle (runs on koi, no bash)

Tests a Loom image package (`pkg-vision.tgz`) against the NumPy reference on the GPU host.
Everything is pure Python + numpy + the `hrx-loom` wheel: no shell scripts, no `.sh`, Windows-safe.

## What to copy to koi

- this directory (`scripts/vision-test/`: `run_vision_tests.py`, `gguf_min.py`, `ref_gemma4v.py`)
- `/tmp/spark-loom/pkg-vision.tgz`, extracted to a package dir `PKG` (so `PKG/program/vision_encoder.loom` exists)
- the real vision mmproj `mmproj-Spark-X2.6-4B-vision-v3-F16.gguf` (1.19 GB, full data)
- the wheel `hrx_loom-0.3.0-py3-none-win_amd64.whl` from PyPI (brings `loom-test` / `loom-link`)

## Exact commands on koi (Windows, Python 3.12, no other network needed)

```bat
python -m venv .venv
.venv\Scripts\python -m pip install hrx_loom-0.3.0-py3-none-win_amd64.whl numpy
.venv\Scripts\python run_vision_tests.py --pkg PKG --mmproj mmproj-Spark-X2.6-4B-vision-v3-F16.gguf --out out
```

`loom-test` / `loom-link` are found next to the venv python (`Scripts\`), or pass
`--loom-test C:\...\loom-test.exe --loom-link C:\...\loom-link.exe`. Useful flags:
`--device amdgpu` (default), `--arch gfx11` (default; `gfx12` launches the `_rdna4` twins),
`--images 512x512:red,512x512:gradient` (default), `--units-only`, `--stub --compile-only`
(CPU-builder sanity: random stub-shaped weights, loom-link compile only, NumPy ref still runs).

## What it runs

1. **Unit cases** (`units.loom`, executed by `loom-test` on the device): one `check.case` per vision
   kernel the package ships — the D=72 8-wide norms (`v_norm_rmsw_72` / `v_norm_rms_72`, the kernels
   the generator change touched), `v_norm_{rmsw,rms}_1152`, `v_std_affine_1152` ((x - bias) * scale),
   `v_avgpool3_1152`, `v_pos_xy_1152`, `v_pixels_*_x2m1`, `v_im2col_16_raster`, the gemma-halves RoPE,
   `v_attn_72x16_*` (full bidirectional, scale 1.0), `v_ew_add`, `v_ew_gate_gelu_tanh`,
   `v_row_scale_f16`, all five f16 GEMMs, `v_copy` — each vs NumPy with `check.expect.approximate`.
2. **Encoder replay** (`encoder.loom`): the package's own `vision_encode` command body
   (program/vision_encoder.loom) is replayed verbatim as a `check.case` per synthetic image
   (512x512 solid red, 512x512 gradient; 64-byte device input header + RGB u8, so on-device bicubic
   resize is covered too). All 356 mmproj weights are bound by name from the real GGUF. Stage
   buffers are dumped with `check.file.write.npy` right after the producing launch: patch embed+pos,
   after layer 0, after the last (27th) layer, after 3x3 pool, after `std_affine`, after the
   weightless RMSNorm, and the projector output.
3. **Comparison**: `ref_gemma4v.py` (llama.cpp `clip.cpp` gemma4v semantics + mtmd preprocessing:
   size rule align 48 / 70..1120 tokens / bicubic half-away-from-zero) runs in NumPy on the same
   images with the same weights; `report.json` + a printed table give max/mean abs error, max rel
   error and cosine per stage, so the first diverging stage is visible.

Expected on a correct package: all unit cases PASS; stage max_rel ≲ 0.05 and out cosine ≥ 0.999
(the starter's `test_encoder.py` gate is per-row cosine ≥ 0.999 at atol 0.05 / rtol 5e-2).

## CPU-builder sanity (here, no GPU)

```bash
python run_vision_tests.py --pkg /tmp/spark-loom/work-v/pkg \
  --mmproj /tmp/spark-loom/mmproj-Spark-X2.6-4B-vision-v3-F16.gguf \
  --out OUT --stub --compile-only
```

writes `units.loom` / `encoder.loom`, compiles both with `loom-link` (must print OK), replays the
command (660 launches per image case, 27 layers, T=1089 / M=121 for 512x512) and runs the NumPy
reference on stub-shaped random weights (no kernel execution, no GPU).
