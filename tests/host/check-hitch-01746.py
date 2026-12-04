#!/usr/bin/env python3
"""madeira-m5 0.1.746: hitch elimination for Elden Ring + Seamless Co-op (audit of build 745's log, 2026-12-02 21-11-59).

  1. Converter + DXIL-cache warm-up off the game thread (madeira_ir_unix.mm, MADEIRA_IR_REQ_WARM): the converter's dlopen and the
     DXIL cache's index (readdir + stat of 20,472 entries) ran on the game thread of the first runtime conversion, 70 s in, inside a
     window the game ran at 1.4 fps. D3D12 device creation now sends a warm-up request; the service runs the same two pthread_once bodies on a
     detached thread of its own, so a conversion that arrives first runs or waits for them exactly as before.
  2. The DXIL cache's size-bound eviction runs on a background thread (one at a time, mad_dxc_prune_claim) instead of the storing
     game thread (with the cache at 504 of 512 MB the next store would have unlinked ~4,900 files inline).
  3. pso-drawn-set + pso-async: a pipeline the drawn set holds is queued to D3D12PsoAsync once the pipeline is complete (after
     pso_QI, before the creation's own reference drops) instead of a Metal build inside CreateGraphicsPipelineState; DXIL
     tessellation / geometry-emulation pipelines stay built at creation (their success decides what the pipeline becomes) and are
     flagged in the new slow-creation line; pso-async prints its totals in every periodic report.
  4. Per-list inflight release inside merged ExecuteCommandLists replays (mad_ecl_run_ex): each list's count drops as soon as the
     replay is done with that list, so list_Reset no longer waits for every list merged after it; list_Reset and
     mad_list_wait_idle read the count with acquire; the yield phase is bounded by time; ring-rewind commits are counted.
  5. FEX code buffer: 128 MB cannot come out of the 640 MB pool + region C without new VA on the measured layout (budget cap 16 MB;
     the caller's own 64 MB buffer as credit gives 80 MB), so nothing is granted differently; the first 8 asks of 64 MB or more dump
     the carve map (log only) so the next playtest shows the exact layout.
  6. Instrumentation: CreateGraphicsPipelineState over 15 ms (tid, total, conversion, Metal build, tessellation flag), converter
     load ms and DXIL index ms + entries with the thread that paid.

Checks: source pins for every change, then host C builds of the real extracted code:
  a. mad_ecl_run_ex over a stubbed replay: each list is released right after its own replay (and after a 48-list commit that
     follows it), refused lists at once, a list submitted twice once per replay, captures / sync diagnostics and the caller-owned
     path keep the old behaviour, and the pre-scans (lazy flush, prebuild) still see every list held.
  b. mad_list_wait_idle with a fake clock: no Sleep(1) inside the 4 ms yield window, Sleep(1) after it (counted), acquire loads.
  c. the background prune: real mad_dxc_store / mad_dxc_prune_main / mad_dxc_prune over a real directory while reader threads load
     and writer threads store: the prune never runs on the storing thread, never twice at once, a load is a valid entry or a miss,
     and the cache ends under its bound.
  d. the warm-up: one detached thread, converter before DXIL index, every concurrent converter sees both done exactly once, a
     second request starts nothing, a failed thread creation lets the next request try again.
  e. the carve-map summary: offset order, adjacent free runs, own live bytes, the retire-credit verdict without overflow.
"""
from pathlib import Path
import os, re, shutil, subprocess, sys, tempfile

root = Path(__file__).resolve().parents[2]
pe = (root / "madeira-d3d12/src/pe/madeira_d3d12.c").read_text(encoding="utf-8")
mm = (root / "madeira-d3d12/src/unix/madeira_ir_unix.mm").read_text(encoding="utf-8")
dxh_path = root / "madeira-d3d12/src/unix/madeira_dxil_cache.h"
dxh = dxh_path.read_text(encoding="utf-8")
abi = (root / "madeira-d3d12/src/madeira_ir_abi.h").read_text(encoding="utf-8")
vio = (root / "build/ntdll-unix/virtual_ios.c").read_text(encoding="utf-8")
workflow = (root / ".github/workflows/build-m5-ipa.yml").read_text(encoding="utf-8")
build_number = (root / "docs/local-build/BUILD-NUMBER").read_text(encoding="utf-8").strip()
ok = True


def check(what, cond, why=""):
    global ok
    print(("ok   " if cond else "FAIL ") + what + ("" if cond or not why else f" -- {why}"))
    ok &= bool(cond)


def definition(text, name):
    """The function's definition (never a prototype), braces matched."""
    m = re.search(r"^(?:extern \"C\" )?static [^;\n]*\b" + re.escape(name) + r"\([^;{]*\)\s*\{", text, re.M)
    if not m:
        m = re.search(r"^extern \"C\" [^;\n]*\b" + re.escape(name) + r"\([^;{]*\)\s*\{", text, re.M)
    if not m:
        return ""
    depth, i = 0, text.index("{", m.end() - 1)
    while i < len(text):
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[m.start():i + 1] + "\n"
        i += 1
    return ""


def in_order(text, *parts):
    at = 0
    for p in parts:
        at = text.find(p, at)
        if at < 0:
            return False
        at += len(p)
    return True


def nocomment(text):
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def region(text, tag):
    a = text.find("/* " + tag + ":begin")
    b = text.find("/* " + tag + ":end */")
    return text[text.index("\n", a) + 1:b] if a >= 0 and b > a else ""


# ---- 1. source pins ------------------------------------------------------------------------------------------------------------
check("build number is 746 or later (0.1.747 list-handoff builds on this)", build_number.isdigit() and int(build_number) >= 746, build_number)
check("the m5 workflow runs this check right after check-cef-rehold-and-walk.py",
      "python3 tests/host/check-cef-rehold-and-walk.py\n          python3 tests/host/check-hitch-01746.py\n" in workflow)

# 1a. warm-up
check("ABI: MADEIRA_IR_REQ_WARM is a distinct request value", re.search(r"#define MADEIRA_IR_REQ_WARM 0x4d52574du", abi) is not None)
impl = definition(mm, "madeira_ir_convert_impl")
check("service: a warm-up request (dxil 0, length 0, root_flags MADEIRA_IR_REQ_WARM) returns before the converter's pthread_once "
      "and before the container classifier",
      in_order(impl, "if (a && !a->dxil && !a->dxil_len && a->root_flags == MADEIRA_IR_REQ_WARM) {", "return mad_ir_warm_start(a);",
               "pthread_once(&g_ir_once, ir_load_once);", "mad_classify_container("))
warm_main = definition(mm, "mad_ir_warm_main")
check("warm-up thread: the converter first, then (only when it loaded) the DXIL cache index and pack, all through the same "
      "pthread_once a conversion uses",
      in_order(warm_main, "t_mad_ir_warm = 1;", "pthread_once(&g_ir_once, ir_load_once);", "if (g_ir.ready) {",
               "pthread_once(&g_dxc_once, mad_dxc_init_once);", "if (g_dxc_disk_on) (void)mad_dxc_pack();"))
warm_start = definition(mm, "mad_ir_warm_start")
check("warm-up start: one thread per process (CAS), the flag cleared again when no thread could start, never a synchronous load",
      in_order(warm_start, "__atomic_compare_exchange_n(&g_ir_warm_started, &idle, 1", "mad_ir_spawn(mad_ir_warm_main)",
               "__atomic_store_n(&g_ir_warm_started, 0, __ATOMIC_RELEASE);", "a->ret_status = MADEIRA_IR_OK;")
      and "pthread_once" not in warm_start and "ir_load_once" not in warm_start)
spawn = definition(mm, "mad_ir_spawn")
check("service threads are detached pthreads (no Wine thread, no guest stack)",
      "PTHREAD_CREATE_DETACHED" in spawn and "pthread_create(&th, &at, fn, NULL)" in spawn)
check("converter load logs its ms and the thread that paid",
      "converter ready (runtime DXIL conversion) in %.1f ms on %s" in mm and "mad_ir_ms_since(&t0), mad_ir_payer());" in mm)
init_once = definition(mm, "mad_dxc_init_once")
check("DXIL index logs entries, KB, ms and the thread that paid; held apart from a background prune",
      in_order(init_once, "pthread_mutex_lock(&g_dxc_prune_lock);", "mad_dxc_prune(dir, MAD_DXC_EXT", "pthread_mutex_unlock(&g_dxc_prune_lock);",
               "indexed in %.0f ms on %s"))
ir_warm = definition(pe, "mad_ir_warm")
check("runtime: device creation sends the warm-up once to the service itself (never through the shader cache), bcd.cfg ir-warm",
      in_order(ir_warm, "if (InterlockedExchange(&sent, 1)) return;", 'mad_cfg_int_pe("ir-warm", 1)', "a.root_flags = MADEIRA_IR_REQ_WARM;",
               "MadeiraIRConvert(&a);") and "mad_ir_convert_cached" not in ir_warm.split("MadeiraIRConvert(&a);")[0]
      and 'd3d12_log("[madeira-d3d12] device created: %s\\n", MadeiraD3D12GetBuildMarker());\n    if (SUCCEEDED(hr)) mad_ir_warm();' in pe)

# 1b. background prune
store = definition(mm, "mad_dxc_store")
check("mad_dxc_store never prunes inline: it claims the one prune and hands it to a thread (released again if none starts)",
      "mad_dxc_prune(" not in store and "trylock" not in store and
      in_order(store, "mad_dxc_prune_claim(total, g_dxc_cap, &g_dxc_prune_busy)", "!mad_ir_spawn(mad_dxc_prune_main)",
               "mad_dxc_prune_release(&g_dxc_prune_busy);"))
prune_main = definition(mm, "mad_dxc_prune_main")
check("the prune thread holds g_dxc_prune_lock only around the walk, publishes the bytes, then releases the claim",
      in_order(prune_main, "pthread_mutex_lock(&g_dxc_prune_lock);", "mad_dxc_prune(dir, MAD_DXC_EXT, g_dxc_cap, g_dxc_target",
               "__atomic_store_n(&g_dxc_bytes, left", "pthread_mutex_unlock(&g_dxc_prune_lock);", "(background, %.0f ms)",
               "mad_dxc_prune_release(&g_dxc_prune_busy);"))
dxil_region = mm[mm.index("static pthread_once_t g_dxc_once = PTHREAD_ONCE_INIT;"):mm.index("/* Pipelines are created from several threads at once")]
check("the DXIL cache region check-shader-pack.py compiles holds the timing helpers and the prune, not the warm-up (which needs "
      "the converter's own once and state)",
      "static __thread int t_mad_ir_warm;" in dxil_region and "static double mad_ir_ms_since(const struct timespec *t0)\n{" in dxil_region
      and "static void *mad_dxc_prune_main(void *arg)" in dxil_region and "mad_ir_warm_main" not in dxil_region
      and "g_ir_once" not in dxil_region
      and mm.index("static void *mad_ir_warm_main(void *arg)") < mm.index('extern "C" int madeira_ir_convert_impl('))
check("mad_dxc_prune_claim / _release live in the plain-C cache header",
      "static inline int mad_dxc_prune_claim(uint64_t total, uint64_t cap, int *busy)" in dxh
      and "static inline void mad_dxc_prune_release(int *busy)" in dxh)

# 1c. drawn set + pso-async, tessellation, reports, slow-creation line
gps_only = definition(pe, "device_CreateGraphicsPipelineState_impl")
gps_impl = definition(pe, "mad_gps_fill") + gps_only
check("drawn-set membership is decided before the libraries are let go (the key leaves the function handles out)",
      in_order(gps_impl, "ds_hit = mad_pds_has(p->drawn_key);", "ds_async = ds_hit && mad_pso_async_on();",
               "if (p->vs_fn == (obj_handle_t)1 || p->ps_fn == (obj_handle_t)1) {")
      and gps_impl.count("mad_pds_has(") == 1 and gps_impl.count("mad_pso_drawn_key(") == 1
      and "r.vertex_function = 0; r.fragment_function = 0;" in definition(pe, "mad_pso_drawn_key"))
check("with pso-async a drawn-set pipeline is NOT built at creation: marked noted, no pso-warm, its libraries kept from the final drop",
      in_order(gps_impl, "if (ds_async) {", "p->drawn_noted = 1;", "} else if (ds_hit) {", "mad_new_render_pipeline(d->mtl_device, &p->rp",
               "InterlockedIncrement(&g_pds_eager);", "if (p->lazy && !p->lz && !ds_async) mad_pso_warm(")
      and "if (lz_on && p->lazy && !p->rps && !p->lz && !ds_async && mad_lzlib_can_drop(p, &lzv, &lzp)) mad_lzlib_drop(p, &lzv, &lzp);" in gps_impl)
check("it is queued after the pipeline is complete (depth-stencil, raster, var_lock, final drop) and pso_QI succeeded, "
      "before the creation's own reference drops",
      nocomment(gps_only).count("mad_pso_async_queue(") in (1, 3) and
      in_order(gps_impl, "InitializeCriticalSection(&p->var_lock);", "p->dsso = MTLDevice_newDepthStencilState(", "mad_lzlib_drop(p, &lzv, &lzp);",
               "hr = pso_QI((ID3D12PipelineState *)p, riid, out);", "if (ds_async && SUCCEEDED(hr)) {",
               "if (mad_pso_async_queue(p, 0)) InterlockedIncrement(&g_pds_async);", "else InterlockedIncrement(&g_pds_async_full);",
               "pso_Release((ID3D12PipelineState *)p);\n    return hr;\n}"))
realize = definition(pe, "mad_pso_realize")
check("the worker's build reads the libraries back when they were let go, and pso-drawn-set's note skips a pipeline built for the set",
      "if (!p->lz || mad_lzlib_restore(p))" in realize and "if (built) { MemoryBarrier(); p->rps = built; }" in realize
      and "InterlockedExchange(&p->drawn_noted, 1)) return;" in definition(pe, "mad_pds_note"))
check("a draw before the build promotes it and is skipped (unchanged draw-time path)",
      "slot = __atomic_load_n(&p->async_q, __ATOMIC_ACQUIRE);" in definition(pe, "mad_pso_async_queue")
      and "mad_pa_append(&g_pa_draw, item);" in definition(pe, "mad_pso_async_queue"))
check("DXIL tessellation / geometry-emulation pipelines keep their synchronous creation branch, timed and flagged for the slow-creation line",
      in_order(gps_impl, "if (p->gs_emu) {", "UINT64 b0 = mad_tick();", "p->rps = MTLDevice_newGeometryEmulationPipelineState(d->mtl_device, &mp, &ge, &err);",
               "if (gps) { gps->build += (LONG64)(mad_tick() - b0); gps->tess = 1; }", "if (!p->rps && p->gs_emu == 2) {", "p->gs_emu = 0;",
               "if (!p->gs_emu && !p->has_tess && !gs_object_library) {")
      and gps_impl.count("gps->tess = 1;") == 3)
report = pe[pe.find('"[perf] pso-drawn-set: %ld keys loaded'):]
check("pso-drawn-set's report counts the queued and the queue-full pipelines; pso-async prints its totals in every report",
      in_order(pe, '"[perf] pso-drawn-set: %ld keys loaded', "%ld queued to D3D12PsoAsync at",
               "(long)g_pds_async, (long)g_pds_async_full", "if (g_pso_async > 0)", '"[perf] pso-async (cumulative): %ld pipelines built off the render thread',
               "(long)g_pa_built, (long)g_pa_failed"))
wrap = definition(pe, "device_CreateGraphicsPipelineState")
check("slow-creation line: a per-call probe in this thread's TLS slot around the impl, logged over 15 ms with tid, conversion, "
      "Metal build and tessellation, capped",
      "#define MAD_GPS_SLOW_MS 15" in pe and
      in_order(wrap, "TlsSetValue((DWORD)slot, &pr);", "hr = device_CreateGraphicsPipelineState_impl(This, desc, riid, out);",
               "TlsSetValue((DWORD)slot, NULL);", "if (s <= 32 || !(s % 100))", "tid %04lx %.1f ms (conversion %.1f ms, Metal build %.1f ms%s%s%s",
               'pr.tess ? ", tessellation/geometry built at creation" : ""')
      and "if (g_gps_tls >= 0) { struct mad_gps_probe *pr = mad_gps_probe_cur(); if (pr) pr->conv += (LONG64)(mad_tick() - k0); }" in definition(pe, "mad_ir_convert_cached")
      and "if (g_gps_tls >= 0) mad_gps_add_build((LONG64)(mad_tick() - t0));" in definition(pe, "mad_new_render_pipeline")
      and "graphics creations took over %d ms (worst %.0f ms)" in definition(pe, "mad_pso_time_report"))

# 1d. per-list inflight release
ecl_ex = definition(pe, "mad_ecl_run_ex")
worker = definition(pe, "mad_sub_worker")
check("the submission worker lets the replay release each list and only drops the references itself",
      worker.count("mad_ecl_run_ex(") == 2 and worker.count(", 1);") >= 2 and "inflight" not in worker.replace("inflight as soon", "")
      and worker.count("list_Release((ID3D12GraphicsCommandList *)") == 2)
check("mad_ecl_run_ex releases a list when refused (3 ways) and after its replay (after any 48-list commit), and the whole batch at "
      "the end under captures / sync diagnostics",
      ecl_ex.count("mad_ecl_release_list(lists, i, rel_each);") == 4 and
      in_order(ecl_ex, "if (g_sd_state < 0) mad_sync_diag_load();", "const int rel_each = rel_inflight && !g_capture_on && g_sd_state <= 0;",
               "mad_exec_list(q, l, q->open_cb);", "mad_queue_flush(q);   /* bound the batch */", "mad_ecl_release_list(lists, i, rel_each);",
               "if (rel_inflight && !rel_each)", "for (UINT i = 0; i < count; i++) mad_ecl_release_list(lists, i, 1);"))
check("the caller-owned path releases nothing (mad_ecl_run passes 0); ExecuteCommandLists still counts each list it queues",
      "mad_ecl_run_ex(This, count, lists, 0);" in definition(pe, "mad_ecl_run")
      and "InterlockedIncrement(&l->inflight);" in definition(pe, "queue_ExecuteCommandLists"))
check("list_Reset reads inflight with acquire (0.1.747: down to the lend's own count, check-list-handoff-01747.py)",
      "if (__atomic_load_n(&l->inflight, __ATOMIC_ACQUIRE) > floor) mad_list_wait_idle(l, floor);" in definition(pe, "list_Reset"))
check("the ring rewind's commit of a still-open batch is timed into the ml1120 line",
      in_order(definition(pe, "mad_list_rings_rewind"), "UINT64 t0 = mad_tick();", "mad_queue_flush(q);",
               "InterlockedExchangeAdd64(&g_perf_rewind_ticks", "InterlockedIncrement(&g_perf_rewinds);")
      and "then committing the list's still-open batch %.2f ms (%.1f)" in pe)

# 1e. FEX carve map
carve_region = region(vio, "pool-carve-map-test")
dump = definition(vio, "ios_tail_carve_map_dump")
check("carve map: a pure summary in its own test region, and a dump that only logs (first 8 asks of 64 MB or more, under the "
      "carve lock)",
      "static void ios_tail_carve_map_sum(" in carve_region and "static int ios_carve_map_credit_covers(" in carve_region
      and in_order(dump, "if (ask < 0x4000000 || __atomic_add_fetch( &dumps, 1, __ATOMIC_RELAXED ) > 8) return;",
                   "pthread_mutex_lock( &ios_tail_carve_lock );", "ios_tail_carve_map_sum(", "dprintf(", "pthread_mutex_unlock( &ios_tail_carve_lock );")
      and dump.count("return") == 1 and "ios_tail_carves[" not in dump.replace("&ios_tail_carves[order[i]]", ""))
check("carve map at the budget cap's refusal and at a big grant; no code-buffer cap or grant changed",
      in_order(vio, "so FEX halves down rev=ml480\\n\"", 'ios_tail_carve_map_dump( "refusing", alloc_size, cap, carve_peb );',
               "return STATUS_NO_MEMORY;")
      and 'ios_tail_carve_map_dump( "granting", alloc_size, budget_cap, carve_peb );' in vio
      and "while (cap < 128u * 1024 * 1024 && cap * 2 <= room) cap *= 2;" in definition(vio, "ios_pool_code_cap"))

# ---- 2. host builds -----------------------------------------------------------------------------------------------------------
cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
WIN = os.name == "nt"

# A Windows host has no POSIX headers: these stand in for what the extracted code uses (threads, directories, files).
WIN_SHIM = {
    "pthread.h": r'''
#pragma once
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <process.h>
typedef SRWLOCK pthread_mutex_t;
#define PTHREAD_MUTEX_INITIALIZER SRWLOCK_INIT
static inline int pthread_mutex_lock(pthread_mutex_t *m) { AcquireSRWLockExclusive(m); return 0; }
static inline int pthread_mutex_unlock(pthread_mutex_t *m) { ReleaseSRWLockExclusive(m); return 0; }
typedef INIT_ONCE pthread_once_t;
#define PTHREAD_ONCE_INIT INIT_ONCE_STATIC_INIT
static BOOL CALLBACK shim_once_cb(PINIT_ONCE o, PVOID fn, PVOID *ctx) { (void)o; (void)ctx; ((void (*)(void))fn)(); return TRUE; }
static inline int pthread_once(pthread_once_t *o, void (*fn)(void)) { InitOnceExecuteOnce(o, shim_once_cb, (PVOID)fn, NULL); return 0; }
typedef HANDLE pthread_t;
typedef struct { int detached; } pthread_attr_t;
#define PTHREAD_CREATE_DETACHED 1
static inline int pthread_attr_init(pthread_attr_t *a) { a->detached = 0; return 0; }
static inline int pthread_attr_setdetachstate(pthread_attr_t *a, int d) { a->detached = d; return 0; }
static inline int pthread_attr_destroy(pthread_attr_t *a) { (void)a; return 0; }
struct shim_start { void *(*fn)(void *); void *arg; };
static unsigned __stdcall shim_thread(void *p) { struct shim_start s = *(struct shim_start *)p; free(p); s.fn(s.arg); return 0; }
static inline int pthread_create(pthread_t *t, const pthread_attr_t *a, void *(*fn)(void *), void *arg) {
    struct shim_start *s = (struct shim_start *)malloc(sizeof *s); uintptr_t h;
    if (!s) return 12;
    s->fn = fn; s->arg = arg;
    h = _beginthreadex(NULL, 0, shim_thread, s, 0, NULL);
    if (!h) { free(s); return 11; }
    if (a && a->detached) { CloseHandle((HANDLE)h); *t = NULL; } else *t = (HANDLE)h;
    return 0;
}
static inline int pthread_join(pthread_t t, void **r) { (void)r; WaitForSingleObject(t, INFINITE); CloseHandle(t); return 0; }
static inline unsigned long shim_self(void) { return GetCurrentThreadId(); }
''',
    "dirent.h": r'''
#pragma once
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdlib.h>
#include <stdio.h>
struct dirent { char d_name[MAX_PATH]; };
typedef struct { HANDLE h; WIN32_FIND_DATAA fd; int first; struct dirent de; } DIR;
static inline DIR *opendir(const char *dir) {
    char pat[MAX_PATH + 4]; DIR *d = (DIR *)calloc(1, sizeof *d);
    if (!d) return NULL;
    snprintf(pat, sizeof pat, "%s\\*", dir);
    d->h = FindFirstFileA(pat, &d->fd);
    if (d->h == INVALID_HANDLE_VALUE) { free(d); return NULL; }
    d->first = 1;
    return d;
}
static inline struct dirent *readdir(DIR *d) {
    if (!d->first && !FindNextFileA(d->h, &d->fd)) return NULL;
    d->first = 0;
    snprintf(d->de.d_name, sizeof d->de.d_name, "%s", d->fd.cFileName);
    return &d->de;
}
static inline int closedir(DIR *d) { FindClose(d->h); free(d); return 0; }
''',
    "unistd.h": r'''
#pragma once
#include <io.h>
#include <process.h>
#include <fcntl.h>
#include <direct.h>
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#define read _read
#define write _write
#define close _close
#define unlink _unlink
#define getpid _getpid
#define open(p, f, ...) _open((p), (f) | _O_BINARY, ##__VA_ARGS__)
#define rename(a, b) (MoveFileExA((a), (b), MOVEFILE_REPLACE_EXISTING) ? 0 : -1)
#define mkdir(d, m) _mkdir(d)
typedef long long ssize_t;
''',
    "sys/time.h": r'''
#pragma once
#include <sys/utime.h>
#include <time.h>
#define utimes(p, t) _utime((p), NULL)
#ifndef CLOCK_MONOTONIC
#define CLOCK_MONOTONIC 1
#endif
static inline int clock_gettime(int c, struct timespec *ts) { (void)c; return timespec_get(ts, TIME_UTC) ? 0 : -1; }
''',
}

POSIX_PRE = r'''
#define _CRT_SECURE_NO_WARNINGS
#define _GNU_SOURCE
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <sys/stat.h>
#ifdef _WIN32
#include <unistd.h>
#include <sys/time.h>
#include <pthread.h>
#ifndef S_ISREG
#define S_ISREG(m) (((m) & _S_IFMT) == _S_IFREG)
#endif
#define dprintf(fd, ...) fprintf(stderr, __VA_ARGS__)
#define test_sleep_ms(n) Sleep(n)
#define test_self() ((unsigned long)GetCurrentThreadId())
#else
#include <unistd.h>
#include <sys/time.h>
#include <pthread.h>
#define test_sleep_ms(n) usleep((n) * 1000)
#define test_self() ((unsigned long)(uintptr_t)pthread_self())
#endif
'''


def build_and_run(name, code, args=(), shim=False, include=None):
    with tempfile.TemporaryDirectory() as tmp:
        c = Path(tmp) / (name + ".c")
        exe = Path(tmp) / (name + (".exe" if WIN else ""))
        c.write_text(code, encoding="utf-8")
        cmd = [cc, "-std=gnu11", "-O1", "-g", "-Wall", "-Werror", "-Wno-unused-function", "-Wno-unused-variable"]
        if shim and WIN:
            inc = Path(tmp) / "shim"
            for rel, body in WIN_SHIM.items():
                (inc / rel).parent.mkdir(parents=True, exist_ok=True)
                (inc / rel).write_text(body, encoding="utf-8")
            cmd += ["-I" + str(inc), "-Wno-gnu-zero-variadic-macro-arguments", "-Wno-deprecated-declarations"]
        if include:
            cmd += ["-I" + str(include)]
        if not WIN:
            cmd += ["-pthread"]
        cmd += [str(c), "-o", str(exe)]
        b = subprocess.run(cmd, capture_output=True, text=True)
        if b.returncode:
            return None, b.stdout + b.stderr
        r = subprocess.run([str(exe), *args], capture_output=True, text=True, timeout=180)
        return r, ""


# ---- a. per-list release in mad_ecl_run_ex --------------------------------------------------------------------------------------
ecl_harness = r'''
#define _CRT_SECURE_NO_WARNINGS
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef int32_t LONG; typedef int64_t LONG64; typedef uint64_t UINT64; typedef unsigned UINT; typedef void *obj_handle_t;
typedef struct { int depth; } CRITICAL_SECTION;
typedef struct ID3D12CommandQueue ID3D12CommandQueue;
typedef struct ID3D12CommandList ID3D12CommandList;
static LONG InterlockedDecrement(volatile LONG *p) { return __atomic_sub_fetch(p, 1, __ATOMIC_SEQ_CST); }
static LONG InterlockedIncrement(volatile LONG *p) { return __atomic_add_fetch(p, 1, __ATOMIC_SEQ_CST); }
static LONG InterlockedExchange(volatile LONG *p, LONG v) { return __atomic_exchange_n(p, v, __ATOMIC_SEQ_CST); }
static LONG InterlockedExchangeAdd(volatile LONG *p, LONG v) { return __atomic_fetch_add(p, v, __ATOMIC_SEQ_CST); }
static LONG64 InterlockedCompareExchange64(volatile LONG64 *p, LONG64 x, LONG64 c) { __atomic_compare_exchange_n(p, &c, x, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST); return c; }
static void EnterCriticalSection(CRITICAL_SECTION *c) { c->depth++; }
static void LeaveCriticalSection(CRITICAL_SECTION *c) { c->depth--; }
struct mad_alloc { LONG generation; };
struct mad_list { int closed; struct mad_alloc *alloc; LONG recorded_generation; volatile LONG inflight; int id; int is_view; unsigned nrings; };   /* 0.1.747: + is_view, nrings */
struct mad_device { obj_handle_t resset; LONG resset_dirty; obj_handle_t mtl_queue, gpu_event; int ncap; volatile LONG64 gpu_serial_committed; };
struct mad_rp_carry { obj_handle_t renc, cenc, benc; unsigned npend; };
struct mad_queue { CRITICAL_SECTION submit_lock; struct mad_device *device; int ecl_first_list; struct mad_rp_carry *rp_carry;
                   const struct mad_list *rp_next; ID3D12CommandList *const *rp_lists; UINT rp_nlists, rp_idx; UINT64 rejected, executed;
                   obj_handle_t open_cb, open_ticket; unsigned open_lists, ndef_sigs, rp_ndisc_c; int flush_why_cur, wbi_flush; LONG idle_flush_req; };
struct mad_eb { int unused; };
enum { RS_PREBUILD, RS_LOCK, RS_BATCH, RS_FLUSH };
enum { MAD_FLUSH_CAP48, MAD_FLUSH_GPU_IDLE, MAD_FLUSH_EAGER_KICK, MAD_FLUSH_WBI, MAD_FLUSH_N };
static LONG g_flush_why[MAD_FLUSH_N];
static int g_sd_state, g_capture_on, g_fence_strict, g_upload_guard, g_desc_guard, g_ic_frames, g_cb_eager_kick, g_cc_idle_flush, g_sk_n, g_gpu_sync;
static LONG g_perf_ecl_runs, g_perf_ecl_lists, g_cc_idle_honoured, g_cb_eager_kicks, g_sd_gpu_syncs;
static UINT64 g_cap_bytes, g_capture_frame;

/* the replay, recorded: every list's inflight at each list's replay and at each commit */
static struct mad_list *L[64]; static UINT NL;
static LONG at_exec[64][64]; static int exec_n; static int exec_of[64];
static LONG at_flush[64]; static int flush_n, prescan_bad, fail_cb_once, lock_bad;
static void snap(LONG *row) { for (UINT k = 0; k < NL; k++) row[k] = L[k]->inflight; }
static obj_handle_t NSAutoreleasePool_alloc_init(void) { return 0; }
static void NSObject_release(obj_handle_t o) { (void)o; }
static void NSObject_retain(obj_handle_t o) { (void)o; }
static int mad_rs_on(void) { return 0; }
static UINT64 mad_tick(void) { return 0; }
static void mad_rs_step(int s, UINT64 *t) { (void)s; (void)t; }
static void mad_ecl_flush_if_lazy(struct mad_queue *q, UINT n, ID3D12CommandList *const *l) {
    (void)q; for (UINT k = 0; k < n; k++) if (((struct mad_list *)l[k])->inflight < 1 && g_capture_on >= 0 && L[0]->id != 99) prescan_bad |= 1; }
static void mad_prebuild_lists(UINT n, ID3D12CommandList *const *l) {
    for (UINT k = 0; k < n; k++) if (((struct mad_list *)l[k])->inflight < 1 && L[0]->id != 99) prescan_bad |= 2; }
static struct mad_eb *mad_es_begin(void) { return NULL; }
static void mad_es_finish(struct mad_eb *b) { (void)b; }
static void mad_sync_diag_load(void) { g_sd_state = 0; }
static void d3d12_log(const char *f, ...) { (void)f; }
static void MTLResidencySet_commit(obj_handle_t r) { (void)r; }
static void mad_queue_revive(struct mad_device *d) { (void)d; }
static obj_handle_t mad_batch_cb(obj_handle_t q) { (void)q; if (fail_cb_once) { fail_cb_once = 0; return 0; } return (obj_handle_t)1; }
static void mad_strict_cb_wait(struct mad_device *d, obj_handle_t c) { (void)d; (void)c; }
static obj_handle_t mad_ticket_new(void) { return 0; }
static void mad_rp_close(struct mad_queue *q) { (void)q; }
static void mad_cs_close(struct mad_queue *q) { (void)q; }
static const struct mad_list *mad_rp_next(struct mad_queue *q, UINT n, ID3D12CommandList *const *l, UINT i) {
    (void)q; return i + 1 < n ? (const struct mad_list *)l[i + 1] : NULL; }
static void mad_exec_list(struct mad_queue *q, struct mad_list *l, obj_handle_t cb) {
    (void)cb; if (q->submit_lock.depth != 1) lock_bad = 1;
    exec_of[exec_n] = l->id; snap(at_exec[exec_n]); exec_n++; }
static void mad_queue_flush(struct mad_queue *q) { (void)q; if (flush_n < 64) snap(at_flush); flush_n++; q->open_lists = 0; }
static void mad_queue_flush_why(struct mad_queue *q, int w) { (void)q; (void)w; }
static UINT64 mad_gpu_completed(struct mad_device *d) { (void)d; return 0; }
static void mad_strict_drain(struct mad_device *d) { (void)d; }
static void mad_capture_drain(struct mad_device *d, UINT64 f, int x) { (void)d; (void)f; (void)x; }
static long long mad_cfg_int_pe(const char *k, long long d) { (void)k; return d; }
static void mad_reset_wake(void) { }   /* 0.1.747 B1a: check-list-handoff-01747.py */
static void mad_ring_park(struct mad_queue *q, struct mad_list *l) { (void)q; (void)l; }   /* 0.1.747: views only (none here) */
''' + definition(pe, "mad_ecl_release_list") + ecl_ex + definition(pe, "mad_ecl_run").replace("static void mad_ecl_run(", "static void mad_ecl_run_caller(") + r'''
static struct mad_alloc A = { 7 };
static struct mad_list store[64];
static struct mad_device dev;
static int bad;
#define T(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); bad = 1; } } while (0)
/* n lists, each closed and counted once (as ExecuteCommandLists counts them); `ids` may repeat a list */
static void setup(const int *ids, UINT n) {
    memset(store, 0, sizeof store); memset(at_exec, 0, sizeof at_exec); exec_n = 0; flush_n = 0; prescan_bad = 0; lock_bad = 0;
    NL = n;
    for (UINT k = 0; k < n; k++) { L[k] = &store[ids[k]]; L[k]->id = ids[k]; L[k]->closed = 1; L[k]->alloc = &A; L[k]->recorded_generation = 7; }
    for (UINT k = 0; k < n; k++) L[k]->inflight++;
}
static void run(UINT n, int rel) {
    struct mad_queue q; memset(&q, 0, sizeof q); q.device = &dev;
    mad_ecl_run_ex((ID3D12CommandQueue *)&q, n, (ID3D12CommandList *const *)L, rel);
    T(q.submit_lock.depth == 0);
}
int main(void) {
    int ids[64]; UINT n, i, k;
    for (i = 0; i < 64; i++) ids[i] = i;

    /* 1: five lists -- at list i's replay, every earlier list is free and every later one still held */
    setup(ids, 5); run(5, 1);
    T(exec_n == 5 && !prescan_bad && !lock_bad);
    for (i = 0; i < 5; i++) for (k = 0; k < 5; k++) T(at_exec[i][k] == (k < i ? 0 : 1));
    for (k = 0; k < 5; k++) T(L[k]->inflight == 0);

    /* 2: refused lists (still recording; another allocator generation; no command buffer) are released at once */
    setup(ids, 5); L[1]->closed = 0; L[3]->recorded_generation = 6; run(5, 1);
    T(exec_n == 3 && exec_of[0] == 0 && exec_of[1] == 2 && exec_of[2] == 4);
    T(at_exec[1][1] == 0 && at_exec[1][3] == 1 && at_exec[2][3] == 0);
    for (k = 0; k < 5; k++) T(L[k]->inflight == 0);
    setup(ids, 3); fail_cb_once = 1; run(3, 1);
    T(exec_n == 2 && exec_of[0] == 1 && at_exec[0][0] == 0 && at_exec[0][2] == 1);
    for (k = 0; k < 3; k++) T(L[k]->inflight == 0);

    /* 3: one list submitted twice in the batch is held until its second replay */
    { int rep[3] = { 0, 1, 0 }; setup(rep, 3); }
    T(L[0]->inflight == 2);
    run(3, 1);
    T(exec_n == 3 && at_exec[1][0] == 1 && at_exec[1][1] == 1 && at_exec[2][0] == 1 && at_exec[2][1] == 0 && L[0]->inflight == 0);

    /* 4: the 48-list commit runs before the 48th list is released; the ones before it are free by then */
    n = 50; setup(ids, n); run(n, 1);
    T(flush_n == 1 && at_flush[47] == 1 && at_flush[46] == 0 && at_flush[48] == 1);
    for (k = 0; k < n; k++) T(L[k]->inflight == 0);

    /* 5: frame captures and sync diagnostics keep the whole-batch release */
    setup(ids, 4); g_capture_on = 1; run(4, 1); g_capture_on = 0;
    for (i = 0; i < 4; i++) for (k = 0; k < 4; k++) T(at_exec[i][k] == 1);
    for (k = 0; k < 4; k++) T(L[k]->inflight == 0);
    setup(ids, 4); g_sd_state = 1; run(4, 1); g_sd_state = 0;
    for (i = 0; i < 4; i++) for (k = 0; k < 4; k++) T(at_exec[i][k] == 1);
    for (k = 0; k < 4; k++) T(L[k]->inflight == 0);

    /* 6: the caller-owned path (no worker) releases nothing */
    setup(ids, 4);
    { struct mad_queue q; memset(&q, 0, sizeof q); q.device = &dev;
      mad_ecl_run_caller((ID3D12CommandQueue *)&q, 4, (ID3D12CommandList *const *)L); }
    for (k = 0; k < 4; k++) T(L[k]->inflight == 1);
    printf(bad ? "bad\n" : "all\n");
    return bad;
}
'''

# ---- b. mad_list_wait_idle -------------------------------------------------------------------------------------------------------
wait_harness = r'''
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef int32_t LONG; typedef int64_t LONG64, LONGLONG; typedef uint64_t UINT64;
struct mad_list { volatile LONG inflight; };
static UINT64 now; static UINT64 mad_tick(void) { return now; }
static UINT64 mad_tick_freq(void) { return 1000000; }   /* 1 tick = 1 us */
static long calls, release_at; static int sleeps0, sleeps1, first_sleep1_at = -1; static struct mad_list *W;
static void step(void) { if (++calls >= release_at) __atomic_store_n(&W->inflight, 0, __ATOMIC_RELEASE); }
#define YieldProcessor() do { now += 1; step(); } while (0)
static void Sleep(unsigned ms) {
    if (!ms) { sleeps0++; now += 50; }
    else { if (first_sleep1_at < 0) first_sleep1_at = (int)now; sleeps1++; now += 1000 * ms + 700; }   /* overshoot */
    step();
}
static LONG64 InterlockedExchangeAdd64(volatile LONG64 *p, LONG64 v) { return __atomic_fetch_add(p, v, __ATOMIC_SEQ_CST); }
static LONG InterlockedIncrement(volatile LONG *p) { return __atomic_add_fetch(p, 1, __ATOMIC_SEQ_CST); }
static LONGLONG g_perf_resetwait_ticks; static LONG g_perf_resetwaits, g_perf_reset_slept;
/* 0.1.747: the wake (B1a) is not set up here, so the ladder below is what runs (check-list-handoff-01747.py tests the wake) */
static volatile LONG g_reset_ready;
static void mad_reset_park(struct mad_list *l, LONG floor) { (void)l; (void)floor; }
#define MAD_PWT_N 16
struct mad_pwt { volatile LONG tid; volatile LONG64 ticks; volatile LONG n; char name[40]; };
static struct mad_pwt g_prw[MAD_PWT_N]; static volatile LONG64 g_prw_other_ticks; static volatile LONG g_prw_other_n;
static unsigned mad_pwt_slot_in(struct mad_pwt *t) { (void)t; return 0; }
''' + definition(pe, "mad_list_wait_idle") + r'''
static int bad;
#define T(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); bad = 1; } } while (0)
static void go(long rel) { static struct mad_list l; l.inflight = 1; W = &l; now = 1000; calls = 0; release_at = rel;
    sleeps0 = sleeps1 = 0; first_sleep1_at = -1; g_perf_resetwait_ticks = 0; mad_list_wait_idle(&l, 0); }
int main(void) {
    go(10);    /* inside the spin */
    T(sleeps0 == 0 && sleeps1 == 0 && g_perf_reset_slept == 0 && g_perf_resetwaits == 1 && g_perf_resetwait_ticks == 10);
    go(255 + 60);   /* 3 ms of yields: still no Sleep(1) */
    T(sleeps0 == 60 && sleeps1 == 0 && g_perf_reset_slept == 0);
    go(1000000);    /* the long wait: yields until 4 ms, then Sleep(1), counted once */
    T(sleeps1 > 0 && first_sleep1_at >= 1000 + 4000 && first_sleep1_at < 1000 + 4000 + 60 && sleeps0 < 81 && g_perf_reset_slept == 1);
    printf(bad ? "bad\n" : "all\n");
    return bad;
}
'''

# ---- c. background prune ----------------------------------------------------------------------------------------------------
mm_timing = "static __thread int t_mad_ir_warm;\n" + definition(mm, "mad_ir_ms_since") + definition(mm, "mad_ir_payer")
prune_harness = POSIX_PRE + r'''
#include "madeira_dxil_cache.h"
static uint64_t g_dxc_cap, g_dxc_target, g_dxc_bytes;
static uint32_t g_dxc_store_fail;
static pthread_mutex_t g_dxc_prune_lock = PTHREAD_MUTEX_INITIALIZER;
struct mad_pack;
static struct mad_pack *mad_dxc_pack(void) { return NULL; }
static void mad_pack_put(struct mad_pack *p, uint64_t k, const void *b, size_t n) { (void)p; (void)k; (void)b; (void)n; }
static char g_dir[1024];
static int mad_sc_path_ext(uint64_t key, const char *ext, char *out, size_t cap) {
    return snprintf(out, cap, "%s/shadercache/%016llx.%s", g_dir, (unsigned long long)key, ext) < (int)cap; }
/* the prune, watched: which thread, and never two at once */
static volatile int prune_active, prune_overlap, prune_runs; static unsigned long prune_tid[256];
static uint64_t watched_prune(const char *d, const char *e, uint64_t c, uint64_t t, unsigned *n, unsigned *r) {
    uint64_t left;
    if (__atomic_add_fetch(&prune_active, 1, __ATOMIC_SEQ_CST) > 1) prune_overlap = 1;
    { int k = __atomic_fetch_add(&prune_runs, 1, __ATOMIC_SEQ_CST); if (k < 256) prune_tid[k] = test_self(); }
    left = mad_dxc_prune(d, e, c, t, n, r);
    __atomic_sub_fetch(&prune_active, 1, __ATOMIC_SEQ_CST);
    return left;
}
#define mad_dxc_prune watched_prune
''' + mm_timing + definition(mm, "mad_dxc_dir") + "static int g_dxc_prune_busy;\n" + definition(mm, "mad_dxc_prune_main") \
    + definition(mm, "mad_ir_spawn") + definition(mm, "mad_dxc_store") + r'''
#undef mad_dxc_prune
static int bad;
#define T(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); bad = 1; } } while (0)
#define LIB 6000
static void lib_for(uint64_t key, unsigned char *lib) { for (unsigned i = 0; i < LIB; i++) lib[i] = (unsigned char)(key * 31 + i * 7); }
static void *make(uint64_t key, size_t *len) {
    static __thread unsigned char lib[LIB]; struct mad_dxc_parts p;
    memset(&p, 0, sizeof p); lib_for(key, lib);
    p.entry = "main0"; p.lib = lib; p.lib_len = LIB;
    return mad_dxc_blob_build(key, key ^ 0x5555, &p, len);
}
static volatile int stop, torn, loads_ok, loads_miss;
static void *reader(void *arg) {
    unsigned s = (unsigned)(uintptr_t)arg * 2654435761u; unsigned char want[LIB];
    while (!__atomic_load_n(&stop, __ATOMIC_ACQUIRE)) {
        char path[1200]; void *b; size_t n; uint64_t key;
        s = s * 1103515245u + 12345u; key = 1 + (s >> 8) % 1200;
        mad_sc_path_ext(key, MAD_DXC_EXT, path, sizeof path);
        if (mad_dxc_file_load(path, key, key ^ 0x5555, &b, &n)) {
            const unsigned char *lib = (const unsigned char *)b + sizeof(struct mad_dxc_header);
            lib_for(key, want);
            if (!mad_dxc_blob_valid(b, n, key, key ^ 0x5555) || memcmp(lib, want, LIB)) torn = 1;
            free(b); __atomic_add_fetch(&loads_ok, 1, __ATOMIC_RELAXED);
        } else __atomic_add_fetch(&loads_miss, 1, __ATOMIC_RELAXED);
    }
    return NULL;
}
static void *writer(void *arg) {
    uint64_t base = 600 + 300 * (uint64_t)(uintptr_t)arg;
    for (uint64_t k = 0; k < 300 && !__atomic_load_n(&stop, __ATOMIC_ACQUIRE); k++) {
        size_t n; void *b = make(base + k, &n); mad_dxc_store(base + k, b, n); free(b);
    }
    return NULL;
}
static uint64_t disk_bytes(unsigned *files) {
    char d[1100]; snprintf(d, sizeof d, "%s/shadercache", g_dir);
    return mad_dxc_prune(d, MAD_DXC_EXT, ~0ull, ~0ull, files, NULL);
}
int main(int argc, char **argv) {
    char d[1100]; pthread_t rt[4], wt[2]; unsigned files = 0; size_t one;
    unsigned long me = test_self();
    void *probe;
    (void)argc;
    snprintf(g_dir, sizeof g_dir, "%s", argv[1]);
#ifdef _WIN32
    _putenv_s("MADEIRA_DOCS_DIR", g_dir);
#else
    setenv("MADEIRA_DOCS_DIR", g_dir, 1);
#endif
    snprintf(d, sizeof d, "%s/shadercache", g_dir); mkdir(d, 0755);
    probe = make(1, &one); free(probe);
    g_dxc_cap = 200 * (uint64_t)one; g_dxc_target = g_dxc_cap / 4 * 3;
    /* 600 entries from the main thread: the bound is passed long before the end, and the store never prunes on this thread */
    for (uint64_t k = 1; k <= 600; k++) { size_t n; void *b = make(k, &n); mad_dxc_store(k, b, n); free(b); }
    for (int i = 0; i < 4; i++) pthread_create(&rt[i], NULL, reader, (void *)(uintptr_t)(i + 1));
    for (int i = 0; i < 2; i++) pthread_create(&wt[i], NULL, writer, (void *)(uintptr_t)i);
    for (int i = 0; i < 2; i++) pthread_join(wt[i], NULL);
    test_sleep_ms(50);
    __atomic_store_n(&stop, 1, __ATOMIC_RELEASE);
    for (int i = 0; i < 4; i++) pthread_join(rt[i], NULL);
    for (int w = 0; w < 4000 && __atomic_load_n(&g_dxc_prune_busy, __ATOMIC_ACQUIRE); w++) test_sleep_ms(1);
    T(!__atomic_load_n(&g_dxc_prune_busy, __ATOMIC_ACQUIRE));
    T(prune_runs >= 1 && !prune_overlap);
    for (int k = 0; k < prune_runs && k < 256; k++) T(prune_tid[k] != me);
    T(!torn && loads_ok > 0);
    /* one more store past the bound settles the count: under the bound once the last prune is done */
    { size_t n; void *b = make(5000, &n); g_dxc_bytes = g_dxc_cap + 1; mad_dxc_store(5000, b, n); free(b); }
    for (int w = 0; w < 4000 && __atomic_load_n(&g_dxc_prune_busy, __ATOMIC_ACQUIRE); w++) test_sleep_ms(1);
    T(disk_bytes(&files) <= g_dxc_cap && files > 0);
    printf("%d prunes, %d loads, %d misses, %u entries left\n", prune_runs, loads_ok, loads_miss, files);
    printf(bad ? "bad\n" : "all\n");
    return bad;
}
'''

# ---- d. warm-up --------------------------------------------------------------------------------------------------------------
warm_harness = POSIX_PRE + r'''
#define MADEIRA_IR_OK 0
#define MADEIRA_IR_REQ_WARM 0x4d52574du
struct madeira_ir_convert_args { uint32_t ret_status; char ret_note[128]; };
static int fail_spawn, spawns;
static int test_pthread_create(pthread_t *t, const pthread_attr_t *a, void *(*fn)(void *), void *arg) {
    if (fail_spawn) return 11;
    __atomic_add_fetch(&spawns, 1, __ATOMIC_SEQ_CST);
    return pthread_create(t, a, fn, arg);
}
#define pthread_create test_pthread_create
static struct { int ready; } g_ir;
static int ir_ok = 1;
static pthread_once_t g_ir_once = PTHREAD_ONCE_INIT, g_dxc_once = PTHREAD_ONCE_INIT;
static volatile int ir_loads, dxc_inits, pack_opens, order_bad, load_done; static const char *ir_payer;
static int g_dxc_disk_on;
''' + mm_timing + r'''
static void ir_load_once(void) { __atomic_add_fetch(&ir_loads, 1, __ATOMIC_SEQ_CST); ir_payer = mad_ir_payer(); test_sleep_ms(200);
                                 g_ir.ready = ir_ok; __atomic_store_n(&load_done, 1, __ATOMIC_RELEASE); }
static void mad_dxc_init_once(void) { if (!__atomic_load_n(&load_done, __ATOMIC_ACQUIRE)) order_bad = 1;
                                      __atomic_add_fetch(&dxc_inits, 1, __ATOMIC_SEQ_CST); test_sleep_ms(50); g_dxc_disk_on = 1; }
static void *mad_dxc_pack(void) { __atomic_add_fetch(&pack_opens, 1, __ATOMIC_SEQ_CST); return NULL; }
''' + definition(mm, "mad_ir_spawn") + "static int g_ir_warm_started;\n" + definition(mm, "mad_ir_warm_main") + definition(mm, "mad_ir_warm_start") + r'''
static int bad;
#define T(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); bad = 1; } } while (0)
static volatile int conv_saw_bad;
static void *converter(void *arg) {   /* what madeira_ir_convert_impl does before it converts */
    (void)arg;
    pthread_once(&g_ir_once, ir_load_once);
    if (!g_ir.ready) { conv_saw_bad = 1; return NULL; }
    pthread_once(&g_dxc_once, mad_dxc_init_once);
    if (!g_dxc_disk_on) conv_saw_bad = 1;
    return NULL;
}
int main(int argc, char **argv) {
    struct madeira_ir_convert_args a; pthread_t ct[4];
    if (argc > 1 && !strcmp(argv[1], "fail")) {   /* no thread: the flag is free again and nothing loaded synchronously */
        fail_spawn = 1; memset(&a, 0, sizeof a);
        T(mad_ir_warm_start(&a) == MADEIRA_IR_OK && strstr(a.ret_note, "no thread") && ir_loads == 0 && g_ir_warm_started == 0);
        fail_spawn = 0; memset(&a, 0, sizeof a);
        T(mad_ir_warm_start(&a) == MADEIRA_IR_OK && !strcmp(a.ret_note, "warm-up started") && spawns == 1);
        for (int w = 0; w < 4000 && !(pack_opens && dxc_inits); w++) test_sleep_ms(1);
        T(ir_loads == 1 && dxc_inits == 1);
        printf(bad ? "bad\n" : "all\n");
        return bad;
    }
    if (argc > 1 && !strcmp(argv[1], "noconv")) {   /* the converter does not load: no DXIL index */
        ir_ok = 0; memset(&a, 0, sizeof a);
        mad_ir_warm_start(&a);
        for (int w = 0; w < 4000 && !load_done; w++) test_sleep_ms(1);
        test_sleep_ms(100);
        T(ir_loads == 1 && dxc_inits == 0 && pack_opens == 0);
        printf(bad ? "bad\n" : "all\n");
        return bad;
    }
    memset(&a, 0, sizeof a);
    T(mad_ir_warm_start(&a) == MADEIRA_IR_OK && !strcmp(a.ret_note, "warm-up started"));
    T(!__atomic_load_n(&load_done, __ATOMIC_ACQUIRE));   /* returned before the 200 ms load */
    test_sleep_ms(20);
    for (int i = 0; i < 4; i++) pthread_create(&ct[i], NULL, converter, NULL);
    for (int i = 0; i < 4; i++) pthread_join(ct[i], NULL);
    for (int w = 0; w < 4000 && !pack_opens; w++) test_sleep_ms(1);
    T(ir_loads == 1 && dxc_inits == 1 && pack_opens == 1 && !order_bad && !conv_saw_bad);
    T(ir_payer && !strcmp(ir_payer, "the warm-up thread"));
    memset(&a, 0, sizeof a);
    T(mad_ir_warm_start(&a) == MADEIRA_IR_OK && !strcmp(a.ret_note, "warm-up already started"));
    T(spawns == 1 + 4);   /* the warm-up thread, then the test's 4 converters */
    printf(bad ? "bad\n" : "all\n");
    return bad;
}
'''

# ---- e. carve-map summary -------------------------------------------------------------------------------------------------------
carve_struct = vio[vio.index("struct ios_tail_carve\n{"):vio.index("static struct ios_tail_carve ios_tail_carves[IOS_TAIL_CARVE_MAX];")]
carve_harness = r'''
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
''' + "\n".join(re.findall(r"^#define (?:IOS_POOL_REUSE_GRACE_SEC|IOS_TAIL_CARVE_MAX)\s+\S+", vio, re.M)).replace("#define", "\n#define") + "\n" \
    + carve_struct + definition(vio, "ios_tail_carve_ready") + carve_region + r'''
static int bad;
#define T(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); bad = 1; } } while (0)
#define MB (1024ul * 1024)
int main(void) {
    int me, other; time_t now = 1000; unsigned short order[IOS_TAIL_CARVE_MAX]; struct ios_carve_map_sum s;
    struct ios_tail_carve c[6];
    memset(c, 0, sizeof c);
    c[0].off = 96 * MB;  c[0].size = 32 * MB; c[0].free = 1; c[0].freed_at = 0;         /* adjacent to c[2]: a 64 MB run */
    c[1].off = 300 * MB; c[1].size = 16 * MB; c[1].peb = &other;                         /* live, another process */
    c[2].off = 64 * MB;  c[2].size = 32 * MB; c[2].free = 1;
    c[3].off = 0;        c[3].size = 64 * MB; c[3].peb = &me;                            /* live, the caller's */
    c[4].off = 200 * MB; c[4].size = 64 * MB; c[4].free = 1; c[4].retired = 1; c[4].freed_at = now;   /* in its grace */
    c[5].off = ~(size_t)0 - 64 * MB + 1; c[5].size = 32 * MB; c[5].free = 1;            /* region C wraps below the base */
    ios_tail_carve_map_sum( c, 6, &me, now, order, &s );
    T(order[0] == 3 && order[1] == 2 && order[2] == 0 && order[3] == 4 && order[4] == 1 && order[5] == 5);
    T(s.n_live == 2 && s.live == 80 * MB && s.live_own == 64 * MB);
    T(s.n_free == 4 && s.free_bytes == 160 * MB && s.free_ready == 96 * MB && s.run_free == 64 * MB);
    T(!ios_carve_map_credit_covers( 16 * MB, s.live_own, 128 * MB ));   /* Elden Ring: 16 + 64 < 128 */
    T(ios_carve_map_credit_covers( 64 * MB, s.live_own, 128 * MB ));
    T(ios_carve_map_credit_covers( ~(size_t)0, 0, 128 * MB ));          /* no budget cap computed: no wrap */
    T(ios_carve_map_credit_covers( 128 * MB, 0, 128 * MB ));
    ios_tail_carve_map_sum( c, 0, &me, now, order, &s );
    T(s.n_live == 0 && s.n_free == 0 && s.run_free == 0);
    printf(bad ? "bad\n" : "all\n");
    return bad;
}
'''


def run_check(label, name, code, args=(), shim=False, include=None):
    r, err = build_and_run(name, code, args, shim, include)
    if r is None:
        check(label + " (build)", False, err[-3000:])
        return
    check(label, r.returncode == 0 and r.stdout.strip().endswith("all"), (r.stdout + r.stderr)[-3000:])
    return r


if not cc:
    check("a host C compiler", False, "set CC")
else:
    run_check("host build a: each list is released right after its own replay (after a following 48-list commit), refused lists at "
              "once, a twice-submitted list per replay; captures, sync diagnostics and the caller-owned path unchanged; the "
              "pre-scans still see every list held", "ecl", ecl_harness)
    run_check("host build b: mad_list_wait_idle yields up to 4 ms before Sleep(1), counts the waits that slept, accumulates the "
              "waited ticks", "wait", wait_harness)
    with tempfile.TemporaryDirectory() as docs:
        r = run_check("host build c: the DXIL cache prune runs on its own thread, one at a time, while readers load (valid entry or "
                      "miss, never torn) and writers store; the cache ends under its bound", "prune", prune_harness, (docs,), True,
                      dxh_path.parent)
        if r is not None and r.stdout:
            print("     " + r.stdout.splitlines()[0])
    run_check("host build d: the warm-up returns at once, loads the converter then the DXIL index on its own thread exactly once "
              "while converters wait in pthread_once", "warm", warm_harness, (), True)
    run_check("host build d: a failed thread creation loads nothing and frees the warm-up for the next request", "warm", warm_harness,
              ("fail",), True)
    run_check("host build d: no DXIL index when the converter did not load", "warm", warm_harness, ("noconv",), True)
    run_check("host build e: the carve-map summary sorts by offset, finds adjacent free runs and the caller's live bytes, and the "
              "retire-credit verdict never wraps", "carve", carve_harness)

print("check-hitch-01746:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
