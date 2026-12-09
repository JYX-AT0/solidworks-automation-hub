#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
selftest.py — 端到端自检（真跑 SolidWorks，不看语法）
====================================================
覆盖本次修复的全部关键路径：
  新建(含模板回退) -> 基准面选择(中英文) -> 草图 -> 退出后选中草图
  -> 拉伸(参数派发) -> 包围盒校验 -> 保存(含覆盖同名) -> 装配
  -> 插入组件(4 接口回退) -> 解除固定 -> 基准面配合(多格式引用)
  -> 着色截图 -> 重新打开校验

    python selftest.py            # 跑全部
    python selftest.py --keep     # 保留中间产物
"""
from __future__ import annotations

import argparse
import shutil
import sys
import time
import traceback
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import sw_compat as C  # noqa: E402

OUT = BASE / "selftest_out"
RESULTS: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(("  [PASS] " if ok else "  [FAIL] ") + name + (("  -> " + detail) if detail else ""))


def main(argv=None) -> int:
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--box", type=float, default=50.0, help="测试方块边长 mm")
    ap.add_argument("--depth", type=float, default=20.0, help="拉伸深度 mm")
    args = ap.parse_args(argv)

    run_dir = OUT / time.strftime("run_%Y%m%d_%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    OUT = run_dir

    print("=" * 74)
    print(" SolidWorks MCP 端到端自检")
    print("=" * 74)

    # ---- 1. 连接
    try:
        sw, w32, pycom = C.connect(launch_if_missing=True)
        record("连接 SolidWorks", True, "rev=%s progid=%s" % (C.value(sw, "RevisionNumber"),
                                                              C.CAPS.get("prog_id")))
    except Exception as exc:                                  # noqa: BLE001
        traceback.print_exc()
        record("连接 SolidWorks", False, str(exc).splitlines()[0])
        return finish()

    for doc in C.get_documents(sw):
        try:
            sw.CloseDoc(C.value(doc, "GetTitle"))
        except Exception:
            pass

    # ---- 2. 新建零件（模板回退）
    part_doc = None
    try:
        part_doc, tpl, method = C.new_document(sw, "part")
        record("新建零件", True, "method=%s template=%s" % (method, tpl))
    except Exception as exc:                                  # noqa: BLE001
        record("新建零件", False, str(exc).splitlines()[0])

    # ---- 3. 基准面 + 草图 + 拉伸
    box_mm = args.box
    if part_doc is not None:
        try:
            plane = C.select_plane(part_doc, w32, pycom, "front")
            record("选择前视基准面", True, plane)
        except Exception as exc:                              # noqa: BLE001
            record("选择前视基准面", False, str(exc))
            plane = None
        if plane:
            try:
                sm = part_doc.SketchManager
                sm.InsertSketch(True)
                half = box_mm * 0.5 * C.MM
                sm.CreateCenterRectangle(0, 0, 0, half, half, 0)
                name = C.close_sketch(part_doc)
                record("草图绘制并选中", bool(name), name or "未取到草图名")
            except Exception as exc:                          # noqa: BLE001
                record("草图绘制并选中", False, str(exc))
                name = None
            if name:
                try:
                    feat = C.extrude(part_doc, args.depth, mode="boss")
                    record("拉伸", feat is not None,
                           "feature=%s api=%s" % (getattr(feat, "Name", "?"), C.CAPS.get("extrude")))
                except Exception as exc:                      # noqa: BLE001
                    record("拉伸", False, str(exc))

    # ---- 4. 包围盒
    if part_doc is not None:
        try:
            bb = C.bounding_box_mm(part_doc)
            size = bb["size_mm"]
            ok = all(abs(s - v) < 0.5 for s, v in zip(size, (box_mm, box_mm, args.depth)))
            record("包围盒校验", ok, "size=%s 期望=%s" % (size, [box_mm, box_mm, args.depth]))
        except Exception as exc:                              # noqa: BLE001
            record("包围盒校验", False, str(exc))

    # ---- 5. 保存 + 覆盖同名（最容易假成功的一步）
    part_path = OUT / "selftest_block.SLDPRT"
    if part_doc is not None:
        try:
            r1 = C.save_document(part_doc, w32, pycom, part_path)
            record("首次保存", part_path.exists() and part_path.stat().st_size > 0,
                   "%d 字节 via %s" % (r1["file_size_bytes"], r1["method"]))
        except Exception as exc:                              # noqa: BLE001
            record("首次保存", False, str(exc))
        try:
            size_before = part_path.stat().st_size
            time.sleep(0.6)
            r2 = C.save_document(part_doc, w32, pycom, part_path)   # 覆盖同一个文件
            record("覆盖保存同一路径", r2["file_size_bytes"] > 0,
                   "%d -> %d 字节, overwrote=%s" % (size_before, r2["file_size_bytes"],
                                                    r2["overwrote_open_document"]))
        except Exception as exc:                              # noqa: BLE001
            record("覆盖保存同一路径", False, str(exc))

    # ---- 6. 装配：插入两个组件 + 解除固定 + 配合
    asm_doc = None
    try:
        asm_doc, tpl, method = C.new_document(sw, "assembly")
        record("新建装配体", True, "method=%s" % method)
    except Exception as exc:                                  # noqa: BLE001
        record("新建装配体", False, str(exc).splitlines()[0])

    if asm_doc is not None:
        comps = []
        for i in range(2):
            try:
                res = C.insert_component(asm_doc, part_path, i * (box_mm + 10), 0, 0)
                comps.append(res["component"])
                record(f"插入组件 #{i+1}", True, "method=%s name=%s" %
                       (res["method"], C.value(res["component"], "Name2")))
            except Exception as exc:                          # noqa: BLE001
                record(f"插入组件 #{i+1}", False, str(exc).splitlines()[0])

        if len(comps) == 2:
            try:
                ok = C.set_fixed(asm_doc, comps[1], fixed=False)
                record("解除固定", ok, "UnfixComponent")
            except Exception as exc:                          # noqa: BLE001
                record("解除固定", False, str(exc))

            asm_title = C.asm_name(asm_doc)
            c1 = C.value(comps[0], "Name2")
            c2 = C.value(comps[1], "Name2")
            try:
                plane = C.plane_name(C.value(comps[0], "GetModelDoc2"), "front") or "前视基准面"
                res = C.add_mate(asm_doc, w32, pycom,
                                 plane, "PLANE", plane, "PLANE",
                                 mate_type=C.MATE_COINCIDENT, align=C.ALIGN_CLOSEST,
                                 asm=asm_title, comp1=c1, comp2=c2)
                record("建立基准面配合", True, "method=%s e1=%s e2=%s" %
                       (res["method"], res["entity1"], res["entity2"]))
            except Exception as exc:                          # noqa: BLE001
                record("建立基准面配合", False, str(exc).splitlines()[0])

        # 装配体包围盒 + 截图
        try:
            bb = C.bounding_box_mm(asm_doc)
            record("装配体包围盒", bb["size_mm"][0] > 0, str(bb["size_mm"]))
        except Exception as exc:                              # noqa: BLE001
            record("装配体包围盒", False, str(exc))
        try:
            png, path = C.capture_png(asm_doc, "*Isometric", 1400, 800, OUT / "selftest_iso.png")
            record("着色截图", len(png) > 5000, "%s (%d 字节)" % (path.name, len(png)))
        except Exception as exc:                              # noqa: BLE001
            record("着色截图", False, str(exc))

        asm_path = OUT / "selftest_asm.SLDASM"
        try:
            C.save_document(asm_doc, w32, pycom, asm_path)
            size = asm_path.stat().st_size
            record("保存装配体", size > 0, "%d 字节" % size)
        except Exception as exc:                              # noqa: BLE001
            record("保存装配体", False, str(exc))
        # 真正落盘校验：关掉再开，看组件是否还在
        try:
            sw.CloseDoc(C.value(asm_doc, "GetTitle"))
            time.sleep(0.8)
            reopened = C.open_document(sw, w32, pycom, asm_path, C.SW_DOC_ASSEMBLY)
            n = len(reopened.GetComponents(False) or [])
            record("重开装配体校验", n >= 2, "%d 个组件" % n)
        except Exception as exc:                              # noqa: BLE001
            record("重开装配体校验", False, str(exc).splitlines()[0])

    if not args.keep:
        # 关掉测试文档，只留 png 作证据
        for doc in C.get_documents(sw):
            try:
                sw.CloseDoc(C.value(doc, "GetTitle"))
            except Exception:
                pass

    return finish()


def finish() -> int:
    total = len(RESULTS)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print("-" * 74)
    print(f" 结果: {passed}/{total} 通过")
    print(" 截图证据: %s" % (OUT / "selftest_iso.png"))
    if passed != total:
        print(" 失败项：")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"   - {name}: {detail}")
    print("=" * 74)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
