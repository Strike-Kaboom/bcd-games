#!/usr/bin/env python3
"""madeira-bcd 0.1.744: a D3D12 buffer Metal refuses retries once on our own storage.

Elden Ring (log 2026-12-02 01-00-25) rendered 64 frames, then 16 buffer creations
failed with "[madeira-d3d12] newBuffer failed while the device is still responding"
(E_OUTOFMEMORY from mad_create_resource_at). The kernel map was full ("NO GAP FITS
... largest gap 8 MB"), so Metal found no room for storage it places itself, while
the game's [cef-game] hold had used 1.3 of its 8 GB and every VirtualAlloc'd
ml1154 buffer between those failures was accepted. The game then read NULL+0x20.

Checks:
  1. source: the retry sits after the Metal-owned newBuffer and before
     mad_creation_failure(d, "newBuffer"); it skips a lost device; the storage is
     Shared to Metal (with the untracked flag); a DEFAULT buffer still has no CPU
     pointer for the application; res_Release still hands own_mem to the after-GPU
     list (VirtualFree), and its counter amounts are the ones the retry adds;
     the diagnostic line is capped.
  2. a host build of the retry block itself, with Metal and VirtualAlloc stubbed:
     accepted (DEFAULT and UPLOAD), refused by Metal (storage freed, info restored),
     no VirtualAlloc room, a lost device, Metal-owned success (not entered), and
     the counters back to zero after res_Release's amounts.
"""
from pathlib import Path
import os, shutil, subprocess, sys, tempfile

root = Path(__file__).resolve().parents[2]
src = (root / "madeira-d3d12/src/pe/madeira_d3d12.c").read_text()
ok = True


def check(what, cond, why=""):
    global ok
    print(("ok   " if cond else "FAIL ") + what + ("" if cond or not why else f" -- {why}"))
    ok &= bool(cond)


def block(start, end="\n}\n"):
    i = src.index(start)
    return src[i:src.index(end, i) + len(end)]


# ---- 1. the source
create = block("static HRESULT mad_create_resource_at(struct mad_device *d, D3D12_HEAP_TYPE heap_type,\n"
               "                                      const D3D12_RESOURCE_DESC *desc, REFIID riid, void **out,\n"
               "                                      struct mad_memheap *ph, UINT64 poff) {")
owned = "if (!r->buffer) r->buffer = MTLDevice_newBuffer(d->mtl_device, &info);\n"
fail = '        if (!r->buffer) { free(r); return mad_creation_failure(d, "newBuffer"); }'
head = "        if (!r->buffer && !d->device_lost) {"
check("the Metal-owned newBuffer and the failure return are each there once",
      create.count(owned) == 1 and create.count(fail) == 1)
a = create.index(owned) + len(owned)
b = create.index(fail)
fb = create[a:b]
check("the retry sits between the Metal-owned newBuffer and mad_creation_failure, after upload-swap and default-buffer-swap",
      head in fb and create.index("ml1154 CPU-visible buffer %llu MB") < create.index("default-buffer-swap: DEFAULT buffer %llu MB") < a)
check("one VirtualAlloc of the 64 KB-rounded length; Shared with the untracked flag; one Metal retry",
      "SIZE_T len = (SIZE_T)((info.length + 0xffff) & ~(UINT64)0xffff);" in fb
      and "void *mem = VirtualAlloc(NULL, len, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);" in fb
      and "info.options = (enum WMTResourceOptions)(WMTResourceStorageModeShared | unt_flag);" in fb
      and fb.count("MTLDevice_newBuffer(d->mtl_device, &info);") == 1 and fb.count("VirtualAlloc(") == 1)
check("the storage is kept only when Metal accepted it; a refusal frees it and restores the request",
      fb.index("if (r->buffer) {") < fb.index("r->own_mem = mem;") < fb.index("} else {") < fb.index("VirtualFree(mem, 0, MEM_RELEASE);")
      and "info.length = want; info.memory.ptr = NULL; info.gpu_address = 0; info.options = opts;" in fb)
check("the diagnostic line is capped and names the heap type and flags",
      "if (InterlockedIncrement(&said) <= 24)" in fb and "0.1.744 newBuffer fallback: Metal refused a %llu KB %s buffer (heap type %u, flags %#x)" in fb)
tail = create[b:]
check("a DEFAULT buffer on our storage still has no CPU pointer for the application",
      tail.index("r->cpu = info.memory.ptr;") < tail.index("if (r->own_mem && heap_type == D3D12_HEAP_TYPE_DEFAULT) r->cpu = NULL;") < tail.index("mad_track(d, r);"))
check("typed views over an own_mem buffer are Shared, like the buffer",
      "ti.options = (r->cpu || r->own_mem) ? WMTResourceStorageModeShared : WMTResourceStorageModePrivate;" in src)

rel = block("static ULONG STDMETHODCALLTYPE res_Release(ID3D12Resource *This) {")
amt = "(r->size + 0xffff) & ~(UINT64)0xffff"
check("res_Release: both paths take back own_mem after the GPU (uret list or mhret list)",
      "mad_uret_push(r->owner, 0, 0, r->own_mem, 0);" in rel and "md->mhret[md->nmhret].mem = r->own_mem;" in rel)
check("res_Release: own_mem uncounts g_upload_swap always and g_defswap for DEFAULT, by the amount the retry adds",
      rel.count(f"InterlockedExchangeAdd64(&g_upload_swap_bytes, -(LONG64)({amt})); InterlockedDecrement(&g_upload_swap_n);") == 2
      and rel.count(f"InterlockedExchangeAdd64(&g_defswap_bytes, -(LONG64)({amt})); InterlockedDecrement(&g_defswap_n);") == 2
      and f"const UINT64 back = {amt};" in fb
      and "InterlockedExchangeAdd64(&g_upload_swap_bytes, (LONG64)back); InterlockedIncrement(&g_upload_swap_n);" in fb
      and "if (heap_type == D3D12_HEAP_TYPE_DEFAULT) { InterlockedExchangeAdd64(&g_defswap_bytes, (LONG64)back); InterlockedIncrement(&g_defswap_n); }" in fb)
check("the after-GPU reclaim VirtualFrees the storage",
      "if (mem[i]) VirtualFree(mem[i], 0, MEM_RELEASE);" in src)

# ---- 2. the retry block, built on the host
harness = r'''
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
typedef unsigned long long UINT64; typedef long long LONG64; typedef long LONG; typedef unsigned long long SIZE_T;
typedef unsigned int UINT;
enum WMTResourceOptions { WMTResourceStorageModeShared = 0, WMTResourceStorageModePrivate = 32, WMTResourceHazardTrackingModeUntracked = 256 };
typedef enum { D3D12_HEAP_TYPE_DEFAULT = 1, D3D12_HEAP_TYPE_UPLOAD = 2, D3D12_HEAP_TYPE_READBACK = 3 } D3D12_HEAP_TYPE;
#define MEM_COMMIT 0x1000
#define MEM_RESERVE 0x2000
#define MEM_RELEASE 0x8000
#define PAGE_READWRITE 4
typedef UINT64 obj_handle_t;
struct WMTBufferInfo { UINT64 length; enum WMTResourceOptions options; struct { void *ptr; } memory; UINT64 gpu_address; };
struct mad_device { LONG device_lost; int mtl_device; };
struct mad_resource { obj_handle_t buffer; void *own_mem; UINT64 size; };
typedef struct { UINT Flags; } D3D12_RESOURCE_DESC;
struct mad_memheap { int x; };

static LONG InterlockedIncrement(volatile LONG *p) { return ++*p; }
static LONG64 InterlockedExchangeAdd64(volatile LONG64 *p, LONG64 v) { LONG64 o = *p; *p += v; return o; }
static volatile LONG64 g_upload_swap_bytes; static volatile LONG g_upload_swap_n;
static volatile LONG64 g_defswap_bytes; static volatile LONG g_defswap_n;

static int va_room = 1, metal_accepts = 1, n_alloc, n_free, n_metal; static void *freed; static SIZE_T alloc_len;
static struct WMTBufferInfo seen;
static void *VirtualAlloc(void *a, SIZE_T len, unsigned type, unsigned prot) {
    (void)a; (void)type; (void)prot; n_alloc++; alloc_len = len;
    return va_room ? (void *)(SIZE_T)0x77b0000000ull : NULL;
}
static int VirtualFree(void *p, SIZE_T len, unsigned type) { (void)len; (void)type; n_free++; freed = p; return 1; }
static obj_handle_t MTLDevice_newBuffer(int dev, struct WMTBufferInfo *bi) {
    (void)dev; n_metal++; seen = *bi;
    if (!metal_accepts) return 0;
    bi->gpu_address = 0x1000000000ull;
    return 0xb0b;
}
static char last_log[512];
static void d3d12_log(const char *fmt, ...) { va_list ap; va_start(ap, fmt); vsnprintf(last_log, sizeof last_log, fmt, ap); va_end(ap); }

/* one creation: Metal-owned storage was already refused unless owned_ok */
static int run(D3D12_HEAP_TYPE heap_type, UINT64 width, int lost, int owned_ok, struct mad_resource *r, struct WMTBufferInfo *out) {
    struct mad_device dd = { lost, 1 }, *d = &dd;
    D3D12_RESOURCE_DESC dsc = { 0x4 }, *desc = &dsc;
    struct mad_memheap *ph = NULL;
    const enum WMTResourceOptions unt_flag = WMTResourceHazardTrackingModeUntracked;
    struct WMTBufferInfo info;
    memset(&info, 0, sizeof info);
    memset(r, 0, sizeof *r);
    r->size = width;
    info.length = width ? width : 1;
    info.options = (enum WMTResourceOptions)((heap_type == D3D12_HEAP_TYPE_DEFAULT ? WMTResourceStorageModePrivate : WMTResourceStorageModeShared) | unt_flag);
    if (owned_ok) r->buffer = 0xa11;
    n_alloc = n_free = n_metal = 0; freed = NULL; last_log[0] = 0;
@@BLOCK@@
    *out = info;
    return 0;
}
/* res_Release's own_mem amounts */
static void release(D3D12_HEAP_TYPE heap, struct mad_resource *r) {
    if (!r->own_mem) return;
    InterlockedExchangeAdd64(&g_upload_swap_bytes, -(LONG64)((r->size + 0xffff) & ~(UINT64)0xffff)); g_upload_swap_n--;
    if (heap == D3D12_HEAP_TYPE_DEFAULT) { InterlockedExchangeAdd64(&g_defswap_bytes, -(LONG64)((r->size + 0xffff) & ~(UINT64)0xffff)); g_defswap_n--; }
}
int main(void) {
    struct mad_resource r; struct WMTBufferInfo i; int bad = 0;
#define T(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); bad = 1; } } while (0)
    /* DEFAULT 4 MB + 100 bytes: accepted on our storage, Shared + untracked, 64 KB-rounded */
    run(D3D12_HEAP_TYPE_DEFAULT, (4u << 20) + 100, 0, 0, &r, &i);
    T(r.buffer == 0xb0b && r.own_mem == (void *)(SIZE_T)0x77b0000000ull && n_alloc == 1 && n_metal == 1 && n_free == 0);
    T(alloc_len == (4u << 20) + 0x10000 && seen.length == alloc_len && seen.memory.ptr == r.own_mem);
    T(seen.options == (WMTResourceStorageModeShared | WMTResourceHazardTrackingModeUntracked));
    T(g_upload_swap_n == 1 && g_upload_swap_bytes == (4 << 20) + 0x10000 && g_defswap_n == 1 && g_defswap_bytes == (4 << 20) + 0x10000);
    T(strstr(last_log, "0.1.744 newBuffer fallback") && strstr(last_log, "committed buffer (heap type 1, flags 0x4)") && strstr(last_log, "Metal accepted it"));
    release(D3D12_HEAP_TYPE_DEFAULT, &r);
    T(g_upload_swap_n == 0 && g_upload_swap_bytes == 0 && g_defswap_n == 0 && g_defswap_bytes == 0);
    /* UPLOAD 100 KB: only the ml1154 counter */
    run(D3D12_HEAP_TYPE_UPLOAD, 100 * 1024, 0, 0, &r, &i);
    T(r.buffer == 0xb0b && r.own_mem && alloc_len == 0x20000 && g_upload_swap_bytes == 0x20000 && g_defswap_n == 0 && g_defswap_bytes == 0);
    release(D3D12_HEAP_TYPE_UPLOAD, &r);
    T(g_upload_swap_n == 0 && g_upload_swap_bytes == 0);
    /* Width 0: one 64 KB page to Metal, nothing counted, nothing uncounted */
    run(D3D12_HEAP_TYPE_DEFAULT, 0, 0, 0, &r, &i);
    T(r.buffer == 0xb0b && alloc_len == 0x10000 && g_upload_swap_bytes == 0 && g_upload_swap_n == 1);
    release(D3D12_HEAP_TYPE_DEFAULT, &r);
    T(g_upload_swap_n == 0 && g_upload_swap_bytes == 0 && g_defswap_n == 0 && g_defswap_bytes == 0);
    /* Metal refuses the no-copy buffer too: storage freed, request restored, nothing counted */
    metal_accepts = 0;
    run(D3D12_HEAP_TYPE_DEFAULT, 3u << 20, 0, 0, &r, &i);
    T(!r.buffer && !r.own_mem && n_free == 1 && freed == (void *)(SIZE_T)0x77b0000000ull);
    T(i.length == (3u << 20) && !i.memory.ptr && !i.gpu_address && i.options == (WMTResourceStorageModePrivate | WMTResourceHazardTrackingModeUntracked));
    T(g_upload_swap_n == 0 && g_defswap_n == 0 && strstr(last_log, "Metal REFUSED it too"));
    metal_accepts = 1;
    /* no VirtualAlloc room: Metal is not asked again */
    va_room = 0;
    run(D3D12_HEAP_TYPE_READBACK, 1u << 20, 0, 0, &r, &i);
    T(!r.buffer && n_alloc == 1 && n_metal == 0 && n_free == 0 && strstr(last_log, "VirtualAlloc found no room"));
    va_room = 1;
    /* a lost device: nothing is tried */
    run(D3D12_HEAP_TYPE_DEFAULT, 1u << 20, 1, 0, &r, &i);
    T(!r.buffer && n_alloc == 0 && n_metal == 0 && !last_log[0]);
    /* Metal-owned storage worked: the retry is not entered */
    run(D3D12_HEAP_TYPE_DEFAULT, 1u << 20, 0, 1, &r, &i);
    T(r.buffer == 0xa11 && !r.own_mem && n_alloc == 0 && n_metal == 0 && !last_log[0]);
    printf(bad ? "bad\n" : "all\n");
    return bad;
}
'''
cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
if head not in fb:
    check("the retry block is there to build", False)
elif not cc:
    check("a host C compiler", False, "set CC")
else:
    body = fb[fb.index(head):]
    body = body[:body.rindex("}") + 1]
    with tempfile.TemporaryDirectory() as tmp:
        c = Path(tmp) / "nbf.c"
        exe = Path(tmp) / ("nbf.exe" if os.name == "nt" else "nbf")
        c.write_text(harness.replace("@@BLOCK@@", body), encoding="utf-8")
        bres = subprocess.run([cc, "-std=gnu11", "-O1", "-Wall", "-Werror", "-Wno-unused-function", str(c), "-o", str(exe)],
                              capture_output=True, text=True)
        if bres.returncode:
            check("the retry block builds on the host", False, bres.stdout + bres.stderr)
        else:
            run = subprocess.run([str(exe)], capture_output=True, text=True)
            check("host build: accepted (DEFAULT, UPLOAD, Width 0), refused by Metal, no room, lost device, Metal-owned success; counters balance",
                  run.returncode == 0 and run.stdout.strip().endswith("all"), run.stdout + run.stderr)

print("check-d3d12-newbuffer-fallback:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
