---
name: loom-migrate-model
description: Decide whether and how to move a model that runs on koi (llama.cpp, ROCm, Vulkan, audio.cpp) to AMD Loom served by Gufo, and run the minimum acceptance check. Use before migrating any koi model to Loom, for "can model X run on Loom", or when comparing Loom with the current engine.
user-invocable: true
version: 1.0.0
---

# Migrate a koi model to Loom (via Gufo)

Gufo (llama-swap in front, one model group with swap) serves Loom packages from a local directory. This skill is the decision and acceptance layer; the mechanics of building a package from a fine-tuned GGUF are in `loom-package-finetuned-gguf` (read it for any custom GGUF, vision tower or drafter).

## 1. Is it worth it? (ask before any work)

Loom's measured edge on Strix Halo: **prefill 2-4x faster** than llama.cpp; decode is equal or slower unless a drafter runs. Spark-X2.6-4B: prefill 2,850 vs 740-1,400 tok/s, decode 54-62 vs 83-99 tok/s (production has its DSpark drafter). Move a model when its traffic is prefill-heavy (long inputs, agents re-sending context) or when it must share the Gufo swap group; otherwise stay.
Also: Gufo's loom provider is text-only (no ASR/TTS/image generation packages yet; tracking gufo-org/gufo#2069), and a tool-bearing request loses the drafter (gufo#1334).

## 2. Classify (CPU only, minutes)

| Case | What it needs |
|---|---|
| A published `loom-fun/...-loom` package exists for the same GGUF | fetch package + the GGUF it names (`model.json` origin), serve the local dir |
| Same architecture, different weights/quant (fine-tune, LoRA merge, requantize) | `loom-package-finetuned-gguf` |
| Vision tower | same skill, "Image input"; supported families gemma4v, qwen3vl_merger, qwen2.5vl_merger, muse-glimmer; anything else is a new-arch job |
| Drafter (DFlash/MTP/DSpark) | build with `--draft`; DSpark needs the patch in the finetuned skill; check the target-aware compile (below) |
| New architecture | `loom-kb` topic `new-arch`; large, needs the GPU host throughout: decide with the owner first |
| Audio (ASR/TTS) | not servable through Gufo today |

Quick route: `kb.py route --arch <arch> --device strix-halo --topic porting`; list loom-fun packages with the HF API.

## 3. Acceptance, tier 1 (default; every migration)

Run on a trial port beside production (own scheduled task, port and firewall rule; never kill by process name):

1. **Loads**: `gufo serve llm --model <package dir> ...` reaches `load_completed`. Every failure so far surfaced here.
2. **Simple request**: one chat answer, one tool call, and for vision a solid-colour 1024x1024 image plus one with text; compare with production.
3. **Fixed prompts against production, temperature 0**: 5 short prompts (Japanese chat, code, a tool call, a long-context question, an image if any); compare the first ~100 tokens token-by-token or by eye. Catches numerics that are slightly wrong but not garbage.
4. **Drafter only**: same request with the drafter on and with `--speculative off` must give identical output at temperature 0.
5. **One speed number** (prefill and decode on a ~14k-token prompt) so the "is it worth it" question has data.

Done = 1-5 pass. Record the numbers; do not run the long suites.

## 4. Tier 2 (only when the decision is open or the model changed meaningfully)

20 long Japanese answers for simplified-Chinese / Hangul leaks and loops (`ink_check.py`-style: zh in content, other scripts, `finish`), a thinking-budget check (`--reasoning-budget N` is enforced by Gufo's loom runner with the package's `</think>`; test with `reasoning_budget_tokens: 200` in a request), the golden gates of `loom-benchmark` (GPU host), and a comparison on the owner's own evaluation set. A `finish=length` rate that equals production's is the model, not the port.

## 5. Gates that CPU-only builds miss (add these to any package build)

- `check_symbols.py` (undefined `@symbol`): the starter omits a value helper for BF16 embeddings.
- `check_param_views.py --pkg`: each parameter file against every program.
- **Target-aware compile** (the verifier koi runs against `amdgpu-rdna3-5`): size/symbol checks pass while `TARGET/059` (e.g. a GEMM that needs n >= 64 called with 16 rows in the drafter verify path) only appears at load on koi. Use the `check_target.py`/compile entry from `loom-package-finetuned-gguf` when present; otherwise treat the first koi load as the gate.
- Odd widths (not a multiple of 32) are where hand-patched kernels break silently.

## 6. koi mechanics

Everything on koi goes through ansible/WinRM with a `.ps1` copied by `win_copy` and run by `-File`; trial server = own task, own port, own firewall rule, removed afterwards. Gufo cannot reach Hugging Face from koi (`connect_failed`): download with PowerShell `HttpClient` and serve local directories. Package layout: `<dir>/model.json` with the GGUFs under `parameter/` by the exact names in `model.json`. Production wiring (llama-swap entries, proxy routing, ADR) is the homelab repo's `gufo_model` role: follow `docs/adr/0028`/`0029` and the inventory in `infra/inventory/host_vars/koi/workload.yml`; a Loom package is a different `gufo serve` model per llama-swap entry, and a Loom model cannot share a `gufo serve` process with a non-Loom one.

## 7. Delegation

A vibe worker is confined to its clone, has no koi access and no GPU: give it the CPU part (stubs of the GGUF headers, build, checks, procedure notes) and run everything on koi yourself. Give it the real error text from koi when a load fails; its CPU checks do not cover the target compile.
