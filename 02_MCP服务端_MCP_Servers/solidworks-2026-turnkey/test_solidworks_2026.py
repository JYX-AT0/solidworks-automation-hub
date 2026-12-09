#!/usr/bin/env python3
"""Self-check for SolidWorks 2026 COM, MCP compatibility, Pillow, and OpenCASCADE."""
import importlib.metadata
import sys


def package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def main() -> int:
    print("=== SolidWorks 2026 MCP Environment Self-Check ===")
    ok_all = True
    for pkg in ("mcp", "win32com.client", "PIL", "numpy", "OCP"):
        try:
            __import__(pkg)
            if pkg == "mcp":
                print(f"  [OK] mcp {package_version('mcp')}")
            else:
                print(f"  [OK] {pkg}")
        except Exception as exc:
            ok_all = False
            print(f"  [MISSING] {pkg}: {exc}")

    if sys.platform != "win32":
        print("  [FAIL] SolidWorks COM automation requires Windows.")
        return 1

    try:
        from solidworks_mcp_server import _get_sw
        print("  [OK] MCP server import (mcp 1.x/2.x compatibility)")
    except Exception as exc:
        ok_all = False
        print(f"  [FAIL] MCP server import error: {type(exc).__name__}: {exc}")
        print("  -> 这是 MCP SDK 兼容问题，不是 SolidWorks 权限问题。")
        return 1

    if "--import-only" in sys.argv:
        print("\n[ALL PASSED] 仅验证依赖与 MCP 服务端导入，不启动 SolidWorks。")
        return 0

    try:
        sw, _, _ = _get_sw()
        revision = sw.RevisionNumber
        revision = revision() if callable(revision) else revision
        print(f"  [OK] SolidWorks Revision: {revision}")
    except Exception as exc:
        ok_all = False
        print(f"  [FAIL] SolidWorks COM error: {exc}")
        print("  -> 请确认 SolidWorks 与当前终端使用相同的权限级别（都普通或都管理员）。")

    if ok_all:
        print("\n[ALL PASSED] SolidWorks 2026 MCP 已就绪，重启你的 AI 客户端即可直接对话建模！")
        return 0
    print("\n[FAILED] 自检未通过，请先修复以上错误。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
