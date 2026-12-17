#!/usr/bin/env python3
"""CPU check: a package's command programs compile for a GPU target, i.e. the target-aware
verification the serving host (loom-serve/Gufo) runs at program load. This is the class of
error reported as
    program/llm.loom:29761:3: error [TARGET/059]: target 'amdgpu-rdna3-5' export 'g_gemm_q4_k_store'
        config 'amdgpu.rdna3_5.core' rejected 'index.assume' in '@g_gemm_q4_k_store':
        predicate 'range' on 'n_arg' requires range [64, 262144] but known facts prove range [16, 16]
Symbol/view/link checks pass on CPU without a target, but only the target verifier knows the
per-export launch constraints (index.assume predicates vs. the facts a call site proves), so a
package can link clean and still fail to load on the GPU host.

Usage:
    check_target.py PKG_DIR_OR_TGZ [--sdk LOOM_ROOT] [--target amdgpu:gfx1151]
                    [--config key=value ...] [--tokens N] [--keep]

PKG_DIR_OR_TGZ is an extracted package (contains model.json) or its .tgz. The check drives the
hrx-loom SDK's own compiler library (LOOM_ROOT, default /tmp/spark-loom/loom) through ctypes, the
same path the host takes in loom/src/loom/runtime/program/jit.c — no GPU, no weight data:
  1. loom-link --mode=link of the model.json program inputs with --library libraries and every
     command.def symbol as --root, to bytecode (link mode keeps the library definitions the
     command programs call; merge mode would drop them);
  2. loomc_cmd_program_product_build_module over that module with the command programs as root
     symbols, the variant/preset config bindings and the target profile selected from the target
     environment (amdgpu:gfx1151 -> the 'amdgpu-rdna3-5' descriptor set);
  3. every kernel request the product build publishes is deserialized and compiled with
     loomc_compile_module (config_flags=REQUIRE_RESOLVED, one target specialization per root
     symbol), which runs the target verifier on each export. Any diagnostic fails the check.

Config bindings come from the package itself: config.def defaults and the model.json variant
config, plus the chat preset execution (rows -> llm.spans/epoch_spans/width,
context_capacity -> llm.context, prefill_capacity -> llm.tokens/epoch_tokens; the preset's
prefill capacity is what makes GEMM branches reachable, e.g. llm.tokens>=64 in the drafter
propose). --tokens overrides llm.tokens/epoch_tokens, --config adds/overrides any key.
llm.pool, vision.width/height and the prep keys have no model.json source and default to the
values the generator logs (KV pool 327680, 896x896 image, one prep block/input).
"""
import ctypes as C
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

# ---- minimal loomc C API bindings (ABI per hrx-loom v0.3.x loom/binding/c/include/loomc/*.h) ----

class SV(C.Structure):
    _fields_ = [("data", C.c_char_p), ("size", C.c_size_t)]

class Allocator(C.Structure):
    _fields_ = [("self", C.c_void_p), ("ctl", C.c_void_p)]

STATUS = C.c_void_p
HOST_SIZE = C.c_size_t
STRUCT_TYPE = C.c_int

def sv(b):
    if isinstance(b, str):
        b = b.encode()
    return SV(b, len(b)) if b else SV(None, 0)

class ConfigBinding(C.Structure):
    _fields_ = [("key", SV), ("value", SV)]

class ConfigOptions(C.Structure):
    _fields_ = [("bindings", C.POINTER(ConfigBinding)), ("binding_count", HOST_SIZE),
                ("json_object", SV), ("flags", C.c_uint32)]

class ContextTargetOptions(C.Structure):
    _fields_ = [("type", STRUCT_TYPE), ("structure_size", HOST_SIZE),
                ("next", C.c_void_p), ("target_environment", C.c_void_p)]

class ContextOptions(C.Structure):
    _fields_ = [("type", STRUCT_TYPE), ("structure_size", HOST_SIZE),
                ("next", C.c_void_p), ("source_retention", C.c_int)]

class TargetPipelineOptions(C.Structure):
    _fields_ = [("type", STRUCT_TYPE), ("structure_size", HOST_SIZE), ("next", C.c_void_p),
                ("identifier", SV), ("kind", C.c_int), ("control_flow_lowering", C.c_int),
                ("source_to_low_max_errors", C.c_uint32), ("reserved", C.c_uint32),
                ("source_to_low_diagnostic_flags", C.c_uint32)]

class TargetSpecialization(C.Structure):
    _fields_ = [("function_symbol", SV), ("target_profile", C.c_void_p)]

class TargetSpecializationOptions(C.Structure):
    _fields_ = [("type", STRUCT_TYPE), ("structure_size", HOST_SIZE), ("next", C.c_void_p),
                ("specializations", C.POINTER(TargetSpecialization)),
                ("specialization_count", HOST_SIZE),
                ("target_bindings", C.c_void_p), ("target_binding_count", HOST_SIZE)]

class CompileOptions(C.Structure):
    _fields_ = [("type", STRUCT_TYPE), ("structure_size", HOST_SIZE), ("next", C.c_void_p),
                ("module_name", SV), ("artifact_flags", C.c_uint32),
                ("config_flags", C.c_uint32), ("config_module", C.c_void_p)]

class RequestSink(C.Structure):
    _fields_ = [("publish", C.c_void_p), ("user_data", C.c_void_p)]

class CmdProgramModuleOptions(C.Structure):
    _fields_ = [("type", STRUCT_TYPE), ("structure_size", HOST_SIZE), ("next", C.c_void_p),
                ("library_index", C.c_void_p), ("provider_name", SV),
                ("root_symbols", C.POINTER(SV)), ("root_symbol_count", HOST_SIZE),
                ("flags", C.c_uint32), ("artifact_flags", C.c_uint32),
                ("config", ConfigOptions), ("target_profile", C.c_void_p),
                ("request_sink", RequestSink)]

class Diagnostic(C.Structure):
    _fields_ = [("severity", C.c_int), ("code", SV), ("export_name", SV),
                ("message", SV), ("formatted_text", SV)]

T_CONTEXT_OPTIONS = 3
T_COMPILE_OPTIONS = 10
T_CONTEXT_TARGET_OPTIONS = 12
T_TARGET_PIPELINE_OPTIONS = 13
T_TARGET_SPECIALIZATION_OPTIONS = 16
T_CMD_PROGRAM_MODULE_OPTIONS = 49
CONFIG_REQUIRE_RESOLVED = 1


def load_lib(lib_path):
    lib = C.CDLL(lib_path)

    def fn(name, restype, argtypes):
        f = getattr(lib, name)
        f.restype = restype
        f.argtypes = argtypes
        return f

    lib.fn_allocator_system = fn("loomc_allocator_system", Allocator, [])
    lib.fn_workspace_create = fn("loomc_workspace_create", STATUS, [C.c_void_p, Allocator, C.POINTER(C.c_void_p)])
    lib.fn_workspace_release = fn("loomc_workspace_release", None, [C.c_void_p])
    lib.fn_env_create = fn("loomc_target_environment_create_configured", STATUS, [Allocator, C.POINTER(C.c_void_p)])
    lib.fn_env_release = fn("loomc_target_environment_release", None, [C.c_void_p])
    lib.fn_profile_select = fn("loomc_target_profile_select", STATUS, [C.c_void_p, SV, Allocator, C.POINTER(C.c_void_p)])
    lib.fn_profile_release = fn("loomc_target_profile_release", None, [C.c_void_p])
    lib.fn_context_create = fn("loomc_context_create", STATUS, [C.POINTER(ContextOptions), Allocator, C.POINTER(C.c_void_p)])
    lib.fn_context_release = fn("loomc_context_release", None, [C.c_void_p])
    lib.fn_compiler_create = fn("loomc_compiler_create", STATUS, [C.c_void_p, C.c_void_p, Allocator, C.POINTER(C.c_void_p)])
    lib.fn_compiler_release = fn("loomc_compiler_release", None, [C.c_void_p])
    lib.fn_pipeline_create = fn("loomc_pass_program_create_from_target_pipeline", STATUS,
                                [C.c_void_p, C.POINTER(TargetPipelineOptions), Allocator, C.POINTER(C.c_void_p), C.POINTER(C.c_void_p)])
    lib.fn_pipeline_release = fn("loomc_pass_program_release", None, [C.c_void_p])
    lib.fn_module_deserialize_path = fn("loomc_module_deserialize_from_path", STATUS,
                                        [C.c_void_p, C.c_void_p, SV, C.c_void_p, Allocator, C.POINTER(C.c_void_p), C.POINTER(C.c_void_p)])
    lib.fn_module_deserialize_request = fn("loomc_module_deserialize_request", STATUS,
                                          [C.c_void_p, C.c_void_p, C.c_void_p, Allocator, C.POINTER(C.c_void_p), C.POINTER(SV), C.POINTER(C.c_void_p)])
    lib.fn_module_release = fn("loomc_module_release", None, [C.c_void_p])
    lib.fn_compile_module = fn("loomc_compile_module", STATUS,
                               [C.c_void_p, C.c_void_p, C.c_void_p, C.c_void_p, C.POINTER(CompileOptions), Allocator, C.POINTER(C.c_void_p)])
    lib.fn_product_build_module = fn("loomc_cmd_program_product_build_module", STATUS,
                                    [C.c_void_p, C.c_void_p, C.POINTER(CmdProgramModuleOptions), Allocator, C.POINTER(C.c_void_p), C.POINTER(C.c_void_p)])
    lib.fn_product_release = fn("loomc_product_release", None, [C.c_void_p])
    lib.fn_request_root_count = fn("loomc_request_root_count", HOST_SIZE, [C.c_void_p])
    lib.fn_request_release = fn("loomc_request_release", None, [C.c_void_p])
    lib.fn_result_succeeded = fn("loomc_result_succeeded", C.c_bool, [C.c_void_p])
    lib.fn_result_diag_count = fn("loomc_result_diagnostic_count", HOST_SIZE, [C.c_void_p])
    lib.fn_result_diag_at = fn("loomc_result_diagnostic_at", C.POINTER(Diagnostic), [C.c_void_p, HOST_SIZE])
    lib.fn_result_release = fn("loomc_result_release", None, [C.c_void_p])
    lib.fn_status_format = fn("loomc_status_format", C.c_bool, [STATUS, HOST_SIZE, C.c_char_p, C.POINTER(HOST_SIZE)])
    return lib


def status_ok(s):
    return not s


def status_text(lib, s):
    if status_ok(s):
        return "OK"
    buf = C.create_string_buffer(4096)
    n = HOST_SIZE(0)
    if lib.fn_status_format(s, 4096, buf, C.byref(n)):
        return buf.raw[:n.value].decode("utf-8", "replace")
    return f"status code {C.cast(s, C.c_void_p).value & 0x1F}"


def print_result(lib, tag, result, failures):
    if not result:
        return
    n = lib.fn_result_diag_count(result)
    for i in range(n):
        d = lib.fn_result_diag_at(result, i)
        if not d:
            continue
        d = d.contents
        code = (d.code.data or b"").decode("utf-8", "replace")
        exp = (d.export_name.data or b"").decode("utf-8", "replace")
        text = (d.formatted_text.data or d.message.data or b"").decode("utf-8", "replace")
        if not text.endswith("\n"):
            text += "\n"
        line = f"[{tag}] {code} export '{exp}': {text}" if exp else f"[{tag}] {code}: {text}"
        sys.stderr.write(line)
        if d.severity >= 2:  # error
            failures.append(line)


# ---- package model ----

# command.def public target(@device) @llm_advance() launch(...) — capture the command
# name (the @name() immediately followed by launch(), not the target @device)
COMMAND_DEF_RE = re.compile(r'\bcommand\.def\b[^\n]*?@(\w+)\s*\(\s*\)\s*launch\s*\(')
CONFIG_DECL_RE = re.compile(r'\bconfig\.decl\s+@([\w.]+)\s*:\s*(?:%\w+\s*:\s*)?(\w+)(?:\s+where\s*\[range\(%\w+,\s*(\d+),\s*(\d+)\)])?')
CONFIG_DEF_RE = re.compile(r'\bconfig\.def\s+@([\w.]+)\s*=\s*([^:]+):\s*(\w+)')


def package_files(pkg_dir):
    files = []
    for sub in ("program", "gen"):
        d = os.path.join(pkg_dir, sub)
        if os.path.isdir(d):
            files += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith(".loom")]
    for f in sorted(os.listdir(pkg_dir)):
        if f.endswith(".loom"):
            files.append(os.path.join(pkg_dir, f))
    return files


def command_roots(pkg_dir):
    roots = []
    for path in package_files(pkg_dir):
        with open(path, "r", errors="replace") as fh:
            for m in COMMAND_DEF_RE.finditer(fh.read()):
                if m.group(1) not in roots:
                    roots.append(m.group(1))
    return roots


def config_decls(pkg_dir):
    """key -> (type, lo, hi) from config.decl (range optional); config.def defaults key -> value."""
    decls, defs = {}, {}
    for path in package_files(pkg_dir):
        with open(path, "r", errors="replace") as fh:
            text = fh.read()
        for m in CONFIG_DECL_RE.finditer(text):
            decls[m.group(1)] = (m.group(2), int(m.group(3) or 0), int(m.group(4) or 0))
        for m in CONFIG_DEF_RE.finditer(text):
            defs[m.group(1)] = m.group(2).strip()
    return decls, defs


def derive_configs(pkg_dir, model, overrides, tokens_override):
    decls, defs = config_decls(pkg_dir)
    cfg = {}
    for k, v in defs.items():
        cfg[k] = v
    variant = model.get("variants", {}).get("gguf", {})
    vcfg = (variant.get("services", {}).get("chat", {}) or {}).get("config", {}) or {}
    for k, v in vcfg.items():
        cfg[k] = "true" if v is True else "false" if v is False else str(v)
    preset = (model.get("presets", {}).get("chat", {}) or {}).get("execution", {}) or {}
    rows = int(preset.get("rows", 4))
    context = int(preset.get("context_capacity", 262144))
    prefill = int(preset.get("prefill_capacity", 1024))
    if tokens_override is not None:
        prefill = int(tokens_override)
    derived = {
        "llm.spans": str(rows), "llm.epoch_spans": str(rows), "llm.width": str(rows),
        "llm.context": str(context), "llm.tokens": str(prefill), "llm.epoch_tokens": str(prefill),
        "llm.pool": "327680", "llm.gated": "0",
        "vision.width": "896", "vision.height": "896",
        "llm.prep_blocks": "1", "llm.prep_input": "1",
    }
    for k in decls:
        if k in derived:
            cfg[k] = derived[k]
        elif k not in cfg:
            typ, lo, hi = decls[k]
            if typ == "i1":
                cfg[k] = "false"
            else:
                cfg[k] = str(lo if lo else 0)
    # clamp derived values into declared ranges
    for k, (typ, lo, hi) in decls.items():
        if k in cfg and typ == "index" and hi:
            v = int(cfg[k])
            cfg[k] = str(min(max(v, lo), hi))
    for kv in overrides:
        k, _, v = kv.partition("=")
        cfg[k.strip().lstrip("@")] = v.strip()
    return cfg


def link_module(pkg_dir, model, link_bin, out_path):
    src = model["programs"]["source"]
    inputs, libs = [], []
    for e in src.get("inputs", []):
        inputs.append(e["path"] if isinstance(e, dict) else e)
    libs = src.get("libraries", [])
    roots = command_roots(pkg_dir)
    if not roots:
        sys.exit("check_target.py: no command.def roots found in " + pkg_dir)
    cmd = [link_bin, "--mode=link", "--from=text", "--to=bc", "--output=" + out_path]
    for r in roots:
        cmd.append("--root=@" + r)
    cmd += [os.path.join(pkg_dir, i) for i in inputs]
    for l in libs:
        cmd.append("--library=" + os.path.join(pkg_dir, l))
    proc = subprocess.run(cmd, cwd=pkg_dir, capture_output=True, text=True)
    if proc.returncode != 0 or not os.path.exists(out_path):
        sys.stderr.write(proc.stdout + proc.stderr)
        sys.exit(f"check_target.py: loom-link failed ({proc.returncode})")
    return roots


def run_target_check(lib_path, module_path, roots, configs, target):
    lib = load_lib(lib_path)
    allocator = lib.fn_allocator_system()
    ws = C.c_void_p()
    s = lib.fn_workspace_create(None, allocator, C.byref(ws))
    assert status_ok(s), status_text(lib, s)
    env = C.c_void_p()
    s = lib.fn_env_create(allocator, C.byref(env))
    assert status_ok(s), status_text(lib, s)
    profile = C.c_void_p()
    s = lib.fn_profile_select(env, sv(target), allocator, C.byref(profile))
    assert status_ok(s), f"profile select {target}: {status_text(lib, s)}"

    cto = ContextTargetOptions(type=T_CONTEXT_TARGET_OPTIONS, structure_size=C.sizeof(ContextTargetOptions),
                              next=None, target_environment=env)
    copt = ContextOptions(type=T_CONTEXT_OPTIONS, structure_size=C.sizeof(ContextOptions),
                          next=C.cast(C.byref(cto), C.c_void_p), source_retention=0)
    context = C.c_void_p()
    s = lib.fn_context_create(C.byref(copt), allocator, C.byref(context))
    assert status_ok(s), status_text(lib, s)
    compiler = C.c_void_p()
    s = lib.fn_compiler_create(context, None, allocator, C.byref(compiler))
    assert status_ok(s), status_text(lib, s)
    popts = TargetPipelineOptions(type=T_TARGET_PIPELINE_OPTIONS, structure_size=C.sizeof(TargetPipelineOptions),
                                  next=None, identifier=sv(None), kind=0, control_flow_lowering=0,
                                  source_to_low_max_errors=0, reserved=0, source_to_low_diagnostic_flags=0)
    pipeline, presult = C.c_void_p(), C.c_void_p()
    s = lib.fn_pipeline_create(context, C.byref(popts), allocator, C.byref(pipeline), C.byref(presult))
    assert status_ok(s), status_text(lib, s)
    failures = []
    print_result(lib, "pipeline", presult, failures)
    lib.fn_result_release(presult)

    module, mresult = C.c_void_p(), C.c_void_p()
    s = lib.fn_module_deserialize_path(context, ws, sv(module_path), None, allocator, C.byref(module), C.byref(mresult))
    if not status_ok(s):
        sys.stderr.write("deserialize: " + status_text(lib, s) + "\n")
    print_result(lib, "deserialize", mresult, failures)
    lib.fn_result_release(mresult)
    assert status_ok(s) and module.value, "module deserialize failed"

    state = {"lib": lib, "allocator": allocator, "context": context, "workspace": ws,
             "compiler": compiler, "pipeline": pipeline, "profile": profile, "failures": failures}

    def publish(user_data, request):
        # The sink callback must return a NULL status to keep the walk going; a non-null
        # status is treated as a loomc STATUS object by the caller and crashes when formatted.
        # Failures are recorded via the result diagnostics instead.
        try:
            lib_ = state["lib"]
            root_count = lib_.fn_request_root_count(request)
            root_names = (SV * root_count)() if root_count else None
            module2 = C.c_void_p()
            result = C.c_void_p()
            s = lib_.fn_module_deserialize_request(state["context"], state["workspace"], request, state["allocator"],
                                                  C.byref(module2), root_names, C.byref(result))
            if not status_ok(s):
                sys.stderr.write(f"[request] deserialize: {status_text(lib_, s)}\n")
                print_result(lib_, "request", result, failures)
                lib_.fn_result_release(result)
                lib_.fn_request_release(request)
                return None
            lib_.fn_result_release(result)
            result = C.c_void_p()
            names = []
            if root_names:
                for i in range(root_count):
                    names.append(root_names[i].data[:root_names[i].size] if root_names[i].data else b"")
            specs = (TargetSpecialization * max(root_count, 1))()
            for i in range(root_count):
                specs[i].function_symbol = SV(names[i], len(names[i]))
                specs[i].target_profile = state["profile"]
            spec_opts = TargetSpecializationOptions(
                type=T_TARGET_SPECIALIZATION_OPTIONS, structure_size=C.sizeof(TargetSpecializationOptions),
                next=None, specializations=specs, specialization_count=root_count,
                target_bindings=None, target_binding_count=0)
            copts = CompileOptions(type=T_COMPILE_OPTIONS, structure_size=C.sizeof(CompileOptions),
                                   next=C.cast(C.byref(spec_opts), C.c_void_p), module_name=sv(None),
                                   artifact_flags=0, config_flags=CONFIG_REQUIRE_RESOLVED, config_module=None)
            s = lib_.fn_compile_module(state["compiler"], state["workspace"], state["pipeline"], module2, C.byref(copts),
                                       state["allocator"], C.byref(result))
            ok = status_ok(s) and lib_.fn_result_succeeded(result)
            if not status_ok(s):
                sys.stderr.write(f"[kernel-request] compile: {status_text(lib_, s)}\n")
            print_result(lib_, "kernel-request", result, failures)
            if not ok:
                sys.stderr.write(f"[kernel-request] FAILED roots={[n.decode() for n in names]}\n")
            lib_.fn_result_release(result)
            lib_.fn_module_release(module2)
            lib_.fn_request_release(request)
        except Exception as e:  # never propagate through the C callback
            sys.stderr.write(f"[request] internal error: {e}\n")
            failures.append(f"[request] internal error: {e}")
        return None

    publish_cb = C.CFUNCTYPE(STATUS, C.c_void_p, C.c_void_p)(publish)

    bindings = (ConfigBinding * max(len(configs), 1))()
    for i, (k, v) in enumerate(sorted(configs.items())):
        bindings[i].key = sv(k)
        bindings[i].value = sv(v)
    cfg = ConfigOptions(bindings=bindings, binding_count=len(configs), json_object=sv(None), flags=0)
    root_views = (SV * len(roots))(*[sv(r) for r in roots])
    sink = RequestSink(publish=C.cast(publish_cb, C.c_void_p), user_data=None)
    popts2 = CmdProgramModuleOptions(
        type=T_CMD_PROGRAM_MODULE_OPTIONS, structure_size=C.sizeof(CmdProgramModuleOptions), next=None,
        library_index=None, provider_name=sv(None), root_symbols=root_views, root_symbol_count=len(roots),
        flags=0, artifact_flags=0, config=cfg, target_profile=profile, request_sink=sink)
    product, result = C.c_void_p(), C.c_void_p()
    s = lib.fn_product_build_module(ws, module, C.byref(popts2), allocator, C.byref(product), C.byref(result))
    if not status_ok(s):
        sys.stderr.write("product build: " + status_text(lib, s) + "\n")
    print_result(lib, "product", result, failures)
    ok = status_ok(s) and lib.fn_result_succeeded(result)
    lib.fn_result_release(result)
    if product.value:
        lib.fn_product_release(product)
    lib.fn_module_release(module)
    lib.fn_pipeline_release(pipeline)
    lib.fn_compiler_release(compiler)
    lib.fn_context_release(context)
    lib.fn_profile_release(profile)
    lib.fn_env_release(env)
    lib.fn_workspace_release(ws)
    return ok and not failures, failures


def main():
    args = sys.argv[1:]
    sdk = os.environ.get("LOOM_ROOT", "/tmp/spark-loom/loom")
    target = "amdgpu:gfx1151"
    overrides, tokens_override, keep = [], None, False
    positional = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--sdk":
            i += 1
            sdk = args[i]
        elif a.startswith("--sdk="):
            sdk = a.split("=", 1)[1]
        elif a == "--target":
            i += 1
            target = args[i]
        elif a.startswith("--target="):
            target = a.split("=", 1)[1]
        elif a == "--config":
            i += 1
            overrides.append(args[i])
        elif a.startswith("--config="):
            overrides.append(a.split("=", 1)[1])
        elif a == "--tokens":
            i += 1
            tokens_override = args[i]
        elif a.startswith("--tokens="):
            tokens_override = a.split("=", 1)[1]
        elif a == "--keep":
            keep = True
        else:
            positional.append(a)
        i += 1
    if not positional:
        sys.exit(__doc__)
    pkg_path = positional[0]

    tmp = None
    pkg_dir = pkg_path
    if os.path.isdir(pkg_path):
        if not os.path.exists(os.path.join(pkg_dir, "model.json")):
            sys.exit(f"check_target.py: {pkg_path} is a directory without model.json")
    elif tarfile.is_tarfile(pkg_path):
        tmp = tempfile.mkdtemp(prefix="check-target-")
        with tarfile.open(pkg_path) as tf:
            tf.extractall(tmp)
        candidates = [os.path.join(tmp, d) for d in os.listdir(tmp)]
        roots = [d for d in candidates if os.path.isdir(d) and os.path.exists(os.path.join(d, "model.json"))]
        pkg_dir = roots[0] if roots else tmp
    else:
        sys.exit(f"check_target.py: {pkg_path} is neither a package directory nor a .tgz")

    link_bin = None
    libloomc = None
    for d in (os.path.join(sdk, ".venv", "bin"), os.path.join(sdk, ".tools", "bin"), os.path.join(sdk, "bin")):
        if link_bin is None and os.path.exists(os.path.join(d, "loom-link")):
            link_bin = os.path.join(d, "loom-link")
        if libloomc is None and os.path.exists(os.path.join(d, "libloomc.so")):
            libloomc = os.path.join(d, "libloomc.so")
    if link_bin is None or libloomc is None:
        sys.exit("check_target.py: no hrx-loom SDK found (set LOOM_ROOT or --sdk): need loom-link and libloomc.so")

    with open(os.path.join(pkg_dir, "model.json")) as fh:
        model = json.load(fh)
    configs = derive_configs(pkg_dir, model, overrides, tokens_override)

    workdir = tempfile.mkdtemp(prefix="check-target-link-")
    try:
        module_path = os.path.join(workdir, "linked.loombc")
        roots = link_module(pkg_dir, model, link_bin, module_path)
        print(f"package={pkg_dir} target={target} roots={roots}")
        print("config: " + " ".join(f"{k}={v}" for k, v in sorted(configs.items())))
        ok, failures = run_target_check(libloomc, module_path, roots, configs, target)
        print(f"{'OK' if ok else 'FAIL'} target={target} package={pkg_path} roots={len(roots)} "
              f"diagnostics={len(failures)}")
        return 0 if ok else 1
    finally:
        if not keep:
            shutil.rmtree(workdir, ignore_errors=True)
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
