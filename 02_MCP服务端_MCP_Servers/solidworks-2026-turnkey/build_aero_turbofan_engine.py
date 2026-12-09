# [SW_MCP_OCP8_FIX_V2]
#!/usr/bin/env python3
"""
Aero Turbofan Engine 3D Cutaway CAD Generator
=============================================
Parametric multi-body 3D CAD generator reproducing the high-bypass cutaway
aero turbofan engine (2230 mm length, ~1252 mm OD, 200-deg cutaway, 6 modules,
~700+ solids).

Dual-Backend Architecture:
  1. OpenCASCADE B-Rep Backend (--backend occ):
     - Auto-detects `OCP` (`pip install cadquery-ocp`) or `OCC.Core` (`pythonocc-core`).
     - Builds exact NURBS / B-Rep solids (`GeomAPI_Interpolate`, `BRepOffsetAPI_ThruSections`,
       `BRepPrimAPI_MakeRevol`), validates every solid with `BRepCheck_Analyzer`,
       assigns part names & RGB colors via XCAF, and exports a colored multi-body
       STEP file (`aero_turbofan_engine.stp`) ready for SolidWorks / CATIA / NX / FreeCAD.
     - Optional SolidWorks COM automation (`--solidworks`) or JSON manifest output
       for direct MCP (`solidworks_open_document`) agent integration.
  2. Pure-NumPy Mesh Backend (--backend mesh):
     - Uses the exact same parametric geometry equations without requiring OpenCASCADE.
     - Exports watertight multi-part colored OBJ+MTL and binary STL (`aero_turbofan_engine.stl`),
       plus a 4-view engineering preview image (`--render-preview`).

Agent / CLI Quick Start:
  # Auto-detect (uses OpenCASCADE STEP if installed, else falls back to STL/OBJ):
  python build_aero_turbofan_engine.py --output-dir ./output

  # Force OpenCASCADE B-Rep STEP export + JSON summary for Agent / MCP:
  python build_aero_turbofan_engine.py --backend occ --output-dir ./output --json-report

  # Pure-NumPy STL/OBJ export + 4-view verification render (zero CAD dependencies):
  python build_aero_turbofan_engine.py --backend mesh --output-dir ./output --render-preview
"""

from __future__ import annotations

import argparse
import json
import math
import os
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np


# =============================================================================
# 1. PARAMETRIC ENGINE SPECIFICATION (Single Source of Truth)
# =============================================================================

@dataclass(frozen=True)
class BladeStageSpec:
    name: str
    z_center: float          # Axial center (mm)
    r_hub_le: float          # Hub radius at leading edge (mm)
    r_hub_te: float          # Hub radius at trailing edge (mm)
    r_tip_le: float          # Tip radius at leading edge (mm)
    r_tip_te: float          # Tip radius at trailing edge (mm)
    num_blades: int          # Blade count
    chord_root: float        # Root chord (mm)
    chord_tip: float         # Tip chord (mm)
    stagger_root_deg: float  # Root stagger angle from axial Z (deg)
    stagger_tip_deg: float   # Tip stagger angle from axial Z (deg)
    camber_root: float       # Camber ratio at root
    camber_tip: float        # Camber ratio at tip
    thick_root: float        # Max thickness-to-chord at root
    thick_tip: float         # Max thickness-to-chord at tip
    color: Tuple[float, float, float]
    twist_sign: float = 1.0  # +1 for compressor/fan, -1 for turbine


@dataclass
class EngineSpec:
    """Complete parametric blueprint matching the 2230 mm x 1252 mm cutaway turbofan."""
    total_length: float = 2230.0
    cutaway_start_deg: float = 80.0   # Solid casing spans 80 deg -> 280 deg (200 deg arc)
    cutaway_span_deg: float = 200.0   # 160 deg open window facing +X (viewer side)

    # RGB color palette (0..1) matching the reference renders
    col_titanium: Tuple[float, float, float] = (0.58, 0.61, 0.65)
    col_fan_blade: Tuple[float, float, float] = (0.52, 0.56, 0.62)
    col_casing: Tuple[float, float, float] = (0.62, 0.64, 0.67)
    col_ring: Tuple[float, float, float] = (0.48, 0.51, 0.55)
    col_core_blade: Tuple[float, float, float] = (0.55, 0.60, 0.68)
    col_shaft: Tuple[float, float, float] = (0.44, 0.46, 0.49)
    col_combustor: Tuple[float, float, float] = (0.85, 0.52, 0.12)
    col_combustor_dark: Tuple[float, float, float] = (0.72, 0.40, 0.08)
    col_turbine: Tuple[float, float, float] = (0.78, 0.62, 0.25)
    col_exhaust_cone: Tuple[float, float, float] = (0.68, 0.57, 0.46)

    def fan_stage(self) -> BladeStageSpec:
        return BladeStageSpec(
            name="FanBlades",
            z_center=385.0,
            r_hub_le=162.0, r_hub_te=182.0,
            r_tip_le=556.0, r_tip_te=552.0,
            num_blades=32,
            chord_root=138.0, chord_tip=178.0,
            stagger_root_deg=22.0, stagger_tip_deg=52.0,
            camber_root=0.085, camber_tip=0.055,
            thick_root=0.085, thick_tip=0.038,
            color=self.col_fan_blade,
            twist_sign=1.0,
        )

    def lpc_stages(self) -> List[BladeStageSpec]:
        """3-stage Low-Pressure Compressor (Booster)."""
        specs = [
            (535.0, 184.0, 190.0, 355.0, 338.0, 26, 62.0, 56.0, 26.0, 44.0),
            (620.0, 192.0, 198.0, 326.0, 310.0, 28, 56.0, 50.0, 28.0, 46.0),
            (705.0, 200.0, 205.0, 298.0, 284.0, 30, 52.0, 46.0, 30.0, 47.0),
        ]
        out = []
        for idx, (zc, rh1, rh2, rt1, rt2, nb, cr, ct, sr, st) in enumerate(specs, 1):
            out.append(BladeStageSpec(
                name=f"LPC_Stage{idx}",
                z_center=zc, r_hub_le=rh1, r_hub_te=rh2,
                r_tip_le=rt1, r_tip_te=rt2, num_blades=nb,
                chord_root=cr, chord_tip=ct,
                stagger_root_deg=sr, stagger_tip_deg=st,
                camber_root=0.08, camber_tip=0.06,
                thick_root=0.09, thick_tip=0.055,
                color=self.col_core_blade, twist_sign=1.0,
            ))
        return out

    def hpc_stages(self) -> List[BladeStageSpec]:
        """8-stage High-Pressure Compressor (34 to 41 blades per stage, 300 total)."""
        out = []
        z0 = 815.0
        dz = 69.0
        for i in range(8):
            t = i / 7.0
            zc = z0 + i * dz
            rh1 = 206.0 + 30.0 * t
            rh2 = rh1 + 3.5
            rt1 = 278.0 - 10.0 * t
            rt2 = rt1 - 1.2
            nb = 34 + i  # 34, 35, 36, 37, 38, 39, 40, 41
            chord = 46.0 - 10.0 * t
            out.append(BladeStageSpec(
                name=f"HPC_Stage{i+1}",
                z_center=zc, r_hub_le=rh1, r_hub_te=rh2,
                r_tip_le=rt1, r_tip_te=rt2, num_blades=nb,
                chord_root=chord, chord_tip=chord * 0.92,
                stagger_root_deg=32.0 + 2.0 * t, stagger_tip_deg=48.0 + 2.0 * t,
                camber_root=0.085, camber_tip=0.065,
                thick_root=0.095, thick_tip=0.06,
                color=self.col_core_blade, twist_sign=1.0,
            ))
        return out

    def turbine_stages(self) -> List[BladeStageSpec]:
        """4-stage expanding Turbine (38 / 42 / 46 / 48 blades, 174 total)."""
        counts = [38, 42, 46, 48]
        z_centers = [1685.0, 1760.0, 1835.0, 1910.0]
        r_hubs = [(232.0, 226.0), (224.0, 218.0), (216.0, 210.0), (208.0, 202.0)]
        r_tips = [(368.0, 382.0), (386.0, 402.0), (406.0, 422.0), (426.0, 440.0)]
        out = []
        for idx, (nb, zc, (rh1, rh2), (rt1, rt2)) in enumerate(
            zip(counts, z_centers, r_hubs, r_tips), 1
        ):
            out.append(BladeStageSpec(
                name=f"Turbine_Stage{idx}",
                z_center=zc, r_hub_le=rh1, r_hub_te=rh2,
                r_tip_le=rt1, r_tip_te=rt2, num_blades=nb,
                chord_root=54.0 + 2.0 * idx, chord_tip=50.0 + 2.0 * idx,
                stagger_root_deg=36.0, stagger_tip_deg=54.0,
                camber_root=0.14, camber_tip=0.11,
                thick_root=0.13, thick_tip=0.08,
                color=self.col_turbine, twist_sign=-1.0,
            ))
        return out

    # --- Meridian (z, r) profiles ---

    def spinner_profile(self) -> List[Tuple[float, float]]:
        """Smooth pointed nose cone from z=0 to z=310 mm."""
        return [
            (0.0, 0.5),
            (35.0, 24.0),
            (85.0, 58.0),
            (145.0, 96.0),
            (215.0, 134.0),
            (275.0, 158.0),
            (305.0, 165.0),
        ]

    def fan_casing_inner_outer(self) -> Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]:
        """Bypass fan nacelle inner & outer profiles (max OD ~1252 mm => r=626 mm)."""
        inner = [
            (230.0, 585.0),
            (250.0, 566.0),
            (300.0, 562.0),
            (450.0, 562.0),
            (650.0, 566.0),
            (875.0, 570.0),
        ]
        outer = [
            (230.0, 585.0),
            (242.0, 608.0),
            (290.0, 622.0),
            (410.0, 626.0),
            (620.0, 616.0),
            (875.0, 594.0),
        ]
        return inner, outer

    def lpc_casing_profile(self) -> List[Tuple[float, float]]:
        """Closed 2D cross-section polygon (z, r) for the 3-stage LPC core casing."""
        return [
            (470.0, 368.0),
            (785.0, 286.0),
            (785.0, 304.0),
            (470.0, 388.0),
        ]

    def hpc_casing_profile(self) -> List[Tuple[float, float]]:
        """Closed 2D cross-section polygon (z, r) for the 8-stage HPC casing."""
        return [
            (785.0, 286.0),
            (1355.0, 276.0),
            (1355.0, 296.0),
            (785.0, 304.0),
        ]

    def combustor_turbine_outer_casing(self) -> Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]:
        """Bulging high-pressure combustor + turbine outer casing (z=1355..1955 mm)."""
        inner = [
            (1355.0, 278.0),
            (1405.0, 365.0),
            (1475.0, 442.0),
            (1560.0, 470.0),
            (1680.0, 474.0),
            (1820.0, 472.0),
            (1955.0, 464.0),
        ]
        outer = [
            (1355.0, 298.0),
            (1405.0, 388.0),
            (1475.0, 468.0),
            (1560.0, 496.0),
            (1680.0, 500.0),
            (1820.0, 496.0),
            (1955.0, 486.0),
        ]
        return inner, outer

    def exhaust_nozzle_profile(self) -> List[Tuple[float, float]]:
        """Converging exhaust nozzle shell (z=1955..2120 mm)."""
        return [
            (1955.0, 464.0),
            (2040.0, 428.0),
            (2120.0, 378.0),
            (2120.0, 394.0),
            (2040.0, 448.0),
            (1955.0, 486.0),
        ]

    def combustor_liner_profile(self) -> List[Tuple[float, float]]:
        """Full 360-deg closed annular combustor flame tube cross-section (z=1370..1635 mm)."""
        return [
            (1375.0, 250.0),
            (1415.0, 240.0),
            (1520.0, 236.0),
            (1630.0, 244.0),
            (1630.0, 355.0),
            (1595.0, 412.0),
            (1495.0, 424.0),
            (1415.0, 395.0),
            (1375.0, 325.0),
        ]

    def exhaust_cone_profile(self) -> List[Tuple[float, float]]:
        """Smooth pointed tail cone (z=1940..2230 mm)."""
        return [
            (1940.0, 202.0),
            (2015.0, 152.0),
            (2095.0, 98.0),
            (2165.0, 48.0),
            (2230.0, 0.8),
        ]


# =============================================================================
# 2. SHARED 3D AIRFOIL & SURFACE MATH (Used identically by OCC & Mesh backends)
# =============================================================================

def sample_airfoil_2d(
    chord: float,
    camber: float,
    thickness: float,
    n_pts: int = 24,
) -> np.ndarray:
    """
    Generate a smooth closed 2D cambered NACA-like airfoil contour in local (u, v)
    coordinates centered at mid-chord (u in [-chord/2, +chord/2]).
    Returns array of shape (2 * n_pts, 2).
    """
    beta = np.linspace(0.0, math.pi, n_pts)
    x = 0.5 * (1.0 - np.cos(beta))  # cosine clustering near LE & TE
    # NACA 4-digit thickness distribution (closed TE)
    yt = 5.0 * thickness * (
        0.2969 * np.sqrt(np.clip(x, 0.0, 1.0))
        - 0.1260 * x
        - 0.3516 * x**2
        + 0.2843 * x**3
        - 0.1036 * x**4
    )
    # Parabolic camber line peaking at x = 0.45
    yc = 4.0 * camber * x * (1.0 - x)
    dyc = 4.0 * camber * (1.0 - 2.0 * x)
    theta = np.arctan(dyc)

    xu = (x - yt * np.sin(theta) - 0.5) * chord
    yu = (yc + yt * np.cos(theta)) * chord
    xl = (x + yt * np.sin(theta) - 0.5) * chord
    yl = (yc - yt * np.cos(theta)) * chord

    # Upper surface LE -> TE, then lower surface TE -> LE (avoid duplicate endpoints)
    upper = np.column_stack([xu, yu])
    lower = np.column_stack([xl[-2:0:-1], yl[-2:0:-1]])
    return np.vstack([upper, lower])


def blade_section_3d(
    stage: BladeStageSpec,
    span_frac: float,
    blade_angle_rad: float,
    n_pts: int = 18,
) -> np.ndarray:
    """
    Compute a 3D twisted, cambered airfoil section at normalized span `span_frac`
    in [0, 1] for blade index positioned at azimuth `blade_angle_rad`.
    Returns (M, 3) array of (x, y, z) points in mm.
    """
    # Extend slightly into hub (-4%) so boolean/visual intersection is solid
    f = span_frac
    r_le = stage.r_hub_le + f * (stage.r_tip_le - stage.r_hub_le)
    r_te = stage.r_hub_te + f * (stage.r_tip_te - stage.r_hub_te)
    r = 0.5 * (r_le + r_te)

    chord = stage.chord_root + f * (stage.chord_tip - stage.chord_root)
    stagger = math.radians(
        stage.stagger_root_deg + f * (stage.stagger_tip_deg - stage.stagger_root_deg)
    ) * stage.twist_sign
    camber = (stage.camber_root + f * (stage.camber_tip - stage.camber_root)) * stage.twist_sign
    thick = stage.thick_root + f * (stage.thick_tip - stage.thick_root)

    uv = sample_airfoil_2d(chord, camber, thick, n_pts=n_pts)
    u = uv[:, 0]  # chordwise
    v = uv[:, 1]  # normal to chord

    # Rotate by stagger angle into (z_local, s_tangential)
    z_loc = u * math.cos(stagger) - v * math.sin(stagger)
    s_tan = u * math.sin(stagger) + v * math.cos(stagger)

    # Slight sweep/lean along span
    z = stage.z_center + z_loc
    # Wrap tangential displacement around cylinder of radius r
    dphi = s_tan / max(r, 1.0)
    phi = blade_angle_rad + dphi
    x = r * np.cos(phi)
    y = r * np.sin(phi)
    return np.column_stack([x, y, z])


# =============================================================================
# 3. OPENCASCADE B-REP BACKEND (OCP / pythonocc-core Auto-Compatible)
# =============================================================================

def _call_static(cls, method_name: str, *args):
    fn = getattr(cls, f"{method_name}_s", None)
    if fn is None:
        fn = getattr(cls, method_name)
    return fn(*args)


def _import_occ() -> Optional[Dict[str, Any]]:
    # Supports OCP 7 (cadquery-ocp 7.x), OCP 8 (cadquery-ocp 8.x with OCP.collections),
    # and OCC.Core (pythonocc-core).
    for root_pkg in ("OCP", "OCC.Core"):
        try:
            def _imp(mod: str, names: Sequence[str]):
                m = __import__(f"{root_pkg}.{mod}", fromlist=list(names))
                return [getattr(m, n) for n in names]

            def _imp_opt(mod: str, names: Sequence[str]):
                try:
                    m = __import__(f"{root_pkg}.{mod}", fromlist=list(names))
                except ImportError:
                    return None
                for n in names:
                    if hasattr(m, n):
                        return getattr(m, n)
                return None

            def _imp_enum(mod: str, attr_name: str, enum_cls_name: str):
                m = __import__(f"{root_pkg}.{mod}", fromlist=[attr_name, enum_cls_name])
                if hasattr(m, attr_name):
                    return getattr(m, attr_name)
                if hasattr(m, enum_cls_name):
                    enum_cls = getattr(m, enum_cls_name)
                    if hasattr(enum_cls, attr_name):
                        return getattr(enum_cls, attr_name)
                raise AttributeError(f"{root_pkg}.{mod} has no attribute {attr_name}")

            api: Dict[str, Any] = {"binding": root_pkg}
            api["gp_Pnt"], api["gp_Dir"], api["gp_Ax1"], api["gp_Ax2"], api["gp_Vec"], api["gp_Trsf"] = _imp(
                "gp", ["gp_Pnt", "gp_Dir", "gp_Ax1", "gp_Ax2", "gp_Vec", "gp_Trsf"]
            )

            # OCP 7 / pythonocc-core uses TColgp.TColgp_HArray1OfPnt; OCP 8 moved collections to OCP.collections
            api["HArray1OfPnt"] = (
                _imp_opt("TColgp", ["TColgp_HArray1OfPnt"])
                or _imp_opt("collections", ["HArray1_gp_Pnt", "TColgp_HArray1OfPnt"])
            )
            api["Array1OfPnt"] = (
                _imp_opt("TColgp", ["TColgp_Array1OfPnt"])
                or _imp_opt("collections", ["Array1_gp_Pnt", "TColgp_Array1OfPnt"])
            )
            api["GeomAPI_Interpolate"] = _imp_opt("GeomAPI", ["GeomAPI_Interpolate"])
            api["GeomAPI_PointsToBSpline"] = _imp_opt("GeomAPI", ["GeomAPI_PointsToBSpline"])

            api["BRepBuilderAPI_MakeEdge"], api["BRepBuilderAPI_MakeWire"], api["BRepBuilderAPI_MakeFace"], api["BRepBuilderAPI_Transform"] = _imp(
                "BRepBuilderAPI",
                ["BRepBuilderAPI_MakeEdge", "BRepBuilderAPI_MakeWire", "BRepBuilderAPI_MakeFace", "BRepBuilderAPI_Transform"],
            )
            api["BRepBuilderAPI_MakePolygon"] = _imp_opt("BRepBuilderAPI", ["BRepBuilderAPI_MakePolygon"])
            api["BRepPrimAPI_MakeRevol"], api["BRepPrimAPI_MakeCylinder"], api["BRepPrimAPI_MakeCone"], api["BRepPrimAPI_MakeBox"] = _imp(
                "BRepPrimAPI",
                ["BRepPrimAPI_MakeRevol", "BRepPrimAPI_MakeCylinder", "BRepPrimAPI_MakeCone", "BRepPrimAPI_MakeBox"],
            )
            api["BRepOffsetAPI_ThruSections"], = _imp("BRepOffsetAPI", ["BRepOffsetAPI_ThruSections"])
            api["BRepCheck_Analyzer"], = _imp("BRepCheck", ["BRepCheck_Analyzer"])
            api["BRepGProp"], = _imp("BRepGProp", ["BRepGProp"])
            api["GProp_GProps"], = _imp("GProp", ["GProp_GProps"])
            api["Bnd_Box"], = _imp("Bnd", ["Bnd_Box"])
            api["BRepBndLib"], = _imp("BRepBndLib", ["BRepBndLib"])
            api["TopoDS_Compound"], = _imp("TopoDS", ["TopoDS_Compound"])
            api["BRep_Builder"], = _imp("BRep", ["BRep_Builder"])

            # Standard STEPControl_Writer (always available fallback)
            api["STEPControl_Writer"] = _imp_opt("STEPControl", ["STEPControl_Writer"])
            api["STEPControl_AsIs"] = _imp_enum("STEPControl", "STEPControl_AsIs", "STEPControl_StepModelType")
            api["IFSelect_RetDone"] = _imp_enum("IFSelect", "IFSelect_RetDone", "IFSelect_ReturnStatus")
            api["Interface_Static"] = _imp_opt("Interface", ["Interface_Static"])

            # Optional XCAF + STEPCAF for colored, named multi-body STEP export
            try:
                api["TDocStd_Document"], = _imp("TDocStd", ["TDocStd_Document"])
                api["XCAFApp_Application"] = _imp_opt("XCAFApp", ["XCAFApp_Application"])
                api["XCAFDoc_DocumentTool"], = _imp("XCAFDoc", ["XCAFDoc_DocumentTool"])
                api["XCAFDoc_ColorGen"] = _imp_enum("XCAFDoc", "XCAFDoc_ColorGen", "XCAFDoc_ColorType")
                api["TCollection_ExtendedString"], = _imp("TCollection", ["TCollection_ExtendedString"])
                api["TDataStd_Name"], = _imp("TDataStd", ["TDataStd_Name"])
                api["Quantity_Color"], = _imp("Quantity", ["Quantity_Color"])
                api["Quantity_TOC_RGB"] = _imp_enum("Quantity", "Quantity_TOC_RGB", "Quantity_TypeOfColor")
                api["STEPCAFControl_Writer"], = _imp("STEPCAFControl", ["STEPCAFControl_Writer"])
                api["has_xcaf"] = True
            except Exception:
                api["has_xcaf"] = False
            return api
        except ImportError:
            continue
    return None
class OCCEngineBuilder:
    """Builds exact B-Rep solids using OpenCASCADE and exports colored STEP."""

    def __init__(self, spec: EngineSpec, occ: Dict[str, Any]):
        self.spec = spec
        self.occ = occ
        self.solids: List[Tuple[str, Any, Tuple[float, float, float]]] = []
        self.axis_z = occ["gp_Ax1"](occ["gp_Pnt"](0.0, 0.0, 0.0), occ["gp_Dir"](0.0, 0.0, 1.0))

    def _add(self, name: str, shape: Any, color: Tuple[float, float, float]):
        self.solids.append((name, shape, color))

    def _make_spline_edge(self, pts_3d: Sequence[Tuple[float, float, float]], periodic: bool = False):
        occ = self.occ
        gp_Pnt = occ["gp_Pnt"]
        clean_pts = []
        for pt in pts_3d:
            if not clean_pts or (
                abs(pt[0] - clean_pts[-1][0]) > 1e-6
                or abs(pt[1] - clean_pts[-1][1]) > 1e-6
                or abs(pt[2] - clean_pts[-1][2]) > 1e-6
            ):
                clean_pts.append(pt)
        if periodic and len(clean_pts) > 1:
            p0, pn = clean_pts[0], clean_pts[-1]
            if abs(p0[0] - pn[0]) < 1e-6 and abs(p0[1] - pn[1]) < 1e-6 and abs(p0[2] - pn[2]) < 1e-6:
                clean_pts.pop()
        n = len(clean_pts)

        # Path 1: GeomAPI_Interpolate with HArray1 (OCP 7 / OCP 8 / pythonocc-core)
        if occ.get("HArray1OfPnt") is not None and occ.get("GeomAPI_Interpolate") is not None:
            try:
                arr = occ["HArray1OfPnt"](1, n)
                for i, (x, y, z) in enumerate(clean_pts, 1):
                    arr.SetValue(i, gp_Pnt(float(x), float(y), float(z)))
                interp = occ["GeomAPI_Interpolate"](arr, periodic, 1e-4)
                interp.Perform()
                if interp.IsDone():
                    return occ["BRepBuilderAPI_MakeEdge"](interp.Curve()).Edge()
            except Exception:
                pass

        # Path 2: GeomAPI_PointsToBSpline with Array1 (works cleanly on OCP 8 without HArray1)
        if occ.get("Array1OfPnt") is not None and occ.get("GeomAPI_PointsToBSpline") is not None:
            try:
                pts_use = list(clean_pts) + ([clean_pts[0]] if periodic else [])
                arr = occ["Array1OfPnt"](1, len(pts_use))
                for i, (x, y, z) in enumerate(pts_use, 1):
                    arr.SetValue(i, gp_Pnt(float(x), float(y), float(z)))
                bs = occ["GeomAPI_PointsToBSpline"](arr)
                if bs.IsDone():
                    return occ["BRepBuilderAPI_MakeEdge"](bs.Curve()).Edge()
            except Exception:
                pass

        # Path 3: Polyline wire fallback
        wb = occ["BRepBuilderAPI_MakeWire"]()
        pts_use = list(clean_pts) + ([clean_pts[0]] if periodic else [])
        for i in range(len(pts_use) - 1):
            p1, p2 = pts_use[i], pts_use[i + 1]
            wb.Add(occ["BRepBuilderAPI_MakeEdge"](gp_Pnt(*map(float, p1)), gp_Pnt(*map(float, p2))).Edge())
        return wb.Wire()
    def _revol_polygon(
        self,
        zr_pts: Sequence[Tuple[float, float]],
        start_deg: float = 0.0,
        span_deg: float = 360.0,
    ):
        """Revolve a closed (z, r) polygon around the Z axis."""
        occ = self.occ
        gp_Pnt = occ["gp_Pnt"]
        ang0 = math.radians(start_deg)
        c0, s0 = math.cos(ang0), math.sin(ang0)
        wb = occ["BRepBuilderAPI_MakeWire"]()
        n = len(zr_pts)
        for i in range(n):
            z1, r1 = zr_pts[i]
            z2, r2 = zr_pts[(i + 1) % n]
            if abs(z2 - z1) < 1e-6 and abs(r2 - r1) < 1e-6:
                continue
            p1 = gp_Pnt(r1 * c0, r1 * s0, z1)
            p2 = gp_Pnt(r2 * c0, r2 * s0, z2)
            wb.Add(occ["BRepBuilderAPI_MakeEdge"](p1, p2).Edge())
        face = occ["BRepBuilderAPI_MakeFace"](wb.Wire(), True).Face()
        if span_deg >= 359.99:
            return occ["BRepPrimAPI_MakeRevol"](face, self.axis_z).Shape()
        return occ["BRepPrimAPI_MakeRevol"](face, self.axis_z, math.radians(span_deg)).Shape()

    def _revol_spline_cone(self, zr_pts: Sequence[Tuple[float, float]], close_z: float):
        """Revolve a smooth spline meridian (GeomAPI_Interpolate) into a full 360° solid."""
        occ = self.occ
        gp_Pnt = occ["gp_Pnt"]
        pts_3d = [(r, 0.0, z) for z, r in zr_pts]
        e_spline = self._make_spline_edge(pts_3d, periodic=False)
        z_start, r_start = zr_pts[0]
        z_end, r_end = zr_pts[-1]
        wb = occ["BRepBuilderAPI_MakeWire"]()
        wb.Add(e_spline)
        if abs(r_end) > 1e-4:
            wb.Add(occ["BRepBuilderAPI_MakeEdge"](gp_Pnt(r_end, 0.0, z_end), gp_Pnt(0.0, 0.0, close_z)).Edge())
        wb.Add(occ["BRepBuilderAPI_MakeEdge"](gp_Pnt(0.0, 0.0, close_z), gp_Pnt(0.0, 0.0, z_start)).Edge())
        if abs(r_start) > 1e-4:
            wb.Add(occ["BRepBuilderAPI_MakeEdge"](gp_Pnt(0.0, 0.0, z_start), gp_Pnt(r_start, 0.0, z_start)).Edge())
        face = occ["BRepBuilderAPI_MakeFace"](wb.Wire(), True).Face()
        return occ["BRepPrimAPI_MakeRevol"](face, self.axis_z).Shape()

    def _make_single_blade(self, stage: BladeStageSpec, n_sections: int = 5):
        """Build one 3D twisted cambered B-Rep blade via BRepOffsetAPI_ThruSections."""
        occ = self.occ
        loft = occ["BRepOffsetAPI_ThruSections"](True, False, 1e-4)
        for s_idx in range(n_sections):
            frac = -0.04 + 1.04 * (s_idx / (n_sections - 1))
            pts = blade_section_3d(stage, frac, 0.0, n_pts=14)
            edge = self._make_spline_edge([tuple(p) for p in pts], periodic=True)
            wire = edge if edge.__class__.__name__.endswith("Wire") else occ["BRepBuilderAPI_MakeWire"](edge).Wire()
            loft.AddWire(wire)
        loft.Build()
        return loft.Shape()

    def _add_blade_stage(self, stage: BladeStageSpec):
        """Instantiate `stage.num_blades` blades around Z via rigid rotation transform."""
        occ = self.occ
        base_blade = self._make_single_blade(stage)
        for k in range(stage.num_blades):
            angle = 2.0 * math.pi * k / stage.num_blades
            if k == 0:
                sh = base_blade
            else:
                trsf = occ["gp_Trsf"]()
                trsf.SetRotation(self.axis_z, angle)
                sh = occ["BRepBuilderAPI_Transform"](base_blade, trsf, True).Shape()
            self._add(f"{stage.name}_{k+1:02d}", sh, stage.color)

    def _add_cutaway_flange_pair(
        self,
        name: str,
        outer_zr: Sequence[Tuple[float, float]],
        flange_height: float,
        flange_thick: float,
        color: Tuple[float, float, float],
    ):
        """Build upper (80 deg) and lower (280 deg) cutaway flange rails conforming to casing."""
        s = self.spec
        poly = list(outer_zr) + [(z, r + flange_height) for z, r in reversed(outer_zr)]
        d_deg = math.degrees(flange_thick / max(outer_zr[0][1], 200.0))
        # Upper flange at cutaway_start_deg
        sh_top = self._revol_polygon(poly, s.cutaway_start_deg, d_deg)
        # Lower flange at cutaway_start_deg + cutaway_span_deg
        sh_bot = self._revol_polygon(poly, s.cutaway_start_deg + s.cutaway_span_deg - d_deg, d_deg)
        self._add(f"{name}_TopFlange", sh_top, color)
        self._add(f"{name}_BotFlange", sh_bot, color)

    def build_all(self):
        s = self.spec
        c0, cspan = s.cutaway_start_deg, s.cutaway_span_deg

        # --- Module 1: Spinner Cone & High-Bypass Fan ---
        self._add("SpinnerCone", self._revol_spline_cone(s.spinner_profile(), 305.0), s.col_titanium)
        self._add(
            "FanHub",
            self._revol_polygon([(305.0, 95.0), (470.0, 95.0), (470.0, 184.0), (305.0, 165.0)]),
            s.col_titanium,
        )
        self._add_blade_stage(s.fan_stage())

        # --- Module 2: Bypass Fan Casing Cutaway ---
        f_in, f_out = s.fan_casing_inner_outer()
        fan_shell_poly = f_in + list(reversed(f_out))
        self._add("FanCasing", self._revol_polygon(fan_shell_poly, c0, cspan), s.col_casing)
        for idx, z_r in enumerate([355.0, 485.0, 615.0, 745.0, 860.0], 1):
            r_base = float(np.interp(z_r, [p[0] for p in f_out], [p[1] for p in f_out]))
            ring_poly = [(z_r - 8.0, r_base - 2.0), (z_r + 8.0, r_base - 2.0),
                         (z_r + 8.0, r_base + 18.0), (z_r - 8.0, r_base + 18.0)]
            self._add(f"FanCasingRing_{idx}", self._revol_polygon(ring_poly, c0, cspan), s.col_ring)
        self._add_cutaway_flange_pair("FanCutaway", f_out[1:], 32.0, 18.0, s.col_ring)

        # --- Module 3: 3-Stage LPC / Booster ---
        self._add(
            "LPCHub",
            self._revol_polygon([(470.0, 95.0), (785.0, 95.0), (785.0, 206.0), (470.0, 184.0)]),
            s.col_titanium,
        )
        self._add("LPCCasing", self._revol_polygon(s.lpc_casing_profile(), c0, cspan), s.col_casing)
        self._add_cutaway_flange_pair("LPCCutaway", [(470.0, 388.0), (785.0, 304.0)], 22.0, 14.0, s.col_ring)
        for stage in s.lpc_stages():
            self._add_blade_stage(stage)

        # --- Module 4: 8-Stage HPC & Central Shaft ---
        self._add(
            "HPCHub",
            self._revol_polygon([(785.0, 95.0), (1355.0, 95.0), (1355.0, 236.0), (785.0, 206.0)]),
            s.col_titanium,
        )
        self._add("HPCCasing", self._revol_polygon(s.hpc_casing_profile(), c0, cspan), s.col_casing)
        for i in range(8):
            zr = 805.0 + i * 72.0
            ring_poly = [(zr - 6.0, 294.0), (zr + 6.0, 294.0), (zr + 6.0, 314.0), (zr - 6.0, 314.0)]
            self._add(f"HPCCasingRing_{i+1}", self._revol_polygon(ring_poly, c0, cspan), s.col_ring)
        self._add_cutaway_flange_pair("HPCCutaway", [(785.0, 304.0), (1355.0, 296.0)], 20.0, 14.0, s.col_ring)
        for stage in s.hpc_stages():
            self._add_blade_stage(stage)

        # Central stepped hollow shaft
        self._add(
            "CentralShaft",
            self._revol_polygon([
                (305.0, 48.0), (1940.0, 48.0), (1940.0, 86.0),
                (1355.0, 86.0), (1355.0, 95.0), (305.0, 95.0),
            ]),
            s.col_shaft,
        )

        # --- Module 5: Annular Combustor (Orange-Gold) ---
        ct_in, ct_out = s.combustor_turbine_outer_casing()
        self._add("CombustorOuterCasing", self._revol_polygon(ct_in + list(reversed(ct_out)), c0, cspan), s.col_casing)
        for idx, zr in enumerate([1470.0, 1580.0, 1710.0, 1840.0, 1940.0], 1):
            rb = float(np.interp(zr, [p[0] for p in ct_out], [p[1] for p in ct_out]))
            rp = [(zr - 7.0, rb - 2.0), (zr + 7.0, rb - 2.0), (zr + 7.0, rb + 16.0), (zr - 7.0, rb + 16.0)]
            self._add(f"CombustorCasingRing_{idx}", self._revol_polygon(rp, c0, cspan), s.col_ring)
        self._add_cutaway_flange_pair("CombustorCutaway", ct_out, 24.0, 16.0, s.col_ring)

        # Full 360-deg closed annular flame liner
        self._add("CombustorLiner", self._revol_polygon(s.combustor_liner_profile(), 0.0, 360.0), s.col_combustor)

        # 20 Fuel Nozzle Swirlers around combustor front dome
        occ = self.occ
        for k in range(20):
            ang = 2.0 * math.pi * k / 20.0
            cx, cy = 340.0 * math.cos(ang), 340.0 * math.sin(ang)
            ax2 = occ["gp_Ax2"](occ["gp_Pnt"](cx, cy, 1372.0), occ["gp_Dir"](0.0, 0.0, 1.0))
            sw = occ["BRepPrimAPI_MakeCylinder"](ax2, 16.0, 38.0).Shape()
            self._add(f"CombustorSwirler_{k+1:02d}", sw, s.col_combustor_dark)

        # 36 Cooling / Flame Ribs around combustor outer liner
        rib_poly = [(1435.0, 412.0), (1590.0, 412.0), (1590.0, 428.0), (1435.0, 428.0)]
        for k in range(36):
            ang_deg = 360.0 * k / 36.0
            self._add(f"CombustorCoolingRib_{k+1:02d}", self._revol_polygon(rib_poly, ang_deg, 2.2), s.col_combustor_dark)

        # --- Module 6: 4-Stage Turbine & Exhaust Nozzle / Cone ---
        self._add(
            "TurbineHub",
            self._revol_polygon([(1635.0, 86.0), (1945.0, 86.0), (1945.0, 202.0), (1635.0, 234.0)]),
            s.col_turbine,
        )
        for stage in s.turbine_stages():
            self._add_blade_stage(stage)

        self._add("ExhaustNozzle", self._revol_polygon(s.exhaust_nozzle_profile(), c0, cspan), s.col_casing)
        self._add_cutaway_flange_pair(
            "ExhaustCutaway", [(1955.0, 486.0), (2040.0, 448.0), (2120.0, 394.0)], 20.0, 14.0, s.col_ring
        )
        self._add("ExhaustCone", self._revol_spline_cone(s.exhaust_cone_profile(), 1940.0), s.col_exhaust_cone)

    def validate_and_export_step(self, step_path: Path) -> Dict[str, Any]:
        import tempfile as _tempfile
        import shutil as _shutil

        occ = self.occ
        valid_count = 0
        invalid_names = []
        total_vol_mm3 = 0.0
        total_area_mm2 = 0.0
        bbox = occ["Bnd_Box"]()

        for name, sh, _rgb in self.solids:
            analyzer = occ["BRepCheck_Analyzer"](sh)
            if analyzer.IsValid():
                valid_count += 1
            else:
                invalid_names.append(name)

            vprops = occ["GProp_GProps"]()
            _call_static(occ["BRepGProp"], "VolumeProperties", sh, vprops)
            total_vol_mm3 += abs(vprops.Mass())

            sprops = occ["GProp_GProps"]()
            _call_static(occ["BRepGProp"], "SurfaceProperties", sh, sprops)
            total_area_mm2 += abs(sprops.Mass())
            _call_static(occ["BRepBndLib"], "Add", sh, bbox)

        if occ.get("Interface_Static") is not None:
            try:
                _call_static(occ["Interface_Static"], "SetCVal", "write.step.schema", "AP214")
                _call_static(occ["Interface_Static"], "SetCVal", "write.step.unit", "MM")
            except Exception:
                pass

        # OpenCASCADE C++ STEP writer on Windows can fail on non-ASCII (Chinese) paths.
        # Stage to a pure-ASCII temp path first, then copy to step_path.
        step_path = Path(step_path).resolve()
        step_path.parent.mkdir(parents=True, exist_ok=True)
        need_ascii_stage = not str(step_path).isascii()
        stage_path = step_path
        tmp_dir_obj = None
        if need_ascii_stage:
            tmp_root = _tempfile.gettempdir()
            if not str(tmp_root).isascii():
                tmp_root = os.path.join(os.environ.get("PUBLIC", "C:\\Users\\Public"), "sw_mcp_tmp")
                os.makedirs(tmp_root, exist_ok=True)
            tmp_dir_obj = _tempfile.TemporaryDirectory(prefix="sw_step_", dir=tmp_root)
            stage_path = Path(tmp_dir_obj.name) / "model_export.stp"

        exported = False
        xcaf_err = None
        if occ.get("has_xcaf"):
            try:
                doc = occ["TDocStd_Document"](occ["TCollection_ExtendedString"]("XmlXCAF"))
                if occ.get("XCAFApp_Application") is not None:
                    try:
                        app = _call_static(occ["XCAFApp_Application"], "GetApplication")
                        app.NewDocument(occ["TCollection_ExtendedString"]("MDTV-XCAF"), doc)
                    except Exception:
                        pass
                shape_tool = _call_static(occ["XCAFDoc_DocumentTool"], "ShapeTool", doc.Main())
                color_tool = _call_static(occ["XCAFDoc_DocumentTool"], "ColorTool", doc.Main())
                for name, sh, (r, g, b) in self.solids:
                    lbl = shape_tool.AddShape(sh, False)
                    _call_static(occ["TDataStd_Name"], "Set", lbl, occ["TCollection_ExtendedString"](name))
                    qcol = occ["Quantity_Color"](float(r), float(g), float(b), occ["Quantity_TOC_RGB"])
                    color_tool.SetColor(lbl, qcol, occ["XCAFDoc_ColorGen"])
                writer = occ["STEPCAFControl_Writer"]()
                writer.SetColorMode(True)
                writer.SetNameMode(True)
                writer.Transfer(doc, occ["STEPControl_AsIs"])
                status = writer.Write(str(stage_path))
                if status == occ["IFSelect_RetDone"] and stage_path.exists() and stage_path.stat().st_size > 0:
                    exported = True
            except Exception as exc:
                xcaf_err = exc

        if not exported:
            comp = occ["TopoDS_Compound"]()
            builder = occ["BRep_Builder"]()
            builder.MakeCompound(comp)
            for _name, sh, _rgb in self.solids:
                builder.Add(comp, sh)
            writer = occ["STEPControl_Writer"]()
            writer.Transfer(comp, occ["STEPControl_AsIs"])
            status = writer.Write(str(stage_path))
            if status != occ["IFSelect_RetDone"] or not stage_path.exists():
                raise RuntimeError(f"STEP export failed (status={status}, xcaf_err={xcaf_err})")

        if need_ascii_stage:
            _shutil.copy2(stage_path, step_path)
            if tmp_dir_obj is not None:
                tmp_dir_obj.cleanup()

        xmin, ymin, zmin, xmax, ymax, zmax = bbox.Get()
        return {
            "backend": f"OpenCASCADE ({occ['binding']})",
            "step_file": str(step_path.resolve()),
            "total_solids": len(self.solids),
            "valid_solids": valid_count,
            "invalid_solids": invalid_names,
            "bounding_box_mm": [round(xmax - xmin, 2), round(ymax - ymin, 2), round(zmax - zmin, 2)],
            "volume_m3": round(total_vol_mm3 * 1e-9, 4),
            "surface_area_m2": round(total_area_mm2 * 1e-6, 3),
        }

# =============================================================================
# 4. PURE-NUMPY MESH BACKEND (Zero CAD Dependency, Exact Same Parametric Math)
# =============================================================================

@dataclass
class MeshPart:
    name: str
    vertices: np.ndarray   # (V, 3) float32
    faces: np.ndarray      # (F, 3) int32
    color: Tuple[float, float, float]


class NumpyMeshEngineBuilder:
    """Builds the exact same parametric turbofan model as multi-part 3D meshes."""

    def __init__(self, spec: EngineSpec):
        self.spec = spec
        self.parts: List[MeshPart] = []

    def _add_part(self, name: str, verts: np.ndarray, faces: np.ndarray, color: Tuple[float, float, float]):
        self.parts.append(MeshPart(name=name, vertices=verts.astype(np.float32), faces=faces.astype(np.int32), color=color))

    def _revol_mesh(
        self,
        zr_pts: Sequence[Tuple[float, float]],
        start_deg: float = 0.0,
        span_deg: float = 360.0,
        n_theta: int = 48,
        closed_profile: bool = True,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Revolve a 2D (z, r) profile into a watertight triangle mesh."""
        pts = np.asarray(zr_pts, dtype=np.float64)
        n_p = len(pts)
        full_360 = span_deg >= 359.99
        if full_360:
            thetas = np.linspace(0.0, 2.0 * math.pi, n_theta, endpoint=False)
        else:
            thetas = np.radians(np.linspace(start_deg, start_deg + span_deg, n_theta + 1))

        n_t = len(thetas)
        verts = np.zeros((n_t, n_p, 3), dtype=np.float64)
        for i, th in enumerate(thetas):
            verts[i, :, 0] = pts[:, 1] * math.cos(th)
            verts[i, :, 1] = pts[:, 1] * math.sin(th)
            verts[i, :, 2] = pts[:, 0]
        verts_flat = verts.reshape(-1, 3)

        faces: List[Tuple[int, int, int]] = []
        n_seg_t = n_t if full_360 else n_t - 1
        n_seg_p = n_p if closed_profile else n_p - 1

        for i in range(n_seg_t):
            inext = (i + 1) % n_t
            for j in range(n_seg_p):
                jnext = (j + 1) % n_p
                a = i * n_p + j
                b = inext * n_p + j
                c = inext * n_p + jnext
                d = i * n_p + jnext
                faces.append((a, b, c))
                faces.append((a, c, d))

        # End caps for cutaway shells (fan triangulation around centroid)
        if not full_360 and closed_profile and n_p >= 3:
            extra_v = []
            for end_idx, flip in [(0, True), (n_t - 1, False)]:
                ring_v = verts[end_idx]
                centroid = ring_v.mean(axis=0)
                c_idx = len(verts_flat) + len(extra_v)
                extra_v.append(centroid)
                for j in range(n_p):
                    jnext = (j + 1) % n_p
                    p1 = end_idx * n_p + j
                    p2 = end_idx * n_p + jnext
                    if flip:
                        faces.append((c_idx, p2, p1))
                    else:
                        faces.append((c_idx, p1, p2))
            if extra_v:
                verts_flat = np.vstack([verts_flat, np.asarray(extra_v)])

        return verts_flat, np.asarray(faces, dtype=np.int32)

    def _blade_stage_mesh(self, stage: BladeStageSpec, n_span: int = 5, n_prof: int = 10) -> Tuple[np.ndarray, np.ndarray]:
        """Generate all blades of a stage as a combined watertight mesh."""
        all_v: List[np.ndarray] = []
        all_f: List[np.ndarray] = []
        v_offset = 0

        # Precompute blade 0 in local coordinates, then rotate
        sections = []
        for si in range(n_span):
            frac = -0.04 + 1.04 * (si / (n_span - 1))
            sections.append(blade_section_3d(stage, frac, 0.0, n_pts=n_prof))
        n_m = sections[0].shape[0]
        base_v = np.vstack(sections)

        # Build base blade topology (side walls + root & tip caps)
        base_faces: List[Tuple[int, int, int]] = []
        for si in range(n_span - 1):
            for j in range(n_m):
                jnext = (j + 1) % n_m
                a = si * n_m + j
                b = si * n_m + jnext
                c = (si + 1) * n_m + jnext
                d = (si + 1) * n_m + j
                base_faces.append((a, b, c))
                base_faces.append((a, c, d))

        # Tip cap & root cap
        tip_center = sections[-1].mean(axis=0, keepdims=True)
        root_center = sections[0].mean(axis=0, keepdims=True)
        tip_c_idx = len(base_v)
        root_c_idx = len(base_v) + 1
        base_v = np.vstack([base_v, tip_center, root_center])
        tip_start = (n_span - 1) * n_m
        for j in range(n_m):
            jnext = (j + 1) % n_m
            base_faces.append((tip_c_idx, tip_start + j, tip_start + jnext))
            base_faces.append((root_c_idx, jnext, j))
        base_f = np.asarray(base_faces, dtype=np.int32)

        for k in range(stage.num_blades):
            ang = 2.0 * math.pi * k / stage.num_blades
            ca, sa = math.cos(ang), math.sin(ang)
            v = base_v.copy()
            v[:, 0] = base_v[:, 0] * ca - base_v[:, 1] * sa
            v[:, 1] = base_v[:, 0] * sa + base_v[:, 1] * ca
            all_v.append(v)
            all_f.append(base_f + v_offset)
            v_offset += len(v)

        return np.vstack(all_v), np.vstack(all_f)

    def _add_cutaway_flanges(
        self,
        name: str,
        outer_zr: Sequence[Tuple[float, float]],
        flange_height: float,
        flange_thick: float,
        color: Tuple[float, float, float],
    ):
        s = self.spec
        poly = list(outer_zr) + [(z, r + flange_height) for z, r in reversed(outer_zr)]
        d_deg = math.degrees(flange_thick / max(outer_zr[0][1], 200.0))
        v1, f1 = self._revol_mesh(poly, s.cutaway_start_deg, d_deg, n_theta=2)
        v2, f2 = self._revol_mesh(poly, s.cutaway_start_deg + s.cutaway_span_deg - d_deg, d_deg, n_theta=2)
        self._add_part(f"{name}_TopFlange", v1, f1, color)
        self._add_part(f"{name}_BotFlange", v2, f2, color)

    def build_all(self):
        s = self.spec
        c0, cspan = s.cutaway_start_deg, s.cutaway_span_deg

        # 1. Spinner + Fan Hub + 32 Fan Blades
        sp = s.spinner_profile() + [(305.0, 0.5)]
        self._add_part("SpinnerCone", *self._revol_mesh(sp, 0.0, 360.0, n_theta=48), s.col_titanium)
        self._add_part(
            "FanHub",
            *self._revol_mesh([(305.0, 95.0), (470.0, 95.0), (470.0, 184.0), (305.0, 165.0)], 0.0, 360.0, n_theta=48),
            s.col_titanium,
        )
        self._add_part("FanBlades", *self._blade_stage_mesh(s.fan_stage(), n_span=6, n_prof=12), s.col_fan_blade)

        # 2. Bypass Fan Casing Cutaway + Stiffening Rings + Flanges
        f_in, f_out = s.fan_casing_inner_outer()
        self._add_part("FanCasing", *self._revol_mesh(f_in + list(reversed(f_out)), c0, cspan, n_theta=44), s.col_casing)
        for idx, zr in enumerate([355.0, 485.0, 615.0, 745.0, 860.0], 1):
            rb = float(np.interp(zr, [p[0] for p in f_out], [p[1] for p in f_out]))
            rp = [(zr - 8.0, rb - 2.0), (zr + 8.0, rb - 2.0), (zr + 8.0, rb + 18.0), (zr - 8.0, rb + 18.0)]
            self._add_part(f"FanCasingRing_{idx}", *self._revol_mesh(rp, c0, cspan, n_theta=40), s.col_ring)
        self._add_cutaway_flanges("FanCutaway", f_out[1:], 32.0, 18.0, s.col_ring)

        # 3. 3-Stage LPC
        self._add_part(
            "LPCHub",
            *self._revol_mesh([(470.0, 95.0), (785.0, 95.0), (785.0, 206.0), (470.0, 184.0)], 0.0, 360.0, n_theta=40),
            s.col_titanium,
        )
        self._add_part("LPCCasing", *self._revol_mesh(s.lpc_casing_profile(), c0, cspan, n_theta=36), s.col_casing)
        self._add_cutaway_flanges("LPCCutaway", [(470.0, 388.0), (785.0, 304.0)], 22.0, 14.0, s.col_ring)
        for st in s.lpc_stages():
            self._add_part(st.name, *self._blade_stage_mesh(st, n_span=4, n_prof=8), st.color)

        # 4. 8-Stage HPC + Central Shaft
        self._add_part(
            "HPCHub",
            *self._revol_mesh([(785.0, 95.0), (1355.0, 95.0), (1355.0, 236.0), (785.0, 206.0)], 0.0, 360.0, n_theta=40),
            s.col_titanium,
        )
        self._add_part("HPCCasing", *self._revol_mesh(s.hpc_casing_profile(), c0, cspan, n_theta=36), s.col_casing)
        for i in range(8):
            zr = 805.0 + i * 72.0
            rp = [(zr - 6.0, 294.0), (zr + 6.0, 294.0), (zr + 6.0, 314.0), (zr - 6.0, 314.0)]
            self._add_part(f"HPCCasingRing_{i+1}", *self._revol_mesh(rp, c0, cspan, n_theta=32), s.col_ring)
        self._add_cutaway_flanges("HPCCutaway", [(785.0, 304.0), (1355.0, 296.0)], 20.0, 14.0, s.col_ring)
        for st in s.hpc_stages():
            self._add_part(st.name, *self._blade_stage_mesh(st, n_span=4, n_prof=7), st.color)

        self._add_part(
            "CentralShaft",
            *self._revol_mesh([
                (305.0, 48.0), (1940.0, 48.0), (1940.0, 86.0),
                (1355.0, 86.0), (1355.0, 95.0), (305.0, 95.0),
            ], 0.0, 360.0, n_theta=32),
            s.col_shaft,
        )

        # 5. Annular Combustor (Orange-Gold)
        ct_in, ct_out = s.combustor_turbine_outer_casing()
        self._add_part(
            "CombustorOuterCasing",
            *self._revol_mesh(ct_in + list(reversed(ct_out)), c0, cspan, n_theta=40),
            s.col_casing,
        )
        for idx, zr in enumerate([1470.0, 1580.0, 1710.0, 1840.0, 1940.0], 1):
            rb = float(np.interp(zr, [p[0] for p in ct_out], [p[1] for p in ct_out]))
            rp = [(zr - 7.0, rb - 2.0), (zr + 7.0, rb - 2.0), (zr + 7.0, rb + 16.0), (zr - 7.0, rb + 16.0)]
            self._add_part(f"CombustorCasingRing_{idx}", *self._revol_mesh(rp, c0, cspan, n_theta=36), s.col_ring)
        self._add_cutaway_flanges("CombustorCutaway", ct_out, 24.0, 16.0, s.col_ring)

        self._add_part(
            "CombustorLiner",
            *self._revol_mesh(s.combustor_liner_profile(), 0.0, 360.0, n_theta=48),
            s.col_combustor,
        )
        # 36 Cooling Ribs around combustor liner
        rib_poly = [(1435.0, 412.0), (1590.0, 412.0), (1590.0, 428.0), (1435.0, 428.0)]
        rib_vs, rib_fs, off = [], [], 0
        for k in range(36):
            rv, rf = self._revol_mesh(rib_poly, 360.0 * k / 36.0, 2.2, n_theta=2)
            rib_vs.append(rv)
            rib_fs.append(rf + off)
            off += len(rv)
        self._add_part("CombustorCoolingRibs", np.vstack(rib_vs), np.vstack(rib_fs), s.col_combustor_dark)

        # 20 Fuel Nozzle Swirlers
        sw_vs, sw_fs, off = [], [], 0
        cyl_v, cyl_f = self._revol_mesh([(1372.0, 0.5), (1410.0, 0.5), (1410.0, 16.0), (1372.0, 16.0)], 0.0, 360.0, n_theta=12)
        for k in range(20):
            ang = 2.0 * math.pi * k / 20.0
            v = cyl_v.copy()
            v[:, 0] += 340.0 * math.cos(ang)
            v[:, 1] += 340.0 * math.sin(ang)
            sw_vs.append(v)
            sw_fs.append(cyl_f + off)
            off += len(v)
        self._add_part("CombustorSwirlers", np.vstack(sw_vs), np.vstack(sw_fs), s.col_combustor_dark)

        # 6. 4-Stage Turbine & Exhaust Nozzle / Cone
        self._add_part(
            "TurbineHub",
            *self._revol_mesh([(1635.0, 86.0), (1945.0, 86.0), (1945.0, 202.0), (1635.0, 234.0)], 0.0, 360.0, n_theta=40),
            s.col_turbine,
        )
        for st in s.turbine_stages():
            self._add_part(st.name, *self._blade_stage_mesh(st, n_span=4, n_prof=8), st.color)

        self._add_part("ExhaustNozzle", *self._revol_mesh(s.exhaust_nozzle_profile(), c0, cspan, n_theta=36), s.col_casing)
        self._add_cutaway_flanges(
            "ExhaustCutaway", [(1955.0, 486.0), (2040.0, 448.0), (2120.0, 394.0)], 20.0, 14.0, s.col_ring
        )
        ec = s.exhaust_cone_profile() + [(1940.0, 0.8)]
        self._add_part("ExhaustCone", *self._revol_mesh(ec, 0.0, 360.0, n_theta=44), s.col_exhaust_cone)

    def export_stl(self, stl_path: Path) -> Dict[str, Any]:
        """Export watertight binary STL (directly importable by SolidWorks/Blender/FreeCAD)."""
        total_tris = sum(len(p.faces) for p in self.parts)
        all_v = np.vstack([p.vertices for p in self.parts])
        mins = all_v.min(axis=0)
        maxs = all_v.max(axis=0)

        with open(stl_path, "wb") as f:
            header = b"Aero Turbofan Engine Cutaway 3D Model (mm)"
            f.write(header.ljust(80, b"\x00"))
            f.write(struct.pack("<I", total_tris))
            for p in self.parts:
                tris = p.vertices[p.faces]  # (F, 3, 3)
                e1 = tris[:, 1] - tris[:, 0]
                e2 = tris[:, 2] - tris[:, 0]
                normals = np.cross(e1, e2)
                norms = np.linalg.norm(normals, axis=1, keepdims=True)
                normals = np.divide(normals, np.where(norms > 1e-9, norms, 1.0))
                # Pack structured binary STL records (50 bytes per triangle)
                rec = np.zeros(len(tris), dtype=[
                    ("n", "<f4", (3,)),
                    ("v0", "<f4", (3,)),
                    ("v1", "<f4", (3,)),
                    ("v2", "<f4", (3,)),
                    ("attr", "<u2"),
                ])
                rec["n"] = normals
                rec["v0"] = tris[:, 0]
                rec["v1"] = tris[:, 1]
                rec["v2"] = tris[:, 2]
                f.write(rec.tobytes())

        return {
            "backend": "Pure-NumPy Mesh",
            "stl_file": str(stl_path.resolve()),
            "total_parts": len(self.parts),
            "total_triangles": int(total_tris),
            "bounding_box_mm": [round(float(maxs[i] - mins[i]), 2) for i in range(3)],
        }

    def export_obj_mtl(self, obj_path: Path) -> Tuple[Path, Path]:
        """Export multi-part colored Wavefront OBJ + MTL."""
        mtl_path = obj_path.with_suffix(".mtl")
        with open(mtl_path, "w", encoding="utf-8") as fm:
            for idx, p in enumerate(self.parts):
                r, g, b = p.color
                fm.write(f"newmtl mat_{idx}\n")
                fm.write(f"Kd {r:.3f} {g:.3f} {b:.3f}\n")
                fm.write(f"Ks 0.45 0.45 0.45\nNs 64.0\n\n")

        with open(obj_path, "w", encoding="utf-8") as fo:
            fo.write(f"mtllib {mtl_path.name}\n")
            v_off = 1
            for idx, p in enumerate(self.parts):
                fo.write(f"o {p.name}\nusemtl mat_{idx}\n")
                for x, y, z in p.vertices:
                    fo.write(f"v {x:.3f} {y:.3f} {z:.3f}\n")
                for a, b, c in p.faces:
                    fo.write(f"f {a + v_off} {b + v_off} {c + v_off}\n")
                v_off += len(p.vertices)
        return obj_path, mtl_path

    def render_preview(self, png_path: Path):
        """Render a 4-view verification sheet (Isometric, Side, Front, Wireframe)."""
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from mpl_toolkits.mplot3d.art3d import Poly3DCollection

        fig = plt.figure(figsize=(14, 10), dpi=140, facecolor="#F5F7FA")
        views = [
            ("Isometric Cutaway (Front-Open)", 22, 132, False),
            ("Side Profile (Open Cutaway)", 0, 90, False),
            ("Front View (200° Casing Cutaway)", 0, 180, False),
            ("3D Isometric Wireframe", 22, 132, True),
        ]

        # Light direction for simple Lambert shading
        light = np.array([0.45, 0.55, 0.70])
        light /= np.linalg.norm(light)

        for idx, (title, elev, azim, wireframe) in enumerate(views, 1):
            ax = fig.add_subplot(2, 2, idx, projection="3d", facecolor="#FFFFFF")
            ax.set_title(title, fontsize=11, fontweight="bold", pad=8)

            # Collect triangles (remap axes so Z is horizontal in matplotlib 3D: X_plot=Z, Y_plot=X, Z_plot=Y)
            polys = []
            fcols = []
            for p in self.parts:
                # Subsample very dense HPC/turbine blades slightly for fast matplotlib rendering
                step = 2 if len(p.faces) > 6000 else 1
                tris_raw = p.vertices[p.faces[::step]]
                # Map (x, y, z) -> (z, x, y) so engine axis is horizontal
                tris = np.stack([tris_raw[:, :, 2], tris_raw[:, :, 0], tris_raw[:, :, 1]], axis=-1)
                e1 = tris[:, 1] - tris[:, 0]
                e2 = tris[:, 2] - tris[:, 0]
                n = np.cross(e1, e2)
                nl = np.linalg.norm(n, axis=1, keepdims=True)
                n = np.divide(n, np.where(nl > 1e-6, nl, 1.0))
                shade = 0.38 + 0.62 * np.abs(n @ light)
                base_col = np.array(p.color)
                cols = np.clip(base_col[None, :] * shade[:, None], 0.0, 1.0)
                polys.append(tris)
                fcols.append(cols)

            all_polys = np.concatenate(polys, axis=0)
            all_cols = np.concatenate(fcols, axis=0)

            if wireframe:
                coll = Poly3DCollection(
                    all_polys[::3], facecolors=(0.12, 0.50, 0.92, 0.12),
                    edgecolors=(0.05, 0.35, 0.85, 0.55), linewidths=0.25,
                )
            else:
                coll = Poly3DCollection(all_polys, facecolors=all_cols, edgecolors="none")

            ax.add_collection3d(coll)
            ax.set_xlim(0, 2230)
            ax.set_ylim(-680, 680)
            ax.set_zlim(-680, 680)
            ax.set_box_aspect((2230, 1360, 1360))
            ax.view_init(elev=elev, azim=azim)
            ax.set_axis_off()

        fig.suptitle(
            "Aero Turbofan Engine Cutaway — Parametric Verification Views (2230 × 1252 mm, 200° Cutaway)",
            fontsize=13, fontweight="bold", y=0.98,
        )
        plt.tight_layout(rect=[0, 0, 1, 0.95])
        plt.savefig(png_path, dpi=140)
        plt.close(fig)


# =============================================================================
# 5. SOLIDWORKS COM & AGENT MCP INTEGRATION HELPER
# =============================================================================

def open_and_save_in_solidworks_com(step_path: Path, sldprt_path: Path) -> Dict[str, Any]:
    """
    Windows-only: Automatically imports the generated STEP file into SolidWorks
    via COM (`pywin32`) and saves it as a native `.SLDPRT` multi-body part.
    """
    import win32com.client  # type: ignore

    sw = win32com.client.Dispatch("SldWorks.Application")
    sw.Visible = True
    import_data = sw.GetImportFileData(str(step_path.resolve()))
    errors = win32com.client.VARIANT(win32com.client.pythoncom.VT_BYREF | win32com.client.pythoncom.VT_I4, 0)
    doc = sw.LoadFile4(str(step_path.resolve()), "r", import_data, errors)
    if doc is None:
        raise RuntimeError(f"SolidWorks LoadFile4 failed for {step_path}")
    doc.SaveAs(str(sldprt_path.resolve()))
    return {
        "solidworks_saved": True,
        "sldprt_file": str(sldprt_path.resolve()),
    }


def build_agent_mcp_payload(step_path: Path, sldprt_path: Path) -> Dict[str, Any]:
    """Return ready-to-call SolidWorks MCP tool arguments for external AI Agents."""
    return {
        "mcp_sequence": [
            {"tool": "solidworks_open_document", "arguments": {"file_path": str(step_path.resolve())}},
            {"tool": "solidworks_save_as", "arguments": {"file_path": str(sldprt_path.resolve())}},
            {"tool": "solidworks_get_bounding_box", "arguments": {}},
            {"tool": "solidworks_get_mass_properties", "arguments": {}},
        ]
    }


# =============================================================================
# 6. CLI ENTRYPOINT
# =============================================================================

def main():
    parser = argparse.ArgumentParser(description="Build the 3D Cutaway Aero Turbofan Engine CAD Model")
    parser.add_argument(
        "--backend", choices=["auto", "occ", "mesh"], default="auto",
        help="'occ' for OpenCASCADE B-Rep STEP, 'mesh' for pure-NumPy STL/OBJ, 'auto' detects OpenCASCADE.",
    )
    parser.add_argument("--output-dir", type=Path, default=Path("./output"), help="Directory for output CAD files")
    parser.add_argument("--stem", type=str, default="aero_turbofan_engine", help="Base filename without extension")
    parser.add_argument("--render-preview", action="store_true", help="Render 4-view PNG preview (mesh backend)")
    parser.add_argument("--preview-path", type=Path, default=None, help="Custom path for preview PNG")
    parser.add_argument("--solidworks", action="store_true", help="Auto-import STEP into SolidWorks via COM (Windows)")
    parser.add_argument("--json-report", action="store_true", help="Print machine-readable JSON summary for Agents")
    args = parser.parse_args()

    t0 = time.time()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    spec = EngineSpec()

    occ = _import_occ() if args.backend in ("auto", "occ") else None
    if args.backend == "occ" and occ is None:
        sys.stderr.write(
            "ERROR: OpenCASCADE Python bindings not found.\n"
            "Install via: pip install cadquery-ocp  (or conda install -c conda-forge pythonocc-core)\n"
        )
        sys.exit(2)

    report: Dict[str, Any] = {}
    if occ is not None:
        builder = OCCEngineBuilder(spec, occ)
        builder.build_all()
        step_path = args.output_dir / f"{args.stem}.stp"
        sldprt_path = args.output_dir / f"{args.stem}.SLDPRT"
        report = builder.validate_and_export_step(step_path)
        report["mcp_integration"] = build_agent_mcp_payload(step_path, sldprt_path)
        if args.solidworks:
            report.update(open_and_save_in_solidworks_com(step_path, sldprt_path))
    else:
        mesh_builder = NumpyMeshEngineBuilder(spec)
        mesh_builder.build_all()
        stl_path = args.output_dir / f"{args.stem}.stl"
        obj_path = args.output_dir / f"{args.stem}.obj"
        report = mesh_builder.export_stl(stl_path)
        obj_p, mtl_p = mesh_builder.export_obj_mtl(obj_path)
        report["obj_file"] = str(obj_p.resolve())
        report["mtl_file"] = str(mtl_p.resolve())
        if args.render_preview:
            png_path = args.preview_path or (args.output_dir / f"{args.stem}_preview.png")
            mesh_builder.render_preview(png_path)
            report["preview_png"] = str(png_path.resolve())

    report["elapsed_sec"] = round(time.time() - t0, 2)
    if args.json_report:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"Done in {report['elapsed_sec']}s -> {json.dumps(report, ensure_ascii=False)}")


if __name__ == "__main__":
    main()
