"""Exercise the production Steam B1 and cppgc code against a small Wine/Mach view model."""
import os
from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]
source = (root / "build/ntdll-unix/virtual_ios.c").read_text(encoding="utf-8")


def function(name):
    start = re.search(r"^static .+? " + name + r"\(", source, re.M).start()
    return source[start:source.index("\n}", start) + 2] + "\n"


defines = "\n".join(re.findall(r"^#define (?:IOS_CEF_(?:CAGE_BASE|HOLD_BASE|HOLD_END)|"
                               r"IOS_VIEW_(?:STEAM_B1|CPPGC)|IOS_SC2_J2_BASE)\s+\S+", source, re.M))
harness = r'''
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef uint16_t WCHAR;
typedef unsigned char BYTE;
typedef unsigned NTSTATUS;
typedef struct { struct { WCHAR *Buffer; unsigned Length; } ImagePathName; } RTL_USER_PROCESS_PARAMETERS;
typedef struct { RTL_USER_PROCESS_PARAMETERS *ProcessParameters; } PEB;
typedef int test_sigset;
#define sigset_t test_sigset
#define dprintf(fd, ...) fprintf(stderr, __VA_ARGS__)
#define STATUS_NO_MEMORY 1
#define VPROT_COMMITTED 0x10
#define VPROT_SYSTEM 0x100
#define VPROT_PLACEHOLDER 0x200
#define VPROT_FREE_PLACEHOLDER 0x400
#define PROT_EXEC 4
#define PROT_NONE 0
#define MAP_NORESERVE 1
#define MAP_FAILED ((void *)-1)
#define ROUND_SIZE(a, s, m) (((s) + (m)) & ~(m))
static const size_t host_page_mask = 0x3fff;
static int ios_cef_hold_state, bad_backing, swapped, soft_slot, fail_view, fail_map, maps, reholds;
static BYTE committed;
static struct { uintptr_t base, size; } ios_soft[2];
static unsigned ios_soft_n;
static struct reserved_area { void *base; size_t size; } *reserved_areas;
#define LIST_FOR_EACH_ENTRY(a, l, t, f) for ((a) = *(l); (a); (a) = NULL)
static PEB game, browser, *current;
static void *ios_jit_current_peb(void) { return current; }
struct file_view { void *base; size_t size; int ios_flags; void *ios_owner; unsigned protect; };
static struct file_view views[16];
static struct file_view *find_view_range(void *p, size_t n)
{
    uintptr_t a = (uintptr_t)p;
    for (int i = 0; i < 16; ++i)
        if (views[i].size && (uintptr_t)views[i].base < a+n && (uintptr_t)views[i].base+views[i].size > a)
            return &views[i];
    return NULL;
}
static struct file_view *find_view(void *p, size_t n)
{
    struct file_view *v = find_view_range(p, n ? n : 1);
    return v && (uintptr_t)p >= (uintptr_t)v->base &&
           (uintptr_t)p+n <= (uintptr_t)v->base+v->size ? v : NULL;
}
static int ios_sc2_none_only(uintptr_t a, uintptr_t b) { return bad_backing ? -1 : 1; }
static size_t get_vprot_range_size(void *p, size_t s, BYTE mask, BYTE *v) { *v=committed; return s; }
static int ios_swap_overlaps(void *p, size_t s) { return swapped; }
static int remove_pages_from_view(struct file_view *v, void *p, size_t s)
{
    assert((uintptr_t)p+s == (uintptr_t)v->base+v->size); v->size -= s; return 0;
}
static void set_page_vprot(void *p, size_t s, int prot) {}
static void *anon_mmap_fixed(void *p, size_t s, int prot, int flags)
{
    maps++;
    if (flags == MAP_NORESERVE) { assert(prot == PROT_NONE); reholds++; }
    return fail_map ? MAP_FAILED : p;
}
static int get_unix_prot(unsigned v) { return v; }
static NTSTATUS create_view(struct file_view **out, void *p, size_t s, unsigned v)
{
    assert(!find_view_range(p,s));
    if (fail_view) return STATUS_NO_MEMORY;
    for (int i=1; i<16; i++) if (!views[i].size)
    {
        views[i]=(struct file_view){p,s,0,current}; *out=&views[i]; return 0;
    }
    return STATUS_NO_MEMORY;
}
static int ios_cef_rehold(void *p, size_t s);
static void unmap_area(void *p, size_t s) { assert(ios_cef_rehold(p,s)); }
static int ios_soft_slot_taken(uintptr_t a) { return soft_slot; }
static int is_view_valloc(struct file_view *v) { return 1; }
static int virtual_mutex;
#define server_enter_uninterrupted_section(m,s) ((void)0)
#define server_leave_uninterrupted_section(m,s) ((void)0)
''' + defines + "\n" + "".join(function(name) for name in (
    "ios_pool_path_in_folder", "ios_cef_game_image", "ios_cef_hold_overlaps", "ios_cef_rehold", "ios_cef_start_game_hold",
    "ios_cef_game_view", "ios_cef_tag_b1", "ios_cef_place_cage", "ios_cef_b1_slot_reserved",
)) + r'''
static void image(PEB *p, const char *s)
{
    static WCHAR path[256]; static RTL_USER_PROCESS_PARAMETERS params;
    for (size_t i=0; i<=strlen(s); i++) path[i]=s[i];
    params.ImagePathName.Buffer=path; params.ImagePathName.Length=strlen(s)*sizeof(WCHAR);
    p->ProcessParameters=&params; current=p;
}
int main(void)
{
    const uintptr_t bottom=IOS_SC2_J2_BASE-0x10000, end=IOS_CEF_HOLD_END;
    const size_t mib=1u<<20, size=end-IOS_CEF_HOLD_BASE;
    struct file_view *v; void *cage=NULL;
    image(&browser, "C:/Steam/bin/cef/steamwebhelper.exe");
    views[0]=(struct file_view){(void *)bottom,end-bottom,0,&browser};
    assert(!ios_cef_place_cage(&cage));
    ios_cef_tag_b1((void *)bottom,end-bottom);
    soft_slot=1; assert(!ios_cef_place_cage(&cage)); soft_slot=0;
    committed=VPROT_COMMITTED; assert(!ios_cef_place_cage(&cage)); committed=0;
    assert(ios_cef_place_cage(&cage) && (uintptr_t)cage==IOS_CEF_CAGE_BASE);
    assert(!ios_cef_place_cage(&cage));
    assert(ios_cef_game_view(&v,NULL,2560*mib,65535,0));
    image(&game,"D:/SteamApps/Common/ELDEN RING/Game2/eldenring.exe");
    assert(!ios_cef_game_image());
    image(&game,"D:/SteamApps/Common/ELDEN RING/Game/../steam.exe");
    assert(!ios_cef_game_image());
    image(&game,"D:/SteamApps/Common/ELDEN RING/Game/eldenring.exe");
    assert(ios_cef_game_image());
    bad_backing=1; assert(!ios_cef_start_game_hold()); bad_backing=0;
    swapped=1; assert(!ios_cef_start_game_hold()); swapped=0;
    committed=VPROT_COMMITTED; assert(!ios_cef_start_game_hold()); committed=0;
    ios_soft[0].base=IOS_CEF_HOLD_BASE-1; ios_soft[0].size=2; ios_soft_n=1;
    assert(!ios_cef_start_game_hold()); ios_soft_n=0;
    assert(!ios_cef_hold_state && views[0].size==end-bottom);
    assert(!ios_cef_game_view(&v,NULL,2560*mib,65535,0));
    assert((uintptr_t)v->base==end-2560*mib && views[0].size==IOS_CEF_HOLD_BASE-bottom);
    assert(ios_cef_b1_slot_reserved(IOS_CEF_CAGE_BASE) && ios_cef_b1_slot_reserved(IOS_CEF_HOLD_BASE));
    assert(!ios_cef_hold_overlaps(bottom,IOS_CEF_HOLD_BASE-bottom));
    assert(ios_cef_hold_overlaps(IOS_CEF_HOLD_BASE,0) && !ios_cef_hold_overlaps(end,1));
    assert(!ios_cef_game_view(&v,NULL,388*mib,65535,0));
    void *hole=v->base;
    assert(!ios_cef_game_view(&v,NULL,820*mib,65535,0));
    assert(ios_cef_game_view(&v,NULL,size,65535,0));
    assert(ios_cef_game_view(&v,hole,388*mib,65535,0));
    assert(ios_cef_rehold(hole,388*mib)); find_view(hole,388*mib)->size=0;
    fail_view=1; assert(ios_cef_game_view(&v,hole,388*mib,65535,0) && reholds==2); fail_view=0;
    assert(!ios_cef_game_view(&v,NULL,388*mib,65535,0) && v->base==hole);
    image(&browser,"C:/Steam/bin/cef/steamwebhelper.exe");
    int before=maps;
    assert(ios_cef_game_view(&v,NULL,16*mib,65535,0) && before==maps);
    fail_map=1; assert(ios_cef_rehold(hole,388*mib) && ios_cef_hold_state<0);
    image(&game,"D:/SteamApps/Common/ELDEN RING/Game/eldenring.exe");
    assert(ios_cef_game_view(&v,NULL,16*mib,65535,0));
    puts("PASS: Steam cage, B1 eligibility, game-only grants, exact placement, rollback and reuse");
    return 0;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    c = Path(tmp) / "hold.c"
    exe = Path(tmp) / ("hold.exe" if os.name == "nt" else "hold")
    c.write_text(harness, encoding="utf-8")
    subprocess.run([os.environ.get("CC", "cc"), "-std=gnu11", "-O1", "-fsanitize=address,undefined",
                    "-fno-sanitize-recover=all", str(c), "-o", str(exe)], check=True)
    subprocess.run([str(exe)], check=True)
