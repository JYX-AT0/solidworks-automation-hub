#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
doctor.py — 环境体检 / 一键修复（不依赖 MCP，可直接命令行跑）
===========================================================
换电脑或升级 SolidWorks 之后先跑这个，能定位到具体是哪一环断了。

    python doctor.py              # 完整体检
    python doctor.py --repair     # 顺手修客户端里过期的绝对路径
    python doctor.py --launch     # 没开 SolidWorks 就自动拉起
    python doctor.py --json       # 机器可读输出
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))


def line(key: str, ok, detail: str = "") -> dict:
    return {"check": key, "ok": (None if ok is None else bool(ok)), "detail": str(detail)}


def check_dependencies() -> list[dict]:
    rows = []
    for mod, hint in (("win32com.client", "pip install pywin32"),
                      ("pythoncom", "pip install pywin32"),
                      ("PIL", "pip install pillow"),
                      ("mcp", 'pip install "mcp>=1.2,<3"')):
        try:
            importlib.import_module(mod)
            rows.append(line(mod, True, "已安装"))
        except Exception as exc:                        # noqa: BLE001
            rows.append(line(mod, False, f"缺失: {exc} -> {hint}"))
    try:
        import sw_compat  # noqa: F401
        rows.append(line("sw_compat.py", True, str(BASE / "sw_compat.py")))
    except Exception as exc:                            # noqa: BLE001
        rows.append(line("sw_compat.py", False, f"无法导入: {exc}"))
    return rows


def check_install() -> list[dict]:
    import sw_compat as C
    rows = [line("SOLIDWORKS_EXE", bool(C.resolve_solidworks_exe()),
                 C.resolve_solidworks_exe() or "未找到（可设环境变量 SOLIDWORKS_EXE）")]
    return rows


def check_connect(launch: bool) -> tuple[list[dict], object]:
    import sw_compat as C
    rows = []
    try:
        sw, w32, pycom = C.connect(launch_if_missing=launch)
    except Exception as exc:                            # noqa: BLE001
        return [line("COM 连接", False, str(exc).splitlines()[0])], None
    rows.append(line("COM 连接", True, "ProgID=" + C.CAPS.get("prog_id", "?")))
    rows.append(line("SolidWorks 版本", True, C.value(sw, "RevisionNumber")))
    for kind in ("part", "assembly", "drawing"):
        tpl = C.resolve_template(sw, kind)
        rows.append(line(f"{kind} 模板", bool(tpl), tpl or "未解析到，将退回 New{Part/Assembly/Drawing}"))
    return rows, sw


def check_documents(sw) -> list[dict]:
    import sw_compat as C
    rows = []
    if sw is None:
        return [line("活动文档", None, "未连接，跳过")]
    doc = sw.ActiveDoc
    if doc is None:
        rows.append(line("活动文档", None, "没有打开的文档（部分接口无法探测）"))
        return rows
    rows.append(line("活动文档", True, "%s [%s]" %
                     (C.value(doc, "GetTitle"), C.value(doc, "GetPathName") or "未保存")))
    caps = C.probe_capabilities(sw, doc)
    api = caps.get("api") or {}
    # 单个接口"不存在"是正常现象（不同版本/零件与装配体差异），按信息输出
    rows.append(line("可用接口清单", None,
                     ", ".join(k for k, v in api.items() if v) or "无"))

    # 真正要命的是"整条链路一个都没有"
    groups = {
        "保存接口": ("ModelDoc2.SaveAs3", "Extension.SaveAs3", "Extension.SaveAs"),
        "着色显示": ("ViewDisplayShaded", "ShowShaded"),
        "插入组件": ("AddComponent5", "InsertImportedComponent", "AddComponent4", "AddComponent"),
        "拉伸特征": ("FeatureExtrusion2", "FeatureExtrusion3", "FeatureExtrusion4"),
        "配合": ("AddMate5", "AddMate3"),
    }
    is_asm = C.value(doc, "GetType") == 2
    for label, members in groups.items():
        if label in ("插入组件", "配合") and not is_asm:
            continue
        present = [m for m in members if api.get(m)]
        rows.append(line("关键链路 " + label, bool(present),
                         ", ".join(present) if present else "该组接口全部缺失，功能不可用"))
    planes = caps.get("planes_in_doc") or []
    rows.append(line("文档内基准面", bool(planes), ", ".join(planes[:8]) or "无"))
    return rows


def check_configs() -> list[dict]:
    """只读检测客户端配置是否指向当前真实路径。"""
    import sw_compat as C  # noqa: F401
    rows = []
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    targets = [
        ("WorkBuddy", Path(os.environ.get("WORKBUDDY_MCP_CONFIG", home / ".workbuddy" / "mcp.json"))),
        ("Claude Desktop", appdata / "Claude" / "claude_desktop_config.json"),
        ("Cursor", home / ".cursor" / "mcp.json"),
        ("Claude Code", home / ".claude.json"),
    ]
    want_cmd = str((BASE / ".venv" / "Scripts" / "python.exe").resolve())
    want_arg = str((BASE / "solidworks_mcp_server.py").resolve())
    for label, path in targets:
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:                        # noqa: BLE001
            rows.append(line("配置 " + label, False, f"解析失败: {exc}"))
            continue
        entry = (data.get("mcpServers") or {}).get("solidworks-2026-agent")
        if not entry:
            rows.append(line("配置 " + label, None, "未注册本服务"))
            continue
        cmd = str(entry.get("command", ""))
        arg = str((entry.get("args") or [""])[0])
        ok = Path(cmd).is_file() and Path(arg).is_file()
        rows.append(line("配置 " + label, ok,
                         ("有效" if ok else "路径已失效 -> 跑一次 auto_configure_clients.py --repair") +
                         f"\n      command={cmd}\n      args[0]={arg}"))
    return rows


def run_repair() -> list[dict]:
    rows = []
    try:
        import auto_configure_clients as A
        code = A.main(["--repair"])
        rows.append(line("自动修复客户端配置", code == 0, f"exit={code}"))
    except SystemExit as exc:
        rows.append(line("自动修复客户端配置", exc.code == 0, f"exit={exc.code}"))
    except Exception as exc:                            # noqa: BLE001
        rows.append(line("自动修复客户端配置", False, str(exc)))
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--repair", action="store_true")
    ap.add_argument("--launch", action="store_true")
    args = ap.parse_args(argv)

    all_rows: list[dict] = []
    all_rows.append(line("Python", True, f"{sys.version.split()[0]} @ {sys.executable}"))
    all_rows.append(line("系统", True, platform.platform()))
    all_rows += check_dependencies()
    all_rows += check_install()
    conn_rows, sw = check_connect(args.launch)
    all_rows += conn_rows
    all_rows += check_documents(sw)
    all_rows += check_configs()
    if args.repair:
        all_rows += run_repair()

    if args.json:
        print(json.dumps(all_rows, ensure_ascii=False, indent=2))
    else:
        print("=" * 78)
        print(" SolidWorks MCP 环境体检")
        print("=" * 78)
        for r in all_rows:
            mark = {True: "[OK]  ", False: "[FAIL]", None: "[--]  "}.get(r["ok"], "[?]   ")
            print(f"{mark} {r['check']}: {r['detail']}")
        fails = [r for r in all_rows if r["ok"] is False]
        print("-" * 78)
        if fails:
            print(f"发现 {len(fails)} 项问题。按上面提示修正；路径类问题可跑：")
            print(f"  {sys.executable} {BASE / 'auto_configure_clients.py'} --repair")
        else:
            print("全部通过。可以跑 selftest.py 做一次端到端验证。")

    hard = [r for r in all_rows if r["ok"] is False and
            any(k in r["check"] for k in ("win32com", "pythoncom", "mcp", "sw_compat", "COM 连接"))]
    return 1 if hard else 0


if __name__ == "__main__":
    raise SystemExit(main())
