#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright 2026 thebcd69 (BCD)
# BCD Material: additional terms under GPL-3.0 section 7 apply; see LICENSE-BCD.md.
"""env.MADEIRA_IMAGE_HIGH_BAND (virtual_ios.c) and the descriptor heap's own storage (madeira_d3d12.c), build 742.

Elden Ring + Seamless Co-op under Steam for Windows (0.1.741, steam.exe-2026-12-01_16-59-07 and 17-06-50):
  - ersc.dll hooks eldenring.exe through 1 MiB RWX trampolines within +-2 GB of the exe. With the exe at 0x140000000, 0x11fe60000
    or 0x14d370000 every NtAllocateVirtualMemory(hint, 0x100000, RESERVE|COMMIT, PAGE_EXECUTE_READWRITE) failed with c0000018
    (that band is the executable window, the JIT pool and iOS's own memory) and ersc.dll faulted on the NULL. The same exe at
    0x72b8390000 got its trampolines. MADEIRA_IMAGE_HIGH_BAND = eldenring.exe places the named relocatable 64-bit program in the
    guest band [ios_usable_va_floor, furniture ceiling] before its preferred base is ever tried; anything else as before.
  - the 1,000,000-descriptor shader-visible heap (24 MB) failed in Metal when the kernel's map had no gap that size; it now
    retries on storage from VirtualAlloc (Wine's placement), handed to Metal as a no-copy buffer.

Checks: the name matcher runs on the host (cut out of virtual_ios.c); the wiring and the fallback are pinned in the source; the
switch is in the catalog, in no recommended list or auto-tune rule; CI runs this check.
"""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile

R = Path(__file__).resolve().parents[2]
src = (R / "build/ntdll-unix/virtual_ios.c").read_text(encoding="utf-8").replace("\r\n", "\n")
d3d = (R / "madeira-d3d12/src/pe/madeira_d3d12.c").read_text(encoding="utf-8").replace("\r\n", "\n")
ok = True


def check(what, cond, detail=""):
    global ok
    print(("ok   " if cond else "FAIL ") + what + (("\n     " + str(detail)[:1200]) if detail and not cond else ""))
    ok = ok and bool(cond)


def cut(text, head):
    i = text.find(head)
    return text[i:text.index("\n}\n", i) + 3] if i >= 0 else ""


# ---- 1. the name matcher, on the host
wanted = cut(src, "static int ios_image_high_band_wanted( const UNICODE_STRING *nt_name, const struct pe_image_info *info, BOOL is_builtin )")
check("the matcher exists", bool(wanted))
harness = r'''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
typedef uint16_t WCHAR;
typedef int BOOL;
typedef struct { unsigned short Length, MaximumLength; WCHAR *Buffer; } UNICODE_STRING;
struct pe_image_info { unsigned short machine, image_charact; unsigned char image_flags; };
#define IMAGE_FILE_MACHINE_AMD64 0x8664
#define IMAGE_FILE_MACHINE_ARM64 0xaa64
#define IMAGE_FILE_DLL 0x2000
#define IMAGE_FILE_RELOCS_STRIPPED 0x0001
#define IMAGE_FLAGS_ImageDynamicallyRelocated 0x04
#ifdef _WIN32   /* a mingw host for local runs */
static int setenv(const char *n, const char *v, int o) { (void)o; return _putenv_s(n, v); }
static int unsetenv(const char *n) { return _putenv_s(n, ""); }
#endif
''' + wanted + r'''
static int t(const char *path, unsigned short machine, unsigned short charact, unsigned char flags, BOOL builtin)
{
    static WCHAR w[512]; UNICODE_STRING us; size_t i, n = strlen(path);
    struct pe_image_info info = { machine, charact, flags };
    for (i = 0; i < n; i++) w[i] = (unsigned char)path[i];
    us.Buffer = w; us.Length = (unsigned short)(n * 2); us.MaximumLength = us.Length;
    return ios_image_high_band_wanted(&us, &info, builtin);
}
int main(void)
{
    const char *er = "\\??\\C:\\Program Files (x86)\\Steam\\steamapps\\common\\ELDEN RING\\Game\\eldenring.exe";
    unsetenv("MADEIRA_IMAGE_HIGH_BAND");
    printf("%d", t(er, 0x8664, 0x22, 4, 0));
    setenv("MADEIRA_IMAGE_HIGH_BAND", "", 1);           printf(" %d", t(er, 0x8664, 0x22, 4, 0));
    setenv("MADEIRA_IMAGE_HIGH_BAND", "eldenring.exe", 1);
    printf(" %d", t(er, 0x8664, 0x22, 4, 0));            /* the measured exe: charact 0x22, flags 0x4 */
    printf(" %d", t(er, 0x8664, 0x23, 4, 0));            /* relocations stripped */
    printf(" %d", t(er, 0x8664, 0x2022, 4, 0));          /* a DLL */
    printf(" %d", t(er, 0x8664, 0x22, 0, 0));            /* not dynamically relocated */
    printf(" %d", t(er, 0x14c, 0x22, 4, 0));             /* 32-bit */
    printf(" %d", t(er, 0x8664, 0x22, 4, 1));            /* builtin */
    printf(" %d", t("\\??\\C:\\x\\steamwebhelper.exe", 0x8664, 0x22, 4, 0));
    printf(" %d", t("\\??\\C:\\x\\eldenring.exe.bak", 0x8664, 0x22, 4, 0));
    printf(" %d", t("\\??\\C:\\x\\xeldenring.exe", 0x8664, 0x22, 4, 0));
    printf(" %d", t("eldenring.exe", 0x8664, 0x22, 4, 0));
    setenv("MADEIRA_IMAGE_HIGH_BAND", " Foo.exe ; ELDENRING.EXE ,bar.exe", 1);
    printf(" %d", t("C:/Game/EldenRing.exe", 0x8664, 0x22, 4, 0));
    printf(" %d", t("C:/Game/bar.exe", 0x8664, 0x22, 4, 0));
    printf(" %d", t("C:/Game/baz.exe", 0x8664, 0x22, 4, 0));
    setenv("MADEIRA_IMAGE_HIGH_BAND", ";;,", 1);         printf(" %d", t(er, 0x8664, 0x22, 4, 0));
    printf(" %d\n", t("C:/Game/", 0x8664, 0x22, 4, 0));
    return 0;
}
'''
cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
if not cc:
    check("a host C compiler", False, "set CC")
else:
    with tempfile.TemporaryDirectory() as tmp:
        c = Path(tmp) / "hb.c"
        exe = Path(tmp) / ("hb.exe" if os.name == "nt" else "hb")
        c.write_text(harness, encoding="utf-8")
        b = subprocess.run([cc, "-std=gnu11", "-O1", "-Wall", "-Werror", "-Wno-unused-function", str(c), "-o", str(exe)],
                           capture_output=True, text=True)
        if b.returncode:
            check("the matcher compiles on the host", False, b.stdout + b.stderr)
        else:
            r = subprocess.run([str(exe)], capture_output=True, text=True)
            want = "0 0 1 0 0 0 0 0 0 0 0 1 1 1 0 0 0"
            check("unset/empty: off; only the named relocatable 64-bit program, any case, whole file name, lists with spaces",
                  r.returncode == 0 and r.stdout.strip() == want, f"got '{r.stdout.strip()}' want '{want}' {r.stderr}")

# ---- 2. the wiring in map_image_view / virtual_map_image
miv = cut(src, "static NTSTATUS map_image_view( struct file_view **view_ret, struct pe_image_info *image_info, SIZE_T size,")
block_at = miv.find("if (ios_image_high_band_request && !wow_image && !hook_zone)")
check("the high band is tried before the preferred base, after BCD's furniture ceiling is set",
      0 < miv.index("ios_furniture_ceiling ? min(") < block_at < miv.index("/* first try the specified base */"))
block = miv[block_at:miv.index("/* first try the specified base */")]
check("bottom-up from ios_usable_va_floor, under the caller's (furniture) ceiling and the hook zone, no unclamped retry",
      "ULONG_PTR hb_low = max( limit_low, ios_usable_va_floor );" in block
      and "ULONG_PTR hb_high = ios_hook_zone_ceiling( hb_low, limit_high );" in block
      and "map_view( view_ret, NULL, size, 0, vprot, hb_low, hb_high, 0 )" in block
      and "if (!status) return status;" in block and "limit_low, 0, 0" not in block)
check("the request is used up once, so nothing else in this mapping sees it", "ios_image_high_band_request = 0;" in block)
vmi = cut(src, "static NTSTATUS virtual_map_image( HANDLE mapping, void **addr_ptr, SIZE_T *size_ptr, HANDLE shared_file,")
s = vmi.find("ios_image_high_band_request = ios_image_high_band_wanted( nt_name, image_info, is_builtin );")
m = vmi.find("status = map_image_view( &view, image_info, size, limit_low, limit_high, alloc_type, is_builtin );")
e = vmi.find("ios_image_high_band_request = 0;")
check("virtual_map_image asks (outside virtual_mutex) and clears right after map_image_view",
      0 < s < vmi.find("server_enter_uninterrupted_section( &virtual_mutex, &sigset );") < m < e)
check("the request is thread-local and nothing else sets it",
      "static __thread int ios_image_high_band_request;" in src and src.count("ios_image_high_band_request = ios_image_high_band_wanted(") == 1)
check("the switch is read in one place, at each mapping (not cached)", src.count('getenv( "MADEIRA_IMAGE_HIGH_BAND" )') == 1
      and "static" not in wanted.split("getenv")[0].split("{", 1)[1])

# ---- 3. the descriptor heap's own storage
cdh = cut(d3d, "static HRESULT STDMETHODCALLTYPE device_CreateDescriptorHeap(")
fb = cdh[cdh.find("h->buffer = MTLDevice_newBuffer(d->mtl_device, &bi);"):cdh.find('return mad_creation_failure(d, "descriptor heap buffer");')]
check("a refused shader-visible heap retries once on VirtualAlloc storage as a no-copy buffer, then fails as before",
      "if (!h->buffer) {" in fb and "VirtualAlloc(NULL, len, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)" in fb
      and "bi.memory.ptr = mem;" in fb and fb.count("MTLDevice_newBuffer(d->mtl_device, &bi);") == 2
      and "VirtualFree(mem, 0, MEM_RELEASE);" in fb and "bi.options = mad_cpu_buf_opts();" in cdh)
check("the heap's CPU pointer is the storage Metal uses", "h->cpu = (struct mad_descriptor *)bi.memory.ptr;" in cdh)

# ---- 4. catalog, lists, CI
cat = (R / "app/Madeira/ConfigCatalog.generated.swift").read_text(encoding="utf-8")
gen = (R / "build/tools/gen-config-catalog.py").read_text(encoding="utf-8")
check("the switch is in the catalog", '"env.MADEIRA_IMAGE_HIGH_BAND"' in cat and '"env.MADEIRA_IMAGE_HIGH_BAND"' in gen)
text = (R / "recommended/recommendations.json").read_text(encoding="utf-8") + (R / "build/tools/autotune_rules.py").read_text(encoding="utf-8")
check("no recommended list and no auto-tune rule sets it", "MADEIRA_IMAGE_HIGH_BAND" not in text)
wf = (R / ".github/workflows/build-m5-ipa.yml").read_text(encoding="utf-8")
check("CI runs this check", "python3 tests/host/check-image-high-band.py" in wf)

print("PASS: image high band and descriptor heap storage" if ok else "FAIL: image high band and descriptor heap storage")
sys.exit(0 if ok else 1)
