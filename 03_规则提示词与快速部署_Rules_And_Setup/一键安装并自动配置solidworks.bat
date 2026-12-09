@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
set "TARGET_DIR=%~dp0..\02_MCP服务端_MCP_Servers\solidworks-2026-turnkey"
cd /d "%TARGET_DIR%"
if not exist "solidworks_mcp_server.py" (
    echo [ERROR] 没找到 solidworks_mcp_server.py: %TARGET_DIR%
    echo         请保持本脚本位于 "03_规则提示词与快速部署_Rules_And_Setup" 目录中。
    pause
    exit /b 1
)
echo ==========================================================
echo   SolidWorks MCP 安装 / 迁移 / 自检
echo ==========================================================
echo.

set "PY_CMD="
py -3.12 --version >nul 2>nul && set "PY_CMD=py -3.12"
if not defined PY_CMD (py -3.11 --version >nul 2>nul && set "PY_CMD=py -3.11")
if not defined PY_CMD (where python >nul 2>nul && set "PY_CMD=python")
if not defined PY_CMD (
    echo [提示] 未检测到 Python，尝试用 winget 安装 3.12 ...
    winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
    echo 安装完成后请重新双击本脚本。
    pause
    exit /b 1
)
echo [1/5] 解释器: %PY_CMD%

if not exist ".venv\Scripts\python.exe" (
    echo [2/5] 创建虚拟环境 .venv ...
    %PY_CMD% -m venv .venv
    if errorlevel 1 goto fail
) else (
    echo [2/5] 已有 .venv，跳过创建
)

echo [3/5] 安装依赖（优先清华镜像，失败回退官方源）...
".venv\Scripts\python.exe" -m pip install --upgrade pip -i https://pypi.tuna.tsinghua.edu.cn/simple >nul 2>nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 (
    echo [提示] 镜像源失败，改用官方源 ...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto fail
)

echo.
echo [4/5] 写入 / 修复 MCP 客户端配置 ...
echo       目录改过名也能自动把失效的绝对路径改回来
".venv\Scripts\python.exe" auto_configure_clients.py --allow-exec
if errorlevel 1 (
    echo [警告] 部分客户端配置写入失败，可稍后单独执行:
    echo        .venv\Scripts\python.exe auto_configure_clients.py --status
)

echo.
echo [5/5] 环境体检 ...
".venv\Scripts\python.exe" doctor.py
if errorlevel 1 (
    echo.
    echo [提示] 体检发现问题，常见两种:
    echo    1^) SolidWorks 没开  -- 先手动打开 SolidWorks 再重跑本脚本
    echo    2^) 客户端路径过期  -- 第 4 步已自动修复，重启客户端即可
)

echo.
echo ==========================================================
echo  下一步（建议按顺序做）
echo ==========================================================
echo   A. 端到端自检（真跑建模+装配+配合+截图）:
echo      .venv\Scripts\python.exe selftest.py
echo.
echo   B. 协议层自检（模拟客户端握手，列工具）:
echo      .venv\Scripts\python.exe mcp_smoke.py
echo.
echo   C. 路线 A 演示（OpenCASCADE 生成涡扇并导入）:
echo      .venv\Scripts\python.exe build_aero_turbofan_engine.py --backend occ --output-dir demo_output
echo.
echo   WorkBuddy 用户还需: 连接器管理 - 自定义连接器 - 对本服务点"信任" - 重启客户端
echo ==========================================================
pause
exit /b 0

:fail
echo.
echo [失败] 安装未完成，请按上面的报错处理后再运行。
pause
exit /b 1
