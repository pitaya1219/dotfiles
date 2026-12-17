---
name: loom-migrate-model
description: Decide whether and how to move a model that runs on koi (llama.cpp, ROCm, Vulkan, audio.cpp) to AMD Loom served by Gufo, and run the minimum acceptance check. Use before migrating any koi model to Loom, for "can model X run on Loom", or when comparing Loom with the current engine.
user-invocable: true
version: 1.1.0
---

# Migrate a koi model to Loom (via Gufo)

Gufo behind llama-swap serves Loom packages from a local directory. This skill is the decision and acceptance layer; the mechanics of building a package from a fine-tuned GGUF are in `loom-package-finetuned-gguf` (read it for any custom GGUF, vision tower or drafter).

## 1. Is it worth it? (ask before any work)

Loom's measured edge on Strix Halo: **prefill 2-4x faster** than llama.cpp; decode is equal or slower unless a drafter runs. Spark-X2.6-4B on koi (ADR 0030): prefill ~2,800 vs 740-1,400 tok/s, decode 83-129 with the drafter vs 60 without (llama.cpp + DSpark was 83-99). Move a model when its traffic is prefill-heavy (long inputs, agents re-sending context) or when it must share the Gufo swap group; otherwise stay.
Also: Loom packages through Gufo cover text and vision input; there are no ASR/TTS or image-generation packages (gufo-org/gufo#2069 tracks native Loom support), and a tool-bearing request loses the drafter (gufo#1334).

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

Worked example — Spark-X2.6-4B-Vision on koi (homelab ADR 0030): 1-5 passed against the production llama.cpp server: load, chat, tool call and image identical; `reasoning_effort` medium/low/high/none all accepted; drafter on/off identical at temperature 0; decode 83-129 tok/s with the drafter vs 60 without, prefill ~2,800 vs 740-1,400.

## 4. Tier 2 (only when the decision is open or the model changed meaningfully)

20 long Japanese answers for simplified-Chinese / Hangul leaks and loops (`ink_check.py`-style: zh in content, other scripts, `finish`), a thinking-budget check (`--reasoning-budget N` is enforced by Gufo's loom runner with the package's `</think>`; test with `reasoning_budget_tokens: 200` in a request), the golden gates of `loom-benchmark` (GPU host), and a comparison on the owner's own evaluation set. A `finish=length` rate that equals production's is the model, not the port.

## 5. Gates that CPU-only builds miss (add these to any package build)

- `check_symbols.py` (undefined `@symbol`): the starter omits a value helper for BF16 embeddings.
- `check_param_views.py --pkg`: each parameter file against every program.
- **Target-aware compile** (the verifier koi runs against `amdgpu-rdna3-5`): size/symbol checks pass while `TARGET/059` (e.g. a GEMM that needs n >= 64 called with 16 rows in the drafter verify path) only appears at load on koi. Use the `check_target.py`/compile entry from `loom-package-finetuned-gguf` when present; otherwise treat the first koi load as the gate.
- Odd widths (not a multiple of 32) are where hand-patched kernels break silently.

## 6. koi mechanics

Everything on koi goes through ansible/WinRM with a `.ps1` copied by `win_copy` and run by `-File`; trial server = own task, own port, own firewall rule, removed afterwards. Gufo cannot reach Hugging Face from koi (`connect_failed`): download with PowerShell `HttpClient` and serve local directories. Package layout: `<dir>/model.json` with the GGUFs under `parameter/` by the exact names in `model.json`. A Loom package is a different `gufo serve` model per llama-swap entry, and a Loom model cannot share a `gufo serve` process with a non-Loom one. Production wiring (llama-swap entries, proxy routing) is done and verified on koi: see "Production on koi" below.

A failed load can leave the instance broken: after an `insufficient_memory` 503 the Loom model may answer 500 `loom: reset: CANCELLED` until it is unloaded — `POST http://koi:11440/api/models/unload/<model>` (`GET /running` lists what is up). koi's host RAM (15.6 GB) is shared by every Gufo model and other processes: free RAM first (retiring the old server frees its ~2.6 GB), then unload. Before adding a model beside others, check per-process RAM (`Get-Process | sort WorkingSet64`).

## 7. Production on koi

Verified on koi (homelab PR #761, ADR 0030): Spark-X2.6-4B-Vision runs in production from Gufo behind llama-swap (port 11440) as a Loom package, under the same model name. The wiring lives in the homelab repo's `infra/roles/gufo_model` (inventory: `infra/inventory/host_vars/koi/workload.yml`):

- The programs-only package tgz ships from the role's `files/loom/`, its sha256 pinned in the inventory (`gufo_model_server_loom_packages`), and is extracted on koi to `<models_dir>\<name>\`. The GGUF parameter files `model.json` names are hard-linked into `<package>\parameter\` from where the old llama.cpp server kept them (`parameters: [{source, file, checksum|size}]`, literal absolute paths; verified by pinned sha256 or size).
- A model entry takes `loom_package` instead of `model_file`, plus `dspark_model` (renders `--speculative dspark --dspark-model <package>\parameter\<file>`; without it Gufo loads the package with `speculative=off`), `image: true` to advertise image input, and `group`.
- The entry needs its own group in `gufo_model_server_swap_groups`, non-exclusive with `persistent: true` (e.g. `spark: {swap: false, exclusive: false, persistent: true}`): the default `gufo` group is exclusive and would evict it, and an exclusive group would stop the `gufo` models on load.
- `--reasoning-budget 6000` and the server-side sampling defaults go in the entry's `extra_args` (request-level sampling still wins).

Retiring the old llama.cpp server: Ansible never stops processes or deletes files, so after applying, by hand on koi: stop the process (match its port, not its name), unregister its scheduled tasks (including the control UI's `ai-control-stop-<engine>`), remove its firewall rule, delete its directory; then remove the engine from llm-proxy and the control UI. The way back is git history — the project deletes retired roles instead of keeping them disabled (Spark #762/#763).

## 8. Delegation

A vibe worker is confined to its clone, has no koi access and no GPU: give it the CPU part (stubs of the GGUF headers, build, checks, procedure notes) and run everything on koi yourself. Give it the real error text from koi when a load fails; its CPU checks do not cover the target compile.
