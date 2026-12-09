# [SW_MCP_OCP8_FIX_V2]
#!/usr/bin/env python3
"""
SolidWorks 2026 MCP Server v2 (Route A: B-Rep/STEP + Route B: Native Parametric)
================================================================================
Model Context Protocol (MCP) server for SolidWorks 2026
(also compatible with 2020-2025) on Windows via COM (`pywin32`) + `FastMCP`.

Key Capabilities:
  - Anti-Popup Silent Guard: Disables interactive dimension popups and optionally
    disables 3D Interconnect during STEP imports so COM calls never hang.
  - Visual Feedback Loop: Captures viewport screenshots, converts BMP -> PNG via
    Pillow, and returns native MCP Image payloads so multimodal Agents can inspect
    and self-correct their 3D models.
  - Route A (Complex Multi-Body / Surface CAD): Silent OpenCASCADE STEP pipeline,
    B-Rep import, solid/surface body audit, bounding box, mass properties.
  - Route B (Native Parametric Modeling): Standard & face-based sketches (circle,
    rectangle, polygon, arbitrary polyline), boss/cut extrude, revolve (full or
    cutaway angle), fillet/chamfer, circular pattern, intelligent face/edge
    selection by normal vector or ray (no brittle coordinate guessing), dimension
    editing, assembly insertion & mates, and automatic 3-view + isometric drawing.

Install (Windows):
    pip install mcp pywin32 pillow numpy cadquery-ocp
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
import sw_compat as C          # 跨设备/跨版本兼容层

import logging
from pathlib import Path as _LogPath

_LOG_DIR = _LogPath(__file__).resolve().parent / "logs"
_LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    filename=str(_LOG_DIR / "mcp_server.log"),
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    encoding="utf-8",
)
logger = logging.getLogger("solidworks_mcp")

# --- MCP SDK 兼容导入（1.x / 2.x / 不同分发渠道） ---------------------------
_sdk_errors = []
try:
    from mcp.server.fastmcp import FastMCP, Image          # mcp 1.x 标准路径
except Exception as _exc1:                                  # noqa: BLE001
    _sdk_errors.append("mcp.server.fastmcp: %s" % _exc1)
    try:
        from mcp.server.mcpserver import MCPServer as FastMCP, Image   # mcp 2.x 改名
    except Exception as _exc2:                              # noqa: BLE001
        _sdk_errors.append("mcp.server.mcpserver: %s" % _exc2)
        try:
            from mcp.server.fastmcp.server import FastMCP   # 部分 1.x 内部布局
            try:
                from mcp.server.fastmcp import Image
            except Exception:
                from mcp.server.fastmcp.utilities.types import Image
        except Exception as _exc3:                          # noqa: BLE001
            _sdk_errors.append("mcp.server.fastmcp.server: %s" % _exc3)
            raise ImportError(
                "无法导入 MCP SDK，请执行: pip install -U \"mcp>=1.2,<3\"\n"
                "已尝试:\n  " + "\n  ".join(_sdk_errors)
            )

mcp = FastMCP("solidworks-2026-agent")

# SolidWorks COM constants
SW_DOC_PART = 1
SW_DOC_ASSEMBLY = 2
SW_DOC_DRAWING = 3
SW_OPEN_SILENT = 1
SW_SAVE_SILENT = 1
SW_MM_TO_M = 1e-3
SW_M_TO_MM = 1e3

# swUserPreferenceStringValue_e
SW_DEFAULT_TEMPLATE_PART = 8
SW_DEFAULT_TEMPLATE_ASSEMBLY = 9
SW_DEFAULT_TEMPLATE_DRAWING = 10

# swUserPreferenceToggle_e
SW_INPUT_DIM_VAL_ON_CREATE = 10          # Prevent "Modify Dimension" popup during sketch
SW_ENABLE_3D_INTERCONNECT = 353          # Toggle 3D Interconnect for clean STEP B-Rep import

# swEndConditions_e
SW_END_BLIND = 0
SW_END_THROUGH_ALL = 1
SW_END_MID_PLANE = 6

# swMateType_e
MATE_TYPE_MAP = {
    "coincident": 0,
    "concentric": 1,
    "perpendicular": 2,
    "parallel": 3,
    "tangent": 4,
    "distance": 5,
    "angle": 6,
}


# =============================================================================
# Internal SolidWorks 2026 COM & Silent-Guard Helpers
# =============================================================================

def _get_sw():
    """连接/拉起 SolidWorks。安装位置、ProgID、权限差异全部由 sw_compat 处理。"""
    return C.connect(launch_if_missing=True)


def _value(obj, name: str, *args):
    """属性/方法双兼容读取（见 sw_compat.value）。"""
    return C.value(obj, name, *args)


def _revision_number(sw) -> str:
    """RevisionNumber is a property in late binding, but a method in some bindings."""
    return str(_value(sw, "RevisionNumber"))


def _byref_long(w32, pycom, val: int = 0):
    return w32.VARIANT(pycom.VT_BYREF | pycom.VT_I4, val)


def _empty_callout(w32, pycom):
    """SelectByID2 requires an empty VT_DISPATCH, not Python None."""
    return w32.VARIANT(pycom.VT_DISPATCH, None)


def _select_by_id(doc, w32, pycom, name: str, entity_type: str,
                  append: bool = False, mark: int = 0) -> bool:
    return C.select_by_id(doc, w32, pycom, name, entity_type, append, mark)


def _get_active_doc(sw):
    doc = sw.ActiveDoc
    if doc is None:
        raise RuntimeError("No active document open in SolidWorks.")
    return doc


@contextlib.contextmanager
def _silent_guard(sw, disable_3d_interconnect: bool = False):
    """Temporarily disable interactive UI popups during automated COM calls
    (dimension input dialog, optional 3D Interconnect) and restore on exit.
    """
    prev_dim_popup = None
    prev_3d_ic = None
    try:
        try:
            prev_dim_popup = sw.GetUserPreferenceToggle(SW_INPUT_DIM_VAL_ON_CREATE)
            sw.SetUserPreferenceToggle(SW_INPUT_DIM_VAL_ON_CREATE, False)
        except Exception:
            pass
        if disable_3d_interconnect:
            try:
                prev_3d_ic = sw.GetUserPreferenceToggle(SW_ENABLE_3D_INTERCONNECT)
                sw.SetUserPreferenceToggle(SW_ENABLE_3D_INTERCONNECT, False)
            except Exception:
                pass
        yield
    finally:
        if prev_dim_popup is not None:
            try:
                sw.SetUserPreferenceToggle(SW_INPUT_DIM_VAL_ON_CREATE, bool(prev_dim_popup))
            except Exception:
                pass
        if prev_3d_ic is not None:
            try:
                sw.SetUserPreferenceToggle(SW_ENABLE_3D_INTERCONNECT, bool(prev_3d_ic))
            except Exception:
                pass


def _find_template(sw, doc_kind: str, explicit_path: str = "") -> str:
    """模板解析：显式路径 -> 用户偏好(含 "~相对名") -> 各版本 templates 目录 -> 空串。"""
    return C.resolve_template(sw, doc_kind, explicit_path)


def _select_standard_plane(doc, plane: str, w32, pycom) -> str:
    """选标准基准面：名字从文档特征树里查，中英文界面通吃。"""
    return C.select_plane(doc, w32, pycom, plane)


def _iter_planar_faces(doc) -> List[Dict[str, Any]]:
    """Enumerate all planar faces across all solid bodies in the active Part."""
    bodies = doc.GetBodies2(0, True)  # swSolidBody = 0, visibleOnly = True
    if not bodies:
        return []
    results: List[Dict[str, Any]] = []
    idx = 0
    for b_idx, body in enumerate(bodies):
        faces = body.GetFaces()
        if not faces:
            continue
        for face in faces:
            surf = face.GetSurface()
            if surf is None or not surf.IsPlane():
                continue
            normal = C.try_value(face, "Normal", None)      # 可能是属性也可能是方法
            box = C.try_value(face, "GetBox", None)         # 个别版本无此方法
            area_raw = C.try_value(face, "GetArea", 0.0) or 0.0
            area = float(area_raw) * 1e6  # m^2 -> mm^2
            if not box or len(box) != 6 or not normal:
                continue
            cx = 0.5 * (box[0] + box[3]) * SW_M_TO_MM
            cy = 0.5 * (box[1] + box[4]) * SW_M_TO_MM
            cz = 0.5 * (box[2] + box[5]) * SW_M_TO_MM
            results.append({
                "face_index": idx,
                "body_index": b_idx,
                "normal": [round(float(normal[0]), 4), round(float(normal[1]), 4), round(float(normal[2]), 4)],
                "centroid_mm": [round(cx, 2), round(cy, 2), round(cz, 2)],
                "area_mm2": round(area, 2),
                "_face_obj": face,
            })
            idx += 1
    return results


def _find_best_planar_face(doc, nx: float, ny: float, nz: float, extreme: str = "max"):
    """Find the planar face best aligned with (nx, ny, nz) and furthest along it."""
    norm_len = math.sqrt(nx * nx + ny * ny + nz * nz)
    if norm_len < 1e-9:
        raise ValueError("Normal vector must be non-zero.")
    ux, uy, uz = nx / norm_len, ny / norm_len, nz / norm_len

    candidates = []
    for item in _iter_planar_faces(doc):
        fn = item["normal"]
        dot = fn[0] * ux + fn[1] * uy + fn[2] * uz
        if dot >= 0.95:
            c = item["centroid_mm"]
            proj = c[0] * ux + c[1] * uy + c[2] * uz
            candidates.append((proj, item["area_mm2"], item))
    if not candidates:
        raise RuntimeError(f"No planar face found matching normal ({ux:.2f}, {uy:.2f}, {uz:.2f}).")

    if extreme == "min":
        candidates.sort(key=lambda t: (t[0], -t[1]))
    else:
        candidates.sort(key=lambda t: (-t[0], -t[1]))
    return candidates[0][2]


def _save_active_doc(doc, w32, pycom, out_path: Path) -> Dict[str, Any]:
    """保存/导出：SaveAs3 -> Extension.SaveAs3 -> Extension.SaveAs，
    覆盖当前已打开路径时走临时文件替换，并做物理校验。"""
    return C.save_document(doc, w32, pycom, Path(out_path))


# =============================================================================
# GROUP 1: CONNECTION, DOCUMENTS, REBUILD & MEASUREMENTS
# =============================================================================

@mcp.tool()
def solidworks_connect_status() -> Dict[str, Any]:
    """Check connection to SolidWorks 2026, revision number, and active document info."""
    sw, _, _ = _get_sw()
    doc = sw.ActiveDoc
    doc_type_map = {1: "Part", 2: "Assembly", 3: "Drawing"}
    return {
        "connected": True,
        "revision": _revision_number(sw),
        "active_document": _value(doc, "GetTitle") if doc else None,
        "active_type": doc_type_map.get(_value(doc, "GetType"), "Unknown") if doc else None,
        "active_path": _value(doc, "GetPathName") if doc else None,
    }


@mcp.tool()
def solidworks_new_document(doc_kind: str = "part", template_path: str = "") -> Dict[str, Any]:
    """Create a new SolidWorks document: doc_kind in {'part', 'assembly', 'drawing'}.
    Falls back to NewPart/NewAssembly/NewDrawing when NewDocument(template) is rejected
    by the local install (seen on some SW2026 setups where it silently returns None).
    """
    kind = doc_kind.lower().strip()
    if kind not in ("part", "assembly", "drawing"):
        raise ValueError("doc_kind must be 'part', 'assembly', or 'drawing'.")
    sw, _, _ = _get_sw()
    doc, tpl, method = C.new_document(sw, kind, template_path)
    return {"created": True, "doc_kind": kind, "title": _value(doc, "GetTitle"),
            "template": tpl, "method": method}


@mcp.tool()
def solidworks_open_document(file_path: str, disable_3d_interconnect: bool = True) -> Dict[str, Any]:
    """Open a native SolidWorks file (.SLDPRT/.SLDASM/.SLDDRW) or silently import
    a CAD exchange file (.STEP/.STP/.IGES/.STL/.OBJ) into SolidWorks 2026.
    """
    p = Path(file_path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"File not found: {p}")

    sw, w32, pycom = _get_sw()
    ext = p.suffix.lower()
    with _silent_guard(sw, disable_3d_interconnect=disable_3d_interconnect):
        if ext in (".stp", ".step", ".igs", ".iges"):
            import_data = sw.GetImportFileData(str(p))
            err = _byref_long(w32, pycom, 0)
            doc = sw.LoadFile4(str(p), "r", import_data, err)
            if doc is None:
                raise RuntimeError(f"SolidWorks LoadFile4 failed for {p} (error={err.value})")
            doc.ViewZoomtofit2()
            return {"opened": True, "mode": "LoadFile4", "title": _value(doc, "GetTitle"), "path": str(p), "errors": int(err.value)}

        doc_type = {".sldprt": SW_DOC_PART, ".sldasm": SW_DOC_ASSEMBLY, ".slddrw": SW_DOC_DRAWING}.get(ext, SW_DOC_PART)
        err = _byref_long(w32, pycom, 0)
        warn = _byref_long(w32, pycom, 0)
        doc = sw.OpenDoc6(str(p), doc_type, SW_OPEN_SILENT, "", err, warn)
        if doc is None:
            raise RuntimeError(f"OpenDoc6 failed for {p} (err={err.value}, warn={warn.value})")
        doc.ViewZoomtofit2()
        return {
            "opened": True, "mode": "OpenDoc6", "title": _value(doc, "GetTitle"),
            "path": str(p), "errors": int(err.value), "warnings": int(warn.value),
        }


@mcp.tool()
def solidworks_save_as(file_path: str) -> Dict[str, Any]:
    """Save or export the active SolidWorks document (.SLDPRT/.SLDASM/.SLDDRW/.STEP/.STL/.PDF/.DXF/.PNG)."""
    sw, w32, pycom = _get_sw()
    doc = _get_active_doc(sw)
    with _silent_guard(sw):
        return _save_active_doc(doc, w32, pycom, Path(file_path).resolve())


@mcp.tool()
def solidworks_rebuild() -> Dict[str, Any]:
    """Force-rebuild the active document and return verification status."""
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    ok = bool(doc.ForceRebuild3(False))
    return {"rebuild_verified": ok, "title": _value(doc, "GetTitle")}


@mcp.tool()
def solidworks_get_bodies_summary() -> Dict[str, Any]:
    """Audit solid bodies and surface bodies in the active Part (detects import gaps/surface leaks)."""
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    solids = doc.GetBodies2(0, True) or ()
    surfaces = doc.GetBodies2(1, True) or ()
    return {
        "solid_body_count": len(solids),
        "surface_body_count": len(surfaces),
        "sample_solid_names": [b.Name for b in list(solids)[:25]],
        "watertight_import_ok": len(solids) > 0 and len(surfaces) == 0,
    }


@mcp.tool()
def solidworks_get_bounding_box() -> Dict[str, Any]:
    """Return 3D bounding box dimensions in mm for a Part OR an Assembly."""
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    return C.bounding_box_mm(doc)


def _stl_volume_mm3(path: Path) -> float:
    """Calculate closed-mesh volume directly from a SolidWorks-exported STL."""
    import struct

    data = path.read_bytes()
    if len(data) > 84:
        count = struct.unpack("<I", data[80:84])[0]
        if 84 + count * 50 == len(data):
            volume = 0.0
            offset = 84
            for _ in range(count):
                values = struct.unpack("<12fH", data[offset:offset + 50])
                a, b, c = values[3:6], values[6:9], values[9:12]
                volume += (
                    a[0] * (b[1] * c[2] - b[2] * c[1])
                    - a[1] * (b[0] * c[2] - b[2] * c[0])
                    + a[2] * (b[0] * c[1] - b[1] * c[0])
                ) / 6.0
                offset += 50
            return abs(volume)
    volume = 0.0
    vertices: List[Tuple[float, float, float]] = []
    for line in data.decode(errors="ignore").splitlines():
        fields = line.strip().split()
        if len(fields) == 4 and fields[0].lower() == "vertex":
            vertices.append(tuple(float(v) for v in fields[1:4]))
            if len(vertices) == 3:
                a, b, c = vertices
                volume += (
                    a[0] * (b[1] * c[2] - b[2] * c[1])
                    - a[1] * (b[0] * c[2] - b[2] * c[0])
                    + a[2] * (b[0] * c[1] - b[1] * c[0])
                ) / 6.0
                vertices = []
    return abs(volume)


@mcp.tool()
def solidworks_get_mass_properties() -> Dict[str, Any]:
    """Return native mass properties, or an honest STL-derived volume fallback."""
    sw, w32, pycom = _get_sw()
    doc = _get_active_doc(sw)
    try:
        mp = doc.Extension.CreateMassProperty()
        if mp is not None:
            com = mp.CenterOfMass
            return {
                "method": "solidworks_native",
                "volume_m3": round(float(mp.Volume), 6),
                "surface_area_m2": round(float(mp.SurfaceArea), 4),
                "mass_kg": round(float(mp.Mass), 4),
                "center_of_mass_mm": [round(float(v) * SW_M_TO_MM, 2) for v in com] if com else None,
            }
    except Exception as exc:
        logger.info("Native mass properties unavailable; using STL volume fallback: %s", exc)

    with tempfile.TemporaryDirectory(prefix="sw_mass_") as tmp:
        stl_path = Path(tmp) / "geometry.stl"
        _save_active_doc(doc, w32, pycom, stl_path)
        volume_mm3 = _stl_volume_mm3(stl_path)
    if volume_mm3 <= 0:
        raise RuntimeError("STL fallback produced zero volume; ensure the part contains closed solid geometry.")
    return {
        "method": "stl_volume_fallback",
        "volume_m3": volume_mm3 * 1e-9,
        "surface_area_m2": None,
        "mass_kg": None,
        "center_of_mass_mm": None,
        "note": "Only volume is available from the STL fallback; mass and centroid are not inferred.",
    }


def _iter_features(doc, max_count: Optional[int] = None):
    """特征遍历：0 基、FeatureManager/ModelDoc2 双入口，见 sw_compat.iter_features。"""
    return C.iter_features(doc, max_count)


def _feature_type_name(feature) -> str:
    return C.feature_type(feature)


@mcp.tool()
def solidworks_list_features(max_count: int = 120) -> Dict[str, Any]:
    """List features in the active document's FeatureManager design tree."""
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    feats = [
        {"name": f.Name, "type": _feature_type_name(f)}
        for f in _iter_features(doc, max_count)
    ]
    return {"count": len(feats), "features": feats}


@mcp.tool()
def solidworks_list_dimensions(max_count: int = 100) -> Dict[str, Any]:
    """List editable parametric dimensions (name & value in mm/deg) across all features."""
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    dims: List[Dict[str, Any]] = []
    for f in _iter_features(doc):
        disp_dim = f.GetFirstDisplayDimension()
        while disp_dim is not None and len(dims) < max_count:
            d = disp_dim.GetDimension2(0)
            if d is not None:
                dims.append({
                    "full_name": d.FullName,
                    "feature": f.Name,
                    "value_mm_or_deg": round(float(d.SystemValue) * SW_M_TO_MM, 4),
                })
            disp_dim = f.GetNextDisplayDimension(disp_dim)
        if len(dims) >= max_count:
            break
    return {"count": len(dims), "dimensions": dims}


@mcp.tool()
def solidworks_set_dimension(dimension_name: str, value_mm: float) -> Dict[str, Any]:
    """Modify a named SolidWorks dimension (e.g. 'D1@Boss-Extrude1') in mm and force-rebuild."""
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    dim = doc.Parameter(dimension_name)
    if dim is None:
        raise RuntimeError(f"Dimension '{dimension_name}' not found.")
    dim.SystemValue = value_mm * SW_MM_TO_M
    ok = bool(doc.ForceRebuild3(False))
    return {"updated": True, "dimension": dimension_name, "value_mm": value_mm, "rebuild_verified": ok}


# =============================================================================
# GROUP 2: VISUAL FEEDBACK LOOP (PNG Capture + Direct MCP Image Return)
# =============================================================================

def _capture_png_bytes(doc, view_name: str, width: int = 1280, height: int = 800,
                       save_path: Optional[Path] = None) -> Tuple[bytes, Path]:
    """着色 + 正确视图 ID + BMP->PNG（ShowNamedView2 的 view id 传 -1 是无效的）。"""
    return C.capture_png(doc, view_name, width=width, height=height, save_path=save_path)


@mcp.tool()
def solidworks_inspect_view_image(view_name: str = "*Isometric", output_png_path: str = "") -> Image:
    """Switch SolidWorks viewport to `view_name` ('*Isometric', '*Front', '*Right', '*Top',
    '*Trimetric'), zoom to fit, convert to PNG, and return the image directly to the AI
    Agent for visual inspection and self-correction.
    """
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    save_p = Path(output_png_path) if output_png_path.strip() else None
    png_bytes, _ = _capture_png_bytes(doc, view_name, save_path=save_p)
    return Image(data=png_bytes, format="png")


# =============================================================================
# GROUP 3: INTELLIGENT TOPOLOGY SELECTION (Solves Fragile Coordinate Picking)
# =============================================================================

@mcp.tool()
def solidworks_list_planar_faces() -> Dict[str, Any]:
    """List all planar faces on solid bodies with their normal vector, centroid (mm), and area (mm^2)."""
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    faces = _iter_planar_faces(doc)
    clean = [{k: v for k, v in f.items() if k != "_face_obj"} for f in faces]
    return {"count": len(clean), "planar_faces": clean}


@mcp.tool()
def solidworks_select_face_by_normal(
    nx: float,
    ny: float,
    nz: float,
    extreme: str = "max",
    append: bool = False,
) -> Dict[str, Any]:
    """Reliably select a planar face by its outward unit normal (nx, ny, nz) and position
    along that normal ('max' = outermost face, 'min' = innermost face), e.g. top face
    of a box on Top Plane is (0, 1, 0), extreme='max'.
    """
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    if not append:
        doc.ClearSelection2(True)
    match = _find_best_planar_face(doc, nx, ny, nz, extreme=extreme)
    sel_data = doc.SelectionManager.CreateSelectData()
    ok = bool(match["_face_obj"].Select4(append, sel_data))
    return {
        "selected": ok,
        "face_index": match["face_index"],
        "normal": match["normal"],
        "centroid_mm": match["centroid_mm"],
        "area_mm2": match["area_mm2"],
    }


@mcp.tool()
def solidworks_select_edges_by_face_normal(
    nx: float,
    ny: float,
    nz: float,
    extreme: str = "max",
    append: bool = False,
) -> Dict[str, Any]:
    """Select all boundary edges of the planar face matching (nx, ny, nz) — ideal for fillets/chamfers."""
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    if not append:
        doc.ClearSelection2(True)
    match = _find_best_planar_face(doc, nx, ny, nz, extreme=extreme)
    edges = match["_face_obj"].GetEdges() or ()
    sel_data = doc.SelectionManager.CreateSelectData()
    selected_count = 0
    for edge in edges:
        if edge.Select4(True, sel_data):
            selected_count += 1
    return {"selected_edges": selected_count, "face_centroid_mm": match["centroid_mm"]}


@mcp.tool()
def solidworks_select_by_ray(
    origin_mm: List[float],
    direction: List[float],
    entity_type: str = "FACE",
    radius_mm: float = 2.0,
    append: bool = False,
) -> Dict[str, Any]:
    """Select a FACE, EDGE, or VERTEX by shooting a 3D ray from `origin_mm` along `direction`."""
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    type_code = {"FACE": 2, "EDGE": 1, "VERTEX": 3}.get(entity_type.upper(), 2)
    if not append:
        doc.ClearSelection2(True)
    ox, oy, oz = [v * SW_MM_TO_M for v in origin_mm]
    dx, dy, dz = direction
    ok = bool(doc.Extension.SelectByRay(ox, oy, oz, dx, dy, dz, radius_mm * SW_MM_TO_M, type_code, append, 0, 0))
    return {"selected": ok, "entity_type": entity_type.upper()}


# =============================================================================
# GROUP 4: ROUTE B — NATIVE PARAMETRIC SKETCHING & 3D FEATURES
# =============================================================================

@mcp.tool()
def solidworks_sketch_and_extrude(
    shape: str,
    depth_mm: float,
    mode: str = "boss",
    plane_or_selected_face: str = "Front",
    width_mm: float = 50.0,
    height_mm: float = 50.0,
    diameter_mm: float = 40.0,
    center_x_mm: float = 0.0,
    center_y_mm: float = 0.0,
    sides: int = 6,
    points_mm: Optional[List[List[float]]] = None,
    through_all: bool = False,
    mid_plane: bool = False,
    flip_direction: bool = False,
    draft_deg: float = 0.0,
) -> Dict[str, Any]:
    """Create a native parametric Boss-Extrude or Cut-Extrude on a standard plane
    ('Front'/'Top'/'Right', 中英文界面均可) or the currently selected face
    ('selected_face'). Shapes: circle/rectangle/polygon/polyline(points_mm).
    """
    sw, w32, pycom = _get_sw()
    doc = _get_active_doc(sw)
    with _silent_guard(sw):
        if plane_or_selected_face.lower() != "selected_face":
            C.select_plane(doc, w32, pycom, plane_or_selected_face)
        elif doc.SelectionManager.GetSelectedObjectCount2(-1) == 0:
            raise RuntimeError("No face selected. Call solidworks_select_face_by_normal first.")

        sm = doc.SketchManager
        sm.InsertSketch(True)

        cx, cy = center_x_mm * C.MM, center_y_mm * C.MM
        sh = shape.lower().strip()
        if sh == "circle":
            sm.CreateCircleByRadius(cx, cy, 0.0, (diameter_mm * 0.5) * C.MM)
        elif sh == "rectangle":
            hw, hh = (width_mm * 0.5) * C.MM, (height_mm * 0.5) * C.MM
            sm.CreateCenterRectangle(cx, cy, 0.0, cx + hw, cy + hh, 0.0)
        elif sh == "polygon":
            r = (diameter_mm * 0.5) * C.MM
            sm.CreatePolygon(cx, cy, 0.0, cx + r, cy, 0.0, int(sides), True)
        elif sh == "polyline":
            if not points_mm or len(points_mm) < 3:
                raise ValueError("`points_mm` requires at least 3 [x, y] points.")
            closed_points = list(points_mm) + [points_mm[0]]
            coords = [float(v) * C.MM for pt in closed_points for v in (pt[0], pt[1], 0.0)]
            if sm.CreatePolyline(coords) is None:
                # CreatePolyline 在个别版本不可用，退回逐段 CreateLine
                for i in range(len(closed_points) - 1):
                    a, b = closed_points[i], closed_points[i + 1]
                    sm.CreateLine(a[0] * C.MM, a[1] * C.MM, 0.0, b[0] * C.MM, b[1] * C.MM, 0.0)
        else:
            raise ValueError(f"Unsupported shape '{shape}'.")

        # 关键：退出草图后必须显式选中该草图，否则 FeatureExtrusion* 静默返回 None
        sketch_name = C.close_sketch(doc)

        end_cond = (C.SW_END_THROUGH_ALL if through_all
                    else (C.SW_END_MID_PLANE if mid_plane else C.SW_END_BLIND))
        feat = C.extrude(doc, depth_mm, mode=mode, end_cond=end_cond,
                         reverse=flip_direction, draft_deg=draft_deg)
        if feat is None:
            raise RuntimeError(
                "Extrude (%s) failed. 常见原因：草图未闭合、轮廓自交、"
                "或切除方向朝向实体外部。可用 solidworks_inspect_view_image 复核。" % mode
            )
        doc.ViewZoomtofit2()
        return {"created": True, "mode": mode, "feature": feat.Name, "shape": sh,
                "depth_mm": depth_mm, "sketch": sketch_name,
                "api": C.CAPS.get("cut" if mode.lower() == "cut" else "extrude")}


@mcp.tool()
def solidworks_sketch_and_revolve(
    profile_points_mm: List[List[float]],
    angle_deg: float = 360.0,
    axis: str = "X",
    plane: str = "Front",
) -> Dict[str, Any]:
    """Create a native Revolve Boss (full 360° or partial cutaway) from a closed
    polyline profile around 'X' or 'Y'. The centerline is passed as the axis.
    """
    if len(profile_points_mm) < 3:
        raise ValueError("`profile_points_mm` requires at least 3 [x, y] points.")
    sw, w32, pycom = _get_sw()
    doc = _get_active_doc(sw)
    with _silent_guard(sw):
        C.select_plane(doc, w32, pycom, plane)
        sm = doc.SketchManager
        sm.InsertSketch(True)
        if axis.upper() == "Y":
            sm.CreateCenterLine(0.0, -0.5, 0.0, 0.0, 0.5, 0.0)
        else:
            sm.CreateCenterLine(-0.5, 0.0, 0.0, 0.5, 0.0, 0.0)

        closed = list(profile_points_mm) + [profile_points_mm[0]]
        coords = [float(v) * C.MM for pt in closed for v in (pt[0], pt[1], 0.0)]
        if sm.CreatePolyline(coords) is None:
            for i in range(len(closed) - 1):
                a, b = closed[i], closed[i + 1]
                sm.CreateLine(a[0] * C.MM, a[1] * C.MM, 0.0, b[0] * C.MM, b[1] * C.MM, 0.0)

        sketch_name = C.close_sketch(doc)
        feat = C.revolve(doc, angle_deg=angle_deg, axis=axis.upper())
        if feat is None:
            # 兜底：把草图里的中心线显式选成旋转轴（mark 4）
            for line_no in (1, 2):
                target = "%s/Line%d" % (sketch_name, line_no) if sketch_name else ""
                if target and C.select_by_id(doc, w32, pycom, target,
                                             "EXTSKETCHSEGMENT", append=True, mark=4):
                    feat = C.revolve(doc, angle_deg=angle_deg, axis=axis.upper())
                    if feat is not None:
                        break
                    doc.ClearSelection2(True)
        if feat is None:
            raise RuntimeError(
                "FeatureRevolve 失败。检查：轮廓不能跨越旋转轴、轮廓必须闭合、"
                "轴需要是草图中心线（本工具已自动创建）。"
            )
        doc.ViewZoomtofit2()
        return {"created": True, "feature": feat.Name, "angle_deg": angle_deg,
                "axis": axis.upper(), "sketch": sketch_name, "api": C.CAPS.get("revolve")}


@mcp.tool()
def solidworks_add_fillet_or_chamfer(
    kind: str = "fillet",
    size_mm: float = 2.0,
    angle_deg: float = 45.0,
) -> Dict[str, Any]:
    """Fillet or chamfer the currently selected edges/faces.
    Select with solidworks_select_edges_by_face_normal / solidworks_select_by_ray first.
    """
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    if doc.SelectionManager.GetSelectedObjectCount2(-1) == 0:
        raise RuntimeError("Nothing selected. Select edges or faces first.")
    with _silent_guard(sw):
        if kind.lower() == "chamfer":
            feat = C.chamfer(doc, size_mm, angle_deg)
        else:
            feat = C.fillet(doc, size_mm)
        return {"created": True, "kind": kind.lower(), "feature": feat.Name,
                "size_mm": size_mm, "api": C.CAPS.get("fillet") or C.CAPS.get("chamfer")}


@mcp.tool()
def solidworks_circular_pattern(
    feature_name: str,
    count: int,
    axis_name: str = "Axis1",
    total_angle_deg: float = 360.0,
    equal_spacing: bool = True,
) -> Dict[str, Any]:
    """Create a native Circular Pattern of `feature_name` around `axis_name`."""
    sw, w32, pycom = _get_sw()
    doc = _get_active_doc(sw)
    with _silent_guard(sw):
        doc.ClearSelection2(True)
        if not C.select_by_id(doc, w32, pycom, feature_name, "BODYFEATURE", False, 4):
            raise RuntimeError(f"Feature '{feature_name}' not found.")
        axis_ok = C.select_by_id(doc, w32, pycom, axis_name, "AXIS", True, 1)
        if not axis_ok:
            # 换版本后临时轴名可能不同，逐个试临时轴/基准轴
            for cand in ("Axis1", "基准轴1", "TemporaryAxis", "TempAxis"):
                if C.select_by_id(doc, w32, pycom, cand, "AXIS", True, 1):
                    axis_ok = True
                    break
        if not axis_ok:
            raise RuntimeError(f"Axis '{axis_name}' not found (试过 Axis1/基准轴1/TemporaryAxis).")
        feat = C.circular_pattern(doc, count, total_angle_deg, equal_spacing)
        return {"created": True, "feature": feat.Name, "count": count,
                "api": C.CAPS.get("circular_pattern")}


# =============================================================================
# GROUP 5: ROUTE B — ASSEMBLIES & ENGINEERING DRAWINGS
# =============================================================================

@mcp.tool()
def solidworks_assembly_add_component(
    part_path: str,
    x_mm: float = 0.0,
    y_mm: float = 0.0,
    z_mm: float = 0.0,
    make_fixed: bool = False,
) -> Dict[str, Any]:
    """Insert an existing part/sub-assembly into the ACTIVE assembly.

    InsertImportedComponent (fallback path) inserts components as FIXED — pass
    make_fixed=False to unlock them so mates can be added afterwards.
    """
    sw, _, _ = _get_sw()
    doc = _get_active_doc(sw)
    if _value(doc, "GetType") != SW_DOC_ASSEMBLY:
        raise RuntimeError("Active document is not an Assembly (.SLDASM).")
    with _silent_guard(sw):
        res = C.insert_component(doc, Path(part_path).resolve(), x_mm, y_mm, z_mm)
        comp = res["component"]
        if not make_fixed:
            C.set_fixed(doc, comp, fixed=False)
        doc.ViewZoomtofit2()
        return {"inserted": True, "component_name": _value(comp, "Name2"),
                "path": str(Path(part_path).resolve()), "method": res["method"],
                "fixed": bool(make_fixed) if make_fixed else False,
                "attempts": res["attempts"]}


@mcp.tool()
def solidworks_assembly_add_mate(
    entity1_name: str,
    entity1_type: str,
    entity2_name: str,
    entity2_type: str,
    mate_type: str = "coincident",
    distance_mm: float = 0.0,
    angle_deg: float = 0.0,
    align: str = "closest",
    component1: str = "",
    component2: str = "",
) -> Dict[str, Any]:
    """Add a Mate in the active assembly between two named entities.

    Entity names follow SolidWorks' own reference syntax:
        <feature>@<component>@<assembly>      e.g. 前视基准面@护木-1@狙击步枪装配体
    Passing bare names also works for the assembly's own planes. If you know which
    components are involved, pass component1/component2 to make resolution exact.

    align: 'closest' (default, safe) | 'aligned' | 'anti_aligned'
    (anti_aligned used to be the hard-coded default and can flip parts to the other side)
    """
    mtype = MATE_TYPE_MAP.get(mate_type.lower())
    if mtype is None:
        raise ValueError(f"Unsupported mate_type '{mate_type}'. Options: {list(MATE_TYPE_MAP)}")
    align_map = {"closest": C.ALIGN_CLOSEST, "aligned": C.ALIGN_ALIGNED,
                 "anti_aligned": C.ALIGN_ANTI, "anti": C.ALIGN_ANTI}
    align_val = align_map.get(str(align).lower(), C.ALIGN_CLOSEST)

    sw, w32, pycom = _get_sw()
    doc = _get_active_doc(sw)
    if _value(doc, "GetType") != SW_DOC_ASSEMBLY:
        raise RuntimeError("Active document is not an Assembly.")
    with _silent_guard(sw):
        res = C.add_mate(doc, w32, pycom, entity1_name, entity1_type.upper(),
                         entity2_name, entity2_type.upper(),
                         mate_type=mtype, align=align_val,
                         distance_mm=distance_mm, angle_deg=angle_deg,
                         asm=C.asm_name(doc), comp1=component1, comp2=component2)
        rebuild = C.try_value(doc, "EditRebuild3", None, False)
        return {"created": True, "mate_type": mate_type, "align": align,
                "method": res["method"], "entity1": res["entity1"],
                "entity2": res["entity2"], "rebuild_result": bool(rebuild)}


@mcp.tool()
def solidworks_create_3view_drawing(
    model_path: str,
    output_drw_path: str,
    export_pdf_path: str = "",
    template_path: str = "",
) -> Dict[str, Any]:
    """Create a native SolidWorks Engineering Drawing (.SLDDRW) with standard 3 views +
    Isometric view from a .SLDPRT or .SLDASM, and optionally export to PDF.
    """
    mp = Path(model_path).resolve()
    if not mp.exists():
        raise FileNotFoundError(f"Model file not found: {mp}")
    sw, w32, pycom = _get_sw()
    tpl = _find_template(sw, "drawing", template_path)
    with _silent_guard(sw):
        drw = sw.NewDocument(tpl, 0, 0, 0)
        if drw is None:
            raise RuntimeError(f"Failed to create drawing from {tpl}")
        ok_3v = bool(drw.Create3rdAngleViews2(str(mp)))
        iso_view = drw.CreateDrawViewFromModelView3(str(mp), "*Isometric", 0.30, 0.22, 0.0)
        drw.ForceRebuild3(False)
        drw.ViewZoomtofit2()
        res = _save_active_doc(drw, w32, pycom, Path(output_drw_path).resolve())
        res["three_views_created"] = ok_3v
        res["isometric_view_created"] = iso_view is not None
        if export_pdf_path.strip():
            res["pdf_export"] = _save_active_doc(drw, w32, pycom, Path(export_pdf_path).resolve())
        return res


# =============================================================================
# GROUP 6: ROUTE A — HYBRID OPENCASCADE -> SOLIDWORKS 2026 PIPELINE
# =============================================================================

@mcp.tool()
def solidworks_run_step_script_and_import(
    script_path: str,
    output_dir: str,
    stem: str = "aero_turbofan_engine",
    capture_preview_png: bool = True,
) -> Dict[str, Any]:
    """End-to-End Route A Pipeline:
    1. Executes a Python OpenCASCADE script (`--backend occ --json-report`) to build a
       complex multi-body B-Rep .stp file.
    2. Silently imports the .stp into SolidWorks 2026 (3D Interconnect disabled).
    3. Saves as native .SLDPRT, audits solid/surface bodies, measures bounding box & mass,
       and optionally saves an isometric PNG preview.
    """
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, str(Path(script_path).resolve()),
        "--backend", "occ", "--output-dir", str(out_dir),
        "--stem", stem, "--json-report",
    ]
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"OpenCASCADE script failed (code {proc.returncode}): {proc.stderr or proc.stdout}")

    script_report = json.loads(proc.stdout)
    step_file = script_report["step_file"]
    sldprt_file = str(out_dir / f"{stem}.SLDPRT")

    open_res = solidworks_open_document(step_file, disable_3d_interconnect=True)
    save_res = solidworks_save_as(sldprt_file)
    bodies_res = solidworks_get_bodies_summary()
    bbox_res = solidworks_get_bounding_box()
    mass_res = solidworks_get_mass_properties()

    out: Dict[str, Any] = {
        "cad_generation": script_report,
        "solidworks_open": open_res,
        "solidworks_save": save_res,
        "bodies_audit": bodies_res,
        "bounding_box": bbox_res,
        "mass_properties": mass_res,
    }
    if capture_preview_png:
        sw, _, _ = _get_sw()
        doc = _get_active_doc(sw)
        png_path = out_dir / f"{stem}_sw2026_iso.png"
        _capture_png_bytes(doc, "*Isometric", save_path=png_path)
        out["preview_png"] = str(png_path)
    return out


# =============================================================================
# GROUP 7: OPT-IN ESCAPE HATCH FOR ARBITRARY SOLIDWORKS 2026 COM CALLS
# =============================================================================

@mcp.tool()
def solidworks_execute_com_snippet(python_code: str) -> Dict[str, Any]:
    """Opt-in escape hatch for advanced SolidWorks 2026 COM operations not covered by
    dedicated tools (e.g. loft, sweep, sheet metal, custom macros).
    Requires environment variable `SW_MCP_ALLOW_EXEC=1` to be set in MCP config.
    Inside `python_code`, `sw`, `doc`, and `result` (dict) are pre-bound.
    """
    if os.environ.get("SW_MCP_ALLOW_EXEC", "0") != "1":
        raise PermissionError(
            "Disabled by default for safety. Set env `SW_MCP_ALLOW_EXEC=1` in your MCP config to enable."
        )
    sw, w32, pycom = _get_sw()
    doc = sw.ActiveDoc
    local_ns: Dict[str, Any] = {"sw": sw, "doc": doc, "win32com": w32, "pythoncom": pycom, "result": {}}
    with _silent_guard(sw):
        exec(python_code, {"__builtins__": __builtins__}, local_ns)
    return {"executed": True, "result": local_ns.get("result", {})}


@mcp.tool()
def solidworks_doctor(report_bounding_box: bool = False) -> Dict[str, Any]:
    """Environment & capability diagnosis for cross-device / cross-version issues.
    Reports: SolidWorks exe & revision, template resolution, which COM interfaces
    actually exist on this install, plane names in the active document, and the
    component list when an assembly is active. Run this first when a tool misbehaves.
    """
    import platform

    out: Dict[str, Any] = {
        "python": sys.executable,
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "server_file": str(Path(__file__).resolve()),
        "allow_exec": os.environ.get("SW_MCP_ALLOW_EXEC", "0"),
    }
    importlib_ok = {}
    for mod in ("win32com", "pythoncom", "PIL", "numpy", "mcp"):
        try:
            __import__(mod)
            importlib_ok[mod] = True
        except Exception as exc:                       # noqa: BLE001
            importlib_ok[mod] = f"MISSING: {exc}"
    out["dependencies"] = importlib_ok

    try:
        sw, _, _ = _get_sw()
    except Exception as exc:                           # noqa: BLE001
        out["connected"] = False
        out["error"] = str(exc)
        out["solidworks_exe"] = str(C.resolve_solidworks_exe() or "")
        out["hint"] = ("SolidWorks 未连接。请手动启动 SolidWorks（与 MCP 同权限级别），"
                       "或设置环境变量 SOLIDWORKS_EXE 指向 SLDWORKS.exe。")
        return out

    out["connected"] = True
    out.update(C.probe_capabilities(sw))

    doc = sw.ActiveDoc
    if doc is None:
        out["active_document"] = None
        return out

    doc_type = _value(doc, "GetType")
    out["active_document"] = {
        "title": _value(doc, "GetTitle"),
        "path": _value(doc, "GetPathName"),
        "type": {1: "Part", 2: "Assembly", 3: "Drawing"}.get(doc_type, "Unknown"),
    }
    out["feature_types"] = {}
    for feat in C.iter_features(doc, max_count=400):
        t = C.feature_type(feat)
        out["feature_types"][t] = out["feature_types"].get(t, 0) + 1

    if doc_type == SW_DOC_ASSEMBLY:
        out["components"] = C.component_names(doc)
        out["assembly_name"] = C.asm_name(doc)
        out["mate_entity_hint"] = "<特征名>@<组件名>@%s" % C.asm_name(doc)

    if report_bounding_box:
        try:
            out["bounding_box"] = C.bounding_box_mm(doc)
        except Exception as exc:                       # noqa: BLE001
            out["bounding_box_error"] = str(exc)
    return out


@mcp.tool()
def solidworks_repair_session(allow_restart: bool = False) -> Dict[str, Any]:
    """Diagnose (and optionally fix) the "every component insert fails" session fault.

    SolidWorks sometimes stops accepting new components for the rest of a session
    (all four insert APIs return None / status 2). The only reliable cure is a fresh
    process, but restarting discards unsaved documents — so it is NOT done implicitly.

    allow_restart=False (default): probe only, no side effects.
    allow_restart=True: close ALL documents without saving, restart SolidWorks,
    then re-probe. Only use when the user has confirmed nothing needs saving.
    """
    sw, w32, pycom = _get_sw()
    before = C.probe_component_insert(sw, w32, pycom)
    result: Dict[str, Any] = {"probe_before": before, "restarted": False}
    if before.get("ok"):
        result["verdict"] = "会话正常，可以插入组件"
        return result
    if not allow_restart:
        result["verdict"] = (
            "插入组件接口在本会话已失效。修复需要重启 SolidWorks，但会丢弃未保存的文档；"
            "确认可以丢弃后，用 allow_restart=True 再调用一次。"
        )
        result["warning"] = "restart 会关闭所有文档且不保存"
        return result
    try:
        sw2, w32, pycom = C.restart_solidworks(wait_s=200.0, close_docs_first=True)
        after = C.probe_component_insert(sw2, w32, pycom)
        result.update({"restarted": True, "probe_after": after,
                       "verdict": "已重启并恢复" if after.get("ok") else "已重启但插入仍失败，请检查 SolidWorks 授权/插件"})
    except Exception as exc:                      # noqa: BLE001
        result.update({"restarted": False, "error": str(exc),
                       "verdict": "重启失败，请手动关闭 SolidWorks 后重试"})
    return result


if __name__ == "__main__":
    logger.info("Starting SolidWorks 2026 MCP Server (stdio)...")
    mcp.run(transport="stdio")
