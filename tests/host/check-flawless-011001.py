#!/usr/bin/env python3
"""Host verification for BCD-M5 0.1.1001 flawless Elden Ring + upstream 0.1.1000 integration."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
PE = (ROOT / "madeira-d3d12/src/pe/madeira_d3d12.c").read_text(encoding="utf-8")
LEAF_H = (ROOT / "madeira-d3d12/src/pe/madeira_x64_leaf.h").read_text(encoding="utf-8")
LEAF_C = (ROOT / "madeira-d3d12/src/pe/madeira_x64_leaf.c").read_text(encoding="utf-8")
BUILD_NUM = int((ROOT / "docs/local-build/BUILD-NUMBER").read_text(encoding="utf-8").strip().splitlines()[-1])


def check(desc: str, ok: bool) -> None:
    if not ok:
        print(f"FAIL: {desc}", file=sys.stderr)
        sys.exit(1)
    print(f"PASS: {desc}")


check("BUILD-NUMBER is >= 1008", BUILD_NUM >= 1008)

check(
    "pso-drawn-set = 2 prebuilds new plain PSOs on D3D12PsoAsync without redundant lzlib drop/restore",
    "int on = cfg >= 2 ? 2 : (cfg ? 1 : 0);" in PE
    and "if (!ds_hit && g_pso_drawn_set >= 2) { ds_hit = 1; mad_pds_add(p->drawn_key); }" in PE
    and "!(mad_pso_drawn_on() >= 2 && mad_pso_async_on() && !gps)" in PE,
)

check(
    "dxil-tess-max-factor-all caps >16.0f DXIL tessellation PSOs while default 0 preserves <=16.0f rule",
    'cap_all = mad_cfg_int_pe("dxil-tess-max-factor-all", 0);' in PE
    and "if (cap_all >= 1 && cap_all <= 64 && (float)cap_all < p->dt.max_factor) p->dt.max_factor = (float)cap_all;" in PE
    and "else if (cap >= 1 && cap <= 64 && r.hs_max_factor <= 16.0f && (float)cap < p->dt.max_factor) p->dt.max_factor = (float)cap;" in PE,
)

tg_expr = "ci.tgsize_is_multiple_of_sgwidth = ((p->tg[0] * p->tg[1] * p->tg[2]) != 0 && ((p->tg[0] * p->tg[1] * p->tg[2]) % 32u) == 0);"
check("all 3 compute PSO descriptors set tgsize_is_multiple_of_sgwidth", PE.count(tg_expr) == 3)

check(
    "D3D12PsoDraw dedicated fast-lane worker + promotion wakeup + conv_wait race fix",
    'mad_name_thread(L"D3D12PsoDraw");' in PE
    and 'dcfg = mad_cfg_int_pe("pso-draw-workers", 1);' in PE
    and "if (promoted && g_pa_draw_sem) ReleaseSemaphore(g_pa_draw_sem, 1, NULL);" in PE
    and "if (draw && g_pa_draw_sem) ReleaseSemaphore(g_pa_draw_sem, 1, NULL);" in PE
    and "if (InterlockedCompareExchange(&p->conv_wait, 0, 0)) return mad_pso_realize(p) ? 1 : 0;" in PE,
)

check(
    "pso-async-convert-tess copies GS/HS/DS bytecodes and converts+builds off-thread",
    'mad_cfg_int_pe("pso-async-convert-tess", 0) > 0' in PE
    and "names += gs + hs + ds;" in PE
    and "if (gs) { memcpy(at, desc->GS.pShaderBytecode, gs);" in PE
    and "if (hs) { memcpy(at, desc->HS.pShaderBytecode, hs);" in PE
    and "if (ds) { memcpy(at, desc->DS.pShaderBytecode, ds);" in PE
    and "return ds_async || p->geo != NULL;" in PE,
)

check(
    "gs_emu == 1 stage-in library + indirect draw clamp & object TG memory guard",
    'mad_cfg_int_pe("dxil-gs-object-library", 0)' in PE
    and "di->gs_instance_count = (UINT16)(instances ? instances : 1);" in PE
    and "if (gsemu == 2) { c_meshi.reserved[0] = (uint16_t)MAD_DTESS_OBJECT_TG_MEM; c_meshi.reserved[1] = 0x7e55; }" in PE
    and "prm.verts_per_tg = gdi.obj_vertex_stride;" in PE,
)

check(
    "mad_ir_warm spawns detached DXIL cache index warm-up when service returns MADEIRA_IR_BAD_CONTAINER",
    'mad_name_thread(L"D3D12IrWarm");' in PE
    and "if (a.ret_status == MADEIRA_IR_BAD_CONTAINER)" in PE
    and "CreateThread(NULL, 128 << 10, mad_dxc_warm_pe_worker, NULL, 0, NULL);" in PE,
)

check(
    ".x64leaf Phase F 52 leaves + exec_draw vb_mask bit-scan",
    "x64-leaf = 1: 52 COM methods run as x86-64 code inside the DLL" in PE
    and "MAD_X64L_INSTALL(g_list_vtbl.SetGraphicsRootConstantBufferView, mad_x64l_list_SetGraphicsRootConstantBufferView);" in PE
    and "MAD_X64L_INSTALL(g_list_vtbl.SetComputeRoot32BitConstant, mad_x64l_list_SetComputeRoot32BitConstant);" in PE
    and "MAD_X64L_LIST_NO_USED" in LEAF_H
    and "mad_x64l_push_rconst" in LEAF_C
    and "UINT vm = e->pso->vb_mask, smiss = 0;" in PE
    and "i = (unsigned)__builtin_ctz(vm); vm &= vm - 1;" in PE,
)

WINIOS_M = (ROOT / "app/Madeira/Winios/Winios.m").read_text(encoding="utf-8")
M5_TURBO = (ROOT / "tools/patch-winemetal-m5-turbo.py").read_text(encoding="utf-8")
SERVER_IOS = (ROOT / "build/ntdll-unix/server_ios.c").read_text(encoding="utf-8")

check(
    "0.1.1005/0.1.1006 mheap-pool 768 MB teleport/area reuse + Frame-1 fps-cap seed + bg-qos background class + lean stack_timer + async framegen need=1",
    'mad_cfg_int_pe("mheap-pool", 1)' in PE
    and 'mad_cfg_int_pe("mheap-pool-mb", 768)' in PE
    and "mad_mhpool_take(hd, want)" in PE
    and "mad_mhpool_purge_device(d);" in PE
    and 'long long fc = mad_cfg_int_pe("fps-cap", 0);' in PE
    and 'GetEnvironmentVariableA("MADEIRA_FPS_CAP", fv, sizeof fv)' in PE
    and 'getenv( "MADEIRA_BG_QOS_CLASS" )' in SERVER_IOS
    and "want ? ios_bg_qos_target : QOS_CLASS_USER_INTERACTIVE" in SERVER_IOS
    and 'getenv("MADEIRA_LEAN_DIAG")' in WINIOS_M
    and "madeira_pfx_async_enabled() ? 1 : 2" in M5_TURBO
    and 'mad_cfg_int_pe("fps-cap-precise", 0)' in PE
    and "step.QuadPart = -1000;" in PE
    and "if (g_xp.fps_cap && !(flags & DXGI_PRESENT_TEST) && mad_fps_cap_precise((struct mad_swapchain *)T, (LONG64)t1)) return hr;" in PE,
)

print("OK check-flawless-011001")
