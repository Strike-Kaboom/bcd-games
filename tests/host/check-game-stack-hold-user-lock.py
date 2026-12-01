#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright 2026 thebcd69 (BCD)
# BCD Material: additional terms under GPL-3.0 section 7 apply; see LICENSE-BCD.md.
"""Build 743: the game's thread stacks out of Steam's B1 hold, and the USER lock of a thread that dies holding it.

Elden Ring + Seamless Co-op under Steam for Windows with the DLC's install record (0.1.742, 2026-12-01):
  - 19-47-28: "NO GAP FITS size=0x810000 ... largest gap 6 MB" and eldenring.exe's "[thr-create] FAILED at stack" while the
    8192 MiB [cef-game] hold was untouched: only allocate_virtual_memory fell back to it, never virtual_alloc_thread_stack.
    Now the game's stacks (no guest-window ceiling) fall back to it too, through ios_cef_game_stack.
  - 19-43-20: Steam's browser exited after a failed 512 MB reserve; one of its threads died holding win32u's USER lock, which
    every Wine pseudo-process of the session shares, and eldenring.exe's get_window_rects waited in user_lock forever.
    pthread_exit_wrapper now calls ios_user_lock_thread_exit on the dying thread, which unlocks it to depth 0.

Checks: the hold functions and the new stack wrapper run on the host against the model of check-steam-game-hold.py; the
USER lock block of sysparams_ios.c runs on real pthreads, with the old behaviour (no hook) as the negative control; the
wiring is pinned in virtual_ios.c and thread_ios.c; CI runs this check.
"""
from pathlib import Path
import os
import re
import subprocess
import sys
import tempfile

R = Path(__file__).resolve().parents[2]
virtual = (R / "build/ntdll-unix/virtual_ios.c").read_text(encoding="utf-8").replace("\r\n", "\n")
thread = (R / "build/ntdll-unix/thread_ios.c").read_text(encoding="utf-8").replace("\r\n", "\n")
sysparams = (R / "build/win32u-unix/sysparams_ios.c").read_text(encoding="utf-8").replace("\r\n", "\n")
hold_check = (R / "tests/host/check-steam-game-hold.py").read_text(encoding="utf-8").replace("\r\n", "\n")
ok = True


def check(what, cond):
    global ok
    print(("ok   " if cond else "FAIL ") + what)
    ok = ok and bool(cond)


def definition(source, name):
    """The function's definition, never a forward declaration (which ends in ';')."""
    m = re.search(r"^static [^;\n]*\b" + name + r"\([^;{]*\)\n\{", source, re.M)
    return source[m.start():source.index("\n}\n", m.start()) + 3]


def build_and_run(name, code, args=()):
    with tempfile.TemporaryDirectory() as tmp:
        c = Path(tmp) / (name + ".c")
        exe = Path(tmp) / (name + (".exe" if os.name == "nt" else ""))
        c.write_text(code, encoding="utf-8")
        flags = ["-std=gnu11", "-O1", "-Wall", "-pthread"]
        if os.name != "nt":   # the Windows host has no sanitizer runtime
            flags += ["-fsanitize=address,undefined", "-fno-sanitize-recover=all"]
        subprocess.run([os.environ.get("CC", "cc")] + flags + [str(c), "-o", str(exe)], check=True)
        return subprocess.run([str(exe)] + list(args), capture_output=True, text=True)


# ---- 1. the wiring -------------------------------------------------------------------------------------------------
vats = virtual[virtual.index("NTSTATUS virtual_alloc_thread_stack( INITIAL_TEB *stack,"):]
vats = vats[:vats.index("\n}\n")]
fallback = ("    if (status == STATUS_NO_MEMORY && !limit_high && limit_low < IOS_CEF_HOLD_BASE)\n"
            "        status = ios_cef_game_stack( &view, size, VPROT_READ | VPROT_WRITE | VPROT_COMMITTED );\n")
check("virtual_alloc_thread_stack falls back to the hold right after map_view, before its failure exit, and only "
      "without a ceiling (a 32-bit stack's guest window)",
      vats.count(fallback) == 1 and vats.index("map_view(") < vats.index(fallback) < vats.index("if (status != STATUS_SUCCESS) goto done;")
      and vats.index("#ifdef WINE_IOS\n    /* BCD 743") < vats.index(fallback))
first = re.search(r"^static .+? ios_cef_game_view\(", virtual, re.M)
check("check-steam-game-hold.py still finds ios_cef_game_view's definition first (no forward declaration of it)",
      virtual[first.start():].startswith("static NTSTATUS ios_cef_game_view( struct file_view **out,") and virtual.count("ios_cef_game_view(") == 3)
decl = "static NTSTATUS ios_cef_game_stack( struct file_view **, size_t, unsigned int );"
check("the stack wrapper is declared once without parameter names above virtual_alloc_thread_stack and defined after ios_cef_game_view",
      virtual.count(decl) == 1 and virtual.index(decl) < virtual.index("NTSTATUS virtual_alloc_thread_stack( INITIAL_TEB *stack,")
      < virtual.index("static NTSTATUS ios_cef_game_view( struct file_view **out,") < virtual.index("static NTSTATUS ios_cef_game_stack( struct file_view **out,"))
check("the existing reservation fallback of allocate_virtual_memory is unchanged",
      "NTSTATUS game_status = ios_cef_game_view( &view, base, size, align ? align - 1 : granularity_mask, vprot );" in virtual)

pew = thread[thread.index("static DECLSPEC_NORETURN void pthread_exit_wrapper( int status )"):]
pew = pew[:pew.index("\n}\n")]
hook = "        if (ios_user_lock_thread_exit) ios_user_lock_thread_exit();\n"
check("pthread_exit_wrapper gives the USER lock back after the no-TEB exit and before it closes the server fds, through a weak symbol",
      pew.count(hook) == 1 and "extern void ios_user_lock_thread_exit( void ) __attribute__((weak));" in pew
      and pew.index("if (!NtCurrentTeb())") < pew.index(hook) < pew.index("close( ntdll_get_thread_data()->alert_fd );"))
ap = thread[thread.index("void abort_process( int status )\n{"):]
ap = ap[:ap.index("\n}\n")]
check("abort_process (the last thread of a process, which never reaches pthread_exit_wrapper) gives it back before process_exit_wrapper",
      ap.count(hook) == 1 and ap.index(hook) < ap.index("process_exit_wrapper( get_unix_exit_code( status ));")
      and thread.count("ios_user_lock_thread_exit") == 6)
check("win32u defines the hook once, next to user_lock, and it unlocks only for the owning thread",
      sysparams.count("void ios_user_lock_thread_exit(void)\n{") == 1
      and "    if (user_lock_thread != GetCurrentThreadId()) return;\n" in sysparams
      and sysparams.index("void user_unlock(void)") < sysparams.index("void ios_user_lock_thread_exit(void)") < sysparams.index("void user_check_not_lock(void)"))

# ---- 2. the stack wrapper on the hold model ------------------------------------------------------------------------
stubs = hold_check[hold_check.index("harness = r'''") + len("harness = r'''"):hold_check.index("''' + defines")]
defines = "\n".join(re.findall(r"^#define (?:IOS_CEF_(?:CAGE_BASE|HOLD_BASE|HOLD_END)|IOS_VIEW_(?:STEAM_B1|CPPGC)|IOS_SC2_J2_BASE)\s+\S+",
                               virtual, re.M))
hold = stubs + "static const size_t granularity_mask = 0xffff;\n" + defines + "\n" + "".join(definition(virtual, n) for n in (
    "ios_pool_path_in_folder", "ios_cef_game_image", "ios_cef_hold_overlaps", "ios_cef_rehold", "ios_cef_start_game_hold",
    "ios_cef_game_view", "ios_cef_game_stack", "ios_cef_tag_b1")) + r'''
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
    const size_t stack=0x800000, rw=0x13;
    struct file_view *v=NULL, *w=NULL;
    image(&browser, "C:/Steam/bin/cef/cef.win64/steamwebhelper.exe");
    views[0]=(struct file_view){(void *)bottom,end-bottom,0,&browser};
    ios_cef_tag_b1((void *)bottom,end-bottom);
    /* Steam's own processes never get a stack there, and asking does not start the hold */
    assert(ios_cef_game_stack(&v,stack,rw) && !ios_cef_hold_state && views[0].size==end-bottom);
    image(&game, "C:/Steam/steam.exe");
    assert(ios_cef_game_stack(&v,stack,rw) && !ios_cef_hold_state);
    /* the game's first stack starts the hold and lands at its top, the next one right below */
    image(&game, "D:/SteamApps/Common/ELDEN RING/Game/eldenring.exe");
    assert(!ios_cef_game_stack(&v,stack,rw) && ios_cef_hold_state==1);
    assert((uintptr_t)v->base==end-stack && v->size==stack && views[0].size==IOS_CEF_HOLD_BASE-bottom);
    assert(!ios_cef_game_stack(&w,stack,rw) && (uintptr_t)w->base==end-2*stack);
    /* a stack that ends gives its pages back to the hold, and the next one reuses the slot */
    void *gone=v->base; assert(ios_cef_rehold(gone,stack)); v->size=0;
    assert(!ios_cef_game_stack(&v,stack,rw) && v->base==gone);
    /* a quarantined hold refuses quietly */
    ios_cef_hold_state=-1;
    assert(ios_cef_game_stack(&v,stack,rw));
    puts("PASS: stacks for the game only, at the top of the hold, reused after exit, refused once quarantined");
    return 0;
}
'''
res = build_and_run("stack_hold", hold)
sys.stdout.write(res.stdout)
check("ios_cef_game_stack: game only, placed in the hold, reused, refused once quarantined",
      res.returncode == 0 and "PASS:" in res.stdout and "[cef-game] 0.1.743 thread stack of 8192 KiB at" in res.stderr)

# ---- 3. the USER lock on real pthreads -----------------------------------------------------------------------------
block = sysparams[sysparams.index("static pthread_mutex_t user_mutex;"):sysparams.index("void user_check_not_lock(void)")]
lock = r'''
#include <assert.h>
#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define dprintf(fd, ...) fprintf(stderr, __VA_ARGS__)
static __thread unsigned int fake_tid;
#define GetCurrentThreadId() fake_tid
''' + block + r'''
static int with_hook;
static int held, done;   /* macOS has no pthread_barrier_t */
static void wait_for(int *flag) { while (!__atomic_load_n(flag, __ATOMIC_ACQUIRE)) sched_yield(); }
static void raise_flag(int *flag) { __atomic_store_n(flag, 1, __ATOMIC_RELEASE); }
/* a thread of Steam's browser inside a USER call (the lock taken twice) whose server request ends in EOF:
 * abort_thread -> pthread_exit_wrapper -> pthread_exit, with or without the hook */
static void *dies_holding(void *arg)
{
    fake_tid = 0x150;
    user_lock(); user_lock();
    if (with_hook) ios_user_lock_thread_exit();
    pthread_exit(NULL);
    return NULL;
}
static void *holds(void *arg)
{
    fake_tid = 0x3dc;
    user_lock();
    raise_flag(&held);
    wait_for(&done);
    user_unlock();
    return NULL;
}
int main(int argc, char **argv)
{
    pthread_mutexattr_t attr;
    pthread_t t;
    pthread_mutexattr_init(&attr);
    pthread_mutexattr_settype(&attr, PTHREAD_MUTEX_RECURSIVE);
    pthread_mutex_init(&user_mutex, &attr);
    fake_tid = 0x2c0;   /* eldenring.exe's main thread */
    with_hook = strcmp(argv[1], "hook") == 0;
    pthread_create(&t, NULL, dies_holding, NULL);
    pthread_join(t, NULL);
    if (!with_hook)
    {
        /* build 742: the lock stays with the dead thread */
        printf("control: trylock after the thread died holding the lock -> %s\n", pthread_mutex_trylock(&user_mutex) == EBUSY ? "EBUSY" : "free");
        return 0;
    }
    assert(!user_lock_rec && !user_lock_thread);
    assert(pthread_mutex_trylock(&user_mutex) == 0);
    pthread_mutex_unlock(&user_mutex);
    user_lock(); user_unlock();   /* get_window_rects goes on */
    /* a thread that does not hold it changes nothing, whoever holds it */
    ios_user_lock_thread_exit();
    pthread_create(&t, NULL, holds, NULL);
    wait_for(&held);
    ios_user_lock_thread_exit();
    assert(user_lock_rec == 1 && user_lock_thread == 0x3dc);
    raise_flag(&done);
    pthread_join(t, NULL);
    assert(!user_lock_rec && !user_lock_thread && pthread_mutex_trylock(&user_mutex) == 0);
    puts("PASS: the dying owner releases the USER lock to depth 0; any other thread is a no-op");
    return 0;
}
'''
control = build_and_run("user_lock", lock, ["control"])
fixed = build_and_run("user_lock", lock, ["hook"])
sys.stdout.write(control.stdout + fixed.stdout)
check("negative control: without the hook a thread that dies holding the USER lock leaves it held (the 19-43-20 wedge)",
      control.returncode == 0 and "-> EBUSY" in control.stdout)
check("with the hook the dying owner releases it to depth 0 and logs once; a non-owner changes nothing",
      fixed.returncode == 0 and "PASS:" in fixed.stdout
      and fixed.stderr.count("[user-lock] 0.1.743 thread 0150 exits holding the USER lock (depth 2): released") == 1)

print("PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
