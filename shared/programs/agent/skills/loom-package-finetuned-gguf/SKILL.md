---
name: loom-package-finetuned-gguf
description: Turn a fine-tuned or LoRA-merged GGUF (same architecture as a published loom-fun package, different per-tensor quant types) into an AMD Loom package and serve it with Gufo on a Strix Halo host (koi). Use when a new training result must run on Loom, when a base Loom package fails to load a re-quantized GGUF ("requires N bytes ... but its entry has M"), or for "symbol is referenced but not defined" at program compilation.
user-invocable: true
version: 1.1.0
---

# Package a fine-tuned GGUF for Loom

A Loom package holds **programs, not weights**: `model.json` names the weights as a parameter file
(`parameter/<name>.gguf`) and the programs are a static per-layer unroll whose kernels depend on each
tensor's GGUF quant type. A LoRA merge re-quantizes per tensor (a Q4_K_M file mixes Q4_K/Q6_K/Q8_0/BF16/F32),
so the published package of the *base* GGUF cannot load it. Regenerate the programs for the actual
layout; nothing else changes (same arch, names and shapes).

Works the same from Claude, Vibe and Pi: only shell and the loom plugin's skills tree are needed.
Worked example: Spark-X2.6-4B (arch `spark2_5`) LoRA v1, base package `loom-fun/bartowski-Spark-X2.6-4B-loom`.

## Where things run

| Step | Host | Why |
|---|---|---|
| inspect, build, symbol checks | any Linux box, **CPU only**, header-only GGUF stub | no GPU needed; the build reads the tensor table, not weights |
| serve, kernel tests, quality, speed | the Strix Halo host (koi, Windows, Gufo) | needs gfx1151 |

A delegated worker (vibe) is confined to its clone and has no access to koi: delegate the CPU part, run the koi part yourself.

## Procedure

Locate the loom plugin once: `SKILL=$(dirname $(dirname $(dirname $(find ~/.claude/plugins/cache/loom -path '*skills/loom-port-llm/SKILL.md' | head -1))))` (the plugin root; `$SKILL/skills` holds `loom-port-llm`, `loom-setup`, `loom-kb`; plugin `loom@loom` from `loom-fun/loom-skills`; another agent: any checkout of that repo).
Read `loom-port-llm/SKILL.md` and `kb.py route --arch <arch> --device strix-halo --topic porting,program-abi` first.

```bash
SK=$SKILL/skills
S=<this skill>/scripts                          # the four scripts below
export LOOM_ROOT=/tmp/<work>/loom LOOM_KB_ROOT=$SK/loom-kb; T=$LOOM_ROOT/.tools/bin/python
W=/tmp/<work>/work; mkdir -p $W/gguf $W/tok

# 0. SDK once (hrx-loom at the version in loom-setup/sdk.json). No ensurepip on the host: python3 -m venv --without-pip + get-pip.py wrapper, pass PYTHON=<wrapper>.
bash $SK/loom-setup/scripts/install_loom.sh $LOOM_ROOT

# 1. Header-only stub of the real GGUF (sparse, real size). Reading 25 MB from the front of the file is enough (gzip it if it crosses WinRM).
python3 $S/stub_from_gguf.py <header-or-real.gguf> $W/gguf/<name>.gguf
# 2. Reference package: tokenizer.json + cfg reference. A fine-tune GGUF usually has no tokenizer.
hf download loom-fun/<base>-loom --local-dir /tmp/<work>/ref; cp /tmp/<work>/ref/tokenizer.json $W/tok/
# 3. Inspect (every "chat OK" must pass; "no kernels" means an unsupported quant type), then apply the reference's reviewed cfg.
cd $W
$T -I $SK/loom-port-llm/find_reference.py rank gguf/*.gguf --top 100 -o reference.json
$T -I $SK/loom-port-llm/starter/inspect_gguf.py gguf/*.gguf cfg.json
$T -I $SK/loom-port-llm/find_reference.py apply cfg.json reference.json --pick loom-fun/<base>-loom
# 4. Build (CPU): programs for this layout.
LOOM_ROOT=$LOOM_ROOT FROM=build STOP_AFTER=build bash $SK/loom-port-llm/port.sh local/<name> $W 8160 56 local/<model-id>
# 5. Fix + gate (CPU). Run on the new package AND on the reference (the reference must pass).
export SKILL                                     # check_symbols/patch read the starter from $SKILL/skills/loom-port-llm/starter
python3 $S/patch_missing_helpers.py $W/pkg/program/llm.loom
python3 $S/check_param_views.py $W/gguf/*.gguf $W/pkg/program/llm.loom      # tensor size == program view, 0 problems
python3 $S/check_symbols.py $W/pkg; python3 $S/check_symbols.py /tmp/<work>/ref
tar czf pkg.tgz -C $W/pkg .
```

On koi (PowerShell through ansible/WinRM): extract the tarball to a package dir, copy the real GGUF to
`<pkg>/parameter/<exact name in model.json>`, then `gufo serve llm --model <pkg dir> --context 32768 --sessions 1 --host … --port <free port>`.
Gufo's loom provider loads a **local package directory** (`loader ... load_completed`, ~2 s). Check chat, a tool call, speed and a long Japanese answer set; compare against the production server on the same prompts. Serving a package in production behind llama-swap (the `gufo_model` role, own swap group) is wired and verified on koi: see `loom-migrate-model`, "Production on koi".


## Image input (a fine-tuned vision projector)

Verified on Spark-X2.6-4B: text + image output identical to the production llama.cpp server (colour and text-in-image checks, 1024x1024).

```bash
# header-only stub of the mmproj as in step 1, then, instead of nothing, after inspect (step 3):
$T -I $SK/loom-port-llm/starter/vision/add_vision.py cfg.json local/<name> <mmproj stub>
# prints VISION_RESULT {family, encoder, out}; supported families: gemma4v, qwen3vl_merger, qwen2.5vl_merger, muse-glimmer
```

- The package then lists the mmproj as a second parameter file (`parameters.vision`); drop it into `parameter/` next to the model GGUF. `check_param_views.py --pkg <pkg>` checks every parameter file of the package against every program.
- Compare the projector's tensors against the family's validated reference (shapes, `clip.projector_type`, which optional tensors exist). Spark's tower (27 blocks, E1152, head_dim 72, `v.std_bias`/`v.std_scale`) was outside the stock starter: it stopped at an assert (QK-norm width 72 is not a multiple of 32) and at `std_bias/std_scale not implemented`. `scripts/starter-vision-gemma4v-26b.patch` is the fix, applied to a **copy** of the starter (never edit the plugin cache); build with that copy's `build.py`.
- **The first version of that patch produced garbage images and nothing on CPU caught it**: the norm weights were still viewed as `view<Gx32xf32>` while the load used 8-wide vectors, so a 72-element buffer was read with stride 32 (every layer's attention broken). Symptom: image tokens counted correctly, text-only fine, image answers empty/nonsense. Odd widths (anything not a multiple of 32) are the risk: check each generated view against the width the loads use.
- Debug order for a wrong image answer: (1) a solid-colour 1024x1024 image against the production server; (2) `scripts/vision-test/run_vision_tests.py` on koi (hrx-loom win_amd64 wheel in a venv: per-stage max/mean error against the NumPy reference `ref_gemma4v.py`, first diverging stage visible) before touching kernels by hand.
- Loom's gemma4v size rule is 70-1120 image tokens, llama.cpp production used 256-1120: small images give different token counts.


## Speculative decoding (drafter)

Verified: Spark's DSpark drafter (arch `dflash`, ~372 MB Q4_K_M) runs in Gufo 0.42.0 on a Loom package; output with the drafter is identical to `--speculative off` at temperature 0 (5 prompts), decode 83-129 vs 60 tok/s.

- Build from the (vision-patched) starter copy with `--draft dflash --drafter <drafter GGUF stub> --draft-depth 3`. The drafter GGUF needs `scripts/starter-dspark-spark.patch` (no qk-norm tensors, `fc_norm`, per-head `attn_gate`, gelu); apply it to the starter copy with `patch -p1`.
- The drafter becomes a third parameter file by name. **Gufo does not enable it from the card**: serve with `--speculative dspark --dspark-model <path>`; the load log's `speculative=off` is the tell. Tool-bearing requests do not draft (gufo#1334).
- **`TARGET/059` at load** (`g_gemm_q4_k_store ... n_arg requires [64, 262144] but known facts prove [16, 16]`): the patch first sent the drafter's 16-output `attn_gate` through the GEMM path; tiny projections must use `lin_mv`. Size and symbol checks cannot see this; `scripts/check_target.py PKG_DIR_OR_TGZ` drives the SDK compiler (`libloomc.so`) with the target profile on CPU and reproduces the koi error. Run it on every package (and on one that is known to load).
- Spec gate on koi: same prompts, temperature 0, drafter on vs off, output identical; draft_n / draft_n_accepted from the response `timings`.

## Things that went wrong (and why)

- **"weight 'X' requires N bytes from checkpoint source zero, but its entry has M"**: the package was built for another quant layout. Rebuild from the actual GGUF (this skill); `check_param_views.py` reproduces the error on CPU.
- **"symbol '@g_bf16_values' is referenced but not defined" (SYMBOL/002)**: starter generator bug (`gen_llm.py`): the value helper for the embedding/head format is emitted only when a *matrix* uses that format. A GGUF with a BF16 `token_embd` and no BF16 matrices hits it. Not a library symbol. `patch_missing_helpers.py` inserts the starter's own helper block; the upstream change is described in `patch_missing_helpers.py`. The worker's own "all formats handled" report missed it because size checks do not resolve symbols: always run `check_symbols.py` (uses the SDK's `loom-link`).
- **`gufo model install loom-fun/...` fails with `connect_failed`** on koi although PowerShell reaches Hugging Face. Fetch the package files and the base GGUF with PowerShell and serve the local directory instead.
- **Big `Invoke-WebRequest -OutFile` stays at 0 bytes** for minutes. Use `System.Net.Http.HttpClient` with `ResponseHeadersRead` and a manual copy loop; verify the sha256.
- **`Start-Process`, `-Command "& ..."` in a scheduled-task argument, or background jobs launched over WinRM do not survive / mis-quote.** Copy a `.ps1` to koi (`ansible.windows.win_copy`) and run it by `-File`; for a trial server use its own task, port and firewall rule, and remove them afterwards. Never kill by process name: match the port in the command line.
- **Loom is not Linux-only on koi, but its generator is**: `port.sh`/`build.py` are bash/Python; keep generation off koi, ship only the 2 MB package.
- **Drafter silently off**: without `--speculative dspark --dspark-model` Gufo loads a Loom package with `speculative=off` in the load log, and decode drops (Spark: 60 vs 83-129 tok/s). Production passes the flags through the model entry's `dspark_model` (see `loom-migrate-model`, "Production on koi").
- **`insufficient_memory` 503, then 500 `loom: reset: CANCELLED` on every request**: a Loom instance that failed to load on a RAM-tight host stays broken until it is unloaded (`POST http://koi:11440/api/models/unload/<model>`); free host RAM first, then unload. Details in `loom-migrate-model`, "koi mechanics".
- A GGUF re-quantized by hand needs nothing special: per-tensor types may differ, shapes and names must not. A tensor with a type outside `starter/formats.py` needs the `program-abi` "new quant format" recipe.

## Check list before reporting success

`check_symbols.py` and `check_target.py` OK on the package and the reference; `check_param_views.py` 0 problems; koi `load_completed`; chat + tool call work; long-answer leak test (zh/Hangul) and speed measured against the production server; the real GGUF's sha256 recorded.
