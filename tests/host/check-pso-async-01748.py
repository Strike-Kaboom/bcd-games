#!/usr/bin/env python3
"""madeira-m5 0.1.748: CreateGraphicsPipelineState no longer builds DXIL geometry/tessellation pipelines nor converts plain DXIL
pipelines on the game's thread (pso-async-tess, pso-async-convert; both default 1 with pso-async).

Build 747's log (Elden Ring, 2026-12-04 18:39): 32 creations over 15 ms, 4.7 s in all. 17 were DXIL geometry-emulation builds
("tessellation/geometry built at creation", 20-267 ms, five on the main thread), 14 were plain pipelines converting a shader the
cache did not hold (15-25 ms) and one a cold converter start (1.29 s).

  pso-async-tess     a gs_emu pipeline (DXIL GS: 1; DXIL hull + domain: 2) keeps its mesh/geometry descriptors (mad_geo_job) and is
                     built by D3D12PsoAsync through mad_pso_realize, queued after pso_QI like a drawn-set pipeline; its conversion
                     stays at creation. A refusal is a placeholder (lazy 0). Queue full: built at creation, as before.
  pso-async-convert  a plain DXIL VS(+PS) pipeline keeps a private copy of its description (mad_conv_job: bytecode, input layout and
                     its names, a root-signature reference) and D3D12PsoAsync runs mad_gps_fill (the creating thread's own code) on
                     it; built at once when a draw waits (conv_wait / the draw queue) or the drawn set holds it, else left lazy and
                     queueable again (async_q 0). Queued before pso_QI: a full queue converts at creation exactly as before.
  draw path          rps read with acquire; a pending pipeline promotes itself and its draw is skipped.

Checks: source pins, then a host C build of the REAL extracted code (the pso-async queue, worker, gates, geometry build, conversion
job, mad_pso_async_build, mad_pso_realize, pso_Release, device_CreateGraphicsPipelineState_impl and exec_draw's pipeline gate), with
a simulated conversion that writes every field the draw path reads, driven by game threads and two D3D12PsoAsync workers:
  a. create -> draw while converting / building -> skip + promote -> verified complete pipeline; release while queued or building;
     converter / Metal refusals become placeholders that are never built from half a state; the drawn set builds without a draw;
     the app's description, bytecode, semantic names and root signature are gone or scribbled once the creation returns;
  b. a full queue converts / builds at creation; pso-async-tess = 0, pso-async-convert = 0 and a frame capture keep everything on
     the creating thread; an unsupported render-target format stays E_NOTIMPL at creation;
  c. after the last Release every block, every Metal handle and every root-signature reference is accounted for;
  d. mutations of the real code (no async_q reset, no job free, a shallow bytecode copy, no root-signature reference, no lazy = 0
     after a refusal, a draw gate without its pipeline check, names not copied) each fail the run.
"""
from pathlib import Path
import os, re, shutil, subprocess, sys, tempfile

root = Path(__file__).resolve().parents[2]
pe = (root / "madeira-d3d12/src/pe/madeira_d3d12.c").read_text(encoding="utf-8")
workflow = (root / ".github/workflows/build-m5-ipa.yml").read_text(encoding="utf-8")
build_number = (root / "docs/local-build/BUILD-NUMBER").read_text(encoding="utf-8").strip()
ok = True


def check(what, cond, why=""):
    global ok
    print(("ok   " if cond else "FAIL ") + what + ("" if cond or not why else f" -- {why}"))
    ok &= bool(cond)


def definition(text, name):
    """The function's definition (never a prototype), braces matched."""
    m = re.search(r"^static [^;\n]*\b" + re.escape(name) + r"\([^;{]*\)\s*\{", text, re.M)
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


def between(text, a, b):
    i = text.find(a)
    j = text.find(b, i + 1) if i >= 0 else -1
    return text[i:j] if i >= 0 and j > i else ""


# ---- 1. source pins ------------------------------------------------------------------------------------------------------------
check("build number is >= 748", int(build_number) >= 748, build_number)
check("the m5 workflow runs this check right after check-list-handoff-01747.py",
      "python3 tests/host/check-list-handoff-01747.py\n          python3 tests/host/check-pso-async-01748.py\n" in workflow)

m = re.search(r"^struct mad_pso \{.*?^\};\n", pe, re.M | re.S)
struct_pso = m.group(0) if m else ""
check("struct mad_pso: the three 0.1.748 members come after every member the x64 leaves mirror (uav_free is the last of those)",
      in_order(struct_pso, "UINT8 uav_free;", "struct mad_geo_job *geo;", "struct mad_conv_job *conv;", "volatile LONG conv_wait;", "};")
      and struct_pso.index("obj_handle_t rps;") < struct_pso.index("obj_handle_t cps;") < struct_pso.index("UINT8 uav_free;"))

gates = definition(pe, "mad_pso_async_tess_on") + definition(pe, "mad_pso_async_convert_on")
check("pso-async-tess and pso-async-convert default to 1, only with pso-async (read once)",
      'g_pso_async_tess = mad_pso_async_on() && mad_cfg_int_pe("pso-async-tess", 1) > 0;' in gates
      and 'g_pso_async_convert = mad_pso_async_on() && mad_cfg_int_pe("pso-async-convert", 1) > 0;' in gates)
check("frame captures and sync diagnostics keep the creation synchronous",
      "return !g_capture_on && !g_capture_left && g_sd_state <= 0;" in definition(pe, "mad_pso_defer_ok"))
log748 = definition(pe, "mad_pso_async_748_log")
create_dev = definition(pe, "MadeiraD3D12CreateDevice") or pe[pe.find("HRESULT WINAPI MadeiraD3D12CreateDevice("):][:12000]
check("device creation logs '0.1.748 pso-async-tess = N pso-async-convert = N' once, after the sync diagnostics are read",
      '"[madeira-d3d12] 0.1.748 pso-async-tess = %d pso-async-convert = %d' in log748
      and in_order(log748, "if (InterlockedExchange(&said, 1)) return;", "if (g_sd_state < 0) mad_sync_diag_load();", "d3d12_log(")
      and in_order(create_dev, "mad_list_handoff_on();", "mad_pso_async_748_log();"))

draw = definition(pe, "exec_draw")
check("exec_draw: rps read with acquire; a draw notes conv_wait (full barrier) before it reads async_q; skipped while pending",
      in_order(draw, "if (e->pso && !__atomic_load_n(&e->pso->rps, __ATOMIC_ACQUIRE) && e->pso->lazy) {",
               "if (!e->pso->conv_wait) InterlockedExchange(&e->pso->conv_wait, 1);",
               "if (!e->pso->tess && mad_pso_async_on() && mad_pso_async_queue(e->pso, 1)) {",
               "if (!__atomic_load_n(&e->pso->rps, __ATOMIC_ACQUIRE)) { InterlockedIncrement(&g_pa_skips); MAD_SKIP(e); return; }",
               "} else mad_pso_realize(e->pso);",
               "if (!e->pso || (!__atomic_load_n(&e->pso->rps, __ATOMIC_ACQUIRE) && !e->pso->tess)) {",
               "gsemu = e->pso->gs_emu;"))
check("the indirect DXIL tessellation prep runs only once the pipeline is built",
      "e.pso->gs_emu == 2 && __atomic_load_n(&e.pso->rps, __ATOMIC_ACQUIRE))" in definition(pe, "mad_exec_list"))

realize = definition(pe, "mad_pso_realize")
check("mad_pso_realize: under rlock, converts first, then the geometry build or the plain build (rps published after a barrier)",
      in_order(realize, "AcquireSRWLockExclusive(&p->rlock);",
               "if (!p->rps && p->lazy && p->conv) mad_pso_convert_locked(p);",
               "if (!p->rps && p->lazy && p->geo) mad_pso_geo_build_locked(p);", "else if (!p->rps && p->lazy) {",
               "if (built) { MemoryBarrier(); p->rps = built; }", "ReleaseSRWLockExclusive(&p->rlock);"))
geo_b = definition(pe, "mad_pso_geo_build_locked")
check("geometry build: the job freed, rps published with release, a refusal leaves lazy 0 (a placeholder)",
      in_order(geo_b, "MTLDevice_newGeometryEmulationPipelineState(p->device_handle, &j->mp, &j->ge, &err);", "p->geo = NULL;", "free(j);",
               "__atomic_store_n(&p->rps, built, __ATOMIC_RELEASE);", "} else {", "__atomic_store_n(&p->lazy, 0, __ATOMIC_RELEASE);"))
conv_l = definition(pe, "mad_pso_convert_locked")
check("conversion: mad_gps_fill on the copy, the job freed either way, a refusal or placeholder leaves lazy 0, the drawn set counted",
      in_order(conv_l, "HRESULT hr = mad_gps_fill(p->owner, p, &j->desc, &ds_async, &placeholder);", "p->conv = NULL;",
               "mad_conv_job_free(j);", "if (FAILED(hr) || placeholder || (!p->lazy && !p->rps)) {",
               "__atomic_store_n(&p->lazy, 0, __ATOMIC_RELEASE);", "return 0;", "if (ds_async) InterlockedIncrement(&g_pds_async);"))
abuild = definition(pe, "mad_pso_async_build")
check("D3D12PsoAsync: converts under rlock; with no draw waiting and not in the drawn set it resets async_q THEN reads conv_wait",
      in_order(abuild, "AcquireSRWLockExclusive(&p->rlock);", "ds = mad_pso_convert_locked(p);", "ReleaseSRWLockExclusive(&p->rlock);",
               "if (conv && !draw && !ds && p->lazy && !p->rps) {", "InterlockedExchange(&p->async_q, 0);",
               "if (!InterlockedCompareExchange(&p->conv_wait, 0, 0)) return 2;", "return mad_pso_realize(p) ? 1 : 0;"))
worker = definition(pe, "mad_pa_worker")
check("the worker knows a draw-queue item and counts converted-only items apart (not 'waiting')",
      in_order(worker, "draw = head == &g_pa_draw;", "r = mad_pso_async_build(it.p, draw);", "else if (r == 2) InterlockedIncrement(&g_pa_conv_only);")
      and "(long)(g_pa_queued - g_pa_built - g_pa_failed - g_pa_conv_only)" in worker)
job_new = definition(pe, "mad_conv_job_new")
check("the job copies the bytecode, the input layout and every semantic name, and references the root signature",
      in_order(job_new, "j = malloc(sizeof *j + (SIZE_T)ne * sizeof *el + vs + ps + names);", "j->desc = *desc;",
               "memcpy(el, src, (SIZE_T)ne * sizeof *el);", "memcpy(at, desc->VS.pShaderBytecode, vs); j->desc.VS.pShaderBytecode = at;",
               "if (ps) memcpy(at, desc->PS.pShaderBytecode, ps);", "el[k].SemanticName = src[k].SemanticName ? (const char *)at : NULL;",
               "memset(&j->desc.StreamOutput, 0, sizeof j->desc.StreamOutput);", "rootsig_AddRef(j->desc.pRootSignature);")
      and "rootsig_Release(j->desc.pRootSignature);" in definition(pe, "mad_conv_job_free"))
elig = definition(pe, "mad_pso_convert_defer_ok")
check("only a plain DXIL pipeline is converted off the creating thread (no GS/HS/DS, no stream output, no DXBC, no dxil-dump, "
      "formats checked so E_NOTIMPL stays synchronous)",
      in_order(elig, "if (!mad_pso_async_convert_on() || !mad_pso_lazy_on() || !mad_pso_defer_ok()) return 0;",
               "desc->DS.pShaderBytecode || desc->StreamOutput.NumEntries) return 0;", "mad_bc_is_dxbc(desc->VS.pShaderBytecode",
               "if (g_dxil_dump_state > 0) return 0;", "D3D12_RESOURCE_FLAG_ALLOW_RENDER_TARGET", "D3D12_RESOURCE_FLAG_ALLOW_DEPTH_STENCIL"))

impl = definition(pe, "device_CreateGraphicsPipelineState_impl")
fill = definition(pe, "mad_gps_fill")
check("creation: conversion deferred and queued BEFORE pso_QI; a full queue frees the job and converts here; then mad_gps_fill",
      in_order(impl, "if (mad_pso_convert_defer_ok(desc) && (p->conv = mad_conv_job_new(desc)) != NULL) {",
               "p->lazy = 1; p->device_handle = d->mtl_device;", "if (mad_pso_async_queue(p, 0)) {", "InterlockedIncrement(&g_pa_conv_q);",
               "hr = pso_QI((ID3D12PipelineState *)p, riid, out);", "pso_Release((ID3D12PipelineState *)p);", "return hr;",
               "InterlockedIncrement(&g_pa_conv_full);", "mad_conv_job_free(p->conv); p->conv = NULL; p->lazy = 0;",
               "hr = mad_gps_fill(d, p, desc, &ds_async, &placeholder);"))
check("creation: the drawn-set and geometry pipelines are queued after pso_QI; a full queue builds the geometry pipeline here",
      in_order(impl, "hr = mad_gps_fill(", "hr = pso_QI((ID3D12PipelineState *)p, riid, out);", "if (ds_async && SUCCEEDED(hr)) {",
               "if (p->geo && SUCCEEDED(hr)) {", "if (mad_pso_async_queue(p, 0)) InterlockedIncrement(&g_pa_tess_q);",
               "InterlockedIncrement(&g_pa_tess_full);", "if (p->geo) mad_pso_geo_build_locked(p);",
               "pso_Release((ID3D12PipelineState *)p);\n    return hr;\n}")
      and nocomment(impl).count("mad_pso_async_queue(") == 3)
check("mad_gps_fill holds the conversion and never releases or returns the pipeline itself",
      fill and "pso_Release" not in fill and "pso_QI" not in fill and "*placeholder = 1;" in fill and "*ds_async_out = ds_async;" in fill)
check("DXIL geometry emulation: descriptors kept for D3D12PsoAsync, else built here as before (refusal -> gs_emu 0 / fallback)",
      in_order(fill, "if (p->gs_emu) {", "if (mad_pso_async_tess_on() && mad_pso_defer_ok() && (p->geo = malloc(sizeof *p->geo)) != NULL) {",
               "p->geo->mp = mp; p->geo->ge = ge;", "p->lazy = 1; p->device_handle = d->mtl_device;", "if (gps) gps->defer = 1;",
               "} else {", "p->rps = MTLDevice_newGeometryEmulationPipelineState(d->mtl_device, &mp, &ge, &err);",
               "if (!p->rps && p->gs_emu == 2) {", "p->gs_emu = 0;", "if (!p->gs_emu && !p->has_tess")
      and "if (!p->rps && !p->geo && !p->tess && !p->tess_strip && desc->GS.pShaderBytecode" in fill)
check("DXBC tessellation / geometry (ml1083, ml1147) stay built at creation",
      "mad_tess_build(d, rs, p, desc, &rp);" in fill and "mad_gsx_build(d, rs, p, desc, &rp, 0);" in fill)
rel = definition(pe, "pso_Release")
check("pso_Release frees a geometry job and a conversion job (and its root-signature reference) that never ran",
      in_order(rel, "free(p->geo);", "mad_conv_job_free(p->conv);", "free(p);"))
check("[perf] pso-async (cumulative) keeps its 0.1.746 fields and adds the 0.1.748 counts",
      in_order(pe, '"[perf] pso-async (cumulative): %ld pipelines built off the render thread', "0.1.748 pso-async-tess: %ld tessellation/geometry pipelines queued at",
               "pso-async-convert: %ld pipelines queued for", "(long)g_pa_built, (long)g_pa_failed",
               "(long)(g_pa_queued - g_pa_built - g_pa_failed - g_pa_conv_only)", "(long)g_pa_tess_q, (long)g_pa_tess_built, (long)g_pa_tess_failed, (long)g_pa_tess_full",
               "(long)g_pa_conv_q, (long)g_pa_conv_done, (long)g_pa_conv_failed, (long)g_pa_conv_only, (long)g_pa_conv_full"))
wrap = definition(pe, "device_CreateGraphicsPipelineState")
check("the slow-creation line names what was queued instead of done",
      'pr.defer == 1 ? ", 0.1.748 tessellation/geometry queued" : pr.defer == 2 ? ", 0.1.748 conversion queued" : ""' in wrap
      and "int tess, drawn, defer; }" in pe)

# ---- 2. host build of the real code -------------------------------------------------------------------------------------------
cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
WIN = os.name == "nt"
blockA = between(pe, "/* madeira-m5 0.1.748 PSO-ASYNC-TESS and PSO-ASYNC-CONVERT.", "static obj_handle_t mad_cpso_realize(struct mad_pso *p) {")
blockB = between(pe, "#define MAD_PA_MAX 2048", "/* madeira-m5 0.1.729: enqueue a vertex-stride variant onto D3D12PsoAsync")
gate_start = "    if (e->pso && !__atomic_load_n(&e->pso->rps, __ATOMIC_ACQUIRE) && e->pso->lazy) {"
gate_end = "        if (!said_nopso++) d3d12_log(\"[madeira-d3d12] draw without a pipeline state; skipped\\n\");\n        MAD_SKIP(e);\n        return;\n    }\n"
gate = draw[draw.find(gate_start):draw.find(gate_end) + len(gate_end)] if gate_start in draw and gate_end in draw else ""
geo_snip = between(fill, "        if (mad_pso_async_tess_on() && mad_pso_defer_ok() && (p->geo = malloc(sizeof *p->geo)) != NULL) {", "        } else {\n")
check("the extracted code holds the whole mechanism",
      all(f in blockA + blockB for f in ("struct mad_geo_job {", "static obj_handle_t mad_pso_realize(", "static DWORD WINAPI mad_pa_worker(",
                                          "static int mad_pso_async_queue(", "static void mad_pso_geo_build_locked(", "static struct mad_conv_job *mad_conv_job_new(",
                                          "static int mad_pso_convert_defer_ok(", "static int mad_pso_convert_locked(", "static int mad_pso_async_build("))
      and gate and geo_snip and impl and rel and struct_pso)
gate = gate.replace("return;", "return 0;")

HARNESS = r'''
#define _CRT_SECURE_NO_WARNINGS
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <process.h>
#define TEST_TLS __declspec(thread)
static void t_yield(void) { SwitchToThread(); }
#else
#include <pthread.h>
#include <sched.h>
#include <time.h>
#include <unistd.h>
#include <wchar.h>
typedef int32_t LONG; typedef int64_t LONG64, LONGLONG; typedef uint32_t DWORD, ULONG; typedef unsigned UINT; typedef uint64_t UINT64;
typedef int32_t HRESULT; typedef uint32_t UINT32; typedef uint8_t UINT8; typedef uint16_t UINT16; typedef size_t SIZE_T; typedef int BOOL;
typedef struct { uint32_t a; uint16_t b, c; uint8_t d[8]; } IID;
typedef const IID *REFIID;
typedef void *HANDLE;
#define S_OK ((HRESULT)0)
#define E_FAIL ((HRESULT)0x80004005)
#define E_NOTIMPL ((HRESULT)0x80004001)
#define E_OUTOFMEMORY ((HRESULT)0x8007000E)
#define E_INVALIDARG ((HRESULT)0x80070057)
#define FAILED(h) ((HRESULT)(h) < 0)
#define SUCCEEDED(h) ((HRESULT)(h) >= 0)
#define WINAPI
#define INFINITE 0xffffffffu
#define TEST_TLS __thread
typedef struct { volatile int v; } SRWLOCK;   /* zero is unlocked, as Win32's (the pipelines are calloc'd) */
#define SRWLOCK_INIT { 0 }
static void AcquireSRWLockExclusive(SRWLOCK *l) { while (__atomic_exchange_n(&l->v, 1, __ATOMIC_ACQUIRE)) sched_yield(); }
static void ReleaseSRWLockExclusive(SRWLOCK *l) { __atomic_store_n(&l->v, 0, __ATOMIC_RELEASE); }
typedef struct { pthread_mutex_t m; int init; } CRITICAL_SECTION;
static void InitializeCriticalSection(CRITICAL_SECTION *c) { pthread_mutex_init(&c->m, NULL); c->init = 1; }
static void DeleteCriticalSection(CRITICAL_SECTION *c) { pthread_mutex_destroy(&c->m); c->init = 0; }
static LONG InterlockedIncrement(volatile LONG *p) { return __atomic_add_fetch(p, 1, __ATOMIC_SEQ_CST); }
static LONG InterlockedDecrement(volatile LONG *p) { return __atomic_sub_fetch(p, 1, __ATOMIC_SEQ_CST); }
static LONG InterlockedExchange(volatile LONG *p, LONG v) { return __atomic_exchange_n(p, v, __ATOMIC_SEQ_CST); }
static LONG InterlockedCompareExchange(volatile LONG *p, LONG x, LONG c) { __atomic_compare_exchange_n(p, &c, x, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST); return c; }
static LONG64 InterlockedExchangeAdd64(volatile LONG64 *p, LONG64 v) { return __atomic_fetch_add(p, v, __ATOMIC_SEQ_CST); }
#define MemoryBarrier() __atomic_thread_fence(__ATOMIC_SEQ_CST)
static void Sleep(DWORD ms) { if (ms) usleep(ms * 1000); else sched_yield(); }
static void t_yield(void) { sched_yield(); }
/* the Win32 threads and semaphores the worker pool names (macOS has no unnamed POSIX semaphores) */
struct t_sem { pthread_mutex_t m; pthread_cond_t c; long n; };
static HANDLE CreateSemaphoreA(void *sa, LONG init, LONG max, const char *name) {
    struct t_sem *s = calloc(1, sizeof *s); (void)sa; (void)max; (void)name;
    pthread_mutex_init(&s->m, NULL); pthread_cond_init(&s->c, NULL); s->n = init; return s; }
static BOOL ReleaseSemaphore(HANDLE h, LONG n, LONG *prev) {
    struct t_sem *s = h; (void)prev; pthread_mutex_lock(&s->m); s->n += n; pthread_cond_broadcast(&s->c); pthread_mutex_unlock(&s->m); return 1; }
static DWORD WaitForSingleObject(HANDLE h, DWORD ms) {
    struct t_sem *s = h; (void)ms; pthread_mutex_lock(&s->m); while (!s->n) pthread_cond_wait(&s->c, &s->m); s->n--; pthread_mutex_unlock(&s->m); return 0; }
struct t_thr { DWORD (*fn)(void *); void *arg; };
static void *t_thr_main(void *p) { struct t_thr t = *(struct t_thr *)p; free(p); t.fn(t.arg); return NULL; }
static HANDLE CreateThread(void *sa, size_t stack, DWORD (*fn)(void *), void *arg, DWORD flags, DWORD *tid) {
    pthread_t th; pthread_attr_t a; struct t_thr *t = malloc(sizeof *t); (void)sa; (void)stack; (void)flags; (void)tid;
    t->fn = fn; t->arg = arg; pthread_attr_init(&a); pthread_attr_setdetachstate(&a, PTHREAD_CREATE_DETACHED);
    if (pthread_create(&th, &a, t_thr_main, t)) { free(t); return NULL; }
    return (HANDLE)1; }
static BOOL CloseHandle(HANDLE h) { (void)h; return 1; }
#endif
#ifndef STDMETHODCALLTYPE
#define STDMETHODCALLTYPE
#endif
typedef uint64_t obj_handle_t;

/* ---- allocation accounting: every block the real code allocates or frees -------------------------------------------------- */
static volatile LONG64 t_live;
static void *t_calloc(size_t n, size_t s) { void *p = calloc(n, s); if (p) __atomic_add_fetch(&t_live, 1, __ATOMIC_SEQ_CST); return p; }
static void *t_malloc(size_t s) { void *p = malloc(s); if (p) __atomic_add_fetch(&t_live, 1, __ATOMIC_SEQ_CST); return p; }
static void t_free(void *p) { if (p) { __atomic_sub_fetch(&t_live, 1, __ATOMIC_SEQ_CST); free(p); } }

static int bad;
#define T(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); fflush(stdout); __atomic_store_n(&bad, 1, __ATOMIC_SEQ_CST); } } while (0)
static volatile LONG t_errs;   /* counted violations, reported once at the end (a racing thread must not flood) */
#define V(c, what) do { if (!(c)) { if (InterlockedIncrement(&t_errs) <= 12) { printf("FAIL: %s (line %d: %s)\n", what, __LINE__, #c); fflush(stdout); } } } while (0)

/* ---- the D3D12 / winemetal types the extracted code names --------------------------------------------------------------- */
typedef struct ID3D12Device ID3D12Device;
typedef struct ID3D12PipelineState ID3D12PipelineState;
typedef struct ID3D12PipelineStateVtbl ID3D12PipelineStateVtbl;
typedef struct ID3D12RootSignature ID3D12RootSignature;
typedef int DXGI_FORMAT;
#define DXGI_FORMAT_UNKNOWN 0
#define T_BAD_FORMAT 999
typedef int D3D12_RESOURCE_FLAGS;
#define D3D12_RESOURCE_FLAG_ALLOW_RENDER_TARGET 1
#define D3D12_RESOURCE_FLAG_ALLOW_DEPTH_STENCIL 2
enum WMTPixelFormat { WMTPixelFormatInvalid = 0, WMTPixelFormatRGBA8 = 70, WMTPixelFormatDepth32 = 252 };
typedef struct { const void *pShaderBytecode; SIZE_T BytecodeLength; } D3D12_SHADER_BYTECODE;
typedef struct { const char *SemanticName; UINT SemanticIndex; DXGI_FORMAT Format; UINT InputSlot; UINT AlignedByteOffset; int InputSlotClass;
                 UINT InstanceDataStepRate; } D3D12_INPUT_ELEMENT_DESC;
typedef struct { const D3D12_INPUT_ELEMENT_DESC *pInputElementDescs; UINT NumElements; } D3D12_INPUT_LAYOUT_DESC;
typedef struct { const void *pSODeclaration; UINT NumEntries; const UINT *pBufferStrides; UINT NumStrides; UINT RasterizedStream; } D3D12_STREAM_OUTPUT_DESC;
typedef struct { const void *pCachedBlob; SIZE_T CachedBlobSizeInBytes; } D3D12_CACHED_PIPELINE_STATE;
typedef struct {
    ID3D12RootSignature *pRootSignature;
    D3D12_SHADER_BYTECODE VS, PS, DS, HS, GS;
    D3D12_STREAM_OUTPUT_DESC StreamOutput;
    UINT BlendState[82]; UINT SampleMask; UINT RasterizerState[11]; UINT DepthStencilState[13];
    D3D12_INPUT_LAYOUT_DESC InputLayout;
    int IBStripCutValue, PrimitiveTopologyType; UINT NumRenderTargets; DXGI_FORMAT RTVFormats[8]; DXGI_FORMAT DSVFormat;
    struct { UINT Count, Quality; } SampleDesc; UINT NodeMask; D3D12_CACHED_PIPELINE_STATE CachedPSO; int Flags;
} D3D12_GRAPHICS_PIPELINE_STATE_DESC;
struct WMTRenderPipelineInfo { obj_handle_t vertex_function, fragment_function; UINT tag; };
struct WMTVertexDescriptorInfo { UINT tag; };
struct WMTMeshRenderPipelineInfo { UINT tag; UINT colors[8]; };
struct WMTGeometryEmulationInfo { UINT tag; obj_handle_t vertex_library, hull_library; char vertex_function[64]; int tessellation; };
struct wmtcmd_render_setrasterizerstate { int type; };
struct madeira_ir_air_range { UINT a, b; };
struct mad_tess { int x; };
struct mad_device { obj_handle_t mtl_device; };
struct mad_rootsig { void *vtbl; volatile LONG refs; volatile LONG dead; UINT id; };
struct mad_gps_probe { LONG64 conv, build; int tess, drawn, defer; };
#define MAD_ROOT_PARAM_MAX 64
''' + struct_pso + r'''
/* ---- what the extracted code calls ----------------------------------------------------------------------------------------- */
static TEST_TLS int t_game;          /* a game thread (the creator / the draws) */
static volatile LONG t_logs;
static void d3d12_log(const char *f, ...) { (void)f; InterlockedIncrement(&t_logs); }
static volatile LONG t_cfg_async = 1, t_cfg_tess = 1, t_cfg_conv = 1;
static long long mad_cfg_int_pe(const char *k, long long d) {
    if (!strcmp(k, "pso-async")) return t_cfg_async;
    if (!strcmp(k, "pso-async-tess")) return t_cfg_tess;
    if (!strcmp(k, "pso-async-convert")) return t_cfg_conv;
    return d; }
static int mad_pso_lazy_on(void) { return 1; }
static int g_capture_on; static unsigned g_capture_left; static int g_sd_state = -1;
static volatile LONG t_sd_loads;
static void mad_sync_diag_load(void) { InterlockedIncrement(&t_sd_loads); g_sd_state = 0; }
static int g_dxil_dump_state = -1;
static int mad_dxil_dump_wanted(const char *n) { (void)n; if (g_dxil_dump_state < 0) g_dxil_dump_state = 0; return 0; }
static int mad_map_texture_format(DXGI_FORMAT f, D3D12_RESOURCE_FLAGS fl, enum WMTPixelFormat *out, int *is_depth) {
    if (f == T_BAD_FORMAT) return 0;
    *is_depth = fl == D3D12_RESOURCE_FLAG_ALLOW_DEPTH_STENCIL; *out = *is_depth ? WMTPixelFormatDepth32 : WMTPixelFormatRGBA8; return 1; }
static int mad_bc_is_dxbc(const void *bc, SIZE_T len) { return bc && len >= 4 && !memcmp(bc, "DXBC", 4); }   /* the harness's DXIL starts "DXIL" */
static void mad_name_thread(const wchar_t *n) { (void)n; }
static obj_handle_t NSAutoreleasePool_alloc_init(void) { return 0; }
static obj_handle_t mad_pso_var_build(struct mad_pso *p, const UINT s[16], int *u) { (void)p; (void)s; (void)u; return 0; }
static LONG64 mad_qpc(void) { return 0; }
static volatile LONG64 g_pt_realize; static volatile LONG g_pn_realize, g_pso_lazy_built, g_pso_lazy_failed;
static int g_pso_drawn_set;
static volatile LONG g_pds_async, g_pds_async_full;
static void mad_pds_note(struct mad_pso *p) { (void)p; }
static int mad_lzlib_restore(struct mad_pso *p) { (void)p; return 1; }
static void mad_log_nserror(const char *w, obj_handle_t e) { (void)w; (void)e; }
/* Metal handles: every one made is released exactly once */
static volatile LONG t_handles, t_released, t_bad_release;
#define H_RPS(id) ((obj_handle_t)0x500000000ull | (id))
#define H_FN(id, k) ((obj_handle_t)0x700000000ull | ((obj_handle_t)(k) << 24) | (id))
static void NSObject_release(obj_handle_t o) { if (o == 1) InterlockedIncrement(&t_bad_release); InterlockedIncrement(&t_released); }
static int g_cb_unretained;
static void mad_uret_push(struct mad_device *d, obj_handle_t o, int a, void *b, int c) { (void)d; (void)o; (void)a; (void)b; (void)c; }
static void mad_pd_purge(const void *o) { (void)o; }
static void mad_tess_free(struct mad_device *d, struct mad_tess *t) { (void)d; (void)t; }
/* the root signature: references counted, a use after the last Release counted */
static volatile LONG t_rs_dead_use;
static ULONG STDMETHODCALLTYPE rootsig_AddRef(ID3D12RootSignature *T) {
    struct mad_rootsig *r = (struct mad_rootsig *)T; if (__atomic_load_n(&r->dead, __ATOMIC_SEQ_CST)) InterlockedIncrement(&t_rs_dead_use);
    return (ULONG)InterlockedIncrement(&r->refs); }
static ULONG STDMETHODCALLTYPE rootsig_Release(ID3D12RootSignature *T) {
    struct mad_rootsig *r = (struct mad_rootsig *)T; LONG n = InterlockedDecrement(&r->refs);
    if (n < 0 || __atomic_load_n(&r->dead, __ATOMIC_SEQ_CST)) InterlockedIncrement(&t_rs_dead_use);
    if (n == 0) __atomic_store_n(&r->dead, 1, __ATOMIC_SEQ_CST);
    return (ULONG)n; }

/* every pipeline the harness creates carries its id: in the VS bytecode, the first semantic name and the render-target count */
#define K_FAIL_CONV 1   /* the converter refuses it */
#define K_FAIL_MTL  2   /* Metal refuses its (plain or geometry) build */
#define K_DS        4   /* the drawn set holds it */
#define K_GEO1      8   /* a DXIL geometry-shader pipeline (gs_emu 1) */
#define K_GEO2     16   /* a DXIL hull + domain pipeline (gs_emu 2) */
#define K_NOPS     32   /* no pixel shader */
#define K_DXBC     64   /* DXBC bytecode: converted at creation */
struct t_info { volatile LONG used; UINT kind; volatile LONG fills, fills_game, plain_builds, geo_builds, geo_builds_game, drawn, released; };
#define T_MAX 40000
static struct t_info TI[T_MAX];
static volatile LONG t_next_id = 1;
static UINT t_id_of_bc(const unsigned char *bc) { UINT id; memcpy(&id, bc + 4, 4); return id; }
static unsigned t_rand(unsigned *s) { *s = *s * 1103515245u + 12345u; return (*s >> 8) & 0xffffff; }
static void t_spin(unsigned n) { volatile unsigned k; for (k = 0; k < n; k++) ; }
static volatile LONG t_pause;   /* phase b: the workers stall inside a conversion */

static UINT t_pat(UINT id, UINT k) { return id * 2654435761u ^ (k * 40503u) ^ 0x5a5a5a5au; }
/* every field mad_gps_fill wrote, complete (a draw passes the gate only after this holds) */
static int t_complete(struct mad_pso *p, UINT id) {
    UINT k, kind = TI[id].kind;
    if (p->vs_fn != H_FN(id, 1) || p->backend != 7 || p->cb_bind != t_pat(id, 1) || p->arg_bind != t_pat(id, 2)) return 0;
    if (!(kind & K_NOPS) && p->ps_fn != H_FN(id, 2)) return 0;
    for (k = 0; k < 8; k++) if (p->root_off[k] != t_pat(id, 10 + k)) return 0;
    if (!p->has_root_off || p->static_off != t_pat(id, 30) || !p->has_static_off || p->nair != 1 + id % 4 || !p->air) return 0;
    for (k = 0; k < p->nair; k++) if (p->air[k].a != t_pat(id, 40 + k) || p->air[k].b != id) return 0;
    for (k = 0; k < 16; k++) if (p->vb_stride[k] != (t_pat(id, 50 + k) & 0xff)) return 0;
    if (p->vb_mask != (t_pat(id, 70) & 0xffff)) return 0;
    if (kind & (K_GEO1 | K_GEO2)) return p->gs_emu == (kind & K_GEO2 ? 2 : 1) && p->dt.mesh_prims == id && !p->geo;
    return p->rp.tag == id && p->vd.tag == id && p->has_vd && !p->conv && p->rp.vertex_function == p->vs_fn;
}
static obj_handle_t mad_new_render_pipeline(obj_handle_t dev, const struct WMTRenderPipelineInfo *rp, const struct WMTVertexDescriptorInfo *vd,
                                            obj_handle_t *err, const char *name) {
    struct mad_pso *p = (struct mad_pso *)((char *)rp - offsetof(struct mad_pso, rp)); UINT id = rp->tag; unsigned s = id;
    (void)dev; (void)vd; (void)err; (void)name;
    V(id > 0 && id < T_MAX && !(TI[id].kind & (K_GEO1 | K_GEO2 | K_FAIL_CONV)), "a plain build only of a converted plain pipeline");
    if (!id || id >= T_MAX) return 0;
    V(t_complete(p, id), "the plain build sees the whole conversion");
    InterlockedIncrement(&TI[id].plain_builds);
    t_spin(t_rand(&s) % 4000);
    if (TI[id].kind & K_FAIL_MTL) return 0;
    InterlockedIncrement(&t_handles);
    return H_RPS(id);
}
static obj_handle_t MTLDevice_newGeometryEmulationPipelineState(obj_handle_t dev, const struct WMTMeshRenderPipelineInfo *mp,
                                                                 const struct WMTGeometryEmulationInfo *ge, obj_handle_t *err) {
    UINT id = mp->tag; unsigned s = id; char want[32];
    (void)dev; (void)err;
    V(id > 0 && id < T_MAX && (TI[id].kind & (K_GEO1 | K_GEO2)) && ge->tag == id, "a geometry build of a geometry pipeline");
    if (!id || id >= T_MAX) return 0;
    snprintf(want, sizeof want, "vs%u", id); V(!strcmp(ge->vertex_function, want), "the kept descriptors");
    InterlockedIncrement(&TI[id].geo_builds);
    if (t_game) InterlockedIncrement(&TI[id].geo_builds_game);
    while (!t_game && __atomic_load_n(&t_pause, __ATOMIC_SEQ_CST)) t_yield();
    t_spin(t_rand(&s) % 6000);
    if (TI[id].kind & K_FAIL_MTL) return 0;
    InterlockedIncrement(&t_handles);
    return H_RPS(id);
}
/* creation's other callees */
static void mad_resolve_target(struct mad_device *d) { (void)d; }
static int mad_skin_on(void) { return 0; }
static UINT64 mad_fnv64(const void *b, SIZE_T n) { (void)b; (void)n; return 0; }
static void mad_skin_layout(struct mad_pso *p, const D3D12_INPUT_LAYOUT_DESC *l) { (void)p; (void)l; }
static void mad_bc_keep_ex(UINT64 h, const void *b, SIZE_T n, int i) { (void)h; (void)b; (void)n; (void)i; }
static volatile LONG g_tess_psos, g_pso_uav_free_n, g_pso_uav_used_n;
static int mad_dxil_stage_uav_free(const void *b, SIZE_T n) { (void)b; (void)n; return 0; }
static LONG64 g_presents_now;
static DWORD mad_tick_ms(void) { return 0; }
struct ID3D12PipelineStateVtbl { int unused; };
static ID3D12PipelineStateVtbl g_pso_vtbl;
static const IID IID_ID3D12PipelineState;
static struct mad_gps_probe *mad_gps_probe_cur(void) { return NULL; }
static HRESULT pso_QI(ID3D12PipelineState *T, REFIID r, void **o) { (void)r; InterlockedIncrement(&((struct mad_pso *)T)->refs); *o = T; return S_OK; }

#define calloc t_calloc
#define malloc t_malloc
#define free t_free
''' + blockA + blockB + r'''
/* the simulated conversion: checks the description it was handed, then writes every field the draw path reads, slowly */
static HRESULT mad_gps_fill(struct mad_device *d, struct mad_pso *p, const D3D12_GRAPHICS_PIPELINE_STATE_DESC *desc, int *ds_async, int *placeholder) {
    const unsigned char *vs = desc->VS.pShaderBytecode; UINT id, k, kind; unsigned s;
    struct mad_rootsig *rs = (struct mad_rootsig *)desc->pRootSignature;
    (void)d;
    while (!t_game && __atomic_load_n(&t_pause, __ATOMIC_SEQ_CST)) t_yield();
    V(vs && desc->VS.BytecodeLength == 64 && (!memcmp(vs, "DXIL", 4) || !memcmp(vs, "DXBC", 4)), "VS bytecode intact");
    if (!vs) return E_INVALIDARG;
    id = t_id_of_bc(vs); V(id > 0 && id < T_MAX, "pipeline id"); if (!id || id >= T_MAX) return E_FAIL;
    kind = TI[id].kind; s = id;
    for (k = 8; k < 64; k++) V(vs[k] == (unsigned char)(id * 31u + k), "VS bytecode bytes are the app's (a copy, not its freed buffer)");
    if (kind & K_NOPS) V(!desc->PS.pShaderBytecode, "no PS");
    else { const unsigned char *ps = desc->PS.pShaderBytecode; V(ps && desc->PS.BytecodeLength == 40, "PS present");
           if (ps) for (k = 0; k < 40; k++) V(ps[k] == (unsigned char)(id * 7u + k), "PS bytecode bytes"); }
    V(desc->InputLayout.NumElements == 3 && desc->InputLayout.pInputElementDescs, "input layout");
    if (desc->InputLayout.pInputElementDescs && desc->InputLayout.NumElements == 3) {
        char want[32]; snprintf(want, sizeof want, "POS%u", id);
        V(desc->InputLayout.pInputElementDescs[0].SemanticName && !strcmp(desc->InputLayout.pInputElementDescs[0].SemanticName, want), "semantic name copied");
        V(desc->InputLayout.pInputElementDescs[1].SemanticName && !strcmp(desc->InputLayout.pInputElementDescs[1].SemanticName, "TEXCOORD"), "semantic name copied");
        V(!desc->InputLayout.pInputElementDescs[2].SemanticName, "a NULL name stays NULL");
        V(desc->InputLayout.pInputElementDescs[1].SemanticIndex == id % 5 && desc->InputLayout.pInputElementDescs[2].AlignedByteOffset == id, "element fields");
    }
    V(desc->NumRenderTargets == 1 + id % 3, "render targets");
    V(rs && !__atomic_load_n(&rs->dead, __ATOMIC_SEQ_CST) && __atomic_load_n(&rs->refs, __ATOMIC_SEQ_CST) > 0, "root signature alive while converting");
    InterlockedIncrement(&TI[id].fills);
    if (t_game) InterlockedIncrement(&TI[id].fills_game);
    for (k = 0; k < 8; k++) if (desc->RTVFormats[k] == T_BAD_FORMAT) return E_NOTIMPL;
    if (kind & K_FAIL_CONV) { p->vs_fn = H_FN(id, 1); InterlockedIncrement(&t_handles); *placeholder = 1; return S_OK; }   /* pso-placeholder */
    /* what the converter and the reflection write, field by field (a draw that read any of them early would see a mix) */
    p->vs_fn = H_FN(id, 1); InterlockedIncrement(&t_handles); t_spin(t_rand(&s) % 3000);
    if (!(kind & K_NOPS)) { p->ps_fn = H_FN(id, 2); InterlockedIncrement(&t_handles); }
    snprintf(p->vs_name, sizeof p->vs_name, "vs%u", id); snprintf(p->ps_name, sizeof p->ps_name, "ps%u", id);
    p->backend = 7; p->cb_bind = t_pat(id, 1); p->arg_bind = t_pat(id, 2);
    for (k = 0; k < 8; k++) { p->root_off[k] = t_pat(id, 10 + k); if (k == 3) t_spin(t_rand(&s) % 2000); }
    p->has_root_off = 1; p->static_off = t_pat(id, 30); p->has_static_off = 1;
    p->nair = 1 + id % 4; p->air = malloc(p->nair * sizeof *p->air);
    if (!p->air) return E_OUTOFMEMORY;
    for (k = 0; k < p->nair; k++) { p->air[k].a = t_pat(id, 40 + k); p->air[k].b = id; }
    for (k = 0; k < 16; k++) p->vb_stride[k] = t_pat(id, 50 + k) & 0xff;
    p->vb_mask = t_pat(id, 70) & 0xffff;
    if (kind & (K_GEO1 | K_GEO2)) {
        struct WMTMeshRenderPipelineInfo mp; struct WMTGeometryEmulationInfo ge; struct mad_gps_probe *gps = NULL;
        p->gs_emu = kind & K_GEO2 ? 2 : 1; p->dt.input_cps = 3; p->dt.mesh_prims = id; p->gs_max_prims = id % 7 + 1;
        memset(&mp, 0, sizeof mp); memset(&ge, 0, sizeof ge);
        mp.tag = id; ge.tag = id; snprintf(ge.vertex_function, sizeof ge.vertex_function, "vs%u", id); ge.tessellation = p->gs_emu == 2;
        p->rp.tag = 0;
''' + geo_snip + r'''        } else {   /* the creating thread's build, as the real one */
            obj_handle_t built = MTLDevice_newGeometryEmulationPipelineState(d->mtl_device, &mp, &ge, NULL);
            p->rps = built; if (!built) p->gs_emu = 0;
        }
        (void)gps;
        return S_OK;
    }
    p->rp.tag = id; p->rp.vertex_function = p->vs_fn; p->rp.fragment_function = p->ps_fn; t_spin(t_rand(&s) % 2000);
    p->vd.tag = id; p->has_vd = 1; p->device_handle = (obj_handle_t)0xdead0000; InitializeCriticalSection(&p->var_lock);
    p->lazy = 1;
    *ds_async = !!(kind & K_DS);
    if (*ds_async) p->drawn_noted = 1;
    return S_OK;
}
''' + rel + impl + r'''
#undef calloc
#undef malloc
#undef free

/* exec_draw's pipeline gate, as extracted: 1 = the draw goes on with e->pso, 0 = skipped */
struct mad_exec { struct mad_pso *pso; LONG skipped; };
#define MAD_SKIP(e) ((e)->skipped++)
static int draw_gate(struct mad_exec *e) {
    static unsigned said_nopso;
''' + gate + r'''    return 1;
}

/* ---- the game ----------------------------------------------------------------------------------------------------------------- */
static struct mad_device DEV = { 0xd3d0000 };
#define NRS 16
static struct mad_rootsig RS[NRS];
static struct mad_rootsig *RSD[T_MAX];   /* per-pipeline root signatures (freed by the harness at the end, all dead by then) */
static volatile LONG t_draw_errs, t_draws_ok, t_draws_skipped, t_rel_early, t_ds_unasked, t_notimpl, t_created;
static UINT t_kind_for(UINT id, int phase) {
    UINT k = 0;
    if (id % 11 == 3) k |= K_FAIL_CONV;
    if (id % 13 == 5) k |= K_FAIL_MTL;
    if (id % 5 == 0) k |= K_DS;
    if (id % 9 == 2) k |= K_GEO2; else if (id % 17 == 4) k |= K_GEO1;
    if (id % 6 == 1) k |= K_NOPS;
    if (id % 23 == 7) k |= K_DXBC;
    if (k & (K_GEO1 | K_GEO2)) k &= ~(K_FAIL_CONV | K_DS);
    (void)phase;
    return k;
}
/* one CreateGraphicsPipelineState with the app's own buffers, scribbled and freed once it returns */
static struct mad_pso *t_create(UINT id, UINT kind, int bad_rt, HRESULT *hr_out) {
    D3D12_GRAPHICS_PIPELINE_STATE_DESC desc; D3D12_INPUT_ELEMENT_DESC *el; unsigned char *vs, *ps = NULL, *gs = NULL; char *n0, *n1;
    void *out = NULL; HRESULT hr; UINT k;
    TI[id].kind = kind; __atomic_store_n(&TI[id].used, 1, __ATOMIC_SEQ_CST);
    memset(&desc, 0, sizeof desc);
    vs = malloc(64); memcpy(vs, kind & K_DXBC ? "DXBC" : "DXIL", 4); memcpy(vs + 4, &id, 4); for (k = 8; k < 64; k++) vs[k] = (unsigned char)(id * 31u + k);
    desc.VS.pShaderBytecode = vs; desc.VS.BytecodeLength = 64;
    if (!(kind & K_NOPS)) { ps = malloc(40); for (k = 0; k < 40; k++) ps[k] = (unsigned char)(id * 7u + k); desc.PS.pShaderBytecode = ps; desc.PS.BytecodeLength = 40; }
    if (kind & (K_GEO1 | K_GEO2)) { gs = malloc(16); memset(gs, 0x47, 16); memcpy(gs, "DXIL", 4);
        if (kind & K_GEO1) { desc.GS.pShaderBytecode = gs; desc.GS.BytecodeLength = 16; }
        else { desc.HS.pShaderBytecode = gs; desc.HS.BytecodeLength = 16; desc.DS.pShaderBytecode = gs; desc.DS.BytecodeLength = 16; } }
    el = calloc(3, sizeof *el); n0 = malloc(32); n1 = malloc(16);
    snprintf(n0, 32, "POS%u", id); strcpy(n1, "TEXCOORD");
    el[0].SemanticName = n0; el[1].SemanticName = n1; el[1].SemanticIndex = id % 5; el[2].SemanticName = NULL; el[2].AlignedByteOffset = id;
    desc.InputLayout.pInputElementDescs = el; desc.InputLayout.NumElements = 3;
    desc.NumRenderTargets = 1 + id % 3; for (k = 0; k < desc.NumRenderTargets; k++) desc.RTVFormats[k] = 28;
    if (bad_rt) desc.RTVFormats[0] = T_BAD_FORMAT;
    if (id % 4 == 1) {   /* a root signature of its own, released by the app as soon as the pipeline exists */
        struct mad_rootsig *r = calloc(1, sizeof *r); r->refs = 1; r->id = id; RSD[id] = r;
        desc.pRootSignature = (ID3D12RootSignature *)r;
    } else desc.pRootSignature = (ID3D12RootSignature *)&RS[id % NRS];
    hr = device_CreateGraphicsPipelineState_impl((ID3D12Device *)&DEV, &desc, &IID_ID3D12PipelineState, &out);
    if (RSD[id]) rootsig_Release((ID3D12RootSignature *)RSD[id]);
    /* the app's memory is gone: what the worker reads must be its own copy */
    memset(vs, 0xEE, 64); free(vs); if (ps) { memset(ps, 0xEE, 40); free(ps); } if (gs) free(gs);
    memset(n0, 'Z', 31); n0[31] = 0; memset(n1, 'Z', 15); n1[15] = 0; free(n0); free(n1);
    memset(el, 0xEE, 3 * sizeof *el); free(el);
    *hr_out = hr;
    InterlockedIncrement(&t_created);
    return SUCCEEDED(hr) ? out : NULL;
}
static int t_should_draw(UINT kind) { return !(kind & (K_FAIL_CONV | K_FAIL_MTL)); }
struct game { int id, n, phase; unsigned seed; struct mad_pso **pso; UINT *ids; int nheld; volatile LONG done; };
#define NG 4
static struct game G[NG];
static UINT64 t_now_ms(void) {
#ifdef _WIN32
    return GetTickCount64();
#else
    struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts); return (UINT64)ts.tv_sec * 1000ull + (UINT64)ts.tv_nsec / 1000000ull;
#endif
}
static int t_draw_one(struct mad_pso *p, UINT id) {
    struct mad_exec e; e.pso = p; e.skipped = 0;
    if (!draw_gate(&e)) { V(e.skipped == 1, "a skipped draw is counted once"); InterlockedIncrement(&t_draws_skipped); return 0; }
    /* past the gate: the pipeline is complete, whatever thread built it */
    V(__atomic_load_n(&p->rps, __ATOMIC_ACQUIRE) == H_RPS(id), "the pipeline the draw binds is this one's");
    V(t_complete(p, id), "the draw sees a complete pipeline (rps published after everything else)");
    V(t_should_draw(TI[id].kind), "a refused pipeline is never drawn");
    InterlockedIncrement(&t_draws_ok);
    if (!TI[id].drawn) InterlockedExchange(&TI[id].drawn, 1);
    return 1;
}
static void *game_main(void *arg) {
    struct game *g = arg; int i, left, k; UINT64 t0;
    t_game = 1;
    g->pso = calloc((size_t)g->n, sizeof *g->pso); g->ids = calloc((size_t)g->n, sizeof *g->ids); g->nheld = 0;
    for (i = 0; i < g->n; i++) {
        UINT id = (UINT)InterlockedIncrement(&t_next_id) - 1; HRESULT hr; UINT kind = t_kind_for(id, g->phase);
        int bad_rt = (id % 97) == 13 && !(kind & (K_GEO1 | K_GEO2));
        struct mad_pso *p;
        if (bad_rt) kind &= ~(K_FAIL_CONV | K_FAIL_MTL | K_DS);
        p = t_create(id, kind, bad_rt, &hr);
        if (bad_rt) { V(hr == E_NOTIMPL && !p, "an unsupported render-target format is E_NOTIMPL at creation"); InterlockedIncrement(&t_notimpl); continue; }
        if ((kind & K_FAIL_CONV) && ((kind & K_DXBC) || !t_cfg_conv || g_capture_left)) {   /* converted here: the placeholder comes back at once */
            V(SUCCEEDED(hr) && p && !p->rps && !p->lazy, "a placeholder from the creating thread");
        } else V(SUCCEEDED(hr) && p, "created");
        if (!p) continue;
        if (id % 7 == 0) {   /* released at once: while queued, converting or building on D3D12PsoAsync */
            InterlockedExchange(&TI[id].released, 1); InterlockedIncrement(&t_rel_early);
            pso_Release((ID3D12PipelineState *)p);
            continue;
        }
        g->pso[g->nheld] = p; g->ids[g->nheld] = id; g->nheld++;
        if ((id % 3) && t_should_draw(kind)) t_draw_one(p, id);   /* a draw right away: during the conversion / build */
    }
    /* draw everything drawable (a third left undrawn: converted-only or built by the drawn set) until each has been drawn once */
    t0 = t_now_ms();
    for (;;) {
        left = 0;
        for (k = 0; k < g->nheld; k++) {
            UINT id = g->ids[k];
            if (id % 3 == 0 || !t_should_draw(TI[id].kind)) {
                if (!(id % 3) && (t_rand(&g->seed) & 15) == 0 && !t_should_draw(TI[id].kind)) {   /* a refused one: drawn, never passes */
                    struct mad_exec e; e.pso = g->pso[k]; e.skipped = 0; V(!draw_gate(&e), "a refused pipeline's draw is skipped");
                }
                continue;
            }
            if (!TI[id].drawn) { left++; t_draw_one(g->pso[k], id); }
            else if ((t_rand(&g->seed) & 7) == 0) t_draw_one(g->pso[k], id);
        }
        if (!left) break;
        if (t_now_ms() - t0 > 20000) { printf("FAIL: game %d: %d pipelines never became drawable in 20 s (a lost build)\n", g->id, left); InterlockedIncrement(&t_errs); break; }
        t_yield();
    }
    __atomic_store_n(&g->done, 1, __ATOMIC_SEQ_CST);
    return NULL;
}
#ifdef _WIN32
typedef HANDLE test_thread_t;
struct tramp { void *(*fn)(void *); void *arg; };
static unsigned __stdcall test_tramp(void *p) { struct tramp t = *(struct tramp *)p; free(p); t.fn(t.arg); return 0; }
static test_thread_t spawn(void *(*fn)(void *), void *arg) { struct tramp *t = malloc(sizeof *t); t->fn = fn; t->arg = arg; return (HANDLE)_beginthreadex(NULL, 0, test_tramp, t, 0, NULL); }
static void join(test_thread_t t) { WaitForSingleObject(t, INFINITE); CloseHandle(t); }
#else
typedef pthread_t test_thread_t;
static test_thread_t spawn(void *(*fn)(void *), void *arg) { pthread_t t; pthread_create(&t, NULL, fn, arg); return t; }
static void join(test_thread_t t) { pthread_join(t, NULL); }
#endif
static volatile LONG t_done; static int t_watchdog_s = 180;
static void *watchdog(void *p) {
    int s;
    for (s = 0; s < t_watchdog_s * 10 && !__atomic_load_n(&t_done, __ATOMIC_SEQ_CST); s++) Sleep(100);
    if (!__atomic_load_n(&t_done, __ATOMIC_SEQ_CST)) { printf("FAIL: hung for %d s in phase %s\n", t_watchdog_s, (const char *)p); fflush(stdout); _Exit(3); }
    return NULL;
}
/* the queue idle: every item done and its reference dropped */
static int t_idle(void) {
    LONG q = __atomic_load_n(&g_pa_queued, __ATOMIC_SEQ_CST);
    return q == __atomic_load_n(&g_pa_built, __ATOMIC_SEQ_CST) + __atomic_load_n(&g_pa_failed, __ATOMIC_SEQ_CST) + __atomic_load_n(&g_pa_conv_only, __ATOMIC_SEQ_CST)
        && g_pa_draw.next == &g_pa_draw && g_pa_background.next == &g_pa_background;
}
static void t_wait_idle(const char *phase) {
    UINT64 t0 = t_now_ms();
    while (!t_idle()) { if (t_now_ms() - t0 > 20000) { printf("FAIL: the queue never went idle in phase %s\n", phase); InterlockedIncrement(&t_errs); return; } Sleep(1); }
    Sleep(20);   /* the last item's reference drop follows its count */
}
static void run_phase(const char *name, int phase, int n) {
    test_thread_t th[NG], wd; int i;
    __atomic_store_n(&t_done, 0, __ATOMIC_SEQ_CST);
    wd = spawn(watchdog, (void *)name);
    for (i = 0; i < NG; i++) { G[i].id = i; G[i].n = n; G[i].phase = phase; G[i].seed = 77u + 13u * (unsigned)i + (unsigned)phase * 1000u; G[i].done = 0; th[i] = spawn(game_main, &G[i]); }
    for (i = 0; i < NG; i++) join(th[i]);
    t_wait_idle(name);
    __atomic_store_n(&t_done, 1, __ATOMIC_SEQ_CST);
    join(wd);
}
static void release_all(void) {
    int i, k;
    for (i = 0; i < NG; i++) {
        for (k = 0; k < G[i].nheld; k++) { InterlockedExchange(&TI[G[i].ids[k]].released, 1); pso_Release((ID3D12PipelineState *)G[i].pso[k]); }
        free(G[i].pso); free(G[i].ids); G[i].pso = NULL; G[i].ids = NULL; G[i].nheld = 0;
    }
}
/* after a phase: what each pipeline went through, by kind */
static void phase_report(const char *name, UINT from, UINT to, int async_conv, int async_tess) {
    UINT id; long conv_off = 0, conv_game = 0, geo_off = 0, geo_game = 0, multi = 0, undrawn_ds_unbuilt = 0;
    for (id = from; id < to; id++) {
        struct t_info *t = &TI[id]; UINT kind = t->kind;
        if (!t->used) continue;
        if (t->fills > 1) multi++;
        if (t->fills && !t->fills_game) conv_off++; else if (t->fills_game) conv_game++;
        if (t->geo_builds && !t->geo_builds_game) geo_off++; else if (t->geo_builds_game) geo_game++;
        V(t->plain_builds <= 1 && t->geo_builds <= 1, "built at most once");
        if (kind & K_DXBC) V(!t->fills || t->fills_game, "DXBC is converted at creation");
        if (!async_conv && !(kind & (K_GEO1 | K_GEO2)) && t->fills) V(t->fills_game, "pso-async-convert = 0: converted at creation");
        if (!async_tess && (kind & (K_GEO1 | K_GEO2)) && t->geo_builds) V(t->geo_builds_game, "pso-async-tess = 0: built at creation");
    }
    V(multi == 0, "every description converted once");
    printf("%s: converted off the creating thread %ld / at creation %ld; geometry built off it %ld / at creation %ld\n", name, conv_off, conv_game, geo_off, geo_game);
    (void)undrawn_ds_unbuilt;
}
int main(int argc, char **argv) {
    UINT id0, id1; int i;
    if (argc > 1) t_watchdog_s = atoi(argv[1]);
    setvbuf(stdout, NULL, _IONBF, 0);
    for (i = 0; i < NRS; i++) { RS[i].refs = 1; RS[i].id = (UINT)i; }
    mad_pso_async_748_log();
    T(g_pso_async_tess == 1 && g_pso_async_convert == 1 && t_sd_loads == 1 && t_logs >= 1);

    /* a: defaults -- creation, draws during the conversion and the build, release while queued, refusals, the drawn set */
    id0 = (UINT)t_next_id;
    run_phase("default", 0, 900);
    id1 = (UINT)t_next_id;
    phase_report("default", id0, id1, 1, 1);
    printf("default: %ld created, %ld draws passed, %ld skipped while pending, %ld released at once; queued %ld (built %ld, failed %ld, "
           "converted-only %ld); conversions queued %ld (done %ld, refused %ld, queue full %ld); geometry queued %ld (built %ld, refused %ld, "
           "queue full %ld); E_NOTIMPL %ld\n",
           (long)t_created, (long)t_draws_ok, (long)t_draws_skipped, (long)t_rel_early, (long)g_pa_queued, (long)g_pa_built, (long)g_pa_failed,
           (long)g_pa_conv_only, (long)g_pa_conv_q, (long)g_pa_conv_done, (long)g_pa_conv_failed, (long)g_pa_conv_full, (long)g_pa_tess_q,
           (long)g_pa_tess_built, (long)g_pa_tess_failed, (long)g_pa_tess_full, (long)t_notimpl);
    T(g_pa_conv_q > 1000 && g_pa_conv_done > 800 && g_pa_conv_failed > 50 && g_pa_conv_only > 50 && g_pa_tess_q > 300 && g_pa_tess_built > 200 && g_pa_tess_failed > 10);
    T(t_draws_skipped > 100 && t_draws_ok > 1000 && t_rel_early > 200 && t_notimpl > 10);
    {   /* held pipelines: the drawn set's are built without a draw; the rest not drawn are converted and left lazy */
        int k; long ds_built = 0, conv_only = 0, late = 0;
        for (i = 0; i < NG; i++) for (k = 0; k < G[i].nheld; k++) {
            UINT id = G[i].ids[k]; struct mad_pso *p = G[i].pso[k]; UINT kind = TI[id].kind;
            if (kind & (K_DXBC | K_FAIL_CONV | K_FAIL_MTL | K_GEO1 | K_GEO2)) continue;
            if (TI[id].fills_game) continue;   /* converted at creation (the queue was full): as before */
            if (!TI[id].drawn && (kind & K_DS)) { V(p->rps == H_RPS(id) && t_complete(p, id), "the drawn set builds it right after its conversion"); ds_built++; }
            else if (!TI[id].drawn) { V(!p->rps && p->lazy && !p->conv && p->async_q == 0 && t_complete(p, id), "converted, left lazy and queueable"); conv_only++; }
        }
        printf("default: drawn set built without a draw %ld, converted and left lazy %ld\n", ds_built, conv_only);
        T(ds_built > 50 && conv_only > 50);
        t_game = 1;   /* half the converted-only ones drawn now: a draw queues the build of a converted pipeline */
        for (i = 0; i < NG && !t_errs; i++) for (k = 0; k < G[i].nheld && !t_errs; k++) {
            UINT id = G[i].ids[k]; struct mad_pso *p = G[i].pso[k]; UINT64 t0;
            if (TI[id].drawn || (TI[id].kind & (K_DXBC | K_FAIL_CONV | K_FAIL_MTL | K_GEO1 | K_GEO2 | K_DS)) || TI[id].fills_game || (id & 1)) continue;
            t0 = t_now_ms();
            while (!t_draw_one(p, id)) { if (t_now_ms() - t0 > 3000) { V(0, "a converted-only pipeline is built for its first draw"); break; } t_yield(); }
            late++;
        }
        t_game = 0;
        t_wait_idle("late draws");
        printf("default: %ld converted-only pipelines drawn afterwards\n", late);
        T(late > 20);
        for (i = 0; i < NG; i++) for (k = 0; k < G[i].nheld; k++) {   /* queue any converted-only K_FAIL_MTL pipeline's first draw, then confirm all are placeholders */
            UINT id = G[i].ids[k]; struct mad_pso *p = G[i].pso[k];
            if (TI[id].kind & (K_FAIL_CONV | K_FAIL_MTL)) { struct mad_exec e; e.pso = p; e.skipped = 0; V(!draw_gate(&e), "refused: draw never passes"); }
        }
        t_wait_idle("refused draws");
        for (i = 0; i < NG; i++) for (k = 0; k < G[i].nheld; k++) {
            UINT id = G[i].ids[k]; struct mad_pso *p = G[i].pso[k];
            if (TI[id].kind & (K_FAIL_CONV | K_FAIL_MTL)) { struct mad_exec e; e.pso = p; e.skipped = 0; V(!draw_gate(&e) && !p->lazy && !p->rps, "refused: a placeholder"); }
        }
    }
    release_all();

    /* b: a full queue -- the workers stall, the 2049th creation onward converts / builds at creation */
    {
        LONG full0 = g_pa_conv_full, tfull0 = g_pa_tess_full;
        __atomic_store_n(&t_pause, 1, __ATOMIC_SEQ_CST);
        id0 = (UINT)t_next_id;
        {   /* creations only (no draws while paused): one thread, 2300 of them */
            int k; struct mad_pso **v = calloc(2300, sizeof *v); UINT *ids = calloc(2300, sizeof *ids); int n = 0;
            t_game = 1;
            for (k = 0; k < 2300; k++) { UINT id = (UINT)InterlockedIncrement(&t_next_id) - 1; HRESULT hr; UINT kind = t_kind_for(id, 1) & ~(K_FAIL_CONV | K_FAIL_MTL);
                struct mad_pso *p = t_create(id, kind, 0, &hr); V(SUCCEEDED(hr) && p, "created with the queue full"); if (p) { v[n] = p; ids[n] = id; n++; } }
            T(g_pa_conv_full > full0 && g_pa_tess_full > tfull0);
            for (k = 0; k < n; k++) {   /* the ones done at creation are complete already */
                UINT id = ids[k];
                if (TI[id].fills_game && !(TI[id].kind & (K_GEO1 | K_GEO2))) V(!v[k]->conv && v[k]->lazy && t_complete(v[k], id), "converted at creation with the queue full");
                if (TI[id].geo_builds_game) V(v[k]->rps == H_RPS(id) && t_complete(v[k], id), "built at creation with the queue full");
            }
            __atomic_store_n(&t_pause, 0, __ATOMIC_SEQ_CST);
            t_game = 0;
            t_wait_idle("queue full");
            t_game = 1;
            for (k = 0; k < n; k++) if (t_should_draw(TI[ids[k]].kind)) { UINT64 t0 = t_now_ms(); while (!t_draw_one(v[k], ids[k])) { if (t_now_ms() - t0 > 10000) { V(0, "drawable after the stall"); break; } t_yield(); } }
            t_game = 0;
            t_wait_idle("queue full draws");
            printf("queue full: %ld conversions and %ld geometry builds done at creation\n", (long)(g_pa_conv_full - full0), (long)(g_pa_tess_full - tfull0));
            for (k = 0; k < n; k++) pso_Release((ID3D12PipelineState *)v[k]);
            free(v); free(ids);
        }
    }

    /* c: pso-async-tess = 0 and pso-async-convert = 0 -- everything at creation, as before */
    {
        LONG cq = g_pa_conv_q, tq = g_pa_tess_q;
        g_pso_async_tess = -1; g_pso_async_convert = -1; t_cfg_tess = 0; t_cfg_conv = 0;
        T(mad_pso_async_tess_on() == 0 && mad_pso_async_convert_on() == 0);
        id0 = (UINT)t_next_id; run_phase("kill switches", 2, 250); id1 = (UINT)t_next_id;
        phase_report("kill switches", id0, id1, 0, 0);
        T(g_pa_conv_q == cq && g_pa_tess_q == tq);
        release_all();
        g_pso_async_tess = -1; g_pso_async_convert = -1; t_cfg_tess = 1; t_cfg_conv = 1;
    }
    /* d: a frame capture pending -- the creation stays on the creating thread */
    {
        LONG cq = g_pa_conv_q, tq = g_pa_tess_q;
        g_capture_left = 1;
        id0 = (UINT)t_next_id; run_phase("capture", 3, 150); id1 = (UINT)t_next_id;
        phase_report("capture", id0, id1, 0, 0);
        T(g_pa_conv_q == cq && g_pa_tess_q == tq);
        release_all();
        g_capture_left = 0;
    }
    /* e: pso-async = 0 -- neither (the gates follow it) */
    g_pso_async = -1; g_pso_async_tess = -1; g_pso_async_convert = -1; t_cfg_async = 0;
    T(mad_pso_async_on() == 0 && mad_pso_async_tess_on() == 0 && mad_pso_async_convert_on() == 0);

    /* after the last Release: every block, every Metal handle, every root-signature reference */
    printf("after the last Release: %lld blocks live; Metal handles made %ld, released %ld; root-signature references %ld (dead uses %ld)\n",
           (long long)t_live, (long)t_handles, (long)t_released, (long)(RS[0].refs + RS[1].refs + RS[2].refs), (long)t_rs_dead_use);
    T(t_live == 0);
    T(t_handles == t_released && t_bad_release == 0);
    for (i = 0; i < NRS; i++) T(RS[i].refs == 1 && !RS[i].dead);
    {   /* the per-pipeline ones: the app's reference and every job's dropped */
        long n = 0, alive = 0;
        for (i = 0; i < T_MAX; i++) if (RSD[i]) { n++; if (RSD[i]->refs != 0 || !RSD[i]->dead) alive++; free(RSD[i]); RSD[i] = NULL; }
        printf("per-pipeline root signatures: %ld, %ld still referenced\n", n, alive);
        T(n > 500 && alive == 0);
    }
    T(t_rs_dead_use == 0);
    if (t_errs) printf("FAIL: %ld violations\n", (long)t_errs);
    T(t_errs == 0);
    printf(bad ? "bad\n" : "all\n");
    return bad;
}
'''

# The mutations: each breaks the real code one way and must fail the run.
MUTATIONS = [
    ("no async_q reset after a conversion nobody waits for (its later draws never queue it)",
     "        InterlockedExchange(&p->async_q, 0);\n        if (!InterlockedCompareExchange(&p->conv_wait, 0, 0)) return 2;",
     "        if (!InterlockedCompareExchange(&p->conv_wait, 0, 0)) return 2;"),
    ("the conversion does not free its job (the copy and the root-signature reference leak)",
     "    p->conv = NULL;\n    mad_conv_job_free(j);", "    p->conv = NULL;"),
    ("mad_pso_realize does not tell a geometry pipeline from a plain one",
     "    if (!p->rps && p->lazy && p->geo) mad_pso_geo_build_locked(p);", "    if (0) mad_pso_geo_build_locked(p);"),
    ("a shallow bytecode copy (the app's freed buffer is read)",
     "memcpy(at, desc->VS.pShaderBytecode, vs); j->desc.VS.pShaderBytecode = at; at += vs;",
     "j->desc.VS.pShaderBytecode = desc->VS.pShaderBytecode; at += vs;"),
    ("no root-signature reference in the job",
     "    if (j->desc.pRootSignature) rootsig_AddRef(j->desc.pRootSignature);", ""),
    ("a converter refusal leaves the pipeline lazy (built from half a state)",
     "        __atomic_store_n(&p->lazy, 0, __ATOMIC_RELEASE);   /* draws with it are skipped from now on */\n        if (n <= 8 || !(n % 100))\n            d3d12_log(\"[madeira-d3d12] 0.1.748 pso-async-convert",
     "        if (n <= 8 || !(n % 100))\n            d3d12_log(\"[madeira-d3d12] 0.1.748 pso-async-convert"),
    ("a Metal refusal of a geometry pipeline leaves it lazy",
     "        __atomic_store_n(&p->lazy, 0, __ATOMIC_RELEASE);   /* draws with it are skipped from now on */\n        n = InterlockedIncrement(&g_pa_tess_failed);",
     "        n = InterlockedIncrement(&g_pa_tess_failed);"),
    ("the draw gate passes a pipeline that is not built",
     "    if (!e->pso || (!__atomic_load_n(&e->pso->rps, __ATOMIC_ACQUIRE) && !e->pso->tess)) {",
     "    if (!e->pso) {"),
    ("semantic names not copied (the app's freed strings are read)",
     "        el[k].SemanticName = src[k].SemanticName ? (const char *)at : NULL;", "        el[k].SemanticName = src[k].SemanticName;"),
]


def build_and_run(name, code, asan=True, args=()):
    with tempfile.TemporaryDirectory() as tmp:
        c = Path(tmp) / (name + ".c")
        exe = Path(tmp) / (name + (".exe" if WIN else ""))
        c.write_text(code, encoding="utf-8")
        base = [cc, "-std=gnu11", "-O1", "-g", "-Wall", "-Werror", "-Wno-unused-function", "-Wno-unused-variable"]
        if not WIN:
            base += ["-pthread"]
        tried = []
        for extra in ((["-fsanitize=address", "-fno-omit-frame-pointer"], []) if asan else ([],)):
            b = subprocess.run(base + extra + [str(c), "-o", str(exe)], capture_output=True, text=True)
            tried.append(b.stdout + b.stderr)
            if b.returncode == 0:
                break
        else:
            return None, "\n".join(tried), False
        try:
            r = subprocess.run([str(exe), *args], capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired as t:
            r = subprocess.CompletedProcess(t.cmd, 124, (t.stdout or b"").decode("utf-8", "replace") if isinstance(t.stdout, bytes) else (t.stdout or ""), "timeout")
        return r, "", bool(extra)


if not cc:
    check("a host C compiler", False, "set CC")
else:
    r, err, asan = build_and_run("psoasync", HARNESS)
    if r is None:
        check("host build: the real pso-async-tess / pso-async-convert code under game threads and two workers (build)", False, err[-4000:])
    else:
        for line in r.stdout.splitlines():
            if not line.startswith("FAIL") and line not in ("all", "bad"):
                print("     " + line)
        check("host build" + (" (ASan)" if asan else "") + ": CreateGraphicsPipelineState -> D3D12PsoAsync conversion and geometry build -> "
              "draws skipped and promoted until a complete pipeline is published -> release while queued or building -> refusals are "
              "placeholders; the drawn set builds without a draw; a full queue, the kill switches and a capture stay at creation; "
              "E_NOTIMPL stays synchronous; every block, Metal handle and root-signature reference accounted for",
              r.returncode == 0 and r.stdout.strip().endswith("all"), (r.stdout + r.stderr)[-4000:])
        killed = 0
        for what, a, b in MUTATIONS:
            n = HARNESS.count(a)
            if n != 1:
                check(f"mutation applies: {what}", False, f"found {n} times")
                continue
            mr, merr, _ = build_and_run("mut", HARNESS.replace(a, b), asan=asan, args=("5",))
            caught = mr is not None and (mr.returncode != 0 or not mr.stdout.strip().endswith("all"))
            killed += caught
            if not caught:
                check(f"mutation caught: {what}", False, ((mr.stdout + mr.stderr)[-1500:] if mr else merr[-1500:]))
        check(f"mutations of the real code each fail the run ({killed}/{len(MUTATIONS)})", killed == len(MUTATIONS))

print("check-pso-async-01748:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
