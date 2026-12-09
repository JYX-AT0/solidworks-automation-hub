# SolidWorks MCP 部署包（跨设备 / 跨版本加固版）

本包提供 `solidworks-2026-agent` MCP 服务：通过 COM 驱动本机 SolidWorks，
支持「原生参数化建模（路线 B）」与「OpenCASCADE 生成 STEP 再导入（路线 A）」。

> 兼容范围：SolidWorks 2020 ~ 2026+，Windows 中文/英文界面，Python 3.10+。

---

## 1. 三步开跑

```bat
1_一键安装并自动配置.bat          :: 建 .venv、装依赖、写配置、跑连通性自检
2_一键试跑涡扇发动机演示.bat      :: （可选）跑一遍路线 A 全流程
```

装完必须在 MCP 客户端里启用本服务：

* **WorkBuddy**：连接器管理 → 自定义连接器 → 对 `solidworks-2026-agent` 点「信任」→ 重启客户端
* **Claude Desktop / Cursor / Claude Code / Gemini CLI**：配置已自动写入，重启即可
* 其它客户端：复制 `mcp_config.json` 里的 `mcpServers` 段

**WorkBuddy 用户注意**：信任前工具列表里看不到任何 `solidworks_*` 工具，这是正常的。

---

## 2. 换电脑 / 换 SolidWorks 版本 / 目录改名后怎么办

目录一旦搬家或改名，客户端里写死的绝对路径就失效，服务表现为「工具消失 / 连不上」。
本包提供了检测与自动修复：

```bat
:: 只体检，不改任何文件
.venv\Scripts\python.exe doctor.py

:: 体检 + 自动修复客户端里过期的绝对路径
.venv\Scripts\python.exe doctor.py --repair

:: 单独跑配置迁移（只改本服务那一条，其它 server 原样保留，写前自动 .bak）
.venv\Scripts\python.exe auto_configure_clients.py --status
.venv\Scripts\python.exe auto_configure_clients.py

:: 需要 solidworks_execute_com_snippet（任意 COM 片段）时，加 --allow-exec
.venv\Scripts\python.exe auto_configure_clients.py --allow-exec
```

`SW_MCP_ALLOW_EXEC` 的语义：**默认 0（禁用任意代码执行）**；加 `--allow-exec` 写 1。
之后每次重跑配置工具都会保留/校准这个值，不会被悄悄改回 0。

`doctor.py` 会逐项报告：Python/依赖、SLDWORKS.exe 位置、COM 连接、版本号、
part/assembly/drawing 模板解析结果、当前文档可用的接口、文档内真实基准面名、
各客户端配置是否指向正确路径。**换环境后请先跑它**。

### 换机器时不需要改代码的地方

这些都在 `sw_compat.py` 里自动探测，不再是写死的常量：

| 项目 | 探测顺序 |
|---|---|
| SolidWorks 可执行文件 | `SOLIDWORKS_EXE` 环境变量 → 注册表 `HKLM\SOFTWARE\SolidWorks\*` → Program Files 通配 → 各盘 `solidworks*/SOLIDWORKS/SLDWORKS.exe` |
| COM ProgID | `SldWorks.Application.36 … .20` → `SldWorks.Application` |
| 模板路径 | 显式参数 → 用户偏好（含 `~BLANK_PART_TEMPLATE.prtdot` 这种相对名）→ `SOLIDWORKS_TEMPLATES` 环境变量 → `ProgramData\SOLIDWORKS\*\templates` → `%APPDATA%\SolidWorks\*` → 安装目录 `data\templates` |
| 基准面名 | 从文档特征树里查真实名字（中/英/别名都能命中），不写死 `Front Plane` |
| 视图方向 | `*Front` 等名称 → 标准 view id 映射（传 -1 是无效的，旧版正是这么写的） |

---

## 3. 自检（真跑，不看语法）

```bat
.venv\Scripts\python.exe selftest.py        :: 端到端：建模→保存→装配→配合→截图→重开校验
.venv\Scripts\python.exe mcp_smoke.py       :: 协议层：stdio 握手 + tools/list + 调 doctor
```

`selftest.py` 覆盖 17 项检查，输出 `selftest_out/run_<时间戳>/`（含 PNG 证据）。
全绿才算真的可用。

---

## 4. 本次修复了什么（这些是跨版本最容易踩的坑）

| 症状 | 真实原因 | 现在怎么处理 |
|---|---|---|
| 工具全部消失 | 客户端里记录的绝对路径过期（目录改名） | `auto_configure_clients.py` 检测漂移并就地修复 |
| `NewDocument` 返回 None | 部分安装拒绝绝对模板路径 | 自动退回 `NewPart/NewAssembly/NewDrawing` |
| 拉伸/切除返回 None | 退出草图后未选中草图，SolidWorks 需要显式选择 | `close_sketch()` 统一退出并选中 |
| 插入组件失败 | `AddComponent5` 静默返回 None；`InsertImportedComponent` 在晚绑定下**必须传第 5 个 byref 出参**，4 参数会报「非选择性的参数」 | 4 接口依次回退 + 组件数复检，返回实际生效的方法名 |
| 配合全部报「过定义 / 位于固定的零部件之间」 | `InsertImportedComponent` 插入的组件默认**固定**；且旧版把 `align` 硬编码成 `2`(ANTI_ALIGNED) 会把零件翻到另一侧 | 插入后自动解除固定；`align` 默认 `closest`，可传 `aligned/anti_aligned` |
| 配合实体选不中 | 装配体里裸名字会解析到**装配体自身**的基准面 | 引用格式 `<特征>@<组件>@<装配体>`，`add_mate` 支持 `component1/component2` 精确指定 |
| 保存显示成功但文件没变 | `SaveAs` 覆盖「当前已打开的同一路径」不会真正落盘 | 走临时文件 + `copyfile` 替换 + 尺寸校验；返回 `overwrote_open_document` |
| 截图是线框 | `ShowShaded` 在 2026 的 typelib 里不存在 | 优先 `ViewDisplayShaded`，并自动隐藏基准面/草图 |
| 属性/方法混用报「找不到成员」 | 晚绑定下 `NewAssembly`、`GetModelDoc2` 是**属性**，再调用会报 MEMBERNOTFOUND | `sw_compat.value()` 统一判定 |
| CAM 插件报「检测到轻化零件」 | 组件以轻化方式加载 | `ResolveAllLightWeightComponents` + 文档级还原 |
| 插入组件忽然全失败（4 个接口都返回 None/2） | SolidWorks 会话级故障，只能换新进程 | 调 `solidworks_repair_session` 先诊断；确认可丢弃未保存文档后传 `allow_restart=True` 才会重启 |

---

## 5. 目录说明

```
solidworks_mcp_server.py     服务本体（26 个工具，含 solidworks_doctor）
sw_compat.py                 ★ 兼容层：所有跨设备/跨版本差异都收在这里
doctor.py                    环境体检 / 一键修复（不依赖 MCP）
selftest.py                  端到端自检
mcp_smoke.py                 协议层冒烟测试
auto_configure_clients.py    配置写入 + 漂移检测 + 迁移
build_aero_turbofan_engine.py 路线 A 演示（OpenCASCADE 多体 STEP）
mcp_config.json              自动生成的通用配置（路径按当前目录计算）
```

遇到问题先看 `logs/mcp_server.log`，再跑 `doctor.py`。
