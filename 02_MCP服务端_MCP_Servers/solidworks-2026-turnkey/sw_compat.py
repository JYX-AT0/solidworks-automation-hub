# -*- coding: utf-8 -*-
"""
sw_compat.py — SolidWorks COM 兼容层（跨设备 / 跨版本 / 跨绑定方式）
=====================================================================
本模块存在的唯一目的：把"换台电脑、换个 SolidWorks 版本、换种 COM 绑定"就会
失效的写法，全部收敛成带探测 + 回退的单一入口。MCP server 只调用这里。

设计原则
--------
1. **不假设接口存在**。每个 SolidWorks 调用都走 capability probe + 候选链，
   成功的方法名会被记进 `CAPS`，后续调用优先复用（避免每步都试错）。
2. **不假设 UI 语言**。基准面名（Front Plane / 前视基准面 / Front）从文档实际
   特征树里查，不写死。
3. **不假设绑定方式**。SelectByID2 的 Callout 在晚绑定要 VT_DISPATCH 空变体，
   早绑定要 Python None；`EditRebuild3`、`GetFeatureCount` 这类成员在不同绑定下
   一会儿是属性一会儿是方法 —— 统一用 `value()` 兼容。
4. **不假设保存成功**。SaveAs 覆盖"当前已打开的同一路径"时 SolidWorks 会静默
   不落盘，必须走临时文件 + 尺寸/时间校验。
5. **失败要说人话**。所有回退链失败时抛 `CompatError`，带每一步的真实返回值。

已验证环境：SolidWorks 2026 (rev 34)，Windows 中文界面，pywin32 晚绑定 + 早绑定。
"""
from __future__ import annotations

import contextlib
import glob
import math
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

MM = 1e-3
M_TO_MM = 1e3

SW_DOC_PART = 1
SW_DOC_ASSEMBLY = 2
SW_DOC_DRAWING = 3

SW_END_BLIND = 0
SW_END_THROUGH_ALL = 1
SW_END_MID_PLANE = 6

SW_SAVE_SILENT = 1
SW_OPEN_SILENT = 1

MATE_COINCIDENT = 0
MATE_CONCENTRIC = 1
MATE_PARALLEL = 3
MATE_DISTANCE = 5
MATE_ANGLE = 6

ALIGN_CLOSEST = 0          # 默认用这个；ANTI_ALIGNED(2) 会把零件翻到另一侧
ALIGN_ALIGNED = 1
ALIGN_ANTI = 2

# 运行期能力缓存：{能力名: 可用的调用方式}
CAPS: Dict[str, str] = {}


class CompatError(RuntimeError):
    """回退链全部失败时抛出，message 里带每一步的真实结果。"""


# =============================================================================
# 0. 基础小工具
# =============================================================================
def _is_com_object(obj: Any) -> bool:
    """CDispatch / gen_py 包装对象：本身可调用，但可能只是属性的返回值。"""
    return hasattr(obj, "_oleobj_") or type(obj).__name__ in ("CDispatch", "PyIDispatch")


def value(obj: Any, name: str, *args):
    """读取在不同绑定下可能是属性、也可能是方法的成员。

    关键场景：晚绑定里 `sw.NewAssembly` 是**属性**，取到对象后如果再去调用它，
    会抛 DISP_E_MEMBERNOTFOUND("找不到成员")；而早绑定里必须当方法调用。
    """
    attr = getattr(obj, name)
    if args:
        return attr(*args) if callable(attr) else attr
    if callable(attr) and not _is_com_object(attr):
        try:
            return attr()
        except Exception:
            return attr
    return attr


def try_value(obj: Any, name: str, default=None, *args):
    try:
        return value(obj, name, *args)
    except Exception:
        return default


def _win32():
    import win32com.client as _w
    return _w


def _pythoncom():
    import pythoncom as _p
    return _p


def byref_long(w32, pycom, initial: int = 0):
    return w32.VARIANT(pycom.VT_BYREF | pycom.VT_I4, initial)


def is_early_bound(obj: Any) -> bool:
    """gen_py 生成的早绑定对象带 _oleobj_ 且类型名不是 CDispatch。"""
    return type(obj).__name__ not in ("CDispatch", "PyIDispatch") and hasattr(obj, "_oleobj_")


def empty_callout(w32, pycom):
    """晚绑定必须传 VT_DISPATCH 空变体，早绑定必须传 None。"""
    return w32.VARIANT(pycom.VT_DISPATCH, None)


def select_by_id(doc, w32, pycom, name: str, entity_type: str,
                 append: bool = False, mark: int = 0) -> bool:
    """SelectByID2 的绑定差异在这里吃掉。"""
    ext = doc.Extension
    candidates = []
    mode = CAPS.get("select_callout")
    if mode == "variant":
        candidates = [empty_callout(w32, pycom)]
    elif mode == "none":
        candidates = [None]
    else:
        candidates = [None, empty_callout(w32, pycom)]

    last_exc = None
    for callout in candidates:
        try:
            ok = ext.SelectByID2(name, entity_type, 0.0, 0.0, 0.0,
                                 bool(append), int(mark), callout, 0)
            if ok:
                CAPS["select_callout"] = "none" if callout is None else "variant"
            return bool(ok)
        except Exception as exc:      # 类型不匹配 -> 换另一种传法
            last_exc = exc
            continue
    if last_exc is not None and mode is None:
        raise last_exc
    return False


def select_object(obj: Any, append: bool = False) -> bool:
    """按对象直接选中（不依赖名字，最稳）。"""
    for meth in ("Select4", "Select2", "Select"):
        fn = getattr(obj, meth, None)
        if fn is None:
            continue
        try:
            if meth == "Select4":
                return bool(fn(bool(append), None))
            if meth == "Select2":
                return bool(fn(bool(append), 0))
            return bool(fn(bool(append)))
        except Exception:
            continue
    return False


# =============================================================================
# 1. 连接与安装位置探测
# =============================================================================
def _registry_solidworks_exes() -> List[Path]:
    """从注册表里找 SLDWORKS.exe（换版本/换盘符时最可靠）。"""
    if sys.platform != "win32":
        return []
    out: List[Path] = []
    try:
        import winreg
    except Exception:
        return out
    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\SolidWorks"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\SolidWorks"),
    ]
    for hive, root in keys:
        try:
            with winreg.OpenKey(hive, root) as k:
                for i in range(winreg.QueryInfoKey(k)[0]):
                    name = winreg.EnumKey(k, i)
                    if not name.upper().startswith("SOLIDWORKS 2"):
                        continue
                    for sub in ("Setup", ""):
                        path = os.path.join(root, name, sub) if sub else os.path.join(root, name)
                        try:
                            with winreg.OpenKey(hive, path) as s:
                                for val_name in ("SolidWorks Folder", "InstallDir", "Path"):
                                    try:
                                        folder, _ = winreg.QueryValueEx(s, val_name)
                                    except OSError:
                                        continue
                                    cand = Path(str(folder)) / "SLDWORKS.exe"
                                    if cand.is_file():
                                        out.append(cand)
                        except OSError:
                            continue
        except OSError:
            continue
    return out


def resolve_solidworks_exe() -> Optional[Path]:
    """按 环境变量 -> 注册表 -> 常见安装路径 顺序定位可执行文件。"""
    env = os.environ.get("SOLIDWORKS_EXE", "").strip()
    if env and Path(env).is_file():
        return Path(env)

    for cand in _registry_solidworks_exes():
        return cand

    roots = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    ]
    patterns = [
        r"SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe",
        r"SOLIDWORKS Corp\SOLIDWORKS *\SLDWORKS.exe",
        r"*SOLIDWORKS*\SLDWORKS.exe",
    ]
    for root in roots:
        if not root:
            continue
        for pat in patterns:
            hits = sorted(glob.glob(os.path.join(root, pat)))
            if hits:
                return Path(hits[-1])

    # 兜底：任何盘符根目录下 D:\solidworks20xx\SOLIDWORKS\SLDWORKS.exe 这种布局
    for drive in "CDEFGH":
        hits = sorted(glob.glob(f"{drive}:/solidworks*/SOLIDWORKS/SLDWORKS.exe"))
        if hits:
            return Path(hits[-1])
        hits = sorted(glob.glob(f"{drive}:/**/SLDWORKS.exe", recursive=False))
        if hits:
            return Path(hits[0])
    return None


def prog_ids() -> List[str]:
    """按 具体版本 -> 通用 顺序返回 ProgID，覆盖 2020~2026+。"""
    ids = [f"SldWorks.Application.{v}" for v in range(36, 19, -1)]
    ids.append("SldWorks.Application")
    return ids


def connect(launch_if_missing: bool = True, timeout_s: float = 120.0):
    """返回 (sw, win32com, pythoncom)。已运行则接管，未运行则拉起并等待注册。"""
    if sys.platform != "win32":
        raise CompatError("SolidWorks COM 自动化只能在 Windows 上运行。")
    import pythoncom          # noqa: F401
    import win32com.client as w32

    pythoncom.CoInitialize()
    errors: List[str] = []
    for pid in prog_ids():
        try:
            sw = w32.GetActiveObject(pid)
            CAPS["prog_id"] = pid
            with contextlib.suppress(Exception):
                sw.Visible = True
            return sw, w32, pythoncom
        except Exception as exc:
            errors.append(f"GetActiveObject({pid}): {exc}")

    exe = resolve_solidworks_exe()
    if exe is not None or True:
        # 即使已知文档说 GetActiveObject 失败，也先试 Dispatch（有的版本由它拉起进程）
        for pid in prog_ids():
            try:
                sw = w32.Dispatch(pid)
                CAPS["prog_id"] = pid
                with contextlib.suppress(Exception):
                    sw.Visible = True
                return sw, w32, pythoncom
            except Exception as exc:
                errors.append(f"Dispatch({pid}): {exc}")

    if launch_if_missing and exe is not None:
        try:
            import subprocess
            subprocess.Popen([str(exe)])
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                time.sleep(2.0)
                for pid in prog_ids():
                    try:
                        sw = w32.GetActiveObject(pid)
                        CAPS["prog_id"] = pid
                        with contextlib.suppress(Exception):
                            sw.Visible = True
                        return sw, w32, pythoncom
                    except Exception:
                        continue
        except Exception as exc:
            errors.append(f"launch({exe}): {exc}")

    raise CompatError(
        "无法连接或启动 SolidWorks。请确认：\n"
        "  1) SolidWorks 已安装且与 MCP 服务在同一权限级别（都用普通用户或都用管理员）；\n"
        "  2) 如需指定路径，设置环境变量 SOLIDWORKS_EXE；\n"
        "  3) 换版本后 ProgID 会变，本模块已自动遍历 .20~.36。\n"
        "探测到的 exe: %s\n最近错误:\n%s" % (exe, "\n".join(errors[-5:]))
    )


# =============================================================================
# 2. 模板解析（换版本 / 换安装目录 / 相对模板名）
# =============================================================================
_TEMPLATE_PREF = {"part": 8, "assembly": 9, "drawing": 10}
_TEMPLATE_EXT = {"part": ".prtdot", "assembly": ".asmdot", "drawing": ".drwdot"}
_TEMPLATE_FALLBACK_METHOD = {
    "part": "NewPart",
    "assembly": "NewAssembly",
    "drawing": "NewDrawing",
}


def _template_search_roots(sw) -> List[Path]:
    roots: List[Path] = []
    for env_name in ("SOLIDWORKS_TEMPLATES", "SW_TEMPLATES"):
        env = os.environ.get(env_name, "").strip()
        if env:
            roots.append(Path(env))
    try:
        base = Path(value(sw, "GetExecutablePath")).parent
        roots += [base / "data" / "templates", base / "templates"]
    except Exception:
        pass
    pd = os.environ.get("ProgramData", r"C:\ProgramData")
    roots += sorted(Path(p) for p in glob.glob(os.path.join(pd, "SOLIDWORKS", "*", "templates")))
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        roots += sorted(Path(p) for p in glob.glob(os.path.join(appdata, "SolidWorks", "*", "templates")))
    for pf in (os.environ.get("ProgramFiles", r"C:\Program Files"),):
        roots += sorted(Path(p) for p in glob.glob(os.path.join(pf, "SOLIDWORKS Corp", "*", "data", "templates")))
    return [r for r in roots if r.is_dir()]


def resolve_template(sw, doc_kind: str, explicit_path: str = "") -> str:
    """返回可用的模板绝对路径；找不到就返回空串（调用方改用 NewPart 等兜底）。"""
    kind = doc_kind.lower().strip()
    if kind not in _TEMPLATE_PREF:
        raise CompatError(f"未知文档类型: {doc_kind}")
    if explicit_path:
        p = Path(explicit_path).expanduser()
        if p.is_file():
            return str(p)
        raise CompatError(f"指定的模板不存在: {p}")

    ext = _TEMPLATE_EXT[kind]
    pref = ""
    with contextlib.suppress(Exception):
        pref = str(sw.GetUserPreferenceStringValue(_TEMPLATE_PREF[kind]) or "")
    if pref:
        cand = Path(pref)
        if cand.is_absolute() and cand.is_file():
            return str(cand)
        # SolidWorks 经常返回 "~BLANK_PART_TEMPLATE.prtdot" 这种相对名
        name = cand.name.lstrip("~")
        for root in _template_search_roots(sw):
            hit = root / name
            if hit.is_file():
                return str(hit)
            hits = sorted(root.rglob(name))
            if hits:
                return str(hits[0])

    for root in _template_search_roots(sw):
        hits = sorted(root.rglob(f"*{ext}"))
        if hits:
            preferred = [h for h in hits if h.name.lower().startswith(("gb_", "standard", "mm"))]
            return str((preferred or hits)[0])
    return ""


# =============================================================================
# 3. 新建 / 打开 / 保存
# =============================================================================
def new_document(sw, doc_kind: str = "part", template_path: str = ""):
    """NewDocument -> NewPart/NewAssembly/NewDrawing 双路兜底。

    实测：部分安装里 NewDocument(绝对模板路径) 会静默返回 None，而 NewPart() 正常。
    """
    kind = doc_kind.lower().strip()
    tpl = resolve_template(sw, kind, template_path)
    attempts: List[str] = []
    if tpl:
        try:
            doc = sw.NewDocument(tpl, 0, 0, 0)
            if doc is not None:
                CAPS["new_document"] = "NewDocument"
                # 统一返回 IDispatch 句柄：早绑定的 IModelDoc2 上没有 IAssemblyDoc 的成员
                return (try_value(sw, "ActiveDoc", None) or doc), tpl, "NewDocument"
            attempts.append("NewDocument -> None")
        except Exception as exc:
            attempts.append(f"NewDocument -> {exc}")
    else:
        attempts.append("NewDocument 跳过（未找到模板）")

    fallback = _TEMPLATE_FALLBACK_METHOD[kind]
    try:
        doc = value(sw, fallback)
        if doc is not None:
            CAPS["new_document"] = fallback
            return (try_value(sw, "ActiveDoc", None) or doc), tpl or "(默认模板)", fallback
        attempts.append(f"{fallback} -> None")
    except Exception as exc:
        attempts.append(f"{fallback} -> {exc}")

    raise CompatError("新建 %s 失败：\n  %s" % (kind, "\n  ".join(attempts)))


def open_document(sw, w32, pythoncom, path: Path, doc_type: int, disable_3d_interconnect: bool = True):
    path = Path(path).expanduser().resolve()   # 相对路径会让 OpenDoc6 返回 err=2
    if not path.is_file():
        raise CompatError(f"文件不存在: {path}")
    err = byref_long(w32, pythoncom, 0)
    warn = byref_long(w32, pythoncom, 0)
    kwargs = {}
    if disable_3d_interconnect:
        kwargs["Silent"] = True
    try:
        doc = sw.OpenDoc6(str(path), int(doc_type), SW_OPEN_SILENT, "", err, warn)
    except TypeError:
        doc = sw.OpenDoc6(str(path), int(doc_type), SW_OPEN_SILENT, "")
    if doc is None:
        raise CompatError(f"OpenDoc6 失败: {path} (err={try_value(err, 'value', '?')})")
    CAPS["open_document"] = "OpenDoc6"
    # 同上：统一成 IDispatch，保证 IAssemblyDoc 的成员可调用
    active = try_value(sw, "ActiveDoc", None)
    if active is not None and str(try_value(active, "GetPathName", "")).lower() == str(path).lower():
        return active
    return doc


def _doc_path(doc) -> str:
    return str(try_value(doc, "GetPathName", "") or "")


def save_document(doc, w32, pythoncom, out_path: Path, overwrite_guard: bool = True) -> Dict[str, Any]:
    """保存/导出。覆盖"当前已打开路径"时走临时文件 + 替换，并做物理校验。"""
    out_path = Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    same_file = overwrite_guard and _doc_path(doc).lower() == str(out_path).lower()

    target = out_path
    tmp_holder: Optional[Path] = None
    if same_file:
        tmp_holder = out_path.with_name(out_path.stem + f"__swtmp{out_path.suffix}")
        target = tmp_holder
        with contextlib.suppress(Exception):
            tmp_holder.unlink()      # 尽力清理，失败不影响后续覆盖写入

    before_mtime = out_path.stat().st_mtime if out_path.exists() else 0.0
    attempts: List[str] = []

    # 1) ModelDoc2.SaveAs3(name, version, options) —— 实测最稳
    for label, fn in (
        ("SaveAs3", lambda: doc.SaveAs3(str(target), 0, SW_SAVE_SILENT)),
        ("Extension.SaveAs3", lambda: doc.Extension.SaveAs3(
            str(target), 0, SW_SAVE_SILENT, None, None,
            byref_long(w32, pythoncom, 0), byref_long(w32, pythoncom, 0))),
        ("Extension.SaveAs", lambda: doc.Extension.SaveAs(
            str(target), 0, SW_SAVE_SILENT, None,
            byref_long(w32, pythoncom, 0), byref_long(w32, pythoncom, 0))),
    ):
        try:
            ok = fn()
        except Exception as exc:
            attempts.append(f"{label} -> {type(exc).__name__}: {exc}")
            continue
        produced = target if target.exists() else Path(str(target))
        if ok is not None and produced.exists() and produced.stat().st_size > 0:
            CAPS["save"] = label
            attempts.append(f"{label} -> ok")
            break
        attempts.append(f"{label} -> return={ok!r} exists={produced.exists()}")
    else:
        raise CompatError("保存失败，所有保存方式都未产出文件：\n  " + "\n  ".join(attempts))

    # 覆盖同名文件：临时文件替换回去（SaveAs 不会真的重写已打开的同名文件）
    if same_file and tmp_holder and tmp_holder.exists():
        # 用 copyfile 覆盖：不删除目标文件，规避只读/沙箱/占用导致的 move 失败
        shutil.copyfile(str(tmp_holder), str(out_path))
        with contextlib.suppress(Exception):
            tmp_holder.unlink()

    if not out_path.exists() or out_path.stat().st_size <= 0:
        raise CompatError(f"保存后文件不存在或为空: {out_path}\n  " + "\n  ".join(attempts))
    after_mtime = out_path.stat().st_mtime
    if before_mtime and after_mtime <= before_mtime and not same_file:
        # 不是致命错误，但要如实报告：时间戳没变说明可能写到别处了
        attempts.append("警告: 目标文件时间戳未更新，请确认路径未被占用")

    return {
        "saved": True,
        "file_path": str(out_path),
        "file_size_bytes": out_path.stat().st_size,
        "method": CAPS.get("save"),
        "overwrote_open_document": bool(same_file),
        "attempts": attempts,
    }


# =============================================================================
# 4. 特征树 / 基准面 / 草图
# =============================================================================
def get_documents(sw) -> List[Any]:
    """GetDocuments 在晚绑定里是属性、早绑定里是方法，且没有文档时返回 None。"""
    docs = try_value(sw, "GetDocuments", None)
    if docs is None:
        return []
    try:
        return list(docs)
    except TypeError:
        return []


def close_all(sw) -> int:
    """关闭全部文档（不提示保存），返回关闭数量。"""
    n = 0
    for doc in get_documents(sw):
        title = str(try_value(doc, "GetTitle", "") or "")
        try:
            sw.CloseDoc(title)
            n += 1
        except Exception:
            continue
    return n


def feature_count(doc) -> int:
    """FeatureManager.GetFeatureCount(True) 与 ModelDoc2.GetFeatureCount 都可能被用到。"""
    for owner, args in ((doc.FeatureManager, (True,)), (doc, ())):
        fn = getattr(owner, "GetFeatureCount", None)
        if fn is None:
            continue
        try:
            n = fn(*args) if callable(fn) else fn
            if n is not None:
                return int(n)
        except Exception:
            continue
    return 0


def iter_features(doc, max_count: Optional[int] = None) -> Iterable[Any]:
    """FeatureByPositionReverse 在 ModelDoc2 上是 0 基，从 0 开始才不会漏掉最新特征。"""
    n = feature_count(doc)
    limit = n if max_count is None else min(n, int(max_count))
    for i in range(limit):
        try:
            feat = doc.FeatureByPositionReverse(i)
        except Exception:
            break
        if feat is not None:
            yield feat


def feature_type(feat) -> str:
    return str(try_value(feat, "GetTypeName2", "") or "")


PLANE_KINDS = {
    "front": ("Front Plane", "前视基准面", "Front"),
    "top": ("Top Plane", "上视基准面", "Top"),
    "right": ("Right Plane", "右视基准面", "Right"),
}
_PLANE_TOKEN = {
    "front": ("前视", "front"),
    "top": ("上视", "top"),
    "right": ("右视", "right"),
}


def _plane_names_from_tree(doc) -> List[str]:
    names: List[str] = []
    for feat in iter_features(doc):
        if feature_type(feat) == "RefPlane":
            nm = str(try_value(feat, "Name", "") or "")
            if nm and nm not in names:
                names.append(nm)
    return names


def plane_name(doc, kind: str) -> Optional[str]:
    """在文档里找一个标准基准面的真实名字（中英文都不写死）。"""
    kind = kind.lower()
    names = _plane_names_from_tree(doc)
    for alias in PLANE_KINDS.get(kind, ()):
        if alias in names:
            return alias
    token = _PLANE_TOKEN.get(kind, (kind,))
    for nm in names:
        low = nm.lower()
        if any(t.lower() in low for t in token):
            return nm
    return None


def select_plane(doc, w32, pythoncom, kind: str) -> str:
    doc.ClearSelection2(True)
    nm = plane_name(doc, kind)
    for candidate in ([nm] if nm else []) + list(PLANE_KINDS.get(kind.lower(), ())):
        if candidate and select_by_id(doc, w32, pythoncom, candidate, "PLANE"):
            return candidate
    raise CompatError(
        "选不中标准基准面 '%s'。文档内实际基准面: %s" % (kind, _plane_names_from_tree(doc) or "无")
    )


def close_sketch(doc) -> Optional[str]:
    """退出草图，并把刚生成的草图显式选中 —— 不选中直接建特征会静默返回 None。"""
    doc.SketchManager.InsertSketch(True)
    latest = None
    for feat in iter_features(doc, max_count=4):
        if feature_type(feat) in ("ProfileFeature", "Sketch"):
            latest = feat
            break
    doc.ClearSelection2(True)
    if latest is not None:
        select_object(latest, append=False)
        return str(try_value(latest, "Name", "") or "")
    return None


def sketch_manager(doc):
    return doc.SketchManager


# =============================================================================
# 5. 拉伸 / 切除 / 旋转（参数顺序按版本派发）
# =============================================================================
def _extrude_call(fm, args23, reverse_ok=True):
    """FeatureExtrusion4/3/2 里挑一个能用的。"""
    for name, extra in (("FeatureExtrusion4", 0), ("FeatureExtrusion3", 0), ("FeatureExtrusion2", 0)):
        fn = getattr(fm, name, None)
        if fn is None:
            continue
        try:
            feat = fn(*args23)
            if feat is not None:
                CAPS["extrude"] = name
                return feat
        except Exception:
            continue
    return None


def extrude(doc, depth_mm: float, *, mode: str = "boss", end_cond: int = SW_END_BLIND,
            reverse: bool = False, draft_deg: float = 0.0, both: bool = False,
            merge: bool = True):
    """在已选中的草图/面上建凸台或切除。depth 单位 mm。"""
    fm = doc.FeatureManager
    d = float(depth_mm) * MM
    draft = math.radians(float(draft_deg))
    has_draft = abs(draft_deg) > 1e-6
    single = not both

    if mode.lower() == "cut":
        # FeatureCut4 共 27 个参数，最后一个是 OptimizeGeometry；Sd=False 才是双向
        args27 = (single, False, bool(reverse), end_cond, SW_END_THROUGH_ALL if both else 0,
                  d, d, has_draft, False, False, False, draft, 0.0,
                  False, False, False, False,
                  False, True, True, False, False, False,
                  0, 0.0, False, False)
        for name in ("FeatureCut4", "FeatureCut3"):
            fn = getattr(fm, name, None)
            if fn is None:
                continue
            try:
                feat = fn(*args27) if name == "FeatureCut4" else fn(*args27[:-1])
                if feat is not None:
                    CAPS["cut"] = name
                    return feat
            except Exception:
                continue
        return None

    args23 = (single, False, bool(reverse), end_cond, 0, d, d,
              has_draft, False, False, False, draft, 0.0,
              False, False, False, False,
              bool(merge), True, True, 0, 0.0, False)
    return _extrude_call(fm, args23)


def revolve(doc, angle_deg: float = 360.0, axis: str = "X", is_cut: bool = False):
    """FeatureRevolve2（20 参），失败时退回 FeatureRevolve。"""
    fm = doc.FeatureManager
    ang = math.radians(float(angle_deg))
    args20 = (True, not is_cut, False, bool(is_cut), False, False,
              0, 0, ang, 0.0,
              False, False, 0.0, 0.0, 0, 0.0, 0.0,
              True, True, True)
    for name in ("FeatureRevolve2", "FeatureRevolve"):
        fn = getattr(fm, name, None)
        if fn is None:
            continue
        try:
            feat = fn(*args20) if name == "FeatureRevolve2" else fn(
                True, not is_cut, False, bool(is_cut), False, False, ang, 0.0, False, True, True)
            if feat is not None:
                CAPS["revolve"] = name
                return feat
        except Exception:
            continue
    return None


def fillet(doc, radius_mm: float):
    fm = doc.FeatureManager
    r = float(radius_mm) * MM
    attempts = []
    for name, args in (
        ("FeatureFillet3", (195, r, 0.0, 0.0, 0, 0, 0, (), (), (), (), (), (), ())),
        ("FeatureFillet2", (True, r, 1, False, False, False, 0.0, 0.0, 0.0, 0.0, False, False)),
    ):
        fn = getattr(fm, name, None)
        if fn is None:
            continue
        try:
            feat = fn(*args)
            if feat is not None:
                CAPS["fillet"] = name
                return feat
        except Exception as exc:
            attempts.append(f"{name}: {exc}")
    raise CompatError("倒圆角失败（可能是半径超过几何允许值）：" + "; ".join(attempts))


def chamfer(doc, size_mm: float, angle_deg: float = 45.0):
    fm = doc.FeatureManager
    d = float(size_mm) * MM
    ang = math.radians(float(angle_deg))
    for name, args in (
        ("InsertFeatureChamfer", (4, 1, d, ang, 0.0, 0.0, 0.0, 0.0)),
        ("InsertFeatureChamfer", (1, 1, d, ang)),
    ):
        fn = getattr(fm, name, None)
        if fn is None:
            continue
        try:
            feat = fn(*args)
            if feat is not None:
                CAPS["chamfer"] = name
                return feat
        except Exception:
            continue
    raise CompatError("倒角失败（检查选择集与尺寸）。")


def circular_pattern(doc, count: int, total_angle_deg: float = 360.0, equal_spacing: bool = True):
    fm = doc.FeatureManager
    ang = math.radians(float(total_angle_deg))
    attempts = []
    for name, args in (
        ("FeatureCircularPattern4", (int(count), ang, False, "NULL", False, bool(equal_spacing), False)),
        ("FeatureCircularPattern3", (int(count), ang, False, "NULL", False, bool(equal_spacing))),
        ("FeatureCircularPattern2", (int(count), ang, False, "NULL", False)),
    ):
        fn = getattr(fm, name, None)
        if fn is None:
            continue
        try:
            feat = fn(*args)
            if feat is not None:
                CAPS["circular_pattern"] = name
                return feat
        except Exception as exc:
            attempts.append(f"{name}: {exc}")
    raise CompatError("圆周阵列失败：" + "; ".join(attempts))


# =============================================================================
# 6. 装配：插入组件 / 固定与浮动 / 配合
# =============================================================================
def solidworks_pid(sw) -> int:
    """取当前 SolidWorks 进程号（ISldWorks.GetProcessID）。"""
    try:
        return int(value(sw, "GetProcessID"))
    except Exception:
        return 0


def restart_solidworks(wait_s: float = 180.0, force: bool = True,
                       close_docs_first: bool = True):
    """重启 SolidWorks，用于修复"插入组件接口全部失效"这类会话级故障。

    ⚠️ 会丢弃未保存的文档：调用方必须先确认（close_docs_first 只尽量关文档，
    是否允许丢数据由上层决定）。返回 (sw, w32, pythoncom)。
    """
    import subprocess
    import time as _t

    sw, w32, pycom = connect()
    if close_docs_first:
        close_all(sw)
    pid = solidworks_pid(sw)
    killed = False
    try:
        args = ["taskkill", "/IM", "SLDWORKS.exe", "/F"] if force else ["taskkill", "/IM", "SLDWORKS.exe"]
        proc = subprocess.run(args, capture_output=True, timeout=60)
        killed = proc.returncode == 0
    except Exception:
        killed = False
    if not killed and pid:
        try:
            os.kill(pid, 9)
            killed = True
        except Exception:
            pass
    if not killed:
        raise CompatError("无法结束 SolidWorks 进程（可能被其他会话占用）。请手动关闭后重试。")

    # 等进程真正退出
    deadline = _t.monotonic() + 60
    while _t.monotonic() < deadline:
        if not solidworks_pid_alive():
            break
        _t.sleep(1.5)

    exe = resolve_solidworks_exe()
    if exe is None:
        raise CompatError("找不到 SLDWORKS.exe，无法自动重启。请设置 SOLIDWORKS_EXE。")
    subprocess.Popen([str(exe)])

    # 等 COM 注册（新进程启动后 ROT 才可用）
    deadline = _t.monotonic() + float(wait_s)
    last = None
    while _t.monotonic() < deadline:
        _t.sleep(3.0)
        for pid_str in prog_ids():
            try:
                app = w32.GetActiveObject(pid_str)
                CAPS["prog_id"] = pid_str
                CAPS["restarted"] = True
                with contextlib.suppress(Exception):
                    app.Visible = True
                return app, w32, pycom
            except Exception as exc:
                last = exc
    raise CompatError("SolidWorks 重启后 %.0fs 内仍未就绪：%s" % (wait_s, last))


def solidworks_pid_alive() -> bool:
    """用 tasklist 判断 SLDWORKS.exe 是否还在（不依赖 psutil）。"""
    import subprocess
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe", "/NH"],
                             capture_output=True, text=True, errors="replace", timeout=30)
        return "SLDWORKS.exe" in (out.stdout or "")
    except Exception:
        return False


def probe_component_insert(sw, w32, pycom, part_path: Optional[Path] = None,
                           keep_asm: bool = False) -> Dict[str, Any]:
    """用一个临时装配体验证"能否插入组件"，供 doctor / 修复前后对比使用。"""
    import tempfile
    tmpdir = Path(tempfile.mkdtemp(prefix="sw_probe_"))
    part = Path(part_path) if part_path else None
    created_part = False
    try:
        if part is None:
            doc, _, _ = new_document(sw, "part")
            sm = doc.SketchManager
            select_plane(doc, w32, pycom, "front")
            sm.InsertSketch(True)
            sm.CreateCenterRectangle(0, 0, 0, 0.01, 0.01, 0)
            close_sketch(doc)
            if extrude(doc, 20) is None:
                return {"ok": False, "reason": "探针零件建模失败"}
            part = tmpdir / "probe.SLDPRT"
            save_document(doc, w32, pycom, part)
            created_part = True
            sw.CloseDoc(str(value(doc, "GetTitle")))
        asm, _, _ = new_document(sw, "assembly")
        try:
            res = insert_component(asm, part)
            return {"ok": True, "method": res["method"]}
        except Exception as exc:                     # noqa: BLE001
            return {"ok": False, "reason": str(exc).splitlines()[-1][:200]}
        finally:
            if not keep_asm:
                with contextlib.suppress(Exception):
                    sw.CloseDoc(str(value(asm, "GetTitle")))
    finally:
        if not keep_asm:
            import shutil as _sh
            _sh.rmtree(tmpdir, ignore_errors=True)
        _ = created_part


def insert_component(asm_doc, part_path: Path, x_mm: float = 0.0, y_mm: float = 0.0,
                     z_mm: float = 0.0) -> Dict[str, Any]:
    """AddComponent5 -> InsertImportedComponent -> AddComponent4 -> AddComponent。

    实测：部分 SolidWorks 2026 安装里 AddComponent5 静默返回 None/False，而
    InsertImportedComponent 可用（且插进来的零件默认是"固定"状态）。
    """
    p = str(Path(part_path).resolve())
    if not Path(p).is_file():
        raise CompatError(f"零件文件不存在: {p}")
    x, y, z = x_mm * MM, y_mm * MM, z_mm * MM
    attempts: List[str] = []

    def _byref_dispatch():
        w32, pycom = _win32(), _pythoncom()
        return w32.VARIANT(pycom.VT_BYREF | pycom.VT_DISPATCH, None)

    def _imported(extra: bool):
        # 晚绑定下 4 参数会报"非选择性的参数"，必须补第 5 个 byref 出参
        if extra:
            return asm_doc.InsertImportedComponent(p, x, y, z, _byref_dispatch())
        return asm_doc.InsertImportedComponent(p, x, y, z)

    chain = [
        ("AddComponent5", lambda: asm_doc.AddComponent5(p, 0, "", False, "", x, y, z)),
        ("InsertImportedComponent(5)", lambda: _imported(True)),
        ("InsertImportedComponent(4)", lambda: _imported(False)),
        ("AddComponent4", lambda: asm_doc.AddComponent4(p, "", x, y, z)),
        ("AddComponent", lambda: asm_doc.AddComponent(p, x, y, z)),
    ]
    before = set(component_names(asm_doc))
    for name, fn in chain:
        try:
            res = fn()
        except Exception as exc:
            attempts.append(f"{name} -> {type(exc).__name__}: {exc}")
            # 有版本会在抛错的同时把组件插进去：用组件数复检，避免重复插入
            added = [n for n in component_names(asm_doc) if n not in before]
            if added:
                comp = _component_by_name(asm_doc, added[-1])
                if comp is not None:
                    CAPS["insert_component"] = name + "(raised-but-inserted)"
                    return {"component": comp, "method": name + "(raised-but-inserted)",
                            "attempts": attempts}
            continue
        comp = None
        if isinstance(res, tuple):
            status = res[0] if res else None
            comp = next((item for item in res if item is not None and hasattr(item, "Name2")), None)
            if comp is None and status not in (0, None, True):
                attempts.append(f"{name} -> status={status}")
        elif res is not None and hasattr(res, "Name2"):
            comp = res
        elif res is True:
            # 老接口只返回布尔，需要从组件列表里找最后一个
            comps = asm_doc.GetComponents(False) or ()
            comp = comps[-1] if comps else None
        added = [n for n in component_names(asm_doc) if n not in before]
        if added:
            # 以"新增的组件"为准：有些接口返回 None/False 但其实已经插入成功
            actual = _component_by_name(asm_doc, added[-1]) or comp
            if actual is not None:
                CAPS["insert_component"] = name
                return {"component": actual, "method": name,
                        "name": added[-1], "attempts": attempts}
        if comp is not None:
            CAPS["insert_component"] = name
            return {"component": comp, "method": name, "attempts": attempts}
        attempts.append(f"{name} -> {res!r}")

    raise CompatError(
        "插入组件失败（4 种接口都试过）：\n  " + "\n  ".join(attempts) +
        "\n提示：若 SolidWorks 会话此前已插入失败过，重启 SolidWorks 后重试成功率最高。"
    )


def _component_by_name(asm_doc, name: str):
    for c in (asm_doc.GetComponents(False) or ()):
        if str(try_value(c, "Name2", "")) == name:
            return c
    return None


def set_fixed(asm_doc, comp, fixed: bool) -> bool:
    """固定/浮动一个组件。InsertImportedComponent 插入的组件默认固定。"""
    asm_doc.ClearSelection2(True)
    if not select_object(comp, append=False):
        return False
    try:
        if fixed:
            asm_doc.FixComponent()
        else:
            asm_doc.UnfixComponent()
        CAPS["set_fixed"] = "FixComponent/UnfixComponent"
        return True
    except Exception:
        return False
    finally:
        asm_doc.ClearSelection2(True)


def component_names(asm_doc) -> List[str]:
    names = []
    for c in (asm_doc.GetComponents(False) or ()):
        nm = str(try_value(c, "Name2", "") or "")
        if nm:
            names.append(nm)
    return names


def asm_name(asm_doc) -> str:
    title = str(try_value(asm_doc, "GetTitle", "") or "")
    for suffix in (".SLDASM", ".sldasm", ".SLDPRT", ".sldprt"):
        if title.endswith(suffix):
            return title[: -len(suffix)]
    return title


def _entity_candidates(raw: str, asm: str, comp: str) -> List[str]:
    """按"具体 -> 模糊"给出候选引用串，去重保序。"""
    cands: List[str] = []
    if raw:
        # 指定了组件就**优先**用限定名：裸名字在装配体里会解析到装配体自身的基准面，
        # 导致配合建在了错误的实体上（曾表现为 AddMate5 返回 None）。
        if comp and asm:
            cands += [f"{raw}@{comp}@{asm}", f"{comp}@{asm}/{raw}",
                      f"{comp}/{raw}", f"{raw}@{comp}"]
            if asm:
                cands.append(f"{raw}@{asm}")
            cands.append(raw)
        elif asm:
            cands += [f"{raw}@{asm}", raw]
        else:
            cands.append(raw)
    out, seen = [], set()
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def resolve_entity(doc, w32, pythoncom, raw: str, entity_type: str,
                   asm: str = "", comp: str = "", append: bool = False) -> Optional[str]:
    """配合实体名的多格式解析。

    实测有效格式: 特征@组件@装配体（如 前视基准面@护木-1@狙击步枪装配体）
    其它候选: 装配体名/特征、特征@组件、裸名字（装配体自身的基准面）
    """
    for cand in _entity_candidates(raw, asm, comp):
        for typ in (entity_type, entity_type.upper(), entity_type.lower()):
            if select_by_id(doc, w32, pythoncom, cand, typ, append=append):
                return cand
    return None


def add_mate(doc, w32, pythoncom, e1: str, t1: str, e2: str, t2: str,
             mate_type: int = MATE_COINCIDENT, align: int = ALIGN_CLOSEST,
             distance_mm: float = 0.0, angle_deg: float = 0.0,
             asm: str = "", comp1: str = "", comp2: str = "") -> Dict[str, Any]:
    """加配合。先解析实体名（多格式），再按 15/14 参数两种签名创建。"""
    doc.ClearSelection2(True)
    r1 = resolve_entity(doc, w32, pythoncom, e1, t1, asm, comp1, append=False)
    r2 = resolve_entity(doc, w32, pythoncom, e2, t2, asm, comp2, append=True)

    if not r1 or not r2:
        doc.ClearSelection2(True)
        raise CompatError(
            "配合实体选不中：\n  实体1 %r -> %s\n  实体2 %r -> %s\n"
            "提示：装配体内引用格式为 特征名@组件名@装配体名；"
            "可调用 solidworks_doctor 查看文档内实际基准面名。" % (e1, r1, e2, r2)
        )

    picked = int(try_value(doc.SelectionManager, "GetSelectedObjectCount2", 0, -1) or 0)
    if picked < 2:
        doc.ClearSelection2(True)
        raise CompatError(
            "配合前选择集只有 %d 个实体（应为 2）。常因两个实体名解析到了同一个基准面。" % picked)

    d = float(distance_mm) * MM
    a = math.radians(float(angle_deg))
    attempts: List[str] = []
    for nargs in (15, 14):
        fn = getattr(doc, "AddMate5", None)
        if fn is None:
            break
        args = [mate_type, align, False, d, 0.0, 0.0, 1.0, 1.0, a, 0.0, 0.0,
                False, False, 0]
        if nargs == 15:
            args.append(byref_long(w32, pythoncom, 0))
        try:
            mate = fn(*args)
        except Exception as exc:
            attempts.append(f"AddMate5/{nargs} -> {type(exc).__name__}: {exc}")
            continue
        doc.ClearSelection2(True)
        if mate is not None:
            CAPS["add_mate"] = f"AddMate5/{nargs}"
            return {"created": True, "method": f"AddMate5/{nargs}",
                    "entity1": r1, "entity2": r2, "attempts": attempts}
        attempts.append(f"AddMate5/{nargs} -> None")

    fn3 = getattr(doc, "AddMate3", None)
    if fn3 is not None:
        try:
            mate = fn3(mate_type, align, False, d, a, False, False)
            doc.ClearSelection2(True)
            if mate is not None:
                CAPS["add_mate"] = "AddMate3"
                return {"created": True, "method": "AddMate3",
                        "entity1": r1, "entity2": r2, "attempts": attempts}
        except Exception as exc:
            attempts.append(f"AddMate3 -> {exc}")

    doc.ClearSelection2(True)
    raise CompatError("建配合失败：\n  " + "\n  ".join(attempts))


# =============================================================================
# 7. 视图 / 截图 / 包围盒
# =============================================================================
VIEW_IDS = {
    "*Front": 1, "*Back": 2, "*Left": 3, "*Right": 4,
    "*Top": 5, "*Bottom": 6, "*Isometric": 7, "*Dimetric": 8, "*Trimetric": 9,
}
_VIEW_ALIAS = {
    "front": "*Front", "前视": "*Front", "back": "*Back", "后视": "*Back",
    "left": "*Left", "左视": "*Left", "right": "*Right", "右视": "*Right",
    "top": "*Top", "上视": "*Top", "bottom": "*Bottom", "下视": "*Bottom",
    "iso": "*Isometric", "isometric": "*Isometric", "等轴测": "*Isometric",
    "dimetric": "*Dimetric", "trimetric": "*Trimetric",
}


def normalize_view(view_name: str) -> Tuple[str, int]:
    raw = (view_name or "*Isometric").strip()
    key = raw.lower().lstrip("*")
    name = _VIEW_ALIAS.get(key, raw if raw.startswith("*") else "*" + raw)
    return name, VIEW_IDS.get(name, 7)


def shaded(doc) -> str:
    """着色显示。ShowShaded 在 2026 的 typelib 里不存在，只有 ViewDisplayShaded。"""
    for meth in ("ViewDisplayShaded", "ShowShaded"):
        fn = getattr(doc, meth, None)
        if fn is None:
            continue
        try:
            fn()
            CAPS["shaded"] = meth
            return meth
        except Exception:
            continue
    return ""


def show_view(doc, view_name: str) -> str:
    name, vid = normalize_view(view_name)
    try:
        doc.ShowNamedView2(name, vid)
    except Exception:
        with contextlib.suppress(Exception):
            doc.ShowNamedView2(name, 0)
    with contextlib.suppress(Exception):
        doc.ViewZoomtofit2()
    return name


def hide_ref_geometry(doc) -> Dict[str, int]:
    """隐藏基准面/草图/原点，截图和交付时才干净。"""
    hidden = {"planes": 0, "sketches": 0}
    cur = {"planes": 0, "sketches": 0}
    for feat in iter_features(doc):
        t = feature_type(feat)
        if t == "RefPlane":
            if select_object(feat, append=True):
                cur["planes"] += 1
        elif t in ("ProfileFeature", "Sketch"):
            with contextlib.suppress(Exception):
                feat.Select2(True, 0)
                cur["sketches"] += 1
    for fn_name, key in (("BlankRefGeom", "planes"), ("BlankSketch", "sketches")):
        with contextlib.suppress(Exception):
            getattr(doc, fn_name)()
            hidden[key] = cur[key]
    doc.ClearSelection2(True)
    return hidden


def capture_png(doc, view_name: str = "*Isometric", width: int = 1600,
                height: int = 900, save_path: Optional[Path] = None) -> Tuple[bytes, Path]:
    """着色 + 正确视图 ID + BMP->PNG。"""
    shaded(doc)
    show_view(doc, view_name)
    tmpdir = tempfile.mkdtemp(prefix="sw_shot_")
    bmp = Path(tmpdir) / "shot.bmp"
    ok = False
    with contextlib.suppress(Exception):
        ok = bool(doc.SaveBMP(str(bmp), int(width), int(height)))
    if not ok or not bmp.exists():
        raise CompatError(f"SaveBMP 失败（视图 {view_name}）。")
    from PIL import Image as PILImage  # noqa: WPS433
    out = Path(save_path).resolve() if save_path else Path(tmpdir) / "shot.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    with PILImage.open(bmp) as im:
        im.convert("RGB").save(out, format="PNG", optimize=True)
    data = out.read_bytes()
    shutil.rmtree(tmpdir, ignore_errors=True)
    return data, out


def bounding_box_mm(doc) -> Dict[str, Any]:
    """零件/装配体通吃的包围盒（装配体没有 GetPartBox）。"""
    doc_type = int(try_value(doc, "GetType", 0) or 0)
    box = None
    if doc_type == SW_DOC_ASSEMBLY:
        for name, args in (("GetBox", (0,)), ("GetBox", ())):
            fn = getattr(doc, name, None)
            if fn is None:
                continue
            with contextlib.suppress(Exception):
                box = fn(*args)
                if box:
                    break
        if not box:
            # 退而求其次：把每个组件里的实体盒取并集
            lo = [1e18] * 3
            hi = [-1e18] * 3
            for comp in (doc.GetComponents(False) or ()):
                model = None
                with contextlib.suppress(Exception):
                    model = try_value(comp, "GetModelDoc2", None)
                if model is None:
                    continue
                for body in (model.GetBodies2(0, False) or ()):
                    b = body.GetBodyBox()
                    for i in range(3):
                        lo[i] = min(lo[i], b[i])
                        hi[i] = max(hi[i], b[i + 3])
            if lo[0] < 1e17:
                box = lo + hi
    else:
        for name, args in (("GetPartBox", (True,)), ("GetPartBox", ())):
            fn = getattr(doc, name, None)
            if fn is None:
                continue
            with contextlib.suppress(Exception):
                box = fn(*args)
                if box:
                    break
    if not box or len(box) != 6:
        raise CompatError("无法计算包围盒（文档里可能没有实体）。")
    return {
        "size_mm": [round((box[3 + i] - box[i]) * M_TO_MM, 2) for i in range(3)],
        "min_mm": [round(box[i] * M_TO_MM, 2) for i in range(3)],
        "max_mm": [round(box[3 + i] * M_TO_MM, 2) for i in range(3)],
    }


# =============================================================================
# 8. 能力探测（doctor 用）
# =============================================================================
def probe_capabilities(sw, doc=None) -> Dict[str, Any]:
    """报告本机实际可用的接口，便于换设备后快速定位差异。"""
    out: Dict[str, Any] = {
        "sw_exe": str(resolve_solidworks_exe() or ""),
        "prog_id": CAPS.get("prog_id", ""),
        "revision": str(try_value(sw, "RevisionNumber", "")),
        "python": sys.executable,
    }
    tpl = {}
    for kind in ("part", "assembly", "drawing"):
        with contextlib.suppress(Exception):
            tpl[kind] = resolve_template(sw, kind)
    out["templates"] = tpl

    if doc is None:
        with contextlib.suppress(Exception):
            doc = sw.ActiveDoc
    if doc is None:
        out["note"] = "没有打开的文档，接口探测只能覆盖应用级"
        return out

    fm = doc.FeatureManager
    out["api"] = {
        "ModelDoc2.SaveAs3": hasattr(doc, "SaveAs3"),
        "Extension.SaveAs3": hasattr(doc.Extension, "SaveAs3"),
        "ViewDisplayShaded": hasattr(doc, "ViewDisplayShaded"),
        "FeatureExtrusion3": hasattr(fm, "FeatureExtrusion3"),
        "FeatureExtrusion4": hasattr(fm, "FeatureExtrusion4"),
        "FeatureCut4": hasattr(fm, "FeatureCut4"),
        "FeatureRevolve2": hasattr(fm, "FeatureRevolve2"),
        "AddComponent5": hasattr(doc, "AddComponent5"),
        "InsertImportedComponent": hasattr(doc, "InsertImportedComponent"),
        "AddMate5": hasattr(doc, "AddMate5"),
        "UnfixComponent": hasattr(doc, "UnfixComponent"),
        "GetPartBox": hasattr(doc, "GetPartBox"),
    }
    out["planes_in_doc"] = _plane_names_from_tree(doc)
    out["capabilities_used"] = dict(CAPS)
    return out
