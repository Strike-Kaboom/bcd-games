#!/usr/bin/env python3
"""madeira-bcd 0.1.745: a zero-length unmap never quarantines the [cef-game] hold, and the
ml1027 placement walk steps over the JIT pool's spans whole.

Elden Ring + Seamless Co-op (log 2026-12-02 18-42-10): tier0 asked for 12 MiB at
0x77f9200000, inside the hold. map_fixed_area's no-clobber map met the hold's own
PROT_NONE (EEXIST) before it mapped anything, and its cleanup called
unmap_area( base, 0 ). ios_cef_rehold then mmapped 0 bytes, which fails (EINVAL), and set
"[cef-game] could not restore the native hold at 0x77f9200000; further grants disabled":
every later game allocation failed. The same run walked the map 71 times at the old
200000-region cap: the JIT pool is one entry per 16 KiB page on both aliases (~150k
entries), so a truncated walk never set the "proven full" cache and held virtual_mutex
~220 ms each time.

Checks:
  1. source: unmap_area returns on a 0 size before the release note and the hold;
     map_fixed_area unmaps only what it mapped; ios_cef_rehold claims a 0 size without an
     mmap and logs size and errno when a real restore fails; ios_jit_pool_span_end covers
     the same four spans as ios_jit_pool_intersects; ios_ml1027_place steps over them with
     max(span end, region end); both walk caps are 400000; the workflow runs this check.
  2. a host build of unmap_area, map_fixed_area, ios_cef_rehold and ios_cef_hold_overlaps:
     the run-3 request (EEXIST on the hold's first page), a direct 0-length unmap and
     rehold, a partial failure that still unmaps what it mapped, a granted view's free,
     and a real restore failure.
  3. a host build of ios_ml1027_place over a fake task map with a shredded pool (C, A, a
     hole with a stack in it, B, and both RW aliases, ~140k entries): the walk finishes in
     under 1000 calls, finds the gaps right below and right above each span (one after
     a region straddling a span's end), never places inside the pool, and its proof is
     the largest gap outside it.
"""
from pathlib import Path
import os, re, shutil, subprocess, sys, tempfile

root = Path(__file__).resolve().parents[2]
src = (root / "build/ntdll-unix/virtual_ios.c").read_text(encoding="utf-8")
workflow = (root / ".github/workflows/build-m5-ipa.yml").read_text(encoding="utf-8")
ok = True


def check(what, cond, why=""):
    global ok
    print(("ok   " if cond else "FAIL ") + what + ("" if cond or not why else f" -- {why}"))
    ok &= bool(cond)


def definition(name):
    """The function's definition, never a forward declaration."""
    m = re.search(r"^static [^;\n]*\b" + name + r"\([^;{]*\)\n\{", src, re.M)
    return src[m.start():src.index("\n}\n", m.start()) + 3]


def in_order(text, *parts):
    """Every part is in `text`, each after the one before."""
    at = 0
    for p in parts:
        at = text.find(p, at)
        if at < 0:
            return False
        at += len(p)
    return True


# ---- 1. the source
unmap = definition("unmap_area")
zero = "    size = ROUND_SIZE( 0, size, host_page_mask );\n"
check("unmap_area returns on a 0 size right after rounding, before the release note, the tripwire and the hold",
      unmap.count(zero) == 1 and unmap.count("    if (!size) return;\n") == 1
      and in_order(unmap, zero, "    if (!size) return;\n", "ios_va_release_note();", "ios_jit_range_tripwire(",
                   "if (ios_cef_rehold( start, size )) return;"))
mfa = definition("map_fixed_area")
check("map_fixed_area's failure path unmaps only what it mapped",
      mfa.count("unmap_area(") == 1
      and in_order(mfa, "failed:", "    if (start > (char *)base) unmap_area( base, start - (char *)base );\n"))
rehold = definition("ios_cef_rehold")
check("ios_cef_rehold claims a 0 size inside the hold without an mmap (outside the hold it still returns 0)",
      in_order(rehold, "        return 0;\n", "    if (!size) return 1;\n", "anon_mmap_fixed("))
check("a failed restore takes errno before the store and logs size and errno",
      in_order(rehold, "== MAP_FAILED", "        int err = errno;\n", "__atomic_store_n( &ios_cef_hold_state, -1",
               "could not restore the native hold at %p+0x%zx (errno %d); further grants disabled\\n", "start, size, err );"))
span = definition("ios_jit_pool_span_end")
inter = definition("ios_jit_pool_intersects")
check("ios_jit_pool_span_end covers A+B RX, its RW alias and region C's RX and RW, off like ios_jit_pool_intersects without a pool",
      "if (!sz) return 0;" in span and "if (!sz) return 0;" in inter
      and "if (rx && a - rx < sz) return rx + sz;" in span and "if (rw && a - rw < sz) return rw + sz;" in span
      and "if (n && a - ios_jit_low_rx_global < n) return ios_jit_low_rx_global + n;" in span
      and "if (n && a - ios_jit_low_rw_global < n) return ios_jit_low_rw_global + n;" in span
      and in_order(src, "static uint64_t ios_jit_pool_span_end( uint64_t a )", "static void *ios_ml1027_place( size_t size, int prot )"))
place = definition("ios_ml1027_place")
check("ios_ml1027_place scores the gap below a region, then steps to max(span end, region end)",
      in_order(place, "if (prev_end && raddr > prev_end)", "span_end = ios_jit_pool_span_end( raddr );",
               "if (span_end < raddr + rsize) span_end = raddr + rsize;", "if (span_end > prev_end) prev_end = span_end;",
               "raddr = span_end;") and "raddr += rsize;" not in place)
check("both region walks stop at 400000 (ml1027 and [phys-map]); no 200000 cap is left",
      "if (++regions > 400000) { truncated = 1; break; }" in place
      and "if (++regions > 400000) { dprintf(2, \"[phys-map] TRUNCATED at %u regions\\n\", regions); break; }" in src
      and "regions > 200000" not in src)
check("the m5 workflow runs this check right after check-d3d12-newbuffer-fallback.py",
      "python3 tests/host/check-d3d12-newbuffer-fallback.py\n          python3 tests/host/check-cef-rehold-and-walk.py\n" in workflow)

cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")


def build_and_run(name, code):
    with tempfile.TemporaryDirectory() as tmp:
        c = Path(tmp) / (name + ".c")
        exe = Path(tmp) / (name + (".exe" if os.name == "nt" else ""))
        c.write_text(code, encoding="utf-8")
        b = subprocess.run([cc, "-std=gnu11", "-O1", "-Wall", "-Werror", "-Wno-unused-function", str(c), "-o", str(exe)],
                           capture_output=True, text=True)
        if b.returncode:
            return None, b.stdout + b.stderr
        r = subprocess.run([str(exe)], capture_output=True, text=True)
        return r, ""


# ---- 2. the hold: unmap_area, map_fixed_area, ios_cef_rehold
hold_defines = "\n".join(re.findall(r"^#define IOS_CEF_(?:HOLD_BASE|HOLD_END)\s+\S+", src, re.M))
hold = r'''
#define _CRT_SECURE_NO_WARNINGS   /* a Windows host's CRT: strerror */
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef unsigned NTSTATUS;
typedef uintptr_t UINT_PTR;
#define WINE_IOS
#define STATUS_SUCCESS 0
#define STATUS_NO_MEMORY 0xc0000017
#define STATUS_CONFLICTING_ADDRESSES 0xc0000018
#define STATUS_INVALID_PARAMETER 0xc000000d
#define PROT_NONE 0
#define MAP_NORESERVE 0x40
#ifndef MAP_FAILED
#define MAP_FAILED ((void *)-1)
#endif
#define ROUND_SIZE(a, s, m) (((s) + (m)) & ~(m))
#define dprintf(fd, ...) fprintf(stderr, __VA_ARGS__)
#define ERR(...) fprintf(stderr, __VA_ARGS__)
static const size_t host_page_mask = 0x3fff;
struct reserved_area { void *base; size_t size; int thin_only; struct reserved_area *next; };
static struct { struct reserved_area *first; } reserved_areas;
#define LIST_FOR_EACH_ENTRY(a, l, t, f) for ((a) = (l)->first; (a); (a) = (a)->next)
static int ios_cef_hold_state, ios_jumbo_walk_active, ios_thin_placing, fail_fixed;
static int n_fixed, n_tryfixed, n_munmap, n_notes, n_zero_fixed;
static void *last_fixed, *last_munmap; static size_t last_fixed_size, last_munmap_size;
static void *find_view_range(void *p, size_t s) { (void)p; (void)s; return NULL; }
static int ios_jumbo_walk_refused(char *a, char *b) { (void)a; (void)b; return 0; }
static void ios_af_set(int stage, int err, void *p, size_t s) { (void)stage; (void)err; (void)p; (void)s; }
static int ios_place_release_is_fresh(const void *p, size_t s) { (void)p; (void)s; return 0; }
static void ios_va_release_note(void) { n_notes++; }
static void ios_jit_range_tripwire(const char *t, const void *p, size_t s, int prot, void *ret) { (void)t; (void)p; (void)s; (void)prot; (void)ret; }
static void ios_pool_va_warn(const char *t, void *p, size_t s) { (void)t; (void)p; (void)s; }
static size_t unmap_area_above_user_limit(void *p, size_t s) { (void)p; return s; }
static int munmap(void *p, size_t s) { n_munmap++; last_munmap = p; last_munmap_size = s; return 0; }
''' + hold_defines + r'''
/* no-clobber: the hold is our own PROT_NONE mapping, so a map onto it is EEXIST */
static void *anon_mmap_tryfixed(void *p, size_t s, int prot, int flags)
{
    uintptr_t a = (uintptr_t)p; (void)prot; (void)flags; n_tryfixed++;
    if (a < IOS_CEF_HOLD_END && a + s > IOS_CEF_HOLD_BASE) { errno = EEXIST; return MAP_FAILED; }
    return p;
}
/* Darwin's mmap refuses a 0 length */
static void *anon_mmap_fixed(void *p, size_t s, int prot, int flags)
{
    (void)prot; (void)flags; n_fixed++; last_fixed = p; last_fixed_size = s;
    if (!s) { n_zero_fixed++; errno = EINVAL; return MAP_FAILED; }
    if (fail_fixed) { errno = ENOMEM; return MAP_FAILED; }
    return p;
}
''' + "".join(definition(n) for n in ("ios_cef_hold_overlaps", "ios_cef_rehold", "unmap_area", "map_fixed_area")) + r'''
static void reset(void) { n_fixed = n_tryfixed = n_munmap = n_notes = n_zero_fixed = 0; fail_fixed = 0; last_fixed = last_munmap = NULL; }
int main(void)
{
    int bad = 0;
    void *tier0 = (void *)(uintptr_t)0x77f9200000ull;
#define T(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); bad = 1; } } while (0)
    ios_cef_hold_state = 1;
    /* run 3: tier0's 12 MiB at a 2 MiB-aligned address inside the hold */
    reset();
    T(map_fixed_area(tier0, 0xc00000, 3) == STATUS_CONFLICTING_ADDRESSES);
    T(ios_cef_hold_state == 1 && n_tryfixed == 1 && n_fixed == 0 && n_zero_fixed == 0 && n_munmap == 0 && n_notes == 0);
    /* a 0-length unmap is a no-op, as in stock Wine; a 0-length rehold claims it without an mmap */
    reset();
    unmap_area(tier0, 0);
    T(ios_cef_hold_state == 1 && n_fixed == 0 && n_munmap == 0 && n_notes == 0);
    T(ios_cef_rehold(tier0, 0) == 1 && ios_cef_hold_state == 1 && n_fixed == 0);
    T(ios_cef_rehold((void *)(uintptr_t)0x100000000ull, 0) == 0);
    /* a reserved area after the first piece: what was mapped is still unmapped on failure */
    {
        struct reserved_area r = { (void *)(uintptr_t)0x7000400000ull, 0x100000, 0, NULL };
        reserved_areas.first = &r;
        reset(); fail_fixed = 1;
        T(map_fixed_area((void *)(uintptr_t)0x7000000000ull, 0x600000, 3) == STATUS_NO_MEMORY);
        T(n_munmap == 1 && last_munmap == (void *)(uintptr_t)0x7000000000ull && last_munmap_size == 0x400000 && n_notes == 1);
        T(ios_cef_hold_state == 1);
        reserved_areas.first = NULL;
    }
    /* a granted view's free inside the hold puts PROT_NONE back, page-rounded */
    reset();
    unmap_area(tier0, 0x1001);
    T(n_fixed == 1 && last_fixed == tier0 && last_fixed_size == 0x4000 && n_munmap == 0 && n_notes == 1 && ios_cef_hold_state == 1);
    /* a real restore failure still quarantines, and says how much and why */
    reset(); fail_fixed = 1;
    T(ios_cef_rehold(tier0, 0x4000) == 1 && ios_cef_hold_state == -1);
    printf(bad ? "bad\n" : "all\n");
    return bad;
}
'''

# ---- 3. the ml1027 walk over a shredded pool
epoch = src[src.index("static unsigned long ios_va_release_epoch;"):]
epoch = epoch[:epoch.index("\n}\n") + 3]
placeblk = src[src.index("#define IOS_PLACE_PROOF_NS"):]
placeblk = placeblk[:placeblk.index("\n}\n", placeblk.index("static void *ios_ml1027_place( size_t size, int prot )")) + 3]
walk = r'''
#define _CRT_SECURE_NO_WARNINGS   /* a Windows host's CRT: getenv */
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <time.h>
typedef uint64_t mach_vm_address_t, mach_vm_size_t;
typedef unsigned int natural_t, mach_msg_type_number_t;
typedef int kern_return_t;
typedef struct { int is_submap; } vm_region_submap_info_data_64_t;
typedef void *vm_region_recurse_info_t;
typedef struct { uint64_t max_address; } task_vm_info_data_t;
typedef void *task_info_t;
#define KERN_SUCCESS 0
#define VM_REGION_SUBMAP_INFO_COUNT_64 1
#define TASK_VM_INFO_COUNT 1
#define TASK_VM_INFO 22
#ifndef CLOCK_MONOTONIC   /* Darwin's <time.h> has its own */
#define CLOCK_MONOTONIC 1
#endif
#ifndef MAP_FAILED
#define MAP_FAILED ((void *)-1)
#endif
#define dprintf(fd, ...) fprintf(stderr, __VA_ARGS__)
#define CEIL 0x8000000000ull
#define MB (1ull << 20)
#define PG 0x4000ull
static int mach_task_self( void ) { return 1; }
static kern_return_t task_info( int t, int flavor, task_info_t info, mach_msg_type_number_t *cnt )
{ (void)t; (void)flavor; (void)cnt; ((task_vm_info_data_t *)info)->max_address = CEIL; return KERN_SUCCESS; }

/* the task map, sorted; a lookup returns the region holding the address (snapped to its
 * start) or the next one, like mach_vm_region_recurse */
static struct { uint64_t base, size; } *map;
static int nmap;
static unsigned long walk_calls;
static kern_return_t mach_vm_region_recurse( int task, mach_vm_address_t *addr, mach_vm_size_t *size,
                                             natural_t *depth, vm_region_recurse_info_t info,
                                             mach_msg_type_number_t *cnt )
{
    int lo = 0, hi = nmap;
    (void)task; (void)depth; (void)cnt;
    walk_calls++;
    while (lo < hi) { int mid = (lo + hi) / 2; if (map[mid].base + map[mid].size > *addr) hi = mid; else lo = mid + 1; }
    if (lo == nmap) return 1;
    *addr = map[lo].base; *size = map[lo].size;
    ((vm_region_submap_info_data_64_t *)info)->is_submap = 0;
    return KERN_SUCCESS;
}
static void map_add( uint64_t base, uint64_t size )
{
    int i = nmap;
    while (i && map[i - 1].base > base) i--;
    if ((i && map[i - 1].base + map[i - 1].size > base) || (i < nmap && base + size > map[i].base))
    { fprintf( stderr, "overlap at 0x%llx\n", (unsigned long long)base ); exit( 2 ); }
    memmove( map + i + 1, map + i, (nmap - i) * sizeof(*map) );
    map[i].base = base; map[i].size = size; nmap++;
}
static void map_pages( uint64_t base, uint64_t end ) { for (; base < end; base += PG) map_add( base, PG ); }
static void *anon_mmap_tryfixed( void *start, size_t size, int prot, int flags )
{
    uint64_t a = (uint64_t)(uintptr_t)start;
    int i;
    (void)prot; (void)flags;
    for (i = 0; i < nmap; i++)
        if (a < map[i].base + map[i].size && map[i].base < a + size) return MAP_FAILED;
    map_add( a, size );
    return start;
}
static void ios_va_owners_report( const char *why ) { (void)why; }
static uint64_t fake_ns = 1000000000ull;
static int fake_clock_gettime( int clk, struct timespec *ts )
{ (void)clk; ts->tv_sec = (time_t)(fake_ns / 1000000000ull); ts->tv_nsec = (long)(fake_ns % 1000000000ull); return 0; }
#define clock_gettime fake_clock_gettime
void *ios_jit_rx_base_global, *ios_jit_rw_base_global;
size_t ios_jit_pool_size_global;
uintptr_t ios_jit_low_rx_global, ios_jit_low_rw_global;
size_t ios_jit_low_size_global;
''' + "".join(definition(n) for n in ("ios_jit_low_overlaps", "ios_jit_pool_intersects", "ios_jit_pool_span_end")) + epoch + placeblk + r'''
int main( void )
{
    /* the run-3 layout: C 368 MB below A, A 624 MB, a 64 MB hole with the main thread's
     * 8 MB stack in it, B 240 MB; RW aliases at the same distance (C's at 0x7900000000) */
    const uint64_t dist = 0x77d7000000ull;
    const uint64_t c_rx = 0x129000000ull, c_sz = 368 * MB;
    const uint64_t rx = c_rx + c_sz + 32 * MB, a_sz = 624 * MB, hole = 64 * MB, b_sz = 240 * MB;
    const uint64_t sz = a_sz + hole + b_sz, rw = rx + dist, c_rw = c_rx + dist;
    const uint64_t g1 = c_rx - 4 * MB;           /* 4 MB right below C's RX */
    const uint64_t g5 = rx - 9 * MB;             /* 9 MB right below A's RX */
    const uint64_t g2 = rx + sz;                 /* 6 MB right above B's RX */
    const uint64_t g3 = c_rw + c_sz;             /* 5 MB right above C's RW */
    const uint64_t g4 = rw + sz + 1 * MB;        /* 7 MB after a region straddling B's RW end by 1 MB */
    unsigned long calls;
    void *got;
    int bad = 0;
#define T(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); bad = 1; } } while (0)
    map = malloc( 200000 * sizeof(*map) );
    ios_jit_low_rx_global = c_rx; ios_jit_low_rw_global = c_rw; ios_jit_low_size_global = c_sz;
    ios_jit_rx_base_global = (void *)(uintptr_t)rx; ios_jit_rw_base_global = (void *)(uintptr_t)rw;
    ios_jit_pool_size_global = sz;
    /* hostlow: full but for the planted gaps */
    map_add( 0x100000000ull, g1 - 0x100000000ull );
    map_pages( c_rx, c_rx + c_sz );
    map_add( c_rx + c_sz, g5 - (c_rx + c_sz) );
    map_pages( rx, rx + a_sz );
    map_add( rx + a_sz + 20 * MB, 8 * MB );      /* the stack, in the hole */
    map_pages( rx + a_sz + hole, rx + sz );
    map_add( g2 + 6 * MB, 0x180000000ull - (g2 + 6 * MB) );
    map_add( 0x180000000ull, c_rw - 1 * MB - 0x180000000ull );
    map_add( c_rw - 1 * MB, 1 * MB + PG );       /* straddles into C's RW from below */
    map_pages( c_rw + PG, c_rw + c_sz );
    map_add( g3 + 5 * MB, rw - (g3 + 5 * MB) );
    map_pages( rw, rw + a_sz );
    map_pages( rw + a_sz + hole, rw + sz - PG );
    map_add( rw + sz - PG, PG + 1 * MB );        /* straddles B's RW end */
    map_add( g4 + 7 * MB, CEIL - 2 * MB - (g4 + 7 * MB) );
    printf( "%d map entries\n", nmap );
    T( nmap > 140000 );

    calls = walk_calls; got = ios_ml1027_place( 3 * MB, 3 );
    T( got == (void *)(uintptr_t)g1 && walk_calls - calls < 1000 );
    printf( "one walk: %lu calls\n", walk_calls - calls );
    T( ios_place_proof_ns && ios_place_proof_gap == 9 * MB );   /* complete: the 64 MB hole is not a gap */
    T( ios_ml1027_place( 5 * MB, 3 ) == (void *)(uintptr_t)g3 );
    T( ios_ml1027_place( 6 * MB, 3 ) == (void *)(uintptr_t)g2 );
    T( ios_ml1027_place( 7 * MB, 3 ) == (void *)(uintptr_t)g4 );
    T( ios_ml1027_place( 9 * MB, 3 ) == (void *)(uintptr_t)g5 );
    /* nothing left outside the pool but 1 MB below C and the 2 MB tail: refused, never the hole */
    calls = walk_calls; got = ios_ml1027_place( 8 * MB, 3 );
    T( got == MAP_FAILED && walk_calls - calls < 1000 && ios_place_proof_gap == 2 * MB );
    fake_ns += 1000000;
    calls = walk_calls; got = ios_ml1027_place( 8 * MB, 3 );
    T( got == MAP_FAILED && walk_calls == calls );           /* proven full: no walk */
    printf( bad ? "bad\n" : "all\n" );
    return bad;
}
'''

if not cc:
    check("a host C compiler", False, "set CC")
else:
    r, err = build_and_run("rehold", hold)
    if r is None:
        check("the hold path builds on the host", False, err)
    else:
        check("host build: run 3's EEXIST on the hold leaves it usable; 0-length unmap/rehold are no-ops; a partial failure "
              "still unmaps what it mapped; a free restores PROT_NONE", r.returncode == 0 and r.stdout.strip().endswith("all"),
              r.stdout + r.stderr)
        check("host build: a real restore failure logs size and errno",
              "+0x4000 (errno 12); further grants disabled" in r.stderr, r.stderr)
    r, err = build_and_run("walk", walk)
    if r is None:
        check("the ml1027 walk builds on the host", False, err)
    else:
        check("host build: the walk steps over C, A+hole+B and both RW aliases in under 1000 calls, finds the gaps on "
              "either side of each span (and after a straddling region), never places in the pool",
              r.returncode == 0 and r.stdout.strip().endswith("all"), r.stdout + r.stderr)
        for line in r.stdout.splitlines()[:2]:
            print("     " + line)

print("check-cef-rehold-and-walk:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
