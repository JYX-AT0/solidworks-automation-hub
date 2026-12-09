#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto_configure_clients.py — MCP 客户端注册 / 迁移 / 自修复
=========================================================
解决的真实问题：整个目录被改名或搬家后，客户端里记录的绝对路径就失效了，
服务表现为"连不上/工具消失"，而原脚本只会重新写入自己算出来的路径，
不会去修客户端里那份过期配置。

能力
----
1. 生成/刷新本地 `mcp_config.json`（路径永远按当前实际位置计算）。
2. 扫描已装客户端（WorkBuddy / Claude Desktop / Claude Code / Cursor / Windsurf /
   Gemini CLI / Antigravity），检测本服务的条目是否**漂移**并就地修复。
3. 只改本服务那一条，其它 server 原样保留；写前备份 `.bak`。
4. `--status` 只报告不写盘；`--python` 可指定解释器；`--keep-env` 保留原有 env。
5. 解释器优先级：--python > .venv > 当前解释器 > py launcher。

用法
----
    python auto_configure_clients.py                 # 配置所有检测到的客户端
    python auto_configure_clients.py --status        # 只看漂移，不改文件
    python auto_configure_clients.py --repair        # 同默认，但强制改写所有条目
    python auto_configure_clients.py --client-config path/to/x.json
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

SERVER_NAME = "solidworks-2026-agent"


# --------------------------------------------------------------------- 基础
def write_json_atomic(target: Path, data: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"拒绝覆盖无法解析的配置 {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"配置不是 JSON 对象: {path}")
    return data


# --------------------------------------------------------------------- 选解释器
def pick_python(base: Path, override: str = "") -> Path:
    """找一个**确实带 pywin32** 的解释器；客户端 command 必须指向它。"""
    cands = []
    if override:
        cands.append(Path(override).expanduser())
    for rel in (".venv/Scripts/python.exe", ".venv/bin/python", "venv/Scripts/python.exe"):
        cands.append(base / rel)
    cands.append(Path(sys.executable))
    for cand in cands:
        if cand.is_file():
            try:
                out = subprocess.run([str(cand), "-c", "import win32com.client"],
                                     capture_output=True, timeout=25)
                if out.returncode == 0:
                    return cand.resolve()
            except Exception:
                continue
    # 最后兜底：仍然返回当前解释器，让 doctor 去报告缺依赖
    return Path(sys.executable).resolve()


def build_entry(base: Path, python_exe: Path, keep_env: dict | None = None,
                allow_exec: bool = False) -> dict:
    env = {"SW_MCP_ALLOW_EXEC": "1" if allow_exec else "0"}
    if keep_env:
        env.update({k: v for k, v in keep_env.items() if isinstance(k, str)})
        if allow_exec:
            env["SW_MCP_ALLOW_EXEC"] = "1"      # 显式要求开启时覆盖旧值
    return {
        "command": str(python_exe),
        "args": [str((base / "solidworks_mcp_server.py").resolve())],
        "env": env,
    }


def entry_drift(existing: dict, desired: dict) -> list[str]:
    """返回差异描述；空列表代表完全一致。"""
    drift = []
    if os.path.normcase(str(existing.get("command", ""))) != os.path.normcase(desired["command"]):
        drift.append("command: %r -> %r" % (existing.get("command"), desired["command"]))
    old_args = existing.get("args") or []
    if not old_args or os.path.normcase(str(old_args[0])) != os.path.normcase(desired["args"][0]):
        drift.append("args[0]: %r -> %r" % (old_args[:1], desired["args"][0]))
    return drift


# --------------------------------------------------------------------- 客户端列表
def client_candidates() -> list[tuple[str, Path]]:
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    out = [
        ("WorkBuddy", Path(os.environ.get("WORKBUDDY_MCP_CONFIG", home / ".workbuddy" / "mcp.json"))),
        ("Claude Desktop", appdata / "Claude" / "claude_desktop_config.json"),
        ("Claude Code", home / ".claude.json"),
        ("Cursor", home / ".cursor" / "mcp.json"),
        ("Windsurf", home / ".codeium" / "windsurf" / "mcp_config.json"),
        ("Gemini CLI", home / ".gemini" / "settings.json"),
        ("Antigravity", home / ".gemini" / "antigravity" / "mcp_config.json"),
        ("VS Code (Copilot MCP)", appdata / "Code" / "User" / "mcp.json"),
        ("Trae", local / "Trae" / "User" / "mcp.json"),
    ]
    return out


def process_config(label: str, path: Path, entry: dict, *, status_only: bool,
                   force: bool) -> tuple[str, str]:
    """返回 (状态, 说明)。状态: OK / DRIFT_FIXED / UP_TO_DATE / SKIPPED / DRIFT / ERROR"""
    try:
        if not path.exists():
            return "SKIPPED", "配置不存在"
        data = read_json(path)
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            servers = data.setdefault("mcpServers", {})
        existing = servers.get(SERVER_NAME)
        if existing is None:
            if status_only:
                return "SKIPPED", "未注册本服务"
            servers[SERVER_NAME] = entry
            write_json_atomic(path, data)
            return "OK", "新注册"
        drift = entry_drift(existing, entry)
        want_exec = (entry.get("env") or {}).get("SW_MCP_ALLOW_EXEC")
        have_exec = (existing.get("env") or {}).get("SW_MCP_ALLOW_EXEC")
        if want_exec == "1" and have_exec != "1":
            drift.append("env.SW_MCP_ALLOW_EXEC: %r -> '1'" % have_exec)
        if any(d.startswith(("command:", "args[0]:")) for d in drift):
            drift.append("--path-drift")
        if not drift and not force:
            return "UP_TO_DATE", "一致"
        if status_only:
            return "DRIFT", "; ".join(drift)
        keep_env = existing.get("env") if isinstance(existing.get("env"), dict) else None
        merged = dict(entry)
        if keep_env:
            merged["env"] = {**entry["env"], **keep_env}
            if want_exec == "1":
                merged["env"]["SW_MCP_ALLOW_EXEC"] = "1"
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
        servers[SERVER_NAME] = merged
        write_json_atomic(path, data)
        return "DRIFT_FIXED", "; ".join(drift) or "强制刷新"
    except Exception as exc:                      # noqa: BLE001
        return "ERROR", str(exc)


# --------------------------------------------------------------------- main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="注册/修复 SolidWorks MCP 到各客户端")
    ap.add_argument("--client-config", action="append", default=[], metavar="JSON_PATH",
                    help="额外合并到任意标准 mcpServers JSON，可重复")
    ap.add_argument("--python", default="", help="指定 python.exe（默认自动挑带 pywin32 的）")
    ap.add_argument("--status", action="store_true", help="只检测漂移，不写盘")
    ap.add_argument("--repair", action="store_true", help="强制刷新本服务条目")
    ap.add_argument("--no-local", action="store_true", help="不写本地 mcp_config.json")
    ap.add_argument("--allow-exec", action="store_true",
                    help="把 env.SW_MCP_ALLOW_EXEC 设为 1（启用 solidworks_execute_com_snippet）")
    args = ap.parse_args(argv)

    base = Path(__file__).resolve().parent
    server_py = base / "solidworks_mcp_server.py"
    if not server_py.is_file():
        print(f"[FATAL] 找不到服务入口: {server_py}")
        return 2
    python_exe = pick_python(base, args.python)
    entry = build_entry(base, python_exe, allow_exec=args.allow_exec)

    print(f"服务目录 : {base}")
    print(f"入口脚本 : {server_py}")
    print(f"解释器   : {python_exe}")
    print(f"执行权限 : SW_MCP_ALLOW_EXEC={'1 (已开启)' if args.allow_exec else '0 (默认关闭)'}")
    if not (base / "sw_compat.py").is_file():
        print("[WARN] 缺少 sw_compat.py，服务会退化为旧版行为")

    if not args.status and not args.no_local:
        write_json_atomic(base / "mcp_config.json", {"mcpServers": {SERVER_NAME: entry}})
        print(f"[OK] 本地配置: {base / 'mcp_config.json'}")

    targets = client_candidates()
    seen = set()
    rows = []
    for label, path in targets:
        key = str(path.absolute()).lower()
        if key in seen:
            continue
        seen.add(key)
        if not path.exists():
            continue          # 未安装的客户端直接跳过，不制造空文件
        rows.append((label, path))
    for raw in args.client_config:
        p = Path(raw).expanduser()
        if str(p.absolute()).lower() in seen:
            continue
        if not p.exists():
            print(f"[WARN] 指定配置不存在，已跳过: {p}")
            continue
        rows.append(("Custom", p))

    if not rows:
        print("[INFO] 没检测到已安装的 MCP 客户端。可手动复制 mcp_config.json。")
        return 0

    worst = 0
    for label, path in rows:
        status, msg = process_config(label, path, entry, status_only=args.status,
                                     force=args.repair)
        icon = {"OK": "[OK]", "DRIFT_FIXED": "[FIXED]", "UP_TO_DATE": "[=]",
                "SKIPPED": "[skip]", "DRIFT": "[DRIFT]", "ERROR": "[ERROR]"}.get(status, "[?]")
        print(f"{icon:9s} {label:22s} {path}")
        if msg:
            print(f"          {msg}")
        if status == "ERROR":
            worst = 1
        if status in ("DRIFT", "DRIFT_FIXED") and "--path-drift" in (msg or ""):
            print("          -> 目录搬家/改名导致路径过期，已按当前位置修正")

    if args.status:
        print("\n[提示] 这是只读检测。确认无误后去掉 --status 再跑一次即可写盘。")
    elif any("WorkBuddy" in label for label, _ in rows):
        print("\n[WorkBuddy] 打开 连接器管理 -> 自定义连接器，对 "
              f"`{SERVER_NAME}` 点“信任”，然后重启客户端。")
    return worst


if __name__ == "__main__":
    raise SystemExit(main())
