#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mcp_smoke.py — 协议层冒烟测试：真按 MCP stdio 协议握手并列出工具。

不依赖客户端，直接拉起服务进程发 JSON-RPC，验证：
  1) 进程能起来、不崩溃
  2) initialize 有响应
  3) tools/list 能返回工具清单（说明所有 @mcp.tool 注册成功）
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
PY = BASE / ".venv" / "Scripts" / "python.exe"
SRV = BASE / "solidworks_mcp_server.py"


def send(proc, payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False)
    proc.stdin.write(line + "\n")
    proc.stdin.flush()


def main() -> int:
    proc = subprocess.Popen([str(PY), str(SRV)], cwd=str(BASE),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace", bufsize=1)
    responses: dict = {}
    stderr_buf: list[str] = []

    def reader():
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and "id" in msg:
                responses[msg["id"]] = msg

    def err_reader():
        for line in proc.stderr:
            stderr_buf.append(line.rstrip())

    threading.Thread(target=reader, daemon=True).start()
    threading.Thread(target=err_reader, daemon=True).start()

    def wait(rid, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if rid in responses:
                return responses[rid]
            time.sleep(0.15)
        return None

    try:
        send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05",
                               "capabilities": {},
                               "clientInfo": {"name": "smoke", "version": "1.0"}}})
        init = wait(1)
        if not init:
            print("[FAIL] initialize 无响应")
            print("\n".join(stderr_buf[-15:]))
            return 1
        info = init.get("result", {}).get("serverInfo", {})
        print(f"[PASS] initialize -> {info.get('name')} {info.get('version', '')}")

        send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tl = wait(2)
        if not tl:
            print("[FAIL] tools/list 无响应")
            return 1
        tools = tl.get("result", {}).get("tools", [])
        print(f"[PASS] tools/list -> {len(tools)} 个工具")
        for t in tools:
            desc = (t.get("description") or "").splitlines()[0][:70]
            print(f"        - {t['name']}: {desc}")

        # 调一个不依赖 SolidWorks 的工具，确认调用链通
        send(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "solidworks_doctor", "arguments": {}}})
        dr = wait(3, timeout=180)
        ok = bool(dr and dr.get("result"))
        print(("[PASS] " if ok else "[FAIL] ") + "tools/call solidworks_doctor")
        if ok:
            content = dr["result"].get("content") or []
            text = content[0].get("text", "") if content else ""
            try:
                parsed = json.loads(text)
                print(f"        连接={parsed.get('connected')} rev={parsed.get('revision')} "
                      f"模板={len(parsed.get('templates') or {})}/3")
            except Exception:
                print("        " + text[:200])
        return 0 if ok else 1
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
