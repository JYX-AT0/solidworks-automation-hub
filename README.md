# SolidWorks Automation Hub

面向 AI Coding Agent（Claude Code、Cursor、Codex、Antigravity 等）的 **SolidWorks 2020–2026+ 全流程自动化工具集与技能矩阵**，整合了多路线 MCP 服务端（原生 COM / OpenCASCADE STEP / 文档锁加固 / PDF 与 DXF 逆向建模）、工程级 Agent Skills、实体交付门禁与实战约束规则。

> 如需 **AutoCAD、国产二维 CAD（中望/浩辰/BricsCAD）及无头 DXF/DWG 出图自动化**，请参见姊妹仓库：[cad-automation-hub](https://github.com/JYX-AT0/cad-automation-hub)。

---

## 核心特性

- **双路线三维建模（`solidworks-2026-turnkey`）**：原生参数化特征树（草图、拉伸/切除、旋转、圆角/倒角、阵列、装配体配合与三视图工程图）+ OpenCASCADE 多实体 STEP 导入管线，支持 SolidWorks 2020–2026+ 中英文环境自动适配。
- **工程可靠性加固（`solidworks-agent-mcp`）**：引入 `document_token` 文档绑定锁、SQLite 幂等操作日志、Feature Graph 事务编译与渐开线直齿圆柱齿轮生成，防止多文档场景误写入。
- **二维图纸逆向 3D（`solidworks-drawing-mcp` & `SolidPilot`）**：支持从工程图 PDF 提取矢量/标注证据构建 `DrawingSpec`，或从 DXF/DWG 工程图反推重建 3D SolidWorks 零件（含预编译 C# .NET 4.8 COM 执行桥）。
- **证据驱动技能与国标验收**：涵盖 `OmniSolidWorks-Skill`（多级装配、爆炸图、A2/A3 第一角投影与 OmniGB 验收）与 `solidworks-automation-skill`（5 大专项子技能 + CAD Studio 桌面工作台）。

---

## 目录结构

```text
solidworks-automation-hub/
├── README.md                                  # 项目总览、选型指南与快速开始
├── 01_Agent技能_Skills/                       # 【AI 技能层】建模规划、工程规范与多维验收 Skill
│   ├── 说明.md                                # 4 个 Skill 的定位、核心能力与入口说明
│   ├── OmniSolidWorks-Skill/                  # 证据驱动建模、多级装配、爆炸图与 OmniGB 工程图验收
│   ├── solidworks-automation-skill/           # SolidWorks 2026 全流程技能矩阵 + 5 大子技能 + CAD Studio
│   ├── solidworks-cad-agent/                  # 配合 solidworks-agent-mcp 使用的安全建模规范 Skill
│   └── solidworks-drawing-modeling/           # 配合 solidworks-drawing-mcp 使用的 PDF 识图还原 Skill
├── 02_MCP服务端_MCP_Servers/                  # 【执行服务层】供 AI 客户端接入的 MCP 服务程序
│   ├── 说明.md                                # 4 个 MCP 的架构差异、依赖隔离与功能对比
│   ├── solidworks-2026-turnkey/               # SW 2020–2026+ 双路线（原生 COM + OCCT STEP）MCP（26 工具）
│   ├── solidworks-agent-mcp/                  # 文档锁 + SQLite 幂等日志 + 中文特征树加固版 MCP
│   ├── solidworks-drawing-mcp/                # PDF 工程图矢量/文字取证 -> DrawingSpec -> SW 建模 MCP
│   └── SolidPilot-mcp-server-solidworks/      # Feature Graph IR 编译器 + C# COM 桥（47 工具，含 DXF/DWG 反推 3D）
└── 03_规则提示词与快速部署_Rules_And_Setup/   # 【规则与部署层】实机验证硬约束规则与一键部署脚本
    ├── 说明.md                                # 规则用法与各 MCP 独立虚拟环境配置指南
    ├── AI_PROMPT_AND_RULES.txt                # SolidWorks COM 建模防踩坑系统规则（可直接粘进 AI 客户端）
    └── 一键安装并自动配置solidworks.bat       # 一键为 solidworks-2026-turnkey 创建 .venv、写配置并体检
```

---

## 选型对照表

| 使用场景 | 推荐组合 |
| --- | --- |
| **快速跑通 SW 2020–2026+ 建模 / 装配 / 复杂曲面导入** | `02_MCP服务端_MCP_Servers/solidworks-2026-turnkey` + `03_规则提示词与快速部署_Rules_And_Setup/AI_PROMPT_AND_RULES.txt` |
| **严谨工程建模（防误改打开文档 / 中文特征树 / 渐开线齿轮 / 断点可查）** | `02_MCP服务端_MCP_Servers/solidworks-agent-mcp` + `01_Agent技能_Skills/solidworks-cad-agent` |
| **将二维 PDF 工程图还原为 SolidWorks 3D 零件** | `02_MCP服务端_MCP_Servers/solidworks-drawing-mcp` + `01_Agent技能_Skills/solidworks-drawing-modeling` |
| **将二维 DXF/DWG 图纸反推重建为 3D 零件 / 需要 C# COM 执行桥** | `02_MCP服务端_MCP_Servers/SolidPilot-mcp-server-solidworks`（47 工具 + 预编译 `SolidworksExecution.exe`） |
| **多级装配、爆炸视图、A2/A3 第一角工程图、BOM 与国标验收** | `01_Agent技能_Skills/OmniSolidWorks-Skill` |
| **真实螺纹孔、CNC 多圆角/倒角、GD&T 复合公差框或桌面工作台** | `01_Agent技能_Skills/solidworks-automation-skill`（含 `subskills/` 与 CAD Studio） |

---

## 快速开始

### 1. 克隆仓库

```powershell
git clone https://github.com/JYX-AT0/solidworks-automation-hub.git
cd solidworks-automation-hub
```

### 2. 一键部署（以 `solidworks-2026-turnkey` 为例）

1. 确保本机已安装 SolidWorks（Windows 平台）与 Python 3.11+。
2. 双击运行 `03_规则提示词与快速部署_Rules_And_Setup\一键安装并自动配置solidworks.bat`，脚本会自动：
   - 创建独立 `.venv` 并安装 `requirements.txt`；
   - 运行 `auto_configure_clients.py --allow-exec` 写入并校准客户端 MCP 配置；
   - 运行 `doctor.py` 检测 SolidWorks COM 连接、版本号、模板路径与基准面名称。
3. 如需启用 `solidworks-agent-mcp`、`solidworks-drawing-mcp` 或 `SolidPilot-mcp-server-solidworks`，请参考 [03_规则提示词与快速部署_Rules_And_Setup/说明.md](03_规则提示词与快速部署_Rules_And_Setup/说明.md) 为每个服务端创建独立 `.venv`。

### 3. 导入工程规则

建议将 `03_规则提示词与快速部署_Rules_And_Setup\AI_PROMPT_AND_RULES.txt` 添加至 AI 客户端的项目规则或系统提示词中，以约束基准面选择、切除偏移、装配配合引用及包围盒/截图双证据验收。

---

## 工程与构建说明

- **虚拟环境严格隔离**：不同服务端锁定的 `mcp` Python SDK 主版本不同（例如 `solidworks-agent-mcp` 锁定 `mcp>=1.27.1,<2`，而 `SolidPilot` 使用 `mcp>=2`），请勿共用同一个 `.venv`。
- **预编译 C# 执行桥**：`02_MCP服务端_MCP_Servers/SolidPilot-mcp-server-solidworks/execution/solidworks/SolidworksExecution/bin/Debug/` 下已包含预编译的 `SolidworksExecution.exe` 及互操作 DLL，开箱即用，无需强制安装 Visual Studio Build Tools；若需修改源码可自行用 MSBuild 重新编译。

---

## 上游项目与开源协议

本仓库整合了以下开源项目与派生模块，各子目录均保留原作者版权与许可证文件。**请注意 `SolidPilot-mcp-server-solidworks` 采用 AGPL-3.0 协议**，二次分发或网络服务部署时请遵守对应许可证要求：

| 子项目 | 上游来源 | 开源协议 |
| --- | --- | --- |
| `OmniSolidWorks-Skill` | `Haruhi764/OmniSolidWorks-Skill` (V1.0.0 / V1.0.1-RC1) | MIT License |
| `solidworks-automation-skill` | `wzyn20051216/solidworks-automation-skill` (v2.1.1) | MIT License |
| `solidworks-cad-agent` / `solidworks-drawing-modeling` | `Cai-aa/CAD-Agent-Hub` 配套技能适配 | MIT License |
| `solidworks-agent-mcp` / `solidworks-drawing-mcp` | `Cai-aa/CAD-Agent-Hub` (v0.6) 派生加固版 | MIT License |
| `SolidPilot-mcp-server-solidworks` | `eyfel/mcp-server-solidworks` | **AGPL-3.0 License** |
| `solidworks-2026-turnkey` | 本仓库维护（兼容 SW 2020–2026+ 双路线部署包） | MIT License |
