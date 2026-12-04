#!/usr/bin/env python3
"""madeira-m5 0.1.747: list_Reset never waits for the submission worker (list-handoff), and a Reset that still waits parks on a wake.

Build 746's log (Elden Ring + Seamless Co-op, 2026-12-03 23:33): "list Reset waits" 5.5 ms/frame in 9.2 waits in steady play and
60-110 ms/frame while presents starved for a drawable. With async-submit the game resets lists the worker has not replayed yet,
and the worker replays in order behind everything queued before them, so each Reset waited out the queue's backlog.

  B1b  list-handoff (bcd.cfg, default 1): ExecuteCommandLists queues a VIEW of each list (a pooled struct mad_list holding a copy
       of the replay fields and its own allocator reference) and LENDS it the recorded arrays through a refcounted struct
       mad_lstore; list_Reset ends the lend and records into a pooled set when a view still holds the old one. The x64 leaf's
       Reset sees the lend's inflight count and hands the list to list_Reset. Captures and sync diagnostics queue the list itself.
  B1a  a Reset that still waits (a job that replays the list itself) spins, then parks on a process-wide condition the worker
       wakes after every inflight release, instead of the Sleep(0) ladder Wine's iOS NtYieldExecution turns into usleep(100).
  +    per-thread Reset-wait attribution and the handoff counts in the [perf] ml1120 line; "0.1.747 list-handoff = N" at device
       creation.

Checks: source pins (layout contract with the x64 leaves, ordering in list_Reset / ExecuteCommandLists / the replay / list_Release,
the logs, the workflow, the build number), then a host C build of the REAL extracted code (the whole handoff block, list_Reset,
list_Close, list_Release, mad_list_wait_idle, mad_reset_park, mad_grow) driven by game threads and two submission workers:
  a. concurrent record -> Close -> ExecuteCommandLists (views) -> Reset -> re-record while the workers replay late; every replay
     verifies every command, used entry and constant word it reads (a torn or reused set is caught), ASan where the compiler has it;
  b. the same list twice in one call and in two calls before its Reset; final Release of a list while its views are queued;
     Close of a lent list; the x64 leaf's Reset (its exact guard) taken whenever it may be; captures mixed in (lists queued
     themselves: Reset waits for them before the arrays change, then hands the lend off);
  c. list-handoff = 0: every Reset waits and parks on the wake; with the backstop timeout removed a lost wake would hang (watchdog),
     the caller's last error survives;
  d. steady state allocates nothing (sets and views come from the pools), the pools stay inside their bounds, and after the last
     Release every allocation is accounted for (pooled sets and views) and every allocator is back to its own reference.
"""
from pathlib import Path
import os, re, shutil, subprocess, sys, tempfile

root = Path(__file__).resolve().parents[2]
pe = (root / "madeira-d3d12/src/pe/madeira_d3d12.c").read_text(encoding="utf-8")
leaf = (root / "madeira-d3d12/src/pe/madeira_x64_leaf.c").read_text(encoding="utf-8")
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


# ---- 1. source pins ------------------------------------------------------------------------------------------------------------
check("build number is 747 or later (0.1.748 builds on this)", build_number.isdigit() and int(build_number) >= 747, build_number)
check("the workflow runs this check", "python3 tests/host/check-list-handoff-01747.py" in workflow)

m = re.search(r"^struct mad_list \{.*?^\};\n", pe, re.M | re.S)
struct_list = m.group(0) if m else ""
check("struct mad_list: the 0.1.747 members come after every member the x64 leaves mirror (lat_data is the last old one)",
      in_order(struct_list, "unsigned lat_data[2][MAD_ROOT_PARAM_MAX];", "struct mad_lstore *lent;", "struct mad_lstore *spare;",
               "struct mad_list *vnext;", "int is_view;", "};")
      and struct_list.rstrip().endswith("int is_view;               /* a replay view: a copy of a list's replay fields, never seen by the application */\n};"))
check("a view copies the list up to the static-cbv recording state",
      "#define MAD_LIST_REPLAY_BYTES offsetof(struct mad_list, rec_rs)" in pe
      and pe.index("#define MAD_LIST_REPLAY_BYTES") > pe.index("struct mad_list {"))
scbv_users = set()
for m in re.finditer(r"(?<![\w.])(\w+)->(?:rec_rs|rec_tab|rec_heap|lat_va|lat_data)\b", pe):
    if m.group(1) != "e":
        scbv_users.add(list(re.finditer(r"^static [^;\n]*?\b(\w+)\([^;{]*\)\s*\{", pe[:m.start()], re.M))[-1].group(1))
check("nothing past MAD_LIST_REPLAY_BYTES is read by a replay: only recording touches a list's static-cbv state",
      scbv_users == {"list_Reset", "list_SetComputeRootSignature", "list_SetDescriptorHeaps", "list_SetGraphicsRootSignature",
                     "mad_record_croot", "mad_record_root", "mad_scbv_latch"}, sorted(scbv_users))
mad_x64l_reset = leaf[leaf.index("MAD_X64L_LEAF HRESULT STDMETHODCALLTYPE mad_x64l_list_Reset("):]
mad_x64l_reset = mad_x64l_reset[:mad_x64l_reset.index("\n}\n")]
check("the x64 leaf's Reset takes list_Reset whenever inflight is not 0 (a lent list always holds one count)",
      "mad_x64l_load_i32(&l->inflight) || l->alloc != a || l->nrings ||" in mad_x64l_reset
      and "MAD_X64L_TAIL return mad_ecfb_list_Reset(This, allocator, pso);" in mad_x64l_reset
      and "lent" not in leaf and "is_view" not in leaf)
check("the x64 leaves' list mirror still ends its asserts at the old members (no 0.1.747 member is mirrored)",
      "offsetof(struct mad_list, ncdata) == MAD_X64L_LIST_NCDATA_OFF" in pe and "offsetof(struct mad_list, lent)" not in pe)

reset = definition(pe, "list_Reset")
check("list_Reset: waits only for jobs that replay the list itself (down to the lend's count), THEN ends the lend, before the "
      "allocator or the arrays change",
      in_order(reset, 'MAD_FAIL("list_Reset null allocator"', "const LONG floor = l->lent ? 1 : 0;",
               "if (__atomic_load_n(&l->inflight, __ATOMIC_ACQUIRE) > floor) mad_list_wait_idle(l, floor);",
               "if (l->lent) mad_list_unlend(l);", "if (l->alloc != (struct mad_alloc *)allocator) {", "l->ncmds = 0;",
               "l->nused = 0;", "l->ncdata = 0;"))
ecl = definition(pe, "queue_ExecuteCommandLists")
check("ExecuteCommandLists: a validated list goes as a view when one can be had, else as itself (AddRef + inflight), as before",
      in_order(ecl, "if (q && q->sub_thread) {", "if (!l->closed) {", "if (l->alloc && l->recorded_generation != l->alloc->generation) {",
               "struct mad_list *v = mad_lview_take(l);", "if (v) { j->lists[n++] = v; continue; }",
               "list_AddRef((ID3D12GraphicsCommandList *)l);", "InterlockedIncrement(&l->inflight);", "j->lists[n++] = l;",
               "mad_sub_enqueue(q, j);")
      and "mad_lview_take" not in ecl[ecl.index("mad_sub_enqueue(q, j);"):])
take = definition(pe, "mad_lview_take")
check("mad_lview_take: only with list-handoff, no capture, sync diagnostics off, a closed list and the GPU timeline",
      "if (mad_list_handoff_on() <= 0 || g_capture_on || g_sd_state != 0 || !l->closed || !l->device || !l->device->gpu_event) return NULL;" in take)
check("mad_lview_take: the first view lends the arrays with the list's claim and ONE inflight count; every view takes a set "
      "reference and its own allocator reference; the view keeps its own ring arrays",
      in_order(take, "if (!st) {", "st->cmds = l->cmds; st->ccap = l->ccap; st->used = l->used; st->ucap = l->ucap; st->cdata = l->cdata; st->cdcap = l->cdcap;",
               "st->refs = 1;", "l->lent = st;", "InterlockedIncrement(&l->inflight);", "}", "InterlockedIncrement(&st->refs);",
               "rings = v->rings; ring_cpu = v->ring_cpu; ring_gpu = v->ring_gpu;", "memcpy(v, l, MAD_LIST_REPLAY_BYTES);",
               "v->rings = rings; v->ring_cpu = ring_cpu; v->ring_gpu = ring_gpu; v->nrings = 0; v->ring_used = 0;",
               "v->lent = st;", "v->is_view = 1;", "ID3D12CommandAllocator_AddRef((ID3D12CommandAllocator *)v->alloc);")
      and take.count("InterlockedIncrement(&l->inflight);") == 1)
unlend = definition(pe, "mad_list_unlend")
check("mad_list_unlend: reads the set's size before the drop, never touches the set after a drop that left it to the views, "
      "and gives back the lend's inflight count last",
      in_order(unlend, "const unsigned want = st->ccap;", "l->lent = NULL;", "if (mad_lstore_drop(st)) {", "} else {",
               "hdr = mad_lstore_take(want);", "InterlockedDecrement(&l->inflight);")
      and "st->" not in unlend[unlend.index("} else {"):])
put = definition(pe, "mad_lview_put")
check("mad_lview_put: chunks the park could not take retire as a Reset's do; the allocator reference and the set drop; the view "
      "goes back to the pool",
      in_order(put, "if (v->nrings) {", "mad_list_rings_rewind(v);", "mad_ring_pool_put(v->ring_q->device, v);",
               "ID3D12CommandAllocator_Release((ID3D12CommandAllocator *)v->alloc);", "if (st && mad_lstore_drop(st)) mad_lstore_recycle(st);",
               "mad_lview_pool_put(v);"))
rel = definition(pe, "list_Release")
check("list_Release: a view goes to mad_lview_put before any reference count is touched; a lent list's final Release leaves the "
      "arrays to its views (or frees them with the header when none holds them)",
      in_order(rel, "if (l->is_view) { mad_lview_put(l); return 0; }", "r = InterlockedDecrement(&l->refs);", "if (r == 0) {",
               "if (l->lent) {", "if (mad_lstore_drop(l->lent)) free(l->lent);", "else { l->cmds = NULL; l->used = NULL; l->cdata = NULL; }",
               "free(l->spare);", "free(l->cmds); free(l->used); free(l->cdata);"))
run = definition(pe, "mad_ecl_run_ex")
check("the replay parks a view's chunks with the open batch right after its replay (ring-share or not), before a 48-list commit",
      in_order(run, "if (l) mad_exec_list(q, l, q->open_cb);",
               "if (l && l->is_view && l->nrings && q->device->gpu_event) mad_ring_park(q, l);", "if (q->open_lists >= 48) {",
               "mad_queue_flush(q);   /* bound the batch */"))
worker = definition(pe, "mad_sub_worker")
check("the worker drops every queued entry (views included) with list_Release only after the whole replay",
      worker.count("list_Release((ID3D12GraphicsCommandList *)") == 2
      and in_order(worker, "mad_ecl_run_ex((ID3D12CommandQueue *)q, j->count, (ID3D12CommandList *const *)j->lists, 1);",
                   "list_Release((ID3D12GraphicsCommandList *)j->lists[i]);"))
rl = definition(pe, "mad_ecl_release_list")
check("mad_ecl_release_list: a view holds no count; every release of a list's count wakes a parked Reset",
      in_order(rl, "if (rel_inflight && l && !l->is_view) {", "InterlockedDecrement(&l->inflight);", "mad_reset_wake();"))
park = definition(pe, "mad_reset_park")
check("mad_reset_park: counts itself in (interlocked) before it reads the count under the lock, sleeps on the condition, keeps "
      "the caller's last error",
      in_order(park, "DWORD err = GetLastError();", "EnterCriticalSection(&g_reset_lock);", "InterlockedIncrement(&g_reset_waiters);",
               "while (__atomic_load_n(&l->inflight, __ATOMIC_ACQUIRE) > floor) SleepConditionVariableCS(&g_reset_cv, &g_reset_lock, 4);",
               "InterlockedDecrement(&g_reset_waiters);", "LeaveCriticalSection(&g_reset_lock);", "SetLastError(err);"))
wake = definition(pe, "mad_reset_wake")
check("mad_reset_wake: reads the waiter count (seq_cst) after the release, then wakes under the lock",
      in_order(wake, "__atomic_load_n(&g_reset_waiters, __ATOMIC_SEQ_CST)", "EnterCriticalSection(&g_reset_lock);",
               "WakeAllConditionVariable(&g_reset_cv);", "LeaveCriticalSection(&g_reset_lock);"))
wait = definition(pe, "mad_list_wait_idle")
check("mad_list_wait_idle: spins, then parks on the wake once it exists (the ladder only before), and adds the wait to its thread",
      in_order(wait, "while (__atomic_load_n(&l->inflight, __ATOMIC_ACQUIRE) > floor) {", "if (++spins < 256) YieldProcessor();",
               "else if (__atomic_load_n(&g_reset_ready, __ATOMIC_ACQUIRE) == 1) mad_reset_park(l, floor);",
               "else if (mad_tick() < yield_end) Sleep(0);", "slot = mad_pwt_slot_in(g_prw);", "InterlockedExchangeAdd64(&g_prw[slot].ticks"))
asyn = definition(pe, "mad_async_on")
check("the wake is set up with async-submit, flagged ready only after its lock and condition exist",
      in_order(asyn, "if (g_async_submit && !InterlockedExchange(&g_reset_ready, 2)) {", "InitializeCriticalSection(&g_reset_lock);",
               "InitializeConditionVariable(&g_reset_cv);", "InterlockedExchange(&g_reset_ready, 1);"))
check("the DLL imports no new synchronisation call (CRITICAL_SECTION condition, as the queues already use; no SRW condition)",
      "SleepConditionVariableSRW" not in pe and "WaitOnAddress" not in pe and "WakeByAddress" not in pe)
hon = definition(pe, "mad_list_handoff_on")
check("list-handoff defaults to 1 and logs '0.1.747 list-handoff = N'; device creation logs it",
      'g_list_handoff = mad_cfg_int_pe("list-handoff", 1) ? 1 : 0;' in hon and '"[madeira-d3d12] 0.1.747 list-handoff = %d (%s)\\n"' in hon
      and in_order(pe, "d->gpu_event = MTLDevice_newSharedEvent(d->mtl_device);", "mad_list_handoff_on();   /* madeira-m5 0.1.747"))
perf = definition(pe, "mad_perf_present")
check("[perf] ml1120 keeps its 0.1.746 fields and adds the handoffs, the parked waits and the Reset waits by thread",
      "then committing the list's still-open batch %.2f ms (%.1f)), queue-Wait jobs blocked %.2f ms; " in perf
      and "0.1.747 list-handoff: %.1f views queued, handoffs %.1f (%.1f into empty storage), %.1f views refused for want of memory, " in perf
      and "%.1f waits parked on the worker's wake; Reset waits by thread: %s\\n" in perf
      and "InterlockedExchange(&g_perf_handoffs, 0)" in perf and "g_prw[a].ticks = 0; g_prw[a].n = 0;" in perf)
check("the fence-wait attribution (ml1109) is unchanged, now through the shared slot finder",
      "static unsigned mad_pwt_slot(void) { return mad_pwt_slot_in(g_pwt); }" in pe and "f->waiters[f->nwaiters].pwt = mad_pwt_slot();" in pe)
check("pools are bounded and process-wide (no device pointer kept in them)",
      "#define MAD_LH_POOL_MAX 128" in pe and "#define MAD_LH_POOL_BYTES (64ull << 20)" in pe and "#define MAD_LH_VIEWS_MAX 512" in pe
      and "g_lh_nsets < MAD_LH_POOL_MAX && g_lh_set_bytes + b <= MAD_LH_POOL_BYTES" in definition(pe, "mad_lstore_recycle")
      and "g_lh_nviews < MAD_LH_VIEWS_MAX" in definition(pe, "mad_lview_pool_put"))

# ---- 2. host build of the real code -------------------------------------------------------------------------------------------
cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
WIN = os.name == "nt"
start = pe.index("/* madeira-m5 0.1.747 B1a: a list_Reset that still waits")
end = pe.index("static void mad_ecl_run_ex(ID3D12CommandQueue *This, UINT count, ID3D12CommandList *const *lists, int rel_inflight) {\n")
block = pe[start:end]
check("the extracted handoff block holds the whole mechanism",
      all(f in block for f in ("static void mad_reset_wake(void) {", "static void mad_ecl_release_list(", "struct mad_lstore {",
                               "static struct mad_lstore *mad_lstore_take(", "static void mad_list_unlend(", "static struct mad_list *mad_lview_take(",
                               "static void mad_lview_put(")))
grow = definition(pe, "mad_grow")
close = definition(pe, "list_Close")
pwt = pe[pe.index("#define MAD_PWT_N 16\n"):pe.index("static unsigned mad_pwt_slot_in(")]

HARNESS = r'''
#define _CRT_SECURE_NO_WARNINGS
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <process.h>
typedef HANDLE test_thread_t;
static unsigned __stdcall test_tramp(void *p);
#define TEST_TLS __declspec(thread)
#else
#include <pthread.h>
#include <sched.h>
#include <time.h>
#include <unistd.h>
#include <errno.h>
typedef int32_t LONG; typedef int64_t LONG64, LONGLONG; typedef uint32_t DWORD, ULONG; typedef unsigned UINT; typedef uint64_t UINT64;
typedef int32_t HRESULT; typedef uint32_t UINT32; typedef unsigned short WCHAR;
typedef struct { uint32_t a; uint16_t b, c; uint8_t d[8]; } IID;
#define S_OK ((HRESULT)0)
#define E_FAIL ((HRESULT)0x80004005)
#define E_INVALIDARG ((HRESULT)0x80070057)
#define TEST_TLS __thread
typedef struct { pthread_mutex_t m; } SRWLOCK;
#define SRWLOCK_INIT { PTHREAD_MUTEX_INITIALIZER }
static void AcquireSRWLockExclusive(SRWLOCK *l) { pthread_mutex_lock(&l->m); }
static void ReleaseSRWLockExclusive(SRWLOCK *l) { pthread_mutex_unlock(&l->m); }
typedef struct { pthread_mutex_t m; } CRITICAL_SECTION;
static void InitializeCriticalSection(CRITICAL_SECTION *c) {
    pthread_mutexattr_t a; pthread_mutexattr_init(&a); pthread_mutexattr_settype(&a, PTHREAD_MUTEX_RECURSIVE);
    pthread_mutex_init(&c->m, &a); pthread_mutexattr_destroy(&a); }
static void EnterCriticalSection(CRITICAL_SECTION *c) { pthread_mutex_lock(&c->m); }
static void LeaveCriticalSection(CRITICAL_SECTION *c) { pthread_mutex_unlock(&c->m); }
typedef struct { pthread_cond_t c; } CONDITION_VARIABLE;
static void InitializeConditionVariable(CONDITION_VARIABLE *v) { pthread_cond_init(&v->c, NULL); }
static void WakeAllConditionVariable(CONDITION_VARIABLE *v) { pthread_cond_broadcast(&v->c); }
static TEST_TLS DWORD t_last_error;
static DWORD GetLastError(void) { return t_last_error; }
static void SetLastError(DWORD e) { t_last_error = e; }
#define INFINITE 0xffffffffu
static int SleepConditionVariableCS(CONDITION_VARIABLE *v, CRITICAL_SECTION *c, DWORD ms) {
    if (ms == INFINITE) { pthread_cond_wait(&v->c, &c->m); return 1; }
    struct timespec ts; clock_gettime(CLOCK_REALTIME, &ts);
    ts.tv_nsec += (long)(ms % 1000) * 1000000L; ts.tv_sec += ms / 1000 + ts.tv_nsec / 1000000000L; ts.tv_nsec %= 1000000000L;
    if (pthread_cond_timedwait(&v->c, &c->m, &ts) == ETIMEDOUT) { SetLastError(1460); return 0; }
    return 1; }
static LONG InterlockedIncrement(volatile LONG *p) { return __atomic_add_fetch(p, 1, __ATOMIC_SEQ_CST); }
static LONG InterlockedDecrement(volatile LONG *p) { return __atomic_sub_fetch(p, 1, __ATOMIC_SEQ_CST); }
static LONG InterlockedExchange(volatile LONG *p, LONG v) { return __atomic_exchange_n(p, v, __ATOMIC_SEQ_CST); }
static LONG InterlockedExchangeAdd(volatile LONG *p, LONG v) { return __atomic_fetch_add(p, v, __ATOMIC_SEQ_CST); }
static LONG InterlockedCompareExchange(volatile LONG *p, LONG x, LONG c) { __atomic_compare_exchange_n(p, &c, x, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST); return c; }
static LONG64 InterlockedExchangeAdd64(volatile LONG64 *p, LONG64 v) { return __atomic_fetch_add(p, v, __ATOMIC_SEQ_CST); }
static void Sleep(DWORD ms) { if (ms) usleep(ms * 1000); else sched_yield(); }
#if defined(__aarch64__)
#define YieldProcessor() __asm__ __volatile__("yield")
#elif defined(__x86_64__) || defined(__i386__)
#define YieldProcessor() __builtin_ia32_pause()
#else
#define YieldProcessor() do { } while (0)
#endif
static DWORD GetCurrentThreadId(void) { return (DWORD)(uintptr_t)pthread_self(); }
typedef pthread_t test_thread_t;
#endif
#ifndef STDMETHODCALLTYPE
#define STDMETHODCALLTYPE
#endif
typedef uint64_t obj_handle_t;

/* ---- allocation accounting: every block the real code allocates or frees -------------------------------------------------- */
static volatile LONG64 t_live, t_calls;   /* blocks alive; allocator calls (calloc/malloc/realloc that allocate) */
static void *t_calloc(size_t n, size_t s) { void *p = calloc(n, s); if (p) { __atomic_add_fetch(&t_live, 1, __ATOMIC_SEQ_CST); __atomic_add_fetch(&t_calls, 1, __ATOMIC_SEQ_CST); } return p; }
static void *t_malloc(size_t s) { void *p = malloc(s); if (p) { __atomic_add_fetch(&t_live, 1, __ATOMIC_SEQ_CST); __atomic_add_fetch(&t_calls, 1, __ATOMIC_SEQ_CST); } return p; }
static void *t_realloc(void *o, size_t s) { void *p = realloc(o, s); __atomic_add_fetch(&t_calls, 1, __ATOMIC_SEQ_CST); if (p && !o) __atomic_add_fetch(&t_live, 1, __ATOMIC_SEQ_CST); return p; }
static void t_free(void *p) { if (p) { __atomic_sub_fetch(&t_live, 1, __ATOMIC_SEQ_CST); free(p); } }
#define calloc t_calloc
#define malloc t_malloc
#define realloc t_realloc
#define free t_free

/* ---- the types and helpers the extracted code names ----------------------------------------------------------------------- */
typedef struct ID3D12GraphicsCommandList7Vtbl ID3D12GraphicsCommandList7Vtbl;
typedef struct ID3D12GraphicsCommandList ID3D12GraphicsCommandList;
typedef struct ID3D12CommandList ID3D12CommandList;
typedef struct ID3D12CommandAllocator ID3D12CommandAllocator;
typedef struct ID3D12PipelineState ID3D12PipelineState;
typedef enum { D3D12_COMMAND_LIST_TYPE_DIRECT = 0, D3D12_COMMAND_LIST_TYPE_BUNDLE = 1 } D3D12_COMMAND_LIST_TYPE;
#define MAD_ROOT_PARAM_MAX 64
struct mad_cmd { int kind; UINT32 id, seq, idx; UINT64 pad[18]; };   /* 160 bytes, as the real one */
struct mad_resource; struct mad_rootsig; struct mad_heap; struct mad_queue;
struct mad_alloc { volatile LONG refs; volatile LONG recording; volatile LONG generation; volatile LONG dead; };
struct mad_device { obj_handle_t gpu_event; };
struct mad_queue { struct mad_device *device; };
''' + struct_list + r'''
#define MAD_LIST_REPLAY_BYTES offsetof(struct mad_list, rec_rs)
static int bad;
#define T(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); fflush(stdout); __atomic_store_n(&bad, 1, __ATOMIC_SEQ_CST); } } while (0)
static volatile LONG t_alloc_dead_use;
static ULONG ID3D12CommandAllocator_AddRef(ID3D12CommandAllocator *p) {
    struct mad_alloc *a = (struct mad_alloc *)p; if (__atomic_load_n(&a->dead, __ATOMIC_SEQ_CST)) InterlockedIncrement(&t_alloc_dead_use);
    return (ULONG)InterlockedIncrement(&a->refs); }
static ULONG ID3D12CommandAllocator_Release(ID3D12CommandAllocator *p) {
    struct mad_alloc *a = (struct mad_alloc *)p; LONG r = InterlockedDecrement(&a->refs);
    if (r < 0 || __atomic_load_n(&a->dead, __ATOMIC_SEQ_CST)) InterlockedIncrement(&t_alloc_dead_use);
    if (r == 0) __atomic_store_n(&a->dead, 1, __ATOMIC_SEQ_CST);   /* kept, marked: a later use is counted, not a crash */
    return (ULONG)r; }
static TEST_TLS int t_capture;   /* per game thread: this ExecuteCommandLists is captured (the list goes itself) */
#define g_capture_on t_capture
static int g_sd_state;
static volatile LONG t_cfg_handoff = 1;
static long long mad_cfg_int_pe(const char *k, long long d) { return strcmp(k, "list-handoff") ? d : t_cfg_handoff; }
static volatile LONG t_logs;
static void d3d12_log(const char *f, ...) { (void)f; InterlockedIncrement(&t_logs); }
static volatile LONG t_rewinds, t_pool_puts;
static void mad_list_rings_rewind(struct mad_list *l) { InterlockedIncrement(&t_rewinds); l->ring_used = 0; if (l->is_view) l->nrings = 0; }
static void mad_ring_pool_put(struct mad_device *d, struct mad_list *l) { (void)d; InterlockedIncrement(&t_pool_puts); l->nrings = 0; }
static int mad_scbv_on(void) { return 0; }
static void list_SetPipelineState(ID3D12GraphicsCommandList *l, ID3D12PipelineState *p) { (void)l; (void)p; }
static void mad_pd_purge(const void *o) { (void)o; }
static int g_cb_unretained; static volatile LONG g_ring_chunks;
static void mad_uret_push(struct mad_device *d, obj_handle_t o, int a, void *b, int c) { (void)d; (void)o; (void)a; (void)b; (void)c; }
static void NSObject_release(obj_handle_t o) { (void)o; }
static volatile LONG t_fail_logs;
#define MAD_FAIL(what, hr, a, b) do { (void)(a); (void)(b); InterlockedIncrement(&t_fail_logs); return (hr); } while (0)
static UINT64 mad_tick(void) {
#ifdef _WIN32
    LARGE_INTEGER t; QueryPerformanceCounter(&t); return (UINT64)t.QuadPart;
#else
    struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts); return (UINT64)ts.tv_sec * 1000000000ull + (UINT64)ts.tv_nsec;
#endif
}
static UINT64 mad_tick_freq(void) {
#ifdef _WIN32
    LARGE_INTEGER f; QueryPerformanceFrequency(&f); return (UINT64)f.QuadPart;
#else
    return 1000000000ull;
#endif
}
static LONGLONG g_perf_resetwait_ticks; static LONG g_perf_resetwaits, g_perf_reset_slept;
''' + pwt + r'''
static unsigned mad_pwt_slot_in(struct mad_pwt *t) {   /* the real one also reads the thread's name */
    LONG tid = (LONG)GetCurrentThreadId(); unsigned i;
    for (i = 0; i < MAD_PWT_N; i++) {
        if (t[i].tid == tid) return i;
        if (!t[i].tid && InterlockedCompareExchange(&t[i].tid, tid, 0) == 0) return i;
        if (t[i].tid == tid) return i;
    }
    return MAD_PWT_N;
}
/* the condition sleep with the 4 ms backstop REMOVED: a lost wake hangs, and the watchdog fails the run */
static volatile LONG t_cv_sleeps;
static int t_sleep_cv(CONDITION_VARIABLE *v, CRITICAL_SECTION *c, DWORD ms) { (void)ms; InterlockedIncrement(&t_cv_sleeps); SetLastError(1460); return SleepConditionVariableCS(v, c, INFINITE); }
#define SleepConditionVariableCS t_sleep_cv
''' + grow + "static void mad_list_wait_idle(struct mad_list *l, LONG floor);\nstatic void mad_list_unlend(struct mad_list *l);\n" \
    + "static void mad_lview_put(struct mad_list *v);\nstatic int mad_lstore_drop(struct mad_lstore *st);\n" \
    + definition(pe, "list_Release") + close + reset + block + park + wait + r'''
#undef SleepConditionVariableCS
#undef calloc
#undef malloc
#undef realloc
#undef free

/* ---- the x64 leaf's Reset, with its exact guard (madeira_x64_leaf.c mad_x64l_list_Reset) -------------------------------------- */
static volatile LONG t_leaf_fast, t_leaf_fallback;
static HRESULT leaf_Reset(struct mad_list *l, struct mad_alloc *a) {
    if (!l || !l->closed || !a || __atomic_load_n(&l->inflight, __ATOMIC_SEQ_CST) || l->alloc != a || l->nrings) {
        InterlockedIncrement(&t_leaf_fallback);
        return list_Reset((ID3D12GraphicsCommandList *)l, (ID3D12CommandAllocator *)a, NULL);
    }
    InterlockedIncrement(&t_leaf_fast);
    InterlockedIncrement(&a->recording);
    l->recorded_generation = a->generation;
    l->closed = 0; l->ncmds = 0; l->nused = 0; l->ncdata = 0; l->has_lazy_pso = 0; l->ring_used = 0;
    return S_OK;
}

/* ---- recording: every command, used entry and constant word names (list id, recording seq, index) ------------------------ */
#define RES(id, seq, i) ((struct mad_resource *)(uintptr_t)(((UINT64)(id) << 48) | ((UINT64)(seq) << 20) | (UINT64)(i) | 1))
static UINT32 CW(UINT32 id, UINT32 seq, UINT32 i) { return (id * 2654435761u) ^ (seq * 40503u) ^ (i * 97u) ^ 0x5a5a5a5au; }
static int record(struct mad_list *l, UINT32 id, UINT32 seq, unsigned n) {
    unsigned i;
    for (i = 0; i < n; i++) {
        if (!mad_grow((void **)&l->cmds, &l->ccap, l->ncmds + 1, sizeof *l->cmds)) return 0;
        struct mad_cmd *c = &l->cmds[l->ncmds++]; c->kind = 7; c->id = id; c->seq = seq; c->idx = i; c->pad[0] = n; c->pad[17] = ~(UINT64)seq;
        if (!(i & 3)) {
            if (!mad_grow((void **)&l->used, &l->ucap, l->nused + 1, sizeof *l->used)) return 0;
            unsigned u = l->nused;
            l->used[u] = RES(id, seq, u); l->nused = u + 1;
        }
        if (!mad_grow((void **)&l->cdata, &l->cdcap, l->ncdata + 2, sizeof *l->cdata)) return 0;
        l->cdata[l->ncdata] = CW(id, seq, l->ncdata); l->ncdata++;
        l->cdata[l->ncdata] = CW(id, seq, l->ncdata); l->ncdata++;
    }
    return 1;
}
/* a replay: reads everything the entry holds, as the worker's replay does */
static volatile LONG64 t_replayed, t_verified_cmds;
static void replay_verify(struct mad_list *l) {
    unsigned i, n = l->ncmds;
    __atomic_add_fetch(&t_replayed, 1, __ATOMIC_SEQ_CST);
    if (!l->closed) { T(!"a queued list is closed"); return; }
    if (!n) return;
    UINT32 id = l->cmds[0].id, seq = l->cmds[0].seq;
    T(l->cmds[0].pad[0] == n);
    for (i = 0; i < n; i++) {
        const struct mad_cmd *c = &l->cmds[i];
        if (c->kind != 7 || c->id != id || c->seq != seq || c->idx != i || c->pad[17] != ~(UINT64)seq) { T(!"a replayed command changed under the worker"); return; }
    }
    T(l->nused == (n + 3) / 4 && l->ncdata == 2 * n);
    for (i = 0; i < l->nused; i++) if (l->used[i] != RES(id, seq, i)) { T(!"a replayed used entry changed"); return; }
    for (i = 0; i < l->ncdata; i++) if (l->cdata[i] != CW(id, seq, i)) { T(!"a replayed constant word changed"); return; }
    if (l->is_view) T(l->alloc && !__atomic_load_n(&l->alloc->dead, __ATOMIC_SEQ_CST) && l->alloc->generation == l->recorded_generation);
    __atomic_add_fetch(&t_verified_cmds, n, __ATOMIC_SEQ_CST);
}

/* ---- two submission workers (two queues), merging adjacent jobs as mad_sub_worker does -------------------------------------- */
struct job { struct job *next; UINT n; volatile LONG64 *done; struct mad_list *lists[16]; };
static volatile LONG t_ring_sim = 1, t_fixed_delay;
struct wq { struct mad_queue mq; CRITICAL_SECTION lock; CONDITION_VARIABLE cv, idle; struct job *head, *tail; int busy, quit; volatile LONG delay; };
static struct wq Q[2];
static unsigned t_rng(unsigned *s) { *s = *s * 1103515245u + 12345u; return (*s >> 8) & 0xffffff; }
static void worker_run(struct wq *q) {
    unsigned seed = 77u + (unsigned)(q - Q);
    for (;;) {
        struct job *j, *jt; struct mad_list *m[64]; UINT nm = 0, i;
        EnterCriticalSection(&q->lock);
        while (!q->head && !q->quit) SleepConditionVariableCS(&q->cv, &q->lock, INFINITE);
        if (!q->head) { LeaveCriticalSection(&q->lock); return; }
        j = jt = q->head; q->head = j->next; j->next = NULL;
        for (i = 0; i < j->n; i++) m[nm++] = j->lists[i];
        while (q->head && nm + q->head->n <= 64) { struct job *nx = q->head; q->head = nx->next; nx->next = NULL; jt->next = nx; jt = nx; for (i = 0; i < nx->n; i++) m[nm++] = nx->lists[i]; }
        if (!q->head) q->tail = NULL;
        q->busy = 1;
        LeaveCriticalSection(&q->lock);
        {   /* the replay: late on purpose, so Resets come while views are still queued */
            LONG d = __atomic_load_n(&q->delay, __ATOMIC_SEQ_CST); unsigned k;
            if (d) for (k = t_fixed_delay ? (unsigned)d : (t_rng(&seed) % (unsigned)d); k; k--) YieldProcessor();
        }
        for (i = 0; i < nm; i++) {
            struct mad_list *l = m[i];
            replay_verify(l);
            if (l->is_view && t_ring_sim && (t_rng(&seed) & 7) == 0) {   /* the replay took argument chunks: the view grows its own ring arrays */
                unsigned k, nr = 1 + (t_rng(&seed) & 1);
                for (k = 0; k < nr; k++) {
                    l->rings = t_realloc(l->rings, (l->nrings + 1) * sizeof *l->rings); l->ring_cpu = t_realloc(l->ring_cpu, (l->nrings + 1) * sizeof *l->ring_cpu);
                    l->ring_gpu = t_realloc(l->ring_gpu, (l->nrings + 1) * sizeof *l->ring_gpu);
                    l->rings[l->nrings] = 1; l->ring_cpu[l->nrings] = NULL; l->ring_gpu[l->nrings] = 0; l->nrings++;
                }
                l->ring_q = &q->mq;
                if (t_rng(&seed) & 3) l->nrings = 0;   /* mad_ring_park after the replay; else mad_lview_put retires them */
            }
            mad_ecl_release_list((ID3D12CommandList *const *)m, i, 1);   /* per-list release, as mad_ecl_run_ex */
        }
        for (i = 0; i < nm; i++) list_Release((ID3D12GraphicsCommandList *)m[i]);   /* the worker, after the whole replay */
        while (j) { struct job *nx = j->next; if (j->done) __atomic_add_fetch(j->done, 1, __ATOMIC_SEQ_CST); free(j); j = nx; }
        EnterCriticalSection(&q->lock);
        q->busy = 0;
        if (!q->head) WakeAllConditionVariable(&q->idle);
        LeaveCriticalSection(&q->lock);
    }
}
static void wq_drain(struct wq *q) {
    EnterCriticalSection(&q->lock);
    while (q->head || q->busy) SleepConditionVariableCS(&q->idle, &q->lock, INFINITE);
    LeaveCriticalSection(&q->lock);
}
/* ExecuteCommandLists' enqueue loop (queue_ExecuteCommandLists with async-submit) */
static volatile LONG t_rejected;
static void ecl(struct wq *q, struct mad_list **lists, UINT n, volatile LONG64 *done) {
    struct job *j = calloc(1, sizeof *j); UINT i;
    j->done = done;
    for (i = 0; i < n; i++) {
        struct mad_list *l = lists[i];
        if (!l->closed) { InterlockedIncrement(&t_rejected); continue; }
        if (l->alloc && l->recorded_generation != l->alloc->generation) { InterlockedIncrement(&t_rejected); continue; }
        {
            struct mad_list *v = mad_lview_take(l);
            if (v) { j->lists[j->n++] = v; continue; }
        }
        InterlockedIncrement(&l->refs);   /* list_AddRef */
        InterlockedIncrement(&l->inflight);
        j->lists[j->n++] = l;
    }
    EnterCriticalSection(&q->lock);
    if (q->tail) q->tail->next = j; else q->head = j;
    q->tail = j;
    WakeAllConditionVariable(&q->cv);
    LeaveCriticalSection(&q->lock);
}
static struct mad_list *new_list(struct mad_device *d, struct mad_alloc *a) {
    struct mad_list *l = t_calloc(1, sizeof *l);
    l->refs = 1; l->type = D3D12_COMMAND_LIST_TYPE_DIRECT; l->device = d; l->closed = 1;
    if (a) { l->alloc = a; ID3D12CommandAllocator_AddRef((ID3D12CommandAllocator *)a); }
    return l;
}

/* ---- the game threads ----------------------------------------------------------------------------------------------------- */
#define NG 3
#define NL 4
#define NA 3
struct game { int id; int frames; int mode; struct mad_alloc A[NA]; struct mad_list *L[NL]; UINT32 seq[NL]; unsigned seed;
              volatile LONG64 done; LONG64 sub, at[4]; };   /* jobs done / queued, and what was queued by the end of each recent frame */
static struct mad_device DEV = { 1 };
static struct game G[NG];
static volatile LONG t_double_one_call, t_double_two_calls, t_release_while_queued, t_close_lent, t_err_kept;
static void game_frame(struct game *g, int f) {
    unsigned k;
    struct mad_alloc *a = g->mode == 0 ? &g->A[0] : &g->A[f % NA];   /* mode 0: one allocator, so the x64 leaf may reset in place */
    for (k = 0; k < NL; k++) {
        struct mad_list *l = g->L[k];
        unsigned n = g->mode == 2 ? 40 + k + (unsigned)g->id : 1 + t_rng(&g->seed) % (k == 3 ? 3000 : 400);   /* mode 2: one capacity class */
        HRESULT hr;
        SetLastError(4242);
        hr = (t_rng(&g->seed) & 1) ? leaf_Reset(l, a) : list_Reset((ID3D12GraphicsCommandList *)l, (ID3D12CommandAllocator *)a, NULL);
        T(hr == S_OK);
        if (GetLastError() == 4242) InterlockedIncrement(&t_err_kept); else T(!"list_Reset changed the caller's last error");
        T(!l->lent && l->alloc == a && l->closed == 0);
        T(record(l, (UINT32)(g->id * 16 + (int)k), ++g->seq[k], n));
        T(list_Close((ID3D12GraphicsCommandList *)l) == S_OK);
    }
    {
        struct wq *q = &Q[f & 1];
        unsigned r = g->mode == 2 ? 0 : t_rng(&g->seed);   /* mode 2 (steady): one plain call a frame */
        t_capture = g->mode == 1 && (r % 5) == 0;   /* now and then a captured ExecuteCommandLists: the lists go themselves */
        if ((r & 15) == 1) {   /* the same list twice in one call */
            struct mad_list *two[NL + 1]; memcpy(two, g->L, sizeof g->L); two[NL] = g->L[0];
            ecl(q, two, NL + 1, &g->done); g->sub++; InterlockedIncrement(&t_double_one_call);
        } else { ecl(q, g->L, NL, &g->done); g->sub++; }
        if ((r & 15) == 2) {   /* again, on the other queue, before any Reset; half the time captured the other way (a lend and a job of
                                * the list itself at once: Reset waits for the job, down to the lend's count, then hands the lend off) */
            if (r & 64) t_capture = !t_capture;
            ecl(&Q[(f + 1) & 1], g->L, 2, &g->done); g->sub++; InterlockedIncrement(&t_double_two_calls);
        }
        t_capture = 0;
        if ((r & 31) == 3 && g->L[1]->lent) {   /* Close of a lent list fails as any second Close, and changes nothing */
            unsigned nc = g->L[1]->ncmds; struct mad_cmd *c = g->L[1]->cmds;
            T(list_Close((ID3D12GraphicsCommandList *)g->L[1]) == E_FAIL && g->L[1]->cmds == c && g->L[1]->ncmds == nc);
            InterlockedIncrement(&t_close_lent);
        }
        if ((r & 31) == 4) {   /* the game drops a list while its replays are queued, and makes another */
            list_Release((ID3D12GraphicsCommandList *)g->L[2]);
            g->L[2] = new_list(&DEV, NULL);
            InterlockedIncrement(&t_release_while_queued);
        }
    }
    {   /* Present's run-ahead: no more than 2 frames queued behind the workers */
        LONG64 want = f >= 2 ? g->at[(f - 2) & 3] : 0;
        while (__atomic_load_n(&g->done, __ATOMIC_SEQ_CST) < want) Sleep(0);
        g->at[f & 3] = g->sub;
    }
}
static void *game_main(void *p) {
    struct game *g = p; int f;
    for (f = 0; f < g->frames; f++) game_frame(g, f);
    return NULL;
}
static void *worker_main(void *p) { worker_run(p); return NULL; }
#ifdef _WIN32
struct tramp { void *(*fn)(void *); void *arg; };
static unsigned __stdcall test_tramp(void *p) { struct tramp t = *(struct tramp *)p; free(p); t.fn(t.arg); return 0; }
static test_thread_t spawn(void *(*fn)(void *), void *arg) { struct tramp *t = malloc(sizeof *t); t->fn = fn; t->arg = arg; return (HANDLE)_beginthreadex(NULL, 0, test_tramp, t, 0, NULL); }
static void join(test_thread_t t) { WaitForSingleObject(t, INFINITE); CloseHandle(t); }
#else
static test_thread_t spawn(void *(*fn)(void *), void *arg) { pthread_t t; pthread_create(&t, NULL, fn, arg); return t; }
static void join(test_thread_t t) { pthread_join(t, NULL); }
#endif
static volatile LONG t_done; static int t_watchdog_s = 240;
static void *watchdog(void *p) {
    int s;
    for (s = 0; s < t_watchdog_s && !__atomic_load_n(&t_done, __ATOMIC_SEQ_CST); s++) Sleep(1000);
    if (!__atomic_load_n(&t_done, __ATOMIC_SEQ_CST)) { printf("FAIL: hung for %d s (a lost wake or a deadlock) in phase %s\n", t_watchdog_s, (const char *)p); fflush(stdout); _Exit(3); }
    return NULL;
}
static void run_phase(const char *name, int mode, int frames, LONG delay) {
    test_thread_t th[NG], w[2], wd; int i, k;
    __atomic_store_n(&t_done, 0, __ATOMIC_SEQ_CST);
    wd = spawn(watchdog, (void *)name);
    for (k = 0; k < 2; k++) { Q[k].quit = 0; Q[k].delay = delay; w[k] = spawn(worker_main, &Q[k]); }
    for (i = 0; i < NG; i++) { G[i].frames = frames; G[i].mode = mode; th[i] = spawn(game_main, &G[i]); }
    for (i = 0; i < NG; i++) join(th[i]);
    for (k = 0; k < 2; k++) wq_drain(&Q[k]);
    for (k = 0; k < 2; k++) { EnterCriticalSection(&Q[k].lock); Q[k].quit = 1; WakeAllConditionVariable(&Q[k].cv); LeaveCriticalSection(&Q[k].lock); join(w[k]); }
    __atomic_store_n(&t_done, 1, __ATOMIC_SEQ_CST);
    join(wd);
}
static long count_pool_blocks(void) {   /* what the pools hold, block by block */
    long n = 0; struct mad_lstore *s; struct mad_list *v; UINT64 bytes = 0; unsigned ns = 0, nv = 0;
    for (s = g_lh_sets; s; s = s->next) { n += 1 + !!s->cmds + !!s->used + !!s->cdata; bytes += mad_lstore_bytes(s); ns++; }
    for (v = g_lh_views; v; v = v->vnext) { n += 1 + !!v->rings + !!v->ring_cpu + !!v->ring_gpu; nv++; T(v->is_view && !v->alloc && !v->lent); }
    T(ns == g_lh_nsets && nv == g_lh_nviews && bytes == g_lh_set_bytes);
    T(g_lh_nsets <= MAD_LH_POOL_MAX && g_lh_set_bytes <= MAD_LH_POOL_BYTES && g_lh_nviews <= MAD_LH_VIEWS_MAX);
    return n;
}
int main(int argc, char **argv) {
    int i, k, a;
    if (argc > 1) t_watchdog_s = atoi(argv[1]);   /* (a shorter watchdog for experiments) */
    setvbuf(stdout, NULL, _IONBF, 0);
    /* async-submit's setup of the wake (mad_async_on) */
    InitializeCriticalSection(&g_reset_lock); InitializeConditionVariable(&g_reset_cv); InterlockedExchange(&g_reset_ready, 1);
    for (k = 0; k < 2; k++) { InitializeCriticalSection(&Q[k].lock); InitializeConditionVariable(&Q[k].cv); InitializeConditionVariable(&Q[k].idle); Q[k].mq.device = &DEV; }
    for (i = 0; i < NG; i++) {
        G[i].id = i + 1; G[i].seed = 1234u + 99u * (unsigned)i;
        for (a = 0; a < NA; a++) G[i].A[a].refs = 1;
        for (k = 0; k < NL; k++) G[i].L[k] = new_list(&DEV, NULL);
    }
    T(mad_list_handoff_on() == 1 && t_logs == 1);   /* default 1, logged once */

    /* a + b: handoff on, the workers late, captures mixed in */
    run_phase("handoff", 1, 1500, 4000);
    printf("handoff: %lld replays verified (%lld commands), %ld views, %ld handoffs (%ld into empty storage), Reset waits %ld "
           "(parked %ld), x64-leaf Resets fast %ld / list_Reset %ld; same list twice in a call %ld, in two calls %ld; "
           "released while queued %ld; Close of a lent list %ld; ring retire on put %ld\n",
           (long long)t_replayed, (long long)t_verified_cmds, (long)g_perf_lh_views, (long)g_perf_handoffs, (long)g_perf_handoff_empty,
           (long)g_perf_resetwaits, (long)g_perf_reset_parked, (long)t_leaf_fast, (long)t_leaf_fallback, (long)t_double_one_call,
           (long)t_double_two_calls, (long)t_release_while_queued, (long)t_close_lent, (long)t_rewinds);
    T(g_perf_lh_views > 10000 && g_perf_handoffs > 1000 && t_double_one_call > 0 && t_double_two_calls > 0 && t_release_while_queued > 0 && t_close_lent > 0);
    /* a list once queued as a view stays lent (one inflight count) until its Reset, so the x64 leaf never resets it in place: every
     * leaf Reset here goes to list_Reset, which hands the lend off */
    T(t_leaf_fast == 0 && t_leaf_fallback > 0 && t_rewinds > 0 && g_perf_resetwaits > 0 && g_perf_lh_fallbacks == 0 && t_rejected == 0);
    T(t_alloc_dead_use == 0);

    /* c: list-handoff = 0 -- every Reset waits for the list's replay, parked on the wake (no backstop: a lost wake hangs) */
    {
        LONG w0 = g_perf_resetwaits, p0 = g_perf_reset_parked, v0 = g_perf_lh_views, s0 = t_cv_sleeps;
        g_list_handoff = 0;
        run_phase("handoff=0", 0, 600, 20000);
        printf("handoff = 0: %ld Reset waits, %ld parked, %ld condition sleeps, last error kept %ld times\n",
               (long)(g_perf_resetwaits - w0), (long)(g_perf_reset_parked - p0), (long)(t_cv_sleeps - s0), (long)t_err_kept);
        T(g_perf_lh_views == v0 && g_perf_resetwaits - w0 > 100 && g_perf_reset_parked - p0 > 0 && t_cv_sleeps - s0 > 0);
        T(t_leaf_fast > 0);   /* nothing lent: the leaf resets a replayed list in place, as before */
        g_list_handoff = 1;
    }

    /* d: steady state -- fixed sizes, workers a frame behind: no allocation once the pools are warm */
    {
        LONG64 c0; LONG h0, w0;
        t_ring_sim = 0; t_fixed_delay = 1;
        run_phase("warm", 2, 400, 6000);
        c0 = __atomic_load_n(&t_calls, __ATOMIC_SEQ_CST); h0 = g_perf_handoffs; w0 = g_perf_resetwaits;
        run_phase("steady", 2, 400, 6000);
        printf("steady: %lld allocator calls and %ld Reset waits over %ld handoffs (the jobs' own blocks are the harness's)\n",
               (long long)(__atomic_load_n(&t_calls, __ATOMIC_SEQ_CST) - c0), (long)(g_perf_resetwaits - w0), (long)(g_perf_handoffs - h0));
        T(g_perf_handoffs - h0 > 500);
        T(g_perf_resetwaits - w0 == 0);   /* nothing captured: no Reset waited at all */
        T(__atomic_load_n(&t_calls, __ATOMIC_SEQ_CST) - c0 == 0);
    }

    /* every Release: what is left is exactly what the pools hold; every allocator is back to its own reference */
    for (i = 0; i < NG; i++) for (k = 0; k < NL; k++) list_Release((ID3D12GraphicsCommandList *)G[i].L[k]);
    {
        long pooled = count_pool_blocks();
        printf("after the last Release: %lld blocks live, the pools hold %ld (%u sets, %u views, %llu bytes)\n",
               (long long)t_live, pooled, g_lh_nsets, g_lh_nviews, (unsigned long long)g_lh_set_bytes);
        T(t_live == pooled);
    }
    for (i = 0; i < NG; i++) for (a = 0; a < NA; a++) T(G[i].A[a].refs == 1 && !G[i].A[a].dead && G[i].A[a].recording == 0);
    T(t_alloc_dead_use == 0);
    printf(bad ? "bad\n" : "all\n");
    return bad;
}
'''


def build_and_run(name, code):
    with tempfile.TemporaryDirectory() as tmp:
        c = Path(tmp) / (name + ".c")
        exe = Path(tmp) / (name + (".exe" if WIN else ""))
        c.write_text(code, encoding="utf-8")
        base = [cc, "-std=gnu11", "-O1", "-g", "-Wall", "-Werror", "-Wno-unused-function", "-Wno-unused-variable"]
        if not WIN:
            base += ["-pthread"]
        tried = []
        for extra in (["-fsanitize=address", "-fno-omit-frame-pointer"], []):
            b = subprocess.run(base + extra + [str(c), "-o", str(exe)], capture_output=True, text=True)
            tried.append(b.stdout + b.stderr)
            if b.returncode == 0:
                break
        else:
            return None, "\n".join(tried), False
        r = subprocess.run([str(exe)], capture_output=True, text=True, timeout=900)
        return r, "", bool(extra)


if not cc:
    check("a host C compiler", False, "set CC")
else:
    r, err, asan = build_and_run("handoff", HARNESS)
    if r is None:
        check("host build: the real handoff code under game threads and two workers (build)", False, err[-4000:])
    else:
        for line in r.stdout.splitlines():
            if not line.startswith("FAIL") and line not in ("all", "bad"):
                print("     " + line)
        check("host build" + (" (ASan)" if asan else "") + ": record -> Close -> ExecuteCommandLists -> Reset -> re-record while "
              "two workers replay late: every replay reads exactly what was recorded; the same list twice (one call, two calls), "
              "Release while queued, Close of a lent list, the x64 leaf's Reset and captured lists all hold; list-handoff = 0 "
              "parks every wait on the wake with no lost wake and keeps the last error; steady state allocates nothing; the "
              "pools stay bounded and account for every block",
              r.returncode == 0 and r.stdout.strip().endswith("all"), (r.stdout + r.stderr)[-4000:])

print("check-list-handoff-01747:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
