from __future__ import annotations

import os
import uuid
from pathlib import Path
from datetime import datetime
import re
from PyQt5.QtGui import QIcon, QCursor, QPixmap, QFont, QColor, QDoubleValidator, QFontDatabase
from PyQt5.QtWidgets import QToolBar, QToolButton, QButtonGroup, QAction, QActionGroup, QFileDialog, QComboBox, QDialog, QVBoxLayout, QDialogButtonBox, QMenu, QFormLayout, QLineEdit, QPushButton, QHBoxLayout, QGroupBox, QRadioButton, QPlainTextEdit, QMessageBox, QListWidget, QListWidgetItem, QLabel, QFrame, QGraphicsDropShadowEffect, QWidget
from qgis.utils import iface
from qgis.PyQt.QtCore import QSize, Qt, QVariant, QObject, QEvent, QTimer
from qgis.PyQt.QtWidgets import QProgressBar, QApplication, QLabel
from qgis.core import (
    Qgis, QgsProject, QgsVectorLayer, QgsField, QgsFields, QgsFeature, QgsGeometry,
    QgsVectorFileWriter, QgsMapLayer, QgsCoordinateTransformContext,
    QgsProcessingContext, QgsProcessingFeedback,
    QgsMessageLog,
    QgsLayerTreeGroup, QgsLayerTreeLayer,  # <-- añadir
    QgsPoint, QgsPointXY, QgsRectangle,    # <-- ya los usas abajo
    QgsLineSymbol, QgsSingleSymbolRenderer,# <-- usados en createTempLineLayer
    QgsDistanceArea                        # <-- usado para longitudes
)
import processing
import shutil, glob, time
import sys
from qgis.gui import QgsMapTool
#from math import radians, sin, cos, sqrt, atan2
import math
from typing import List, Optional, Dict
import time
import shutil
import glob

try:
    from altdss import altdss as _altdss_base
except ImportError:
    _altdss_base = None


# Panel activo (se setea en CustomToolbarPanel.__init__)
CURRENT_PANEL = None
POWER_FLOW_SELECTED_HOUR = 0

VALID_CONTROL_MODES = {"AUTO", "OFF", "STATIC", "EVENT", "TIME"}
DEFAULT_CONTROL_MODE_BY_CALCULATION = {
    "SNAPSHOT": "STATIC",
    "DAILY_24H": "TIME",
    "EXPORT": "OFF",
}
DEFAULT_SOLUTION_ITERATIONS_BY_CALCULATION = {
    "SNAPSHOT": {
        "MaxIterations": 50,
        "MaxControlIter": 20,
        "MinIterations": 2,
    },
    "DAILY_24H": {
        "MaxIterations": 50,
        "MaxControlIter": 20,
        "MinIterations": 2,
    },
}


def resolve_control_mode(calculation_type, configured_value):
    value = str(configured_value or "AUTO").strip().upper()
    if value not in VALID_CONTROL_MODES:
        value = "AUTO"
    if value != "AUTO":
        return value
    return DEFAULT_CONTROL_MODE_BY_CALCULATION.get(str(calculation_type).strip().upper(), "OFF")


def solution_iteration_commands(calculation_type):
    values = DEFAULT_SOLUTION_ITERATIONS_BY_CALCULATION.get(
        str(calculation_type).strip().upper(),
        {},
    )
    commands = []
    for name in ("MaxIterations", "MaxControlIter", "MinIterations"):
        value = values.get(name)
        if value is not None:
            commands.append(f"Set {name}={value}")
    return commands


def read_control_mode_from_settings():
    try:
        settings_layers = QgsProject.instance().mapLayersByName("settings")
        if not settings_layers:
            return "AUTO"
        settings_layer = settings_layers[0]
        if "control_mo" not in settings_layer.fields().names():
            return "AUTO"
        for feature in settings_layer.getFeatures():
            return feature["control_mo"]
    except Exception:
        pass
    return "AUTO"

# Variables de Estado Edición General:
estado_edicion = "Selec_None"  # puede ser cualquira de ["Selec_None", "Insertando", "Moviendo_Nodo"]
# Selec_None -> Estado Inicial
# Insertando -> Al hacer clic en un botón de la barra de herramientas
# Moviendo_Nodo -> clic en botón Selección -> clic sobre un nodo

estado_flujo_trabajo = None # puede ser cualquira de ["Seleccion", "Nodo", "Linea", "Interruptor", "Carga", "Generador"]

# Variables Estado Edición por Elemento:
estado_seleccion_linea = "Selec_None" # puede ser cualquira de ["N1_Selec", "N2_Selec", "Selec_None"]
estado_seleccion_nodo = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
estado_seleccion_generador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
estado_seleccion_pvsystem = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
estado_seleccion_carga = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
estado_seleccion_capacitor = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
estado_seleccion_interruptor = "Selec_None"  # puede ser cualquira de ["L_Selec", "Selec_None"]
estado_seleccion_transformador = "Selec_None"  # puede ser cualquira de ["T_Selec", "T_Pre_Selec", "Selec_None"]
estado_seleccion_et = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
tipo_aparato_maniobra = "interruptor"

APARATOS_MANIOBRA = {
    "interruptor": {"layer_attr": "switch_layer", "label": "Interruptor", "plural": "Interruptores"},
    "fusible": {"layer_attr": "fuse_layer", "label": "Fusible", "plural": "Fusibles"},
    "reconectador": {"layer_attr": "recloser_layer", "label": "Reconectador", "plural": "Reconectadores"},
    "rele": {"layer_attr": "relay_layer", "label": "Relé", "plural": "Relés"},
}


def _strip_line_prefix(value):
    if value is None:
        return None
    text = str(value).strip()
    if text.lower().startswith("line."):
        return text.split(".", 1)[1]
    return text


def _apparatus_line_id(feature):
    field_names = feature.fields().names()
    for field_name in ("SwObj", "MonObj"):
        if field_name in field_names:
            line_id = _strip_line_prefix(feature[field_name])
            if line_id:
                return line_id
    if "line" in field_names:
        return feature["line"]
    return None


def _apparatus_terminal(feature):
    field_names = feature.fields().names()
    for field_name in ("SwTerm", "MonTerm", "terminal"):
        if field_name in field_names and feature[field_name] not in (None, ""):
            return str(feature[field_name])
    return None


def _apparatus_references_line(feature, line_id):
    field_names = feature.fields().names()
    for field_name in ("SwObj", "MonObj", "line"):
        if field_name in field_names and _strip_line_prefix(feature[field_name]) == line_id:
            return True
    return False


def _normalize_control_state_value(value, default="closed"):
    text = str(value).strip().lower() if value not in (None, "") else default
    if text in ("open", "closed"):
        return text
    if "open" in text:
        return "open"
    if "closed" in text:
        return "closed"
    return default


def _normalize_num_phases(value, default=3):
    try:
        phases = int(float(str(value).strip()))
    except Exception:
        text = str(value).strip()
        phase_chars = [ch for ch in text if ch in "123"]
        phases = len(set(phase_chars)) if phase_chars else default
    return max(1, min(3, phases))


def _line_num_phases(line_feature, default=3):
    if not line_feature:
        return str(default)
    try:
        field_names = line_feature.fields().names()
        if "phases" in field_names:
            return str(_normalize_num_phases(line_feature["phases"], default))
    except Exception:
        pass
    return str(default)


def _library_combo(layer_name, current_value):
    combo = QComboBox()
    combo.addItem("NULL")
    current_text = "" if current_value is None else str(current_value)
    layers = QgsProject.instance().mapLayersByName(layer_name)
    if layers:
        ids = []
        for feat in layers[0].getFeatures():
            try:
                item_id = str(feat["id"])
            except Exception:
                continue
            if item_id and item_id not in ids:
                ids.append(item_id)
        combo.addItems(ids)
    items_lower = {combo.itemText(i).lower(): combo.itemText(i) for i in range(combo.count())}
    if current_text in ("", "NULL", "null"):
        combo.setCurrentIndex(combo.findText("NULL"))
    elif current_text.lower() in items_lower:
        combo.setCurrentIndex(combo.findText(items_lower[current_text.lower()]))
    else:
        combo.addItem(current_text)
        combo.setCurrentIndex(combo.findText(current_text))
    return combo


def resetear_estados_a_inicial():
    global estado_edicion, estado_flujo_trabajo
    global estado_seleccion_linea, estado_seleccion_nodo, estado_seleccion_generador
    global estado_seleccion_pvsystem, estado_seleccion_carga, estado_seleccion_capacitor
    global estado_seleccion_interruptor, estado_seleccion_transformador, estado_seleccion_et

    # Estado general
    estado_edicion = "Selec_None"
    estado_flujo_trabajo = "seleccion"

    # Estado por elemento
    estado_seleccion_linea = "Selec_None"
    estado_seleccion_nodo = "Selec_None"
    estado_seleccion_generador = "Selec_None"
    estado_seleccion_pvsystem = "Selec_None"
    estado_seleccion_carga = "Selec_None"
    estado_seleccion_capacitor = "Selec_None"
    estado_seleccion_interruptor = "Selec_None"
    estado_seleccion_transformador = "Selec_None"
    estado_seleccion_et = "Selec_None"

    # Marcar botón "selección"
    try:
        if CURRENT_PANEL and hasattr(CURRENT_PANEL, "select_tool"):
            CURRENT_PANEL.select_tool("seleccion")
    except Exception as e:
        print(f"Error al resetear botón de selección: {e}")

    # Restaurar cursor del canvas
    try:
        iface.mapCanvas().unsetCursor()
    except Exception as e:
        print(f"Error al restaurar cursor del canvas: {e}")

    # Por si hubiera quedado un override global (defensivo)
    try:
        QApplication.restoreOverrideCursor()
    except Exception:
        pass

    print("Estados reseteados y cursor restaurado.")




ubicacion_switch = 0.85 # Determina la ubicación en porcentaje de la longitud de línea del switch correspondiente al terminal 2

project_path = QgsProject.instance().homePath()


# --- Rutas de recursos del plugin (no del proyecto QGIS) ---
try:
    from pathlib import Path as _Path
    _PLUGIN_ROOT = _Path(__file__).resolve().parent
except Exception:
    _PLUGIN_ROOT = None
ICONOS_DIR = os.path.join(str(_PLUGIN_ROOT) if _PLUGIN_ROOT else os.path.dirname(__file__), "resources", "iconos")
ESTILOS_DIR = os.path.join(str(_PLUGIN_ROOT) if _PLUGIN_ROOT else os.path.dirname(__file__), "resources", "estilos")
def _safe_icon(path_name):
    p = os.path.join(ICONOS_DIR, path_name)
    return p


def _make_map_cursor(cursor_path):
    return QCursor(QPixmap(cursor_path), 0, 0)


def _safe_attr(obj, attr, default=""):
    try:
        value = getattr(obj, attr)
        if callable(value):
            value = value()
        return default if value is None else value
    except Exception:
        return default


def _safe_str_attr(obj, attr, default=""):
    for candidate in (f"{attr}_str", attr):
        try:
            value = getattr(obj, candidate)
            if callable(value):
                value = value()
            if value not in (None, ""):
                return str(value)
        except Exception:
            pass
    return default


def _safe_any_attr(obj, attrs, default=""):
    for attr in attrs:
        value = _safe_attr(obj, attr, None)
        if value is not None:
            return value
    return default


def _safe_any_str_attr(obj, attrs, default=""):
    for attr in attrs:
        value = _safe_str_attr(obj, attr, "")
        if value not in (None, ""):
            return value
    return default


def _safe_index(values, index, default=""):
    try:
        return values[index]
    except Exception:
        return default


def _safe_float(value, default=0.0):
    try:
        if value in (None, ""):
            return default
        return float(value)
    except Exception:
        return default


def _dss_text(value):
    if value is None:
        return ""
    if hasattr(value, "name"):
        return str(value.name)
    text = str(value)
    if "." in text and text.startswith(type(value).__name__ + "."):
        return text.split(".", 1)[1]
    return text


def _dss_list_text(values):
    if isinstance(values, str):
        return values
    try:
        items = list(values)
    except Exception:
        return _dss_text(values)
    return "[" + ", ".join(_dss_text(item) for item in items if _dss_text(item) != "") + "]"


def _safe_list_attr(obj, attrs, default=None):
    for attr in attrs:
        value = _safe_attr(obj, attr, None)
        if value is None:
            continue
        if isinstance(value, str):
            values = [value]
            if values:
                return values
            continue
        try:
            values = list(value)
        except Exception:
            values = [value]
        if values:
            return values
    return [] if default is None else default


def _transformer_tap(transformer, default="1.0"):
    taps = _safe_list_attr(transformer, ("Taps",), [])
    if len(taps) > 1:
        return _dss_text(taps[1])
    if len(taps) == 1:
        return _dss_text(taps[0])
    value = _safe_attr(transformer, "Tap", "")
    return _dss_text(value) if value not in (None, "") else default


def _clean_dss_value(value, default=""):
    if value in (None, "", "NULL", "null"):
        return default
    text = str(value).strip()
    if text.lower() == "null":
        return default
    if text.startswith("[") and text.endswith("]") and "'" in text:
        items = [item.strip().strip("'\"") for item in text[1:-1].split(",")]
        return "[" + ", ".join(item for item in items if item) + "]"
    return text


def _control_obj_text(value):
    values = _values_list(value)
    if not values:
        return ""
    text = _clean_dss_value(values[0])
    wrappers = (("[", "]"), ("<", ">"), ("'", "'"), ('"', '"'))
    while len(text) >= 2 and (text[0], text[-1]) in wrappers:
        text = text[1:-1].strip()
    return _clean_dss_value(text)


def _dss_collection_count(collection):
    try:
        return len(collection)
    except Exception:
        try:
            return int(collection.Count)
        except Exception:
            return sum(1 for _ in collection) if collection else 0


def _dss_items(collection):
    if not collection:
        return []
    try:
        return list(collection)
    except Exception:
        return []


def _find_dss_obj(container, name):
    if not container or not name:
        return None
    try:
        return container.find(str(name))
    except Exception:
        try:
            return container.Find(str(name))
        except Exception:
            return None


def _p_q_from_total_powers(tp):
    if tp is None:
        return 0.0, 0.0
    if isinstance(tp, str) and tp == "":
        return 0.0, 0.0
    try:
        values = list(tp)
    except Exception:
        return 0.0, 0.0
    if not values:
        return 0.0, 0.0
    first = values[0]
    if isinstance(first, complex):
        return float(first.real), float(first.imag)
    if hasattr(first, "real") and hasattr(first, "imag") and not isinstance(first, (int, float, str)):
        return _safe_float(first.real), _safe_float(first.imag)
    p = _safe_float(values[0]) if len(values) > 0 else 0.0
    q = _safe_float(values[1]) if len(values) > 1 else 0.0
    return p, q


def _values_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [] if value == "" else [value]
    try:
        return list(value)
    except Exception:
        return [value]


def _pu1_from_bus_data(bus_data):
    for key in ("puVMagAngle", "puVmagAngle"):
        values = _values_list(bus_data.get(key, []))
        if values:
            pu1 = _safe_float(values[0], None)
            if pu1 is not None:
                return pu1

    values = _values_list(bus_data.get("puVoltages", []))
    if not values:
        return None

    first = values[0]
    if isinstance(first, complex):
        return abs(first)
    if hasattr(first, "real") and hasattr(first, "imag") and not isinstance(first, (int, float, str)):
        return (_safe_float(first.real) ** 2 + _safe_float(first.imag) ** 2) ** 0.5
    if len(values) >= 2:
        return (_safe_float(values[0]) ** 2 + _safe_float(values[1]) ** 2) ** 0.5
    return abs(_safe_float(first))


def _total_powers_as_pq(obj):
    try:
        tp = obj.TotalPowers()
    except Exception:
        try:
            tp = obj.TotalPowers
        except Exception:
            tp = []
    return list(_p_q_from_total_powers(tp))


def _bus_names(obj):
    for attr in ("BusNames", "Buses"):
        try:
            value = getattr(obj, attr)
            if callable(value):
                value = value()
            if value:
                return list(value)
        except Exception:
            pass
    bus1 = _safe_str_attr(obj, "Bus1")
    bus2 = _safe_str_attr(obj, "Bus2")
    return [b for b in (bus1, bus2) if b]


def _first_bus_name(obj):
    return _safe_index(_bus_names(obj), 0, "")


def _two_bus_names(obj):
    buses = _bus_names(obj)
    return _safe_index(buses, 0, ""), _safe_index(buses, 1, "")


def _iter_buses(dss_instance):
    try:
        return list(dss_instance.dssObj.Bus)
    except Exception:
        return []


def _collect_dss_results(dss_instance):
    """Recolecta voltajes de barras y potencias de elementos (DSS-Extensions/AltDSS)."""
    results = {}
    for bus in _iter_buses(dss_instance):
        bus_name = _safe_str_attr(bus, "Name")
        if not bus_name:
            continue
        kv = _safe_float(_safe_attr(bus, "kVBase", 0.0))
        results[bus_name.lower()] = {
            "kVBase": kv,
            "puVMagAngle": _values_list(_safe_attr(bus, "puVMagAngle", [])),
            "puVmagAngle": _values_list(_safe_attr(bus, "puVmagAngle", [])),
            "puVoltages": _values_list(_safe_attr(bus, "puVoltages", [])),
        }

    for container_name, prefix in [
        ("dssLines", "line"),
        ("dssLoads", "load"),
        ("dssTransformers", "transformer"),
        ("dssCapacitors", "capacitor"),
        ("dssGenerators", "generator"),
        ("dssPVSystems", "pvsystem"),
        ("dssVsources", "vsource"),
    ]:
        container = getattr(dss_instance, container_name, None)
        for obj in _dss_items(container):
            name = _safe_str_attr(obj, "Name")
            if name:
                results[f"{prefix}.{name.lower()}"] = {"TotalPowers": _total_powers_as_pq(obj)}
    return results


def _convert_dss_points_to_xyarrays(dir_path):
    """Convierte Points=[...] a Xarray/Yarray (compatible con DSS-Extensions)."""
    for root, _dirs, files in os.walk(dir_path):
        for file in files:
            if not file.lower().endswith(".dss"):
                continue
            filepath = os.path.join(root, file)
            with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            if "points=[" not in content.lower():
                continue

            def replace_points(match):
                tokens = re.split(r"[, ]+", match.group(1).strip())
                if len(tokens) % 2 != 0 or len(tokens) == 0:
                    return match.group(0)
                return f"Xarray=[{' '.join(tokens[0::2])}] Yarray=[{' '.join(tokens[1::2])}]"

            new_content = re.sub(r"(?i)Points=\[(.*?)\]", replace_points, content)
            if new_content != content:
                with open(filepath, "w", encoding="utf-8") as f:
                    f.write(new_content)


# ==== Utils para capas de resultados (calc/clone) ====
def _project_base_dir__pf() -> str:
    proj = QgsProject.instance()
    fn = proj.fileName()
    if not fn:
        raise RuntimeError("El proyecto QGIS debe estar guardado para ubicar la carpeta base.")
    return os.path.dirname(fn)

def _ensure_dir__pf(p: str) -> None:
    # Si por error llega un path a archivo .shp, toma el directorio contenedor
    if p.lower().endswith(".shp"):
        p = os.path.dirname(p)
    if p and not os.path.exists(p):
        os.makedirs(p, exist_ok=True)

# --- utils para resultados PF (overwrites seguros) ---
def _unload_layers_using_path__(path_without_params: str):
    """Elimina del proyecto cualquier capa cuyo dataSource apunte al path (ignorando parámetros)."""
    proj = QgsProject.instance()
    to_remove = []
    for lyr in proj.mapLayers().values():
        try:
            ds = lyr.dataProvider().dataSourceUri() if hasattr(lyr, "dataProvider") else lyr.source()
        except Exception:
            ds = ""
        if not isinstance(ds, str):
            continue
        # Normaliza: corta parámetros ?& si existen
        base = ds.split("|")[0]
        if os.path.normcase(os.path.abspath(base)) == os.path.normcase(os.path.abspath(path_without_params)):
            to_remove.append(lyr.id())
    if to_remove:
        proj.removeMapLayers(to_remove)

def _clean_shapefile_set__(shp_path: str):
    """Elimina archivos sidecar del shapefile y corrige si accidentalmente existe un directorio con el mismo nombre .shp."""
    # Si por bug existe un directorio llamado igual que el .shp, eliminarlo
    if os.path.isdir(shp_path):
        shutil.rmtree(shp_path, ignore_errors=True)
    # Borra todos los sidecars
    base, _ = os.path.splitext(shp_path)
    patterns = [
        shp_path, base + ".shx", base + ".dbf", base + ".prj", base + ".cpg",
        base + ".qix", base + ".qpj", base + ".sbn", base + ".sbx", base + ".qix",
        base + ".shp.xml"
    ]
    for pth in patterns:
        try:
            if os.path.exists(pth):
                os.remove(pth)
        except Exception:
            pass
    # Por si algún driver creó extras con sufijos raros
    for extra in glob.glob(base + ".*"):
        ext = os.path.splitext(extra)[1].lower()
        if ext not in (".shp", ".shx", ".dbf", ".prj", ".cpg", ".qix", ".qpj", ".sbn", ".sbx", ".xml"):
            continue
        try:
            os.remove(extra)
        except Exception:
            pass
def _ensure_parent_dirs_strict__pf(file_path: str) -> None:
    """
    Asegura que todos los directorios padres de file_path existan y sean carpetas.
    Si alguno existe como archivo, lo elimina o renombra, y crea la carpeta.
    """
    path = os.path.normpath(file_path)
    parent = os.path.dirname(path)
    # Recorre desde la raíz del proyecto hacia abajo
    parts = parent.split(os.sep)
    if not parts:
        return
    acc = parts[0]
    for part in parts[1:]:
        acc = acc + os.sep + part
        if os.path.exists(acc) and not os.path.isdir(acc):
            # Si hay un archivo donde debe haber carpeta, intentar borrar o renombrar
            try:
                os.remove(acc)
            except Exception:
                try:
                    os.rename(acc, acc + ".old")
                except Exception:
                    pass
        if not os.path.isdir(acc):
            try:
                os.makedirs(acc, exist_ok=True)
            except Exception:
                # último intento: renombrar y crear
                try:
                    os.rename(acc, acc + ".old")
                except Exception:
                    pass
                os.makedirs(acc, exist_ok=True)

def _truncate_layer_features__pf(vlayer: QgsVectorLayer) -> None:
    """Elimina todas las features de vlayer de forma segura (QGIS <-> OGR)."""
    prov = vlayer.dataProvider()
    # Intento 1: truncate nativo si existe (no todos los providers lo tienen)
    if hasattr(prov, "truncate"):
        ok = False
        try:
            ok = prov.truncate()
        except Exception:
            ok = False
        if ok:
            vlayer.updateExtents()
            return
    # Fallback universal: borrar todas las features
    fids = [f.id() for f in vlayer.getFeatures()]
    if fids:
        vlayer.startEditing()
        prov.deleteFeatures(fids)
        vlayer.commitChanges()
    vlayer.updateExtents()

def _ensure_result_fields__pf(vlayer: QgsVectorLayer, result_fields_defs: List[Dict[str, object]]) -> None:
    """Agrega los campos definidos en result_fields_defs que no existan todavía.
    No elimina campos extra (evita operaciones delicadas sobre Shapefile)."""
    if not result_fields_defs:
        return
    existing = set(vlayer.fields().names())
    to_add = []
    for fd in result_fields_defs:
        name = str(fd.get("name") or fd.get("Name") or "")
        if name and name not in existing:
            to_add.append(QgsField(name, QVariant.String, "", int(fd.get("len", 80))))  # mantenemos STRING por compatibilidad
    if to_add:
        vlayer.startEditing()
        vlayer.dataProvider().addAttributes(to_add)
        vlayer.updateFields()
        vlayer.commitChanges()

    # Aliases si vinieron
    for fd in result_fields_defs:
        n = str(fd.get("name") or fd.get("Name") or "")
        alias = fd.get("alias") or fd.get("Alias")
        if n and alias:
            try:
                idx = vlayer.fields().indexFromName(n)
                if idx >= 0:
                    vlayer.setFieldAlias(idx, str(alias))
            except Exception:
                pass

def _find_loaded_layer_by_source__pf(path_no_params: str) -> Optional[QgsVectorLayer]:
    norm = os.path.normcase(os.path.normpath(path_no_params))
    for lyr in QgsProject.instance().mapLayers().values():
        try:
            if isinstance(lyr, QgsVectorLayer):
                base_src = (lyr.source() or "").split("|", 1)[0]
                if os.path.normcase(os.path.normpath(base_src)) == norm:
                    return lyr
        except Exception:
            pass
    return None

def _sync_base_features_from_src__pf(dst: QgsVectorLayer, src: QgsVectorLayer, fields_to_keep: List[str]) -> None:
    dst_fields = dst.fields()
    dst_idx = {dst_fields[i].name(): i for i in range(len(dst_fields))}
    keep = [f for f in fields_to_keep if f in dst_idx]

    prov = dst.dataProvider()
    feats = []
    for s in src.getFeatures():
        nf = QgsFeature(dst_fields)
        nf.setGeometry(s.geometry())
        attrs = [None] * len(dst_fields)
        for name in keep:
            try:
                attrs[dst_idx[name]] = s[name]
            except KeyError:
                attrs[dst_idx[name]] = None
        nf.setAttributes(attrs)
        feats.append(nf)

    dst.startEditing()
    prov.addFeatures(feats)
    dst.commitChanges()
    dst.updateExtents()

def _remove_shp_family__pf(path_shp: str) -> None:
    path_shp = os.path.normpath(path_shp)
    # Intento 1: borrado nativo
    try:
        QgsVectorFileWriter.deleteShapeFile(path_shp)
    except Exception:
        pass
    # Fallback manual
    base, _ = os.path.splitext(path_shp)
    for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg", ".qmd"):
        f = base + ext
        if os.path.exists(f):
            try:
                os.remove(f)
            except Exception:
                # último recurso: renombrar para que no bloquee la creación
                try:
                    os.rename(f, f + ".old")
                except Exception:
                    pass

from qgis.core import QgsProject, QgsLayerTreeGroup, QgsLayerTreeLayer

def _get_or_create_calc_subgroup__pf(top_name: str = "CALC", sub_name: str = "FLUJO DE POTENCIA") -> QgsLayerTreeGroup:
    """Conservado por compatibilidad; asegura que exista el subgrupo y siempre lo devuelve."""
    return _ensure_calc_pf_group()

def _ensure_calc_pf_group() -> QgsLayerTreeGroup:
    root = QgsProject.instance().layerTreeRoot()
    calc = next((g for g in root.findGroups() if g.name() == "CALC"), None)
    if calc is None:
        # Intentar ubicar CALC inmediatamente después de RED si existe
        red = root.findGroup("RED")
        if red is not None and red.parent() is root:
            try:
                idx = list(root.children()).index(red)
                calc = root.insertGroup(idx + 1, "CALC")
            except Exception:
                calc = root.addGroup("CALC")
        else:
            calc = root.addGroup("CALC")
    pf = next((g for g in calc.findGroups() if g.name() == "FLUJO DE POTENCIA"), None)
    if pf is None:
        pf = calc.addGroup("FLUJO DE POTENCIA")
    return pf

def _apply_named_style_if_exists__pf(vlayer: QgsVectorLayer, style_name: Optional[str] = None) -> None:
    """
    Intenta cargar <style_name>.qml primero desde la carpeta de estilos del plugin (ESTILOS_DIR),
    y si no existe, desde la carpeta del proyecto QGIS. Si ninguno existe, no hace nada.
    """
    try:
        key = style_name or vlayer.name()

        # 1) carpeta de estilos del plugin
        candidates = []
        try:
            candidates.append(os.path.join(ESTILOS_DIR, f"{key}.qml"))
        except Exception:
            pass

        # 2) carpeta del proyecto
        try:
            proj_dir = _project_base_dir__pf()
            candidates.append(os.path.join(proj_dir, f"{key}.qml"))
        except Exception:
            pass

        for candidate in candidates:
            if candidate and os.path.exists(candidate):
                vlayer.loadNamedStyle(candidate)
                vlayer.triggerRepaint()
                try:
                    vlayer.updateExtents()
                except Exception:
                    pass
                # volver a intentar refrescar la leyenda si está disponible
                try:
                    iface.layerTreeView().refreshLayerSymbology(vlayer.id())
                except Exception:
                    pass
                return  # estilo aplicado, salir
    except Exception as _e:
        # silenciar; el flujo no depende del estilo
        pass

def _remove_layer_by_datasource__pf(datasource_path: str) -> None:
    """Si hay una capa en el proyecto que usa exactamente este datasource, la quita (para liberar locks)."""
    try:
        def _normalize(p: str) -> str:
            return os.path.normcase(os.path.normpath(p))

        norm = _normalize(datasource_path)
        prj = QgsProject.instance()
        for lyr in list(prj.mapLayers().values()):
            try:
                if isinstance(lyr, QgsVectorLayer):
                    # QGIS suele agregar sufijos en el source tras '|'
                    raw_src = lyr.source()
                    base_src = raw_src.split('|', 1)[0]
                    src = _normalize(base_src)
                    if src == norm:
                        prj.removeMapLayer(lyr.id())
            except Exception:
                pass
        # darle un respiro al SO para soltar file handles
        QApplication.processEvents()
        time.sleep(0.05)
    except Exception:
        pass

def _retain_fields_to_shp__pf(src_layer: QgsVectorLayer, keep_field_names: List[str], out_shp_path: str) -> QgsVectorLayer:
    out_shp_path = os.path.normpath(out_shp_path)

    # Asegurar jerarquía completa (e.g., .../CALC y .../POWER_FLOW son carpetas)
    _ensure_parent_dirs_strict__pf(out_shp_path)

    parent_dir = os.path.dirname(out_shp_path)
    _ensure_dir__pf(parent_dir)  # inocuo si ya existe como carpeta

    # Quitar capa (si sigue cargada) y borrar familia .shp
    _remove_layer_by_datasource__pf(out_shp_path)
    _remove_shp_family__pf(out_shp_path)

    # Si por error existe un directorio con el nombre del .shp, retirarlo/renombrarlo
    if os.path.isdir(out_shp_path):
        try:
            shutil.rmtree(out_shp_path, ignore_errors=True)
        except Exception:
            try:
                os.rename(out_shp_path, out_shp_path + ".old")
            except Exception:
                raise RuntimeError(f"No se pudo preparar la ruta de salida: {out_shp_path}")

    # Validar campos a retener
    src_names = src_layer.fields().names()
    keep_names = [n for n in keep_field_names if n in src_names]
    if not keep_names:
        raise ValueError("Ninguno de los campos a heredar existe en la capa origen.")

    # 1) Retainfields -> A MEMORIA (nunca a disco)
    tmp_res = processing.run(
        "native:retainfields",
        {"INPUT": src_layer, "FIELDS": keep_names, "OUTPUT": "TEMPORARY_OUTPUT"}
    )
    tmp_layer = tmp_res.get("OUTPUT")
    if not isinstance(tmp_layer, QgsVectorLayer) or not tmp_layer.isValid():
        raise RuntimeError("No se pudo generar la capa temporal con retainfields.")

    # Forzar CRS del proyecto en la capa temporal (para que el writer emita .prj)
    try:
        proj_crs = QgsProject.instance().crs()
        if not tmp_layer.crs().isValid() or tmp_layer.crs().authid() == "":
            tmp_layer.setCrs(proj_crs)
    except Exception:
        pass

    # --- antes de escribir ---
    _unload_layers_using_path__(out_shp_path)
    parent_dir = os.path.dirname(out_shp_path)
    _ensure_dir__pf(parent_dir)
    _clean_shapefile_set__(out_shp_path)

    # Intento 1: writer moderno con overwrite
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = "ESRI Shapefile"
    # Política de sobrescritura compatible con múltiples versiones de QGIS
    try:
        A = getattr(QgsVectorFileWriter, "ActionOnExistingFile", None)
        if A is not None:
            # Builds nuevos con enum anidada; probar valores comunes
            for name in ("CreateOrOverwriteFile", "OverwriteDestination", "CreateOrOverwriteLayer"):
                v = getattr(A, name, None)
                if v is not None:
                    opts.actionOnExistingFile = v
                    break
        else:
            # Builds antiguos: constantes planas en QgsVectorFileWriter
            for name in ("CreateOrOverwriteFile", "OverwriteDestination", "CreateOrOverwriteLayer"):
                v = getattr(QgsVectorFileWriter, name, None)
                if v is not None:
                    opts.actionOnExistingFile = v
                    break
    except Exception:
        # Si no se puede fijar acción, seguimos; ya se limpian archivos y se descargan capas antes.
        pass

    # Pequeño respiro para liberar locks (Windows)
    QApplication.processEvents()
    time.sleep(0.05)

    res_tuple = QgsVectorFileWriter.writeAsVectorFormatV3(
        tmp_layer,
        out_shp_path,
        QgsCoordinateTransformContext(),
        opts
    )
    if isinstance(res_tuple, tuple):
        err = res_tuple[0]
        out_path_load = res_tuple[1] if len(res_tuple) > 1 and isinstance(res_tuple[1], str) and res_tuple[1] else out_shp_path
    else:
        err = res_tuple
        out_path_load = out_shp_path
    if err != QgsVectorFileWriter.NoError:
        # Retry corto por si el lock se liberó recién
        QApplication.processEvents()
        time.sleep(0.1)
        res_tuple = QgsVectorFileWriter.writeAsVectorFormatV3(
            tmp_layer,
            out_shp_path,
            QgsCoordinateTransformContext(),
            opts
        )
        if isinstance(res_tuple, tuple):
            err = res_tuple[0]
            out_path_load = res_tuple[1] if len(res_tuple) > 1 and isinstance(res_tuple[1], str) and res_tuple[1] else out_shp_path
        else:
            err = res_tuple
            out_path_load = out_shp_path
        if err != QgsVectorFileWriter.NoError:
            # Intento 2: processing con overwrite en el context
            context = QgsProcessingContext()
            context.setProject(QgsProject.instance())
            # Forzar overwrite según API disponible en la versión
            if hasattr(context, "setOverwriteOutputs"):
                context.setOverwriteOutputs(True)
            elif hasattr(QgsProcessingContext, "FlagOverwriteOutputs"):
                context.setFlags(context.flags() | QgsProcessingContext.FlagOverwriteOutputs)
            fbk = QgsProcessingFeedback()
            try:
                processing.run(
                    "native:savefeatures",
                    {"INPUT": tmp_layer, "OUTPUT": out_shp_path},
                    context=context,
                    feedback=fbk
                )
                out_path_load = out_shp_path
            except Exception as e2:
                raise RuntimeError(f"Error al escribir shapefile destino: {out_shp_path} (writer={err})") from e2

    # Verificación final: si quedó un directorio con nombre .shp por error, es fallo
    if os.path.isdir(out_shp_path):
        raise RuntimeError(f"Ruta de salida inválida (quedó como directorio): {out_shp_path}")

    # 3) Cargar la capa desde disco (usar el mismo nombre seguro)
    # Cargar la capa desde disco
    layer_name = os.path.splitext(os.path.basename(out_path_load))[0]
    dst = QgsVectorLayer(out_path_load, layer_name, "ogr")
    # Asegurar CRS en la capa cargada
    try:
        if not dst.crs().isValid():
            dst.setCrs(QgsProject.instance().crs())
    except Exception:
        pass
    if not dst.isValid():
        raise RuntimeError(f"No se pudo cargar la capa destino: {out_shp_path}")

    return dst

def _add_fields_with_alias__pf(dst: QgsVectorLayer, fields_defs: List[Dict[str, object]]) -> None:
    """
    fields_defs: [{"name": "P_Activa", "alias": "P.Activa"}, ...]
    Todos los campos se crean como STRING (compatibilidad plena con Shapefile y diseño original).
    """
    if not fields_defs:
        return
    prov = dst.dataProvider()
    new_fields = []
    for fd in fields_defs:
        # Fuerza tipo STRING siempre; respeta len para series 24h en Shapefile.
        qf = QgsField(fd["name"], QVariant.String, "", int(fd.get("len", 80)))
        new_fields.append(qf)
    prov.addAttributes(new_fields)
    dst.updateFields()
    # Alias visibles (para mostrar el punto en “P.Activa”)
    for fd in fields_defs:
        alias = fd.get("alias")
        if alias:
            idx = dst.fields().indexOf(fd["name"])
            if idx >= 0:
                dst.setFieldAlias(idx, alias)

def _add_to_group__pf(dst: QgsVectorLayer, top: str, sub: str, visible_in_legend: bool = True) -> None:
    # Forzar CRS válido antes de agregar
    try:
        if not dst.crs().isValid():
            dst.setCrs(QgsProject.instance().crs())
    except Exception:
        pass
    QgsProject.instance().addMapLayer(dst, addToLegend=False)
    # Asegurar específicamente CALC/FLUJO DE POTENCIA
    subgrp = _ensure_calc_pf_group()
    node = QgsLayerTreeLayer(dst)
    try:
        node.setItemVisibilityChecked(visible_in_legend)
    except Exception:
        pass
    subgrp.insertChildNode(0, node)


SUMMARY_FIELDS__PF = [
    "fecha",
    "hora",
    "hora_res",
    "max_pu_v",
    "min_pu_v",
    "p_total",
    "q_total",
    "p_loss_tot",
    "q_loss_tot",
    "mode",
    "maxpu_24h",
    "minpu_24h",
    "ptot_24h",
    "qtot_24h",
    "ploss_24h",
    "qloss_24h",
]

SUMMARY_24H_SERIES_FIELDS__PF = {
    "maxpu_24h",
    "minpu_24h",
    "ptot_24h",
    "qtot_24h",
    "ploss_24h",
    "qloss_24h",
}

SUMMARY_FIELD_FALLBACKS__PF = {
    "p_loss_tot": ("p_loss_total",),
    "q_loss_tot": ("q_loss_total",),
}

POWER_FLOW_SUMMARY_OVERLAY = None
POWER_FLOW_HOUR_OVERLAY = None


def _clear_canvas_widget_area__pf(widget, padding=32):
    if widget is None:
        return
    try:
        canvas = widget.parentWidget()
        if canvas is None:
            return
        rect = widget.geometry().adjusted(-padding, -padding, padding, padding)
        canvas.update(rect)
        QApplication.processEvents()
    except RuntimeError:
        pass
    except Exception:
        pass


def _cleanup_stale_power_flow_overlay_frames__pf():
    try:
        canvas = iface.mapCanvas()
        active_frames = set()
        for overlay in (POWER_FLOW_SUMMARY_OVERLAY, POWER_FLOW_HOUR_OVERLAY):
            frame = getattr(overlay, "frame", None)
            if frame is not None:
                active_frames.add(frame)
        for child in canvas.findChildren(QFrame):
            if child.objectName() not in ("openreidPowerFlowSummaryOverlay", "openreidPowerFlowHourOverlay"):
                continue
            if child in active_frames:
                continue
            _clear_canvas_widget_area__pf(child)
            try:
                child.hide()
                child.deleteLater()
            except RuntimeError:
                pass
        QApplication.processEvents()
    except Exception:
        pass


def _format_summary_number(value, decimals=4):
    try:
        return f"{float(value):.{decimals}f}"
    except Exception:
        return ""


def _call_dss_value(obj, attr, default=None):
    try:
        value = getattr(obj, attr)
        return value() if callable(value) else value
    except Exception:
        return default


def _collect_power_flow_summary(dss_instance):
    now = datetime.now()
    dss_obj = getattr(dss_instance, "dssObj", None)
    solution = getattr(dss_instance, "dssSolution", None)

    pu_values = [_safe_float(v, None) for v in _values_list(_call_dss_value(dss_obj, "BusVMagPU", []))]
    pu_values = [v for v in pu_values if v is not None and v > 0]

    total_power = _call_dss_value(dss_obj, "TotalPower", 0j)
    total_losses = _call_dss_value(dss_obj, "Losses", 0j)

    return {
        "fecha": now.strftime("%Y-%m-%d"),
        "hora": now.strftime("%H:%M:%S"),
        "max_pu_v": _format_summary_number(max(pu_values), 4) if pu_values else "",
        "min_pu_v": _format_summary_number(min(pu_values), 4) if pu_values else "",
        "p_total": _format_summary_number(abs(_safe_float(getattr(total_power, "real", 0.0))) / 1000.0, 4),
        "q_total": _format_summary_number(abs(_safe_float(getattr(total_power, "imag", 0.0))) / 1000.0, 4),
        "p_loss_tot": _format_summary_number(_safe_float(getattr(total_losses, "real", 0.0)) / 1000000.0, 4),
        "q_loss_tot": _format_summary_number(_safe_float(getattr(total_losses, "imag", 0.0)) / 1000000.0, 4),
        "mode": _safe_str_attr(solution, "Mode_str"),
    }


def _summary_layer_defs__pf():
    return [
        {
            "name": field_name,
            "alias": field_name,
            "len": 254 if field_name in SUMMARY_24H_SERIES_FIELDS__PF else 80,
        }
        for field_name in SUMMARY_FIELDS__PF
    ]


def _new_no_geometry_summary_layer__pf():
    layer = QgsVectorLayer("None", "sumario", "memory")
    if not layer.isValid():
        layer = QgsVectorLayer("NoGeometry", "sumario", "memory")
    if not layer.isValid():
        raise RuntimeError("No se pudo crear la capa tabular de sumario.")
    layer.dataProvider().addAttributes([
        QgsField(
            name,
            QVariant.String,
            "",
            254 if name in SUMMARY_24H_SERIES_FIELDS__PF else 80,
        )
        for name in SUMMARY_FIELDS__PF
    ])
    layer.updateFields()
    return layer


def _summary_data_from_24h_results__pf(hourly_results, hour=0):
    try:
        selected_hour = max(0, min(23, int(hour)))
    except Exception:
        selected_hour = 0

    summaries = []
    for hour_results in list(hourly_results or [])[:24]:
        summary = hour_results.get("__summary__", {}) if isinstance(hour_results, dict) else {}
        summaries.append(summary if isinstance(summary, dict) else {})

    base = dict(summaries[selected_hour]) if selected_hour < len(summaries) else {}
    base["hora_res"] = f"{selected_hour:02d}:00"
    base["maxpu_24h"] = _format_24h_series(summary.get("max_pu_v", "") for summary in summaries)
    base["minpu_24h"] = _format_24h_series(summary.get("min_pu_v", "") for summary in summaries)
    base["ptot_24h"] = _format_24h_series(summary.get("p_total", "") for summary in summaries)
    base["qtot_24h"] = _format_24h_series(summary.get("q_total", "") for summary in summaries)
    base["ploss_24h"] = _format_24h_series(summary.get("p_loss_tot", "") for summary in summaries)
    base["qloss_24h"] = _format_24h_series(summary.get("q_loss_tot", "") for summary in summaries)
    return base


def _add_summary_feature__pf(layer, summary_data):
    _truncate_layer_features__pf(layer)
    feature = QgsFeature(layer.fields())
    attrs = []
    for name in layer.fields().names():
        value = summary_data.get(name, "")
        if value == "":
            for fallback in SUMMARY_FIELD_FALLBACKS__PF.get(name, ()):
                value = summary_data.get(fallback, "")
                if value != "":
                    break
        attrs.append(str(value))
    feature.setAttributes(attrs)
    layer.startEditing()
    layer.addFeature(feature)
    layer.commitChanges()
    layer.updateExtents()


def _ensure_layer_in_pf_group__pf(layer, visible=True):
    group = _ensure_calc_pf_group()
    if layer.id() not in QgsProject.instance().mapLayers():
        QgsProject.instance().addMapLayer(layer, addToLegend=False)
    nodes = [node for node in group.findLayers() if node.layer() == layer]
    if not nodes:
        node = QgsLayerTreeLayer(layer)
        group.insertChildNode(0, node)
        nodes = [node]
    for node in nodes:
        try:
            node.setItemVisibilityChecked(visible)
        except Exception:
            pass


def create_or_update_summary_layer__pf(summary_data):
    base_dir = _project_base_dir__pf()
    out_dir = os.path.normpath(os.path.join(base_dir, "CALC", "POWER_FLOW"))
    _ensure_parent_dirs_strict__pf(os.path.join(out_dir, "sumario.shp"))
    _ensure_dir__pf(out_dir)
    out_path = os.path.normpath(os.path.join(out_dir, "sumario.shp"))
    dbf_path = os.path.splitext(out_path)[0] + ".dbf"

    layer = _find_loaded_layer_by_source__pf(out_path) or _find_loaded_layer_by_source__pf(dbf_path)
    if layer is None:
        for candidate in (out_path, dbf_path):
            if os.path.exists(candidate):
                layer = QgsVectorLayer(candidate, "sumario", "ogr")
                if layer.isValid():
                    break
                layer = None

    if layer is not None and layer.isValid():
        _ensure_result_fields__pf(layer, _summary_layer_defs__pf())
        _add_summary_feature__pf(layer, summary_data)
        _ensure_layer_in_pf_group__pf(layer, visible=True)
        return layer

    _remove_layer_by_datasource__pf(out_path)
    _remove_layer_by_datasource__pf(dbf_path)
    _clean_shapefile_set__(out_path)

    tmp_layer = _new_no_geometry_summary_layer__pf()
    _add_summary_feature__pf(tmp_layer, summary_data)

    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = "ESRI Shapefile"
    res_tuple = QgsVectorFileWriter.writeAsVectorFormatV3(
        tmp_layer,
        out_path,
        QgsCoordinateTransformContext(),
        opts,
    )
    err = res_tuple[0] if isinstance(res_tuple, tuple) else res_tuple
    if err != QgsVectorFileWriter.NoError:
        raise RuntimeError(f"Error al escribir shapefile de sumario: {out_path}")

    load_path = out_path if os.path.exists(out_path) else dbf_path
    layer = QgsVectorLayer(load_path, "sumario", "ogr")
    if not layer.isValid():
        raise RuntimeError(f"No se pudo cargar la capa sumario: {load_path}")
    _ensure_layer_in_pf_group__pf(layer, visible=True)
    return layer


def _summary_layer__pf():
    layers = QgsProject.instance().mapLayersByName("sumario")
    return layers[0] if layers else None


def _layer_tree_node_visible__pf(node):
    if node is None:
        return False
    try:
        return bool(node.isVisible())
    except Exception:
        pass
    current = node
    while current is not None:
        try:
            if not current.itemVisibilityChecked():
                return False
        except Exception:
            pass
        try:
            current = current.parent()
        except Exception:
            current = None
    return True


def _summary_layer_visible__pf(layer):
    if layer is None:
        return False
    node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
    return _layer_tree_node_visible__pf(node)


def _read_summary_data_from_layer__pf(layer):
    if layer is None:
        return {}
    for feature in layer.getFeatures():
        field_names = feature.fields().names()
        data = {}
        for name in SUMMARY_FIELDS__PF:
            source_name = name if name in field_names else ""
            if not source_name:
                for fallback in SUMMARY_FIELD_FALLBACKS__PF.get(name, ()):
                    if fallback in field_names:
                        source_name = fallback
                        break
            data[name] = str(feature[source_name]) if source_name and feature[source_name] is not None else ""
        return data
    return {}


def _summary_text_row__pf(label, value, unit=""):
    text = f"{value} {unit}".strip()
    return f"{label:<11}{text:>13}"


def _summary_display_value__pf(value, fallback="--"):
    text = str(value or "").strip()
    return fallback if text in ("", "NULL", "null", "None") else text


def _format_summary_overlay_text__pf(summary_data):
    if not summary_data:
        return ""
    max_pu = summary_data.get("max_pu_v", "")
    min_pu = summary_data.get("min_pu_v", "")
    result_hour = _summary_display_value__pf(summary_data.get("hora_res", "") or summary_data.get("hora", ""))
    return "\n".join([
        "FLUJO DE POTENCIA",
        _summary_text_row__pf("Modo", summary_data.get("mode", "") or "--"),
        _summary_text_row__pf("Fecha", summary_data.get("fecha", "")),
        _summary_text_row__pf("Hora", result_hour),
        _summary_text_row__pf("Max pu", max_pu),
        _summary_text_row__pf("Min pu", min_pu),
        _summary_text_row__pf("P total", summary_data.get("p_total", ""), "MW"),
        _summary_text_row__pf("Q total", summary_data.get("q_total", ""), "Mvar"),
        _summary_text_row__pf("P perdidas", summary_data.get("p_loss_tot", ""), "MW"),
        _summary_text_row__pf("Q perdidas", summary_data.get("q_loss_tot", ""), "Mvar"),
    ])


class PowerFlowSummaryOverlay(QObject):
    def __init__(self, canvas):
        super().__init__(canvas)
        self.canvas = canvas
        self.frame = QFrame(canvas)
        self.frame.setObjectName("openreidPowerFlowSummaryOverlay")
        self.frame.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self.frame.setStyleSheet(
            "QFrame#openreidPowerFlowSummaryOverlay {"
            "background-color: rgb(230, 230, 230);"
            "border: 1px solid rgb(160, 160, 160);"
            "border-radius: 10px;"
            "}"
            "QLabel { color: #202020; padding: 0px; }"
        )
        shadow = QGraphicsDropShadowEffect(self.frame)
        shadow.setBlurRadius(26)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(0, 0, 0, 165))
        self.frame.setGraphicsEffect(shadow)
        layout = QVBoxLayout(self.frame)
        layout.setContentsMargins(12, 12, 12, 10)
        layout.setSpacing(1)
        self.frame.setFixedSize(220, 188)
        fixed_font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        fixed_font.setPointSize(9)

        self.title_label = QLabel("FLUJO DE POTENCIA", self.frame)
        self.title_label.setFont(fixed_font)
        self.title_label.setAlignment(Qt.AlignLeft)
        layout.addWidget(self.title_label)

        self.value_labels = {}
        self.hour_value_label = None
        self.hour_controls = None
        self.hour_prev_button = None
        self.hour_next_button = None

        for label, key in (
            ("Modo", "mode"),
            ("Fecha", "fecha"),
            ("Hora", "hora"),
            ("Max pu", "max_pu_v"),
            ("Min pu", "min_pu_v"),
            ("P total", "p_total"),
            ("Q total", "q_total"),
            ("P perdidas", "p_loss_tot"),
            ("Q perdidas", "q_loss_tot"),
        ):
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            label_widget = QLabel(label, self.frame)
            label_widget.setFont(fixed_font)
            label_widget.setFixedWidth(82)
            label_widget.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            row.addWidget(label_widget)

            if key == "hora":
                hour_box = QHBoxLayout()
                hour_box.setContentsMargins(0, 0, 0, 0)
                hour_box.setSpacing(4)
                self.hour_prev_button = QPushButton("<", self.frame)
                self.hour_next_button = QPushButton(">", self.frame)
                for button in (self.hour_prev_button, self.hour_next_button):
                    button.setFixedSize(24, 20)
                    button.setStyleSheet(
                        "QPushButton { background-color: rgb(242, 242, 242); border: 1px solid rgb(145, 145, 145); border-radius: 6px; color: #202020; font-weight: 700; }"
                        "QPushButton:hover { background-color: rgb(250, 250, 250); }"
                    )
                self.hour_value_label = QLabel("--", self.frame)
                self.hour_value_label.setFont(fixed_font)
                self.hour_value_label.setAlignment(Qt.AlignCenter)
                self.hour_value_label.setFixedWidth(48)
                hour_box.addWidget(self.hour_prev_button)
                hour_box.addWidget(self.hour_value_label)
                hour_box.addWidget(self.hour_next_button)
                self.hour_controls = QWidget(self.frame)
                self.hour_controls.setLayout(hour_box)
                self.hour_controls.setFixedWidth(104)
                row.addWidget(self.hour_controls, 1, Qt.AlignRight)
                self.value_labels[key] = self.hour_value_label
                self.hour_prev_button.clicked.connect(lambda: update_power_flow_hour((POWER_FLOW_SELECTED_HOUR - 1) % 24))
                self.hour_next_button.clicked.connect(lambda: update_power_flow_hour((POWER_FLOW_SELECTED_HOUR + 1) % 24))
            else:
                value_widget = QLabel("", self.frame)
                value_widget.setFont(fixed_font)
                value_widget.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                row.addWidget(value_widget, 1)
                self.value_labels[key] = value_widget
            layout.addLayout(row)
        self.frame.hide()
        self.canvas.installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj == self.canvas and event.type() == QEvent.Resize:
            try:
                self.reposition()
            except RuntimeError:
                pass
        return False

    def set_text(self, text):
        if not self.frame:
            return
        if not text:
            self.hide()
            return
        try:
            # Compatible fallback; normal updates use set_summary_data().
            self.title_label.setText(str(text))
            self.reposition()
            self.frame.show()
            reposition_power_flow_hour_overlay()
            raise_power_flow_overlays()
        except RuntimeError:
            self.frame = None

    def set_summary_data(self, summary_data):
        if not self.frame:
            return
        if not summary_data:
            self.hide()
            return
        try:
            result_hour = _summary_display_value__pf(summary_data.get("hora_res", "") or summary_data.get("hora", ""))
            has_24h = power_flow_hour_control_available()
            values = {
                "mode": summary_data.get("mode", "") or "--",
                "fecha": summary_data.get("fecha", ""),
                "hora": result_hour,
                "max_pu_v": summary_data.get("max_pu_v", ""),
                "min_pu_v": summary_data.get("min_pu_v", ""),
                "p_total": f"{summary_data.get('p_total', '')} MW".strip(),
                "q_total": f"{summary_data.get('q_total', '')} Mvar".strip(),
                "p_loss_tot": f"{summary_data.get('p_loss_tot', '')} MW".strip(),
                "q_loss_tot": f"{summary_data.get('q_loss_tot', '')} Mvar".strip(),
            }
            for key, value in values.items():
                label = self.value_labels.get(key)
                if label is not None:
                    label.setText(_summary_display_value__pf(value, ""))
            if self.hour_prev_button is not None and self.hour_next_button is not None:
                self.hour_prev_button.setVisible(has_24h)
                self.hour_next_button.setVisible(has_24h)
                if self.hour_controls is not None:
                    self.hour_controls.setVisible(True)
            self.reposition()
            self.frame.show()
            raise_power_flow_overlays()
        except RuntimeError:
            self.frame = None

    def reposition(self):
        if not self.frame:
            return
        try:
            margin = 16
            x = margin
            y = max(margin, self.canvas.height() - self.frame.height() - margin)
            self.frame.move(x, y)
        except RuntimeError:
            self.frame = None

    def hide(self):
        try:
            _clear_canvas_widget_area__pf(self.frame)
            self.frame.hide()
            reposition_power_flow_hour_overlay()
            QApplication.processEvents()
        except RuntimeError:
            self.frame = None
        except Exception:
            pass

    def destroy(self):
        try:
            self.canvas.removeEventFilter(self)
        except Exception:
            pass
        frame = self.frame
        self.frame = None
        try:
            _clear_canvas_widget_area__pf(frame)
            frame.hide()
            frame.deleteLater()
            QApplication.processEvents()
        except Exception:
            pass


class PowerFlowHourOverlay(QObject):
    def __init__(self, canvas):
        super().__init__(canvas)
        self.canvas = canvas
        self.frame = QFrame(canvas)
        self.frame.setObjectName("openreidPowerFlowHourOverlay")
        self.frame.setStyleSheet(
            "QFrame#openreidPowerFlowHourOverlay {"
            "background-color: rgb(230, 230, 230);"
            "border: 1px solid rgb(160, 160, 160);"
            "border-radius: 10px;"
            "}"
            "QPushButton {"
            "background-color: rgb(242, 242, 242);"
            "border: 1px solid rgb(145, 145, 145);"
            "border-radius: 8px;"
            "color: #202020;"
            "font-weight: 800;"
            "min-width: 28px;"
            "min-height: 24px;"
            "}"
            "QPushButton:hover { background-color: rgb(250, 250, 250); }"
            "QLabel { color: #202020; padding: 0 8px; }"
        )
        shadow = QGraphicsDropShadowEffect(self.frame)
        shadow.setBlurRadius(26)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(0, 0, 0, 165))
        self.frame.setGraphicsEffect(shadow)

        layout = QHBoxLayout(self.frame)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(6)
        self.frame.setFixedSize(176, 42)

        self.prev_button = QPushButton("<", self.frame)
        self.next_button = QPushButton(">", self.frame)
        self.label = QLabel(self.frame)
        fixed_font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        fixed_font.setPointSize(10)
        fixed_font.setBold(True)
        self.label.setFont(fixed_font)
        self.label.setAlignment(Qt.AlignCenter)

        layout.addWidget(self.prev_button)
        layout.addWidget(self.label)
        layout.addWidget(self.next_button)

        self.prev_button.clicked.connect(lambda: self.change_hour(-1))
        self.next_button.clicked.connect(lambda: self.change_hour(1))
        self.frame.hide()
        self.canvas.installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj == self.canvas and event.type() == QEvent.Resize:
            try:
                self.reposition()
            except RuntimeError:
                pass
        return False

    def change_hour(self, step):
        try:
            hour = (int(POWER_FLOW_SELECTED_HOUR) + int(step)) % 24
        except Exception:
            hour = 0
        update_power_flow_hour(hour)
        self.set_hour(hour)

    def set_hour(self, hour):
        if not self.frame:
            return
        try:
            hour = max(0, min(23, int(hour)))
        except Exception:
            hour = 0
        try:
            self.label.setText(f"Hora {hour:02d}:00")
            self.reposition()
        except RuntimeError:
            self.frame = None

    def show_hour(self, hour):
        if not self.frame:
            return
        self.set_hour(hour)
        try:
            self.frame.show()
            self.reposition()
            raise_power_flow_overlays()
        except RuntimeError:
            self.frame = None

    def reposition(self):
        if not self.frame:
            return
        try:
            margin = 16
            gap = 28
            summary = POWER_FLOW_SUMMARY_OVERLAY
            summary_frame = getattr(summary, "frame", None)
            try:
                summary_visible = summary_frame is not None and summary_frame.isVisible()
            except RuntimeError:
                summary_visible = False
            if summary_visible:
                x = summary_frame.x() + summary_frame.width() + gap
                y = summary_frame.y() + summary_frame.height() - self.frame.height()
            else:
                x = margin
                y = self.canvas.height() - self.frame.height() - margin
            max_x = max(margin, self.canvas.width() - self.frame.width() - margin)
            self.frame.move(min(max(x, margin), max_x), max(margin, y))
        except RuntimeError:
            self.frame = None

    def hide(self):
        try:
            _clear_canvas_widget_area__pf(self.frame)
            self.frame.hide()
            QApplication.processEvents()
        except RuntimeError:
            self.frame = None
        except Exception:
            pass

    def destroy(self):
        try:
            self.canvas.removeEventFilter(self)
        except Exception:
            pass
        frame = self.frame
        self.frame = None
        try:
            _clear_canvas_widget_area__pf(frame)
            frame.hide()
            frame.deleteLater()
            QApplication.processEvents()
        except Exception:
            pass


def init_power_flow_hour_overlay():
    global POWER_FLOW_HOUR_OVERLAY
    _cleanup_stale_power_flow_overlay_frames__pf()
    if POWER_FLOW_HOUR_OVERLAY is None:
        POWER_FLOW_HOUR_OVERLAY = PowerFlowHourOverlay(iface.mapCanvas())
    refresh_power_flow_hour_overlay()


def refresh_power_flow_hour_overlay():
    if POWER_FLOW_HOUR_OVERLAY is None:
        return
    POWER_FLOW_HOUR_OVERLAY.hide()


def reposition_power_flow_hour_overlay():
    if POWER_FLOW_HOUR_OVERLAY is not None:
        try:
            POWER_FLOW_HOUR_OVERLAY.reposition()
        except RuntimeError:
            pass


def raise_power_flow_overlays():
    summary_frame = getattr(POWER_FLOW_SUMMARY_OVERLAY, "frame", None)
    hour_frame = getattr(POWER_FLOW_HOUR_OVERLAY, "frame", None)
    try:
        if summary_frame is not None and summary_frame.isVisible():
            summary_frame.raise_()
    except RuntimeError:
        pass
    except Exception:
        pass
    try:
        if hour_frame is not None and hour_frame.isVisible():
            hour_frame.raise_()
    except RuntimeError:
        pass
    except Exception:
        pass


def destroy_power_flow_hour_overlay():
    global POWER_FLOW_HOUR_OVERLAY
    if POWER_FLOW_HOUR_OVERLAY is not None:
        POWER_FLOW_HOUR_OVERLAY.destroy()
        POWER_FLOW_HOUR_OVERLAY = None


def init_power_flow_summary_overlay():
    global POWER_FLOW_SUMMARY_OVERLAY
    _cleanup_stale_power_flow_overlay_frames__pf()
    if POWER_FLOW_SUMMARY_OVERLAY is None:
        POWER_FLOW_SUMMARY_OVERLAY = PowerFlowSummaryOverlay(iface.mapCanvas())
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        for signal_owner, signal_name in (
            (root, "visibilityChanged"),
            (project, "layersAdded"),
            (project, "layersWillBeRemoved"),
            (project, "layerWillBeRemoved"),
        ):
            try:
                getattr(signal_owner, signal_name).connect(lambda *args: update_power_flow_summary_overlay())
            except Exception:
                pass
    update_power_flow_summary_overlay()


def update_power_flow_summary_overlay():
    global POWER_FLOW_SUMMARY_OVERLAY
    if POWER_FLOW_SUMMARY_OVERLAY is None:
        return
    layer = _summary_layer__pf()
    if not _summary_layer_visible__pf(layer):
        POWER_FLOW_SUMMARY_OVERLAY.hide()
        refresh_power_flow_hour_overlay()
        return
    POWER_FLOW_SUMMARY_OVERLAY.set_summary_data(_read_summary_data_from_layer__pf(layer))
    refresh_power_flow_hour_overlay()


def _power_flow_group__pf():
    calc_group = next((g for g in QgsProject.instance().layerTreeRoot().findGroups() if g.name() == "CALC"), None)
    if calc_group is None:
        return None
    return next((g for g in calc_group.findGroups() if g.name() == "FLUJO DE POTENCIA"), None)


def _power_flow_group_visible__pf():
    return _layer_tree_node_visible__pf(_power_flow_group__pf())


def _layer_has_fields__pf(layer_name, required_fields):
    for layer in QgsProject.instance().mapLayersByName(layer_name):
        try:
            names = set(layer.fields().names())
            if not all(field_name in names for field_name in required_fields):
                continue
            for feature in layer.getFeatures():
                if any(str(feature[field_name]).strip() not in ("", "NULL", "null", "None") for field_name in required_fields):
                    return True
        except Exception:
            pass
    return False


def _looks_like_24h_series__pf(value):
    text = str(value or "").strip()
    if not text or text in ("NULL", "null", "None"):
        return False
    parts = text.split(",")
    return len(parts) >= 24 and any(part.strip() for part in parts[:24])


def _layer_has_24h_series__pf(layer_name, series_fields):
    for layer in QgsProject.instance().mapLayersByName(layer_name):
        try:
            field_names = set(layer.fields().names())
            available_fields = [field_name for field_name in series_fields if field_name in field_names]
            if not available_fields:
                continue
            for feature in layer.getFeatures():
                if any(_looks_like_24h_series__pf(feature[field_name]) for field_name in available_fields):
                    return True
        except Exception:
            pass
    return False


def _clear_layer_fields__pf(layer, field_names):
    if not layer or not layer.isValid():
        return False
    fields = layer.fields()
    field_indexes = [fields.indexFromName(field_name) for field_name in field_names]
    field_indexes = [field_idx for field_idx in field_indexes if field_idx >= 0]
    if not field_indexes:
        return False
    changes = {}
    for feature in layer.getFeatures():
        changes[feature.id()] = {field_idx: "" for field_idx in field_indexes}
    if not changes:
        return False
    if layer.dataProvider().changeAttributeValues(changes):
        return True
    layer.startEditing()
    for fid, attr_changes in changes.items():
        for field_idx, value in attr_changes.items():
            layer.changeAttributeValue(fid, field_idx, value)
    return bool(layer.commitChanges())


def _clear_power_flow_24h_series__pf():
    project = QgsProject.instance()
    updated_layers = []
    for layer in project.mapLayersByName("v_en_nodos"):
        if _clear_layer_fields__pf(layer, ("pu1_24h",)):
            updated_layers.append(layer)
    for layer in project.mapLayersByName("flujo_en_lineas"):
        if _clear_layer_fields__pf(layer, ("P_24h", "Q_24h")):
            updated_layers.append(layer)
    for layer in project.mapLayersByName("flujo_en_cargas"):
        if _clear_layer_fields__pf(layer, ("P_24h", "Q_24h")):
            updated_layers.append(layer)
    for layer in project.mapLayersByName("sumario"):
        if _clear_layer_fields__pf(layer, ("maxpu_24h", "minpu_24h", "ptot_24h", "qtot_24h", "ploss_24h", "qloss_24h")):
            updated_layers.append(layer)
    for layer in updated_layers:
        layer.triggerRepaint()
    return bool(updated_layers)


def has_power_flow_24h_results():
    return (
        _layer_has_24h_series__pf("v_en_nodos", ("pu1_24h",))
        or _layer_has_24h_series__pf("flujo_en_lineas", ("P_24h", "Q_24h"))
        or _layer_has_24h_series__pf("flujo_en_cargas", ("P_24h", "Q_24h"))
        or _layer_has_24h_series__pf("sumario", ("maxpu_24h", "ptot_24h"))
    )


def power_flow_hour_control_available():
    return has_power_flow_24h_results() and _power_flow_group_visible__pf()


def refresh_power_flow_hour_control():
    panel = CURRENT_PANEL
    if panel is not None and hasattr(panel, "refresh_powerflow_hour_selector"):
        panel.refresh_powerflow_hour_selector()
    refresh_power_flow_hour_overlay()


def _connect_power_flow_hour_control_signals():
    project = QgsProject.instance()
    root = project.layerTreeRoot()
    for signal_owner, signal_name in (
        (root, "visibilityChanged"),
        (project, "layersAdded"),
        (project, "layersWillBeRemoved"),
        (project, "layerWillBeRemoved"),
    ):
        try:
            getattr(signal_owner, signal_name).connect(lambda *args: refresh_power_flow_hour_control())
        except Exception:
            pass


def destroy_power_flow_summary_overlay():
    global POWER_FLOW_SUMMARY_OVERLAY
    destroy_power_flow_hour_overlay()
    if POWER_FLOW_SUMMARY_OVERLAY is not None:
        POWER_FLOW_SUMMARY_OVERLAY.destroy()
        POWER_FLOW_SUMMARY_OVERLAY = None


def clone_layer_for_results__pf(
    src_layer: QgsVectorLayer,
    fields_to_keep: List[str],
    result_fields_defs: List[Dict[str, object]],
    out_name: str,
    out_subdir_rel: str = "CALC/POWER_FLOW",
    legend_top: str = "CALC",
    legend_sub: str = "FLUJO DE POTENCIA",
    style_name: Optional[str] = None,
    visible_in_legend: bool = True,
) -> QgsVectorLayer:
    base_dir = _project_base_dir__pf()
    out_dir = os.path.normpath(os.path.join(base_dir, out_subdir_rel))
    _ensure_parent_dirs_strict__pf(os.path.join(out_dir, "dummy.shp"))  # fuerza a carpeta toda la jerarquía
    _ensure_dir__pf(out_dir)
    out_path = os.path.normpath(os.path.join(out_dir, f"{out_name}.shp"))

    # --- FAST PATH de reuso si ya existe el shapefile/capa ---
    loaded = _find_loaded_layer_by_source__pf(out_path)
    if os.path.exists(out_path) or loaded is not None:
        # Cargar si no está cargada
        vdst = loaded or QgsVectorLayer(out_path, os.path.splitext(os.path.basename(out_path))[0], "ogr")
        if not vdst or not vdst.isValid():
            # Si por alguna razón no se puede cargar, caemos al camino "lento" de recrear
            pass
        else:
            # Forzar CRS si falta
            try:
                if not vdst.crs().isValid():
                    vdst.setCrs(QgsProject.instance().crs())
            except Exception:
                pass
            # Asegurar que esté en la leyenda bajo CALC/FLUJO DE POTENCIA
            sub = _get_or_create_calc_subgroup__pf(legend_top, legend_sub)
            existing_nodes = [n for n in sub.findLayers() if n.layer() == vdst]
            if not existing_nodes:
                QgsProject.instance().addMapLayer(vdst, addToLegend=False)
                node = QgsLayerTreeLayer(vdst)
                try:
                    node.setItemVisibilityChecked(visible_in_legend)
                except Exception:
                    pass
                sub.insertChildNode(0, node)
            else:
                # En recálculos, preservar la visibilidad elegida por el usuario.
                pass
            # Reusar: limpiar features y asegurar campos de resultados
            _truncate_layer_features__pf(vdst)
            _ensure_result_fields__pf(vdst, result_fields_defs)
            # Repoblar con geometría + campos base desde la capa fuente
            _sync_base_features_from_src__pf(vdst, src_layer, fields_to_keep)
            # Aplicar estilo si corresponde (sin recrear archivos)
            if style_name:
                _apply_named_style_if_exists__pf(vdst, style_name)
            return vdst

    # Si ya hay una capa usando ese .shp, quitarla para liberar locks
    _remove_layer_by_datasource__pf(out_path)

    # Si existe un directorio colisionando con el path del archivo, retirarlo
    if os.path.isdir(out_path):
        try:
            os.rmdir(out_path)
        except Exception:
            try:
                os.rename(out_path, out_path + ".old")
            except Exception:
                raise RuntimeError(f"No se pudo preparar la ruta de salida: {out_path}")

    _unload_layers_using_path__(out_path)
    _clean_shapefile_set__(out_path)
    dst = _retain_fields_to_shp__pf(src_layer, fields_to_keep, out_path)
    _add_fields_with_alias__pf(dst, result_fields_defs)
    _add_to_group__pf(dst, legend_top, legend_sub, visible_in_legend=visible_in_legend)
    _apply_named_style_if_exists__pf(dst, style_name=style_name or out_name)
    return dst

class DSS():
    def __init__(self, end_modelo_DSS):
        if _altdss_base is None:
            raise RuntimeError(
                "OpenDSS requiere el paquete AltDSS-Python en el Python de QGIS.\n"
                "Instálelo con: python -m pip install altdss"
            )
        self.end_modelo_DSS = end_modelo_DSS
        self.dssObj = _altdss_base.NewContext()
        self._active_bus = None
        self._active_element = None
        self._refresh_interfaces()

    def _collection(self, *names):
        for name in names:
            try:
                value = getattr(self.dssObj, name)
                if value is not None:
                    return value
            except Exception:
                pass
        return None

    def _refresh_interfaces(self):
        self.dssText = self.dssObj
        self.dssSolution = self._collection("Solution")
        self.dssSettings = self._collection("Settings")
        self.dssBus = self._collection("Bus")
        self.dssLines = self._collection("Line", "Lines")
        self.dssTransformers = self._collection("Transformer", "Transformers")
        self.dssLoads = self._collection("Load", "Loads")
        self.dssRelays = self._collection("Relay", "Relays")
        self.dssSwtControls = self._collection("SwtControl", "SwtControls")
        self.dssFuses = self._collection("Fuse", "Fuses")
        self.dssReclosers = self._collection("Recloser", "Reclosers")
        self.dssVsources = self._collection("Vsource", "Vsources")
        self.dssCapacitors = self._collection("Capacitor", "Capacitors")
        self.dssGenerators = self._collection("Generator", "Generators")
        self.dssPVSystems = self._collection("PVSystem", "PVSystems")
        self.dssLoadShapes = self._collection("LoadShape", "LoadShapes")
        self.dssLineCodes = self._collection("LineCode", "LineCodes")


    def version_DSS(self):
        return _safe_attr(self.dssObj, "Version", "AltDSS")

    def compilar_DSS(self):
        self.dssObj(f'clear\ncompile "{self.end_modelo_DSS}"')
        self._refresh_interfaces()

    def resolver_DSS_snapshot(self, multiplicador_carga, control_mode=None):
        effective_control_mode = resolve_control_mode("SNAPSHOT", control_mode)
        commands = [
            "Set Mode=SnapShot",
            f"Set ControlMode={effective_control_mode}",
            *solution_iteration_commands("SNAPSHOT"),
            "Reset Controls",
        ]
        self.dssObj("\n".join(commands))
        self.dssSolution.LoadMult = multiplicador_carga
        self.dssSolution.Solve()

    def activar_barra(self, nombre_barra):
        base_name = str(nombre_barra).split(".", 1)[0]
        self._active_bus = _find_dss_obj(self.dssBus, base_name)
        return _safe_str_attr(self._active_bus, "Name")

    def activar_elemento(self, nombre_elemento):
        cls, name = str(nombre_elemento).split(".", 1)
        collection = self._collection(cls, cls + "s")
        self._active_element = _find_dss_obj(collection, name)
        return _safe_str_attr(self._active_element, "Name")

    def obtener_barras_elemento(self):
        return _two_bus_names(self._active_element)
    
    def obtener_barra_elemento(self):
        return _first_bus_name(self._active_element)

    def resolver_DSS_daily_24h(self, multiplicador_carga, progress_callback=None, control_mode=None):
        effective_control_mode = resolve_control_mode("DAILY_24H", control_mode)
        commands = [
            "Set Mode=Daily",
            "Set Number=1",
            "Set Stepsize=1h",
            "Set Hour=0",
            "Set Sec=0",
            f"Set ControlMode={effective_control_mode}",
            *solution_iteration_commands("DAILY_24H"),
            "Reset Controls",
        ]
        self.dssObj("\n".join(commands))
        self.dssSolution.LoadMult = multiplicador_carga
        hourly_results = []
        for hour in range(24):
            self.dssObj(f"Set Hour={hour}\nSet Sec=0")
            self.dssSolution.Solve()
            try:
                if not self.dssSolution.Converged:
                    QgsMessageLog.logMessage(
                        f"Flujo 24 hs: OpenDSS no convergió en hora {hour}.",
                        "OpenREiD",
                        Qgis.Warning,
                    )
            except Exception:
                pass
            hour_results = _collect_dss_results(self)
            hour_results["__summary__"] = _collect_power_flow_summary(self)
            hour_results["__summary__"]["hora_res"] = f"{hour:02d}:00"
            hourly_results.append(hour_results)
            if progress_callback:
                progress_callback(hour + 1, 24)
        return hourly_results

    def exportar_CIM100(self, substation, geo, subgeo, output_xml_path):
        def _token(value):
            txt = str(value).strip()
            if " " in txt:
                return f'"{txt}"'
            return txt

        output_xml_path = str(output_xml_path).replace("\\", "/")
        cmd = (
            f"export cim100 substation={_token(substation)} geo={_token(geo)} "
            f"subgeo={_token(subgeo)} file=\"{output_xml_path}\""
        )
        self.dssObj(cmd)



class CustomToolbarPanel:
    def __init__(self, map_tool, node_layer, line_layer, generator_layer, pv_system_layer, load_layer, switch_layer, transformer_layer, et_layer, capacitor_layer, fuse_layer=None, recloser_layer=None, relay_layer=None):
        self.toolbox = None
        self.tool_buttons = []
        self.button_group = None
        self.map_tool = map_tool  # Referencia a la herramienta de mapa
        self.node_layer = node_layer  # Referencia a la capa de nodos
        self.line_layer = line_layer  # Referencia a la capa de lineas
        self.generator_layer = generator_layer  # Referencia a la capa de lineas
        self.pv_system_layer = pv_system_layer  # Referencia a la capa de sistemas fotovoltaicos
        self.load_layer = load_layer  # Referencia a la capa de cargas
        self.capacitor_layer = capacitor_layer  # Referencia a la capa de capacitores
        self.switch_layer = switch_layer  # Referencia a la capa de interruptores
        self.fuse_layer = fuse_layer  # Referencia a la capa de fusibles
        self.recloser_layer = recloser_layer  # Referencia a la capa de reconectadores
        self.relay_layer = relay_layer  # Referencia a la capa de relés
        self.transformer_layer = transformer_layer  # Referencia a la capa de transformadores
        self.et_layer = et_layer  # Referencia a la capa de estacion_transformadora
        self.voltage_action_group = None  # Grupo de acciones para seleccionar el voltaje
        self.current_visualization_mode = "Diagrama"  # Estado por defecto de visualización
        self.powerflow_hour_label = None
        self.powerflow_hour_combo = None
        self.powerflow_hour_label_action = None
        self.powerflow_hour_combo_action = None
        init_power_flow_summary_overlay()

    def init_panel(self):
        # Crear la caja de herramientas
        self.toolbox = QToolBar("OpenREiD_Edición")
        self.toolbox.setObjectName("OpenREiD_EditToolbar")
        self.toolbox.setIconSize(QSize(25, 25))  # Ajustar el tamaño del ícono según sea necesario
        iface.addToolBar(self.toolbox)

        # Obtener la ruta del directorio de trabajo actual
        iconos_dir = ICONOS_DIR

        #print(f"Path a los archivos de iconos: {iconos_dir}")

        # Lista de nombres de botones
        #button_names = ["Seleccion","Estacion_transformadora","Nodo","Linea", "Interruptor","Carga","Generador","Transformador","seta"]
        button_names = [
            ("Seleccion", "Seleccionar elementos en el mapa"),
            ("Estacion_transformadora", "Agregar una estación transformadora"),
            ("Nodo", "Agregar un nodo"),
            ("Linea", "Agregar una línea"),
            ("Interruptor", "Agregar un aparato de maniobra"),
            ("Carga", "Agregar una carga"),
            ("Capacitor", "Agregar un capacitor"),
            ("Generador", "Agregar un generador"),
            ("Sistema_fotovoltaico", "Agregar un sistema fotovoltaico"),
            ("Transformador", "Agregar un transformador"),
            ("Librerias", "Librerías de componentes"),
            ("DSS-import", "Importar desde dss"),
            ("DSS-export", "Exportar hacia dss"),
            ("Calcular", "Calcular"),
            ("Visualizar", "Cambiar visualización")
        ]
 
        # Agregar botones de opción a la caja de herramientas
        self.button_group = QButtonGroup()

        def create_handler(button_name, cursor_icon_path):
            def handler():
                if button_name.lower() == "librerias":
                    # Crear el menú desplegable
                    menu = QMenu()
                    
                    # Crear submenús para cada componente
                    components = {
                        "linecode": "Line Code",
                        "linegeometry": "Line Geometry",
                        "linespacing": "Line Spacing",
                        "wiredata": "Wire Data",
                        "cndata": "CNData",
                        "tsdata": "TSData",
                        "loadshape": "Load Shape",
                        "tshape": "T Shape",
                        "xycurve": "XY Curve",
                        "tcccurve": "TCC Curve",
                        "xfmrcode": "XfmrCode",  # <-- Nueva entrada
                        "settings": "Settings"
                    }

                    # Para mantener el orden y ubicar xfmrcode antes de settings
                    ordered_keys = [
                        "linecode",
                        "linegeometry",
                        "linespacing",
                        "wiredata",
                        "cndata",
                        "tsdata",
                        "loadshape",
                        "tshape",
                        "xycurve",
                        "tcccurve",
                        "xfmrcode",
                        "settings"
                    ]

                    for comp_name in ordered_keys:
                        comp_label = components[comp_name]
                        if comp_name == "settings":
                            # Para settings, crear una acción directa
                            settings_action = menu.addAction("Settings")
                            settings_action.triggered.connect(lambda checked: self.handle_library_action("settings", "edit"))
                        else:
                            # Para los demás componentes, mostrar submenú con Listar, Importar, Exportar y Crear
                            comp_menu = menu.addMenu(comp_label)
                            # --- LISTAR ---
                            list_action = comp_menu.addMenu("Listar")
                            list_action.aboutToShow.connect(lambda c=comp_name, m=list_action: self.show_list_library_items(c, m))
                            # --- IMPORTAR ---
                            import_action = comp_menu.addAction("Importar")
                            import_action.triggered.connect(lambda checked, c=comp_name: self.handle_library_action(c, "import"))
                            # --- EXPORTAR ---
                            export_action = comp_menu.addAction("Exportar")
                            export_action.triggered.connect(lambda checked, c=comp_name: self.handle_library_action(c, "export"))
                            # --- CREAR ---
                            create_action = comp_menu.addAction("Crear")
                            create_action.triggered.connect(lambda checked, c=comp_name: self.handle_library_action(c, "create"))
                    # Mostrar el menú debajo del botón
                    button = next((btn for btn in self.tool_buttons if btn.objectName() == "librerias"), None)
                    menu.exec_(button.mapToGlobal(button.rect().bottomLeft()))
                elif button_name.lower() == "interruptor":
                    menu = QMenu()
                    opciones = [
                        ("interruptor", "Interruptor"),
                        ("fusible", "Fusible"),
                        ("reconectador", "Reconectador"),
                        ("rele", "Relé"),
                    ]
                    for tipo, label in opciones:
                        action = menu.addAction(label)
                        action.triggered.connect(lambda checked=False, t=tipo: self.handle_apparatus_button_click(t, cursor_icon_path))
                    button = next((btn for btn in self.tool_buttons if btn.objectName() == "interruptor"), None)
                    if button:
                        menu.exec_(button.mapToGlobal(button.rect().bottomLeft()))
                elif button_name.lower() == "calcular":
                    # Crear el menú desplegable para los cálculos
                    menu = QMenu()
                    
                    # Acción para flujo de potencia instantáneo
                    snapshot_action = menu.addAction("Calcular flujo de potencia Instantáneo")
                    snapshot_action.triggered.connect(lambda checked: self.handle_powerflow_action("SNAPSHOT"))
                    
                    daily_24h_action = menu.addAction("Calcular flujo de potencia 24 hs")
                    daily_24h_action.triggered.connect(lambda checked: self.handle_powerflow_action("DAILY_24H"))

                    # Acción para borrar la red
                    menu.addSeparator()
                    clear_action = menu.addAction("Borrar Red")
                    clear_action.triggered.connect(lambda checked: clear_all_layers())

                    # Acción para resetear el flujo
                    reset_action = menu.addAction("Reset flujo")
                    reset_action.triggered.connect(lambda checked: reset_power_flow())

                    # TODO: añadir futuras opciones aquí
                    
                    # Mostrar el menú debajo del botón
                    button = next((btn for btn in self.tool_buttons if btn.objectName() == "calcular"), None)
                    if button:
                        menu.exec_(button.mapToGlobal(button.rect().bottomLeft()))
                elif button_name.lower() == "visualizar":
                    # Crear el menú desplegable de visualización con opciones excluyentes
                    menu = QMenu()
                    action_group = QActionGroup(menu)
                    action_group.setExclusive(True)

                    opt1 = menu.addAction("Diagrama")
                    opt1.setCheckable(True)
                    opt2 = menu.addAction("Niveles de Tensión")
                    opt2.setCheckable(True)

                    # Marcar la opción actual
                    if self.current_visualization_mode == "Diagrama":
                        opt1.setChecked(True)
                    else:
                        opt2.setChecked(True)

                    action_group.addAction(opt1)
                    action_group.addAction(opt2)

                    opt1.triggered.connect(lambda checked: self.handle_visualization_action("Diagrama"))
                    opt2.triggered.connect(lambda checked: self.handle_visualization_action("Niveles de Tensión"))

                    # Mostrar el menú debajo del botón "Visualizar"
                    button = next((btn for btn in self.tool_buttons if btn.objectName() == "visualizar"), None)
                    if button:
                        menu.exec_(button.mapToGlobal(button.rect().bottomLeft()))
                    return
                else:
                    self.handle_button_click(button_name, cursor_icon_path)
            return handler

        for button_name, tooltip in button_names:
            button_icon_path = os.path.join(iconos_dir, f"{button_name.lower()}.png")
            cursor_icon_path = os.path.join(iconos_dir, f"{button_name.lower()}.cur")
            tool_button = QToolButton()
            tool_button.setIcon(QIcon(button_icon_path))
            tool_button.setCheckable(True)
            tool_button.setObjectName(button_name.lower())
            tool_button.setToolTip(tooltip)  # Establecer el tooltip aquí
            self.toolbox.addWidget(tool_button)
            self.tool_buttons.append(tool_button)
            self.button_group.addButton(tool_button)
            tool_button.clicked.connect(create_handler(button_name, cursor_icon_path))

        self.button_group.setExclusive(True)
        
        # Construir el menú de ayuda
        self._build_help_menu()
        
        global CURRENT_PANEL
        CURRENT_PANEL = self
        _connect_power_flow_hour_control_signals()
        QTimer.singleShot(0, refresh_power_flow_hour_control)

    def show_powerflow_hour_selector(self, hour=None):
        if not power_flow_hour_control_available():
            self.hide_powerflow_hour_selector()
            return
        if hour is None:
            hour = POWER_FLOW_SELECTED_HOUR
        hour = max(0, min(23, int(hour)))
        update_power_flow_hour(hour)

    def hide_powerflow_hour_selector(self):
        if POWER_FLOW_HOUR_OVERLAY is not None:
            POWER_FLOW_HOUR_OVERLAY.hide()

    def refresh_powerflow_hour_selector(self):
        if power_flow_hour_control_available():
            self.show_powerflow_hour_selector(POWER_FLOW_SELECTED_HOUR)
        else:
            self.hide_powerflow_hour_selector()

    def handle_apparatus_button_click(self, apparatus_type, cursor_icon_path):
        global tipo_aparato_maniobra
        tipo_aparato_maniobra = apparatus_type
        self.handle_button_click("Interruptor", cursor_icon_path)

    def handle_button_click(self, button_name, cursor_icon_path):
        global estado_flujo_trabajo
        global estado_edicion
        # Desactivar cualquier herramienta de mapa activa
        iface.mapCanvas().setMapTool(None)
        # Reactivar la herramienta de mapa personalizada
        iface.mapCanvas().setMapTool(self.map_tool)
        
        # Cambiar el cursor al hacer clic en el botón
        if button_name.lower() == "seleccion":
            estado_flujo_trabajo = "seleccion"
            estado_edicion = "Selec_None"
            iface.mapCanvas().unsetCursor()

        elif  button_name.lower() == "dss-import":
            estado_flujo_trabajo = "dss-import"
            estado_edicion = "Selec_None"
            iface.mapCanvas().unsetCursor()
            import_dss(self.map_tool.node_layer, self.map_tool.line_layer, self.map_tool.transformer_layer, self.map_tool.generator_layer, self.map_tool.pv_system_layer, self.map_tool.et_layer, self.map_tool.load_layer, self.map_tool.switch_layer, self.map_tool.capacitor_layer, self.map_tool.fuse_layer, self.map_tool.recloser_layer, self.map_tool.relay_layer)
            
            # —— Zoom automático a la capa de nodos ——
            zoom_to_nodes()
    
        elif  button_name.lower() == "dss-export":
            estado_flujo_trabajo = "dss-export"
            estado_edicion = "Selec_None"
            iface.mapCanvas().unsetCursor()
            options = QFileDialog.Options()
            options |= QFileDialog.ReadOnly
            folder_path = QFileDialog.getExistingDirectory(None, "Seleccionar ubicación para guardar archivos DSS", "", options=options)
            if not folder_path:
                print("No se seleccionó ninguna ubicación.")
                return
            export_dss_location(folder_path, self.map_tool.node_layer, self.map_tool.line_layer, self.map_tool.transformer_layer, self.map_tool.generator_layer, self.map_tool.pv_system_layer , self.map_tool.et_layer, self.map_tool.load_layer, self.map_tool.switch_layer, self.map_tool.capacitor_layer)


        else:
            estado_flujo_trabajo = button_name.lower()
            estado_edicion = "Insertando"
            iface.mapCanvas().setCursor(_make_map_cursor(cursor_icon_path))
        print(f"Botón {button_name} clicado - Estado del flujo de trabajo: {estado_flujo_trabajo}")

    def handle_powerflow_action(self, modo):
        """Ejecuta cálculo de PowerFlow NUEVO (capas clonadas)."""
        global estado_flujo_trabajo
        global estado_edicion
        
        estado_flujo_trabajo = "powerflow"
        estado_edicion = "Selec_None"
        iface.mapCanvas().unsetCursor()
        
        # Ejecutar el power flow NUEVO por defecto
        calc_power_flow(
            self.node_layer,
            self.line_layer,
            self.load_layer,
            modo
        )
        
        # Volver al estado de selección después de ejecutar
        estado_flujo_trabajo = "seleccion"
        estado_edicion = "Selec_None"
        seleccion_btn = next((btn for btn in self.tool_buttons
                            if btn.objectName() == "seleccion"), None)
        if seleccion_btn:
            seleccion_btn.setChecked(True)
        
        print(f"PowerFlow (nuevo) ejecutado con modo: {modo}")

    def apply_styles(self, transformer_qml_path, generator_qml_path, pv_system_qml_path, load_qml_path, capacitor_qml_path, et_qml_path, node_qml_path, switch_qml_path, fuse_qml_path, recloser_qml_path, relay_qml_path, line_qml_path):
        """Carga estilos desde archivos .qml y refresca capas y leyenda"""
        try:
            if self.transformer_layer:
                self.transformer_layer.loadNamedStyle(transformer_qml_path)
            if self.generator_layer:
                self.generator_layer.loadNamedStyle(generator_qml_path)
            if self.pv_system_layer:
                self.pv_system_layer.loadNamedStyle(pv_system_qml_path)
            if self.line_layer:
                self.line_layer.loadNamedStyle(line_qml_path)
            if self.node_layer:
                self.node_layer.loadNamedStyle(node_qml_path)
            if self.load_layer:
                self.load_layer.loadNamedStyle(load_qml_path)
            if self.capacitor_layer:
                self.capacitor_layer.loadNamedStyle(capacitor_qml_path)
            if self.et_layer:
                self.et_layer.loadNamedStyle(et_qml_path)
            if self.switch_layer:
                self.switch_layer.loadNamedStyle(switch_qml_path)
            if self.fuse_layer:
                self.fuse_layer.loadNamedStyle(fuse_qml_path)
            if self.recloser_layer:
                self.recloser_layer.loadNamedStyle(recloser_qml_path)
            if self.relay_layer:
                self.relay_layer.loadNamedStyle(relay_qml_path)
        except Exception as exc:
            print(f"[Visualizar] Error al cargar estilos: {exc}")

        # Refrescar capas
        try:
            if self.transformer_layer:
                self.transformer_layer.triggerRepaint()
            if self.generator_layer:
                self.generator_layer.triggerRepaint()
            if self.pv_system_layer:
                self.pv_system_layer.triggerRepaint()
            if self.line_layer:
                self.line_layer.triggerRepaint()
            if self.node_layer:
                self.node_layer.triggerRepaint()
            if self.load_layer:
                self.load_layer.triggerRepaint()
            if self.capacitor_layer:
                self.capacitor_layer.triggerRepaint()
            if self.et_layer:
                self.et_layer.triggerRepaint()
            if self.switch_layer:
                self.switch_layer.triggerRepaint()
            if self.fuse_layer:
                self.fuse_layer.triggerRepaint()
            if self.recloser_layer:
                self.recloser_layer.triggerRepaint()
            if self.relay_layer:
                self.relay_layer.triggerRepaint()
        except Exception:
            pass

        # Refrescar leyenda si está disponible
        try:
            if self.transformer_layer:
                iface.layerTreeView().refreshLayerSymbology(self.transformer_layer.id())
            if self.generator_layer:
                iface.layerTreeView().refreshLayerSymbology(self.generator_layer.id())
            if self.pv_system_layer:
                iface.layerTreeView().refreshLayerSymbology(self.pv_system_layer.id())
            if self.line_layer:
                iface.layerTreeView().refreshLayerSymbology(self.line_layer.id())
            if self.node_layer:
                iface.layerTreeView().refreshLayerSymbology(self.node_layer.id())
            if self.load_layer:
                iface.layerTreeView().refreshLayerSymbology(self.load_layer.id())
            if self.capacitor_layer:
                iface.layerTreeView().refreshLayerSymbology(self.capacitor_layer.id())
            if self.et_layer:
                iface.layerTreeView().refreshLayerSymbology(self.et_layer.id())
            if self.switch_layer:
                iface.layerTreeView().refreshLayerSymbology(self.switch_layer.id())
            if self.fuse_layer:
                iface.layerTreeView().refreshLayerSymbology(self.fuse_layer.id())
            if self.recloser_layer:
                iface.layerTreeView().refreshLayerSymbology(self.recloser_layer.id())
            if self.relay_layer:
                iface.layerTreeView().refreshLayerSymbology(self.relay_layer.id())
        except Exception:
            pass

    def handle_visualization_action(self, mode):
        """Cambia el modo de visualización y aplica estilos .qml a las capas."""
        # Persistir estado
        self.current_visualization_mode = mode

        # Determinar estilos por modo (siempre completar 9 claves)
        styles = {
            "transformer": os.path.join(ESTILOS_DIR, 'transformadores.qml'),
            "generator": os.path.join(ESTILOS_DIR, 'generadores.qml'),
            "pv_system": os.path.join(ESTILOS_DIR, 'sistemas_fotovoltaicos.qml'),
            "load": os.path.join(ESTILOS_DIR, 'cargas.qml'),
            "capacitor": os.path.join(ESTILOS_DIR, 'capacitores.qml'),
            "et": os.path.join(ESTILOS_DIR, 'estacion_transformadora.qml'),
            "node": os.path.join(ESTILOS_DIR, 'nodos.qml'),
            "switch": os.path.join(ESTILOS_DIR, 'interruptores.qml'),
            "fuse": os.path.join(ESTILOS_DIR, 'fusibles.qml'),
            "recloser": os.path.join(ESTILOS_DIR, 'reconectadores.qml'),
            "relay": os.path.join(ESTILOS_DIR, 'reles.qml'),
            "line": os.path.join(ESTILOS_DIR, 'lineas.qml'),
        }
        if mode == "Diagrama":
            styles.update({
                "line": os.path.join(ESTILOS_DIR, 'lineas.qml'),
                "node": os.path.join(ESTILOS_DIR, 'nodos.qml'),
                "load": os.path.join(ESTILOS_DIR, 'cargas.qml'),
            })
        elif mode == "Niveles de Tensión":  # "Niveles de Tensión"
            styles.update({
                "line": os.path.join(ESTILOS_DIR, 'lineas_2.qml'),
                "node": os.path.join(ESTILOS_DIR, 'nodos_2.qml'),
                "load": os.path.join(ESTILOS_DIR, 'cargas_2.qml'),
            })


        # Aplicar estilos y refrescar
        self.apply_styles(styles["transformer"], styles["generator"], styles["pv_system"], styles["load"], styles["capacitor"], styles["et"], styles["node"], styles["switch"], styles["fuse"], styles["recloser"], styles["relay"], styles["line"])

        from qgis.PyQt.QtCore import QTimer
        from qgis.core import QgsProject
        from qgis.utils import iface

        QTimer.singleShot(0, lambda: [
            (lyr.triggerRepaint(), iface.layerTreeView().refreshLayerSymbology(lyr.id()))
            for lyr in QgsProject.instance().mapLayers().values()
        ])


        print(f"[Visualizar] Modo activo: {mode}")

    def handle_library_action(self, component_type, action_type):
        """Maneja las acciones de importar, exportar o crear para los componentes de la librería"""
        if action_type == "edit" and component_type == "settings":
            # Obtener la capa de settings
            settings_layers = QgsProject.instance().mapLayersByName("settings")
            if settings_layers:
                layer = settings_layers[0]
                # Obtener el primer feature o crear uno nuevo si no existe
                features = list(layer.getFeatures())
                if features:
                    feature = features[0]
                else:
                    feature = QgsFeature(layer.fields())
                    feature.setAttribute("id", str(uuid.uuid4()))
                self.show_edit_settings_form(feature, layer)
        elif action_type == "import":
            # Llamar a la función de importación correspondiente
            if component_type == "linecode":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo LineCode", "", "DSS Files (*.dss)")
                if file_path:
                    linecode_layers = QgsProject.instance().mapLayersByName("linecode")
                    if linecode_layers:
                        importar_linecode(file_path, linecode_layers[0])
            elif component_type == "linegeometry":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo LineGeometry", "", "DSS Files (*.dss)")
                if file_path:
                    line_geometry_layers = QgsProject.instance().mapLayersByName("linegeometry")
                    if line_geometry_layers:
                        importar_linegeometry(file_path, line_geometry_layers[0])
            elif component_type == "linespacing":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo LineSpacing", "", "DSS Files (*.dss)")
                if file_path:
                    line_spacing_layers = QgsProject.instance().mapLayersByName("linespacing")
                    if line_spacing_layers:
                        importar_linespacing(file_path, line_spacing_layers[0])
            elif component_type == "wiredata":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo WireData", "", "DSS Files (*.dss)")
                if file_path:
                    wire_data_layers = QgsProject.instance().mapLayersByName("wiredata")
                    if wire_data_layers:
                        importar_wiredata(file_path, wire_data_layers[0])
            elif component_type == "cndata":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo CNData", "", "DSS Files (*.dss)")
                if file_path:
                    cndata_layers = QgsProject.instance().mapLayersByName("cndata")
                    if cndata_layers:
                        importar_cndata(file_path, cndata_layers[0])
            elif component_type == "tsdata":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo TSData", "", "DSS Files (*.dss)")
                if file_path:
                    tsdata_layers = QgsProject.instance().mapLayersByName("tsdata")
                    if tsdata_layers:
                        importar_tsdata(file_path, tsdata_layers[0])
            elif component_type == "loadshape":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo LoadShape", "", "DSS Files (*.dss)")
                if file_path:
                    loadshape_layers = QgsProject.instance().mapLayersByName("loadshape")
                    if loadshape_layers:
                        importar_loadshape(file_path, loadshape_layers[0])
            elif component_type == "tshape":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo TShape", "", "DSS Files (*.dss)")
                if file_path:
                    tshape_layers = QgsProject.instance().mapLayersByName("tshape")
                    if tshape_layers:
                        importar_tshape(file_path, tshape_layers[0])
            elif component_type == "xycurve":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo XYCurve", "", "DSS Files (*.dss)")
                if file_path:
                    xycurve_layers = QgsProject.instance().mapLayersByName("xycurve")
                    if xycurve_layers:
                        importar_xycurve(file_path, xycurve_layers[0])
            elif component_type == "tcccurve":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo TCC_Curve", "", "DSS Files (*.dss)")
                if file_path:
                    tcccurve_layers = QgsProject.instance().mapLayersByName("tcccurve")
                    if tcccurve_layers:
                        importar_tcccurve(file_path, tcccurve_layers[0])
            elif component_type == "xfmrcode":
                file_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo XfmrCode", "", "DSS Files (*.dss)")
                if file_path:
                    xfmrcode_layers = QgsProject.instance().mapLayersByName("xfmrcode")
                    if xfmrcode_layers:
                        importar_xfmrcode(file_path, xfmrcode_layers[0])
        elif action_type == "export":
            # Llamar a la función de exportación correspondiente
            output_dir = QFileDialog.getExistingDirectory(None, "Seleccionar directorio de salida")
            if output_dir:
                if component_type == "linecode":
                    linecode_layers = QgsProject.instance().mapLayersByName("linecode")
                    if linecode_layers:
                        create_linecode_dss(linecode_layers[0], output_dir)
                elif component_type == "linegeometry":
                    line_geometry_layers = QgsProject.instance().mapLayersByName("linegeometry")
                    if line_geometry_layers:
                        create_linegeometry_dss(line_geometry_layers[0], output_dir)
                elif component_type == "linespacing":
                    line_spacing_layers = QgsProject.instance().mapLayersByName("linespacing")
                    if line_spacing_layers:
                        create_linespacing_dss(line_spacing_layers[0], output_dir)
                elif component_type == "wiredata":
                    wire_data_layers = QgsProject.instance().mapLayersByName("wiredata")
                    if wire_data_layers:
                        create_wiredata_dss(wire_data_layers[0], output_dir)
                elif component_type == "cndata":
                    cndata_layers = QgsProject.instance().mapLayersByName("cndata")
                    if cndata_layers:
                        create_cndata_dss(cndata_layers[0], output_dir)
                elif component_type == "tsdata":
                    tsdata_layers = QgsProject.instance().mapLayersByName("tsdata")
                    if tsdata_layers:
                        create_tsdata_dss(tsdata_layers[0], output_dir)
                elif component_type == "loadshape":
                    loadshape_layers = QgsProject.instance().mapLayersByName("loadshape")
                    if loadshape_layers:
                        create_loadshape_dss(loadshape_layers[0], output_dir)
                elif component_type == "tshape":
                    tshape_layers = QgsProject.instance().mapLayersByName("tshape")
                    if tshape_layers:
                        create_tshape_dss(tshape_layers[0], output_dir)
                elif component_type == "xycurve":
                    xycurve_layers = QgsProject.instance().mapLayersByName("xycurve")
                    if xycurve_layers:
                        create_xycurve_dss(xycurve_layers[0], output_dir)
                elif component_type == "tcccurve":
                    tcccurve_layers = QgsProject.instance().mapLayersByName("tcccurve")
                    if tcccurve_layers:
                        create_tcccurve_dss(tcccurve_layers[0], output_dir)
                elif component_type == "xfmrcode":
                    xfmrcode_layers = QgsProject.instance().mapLayersByName("xfmrcode")
                    if xfmrcode_layers:
                        create_xfmrcode_dss(xfmrcode_layers[0], output_dir)
        else:  # action_type == "create"
            # Mostrar formulario de creación
            self.show_create_library_form(component_type)

    def show_create_library_form(self, component_type):
        """Muestra el formulario para crear un nuevo registro en la librería"""
        if component_type == "linegeometry":
            self.show_create_linegeometry_form()
            return

        dialog = QDialog()
        dialog.setWindowTitle(f"Crear {component_type}")
        layout = QVBoxLayout()
        form_layout = QFormLayout()
        self.fields = {}
        # Obtener la capa correspondiente
        layer = QgsProject.instance().mapLayersByName(component_type)[0] if QgsProject.instance().mapLayersByName(component_type) else None        
        if layer:
            self.fields = {}
            # Crear un nuevo feature
            feature = QgsFeature(layer.fields())            
            # Crear campos para cada atributo
            for field_name in layer.fields().names():
                if field_name == "id":
                    # Generar un nuevo UUID para el ID
                    line_edit = QLineEdit(str(uuid.uuid4()))
                    line_edit.setReadOnly(True)
                else:
                    line_edit = QLineEdit()
                self.fields[field_name] = line_edit
                form_layout.addRow(field_name, line_edit)

            layout.addLayout(form_layout)

            button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            button_box.accepted.connect(lambda: self.save_new_library_item(feature, layer, dialog))
            button_box.rejected.connect(dialog.reject)
            layout.addWidget(button_box)
            dialog.setLayout(layout)
            dialog.exec_()

    def show_create_linegeometry_form(self):
        """Muestra el formulario específico para crear un nuevo linegeometry"""
        layer = QgsProject.instance().mapLayersByName("linegeometry")[0] if QgsProject.instance().mapLayersByName("linegeometry") else None
        if not layer:
            return
        
        feature = QgsFeature(layer.fields())
        dialog = QDialog()
        self._create_linegeometry_ui(dialog, "Crear LineGeometry", feature, layer, is_new=True)
        dialog.exec_()

    def show_edit_linegeometry_form(self, feature, layer):
        """Muestra el formulario específico para editar un linegeometry existente"""
        dialog = QDialog()
        self._create_linegeometry_ui(dialog, "Editar LineGeometry", feature, layer, is_new=False)
        dialog.exec_()

    def _create_linegeometry_ui(self, dialog, title, feature, layer, is_new=True):
        dialog.setWindowTitle(title)
        layout = QVBoxLayout()
        self.fields = {}

        # Atributos generales
        gen_group = QGroupBox("Atributos Generales")
        gen_layout = QFormLayout()
        
        for field_name in ["id", "nconds", "nphases", "spacing", "reduce"]:
            if field_name in layer.fields().names():
                val = feature.attribute(field_name)
                if field_name == "id":
                    line_edit = QLineEdit(str(val) if val is not None else str(uuid.uuid4()))
                    line_edit.setReadOnly(True)
                else:
                    line_edit = QLineEdit(str(val) if val is not None else "")
                self.fields[field_name] = line_edit
                gen_layout.addRow(field_name, line_edit)
        
        gen_group.setLayout(gen_layout)
        layout.addWidget(gen_group)

        # Selector excluyente
        type_group = QGroupBox("Tipo de Conductor / Cable")
        type_layout = QVBoxLayout()
        
        self.bg_type = QButtonGroup(dialog)
        self.rb_wires = QRadioButton("WireData")
        self.rb_cncables = QRadioButton("CNData")
        self.rb_tscables = QRadioButton("TSData")
        
        self.bg_type.addButton(self.rb_wires)
        self.bg_type.addButton(self.rb_cncables)
        self.bg_type.addButton(self.rb_tscables)
        
        radio_layout = QHBoxLayout()
        radio_layout.addWidget(self.rb_wires)
        radio_layout.addWidget(self.rb_cncables)
        radio_layout.addWidget(self.rb_tscables)
        type_layout.addLayout(radio_layout)
        
        # Grupos de entrada
        self.gb_wires = QGroupBox("Wires (WireData)")
        self.gb_wires.setLayout(QVBoxLayout())
        self.cb_wires = QComboBox()
        self.cb_wires.setEditable(True)
        self.gb_wires.layout().addWidget(self.cb_wires)
        self.fields["wires"] = self.cb_wires
        type_layout.addWidget(self.gb_wires)
        
        self.gb_cncables = QGroupBox("CNCables (CNData)")
        self.gb_cncables.setLayout(QVBoxLayout())
        self.cb_cncables = QComboBox()
        self.cb_cncables.setEditable(True)
        self.gb_cncables.layout().addWidget(self.cb_cncables)
        self.fields["cncables"] = self.cb_cncables
        type_layout.addWidget(self.gb_cncables)
        
        self.gb_tscables = QGroupBox("TSCables (TSData)")
        self.gb_tscables.setLayout(QVBoxLayout())
        self.cb_tscables = QComboBox()
        self.cb_tscables.setEditable(True)
        self.gb_tscables.layout().addWidget(self.cb_tscables)
        self.fields["tscables"] = self.cb_tscables
        type_layout.addWidget(self.gb_tscables)
        
        type_group.setLayout(type_layout)
        layout.addWidget(type_group)

        # Llenar Combos
        self._fill_linegeometry_combos()

        # Cargar valores actuales
        wires_val = feature.attribute("wires") if "wires" in layer.fields().names() else None
        cn_val = feature.attribute("cncables") if "cncables" in layer.fields().names() else None
        ts_val = feature.attribute("tscables") if "tscables" in layer.fields().names() else None

        def _set_combo_val(cb, val):
            if val is not None and str(val) != "" and str(val) != "NULL":
                idx = cb.findText(str(val))
                if idx >= 0: cb.setCurrentIndex(idx)
                else: cb.setEditText(str(val))

        _set_combo_val(self.cb_wires, wires_val)
        _set_combo_val(self.cb_cncables, cn_val)
        _set_combo_val(self.cb_tscables, ts_val)

        # Determinar radio activo
        if wires_val not in (None, "", "NULL"):
            self.rb_wires.setChecked(True)
        elif cn_val not in (None, "", "NULL"):
            self.rb_cncables.setChecked(True)
        elif ts_val not in (None, "", "NULL"):
            self.rb_tscables.setChecked(True)
        else:
            self.rb_wires.setChecked(True) # Default

        # Conectar señales
        self.rb_wires.toggled.connect(self.update_linegeometry_mode)
        self.rb_cncables.toggled.connect(self.update_linegeometry_mode)
        self.rb_tscables.toggled.connect(self.update_linegeometry_mode)
        
        self.update_linegeometry_mode()

        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(lambda: self.save_linegeometry_item(feature, layer, dialog, is_new))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        
        dialog.setLayout(layout)

    def _fill_linegeometry_combos(self):
        """Llena los combos con los ids de las capas correspondientes"""
        for attr, combo, layer_name in [
            ("wires", self.cb_wires, "wiredata"),
            ("cncables", self.cb_cncables, "cndata"),
            ("tscables", self.cb_tscables, "tsdata")
        ]:
            combo.clear()
            combo.addItem("NULL")
            lyr = QgsProject.instance().mapLayersByName(layer_name)[0] if QgsProject.instance().mapLayersByName(layer_name) else None
            if lyr:
                ids = sorted([str(f["id"]) for f in lyr.getFeatures() if "id" in f.fields().names() and f["id"]])
                combo.addItems(ids)

    def update_linegeometry_mode(self):
        """Habilita/deshabilita grupos según el cable seleccionado"""
        try:
            is_wire = self.rb_wires.isChecked()
            is_cn = self.rb_cncables.isChecked()
            is_ts = self.rb_tscables.isChecked()
            
            self.gb_wires.setEnabled(is_wire)
            self.gb_cncables.setEnabled(is_cn)
            self.gb_tscables.setEnabled(is_ts)
        except Exception:
            pass

    def save_linegeometry_item(self, feature, layer, dialog, is_new=True):
        """Guarda los cambios de linegeometry asegurando exclusividad"""
        # Guardar atributos generales
        for field_name in ["id", "nconds", "nphases", "spacing", "reduce"]:
            if field_name in self.fields:
                val = self.fields[field_name].text()
                feature.setAttribute(field_name, None if val in ("", "NULL") else val)
        
        # Guardar cable según radio button
        if self.rb_wires.isChecked():
            val = self.cb_wires.currentText()
            feature.setAttribute("wires", None if val in ("", "NULL") else val)
            feature.setAttribute("cncables", None)
            feature.setAttribute("tscables", None)
        elif self.rb_cncables.isChecked():
            val = self.cb_cncables.currentText()
            feature.setAttribute("cncables", None if val in ("", "NULL") else val)
            feature.setAttribute("wires", None)
            feature.setAttribute("tscables", None)
        elif self.rb_tscables.isChecked():
            val = self.cb_tscables.currentText()
            feature.setAttribute("tscables", None if val in ("", "NULL") else val)
            feature.setAttribute("wires", None)
            feature.setAttribute("cncables", None)

        layer.startEditing()
        if is_new:
            layer.addFeature(feature)
        else:
            layer.updateFeature(feature)
        layer.commitChanges()
        layer.triggerRepaint()
        dialog.accept()

    def save_new_library_item(self, feature, layer, dialog):
        """Guarda el nuevo registro en la capa de la librería"""
        # Establecer los valores de los campos
        for field_name, widget in self.fields.items():
            if isinstance(widget, QLineEdit):
                value = widget.text()
                feature.setAttribute(field_name, None if value == "" else value)
        # Agregar el nuevo feature a la capa
        layer.startEditing()
        layer.addFeature(feature)
        layer.commitChanges()
        layer.triggerRepaint()
        dialog.accept()

    def show_edit_settings_form(self, feature, layer):
        """Muestra el formulario para editar los settings"""
        dialog = QDialog()
        dialog.setWindowTitle("Editar Settings")
        layout = QVBoxLayout()
        form_layout = QFormLayout()
        self.fields = {}

        # Crear campos para cada atributo
        for field_name in layer.fields().names():
            field_value = feature.attribute(field_name)
            if field_name == "id":
                line_edit = QLineEdit(str(field_value))
                line_edit.setReadOnly(True)
                self.fields[field_name] = line_edit
                form_layout.addRow(field_name, line_edit)
            elif field_name == "control_mo":
                combo = QComboBox()
                combo.addItems(["AUTO", "OFF", "STATIC", "EVENT", "TIME"])
                value = str(field_value or "AUTO").strip().upper()
                if value not in VALID_CONTROL_MODES:
                    value = "AUTO"
                combo.setCurrentText(value)
                self.fields[field_name] = combo
                form_layout.addRow(field_name, combo)
            else:
                line_edit = QLineEdit(str(field_value) if field_value is not None else "")
                self.fields[field_name] = line_edit
                form_layout.addRow(field_name, line_edit)

        layout.addLayout(form_layout)

        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(lambda: self.save_settings(feature, layer, dialog))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        dialog.setLayout(layout)
        dialog.exec_()

    def save_settings(self, feature, layer, dialog):
        """Guarda los cambios en los settings"""
        # Establecer los valores de los campos
        for field_name, widget in self.fields.items():
            if isinstance(widget, QComboBox):
                feature.setAttribute(field_name, widget.currentText())
            elif isinstance(widget, QLineEdit):
                value = widget.text()
                feature.setAttribute(field_name, None if value == "" else value)

        # Guardar los cambios
        layer.startEditing()
        if feature.id() == -1:  # Si es un nuevo feature
            layer.addFeature(feature)
        else:
            layer.updateFeature(feature)
        layer.commitChanges()
        layer.triggerRepaint()
        dialog.accept()

    def show_list_library_items(self, component_type, menu):
        """Llena el submenú con los ids de los objetos de la capa y conecta la edición"""
        menu.clear()
        layer = QgsProject.instance().mapLayersByName(component_type)[0] if QgsProject.instance().mapLayersByName(component_type) else None
        if layer:
            for feat in layer.getFeatures():
                item_id = str(feat["id"])
                action = menu.addAction(item_id)
                action.triggered.connect(lambda checked, f=feat, l=layer: self.show_edit_library_form(f, l))

    def show_edit_library_form(self, feature, layer):
        """Muestra el formulario para editar un registro existente en la librería"""
        if layer.name() == "linegeometry":
            self.show_edit_linegeometry_form(feature, layer)
            return

        dialog = QDialog()
        dialog.setWindowTitle(f"Editar {layer.name()}")
        layout = QVBoxLayout()
        form_layout = QFormLayout()
        self.fields = {}
        for field_name in layer.fields().names():
            field_value = feature.attribute(field_name)
            if field_name == "id":
                line_edit = QLineEdit(str(field_value))
                line_edit.setReadOnly(True)
            else:
                line_edit = QLineEdit(str(field_value) if field_value is not None else "")
            self.fields[field_name] = line_edit
            form_layout.addRow(field_name, line_edit)

        layout.addLayout(form_layout)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        # Al confirmar la edición, llamamos a nuestro método save_edits local
        # En versiones anteriores se intentaba usar save_edits del mapa, pero
        # CustomToolbarPanel no define ese método, lo que provocaba un error.
        button_box.accepted.connect(lambda: self.save_edits(feature, layer, dialog))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        dialog.setLayout(layout)
        dialog.exec_()

    def save_edits(self, feature, layer, dialog):
        """
        Guarda los cambios en un registro de una capa de biblioteca.

        Este método recorre los widgets almacenados en ``self.fields`` (que se
        rellenan en ``show_edit_library_form``) y actualiza los atributos del
        ``feature`` correspondiente. A diferencia del método homónimo en
        ``CustomMapTool``, este método utiliza el diccionario ``self.fields``
        perteneciente a ``CustomToolbarPanel`` y actualiza el registro en la capa
        indicada. Si el valor de un campo es la cadena ``"NULL"``, se almacena
        ``None`` en el atributo correspondiente.

        Args:
            feature: El QgsFeature que se está editando.
            layer: La capa asociada al feature.
            dialog: El diálogo de edición que debe cerrarse una vez que se
                confirmen los cambios.
        """
        # Actualizar los atributos del feature en función de los widgets
        for field_name, widget in self.fields.items():
            if isinstance(widget, QComboBox):
                value = widget.currentText()
                # Interpretar "NULL" como None para limpiar el valor
                feature.setAttribute(field_name, None if value == "NULL" else value)
            elif isinstance(widget, QLineEdit):
                valor = widget.text()
                feature.setAttribute(field_name, None if valor == "NULL" else valor)

        # Iniciar edición y actualizar el feature en la capa
        layer.startEditing()
        # Si el feature no existe en la capa (id == -1), agregarlo
        # Si el feature no existe en la capa (id == -1), agregarlo; de lo contrario, actualizarlo
        if feature.id() == -1:
            layer.addFeature(feature)
        else:
            layer.updateFeature(feature)
        layer.commitChanges()
        layer.triggerRepaint()
        # Cerrar el diálogo
        dialog.accept()

    def select_tool(self, name: str):
        """Marca el botón 'name' y desmarca el resto, si existen."""
        target = None
        for b in self.tool_buttons:
            if b.objectName().lower() == name.lower():
                target = b
                break
        if target:
            target.setChecked(True)
            for b in self.tool_buttons:
                if b is not target:
                    try:
                        b.setChecked(False)
                    except Exception:
                        pass

    def _show_text_from_file(self, filename: str, title: str) -> None:
        """Muestra el contenido de un archivo en un diálogo modal."""
        try:
            base = Path(__file__).resolve().parent
            path = (base / filename)
            # Intentar UTF-8 primero, pero tolerar otros
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except Exception as e:
            QMessageBox.warning(iface.mainWindow(), "Error",
                                f"No se pudo leer {filename}:\n{e}")
            return

        dlg = QDialog(iface.mainWindow())
        dlg.setWindowTitle(title)
        layout = QVBoxLayout(dlg)
        view = QPlainTextEdit(dlg)
        view.setReadOnly(True)
        view.setPlainText(text)
        layout.addWidget(view)
        dlg.resize(700, 500)
        dlg.exec_()

    def _build_help_menu(self) -> None:
        """Crea el botón 'Menú Ayuda' con menú desplegable."""
        # Detectar/crear la barra de herramientas
        toolbar = getattr(self, "toolbox", None) or getattr(self, "toolbar", None)
        if toolbar is None:
            # Fallback: crear una toolbar mínima si no existe
            toolbar = iface.addToolBar("OpenREiD")
            self.toolbox = toolbar

        btn = QToolButton(toolbar)
        btn.setText("Menú Ayuda")
        btn.setToolTip("Abrir menú de ayuda y acerca de")
        btn.setPopupMode(QToolButton.InstantPopup)

        # Ícono opcional si existe (usar mnu-archivo.png como fallback)
        icon_path = os.path.join(os.path.dirname(__file__), "resources", "iconos", "help-menu.png")
        if os.path.exists(icon_path):
            btn.setIcon(QIcon(icon_path))
        else:
            # Usar ícono de menú como fallback
            fallback_icon = os.path.join(os.path.dirname(__file__), "resources", "iconos", "mnu-archivo.png")
            if os.path.exists(fallback_icon):
                btn.setIcon(QIcon(fallback_icon))

        menu = QMenu(btn)

        act_help = QAction("Ayuda", btn)
        act_help.triggered.connect(lambda: self._show_text_from_file("docs/help.txt", "Ayuda"))
        menu.addAction(act_help)

        act_about = QAction("Acerca de", btn)
        act_about.triggered.connect(lambda: self._show_text_from_file("docs/about.txt", "Acerca de"))
        menu.addAction(act_about)

        btn.setMenu(menu)

        # Agregar el botón a la barra (como widget para que mantenga el menú)
        try:
            toolbar.addWidget(btn)
        except AttributeError:
            # Si no es QToolBar, intentar vía iface
            iface.addToolBarIcon(btn)

    def close(self):
        """Remueve la toolbar de la ventana principal y limpia el puntero global."""
        try:
            if self.toolbox:
                iface.mainWindow().removeToolBar(self.toolbox)
                self.toolbox.deleteLater()
        except Exception:
            pass
        finally:
            self.toolbox = None
            global CURRENT_PANEL
            if CURRENT_PANEL is self:
                CURRENT_PANEL = None

# Esta clase maneja toda la lógica de edición gráfica de elementos de la red eléctrica
class CustomMapTool(QgsMapTool):
    def __init__(self, canvas, node_layer, line_layer, generator_layer, pv_system_layer, load_layer, switch_layer, transformer_layer, et_layer, capacitor_layer, fuse_layer=None, recloser_layer=None, relay_layer=None):
        QgsMapTool.__init__(self, canvas)
        self.canvas = canvas
        self.active = False  # Agregar una variable para rastrear el estado de activación
        self.node_layer = node_layer  # Referencia a la capa de nodos
        self.line_layer = line_layer  # Referencia a la capa de lineas
        self.generator_layer = generator_layer  # Referencia a la capa de generadores
        self.pv_system_layer = pv_system_layer  # Referencia a la capa de sistemas fotovoltaicos
        self.load_layer = load_layer  # Referencia a la capa de cargas
        self.capacitor_layer = capacitor_layer  # Referencia a la capa de capacitores
        self.switch_layer = switch_layer  # Referencia a la capa de interruptores
        self.fuse_layer = fuse_layer  # Referencia a la capa de fusibles
        self.recloser_layer = recloser_layer  # Referencia a la capa de reconectadores
        self.relay_layer = relay_layer  # Referencia a la capa de relés
        self.transformer_layer = transformer_layer  # Referencia a la capa de transformadores
        self.et_layer = et_layer  # Referencia a la capa de transformadores
        self.node_feature = None  # Inicializar la variable fuera del bloque condicional
        self.selected_node = None
        self.selected_node_pair = None
        self.selected_switch = None
        self.start_node = None
        self.end_node = None
        self.linked_line = None  # línea para asociar a un elemento de control
        self.linked_node = None  # Terminal asociado
        self.clonando = False  # Determina si se está clonando un elemento
        self.cloned_element = None  # id del elemento a clonar
        self.associated_lines = []  # Se utilizan tanto para el movimiento de un nodo como un nodo_bt 
        self.associated_nodes = [] # En realidad va a ser solo uno, es el nodo binculado por una seta
        self.associated_generators = [] #La restricción de ingreso no debe permitir mas de 1 elemento
        self.associated_pvsystems = [] #La restricción de ingreso no debe permitir mas de 1 elemento
        self.associated_loads = [] #La restricción de ingreso no debe permitir mas de 1 elemento
        self.associated_capacitors = [] #La restricción de ingreso no debe permitir mas de 1 elemento
        self.associated_switches = [] #La restricción de ingreso no debe permitir mas de 1 elemento
        self.associated_apparatus = []
        self.associated_transformers = [] #La restricción de ingreso no debe permitir mas de 1 elemento
        self.associated_ets = [] #Debido a la forma de creación se asegura 1 solo elemento        

    def get_apparatus_layer(self, apparatus_type):
        info = APARATOS_MANIOBRA.get(apparatus_type)
        return getattr(self, info["layer_attr"], None) if info else None

    def iter_apparatus_layers(self):
        for apparatus_type, info in APARATOS_MANIOBRA.items():
            layer = getattr(self, info["layer_attr"], None)
            if layer:
                yield apparatus_type, layer

    def get_apparatus_info_for_layer(self, layer):
        if not layer:
            return None, None
        for apparatus_type, current_layer in self.iter_apparatus_layers():
            if current_layer == layer:
                return apparatus_type, APARATOS_MANIOBRA[apparatus_type]
        return None, None

    def find_nearest_apparatus(self, target_point):
        candidates = []
        for apparatus_type, layer in self.iter_apparatus_layers():
            feature = find_nearest_switch_for_editing(layer, target_point)
            if feature:
                candidates.append((apparatus_type, layer, feature))
        if not candidates:
            return None, None, None
        return min(
            candidates,
            key=lambda item: item[2].geometry().distance(QgsGeometry.fromPointXY(target_point))
        )

    def show_edit_form_apparatus(self, feature, layer):
        _, info = self.get_apparatus_info_for_layer(layer)
        title = info["label"] if info else "Aparato de maniobra"
        dialog = QDialog()
        dialog.setWindowTitle(f"Editar {title}")
        layout = QVBoxLayout()
        form_layout = QFormLayout()
        self.fields = {}
        tcc_curve_fields = {"FuseCurve", "PhFast", "PhDelay", "GrFast", "GrDelay", "PhCurve", "GrCurve", "OVCurve", "UVCurve"}

        for field_name in feature.fields().names():
            field_value = feature.attribute(field_name)
            if field_name in tcc_curve_fields:
                combo = _library_combo("tcccurve", field_value)
                self.fields[field_name] = combo
                form_layout.addRow(field_name, combo)
            else:
                line_edit = QLineEdit(str(field_value) if field_value is not None else "")
                self.fields[field_name] = line_edit
                form_layout.addRow(field_name, line_edit)

        layout.addLayout(form_layout)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(lambda: self.save_edits(feature, layer, dialog))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        dialog.setLayout(layout)
        dialog.exec_()

    # Orden y etiquetas del menú en cascada (clic derecho en modo selección)
    _CASCADE_TYPE_ORDER = (
        "Carga", "Generador", "FV", "Capacitor", "Transformador", "ET", "Nodo",
    )
    _CASCADE_TYPE_LABELS = {
        "Nodo": "Nodos",
        "Carga": "Cargas",
        "Generador": "Generadores",
        "FV": "Sistemas fotovoltaicos",
        "Capacitor": "Capacitores",
        "Transformador": "Transformadores",
        "ET": "Estaciones transformadoras",
    }

    def show_element_action_menu(self, tipo, feat, global_pos, layer=None):
        """Menú contextual de acciones por tipo (editar / clonar / eliminar)."""
        global estado_flujo_trabajo, estado_edicion
        global estado_seleccion_carga, estado_seleccion_generador, estado_seleccion_pvsystem
        global estado_seleccion_capacitor, estado_seleccion_transformador, estado_seleccion_et
        global estado_seleccion_linea

        menu = QMenu()
        accion_seleccionada = None

        if tipo == "Carga":
            accion_editar = menu.addAction("Editar atributos")
            accion_clonar = menu.addAction("Clonar Carga")
            accion_eliminar = menu.addAction("Eliminar Carga")
            menu.addSeparator()
            accion_cancelar = menu.addAction("Cancelar")
            accion_seleccionada = menu.exec_(global_pos)
            if accion_seleccionada == accion_editar:
                self.show_edit_form_load(feat, self.load_layer)
            elif accion_seleccionada == accion_clonar:
                self.clonando = True
                self.cloned_element = feat.attribute("id")
                estado_flujo_trabajo = "carga"
                estado_seleccion_carga = "Selec_None"
                estado_edicion = "Insertando"
                cursor_icon_path = os.path.join(ICONOS_DIR, "carga.cur")
                iface.mapCanvas().setCursor(_make_map_cursor(cursor_icon_path))
            elif accion_seleccionada == accion_eliminar:
                self.load_layer.startEditing()
                self.load_layer.deleteFeature(feat.id())
                self.load_layer.commitChanges()
                self.canvas.refresh()

        elif tipo == "Generador":
            accion_editar = menu.addAction("Editar atributos")
            accion_clonar = menu.addAction("Clonar Generador")
            accion_eliminar = menu.addAction("Eliminar Generador")
            menu.addSeparator()
            accion_cancelar = menu.addAction("Cancelar")
            accion_seleccionada = menu.exec_(global_pos)
            if accion_seleccionada == accion_editar:
                self.show_edit_form_generator(feat)
            elif accion_seleccionada == accion_clonar:
                self.clonando = True
                self.cloned_element = feat.attribute("id")
                estado_flujo_trabajo = "generador"
                estado_seleccion_generador = "Selec_None"
                estado_edicion = "Insertando"
                cursor_icon_path = os.path.join(ICONOS_DIR, "generador.cur")
                iface.mapCanvas().setCursor(_make_map_cursor(cursor_icon_path))
            elif accion_seleccionada == accion_eliminar:
                self.generator_layer.startEditing()
                self.generator_layer.deleteFeature(feat.id())
                self.generator_layer.commitChanges()
                self.canvas.refresh()

        elif tipo == "FV":
            accion_editar = menu.addAction("Editar atributos")
            accion_clonar = menu.addAction("Clonar Sistema Fotovoltaico")
            accion_eliminar = menu.addAction("Eliminar Sistema Fotovoltaico")
            menu.addSeparator()
            accion_cancelar = menu.addAction("Cancelar")
            accion_seleccionada = menu.exec_(global_pos)
            if accion_seleccionada == accion_editar:
                self.show_edit_form_pv(feat, self.pv_system_layer)
            elif accion_seleccionada == accion_clonar:
                self.clonando = True
                self.cloned_element = feat.attribute("id")
                estado_flujo_trabajo = "sistema_fotovoltaico"
                estado_seleccion_pvsystem = "Selec_None"
                estado_edicion = "Insertando"
                cursor_icon_path = os.path.join(ICONOS_DIR, "sistema_fotovoltaico.cur")
                iface.mapCanvas().setCursor(_make_map_cursor(cursor_icon_path))
            elif accion_seleccionada == accion_eliminar:
                self.pv_system_layer.startEditing()
                self.pv_system_layer.deleteFeature(feat.id())
                self.pv_system_layer.commitChanges()
                self.canvas.refresh()

        elif tipo == "Capacitor":
            accion_editar = menu.addAction("Editar atributos")
            accion_clonar = menu.addAction("Clonar Capacitor")
            accion_eliminar = menu.addAction("Eliminar Capacitor")
            menu.addSeparator()
            accion_cancelar = menu.addAction("Cancelar")
            accion_seleccionada = menu.exec_(global_pos)
            if accion_seleccionada == accion_editar:
                self.show_edit_form_capacitor(feat)
            elif accion_seleccionada == accion_clonar:
                self.clonando = True
                self.cloned_element = feat.attribute("id")
                estado_flujo_trabajo = "capacitor"
                estado_seleccion_capacitor = "Selec_None"
                estado_edicion = "Insertando"
                cursor_icon_path = os.path.join(ICONOS_DIR, "capacitor.cur")
                iface.mapCanvas().setCursor(_make_map_cursor(cursor_icon_path))
            elif accion_seleccionada == accion_eliminar:
                self.capacitor_layer.startEditing()
                self.capacitor_layer.deleteFeature(feat.id())
                self.capacitor_layer.commitChanges()
                self.canvas.refresh()

        elif tipo == "Transformador":
            accion_editar = menu.addAction("Editar atributos")
            accion_clonar = menu.addAction("Clonar Transformador")
            accion_eliminar = menu.addAction("Eliminar Transformador")
            menu.addSeparator()
            accion_cancelar = menu.addAction("Cancelar")
            accion_seleccionada = menu.exec_(global_pos)
            if accion_seleccionada == accion_editar:
                self.show_edit_form_transformador(feat)
            elif accion_seleccionada == accion_clonar:
                self.clonando = True
                self.cloned_element = feat.attribute("id")
                estado_flujo_trabajo = "transformador"
                estado_seleccion_transformador = "Selec_None"
                estado_edicion = "Insertando"
                cursor_icon_path = os.path.join(ICONOS_DIR, "transformador.cur")
                iface.mapCanvas().setCursor(_make_map_cursor(cursor_icon_path))
            elif accion_seleccionada == accion_eliminar:
                self.transformer_layer.startEditing()
                self.transformer_layer.deleteFeature(feat.id())
                self.transformer_layer.commitChanges()
                self.canvas.refresh()

        elif tipo == "ET":
            accion_editar = menu.addAction("Editar atributos")
            accion_clonar = menu.addAction("Clonar Estación Transformadora")
            accion_eliminar = menu.addAction("Eliminar Estación Transformadora")
            menu.addSeparator()
            accion_cancelar = menu.addAction("Cancelar")
            accion_seleccionada = menu.exec_(global_pos)
            if accion_seleccionada == accion_editar:
                self.show_edit_form_et(feat, self.et_layer)
            elif accion_seleccionada == accion_clonar:
                self.clonando = True
                self.cloned_element = feat.attribute("id")
                estado_flujo_trabajo = "estacion_transformadora"
                estado_seleccion_et = "Selec_None"
                estado_edicion = "Insertando"
                cursor_icon_path = os.path.join(ICONOS_DIR, "estacion_transformadora.cur")
                iface.mapCanvas().setCursor(_make_map_cursor(cursor_icon_path))
            elif accion_seleccionada == accion_eliminar:
                self.et_layer.startEditing()
                self.et_layer.deleteFeature(feat.id())
                self.et_layer.commitChanges()
                self.canvas.refresh()

        elif tipo == "Nodo":
            accion_eliminar = menu.addAction("Eliminar Nodo")
            menu.addSeparator()
            accion_cancelar = menu.addAction("Cancelar")
            accion_seleccionada = menu.exec_(global_pos)
            if accion_seleccionada == accion_eliminar:
                self.node_layer.startEditing()
                self.node_layer.deleteFeature(feat.id())
                self.node_layer.commitChanges()
                self.canvas.refresh()

        elif tipo in ("Interruptor", "Fusible", "Reconectador", "Relé"):
            target_layer = layer or self.switch_layer
            accion_editar = menu.addAction("Editar atributos")
            accion_eliminar = menu.addAction(f"Eliminar {tipo}")
            menu.addSeparator()
            accion_cancelar = menu.addAction("Cancelar")
            accion_seleccionada = menu.exec_(global_pos)
            if accion_seleccionada == accion_editar:
                self.show_edit_form_apparatus(feat, target_layer)
            elif accion_seleccionada == accion_eliminar:
                target_layer.startEditing()
                target_layer.deleteFeature(feat.id())
                target_layer.commitChanges()
                self.canvas.refresh()

    @staticmethod
    def _is_single_node_only_selection(grouped_elements):
        """True si la selección es un único nodo sin otros elementos asociados."""
        nodos = grouped_elements.get("Nodo")
        return bool(nodos and len(nodos) == 1 and len(grouped_elements) == 1)

    def show_selection_cascade_menu(self, grouped_elements, global_pos):
        """Menú en cascada por tipo/capa; cada ítem abre el menú de acciones del elemento."""
        menu = QMenu("Seleccionar elemento")
        for tipo in self._CASCADE_TYPE_ORDER:
            features = grouped_elements.get(tipo)
            if not features:
                continue
            features = sorted(
                features,
                key=lambda f: str(f["id"] if "id" in f.fields().names() else f.id()),
            )
            submenu = menu.addMenu(self._CASCADE_TYPE_LABELS.get(tipo, tipo))
            for feat in features:
                elem_id = feat["id"] if "id" in feat.fields().names() else feat.id()
                action = submenu.addAction(str(elem_id))
                action.triggered.connect(
                    lambda checked=False, t=tipo, f=feat: self.show_element_action_menu(t, f, QCursor.pos())
                )
        if not menu.actions():
            return
        menu.exec_(global_pos)

    def canvasPressEvent(self, event): #Este evento de dispara al presionar, no al hacer clic (presionar y soltar)
        print("canvasPressEvent")
        global estado_flujo_trabajo
        global estado_seleccion_linea
        global estado_seleccion_nodo
        global estado_seleccion_generador
        global estado_seleccion_pvsystem
        global estado_seleccion_carga
        global estado_seleccion_capacitor
        global estado_seleccion_interruptor
        global estado_seleccion_transformador
        global estado_seleccion_et
        global estado_edicion

        if event.button() == Qt.RightButton:
            print("Right button clicked")

            if estado_flujo_trabajo == "seleccion":
                # Clic derecho: selector en cascada por nodos cercanos y elementos asociados
                click_point = QgsPointXY(event.mapPoint())
                capas_objetivo = {
                    "Carga": self.load_layer,
                    "Generador": self.generator_layer,
                    "FV": self.pv_system_layer,
                    "Capacitor": self.capacitor_layer,
                    "Transformador": self.transformer_layer,
                    "ET": self.et_layer,
                    "Nodo": self.node_layer,
                }
                nodes_near = find_nodes_near_point(self.node_layer, click_point)
                grouped = collect_elements_associated_to_nodes(nodes_near, capas_objetivo)
                if grouped:
                    # Un solo nodo sin asociados: menú de acciones directo (sin cascada)
                    if self._is_single_node_only_selection(grouped):
                        self.show_element_action_menu("Nodo", grouped["Nodo"][0], event.globalPos())
                    else:
                        self.show_selection_cascade_menu(grouped, event.globalPos())
                else:
                    # Sin nodos/elementos topológicos: aparato de maniobra o línea por proximidad
                    apparatus_type, apparatus_layer, self.selected_switch = self.find_nearest_apparatus(click_point)
                    if self.selected_switch:
                        label = APARATOS_MANIOBRA[apparatus_type]["label"]
                        self.show_element_action_menu(label, self.selected_switch, QCursor.pos(), apparatus_layer)
                    else:
                        # 3) Si tampoco hay interruptor, buscar línea cercana
                        self.selected_line = find_nearest_line_for_editing(
                            self.line_layer,
                            QgsPointXY(event.mapPoint())
                        )

                        if self.selected_line:
                            # ----- menú para línea -----
                            menu = QMenu()
                            accion_editar   = menu.addAction("Editar atributos")
                            accion_clonar   = menu.addAction("Clonar línea")
                            accion_eliminar = menu.addAction("Eliminar línea")
                            menu.addSeparator()
                            accion_cancelar = menu.addAction("Cancelar")
                            accion_seleccionada = menu.exec_(QCursor.pos())

                            if accion_seleccionada == accion_editar:
                                self.show_edit_form_line(self.selected_line, self.line_layer)
                            elif accion_seleccionada == accion_clonar:
                                self.clonando = True
                                self.cloned_element = self.selected_line.attribute("id")                    
                                estado_flujo_trabajo = "linea"
                                estado_seleccion_linea = "Selec_None"
                                estado_edicion = "Insertando"
                                project_path = QgsProject.instance().homePath()
                                iconos_dir = ICONOS_DIR
                                cursor_icon_path = os.path.join(iconos_dir, "linea.cur")
                                iface.mapCanvas().setCursor(_make_map_cursor(cursor_icon_path))
                                print(f"Clonando línea: {self.cloned_element}")

                            elif accion_seleccionada == accion_eliminar:
                                self.line_layer.startEditing()
                                self.line_layer.deleteFeature(self.selected_line.id())
                                self.line_layer.commitChanges()
                                self.canvas.refresh()
            

            elif estado_flujo_trabajo in ["estacion_transformadora","nodo","linea","interruptor","carga","capacitor","generador","sistema_fotovoltaico","transformador"]:

                if getattr(self, 'clonando', False) and getattr(self, 'cloned_element', None):
                    self.clonando = False
                    self.cloned_element = None

                if estado_seleccion_linea == "N1_Selec":
                    estado_seleccion_linea = "Selec_None"
                    self.removeTempLineLayer()
                    self.line_layer.triggerRepaint()

                resetear_estados_a_inicial()


        elif event.button() == Qt.LeftButton:
            #print("Clic en el mapa en la posición:", event.mapPoint())
            print("Estado del flujo de trabajo:", estado_flujo_trabajo)
            #print("Botón", event.button())
            #print("Boton izq", Qt.LeftButton)
            if estado_flujo_trabajo == "seleccion":
                estado_seleccion_linea = "Selec_None" # puede ser cualquira de ["N1_Selec", "N2_Selec", "Selec_None"]
                estado_seleccion_nodo = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_generador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_pvsystem = "Selec_None"
                estado_seleccion_carga = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_capacitor = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_interruptor = "Selec_None"  # puede ser cualquira de ["L_Selec", "Selec_None"]
                estado_seleccion_transformador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_et = "Selec_None"
                print("Seleccionando")

                apparatus_type, apparatus_layer, self.selected_switch = self.find_nearest_apparatus(QgsPointXY(event.mapPoint()))

                if self.selected_switch:
                    label = APARATOS_MANIOBRA[apparatus_type]["label"]
                    print(f"{label} seleccionado: {self.selected_switch.id()}")
                    current_state = _normalize_control_state_value(self.selected_switch['State'] if "State" in self.selected_switch.fields().names() else "closed")
                    new_state = "closed" if current_state == "open" else "open"
                    if not apparatus_layer.isEditable():
                        apparatus_layer.startEditing()
                    if "State" in self.selected_switch.fields().names():
                        self.selected_switch.setAttribute('State', new_state)
                    if "Normal" in self.selected_switch.fields().names():
                        self.selected_switch.setAttribute('Normal', new_state)
                    if apparatus_layer.updateFeature(self.selected_switch):
                        print(f"Estado del {label} {self.selected_switch.id()} cambiado a {new_state}")
                    else:
                        print(f"Error al actualizar la característica del {label}.")
                    if not apparatus_layer.commitChanges():
                        print(f"Error al guardar los cambios en la capa de {apparatus_layer.name()}.")
                    else:
                        apparatus_layer.triggerRepaint()
                    apparatus_layer.removeSelection()

                else:
                    self.selected_node = find_nearest_node_index(self.node_layer, QgsPointXY(event.mapPoint()))

                    if self.selected_node:
                        estado_seleccion_nodo = "N_Selec"
                        print(f"Nodo seleccionado: {self.selected_node.id()}")
                        self.startNodes_Movement(self.selected_node.attribute("id"))
                        self.node_layer.selectByIds([self.selected_node.id()])
                        self.node_layer.triggerRepaint()
                        estado_edicion = "Moviendo_Nodo"


            elif estado_flujo_trabajo == "nodo":
                estado_seleccion_linea = "Selec_None" # puede ser cualquira de ["N1_Selec", "N2_Selec", "Selec_None"]
                estado_seleccion_generador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_pvsystem = "Selec_None"
                estado_seleccion_carga = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_capacitor = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_interruptor = "Selec_None"  # puede ser cualquira de ["L_Selec", "Selec_None"]
                estado_seleccion_transformador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_et = "Selec_None"

                print("agregando nodo")
                # Generar un ID único para el nodo
                unique_node_id = str(uuid.uuid4())
                # Asegurarse de que el nombre del campo sea exactamente "id"
                field_name = "id"
                # Verificar si el campo existe en la capa de nodos
                if field_name in self.node_layer.fields().names():
                    node_feature = QgsFeature(self.node_layer.fields())
                    node_feature.setAttribute(field_name, unique_node_id)
                    node_geometry = QgsGeometry.fromPointXY(QgsPointXY(event.mapPoint()))
                    node_feature.setGeometry(node_geometry)
                    # Añadir la característica a la capa de nodos
                    success, new_feature_ids = self.node_layer.dataProvider().addFeatures([node_feature])
                    if success:
                        print(f"Nodo agregado con unique_node_id: {unique_node_id}")
                        # print(f"new_feature_ids: {new_feature_ids}")
                        print(f"Feature.id: {new_feature_ids[0].id()}")
                        self.node_layer.triggerRepaint()
                        # vuelve a crear el indice espacial para agregar el nodo recien insertado
                    else:
                        print("Error al agregar el nodo.")
                else:
                    print(f"Error: El campo '{field_name}' no existe en la capa de nodos.")

            elif estado_flujo_trabajo == "linea":
                estado_seleccion_nodo = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_generador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_pvsystem = "Selec_None"
                estado_seleccion_carga = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_capacitor = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_interruptor = "Selec_None"  # puede ser cualquira de ["L_Selec", "Selec_None"]
                estado_seleccion_transformador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_et = "Selec_None"

                print("agregando linea")
                if estado_seleccion_linea == "Selec_None": # puede ser cualquira de ["N1_Selec", "N2_Selec", "Selec_None"]
                    #self.start_node = find_nearest_node(self.node_layer, QgsPoint(event.mapPoint()))
                    self.start_node = find_nearest_nodes_index(self.node_layer, QgsPointXY(event.mapPoint()))
                    if self.start_node:
                        estado_seleccion_linea = "N1_Selec"
                        self.createTempLineLayer()
                        print(f"Nodo de inicio ID: {self.start_node.id()}")
                    else:
                        print("Haga clic sobre el primer nodo")

                elif estado_seleccion_linea == "N1_Selec":
                    #self.end_node = find_nearest_node(self.node_layer, QgsPoint(event.mapPoint()))
                    self.end_node = find_nearest_nodes_index(self.node_layer, QgsPointXY(event.mapPoint()))
                    if self.end_node:
                        #estado_seleccion_linea = "Selec_None"                                                
                        #print(f"Nodo de fin ID: {self.end_node.id()}")
                        start_point = QgsPoint(self.start_node.geometry().asPoint())
                        end_point = QgsPoint(self.end_node.geometry().asPoint())
                        unique_line_id = str(uuid.uuid4())
                        field_names = ["id", "start_node", "end_node"]

                        if all(field_name in self.line_layer.fields().names() for field_name in field_names):
                            line_feature = QgsFeature(self.line_layer.fields())
                            line_feature.setAttribute("id", unique_line_id)
                            line_feature.setAttribute("start_node", self.start_node.attribute("id"))
                            line_feature.setAttribute("end_node", self.end_node.attribute("id"))
                            line_geometry = QgsGeometry.fromPolyline([start_point, end_point])
                            line_feature.setGeometry(line_geometry)

                            distance_calculator = QgsDistanceArea()
                            distance_calculator.setSourceCrs(self.line_layer.crs(), QgsProject.instance().transformContext())
                            distance_calculator.setEllipsoid('WGS84')  # opcional, mejora precisión
                            length_meters = distance_calculator.measureLength(line_geometry)
                            line_feature.setAttribute("length", str(round(length_meters, 2)))
                            line_feature.setAttribute("units", "4")  # valor fijo como texto

                            # Clonar atributos de la línea original si corresponde
                            if getattr(self, 'clonando', False) and getattr(self, 'cloned_element', None):
                                original_feat = find_line_by_uuid(self.line_layer, self.cloned_element)
                                if original_feat:
                                    # (2025-08-18) Se elimina el atributo 'enabled' de líneas: no clonar
                                    exclude_fields = ["id", "start_node", "end_node", "length", "units", "enabled"]
                                    for field in self.line_layer.fields():
                                        field_name = field.name()
                                        if field_name not in exclude_fields:
                                            try:
                                                value = original_feat.attribute(field_name)
                                                line_feature.setAttribute(field_name, value)
                                            except Exception as e:
                                                print(f"No se pudo clonar el campo {field_name}: {e}")
                                #self.clonando = False
                                #self.cloned_element = None

                            success, new_feature_ids = self.line_layer.dataProvider().addFeatures([line_feature])
                            if success:
                                estado_seleccion_linea = "Selec_None"
                                self.removeTempLineLayer()
                                print(f"Línea agregada con ID: {unique_line_id}")
                                # print(f"new_feature_ids: {new_feature_ids}")
                                print(f"Feature.id: {new_feature_ids[0].id()}")
                                self.line_layer.triggerRepaint()
                            else:
                                print("Error al agregar la línea.")
                        else:
                            print("Error: Campos faltantes en la capa de líneas.")
                    else:
                        print("Haga clic sobre el segundo nodo")


            elif estado_flujo_trabajo == "generador":
                estado_seleccion_linea = "Selec_None" # puede ser cualquira de ["N1_Selec", "N2_Selec", "Selec_None"]
                estado_seleccion_nodo = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                #estado_seleccion_generador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_pvsystem = "Selec_None"
                estado_seleccion_carga = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_capacitor = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_interruptor = "Selec_None"  # puede ser cualquira de ["L_Selec", "Selec_None"]
                estado_seleccion_transformador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_et = "Selec_None"

                print("agregando generador")
                if estado_seleccion_generador == "Selec_None":
                    self.start_node = find_nearest_nodes_index(self.node_layer, QgsPointXY(event.mapPoint()))
                    if self.start_node:
                        #print(f"Nodo ID: {self.start_node.id()}")
                        start_point = QgsPointXY(self.start_node.geometry().asPoint())
                        unique_generator_id = str(uuid.uuid4())
                        field_names = ["id", "start_node"]
                        if all(field_name in self.generator_layer.fields().names() for field_name in field_names):
                            generator_feature = QgsFeature(self.generator_layer.fields())
                            generator_feature.setAttribute("id", unique_generator_id)
                            generator_feature.setAttribute("start_node", self.start_node.attribute("id"))

                            ### Aqui generador ###
                            # Clonar atributos del generador original si corresponde
                            if getattr(self, 'clonando', False) and getattr(self, 'cloned_element', None):
                                original_feat = None
                                for feature in self.generator_layer.getFeatures():
                                    if feature['id'] == self.cloned_element:
                                        original_feat = feature
                                        break
                                if original_feat:
                                    exclude_fields = ["id", "start_node"]
                                    for field in self.generator_layer.fields():
                                        field_name = field.name()
                                        if field_name not in exclude_fields:
                                            value = original_feat.attribute(field_name)
                                            generator_feature.setAttribute(field_name, value)

                            generator_geometry = QgsGeometry.fromPointXY(start_point)
                            generator_feature.setGeometry(generator_geometry)
                            success, new_feature_ids = self.generator_layer.dataProvider().addFeatures([generator_feature])
                            if success:
                                estado_seleccion_generador = "Selec_None"
                                print(f"Generador agregado con ID: {unique_generator_id}")
                                print(f"Feature.id: {new_feature_ids[0].id()}")
                                self.generator_layer.triggerRepaint()
                            else:
                                print("Error al agregar el generador.")
                        else:
                            print("Error: Campos faltantes en la capa de generadores.")
                    else:
                        print("Haga clic sobre un nodo")


            elif estado_flujo_trabajo == "sistema_fotovoltaico":
                estado_seleccion_linea = "Selec_None"
                estado_seleccion_nodo = "Selec_None"
                estado_seleccion_generador = "Selec_None"
                # estado_seleccion_pvsystem = "Selec_None"
                estado_seleccion_carga = "Selec_None"
                estado_seleccion_capacitor = "Selec_None"
                estado_seleccion_interruptor = "Selec_None"
                estado_seleccion_transformador = "Selec_None"
                estado_seleccion_et = "Selec_None"                    

                print("agregando sistema fotovoltaico")
                if estado_seleccion_pvsystem == "Selec_None":
                    self.start_node = find_nearest_nodes_index(self.node_layer, QgsPointXY(event.mapPoint()))
                    if self.start_node:
                        start_point = QgsPointXY(self.start_node.geometry().asPoint())
                        unique_pvsystem_id = str(uuid.uuid4())
                        field_names = ["id", "start_node"]
                        if all(field_name in self.pv_system_layer.fields().names() for field_name in field_names):
                            pvsystem_feature = QgsFeature(self.pv_system_layer.fields())
                            pvsystem_feature.setAttribute("id", unique_pvsystem_id)
                            pvsystem_feature.setAttribute("start_node", self.start_node.attribute("id"))

                            ### Aqui sistemas fotovoltaicos ###
                            # Clonar atributos del sistema fotovoltaico original si corresponde
                            if getattr(self, 'clonando', False) and getattr(self, 'cloned_element', None):
                                original_feat = None
                                for feature in self.pv_system_layer.getFeatures():
                                    if feature['id'] == self.cloned_element:
                                        original_feat = feature
                                        break
                                if original_feat:
                                    exclude_fields = ["id", "start_node"]
                                    for field in self.pv_system_layer.fields():
                                        field_name = field.name()
                                        if field_name not in exclude_fields:
                                            value = original_feat.attribute(field_name)
                                            pvsystem_feature.setAttribute(field_name, value)

                            pvsystem_geometry = QgsGeometry.fromPointXY(start_point)
                            pvsystem_feature.setGeometry(pvsystem_geometry)
                            success, new_feature_ids = self.pv_system_layer.dataProvider().addFeatures([pvsystem_feature])
                            if success:
                                estado_seleccion_pvsystem = "Selec_None"
                                print(f"Sistema fotovoltaico agregado con ID: {unique_pvsystem_id}")
                                print(f"Feature.id: {new_feature_ids[0].id()}")
                                self.pv_system_layer.triggerRepaint()
                            else:
                                print("Error al agregar el sistema fotovoltaico.")
                        else:
                            print("Error: Campos faltantes en la capa de sistemas fotovoltaicos.")
                    else:
                        print("Haga clic sobre un nodo")


            elif estado_flujo_trabajo == "carga":
                estado_seleccion_linea = "Selec_None" # puede ser cualquira de ["N1_Selec", "N2_Selec", "Selec_None"]
                estado_seleccion_nodo = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_generador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_pvsystem = "Selec_None"
                #estado_seleccion_carga = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_capacitor = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_interruptor = "Selec_None"  # puede ser cualquira de ["L_Selec", "Selec_None"]
                estado_seleccion_transformador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_et = "Selec_None"

                print("agregando carga")
                if estado_seleccion_carga == "Selec_None":
                    self.start_node = find_nearest_nodes_index(self.node_layer, QgsPointXY(event.mapPoint()))
                    if self.start_node:
                        #print(f"Nodo ID: {self.start_node.id()}")
                        start_point = QgsPointXY(self.start_node.geometry().asPoint())
                        unique_load_id = str(uuid.uuid4())
                        field_names = ["id", "start_node"]
                        if all(field_name in self.load_layer.fields().names() for field_name in field_names):
                            load_feature = QgsFeature(self.load_layer.fields())
                            load_feature.setAttribute("id", unique_load_id)
                            load_feature.setAttribute("start_node", self.start_node.attribute("id"))

                            # Clonar atributos de la carga original si corresponde
                            if getattr(self, 'clonando', False) and getattr(self, 'cloned_element', None):
                                original_feat = None
                                for feature in self.load_layer.getFeatures():
                                    if feature['id'] == self.cloned_element:
                                        original_feat = feature
                                        break
                                if original_feat:
                                    exclude_fields = ["id", "start_node"]
                                    for field in self.load_layer.fields():
                                        field_name = field.name()
                                        if field_name not in exclude_fields:
                                            value = original_feat.attribute(field_name)
                                            load_feature.setAttribute(field_name, value)

                            load_geometry = QgsGeometry.fromPointXY(start_point)
                            load_feature.setGeometry(load_geometry)
                            success, new_feature_ids = self.load_layer.dataProvider().addFeatures([load_feature])
                            if success:
                                estado_seleccion_carga = "Selec_None"
                                print(f"Carga agregada con ID: {unique_load_id}")
                                print(f"Feature.id: {new_feature_ids[0].id()}")
                                self.load_layer.triggerRepaint()
                            else:
                                print("Error al agregar la carga.")
                        else:
                            print("Error: Campos faltantes en la capa de cargas.")
                    else:
                        print("Haga clic sobre un nodo")


            elif estado_flujo_trabajo == "capacitor":
                estado_seleccion_linea = "Selec_None"
                estado_seleccion_nodo = "Selec_None"
                estado_seleccion_generador = "Selec_None"
                estado_seleccion_pvsystem = "Selec_None"
                estado_seleccion_carga = "Selec_None"
                # estado_seleccion_capacitor = "Selec_None"
                estado_seleccion_interruptor = "Selec_None"
                estado_seleccion_transformador = "Selec_None"
                estado_seleccion_et = "Selec_None"

                print("agregando capacitor")
                if estado_seleccion_capacitor == "Selec_None":
                    self.start_node = find_nearest_nodes_index(self.node_layer, QgsPointXY(event.mapPoint()))
                    if self.start_node:
                        start_point = QgsPointXY(self.start_node.geometry().asPoint())
                        unique_capacitor_id = str(uuid.uuid4())
                        field_names = ["id", "start_node"]
                        if all(field_name in self.capacitor_layer.fields().names() for field_name in field_names):
                            capacitor_feature = QgsFeature(self.capacitor_layer.fields())
                            capacitor_feature.setAttribute("id", unique_capacitor_id)
                            capacitor_feature.setAttribute("start_node", self.start_node.attribute("id"))

                            ### Aqui capacitores ###
                            # Clonar atributos del capacitor original si corresponde
                            if getattr(self, 'clonando', False) and getattr(self, 'cloned_element', None):
                                original_feat = None
                                for feature in self.capacitor_layer.getFeatures():
                                    if feature['id'] == self.cloned_element:
                                        original_feat = feature
                                        break
                                if original_feat:
                                    exclude_fields = ["id", "start_node"]
                                    for field in self.capacitor_layer.fields():
                                        field_name = field.name()
                                        if field_name not in exclude_fields:
                                            value = original_feat.attribute(field_name)
                                            capacitor_feature.setAttribute(field_name, value)

                            capacitor_geometry = QgsGeometry.fromPointXY(start_point)
                            capacitor_feature.setGeometry(capacitor_geometry)
                            success, new_feature_ids = self.capacitor_layer.dataProvider().addFeatures([capacitor_feature])
                            if success:
                                estado_seleccion_capacitor = "Selec_None"
                                print(f"Capacitor agregado con ID: {unique_capacitor_id}")
                                print(f"Feature.id: {new_feature_ids[0].id()}")
                                self.capacitor_layer.triggerRepaint()
                            else:
                                print("Error al agregar el capacitor.")
                        else:
                            print("Error: Campos faltantes en la capa de capacitores.")
                    else:
                        print("Haga clic sobre un nodo")

            elif estado_flujo_trabajo == "interruptor":
                estado_seleccion_linea = "Selec_None" # puede ser cualquira de ["N1_Selec", "N2_Selec", "Selec_None"]
                estado_seleccion_nodo = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_generador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_pvsystem = "Selec_None"
                estado_seleccion_carga = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_capacitor = "Selec_None"
                #estado_seleccion_interruptor = "Selec_None"  # puede ser cualquira de ["L_Selec", "Selec_None"]
                estado_seleccion_transformador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_et = "Selec_None"

                print("agregando interruptor")
                if estado_seleccion_interruptor == "Selec_None":
                    self.linked_line, terminal, point_on_line  = find_nearest_line_index(self.line_layer, self.node_layer, QgsPointXY(event.mapPoint()))
                    if self.linked_line:
                        #print(f"Nodo ID: {self.start_node.id()}")
                        start_point = point_on_line
                        apparatus_type = tipo_aparato_maniobra
                        apparatus_layer = self.get_apparatus_layer(apparatus_type)
                        apparatus_label = APARATOS_MANIOBRA.get(apparatus_type, APARATOS_MANIOBRA["interruptor"])["label"]
                        unique_switch_id = str(uuid.uuid4())
                        field_names = ["id", "MonObj", "MonTerm", "SwObj", "SwTerm"]
                        if apparatus_layer and all(field_name in apparatus_layer.fields().names() for field_name in field_names):
                            switch_feature = QgsFeature(apparatus_layer.fields())
                            line_ref = f"Line.{self.linked_line.attribute('id')}"
                            switch_feature.setAttribute("id", unique_switch_id)
                            switch_feature.setAttribute("MonObj", line_ref)
                            switch_feature.setAttribute("MonTerm", terminal)
                            switch_feature.setAttribute("SwObj", line_ref)
                            switch_feature.setAttribute("SwTerm", terminal)
                            if "Normal" in apparatus_layer.fields().names():
                                switch_feature.setAttribute("Normal", "closed")
                            if "State" in apparatus_layer.fields().names():
                                switch_feature.setAttribute("State", "closed")
                            switch_geometry = start_point
                            switch_feature.setGeometry(switch_geometry)
                            success, new_feature_ids = apparatus_layer.dataProvider().addFeatures([switch_feature])
                            if success:
                                estado_seleccion_interruptor = "Selec_None"
                                print(f"{apparatus_label} agregado con ID: {unique_switch_id}")
                                print(f"Feature.id: {new_feature_ids[0].id()}")
                                apparatus_layer.triggerRepaint()
                            else:
                                print(f"Error al agregar el {apparatus_label}.")
                        else:
                            print(f"Error: Campos faltantes en la capa de {apparatus_label}.")
                    else:
                        print("Haga clic sobre una línea")


            elif estado_flujo_trabajo == "transformador":
                estado_seleccion_linea = "Selec_None" # puede ser cualquira de ["N1_Selec", "N2_Selec", "Selec_None"]
                estado_seleccion_nodo = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_generador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_pvsystem = "Selec_None"
                estado_seleccion_carga = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_capacitor = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_interruptor = "Selec_None"  # puede ser cualquira de ["L_Selec", "Selec_None"]
                #estado_seleccion_transformador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_et = "Selec_None"

                print("agregando transformador")
                if estado_seleccion_transformador == "Selec_None":
                    self.start_node = find_nearest_nodes_index(self.node_layer, QgsPointXY(event.mapPoint()))
                    if self.start_node:

                        start_point = QgsPointXY(self.start_node.geometry().asPoint())

                        # *********Primero debo crear el nodo de media tensión<<<<<******************
                        unique_node_id = str(uuid.uuid4())
                        # Asegurarse de que el nombre del campo sea exactamente "id"
                        field_name = "id"
                        # Verificar si el campo existe en la capa de nodos
                        if field_name in self.node_layer.fields().names():
                            node_feature = QgsFeature(self.node_layer.fields())
                            node_feature.setAttribute(field_name, unique_node_id)
                            node_geometry = QgsGeometry.fromPointXY(start_point)
                            node_feature.setGeometry(node_geometry)
                            # Añadir la característica a la capa de nodos
                            success, new_feature_ids = self.node_layer.dataProvider().addFeatures([node_feature])
                            if success:
                                print(f"Nodo MT agregado con unique_node_id: {unique_node_id}")
                                # print(f"new_feature_ids: {new_feature_ids}")
                                print(f"Feature.id: {new_feature_ids[0].id()}")
                                self.node_layer.triggerRepaint()
                                # vuelve a crear el indice espacial para agregar el nodo recien insertado
                            else:
                                print("Error al agregar el nodo.")
                        else:
                            print(f"Error: El campo '{field_name}' no existe en la capa de nodos.")
                        # *********>>>>>>Primero debo agregar el nodo de baja tensión******************

                        #print(f"Nodo ID: {self.start_node.id()}")
                        #start_point = QgsPointXY(self.start_node.geometry().asPoint())
                        unique_transformer_id = str(uuid.uuid4())
                        field_names = ["id", "wdg1_node", "wdg2_node"]
                        if all(field_name in self.transformer_layer.fields().names() for field_name in field_names):
                            transformer_feature = QgsFeature(self.transformer_layer.fields())
                            transformer_feature.setAttribute("id", unique_transformer_id)
                            transformer_feature.setAttribute("wdg1_node", self.start_node.attribute("id"))                            
                            transformer_feature.setAttribute("wdg2_node", unique_node_id)

                            # Clonar atributos del transformador original si corresponde
                            if getattr(self, 'clonando', False) and getattr(self, 'cloned_element', None):
                                original_feat = None
                                for feature in self.transformer_layer.getFeatures():
                                    if feature['id'] == self.cloned_element:
                                        original_feat = feature
                                        break
                                if original_feat:
                                    exclude_fields = ["id", "wdg1_node", "wdg2_node"]
                                    for field in self.transformer_layer.fields():
                                        field_name = field.name()
                                        if field_name not in exclude_fields:
                                            value = original_feat.attribute(field_name)
                                            transformer_feature.setAttribute(field_name, value)

                            transformer_geometry = QgsGeometry.fromPointXY(start_point)
                            transformer_feature.setGeometry(transformer_geometry)
                            success, new_feature_ids = self.transformer_layer.dataProvider().addFeatures([transformer_feature])
                            if success:
                                estado_seleccion_transformador = "Selec_None"
                                print(f"Transformador agregado con ID: {unique_transformer_id}")
                                print(f"Feature.id: {new_feature_ids[0].id()}")
                                self.transformer_layer.triggerRepaint()
                            else:
                                print("Error al agregar la transformador.")
                        else:
                            print("Error: Campos faltantes en la capa de transformadores.")

                    else:
                        print("Haga clic sobre un nodo")


            elif estado_flujo_trabajo == "estacion_transformadora":
                estado_seleccion_linea = "Selec_None" # puede ser cualquira de ["N1_Selec", "N2_Selec", "Selec_None"]
                estado_seleccion_nodo = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_generador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_pvsystem = "Selec_None"
                estado_seleccion_carga = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_capacitor = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                estado_seleccion_interruptor = "Selec_None"  # puede ser cualquira de ["L_Selec", "Selec_None"]
                estado_seleccion_transformador = "Selec_None"  # puede ser cualquira de ["N_Selec", "Selec_None"]
                #estado_seleccion_et = "Selec_None"

                print("agregando estacion transformadora")
                
                # *********Primero debo crear el nodo SourceBus ******************
                unique_node_id = str(uuid.uuid4())
                field_name = "id"
                if field_name in self.node_layer.fields().names():
                    node_feature = QgsFeature(self.node_layer.fields())
                    node_feature.setAttribute(field_name, unique_node_id)
                    node_geometry = QgsGeometry.fromPointXY(QgsPointXY(event.mapPoint()))
                    node_feature.setGeometry(node_geometry)
                    success, new_feature_ids = self.node_layer.dataProvider().addFeatures([node_feature])
                    if success:
                        print(f"Nodo MT agregado con unique_node_id: {unique_node_id}")
                        print(f"Feature.id: {new_feature_ids[0].id()}")
                        self.node_layer.triggerRepaint()
                    else:
                        print("Error al agregar el nodo.")
                else:
                    print(f"Error: El campo '{field_name}' no existe en la capa de nodos.")

                # *********Luego debo crear el id para la estacion transformadora******************

                unique_et_id = str(uuid.uuid4())
                field_names = ["id", "start_node"]
                if all(field_name in self.et_layer.fields().names() for field_name in field_names):
                    et_feature = QgsFeature(self.et_layer.fields())
                    et_feature.setAttribute("id", unique_et_id)
                    et_feature.setAttribute("start_node", unique_node_id)                            
                    # --- Clonado de atributos (si corresponde) ---
                    if getattr(self, 'clonando', False) and getattr(self, 'cloned_element', None):
                        original_feat = None
                        for feature in self.et_layer.getFeatures():
                            if feature['id'] == self.cloned_element:
                                original_feat = feature
                                break
                        if original_feat:
                            exclude_fields = ["id", "start_node"]
                            for field in self.et_layer.fields():
                                field_name = field.name()
                                if field_name not in exclude_fields:
                                    try:
                                        value = original_feat.attribute(field_name)
                                        et_feature.setAttribute(field_name, value)
                                    except Exception as e:
                                        print(f"No se pudo clonar el campo {field_name}: {e}")
                        # limpiar flags de clonado
                        self.clonando = False
                        self.cloned_element = None
                    et_geometry = QgsGeometry.fromPointXY(QgsPointXY(event.mapPoint()))
                    et_feature.setGeometry(et_geometry)
                    success, new_feature_ids = self.et_layer.dataProvider().addFeatures([et_feature])
                    if success:
                        #estado_seleccion_et = "Selec_None"
                        print(f"estacion transformadora agregada con ID: {unique_et_id}")
                        print(f"Feature.id: {new_feature_ids[0].id()}")
                        self.et_layer.triggerRepaint()
                    else:
                        print("Error al agregar la estacion transformadora.")
                else:
                    print("Error: Campos faltantes en la capa de estacion_transformadora.")



    def canvasMoveEvent(self, event):
        global estado_flujo_trabajo
        global estado_seleccion_linea
        global estado_seleccion_generador
        global estado_seleccion_pvsystem
        global estado_seleccion_carga
        global estado_seleccion_capacitor
        global estado_edicion

        #print(f"Botón Presionado: {event.button()}")
        # NOTA--> Este evento "canvasMoveEvent" no trae la información del botón presionado
        # Por lo tanto no podemos usar esto para la lógica
        clicked_point = event.mapPoint()

        if estado_flujo_trabajo == "linea":
            if estado_seleccion_linea == "N1_Selec":
                self.redrawTempLineLayer(event)
            nearby_node = find_nearest_node_index(self.node_layer, QgsPointXY(event.mapPoint()))
            if nearby_node:
                print(f"Nodo cercano: {nearby_node.id()}")
                # Seleccionar el nodo encontrado
                self.node_layer.selectByIds([nearby_node.id()])
                self.node_layer.triggerRepaint()
            else:
                print("No se encontró un nodo cercano")
                self.node_layer.removeSelection()


        elif estado_flujo_trabajo == "generador":
            nearby_node = find_nearest_node_index(self.node_layer, QgsPointXY(event.mapPoint()))
            if nearby_node:
                print(f"Nodo cercano: {nearby_node.id()}")
                # Seleccionar el nodo encontrado
                self.node_layer.selectByIds([nearby_node.id()])
                self.node_layer.triggerRepaint()
            else:
                print("No se encontró un nodo cercano")
                self.node_layer.removeSelection()


        elif estado_flujo_trabajo == "sistema_fotovoltaico":
            nearby_node = find_nearest_node_index(self.node_layer, QgsPointXY(event.mapPoint()))
            if nearby_node:
                print(f"Nodo cercano: {nearby_node.id()}")
                # Seleccionar el nodo encontrado
                self.node_layer.selectByIds([nearby_node.id()])
                self.node_layer.triggerRepaint()
            else:
                print("No se encontró un nodo cercano")
                self.node_layer.removeSelection()


        elif estado_flujo_trabajo == "carga":
            nearby_node = find_nearest_node_index(self.node_layer, QgsPointXY(event.mapPoint()))
            if nearby_node:
                print(f"Nodo cercano: {nearby_node.id()}")
                # Seleccionar el nodo encontrado
                self.node_layer.selectByIds([nearby_node.id()])
                self.node_layer.triggerRepaint()
            else:
                print("No se encontró un nodo cercano")
                self.node_layer.removeSelection()


        elif estado_flujo_trabajo == "capacitor":
            nearby_node = find_nearest_node_index(self.node_layer, QgsPointXY(event.mapPoint()))
            if nearby_node:
                print(f"Nodo cercano: {nearby_node.id()}")
                self.node_layer.selectByIds([nearby_node.id()])
                self.node_layer.triggerRepaint()
            else:
                print("No se encontró un nodo cercano")
                self.node_layer.removeSelection()


        elif estado_flujo_trabajo == "interruptor":
            nearby_line, terminal, point_on_line = find_nearest_line_index(self.line_layer, self.node_layer, QgsPointXY(event.mapPoint()))
            
            if nearby_line:
                print(f"Línea cercana: {nearby_line.id()}, Terminal: {terminal}")
                self.line_layer.selectByIds([nearby_line.id()])
                self.line_layer.triggerRepaint()
            else:
                print("No se encontró una línea cercana")
                self.line_layer.removeSelection()  #FIJARSE SI SE ESTA ACCEDIENDO CORRECTAMENTE A LA CAPA


        elif estado_flujo_trabajo == "transformador":
            nearby_node = find_nearest_node_index(self.node_layer, QgsPointXY(event.mapPoint()))
            if nearby_node:
                print(f"Nodo cercano: {nearby_node.id()}")
                # Seleccionar el nodo encontrado
                self.node_layer.selectByIds([nearby_node.id()])
                self.node_layer.triggerRepaint()
            else:
                print("No se encontró un nodo cercano")
                self.node_layer.removeSelection()


        if estado_edicion == "Moviendo_Nodo" and self.selected_node:

            for generator_feat in self.associated_generators:
                self.updateGeneratorGeometry(generator_feat, QgsPointXY(clicked_point))

            for pvsystem_feat in self.associated_pvsystems:
                self.updatePvsystemGeometry(pvsystem_feat, QgsPointXY(clicked_point))

            for load_feat in self.associated_loads:
                self.updateLoadGeometry(load_feat, QgsPointXY(clicked_point))

            for capacitor_feat in self.associated_capacitors:
                self.updateCapacitorGeometry(capacitor_feat, QgsPointXY(clicked_point))

            for transformer_feat in self.associated_transformers:
                self.updateTransformerGeometry(transformer_feat, QgsPointXY(clicked_point))

            for et_feat in self.associated_ets:
                self.updateEtGeometry(et_feat, QgsPointXY(clicked_point))

            for node_feat in self.associated_nodes:
                updateNodeGeometry(self.node_layer, node_feat, clicked_point)
                moving_node_id = node_feat.attribute("id")

            for line_feat in self.associated_lines:
                self.updateLine_Geometry(line_feat)

            for apparatus_layer, switch_feat in self.associated_apparatus:
                self.updateSwitchGeometry(switch_feat, apparatus_layer)


    def canvasReleaseEvent(self, event):
        #print(f"canvasReleaseEvent:")
        global estado_edicion
        global estado_seleccion_nodo

        print("canvasReleaseEvent")
        print(f"Botón Liberado: {event.button()}")

        self.node_layer.removeSelection()
        #self.node_bt_layer.removeSelection()
        self.line_layer.removeSelection()
        #self.line_bt_layer.removeSelection()
        for _, apparatus_layer in self.iter_apparatus_layers():
            apparatus_layer.removeSelection()

        if estado_edicion == "Moviendo_Nodo":
            estado_edicion = "Selec_None"
            estado_seleccion_nodo = "Selec_None"
            # Finalizar la edición y guardar los cambios
            self.node_layer.commitChanges()
            self.line_layer.commitChanges()
            self.generator_layer.commitChanges()
            self.pv_system_layer.commitChanges()
            self.load_layer.commitChanges()
            self.capacitor_layer.commitChanges()
            for _, apparatus_layer in self.iter_apparatus_layers():
                apparatus_layer.commitChanges()
            self.transformer_layer.commitChanges()
            self.et_layer.commitChanges()
            self.selected_node = None
            self.associated_lines = []
            self.associated_nodes = [] 
            self.associated_generators = []
            self.associated_pvsystems = []
            self.associated_loads = []
            self.associated_capacitors = []
            self.associated_switches = []
            self.associated_apparatus = []
            self.associated_transformers = []
            self.associated_ets = []

    def startNodes_Movement(self, node_id):
        print(f"startNodes_Movement:")        
        self.associated_nodes = []  # Esto es para mover los nodos de transformadores
        self.associated_lines = []
        self.associated_loads = []
        self.associated_capacitors = []
        self.associated_switches = []
        self.associated_apparatus = []

        first_node = find_node_by_uuid(self.node_layer, node_id)
        if first_node:
            self.associated_nodes.append(first_node)

        self.associated_generators = [feat for feat in self.generator_layer.getFeatures() if feat['start_node'] == node_id]
        self.associated_pvsystems = [feat for feat in self.pv_system_layer.getFeatures() if feat['start_node'] == node_id]
        #self.associated_loads = [feat for feat in self.load_layer.getFeatures() if feat['start_node'] == node_id]
        self.associated_transformers = [feat for feat in self.transformer_layer.getFeatures() if feat['wdg1_node'] == node_id]
        self.associated_ets = [feat for feat in self.et_layer.getFeatures() if feat['start_node'] == node_id]

        for transformer_feat in self.associated_transformers:
            node_id = transformer_feat.attribute("wdg2_node")
            node_for_transformer = find_node_by_uuid(self.node_layer, node_id)
            if node_for_transformer:
                self.associated_nodes.append(node_for_transformer)
        
        for node_feat in self.associated_nodes:
            node_id = node_feat.attribute("id")

            lines_for_associated_node = [feat for feat in self.line_layer.getFeatures() if feat['start_node'] == node_id or feat['end_node'] == node_id]
            if lines_for_associated_node:
                self.associated_lines.extend(lines_for_associated_node)

            loads_for_associated_node = [feat for feat in self.load_layer.getFeatures() if feat['start_node'] == node_id]
            if loads_for_associated_node:
                self.associated_loads.extend(loads_for_associated_node)
            
            capacitors_for_associated_node = [feat for feat in self.capacitor_layer.getFeatures() if feat['start_node'] == node_id]
            if capacitors_for_associated_node:
                self.associated_capacitors.extend(capacitors_for_associated_node)

        for line_feat in self.associated_lines:
            line_id = line_feat.attribute("id")
            # Buscar aparatos de maniobra asociados a la línea actual
            for apparatus_type, apparatus_layer in self.iter_apparatus_layers():
                apparatus_for_line = [
                    (apparatus_layer, apparatus_feat)
                    for apparatus_feat in apparatus_layer.getFeatures()
                    if _apparatus_references_line(apparatus_feat, line_id)
                ]
                self.associated_apparatus.extend(apparatus_for_line)
      
    def createTempLineLayer(self):
        self.temp_line_layer = QgsVectorLayer("LineString?crs=EPSG:4326", "temp_line", "memory")  # Crear la capa temporal en el constructor
        QgsProject.instance().addMapLayer(self.temp_line_layer)  # Añadir la capa temporal al proyecto        
        self.temp_line_layer_provider = self.temp_line_layer.dataProvider()
        #self.temp_line_layer_provider.addAttributes([QgsField("id", QVariant.String)])
        #self.temp_line_layer_provider.addAttributes([QgsField("id", QMetaType.QString)])
        self.temp_line_layer.updateFields()
        self.temp_line_feature = None
        # Configurar la simbología para hacer visible la geometría en el mapa
        symbol = QgsLineSymbol.createSimple({'color': 'red', 'width': '0.2', 'line_style': 'dash'})
        renderer = QgsSingleSymbolRenderer(symbol)
        self.temp_line_layer.setRenderer(renderer)
        self.canvas.refresh()

    def redrawTempLineLayer(self, event):
        self.temp_line_layer_provider.deleteFeatures(self.temp_line_layer.allFeatureIds())
        self.temp_line_layer.triggerRepaint()
        # Crear una nueva línea auxiliar entre el punto de inicio y la posición actual del cursor
        start_point = QgsPoint(self.start_node.geometry().asPoint())
        end_point = QgsPoint(event.mapPoint().x(), event.mapPoint().y())
        #unique_temp_line_id = str(uuid.uuid4())
        temp_line_feature = QgsFeature(self.temp_line_layer.fields())
        #temp_line_feature.setAttribute("id", unique_temp_line_id)
        temp_line_geometry = QgsGeometry.fromPolyline([start_point, end_point])
        temp_line_feature.setGeometry(temp_line_geometry)
        # Añadir la línea auxiliar a la capa temporal
        self.temp_line_layer_provider.addFeature(temp_line_feature)
        # Guardar la referencia a la nueva línea auxiliar
        self.temp_line_feature = temp_line_feature
        # Forzar la actualización del lienzo
        self.canvas.refresh()

    def removeTempLineLayer(self):
        """Elimina con seguridad la capa temporal si existe."""
        try:
            if hasattr(self, "temp_line_layer") and self.temp_line_layer:
                if hasattr(self, "temp_line_layer_provider") and self.temp_line_layer_provider:
                    try:
                        self.temp_line_layer_provider.deleteFeatures(self.temp_line_layer.allFeatureIds())
                    except Exception:
                        pass
                try:
                    self.temp_line_layer.triggerRepaint()
                except Exception:
                    pass
                try:
                    QgsProject.instance().removeMapLayer(self.temp_line_layer.id())
                except Exception:
                    pass
                self.temp_line_layer = None
                self.temp_line_layer_provider = None
        except Exception:
            pass

    def updateTransformerGeometry(self, transformer_feat, new_point):
        self.transformer_layer.startEditing()
        self.transformer_layer.changeGeometry(transformer_feat.id(), QgsGeometry.fromPointXY(new_point))

    def updateEtGeometry(self, et_feat, new_point):
        self.et_layer.startEditing()
        self.et_layer.changeGeometry(et_feat.id(), QgsGeometry.fromPointXY(new_point))

    def updateGeneratorGeometry(self, generator_feat, new_point):
        self.generator_layer.startEditing()
        self.generator_layer.changeGeometry(generator_feat.id(), QgsGeometry.fromPointXY(new_point))
    
    def updatePvsystemGeometry(self, pvsystem_feat, new_point):
        self.pv_system_layer.startEditing()
        self.pv_system_layer.changeGeometry(pvsystem_feat.id(), QgsGeometry.fromPointXY(new_point))

    def updateLoadGeometry(self, load_feat, new_point):
        self.load_layer.startEditing()
        self.load_layer.changeGeometry(load_feat.id(), QgsGeometry.fromPointXY(new_point))

    def updateCapacitorGeometry(self, capacitor_feat, new_point):
        self.capacitor_layer.startEditing()
        self.capacitor_layer.changeGeometry(capacitor_feat.id(), QgsGeometry.fromPointXY(new_point))

    def updateSwitchGeometry(self, switch_feat, apparatus_layer=None):
        target_layer = apparatus_layer or self.switch_layer
        target_layer.startEditing()
        line_id = _apparatus_line_id(switch_feat)
        # Buscar la característica de línea actualizada por su ID
        line_feat = find_line_by_uuid(self.line_layer, line_id)
        if line_feat:
            # Calcular la nueva posición del aparato basándose en la geometría actualizada de la línea
            new_switch_point = find_point_on_line(line_feat, _apparatus_terminal(switch_feat))
            if new_switch_point:
                target_layer.changeGeometry(switch_feat.id(), new_switch_point)
                #print(f"Moviendo Switch: {switch_feat.id()} a nueva posición")
            else:
                print("No se pudo calcular la nueva posición del aparato de maniobra")
        else:
            print("Línea asociada al aparato de maniobra no encontrada")


    def updateLine_Geometry(self, line_feat):
        self.line_layer.startEditing()
        node1_feat = find_node_by_uuid(self.node_layer, line_feat['start_node'])
        node2_feat = find_node_by_uuid(self.node_layer, line_feat['end_node'])
        new_point_n1 = QgsPointXY(node1_feat.geometry().asPoint())
        new_point_n2 = QgsPointXY(node2_feat.geometry().asPoint())

        line_geom = line_feat.geometry()
        if line_geom.isMultipart():
            lines = line_geom.asMultiPolyline()
            for i in range(len(lines)):
                lines[i][0] = new_point_n1
                lines[i][-1] = new_point_n2
            new_geom = QgsGeometry.fromMultiPolylineXY(lines)
        else:
            line = line_geom.asPolyline()
            line[0] = new_point_n1
            line[-1] = new_point_n2
            new_geom = QgsGeometry.fromPolylineXY(line)

        self.line_layer.changeGeometry(line_feat.id(), new_geom)

        # Calcular nueva longitud precisa
        distance_calculator = QgsDistanceArea()
        distance_calculator.setSourceCrs(self.line_layer.crs(), QgsProject.instance().transformContext())
        distance_calculator.setEllipsoid('WGS84')
        length_meters = distance_calculator.measureLength(new_geom)
        self.line_layer.changeAttributeValue(line_feat.id(), self.line_layer.fields().indexFromName("length"), str(round(length_meters, 2)))

    def show_edit_form_generator(self, feature):
        dialog = QDialog()
        dialog.setWindowTitle("Editar Generador")
        layout = QVBoxLayout()
        form_layout = QFormLayout()
        self.fields = {}

        # Obtener capa de loadshape
        loadshape_layer = QgsProject.instance().mapLayersByName("loadshape")[0] if QgsProject.instance().mapLayersByName("loadshape") else None

        for field_name in feature.fields().names():
            field_value = feature.attribute(field_name)
            if field_name == "daily":
                combo = QComboBox()
                combo.addItem("NULL")
                if loadshape_layer:
                    ids = [feat["id"] for feat in loadshape_layer.getFeatures()]
                    combo.addItems(ids)
                if field_value is None:
                    combo.setCurrentIndex(combo.findText("NULL"))
                elif str(field_value) in [combo.itemText(i) for i in range(combo.count())]:
                    combo.setCurrentIndex(combo.findText(str(field_value)))
                self.fields[field_name] = combo
                form_layout.addRow("daily", combo)
            else:
                line_edit = QLineEdit(str(field_value) if field_value is not None else "")
                self.fields[field_name] = line_edit
                form_layout.addRow(field_name, line_edit)

        layout.addLayout(form_layout)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(lambda: self.save_edits(feature, self.generator_layer, dialog))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        dialog.setLayout(layout)
        dialog.exec_()


    def show_edit_form_pv(self, element, layer):
        dialog = QDialog()
        dialog.setWindowTitle("Editar Sistema Fotovoltaico")
        layout = QVBoxLayout()
        form_layout = QFormLayout()
        self.fields = {}

        # Obtener capas necesarias
        loadshape_layer = QgsProject.instance().mapLayersByName("loadshape")[0] if QgsProject.instance().mapLayersByName("loadshape") else None
        xycurve_layer = QgsProject.instance().mapLayersByName("xycurve")[0] if QgsProject.instance().mapLayersByName("xycurve") else None
        tshape_layer = QgsProject.instance().mapLayersByName("tshape")[0] if QgsProject.instance().mapLayersByName("tshape") else None

        for field_name in element.fields().names():
            # (2025-08-18) Se elimina el atributo 'enabled' de líneas: no mostrar en formulario
            if field_name == "enabled":
                continue
            field_value = element.attribute(field_name)

            if field_name == "daily":
                combo = QComboBox()
                combo.addItem("NULL")
                if loadshape_layer:
                    ids = [feat["id"] for feat in loadshape_layer.getFeatures()]
                    combo.addItems(ids)
                if field_value is None:
                    combo.setCurrentIndex(combo.findText("NULL"))
                elif str(field_value) in [combo.itemText(i) for i in range(combo.count())]:
                    combo.setCurrentIndex(combo.findText(str(field_value)))
                self.fields[field_name] = combo
                form_layout.addRow("daily", combo)
            elif field_name == "EffCurve":
                combo = QComboBox()
                combo.addItem("NULL")
                if xycurve_layer:
                    ids = [feat["id"] for feat in xycurve_layer.getFeatures()]
                    combo.addItems(ids)
                if field_value is None:
                    combo.setCurrentIndex(combo.findText("NULL"))
                elif str(field_value) in [combo.itemText(i) for i in range(combo.count())]:
                    combo.setCurrentIndex(combo.findText(str(field_value)))
                self.fields[field_name] = combo
                form_layout.addRow("EffCurve", combo)
            elif field_name == "Tdaily":
                combo = QComboBox()
                combo.addItem("NULL")
                if tshape_layer:
                    ids = [feat["id"] for feat in tshape_layer.getFeatures()]
                    combo.addItems(ids)
                if field_value is None:
                    combo.setCurrentIndex(combo.findText("NULL"))
                elif str(field_value) in [combo.itemText(i) for i in range(combo.count())]:
                    combo.setCurrentIndex(combo.findText(str(field_value)))
                self.fields[field_name] = combo
                form_layout.addRow("Tdaily", combo)
            else:
                line_edit = QLineEdit(str(field_value) if field_value is not None else "")
                self.fields[field_name] = line_edit
                form_layout.addRow(field_name, line_edit)

        layout.addLayout(form_layout)

        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(lambda: self.save_edits(element, layer, dialog))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        dialog.setLayout(layout)
        dialog.exec_()


    def show_edit_form_capacitor(self, feature):
        dialog = QDialog()
        dialog.setWindowTitle("Editar Capacitor")
        layout = QVBoxLayout()
        form_layout = QFormLayout()
        self.fields = {}

        for field_name in feature.fields().names():
            field_value = feature.attribute(field_name)
            line_edit = QLineEdit(str(field_value) if field_value is not None else "")
            self.fields[field_name] = line_edit
            form_layout.addRow(field_name, line_edit)

        layout.addLayout(form_layout)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(lambda: self.save_edits(feature, self.capacitor_layer, dialog))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        dialog.setLayout(layout)
        dialog.exec_()


    def show_edit_form_transformador(self, feature):
        dialog = QDialog()
        dialog.setWindowTitle("Editar Transformador")
        layout = QVBoxLayout()
        form_layout = QFormLayout()
        self.fields = {}

        # Obtener capa de xfmrcode
        xfmrcode_layer = QgsProject.instance().mapLayersByName("xfmrcode")[0] if QgsProject.instance().mapLayersByName("xfmrcode") else None

        for field_name in feature.fields().names():
            field_value = feature.attribute(field_name)
            if field_name == "xfmrcode":
                combo = QComboBox()
                combo.addItem("NULL")
                if xfmrcode_layer:
                    ids = [feat["id"] for feat in xfmrcode_layer.getFeatures()]
                    combo.addItems(ids)
                if field_value is None or str(field_value) == "" or str(field_value).lower() == "null":
                    combo.setCurrentIndex(combo.findText("NULL"))
                elif str(field_value) in [combo.itemText(i) for i in range(combo.count())]:
                    combo.setCurrentIndex(combo.findText(str(field_value)))
                self.fields[field_name] = combo
                form_layout.addRow(field_name, combo)
            else:
                line_edit = QLineEdit(str(field_value) if field_value is not None else "")
                self.fields[field_name] = line_edit
                form_layout.addRow(field_name, line_edit)

        layout.addLayout(form_layout)

        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(lambda: self.save_edits(feature, self.transformer_layer, dialog))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        dialog.setLayout(layout)
        dialog.exec_()


    def show_edit_form_et(self, element, layer):
        dialog = QDialog()
        dialog.setWindowTitle("Editar Estación Transformadora")
        layout = QVBoxLayout()
        form_layout = QFormLayout()
        self.fields = {}

        for field_name in element.fields().names():
            field_value = element.attribute(field_name)
            line_edit = QLineEdit(str(field_value) if field_value is not None else "")
            self.fields[field_name] = line_edit
            form_layout.addRow(field_name, line_edit)

        layout.addLayout(form_layout)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(lambda: self.save_edits(element, layer, dialog))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        dialog.setLayout(layout)
        dialog.exec_()


    def show_edit_form_load(self, element, layer):
        dialog = QDialog()
        dialog.setWindowTitle("Editar Carga")
        layout = QVBoxLayout()
        form_layout = QFormLayout()
        self.fields = {}

        # Obtener capa de loadshape
        loadshape_layer = QgsProject.instance().mapLayersByName("loadshape")[0] if QgsProject.instance().mapLayersByName("loadshape") else None

        for field_name in element.fields().names():
            field_value = element.attribute(field_name)

            if field_name == "daily":
                combo = QComboBox()
                combo.addItem("NULL")
                if loadshape_layer:
                    ids = [feat["id"] for feat in loadshape_layer.getFeatures()]
                    combo.addItems(ids)
                if field_value is None:
                    combo.setCurrentIndex(combo.findText("NULL"))
                elif str(field_value) in [combo.itemText(i) for i in range(combo.count())]:
                    combo.setCurrentIndex(combo.findText(str(field_value)))
                self.fields[field_name] = combo
                form_layout.addRow("daily", combo)
            else:
                line_edit = QLineEdit(str(field_value) if field_value is not None else "")
                self.fields[field_name] = line_edit
                form_layout.addRow(field_name, line_edit)

        layout.addLayout(form_layout)
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(lambda: self.save_edits(element, layer, dialog))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        dialog.setLayout(layout)
        dialog.exec_()


    def show_edit_form_line(self, element, layer):
        dialog = QDialog()
        dialog.setWindowTitle("Editar línea")
        layout = QVBoxLayout()
        
        # GroupBox de atributos generales (siempre visibles, arriba)
        self.gb_general = QGroupBox("Atributos Generales")
        general_layout = QFormLayout(self.gb_general)
        
        # Crear campos para atributos generales
        self.id_edit = QLineEdit()
        self.start_node_edit = QLineEdit()
        self.start_ph_edit = QLineEdit()
        self.end_node_edit = QLineEdit()
        self.end_ph_edit = QLineEdit()
        self.length_edit = QLineEdit()
        self.units_edit = QLineEdit()
        self.phases_edit = QLineEdit()
        
        # Aplicar validadores de números decimales a campos numéricos
        length_validator = QDoubleValidator()
        self.length_edit.setValidator(length_validator)
        self.length_edit.setPlaceholderText("0.0")
        
        # Agregar campos al layout de atributos generales
        general_layout.addRow("id", self.id_edit)
        general_layout.addRow("start_node", self.start_node_edit)
        general_layout.addRow("start_ph", self.start_ph_edit)
        general_layout.addRow("end_node", self.end_node_edit)
        general_layout.addRow("end_ph", self.end_ph_edit)
        general_layout.addRow("length(m)", self.length_edit)
        general_layout.addRow("units", self.units_edit)
        general_layout.addRow("phases", self.phases_edit)
        
        # Radio buttons for mode selection
        radios_layout = QHBoxLayout()
        self.rb_params = QRadioButton("Impedancias")
        self.rb_linecode = QRadioButton("LineCode")
        self.rb_geometry = QRadioButton("Geometry")
        
        self.button_group = QButtonGroup(dialog)
        self.button_group.addButton(self.rb_params)
        self.button_group.addButton(self.rb_linecode)
        self.button_group.addButton(self.rb_geometry)
        self.button_group.setExclusive(True)
        
        radios_layout.addWidget(self.rb_params)
        radios_layout.addWidget(self.rb_linecode)
        radios_layout.addWidget(self.rb_geometry)
        
        # Cargar capas auxiliares
        linegeometry_layer = QgsProject.instance().mapLayersByName("linegeometry")[0] if QgsProject.instance().mapLayersByName("linegeometry") else None
        linecode_layer = QgsProject.instance().mapLayersByName("linecode")[0] if QgsProject.instance().mapLayersByName("linecode") else None
        
        # GroupBox de impedancias
        self.gb_params = QGroupBox("Impedancias")
        params_layout = QFormLayout(self.gb_params)
        
        # Crear campos de impedancias
        self.r1_edit = QLineEdit()
        self.r0_edit = QLineEdit()
        self.x1_edit = QLineEdit()
        self.x0_edit = QLineEdit()
        self.c1_edit = QLineEdit()
        self.c0_edit = QLineEdit()
        
        # Aplicar validadores de números decimales
        dbl_validator = QDoubleValidator()
        for widget in [self.r1_edit, self.r0_edit, self.x1_edit, self.x0_edit, self.c1_edit, self.c0_edit]:
            widget.setValidator(dbl_validator)
            widget.setPlaceholderText("0.0")
        
        # Agregar campos al layout de impedancias
        params_layout.addRow("r1(Ω/m)", self.r1_edit)
        params_layout.addRow("r0(Ω/m)", self.r0_edit)
        params_layout.addRow("x1(Ω/m)", self.x1_edit)
        params_layout.addRow("x0(Ω/m)", self.x0_edit)
        params_layout.addRow("c1(nF/m)", self.c1_edit)
        params_layout.addRow("c0(nF/m)", self.c0_edit)
        
        # GroupBox de LineCode
        self.gb_linecode = QGroupBox("LineCode")
        lc_layout = QHBoxLayout(self.gb_linecode)
        self.cb_linecode = QComboBox()
        self.cb_linecode.addItem("NULL")
        if linecode_layer:
            ids = [feat["id"] for feat in linecode_layer.getFeatures()]
            self.cb_linecode.addItems(ids)
        lc_layout.addWidget(self.cb_linecode)
        
        # GroupBox de Geometry
        self.gb_geometry = QGroupBox("Geometry")
        geo_layout = QHBoxLayout(self.gb_geometry)
        self.cb_geometry = QComboBox()
        self.cb_geometry.addItem("NULL")
        if linegeometry_layer:
            ids = [feat["id"] for feat in linegeometry_layer.getFeatures()]
            self.cb_geometry.addItems(ids)
        geo_layout.addWidget(self.cb_geometry)
        
        # Agregar groupboxes al layout principal (orden: generales arriba, opciones abajo)
        layout.addWidget(self.gb_general)
        layout.addLayout(radios_layout)
        layout.addWidget(self.gb_params)
        layout.addWidget(self.gb_linecode)
        layout.addWidget(self.gb_geometry)
        
        # Botones de acción
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(lambda: self.save_line_edits(element, layer, dialog))
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)
        
        dialog.setLayout(layout)
        
        # Cargar datos del feature
        self.load_line_from_feature(element)
        
        # Conectar señales
        self.rb_params.toggled.connect(self.update_line_mode)
        self.rb_linecode.toggled.connect(self.update_line_mode)
        self.rb_geometry.toggled.connect(self.update_line_mode)
        
        dialog.exec_()
    
    def update_line_mode(self):
        """Habilita/deshabilita grupos según el modo seleccionado"""
        use_params = self.rb_params.isChecked()
        use_linecode = self.rb_linecode.isChecked()
        use_geometry = self.rb_geometry.isChecked()
        
        # Habilitar/deshabilitar grupos
        self.gb_params.setEnabled(use_params)
        self.gb_linecode.setEnabled(use_linecode)
        self.gb_geometry.setEnabled(use_geometry)
        
        # Habilitar/deshabilitar widgets dentro de cada grupo
        for widget in [self.r1_edit, self.r0_edit, self.x1_edit, self.x0_edit, self.c1_edit, self.c0_edit]:
            widget.setEnabled(use_params)
        
        self.cb_linecode.setEnabled(use_linecode)
        self.cb_geometry.setEnabled(use_geometry)
    
    def load_line_from_feature(self, element):
        """Carga datos del feature en los widgets del formulario"""
        # Cargar parámetros eléctricos
        for field_name, widget in [("r1", self.r1_edit), ("r0", self.r0_edit),
                                 ("x1", self.x1_edit), ("x0", self.x0_edit),
                                 ("c1", self.c1_edit), ("c0", self.c0_edit)]:
            if field_name in element.fields().names():
                value = element.attribute(field_name)
                widget.setText(str(value) if value is not None else "")
        
        # Cargar linecode
        if "linecode" in element.fields().names():
            linecode_value = element.attribute("linecode")
            if linecode_value is not None:
                index = self.cb_linecode.findText(str(linecode_value))
                if index >= 0:
                    self.cb_linecode.setCurrentIndex(index)
                else:
                    self.cb_linecode.setEditText(str(linecode_value))
        
        # Cargar geometry
        if "geometry" in element.fields().names():
            geometry_value = element.attribute("geometry")
            if geometry_value is not None:
                index = self.cb_geometry.findText(str(geometry_value))
                if index >= 0:
                    self.cb_geometry.setCurrentIndex(index)
                else:
                    self.cb_geometry.setEditText(str(geometry_value))
        
        # Cargar atributos generales (siempre visibles)
        for field_name, widget in [("id", self.id_edit), ("start_node", self.start_node_edit),
                                 ("start_ph", self.start_ph_edit), ("end_node", self.end_node_edit),
                                 ("end_ph", self.end_ph_edit), ("length", self.length_edit),
                                 ("units", self.units_edit), ("phases", self.phases_edit)]:
            if field_name in element.fields().names():
                value = element.attribute(field_name)
                widget.setText(str(value) if value is not None else "")
        
        # Determinar modo inicial
        linecode = element.attribute("linecode") if "linecode" in element.fields().names() else None
        geometry = element.attribute("geometry") if "geometry" in element.fields().names() else None
        
        if geometry not in (None, "", "NULL"):
            self.rb_geometry.setChecked(True)
        elif linecode not in (None, "", "NULL"):
            self.rb_linecode.setChecked(True)
        else:
            self.rb_params.setChecked(True)
        
        # Aplicar modo inicial
        self.update_line_mode()
    
    def save_line_edits(self, element, layer, dialog):
        """Guarda los cambios del formulario de línea en el feature"""
        if self.rb_params.isChecked():
            # Guardar parámetros eléctricos
            for field_name, widget in [("r1", self.r1_edit), ("r0", self.r0_edit),
                                     ("x1", self.x1_edit), ("x0", self.x0_edit),
                                     ("c1", self.c1_edit), ("c0", self.c0_edit)]:
                if field_name in element.fields().names():
                    text = widget.text().strip()
                    try:
                        value = float(text) if text != "" else None
                        element.setAttribute(field_name, value)
                    except ValueError:
                        element.setAttribute(field_name, None)
            
            # Limpiar otros atributos
            for attr_name in ["linecode", "geometry"]:
                if attr_name in element.fields().names():
                    element.setAttribute(attr_name, None)
        
        elif self.rb_linecode.isChecked():
            # Guardar linecode
            linecode_value = self.cb_linecode.currentText().strip()
            if "linecode" in element.fields().names():
                element.setAttribute("linecode", None if linecode_value == "NULL" else linecode_value)
            
            # Limpiar parámetros eléctricos y geometry
            for attr_name in ["r1", "r0", "x1", "x0", "c1", "c0", "geometry"]:
                if attr_name in element.fields().names():
                    element.setAttribute(attr_name, None)
        
        elif self.rb_geometry.isChecked():
            # Guardar geometry
            geometry_value = self.cb_geometry.currentText().strip()
            if "geometry" in element.fields().names():
                element.setAttribute("geometry", None if geometry_value == "NULL" else geometry_value)
            
            # Limpiar parámetros eléctricos y linecode
            for attr_name in ["r1", "r0", "x1", "x0", "c1", "c0", "linecode"]:
                if attr_name in element.fields().names():
                    element.setAttribute(attr_name, None)
        
        # Guardar atributos generales (siempre se guardan)
        for field_name, widget in [("id", self.id_edit), ("start_node", self.start_node_edit),
                                 ("start_ph", self.start_ph_edit), ("end_node", self.end_node_edit),
                                 ("end_ph", self.end_ph_edit), ("length", self.length_edit),
                                 ("units", self.units_edit), ("phases", self.phases_edit)]:
            if field_name in element.fields().names():
                text = widget.text().strip()
                # Para campos numéricos, convertir a float si es posible
                if field_name == "length":
                    try:
                        value = float(text) if text != "" else None
                        element.setAttribute(field_name, value)
                    except ValueError:
                        element.setAttribute(field_name, None)
                else:
                    element.setAttribute(field_name, text if text != "" else None)
        
        # Guardar cambios en la capa
        layer.startEditing()
        layer.updateFeature(element)
        layer.commitChanges()
        layer.triggerRepaint()
        dialog.accept()

    def save_edits(self, element, layer, dialog):
        for field_name, widget in self.fields.items():
            if isinstance(widget, QComboBox):
                value = widget.currentText()
                element.setAttribute(field_name, None if value == "NULL" else value)
            elif isinstance(widget, QLineEdit):
                valor = widget.text()
                element.setAttribute(field_name, None if valor == "NULL" else valor)
                #element.setAttribute(field_name, widget.text())
        layer.startEditing()
        layer.updateFeature(element)
        layer.commitChanges()
        layer.triggerRepaint()
        dialog.accept()


    def show_context_menu(self, event, element_type):
        menu = QMenu()
        edit_action = QAction("Editar elemento", self.canvas)
        if element_type == "node":
            edit_action.triggered.connect(self.edit_node_element)
        elif element_type == "line":
            edit_action.triggered.connect(self.edit_line_element)
        menu.addAction(edit_action)
        menu.exec_(self.canvas.mapToGlobal(event.pos()))

    def edit_node_element(self):
        if self.selected_node:
            node_id = self.selected_node.attribute("id")
            print(f"Editar nodo con ID: {node_id}")
            self.show_edit_form(self.selected_node, self.node_layer)

    def edit_line_element(self):
        if self.selected_line:
            line_id = self.selected_line.attribute("id")
            print(f"Editar línea con ID: {line_id}")
            self.show_edit_form(self.selected_line, self.line_layer)


# **** Hasta aquí estoy dentro de la clase CustomMapTool ****
# **** Hasta aquí estoy dentro de la clase CustomMapTool ****

def find_nearest_switch_for_editing(switch_layer, target_point):
    """
    Devuelve el interruptor más cercano al punto indicado o None.
    """
    scale = iface.mapCanvas().scale()
    buffer_meters = scale / 100          # misma relación que con nodos
    buffer_deg    = buffer_meters / 111000.0
    tol           = buffer_deg

    rect = QgsRectangle(target_point.x() - tol, target_point.y() - tol,
                        target_point.x() + tol, target_point.y() + tol)

    switch_layer.selectByRect(rect)
    candidates = switch_layer.selectedFeatures()
    switch_layer.removeSelection()

    if not candidates:
        return None

    nearest = min(
        candidates,
        key=lambda f: f.geometry().distance(QgsGeometry.fromPointXY(target_point))
    )
    return nearest



def find_nearest_line_for_editing(line_layer, target_point):
    scale = iface.mapCanvas().scale()
    buffer_meters = scale / 500
    buffer_deg = buffer_meters / 111000.0
    buffer_distance = buffer_deg

    rect = QgsRectangle(target_point.x() - buffer_distance, target_point.y() - buffer_distance, target_point.x() + buffer_distance, target_point.y() + buffer_distance)
    line_layer.selectByRect(rect)
    selected_lines = [feature for feature in line_layer.selectedFeatures()]

    if selected_lines:
        nearest_line = min(selected_lines, key=lambda line: line.geometry().distance(QgsGeometry.fromPointXY(target_point)))
        return nearest_line

    return None


def updateLineGeometry(line_layer, line_feat, new_point, moving_node_id):
    line_layer.startEditing()
    line_geom = line_feat.geometry()
    if line_geom.isMultipart():
        lines = line_geom.asMultiPolyline()
        if line_feat['start_node'] == moving_node_id:
            for i in range(len(lines)):
                lines[i][0] = new_point
        if line_feat['end_node'] == moving_node_id:
            for i in range(len(lines)):
                lines[i][-1] = new_point
        new_geom = QgsGeometry.fromMultiPolylineXY(lines)
    else:
        line = line_geom.asPolyline()
        if line_feat['start_node'] == moving_node_id:
            line[0] = new_point
        if line_feat['end_node'] == moving_node_id:
            line[-1] = new_point
        new_geom = QgsGeometry.fromPolylineXY(line)
    line_layer.changeGeometry(line_feat.id(), new_geom)


def updateNodeGeometry(node_layer, node_feat, clicked_point):
    node_layer.startEditing()
    new_geom = QgsGeometry.fromPointXY(QgsPointXY(clicked_point))
    node_layer.changeGeometry(node_feat.id(), new_geom)


def find_nearest_switch_index(switch_layer, target_point):
    """
    Encuentra el interruptor más cercano a un punto dado.

    :param switch_layer: La capa de interruptores.
    :param target_point: El punto de referencia (QgsPointXY).
    :return: El interruptor más cercano (QgsFeature) o None si no se encuentra ninguno.
    """
    scale = iface.mapCanvas().scale()
    buffer_meters = scale / 100  # Ajustar según sea necesario
    buffer_deg = buffer_meters / 111000.0  # Aproximadamente 1 grado de latitud ~ 111,000 metros
    buffer_distance = buffer_deg

    rect = QgsRectangle(target_point.x() - buffer_distance, target_point.y() - buffer_distance,
                        target_point.x() + buffer_distance, target_point.y() + buffer_distance)
    switch_layer.selectByRect(rect)
    selected_switches = [feature for feature in switch_layer.selectedFeatures()]

    if selected_switches:
        nearest_switch = min(selected_switches, key=lambda switch: switch.geometry().distance(QgsGeometry.fromPointXY(target_point)))
        switch_layer.selectByIds([nearest_switch.id()])
        return nearest_switch

    return None


def find_nearest_objects_by_type(point, capas_dict):
    scale = iface.mapCanvas().scale()
    buffer_meters = scale / 100  # igual que en find_nearest_nodes_index
    buffer_deg = buffer_meters / 111000.0
    buffer_distance = buffer_deg

    search_rect = QgsRectangle(
        point.x() - buffer_distance,
        point.y() - buffer_distance,
        point.x() + buffer_distance,
        point.y() + buffer_distance
    )

    encontrados = {}

    # 1) Intentar identificar primero el nodo más cercano
    node_layer = capas_dict.get("Nodo") if isinstance(capas_dict, dict) else None
    nearest_node = None
    if node_layer:
        #nearest_node = find_nearest_node_index(node_layer, QgsPointXY(point))
        nearest_node = find_nearest_nodes_index(node_layer, QgsPointXY(point))

    if nearest_node:
        # Incluir el nodo
        encontrados["Nodo"] = [nearest_node]
        node_id = nearest_node["id"] if "id" in nearest_node.fields().names() else None

        # 2) Buscar asociados por atributos
        for tipo, capa in capas_dict.items():
            if not capa or tipo == "Nodo":
                continue

            asociados = []
            if tipo in ["Carga", "Generador", "FV", "Capacitor", "ET"] and node_id is not None:
                if "start_node" in [f.name() for f in capa.fields()]:
                    for feat in capa.getFeatures():
                        try:
                            if feat["start_node"] == node_id:
                                asociados.append(feat)
                        except Exception:
                            pass
            elif tipo == "Transformador" and node_id is not None:
                field_names = [f.name() for f in capa.fields()]
                has_wdg1 = "wdg1_node" in field_names
                has_wdg2 = "wdg2_node" in field_names
                if has_wdg1 or has_wdg2:
                    for feat in capa.getFeatures():
                        try:
                            if (has_wdg1 and feat["wdg1_node"] == node_id) or (has_wdg2 and feat["wdg2_node"] == node_id):
                                asociados.append(feat)
                        except Exception:
                            pass

            if asociados:
                encontrados[tipo] = asociados

        # Si se encontró el nodo, devolvemos solo asociados por atributo (más precisos)
        return encontrados

    # 3) Fallback: búsqueda espacial para todos los tipos si no se identificó nodo
    for tipo, capa in capas_dict.items():
        if not capa:
            continue
        capa.selectByRect(search_rect)
        features = capa.selectedFeatures()
        if features:
            encontrados.setdefault(tipo, []).extend(features)
        capa.removeSelection()

    return encontrados


def find_nearest_node_index(node_layer, target_point):
    scale = iface.mapCanvas().scale()
    #Ajusta max_distance_meters basado en la escala actual
    buffer_meters = scale / 100  # Ejemplo: 1 metro por cada 100 unidades en la escala
    # Convertir la distancia máxima de metros a grados utilizando una aproximación simple
    buffer_deg = buffer_meters / 111000.0  # Asumiendo que 1 grado de latitud ~ 111,000 metros
    #print(f"Buffer en deg: {buffer_deg}")
    buffer_distance = buffer_deg
    # Crear un área de selección alrededor del punto objetivo
    #buffer_distance = 0.0003  # Puedes ajustar este valor según tus necesidades
    rect = QgsRectangle(target_point.x() - buffer_distance, target_point.y() - buffer_distance, target_point.x() + buffer_distance, target_point.y() + buffer_distance)
    # Realizar una selección basada en la ubicación del punto objetivo
    node_layer.selectByRect(rect)
    # Obtener las características seleccionadas
    selected_nodes = [feature for feature in node_layer.selectedFeatures()]
    # Limpiar la selección
    #node_layer.removeSelection()
    if selected_nodes:
        # Devolver el índice del nodo más cercano entre los seleccionados
        nearest_node = min(selected_nodes, key=lambda node: node.geometry().distance(QgsGeometry.fromPointXY(target_point)))
        node_layer.selectByIds([nearest_node.id()])
        return nearest_node
    # Devolver None si no se encontraron nodos seleccionados
    return None


def find_nearest_nodes_index(node_layer, target_point):
    # La diferencia con find_nearest_node_index es que esta función abre un cuadro de selección 
    # en el caso de que haya mas de un nodo en la misma coordenada, para elegirlo
    scale = iface.mapCanvas().scale()
    buffer_meters = scale / 100  # Ajustar según sea necesario
    buffer_deg = buffer_meters / 111000.0  # Aproximadamente 1 grado de latitud ~ 111,000 metros
    buffer_distance = buffer_deg
    
    rect = QgsRectangle(target_point.x() - buffer_distance, target_point.y() - buffer_distance, target_point.x() + buffer_distance, target_point.y() + buffer_distance)
    node_layer.selectByRect(rect)
    selected_nodes = [feature for feature in node_layer.selectedFeatures()]

    if selected_nodes:
        nearest_node = min(selected_nodes, key=lambda node: node.geometry().distance(QgsGeometry.fromPointXY(target_point)))
        nearest_node_coords = nearest_node.geometry().asPoint()
        nodes_at_same_location = [node for node in selected_nodes if node.geometry().asPoint() == nearest_node_coords]
        # Una forma más correcta de detectar nodos de entrada y salida de transformadores sería,no usar la superposición
        # de coordenadas, sinó, buscar entre trafos, y sus pares de nodos e/s el nodo faltante
        if len(nodes_at_same_location) > 1:
            nearest_node = select_node_dialog(nodes_at_same_location)

        return nearest_node
    return None


def _selection_buffer_distance_deg():
    """Tolerancia de clic en grados (misma relación que find_nearest_node_index)."""
    scale = iface.mapCanvas().scale()
    return (scale / 100) / 111000.0


def _dedupe_features_by_id(features):
    """Evita duplicar el mismo elemento al reunir varios nodos cercanos."""
    seen = set()
    unique = []
    for feat in features:
        elem_id = feat["id"] if "id" in feat.fields().names() else feat.id()
        key = (feat.id(), elem_id)
        if key in seen:
            continue
        seen.add(key)
        unique.append(feat)
    return unique


def find_nodes_near_point(node_layer, target_point):
    """Todos los nodos dentro de la tolerancia del clic, sin diálogo de elección."""
    buffer_distance = _selection_buffer_distance_deg()
    rect = QgsRectangle(
        target_point.x() - buffer_distance,
        target_point.y() - buffer_distance,
        target_point.x() + buffer_distance,
        target_point.y() + buffer_distance,
    )
    node_layer.selectByRect(rect)
    selected_nodes = list(node_layer.selectedFeatures())
    node_layer.removeSelection()
    if not selected_nodes:
        return []
    selected_nodes.sort(
        key=lambda node: node.geometry().distance(QgsGeometry.fromPointXY(target_point))
    )
    return selected_nodes


def collect_elements_associated_to_nodes(node_features, capas_dict):
    """
    Reúne elementos eléctricos asociados por atributos a los nodos dados.
    No incluye líneas ni interruptores (estos se seleccionan por flujo aparte).
    """
    node_ids = set()
    for node in node_features:
        if "id" in node.fields().names():
            try:
                node_ids.add(node["id"])
            except Exception:
                pass

    grouped = {}
    if node_features:
        grouped["Nodo"] = _dedupe_features_by_id(node_features)

    for tipo, capa in capas_dict.items():
        if not capa or tipo == "Nodo":
            continue
        asociados = []
        field_names = [f.name() for f in capa.fields()]

        if tipo in ("Carga", "Generador", "FV", "Capacitor", "ET") and node_ids and "start_node" in field_names:
            for feat in capa.getFeatures():
                try:
                    if feat["start_node"] in node_ids:
                        asociados.append(feat)
                except Exception:
                    pass
        elif tipo == "Transformador" and node_ids:
            has_wdg1 = "wdg1_node" in field_names
            has_wdg2 = "wdg2_node" in field_names
            if has_wdg1 or has_wdg2:
                for feat in capa.getFeatures():
                    try:
                        if (has_wdg1 and feat["wdg1_node"] in node_ids) or (has_wdg2 and feat["wdg2_node"] in node_ids):
                            asociados.append(feat)
                    except Exception:
                        pass

        if asociados:
            grouped[tipo] = _dedupe_features_by_id(asociados)

    return grouped


def select_node_dialog(nodes):
    """Lista de nodos superpuestos: un clic elige el nodo y cierra (sin botón Aceptar)."""
    dialog = QDialog()
    dialog.setWindowTitle("Seleccionar nodo")
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel("Elija el nodo:"))

    list_widget = QListWidget(dialog)
    for node in sorted(nodes, key=lambda n: str(n.attribute("id") if "id" in n.fields().names() else n.id())):
        node_id = node.attribute("id") if "id" in node.fields().names() else node.id()
        item = QListWidgetItem(str(node_id))
        item.setData(Qt.UserRole, node)
        list_widget.addItem(item)

    chosen = [None]

    def pick_node(item):
        chosen[0] = item.data(Qt.UserRole)
        dialog.accept()

    list_widget.itemClicked.connect(pick_node)
    list_widget.itemActivated.connect(pick_node)

    layout.addWidget(list_widget)

    btn_cancel = QPushButton("Cancelar")
    btn_cancel.clicked.connect(dialog.reject)
    layout.addWidget(btn_cancel)

    dialog.setLayout(layout)
    dialog.resize(260, min(140, 80 + len(nodes) * 28))

    if dialog.exec_() == QDialog.Accepted:
        return chosen[0]
    return None


def find_nearest_line_index(line_layer, node_layer, target_point):    
    scale = iface.mapCanvas().scale()
    buffer_meters = scale / 500
    buffer_deg = buffer_meters / 111000.0
    buffer_distance = buffer_deg

    rect = QgsRectangle(target_point.x() - buffer_distance, target_point.y() - buffer_distance, target_point.x() + buffer_distance, target_point.y() + buffer_distance)
    line_layer.selectByRect(rect)
    selected_lines = [feature for feature in line_layer.selectedFeatures()]

    if selected_lines:
        nearest_line = min(selected_lines, key=lambda line: line.geometry().distance(QgsGeometry.fromPointXY(target_point)))
        
        start_node_id = nearest_line['start_node']
        end_node_id = nearest_line['end_node']
        start_node = find_node_by_uuid(node_layer, start_node_id)
        end_node = find_node_by_uuid(node_layer, end_node_id)

        start_node_distance = start_node.geometry().distance(QgsGeometry.fromPointXY(target_point))
        end_node_distance = end_node.geometry().distance(QgsGeometry.fromPointXY(target_point))

        # Calcular el punto a una distancia del 20% del closest_node en la línea
        line_length = nearest_line.geometry().length()

        if start_node_distance < end_node_distance:
            closest_node = start_node
            terminal = "1"
            distance_along_line = line_length * (1-ubicacion_switch)

        else:
            closest_node = end_node
            terminal = "2"
            distance_along_line = line_length * ubicacion_switch
   
        point_on_line = nearest_line.geometry().interpolate(distance_along_line)

        return nearest_line, terminal, point_on_line

    return None, None, None


def find_point_on_line(line_feature, terminal):

    if line_feature:
        line_length = line_feature.geometry().length()

        if terminal == "1":
            distance_along_line = line_length * (1-ubicacion_switch)
        elif terminal == "2":
            distance_along_line = line_length * ubicacion_switch
        else:
            print(f"Terminal erroneo: {terminal}")
            distance_along_line = line_length * ubicacion_switch

        point_on_line = line_feature.geometry().interpolate(distance_along_line)
        return point_on_line
    
    return None


def find_node_by_uuid(node_layer, uuid_str):
    for feature in node_layer.getFeatures():
        if feature['id'] == uuid_str:
            return feature
    return None


def find_line_by_uuid(line_layer, uuid_str):
    for feature in line_layer.getFeatures():
        if feature['id'] == uuid_str:
            return feature
    return None


def import_dss(node_layer, line_layer, transformer_layer, generator_layer, pv_system_layer, et_layer, load_layer, switch_layer, capacitor_layer, fuse_layer=None, recloser_layer=None, relay_layer=None):
    options = QFileDialog.Options()
    options |= QFileDialog.ReadOnly
    dss_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo DSS", "", "Archivos DSS (*.dss);;Todos los archivos (*)", options=options)

    if not dss_path:
        print("No se seleccionó ningún archivo DSS.")
        return

    dss_instance = DSS(dss_path)
    progressMessageBar = iface.messageBar().createMessage("Importando elementos DSS...")
    progress = QProgressBar()
    progress.setMaximum(100)
    progress.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    messageLabel = QLabel("Iniciando importación...")
    progressMessageBar.layout().addWidget(messageLabel)
    progressMessageBar.layout().addWidget(progress)
    progress_handle = iface.messageBar().pushWidget(progressMessageBar, Qgis.Info)
    progress_level = 0
    progress_closed = False

    def set_attr(feature, field_name, value):
        if field_name in feature.fields().names():
            feature.setAttribute(field_name, None if value in ("NULL", "null") else value)

    def set_attrs(feature, mapping):
        for field_name, value in mapping.items():
            set_attr(feature, field_name, value)

    def normalize_state(value, default="closed"):
        return _normalize_control_state_value(value, default)

    def update_progress():
        nonlocal progress_level
        progress_level += increment_per_element
        progress.setValue(min(100, int(progress_level)))
        QApplication.processEvents()

    def close_import_progress():
        nonlocal progress_closed
        if progress_closed:
            return
        progress_closed = True
        try:
            iface.messageBar().popWidget(progress_handle)
        except Exception:
            try:
                iface.messageBar().popWidget(progressMessageBar)
            except Exception:
                pass

    def layer_point_from_bus(bus_name):
        bus_base, phases = split_bus(bus_name)
        bus_feature = find_node_by_uuid(node_layer, bus_base)
        if not bus_feature:
            return None, bus_base, phases
        return QgsPointXY(bus_feature.geometry().asPoint()), bus_base, phases

    def apparatus_point(mon_obj, sw_obj, mon_term, sw_term):
        obj_ref = sw_obj or mon_obj
        term = str(sw_term or mon_term or "1")
        line_id = _strip_line_prefix(obj_ref)
        line_feat = find_line_by_uuid(line_layer, line_id)
        return find_point_on_line(line_feat, term) if line_feat else None

    _convert_dss_points_to_xyarrays(os.path.dirname(dss_path))
    dss_instance.compilar_DSS()
    dss_instance.resolver_DSS_snapshot(1.0)

    buses = _iter_buses(dss_instance)
    lines = _dss_items(dss_instance.dssLines)
    transformers = _dss_items(dss_instance.dssTransformers)
    loads = _dss_items(dss_instance.dssLoads)
    swtcontrols = _dss_items(dss_instance.dssSwtControls)
    fuses = _dss_items(dss_instance.dssFuses)
    reclosers = _dss_items(dss_instance.dssReclosers)
    relays = _dss_items(dss_instance.dssRelays)
    vsources = _dss_items(dss_instance.dssVsources)
    capacitors = _dss_items(dss_instance.dssCapacitors)
    generators = _dss_items(dss_instance.dssGenerators)
    pvsystems = _dss_items(dss_instance.dssPVSystems)
    loadshapes = _dss_items(dss_instance.dssLoadShapes)
    linecodes = _dss_items(dss_instance.dssLineCodes)
    settings = dss_instance.dssSettings
    solution = dss_instance.dssSolution

    counts = {
        "nodos": len(buses),
        "líneas": len(lines),
        "transformadores": len(transformers),
        "cargas": len(loads),
        "relays": len(relays),
        "swtcontrols": len(swtcontrols),
        "fuses": len(fuses),
        "reclosers": len(reclosers),
        "Vsource": len(vsources),
        "Capacitores": len(capacitors),
        "Generadores": len(generators),
        "PVSystems": len(pvsystems),
        "LoadShapes": len(loadshapes),
        "LineCodes": len(linecodes),
    }
    for label, count in counts.items():
        print(f"Cantidad de {label} en la red: {count}")
    print(f"Los Voltaje Base son: {_safe_attr(settings, 'VoltageBases', '')}")

    total_elements = sum(counts.values()) or 1
    increment_per_element = 100 / total_elements

    messageLabel.setText("Importando nodos...")
    node_layer.startEditing()
    for bus in buses:
        node = _safe_str_attr(bus, "Name")
        x = _safe_any_attr(bus, ("X", "x"), 0)
        y = _safe_any_attr(bus, ("Y", "y"), 0)
        x = _safe_float(x)
        y = _safe_float(y)
        if node and x != 0 and y != 0:
            node_feature = QgsFeature(node_layer.fields())
            node_feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, y)))
            set_attr(node_feature, "id", node)
            node_layer.addFeature(node_feature)
        update_progress()
    node_layer.commitChanges()
    print(f"Cantidad de nodos importados: {len(node_layer)}")

    messageLabel.setText("Importando lineas...")
    line_layer.startEditing()
    for line in lines:
        line_name = _safe_str_attr(line, "Name")
        bus1_base, bus1_phases = split_bus(_safe_str_attr(line, "Bus1"))
        bus2_base, bus2_phases = split_bus(_safe_str_attr(line, "Bus2"))
        bus1_feature = find_node_by_uuid(node_layer, bus1_base)
        bus2_feature = find_node_by_uuid(node_layer, bus2_base)
        if bus1_feature and bus2_feature:
            bus1_geom = bus1_feature.geometry().asPoint()
            bus2_geom = bus2_feature.geometry().asPoint()
            line_feature = QgsFeature(line_layer.fields())
            line_feature.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(bus1_geom), QgsPointXY(bus2_geom)]))
            set_attrs(line_feature, {
                "id": line_name,
                "start_node": bus1_base,
                "start_ph": bus1_phases,
                "end_node": bus2_base,
                "end_ph": bus2_phases,
                "r1": str(_safe_attr(line, "R1")),
                "r0": str(_safe_attr(line, "R0")),
                "x1": str(_safe_attr(line, "X1")),
                "x0": str(_safe_attr(line, "X0")),
                "c1": str(_safe_attr(line, "C1")),
                "c0": str(_safe_attr(line, "C0")),
                "phases": str(_safe_attr(line, "Phases")),
                "linecode": _safe_str_attr(line, "LineCode"),
                "geometry": _safe_str_attr(line, "Geometry"),
                "units": "m",
            })
            distance_calculator = QgsDistanceArea()
            distance_calculator.setSourceCrs(line_layer.crs(), QgsProject.instance().transformContext())
            distance_calculator.setEllipsoid('WGS84')
            set_attr(line_feature, "length", str(round(distance_calculator.measureLength(line_feature.geometry()), 2)))
            line_layer.addFeature(line_feature)
        update_progress()
    line_layer.commitChanges()
    print(f"Cantidad de líneas importadas: {len(line_layer)}")

    messageLabel.setText("Importando Transformadores...")
    transformer_layer.startEditing()
    for transformer in transformers:
        transformer_name = _safe_str_attr(transformer, "Name")
        barra1, barra2 = _two_bus_names(transformer)
        bus1, w1_ph = split_bus(barra1)
        bus2, w2_ph = split_bus(barra2)
        bus1_feature = find_node_by_uuid(node_layer, bus1)
        if bus1_feature:
            kvs = _safe_any_attr(transformer, ("kVs", "KVs"), [])
            kvas = _safe_any_attr(transformer, ("kVAs", "KVAs", "kvas"), [])
            transformer_feature = QgsFeature(transformer_layer.fields())
            transformer_feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(bus1_feature.geometry().asPoint())))
            set_attrs(transformer_feature, {
                "id": transformer_name,
                "wdg1_node": bus1,
                "wdg1_ph": w1_ph,
                "wdg2_node": bus2,
                "wdg2_ph": w2_ph,
                "kv1": str(_safe_index(kvs, 0, "")),
                "kva1": str(_safe_index(kvas, 0, "")),
                "kv2": str(_safe_index(kvs, 1, "")),
                "kva2": str(_safe_index(kvas, 1, "")),
                "xhl": str(_safe_any_attr(transformer, ("XHL", "Xhl", "xhl"), "")),
                "phases": str(_safe_attr(transformer, "Phases")),
                "%imag": str(_safe_any_attr(transformer, ("pctIMag", "pctImag", "PctIMag", "PctImag"), "")),
                "%loadloss": str(_safe_any_attr(transformer, ("pctLoadLoss", "PctLoadLoss"), "")),
                "%nloadloss": str(_safe_any_attr(transformer, ("pctNoLoadLoss", "PctNoLoadLoss"), "")),
                "conns": _dss_list_text(_safe_list_attr(transformer, ("Conns_str", "Conns"), [])),
                "ppm_afloat": str(_safe_any_attr(transformer, ("ppm_Antifloat", "ppm_antifloat"), "")),
                "nwindings": str(_safe_any_attr(transformer, ("Windings", "NumWindings"), "")),
                "xfmrcode": _safe_str_attr(transformer, "XfmrCode"),
                "tap": _transformer_tap(transformer),
            })
            transformer_layer.addFeature(transformer_feature)
        update_progress()
    transformer_layer.commitChanges()
    print(f"Cantidad de transformadores importados: {len(transformer_layer)}")

    def import_bus_elements(layer, collection, label, field_builder):
        messageLabel.setText(f"Importando {label}...")
        layer.startEditing()
        for obj in collection:
            point, bus1, phases = layer_point_from_bus(_first_bus_name(obj))
            if point:
                feature = QgsFeature(layer.fields())
                feature.setGeometry(QgsGeometry.fromPointXY(point))
                set_attrs(feature, field_builder(obj, bus1, phases))
                layer.addFeature(feature)
            update_progress()
        layer.commitChanges()
        print(f"Cantidad de {label} importados: {len(layer)}")

    import_bus_elements(load_layer, loads, "Cargas", lambda load, bus1, phases: {
        "id": _safe_str_attr(load, "Name"), "start_node": bus1, "start_ph": phases,
        "kv": str(_safe_attr(load, "kV")), "kw": str(_safe_attr(load, "kW")), "pf": str(_safe_attr(load, "PF")),
        "NumCust": str(_safe_attr(load, "NumCust", "")), "status": _safe_attr(load, "Status_str", ""),
        "model": str(_safe_attr(load, "Model")), "cvrwatts": str(_safe_attr(load, "CVRWatts", "")),
        "cvrvars": str(_safe_attr(load, "CVRVars", "")), "class": str(_safe_attr(load, "Class")),
        "daily": _safe_attr(load, "Daily_str", "").lower(), "phases": str(_safe_attr(load, "Phases")),
        "conn": _safe_attr(load, "Conn_str", ""),
    })
    import_bus_elements(capacitor_layer, capacitors, "Capacitores", lambda cap, bus1, phases: {
        "id": _safe_str_attr(cap, "Name"), "start_node": bus1, "start_ph": phases,
        "kv": str(_safe_attr(cap, "kV")), "kvar": str(_safe_any_attr(cap, ("kvar", "Kvar"), "")),
        "phases": str(_safe_attr(cap, "Phases")),
    })
    import_bus_elements(generator_layer, generators, "Generadores", lambda gen, bus1, phases: {
        "id": _safe_str_attr(gen, "Name"), "start_node": bus1, "start_ph": phases,
        "Phases": str(_safe_attr(gen, "Phases")), "kV": str(_safe_attr(gen, "kV")),
        "kW": str(_safe_attr(gen, "kW")), "PF": str(_safe_attr(gen, "PF")),
        "daily": _safe_str_attr(gen, "Daily").lower(),
    })
    import_bus_elements(pv_system_layer, pvsystems, "Sistemas fotovoltaicos", lambda pv, bus1, phases: {
        "id": _safe_str_attr(pv, "Name"), "start_node": bus1, "start_ph": phases,
        "Irradiance": str(_safe_attr(pv, "Irradiance")), "Pmpp": str(_safe_attr(pv, "Pmpp")),
        "phases": str(_safe_attr(pv, "Phases")), "kv": str(_safe_attr(pv, "kV")),
        "Temperatur": str(_safe_attr(pv, "Temperature")), "kVA": str(_safe_attr(pv, "kVA")),
        "EffCurve": _safe_str_attr(pv, "EffCurve").lower(), "daily": _safe_str_attr(pv, "Daily").lower(),
        "Tdaily": _safe_str_attr(pv, "TDaily").lower(),
    })
    import_bus_elements(et_layer, vsources, "Vsources", lambda vs, bus1, phases: {
        "id": _safe_str_attr(vs, "Name"), "start_node": bus1, "start_ph": phases,
        "pu": str(_safe_attr(vs, "pu")), "basekv": str(_safe_attr(vs, "BasekV")),
        "r1": str(_safe_attr(vs, "R1")), "r0": str(_safe_attr(vs, "R0")),
        "x1": str(_safe_attr(vs, "X1")), "x0": str(_safe_attr(vs, "X0")),
        "phases": str(_safe_attr(vs, "Phases")),
    })

    def import_apparatus(layer, collection, label, field_map, include_monitored=True):
        if not layer:
            return
        messageLabel.setText(f"Importando {label}...")
        layer.startEditing()
        for obj in collection:
            mon_obj = _control_obj_text(_safe_attr(obj, "MonitoredObj", ""))
            mon_term = str(_safe_attr(obj, "MonitoredTerm", ""))
            sw_obj = _control_obj_text(_safe_attr(obj, "SwitchedObj", ""))
            sw_term = str(_safe_attr(obj, "SwitchedTerm", ""))
            control_obj = sw_obj or mon_obj
            control_term = sw_term or mon_term
            point = apparatus_point(mon_obj, sw_obj, mon_term, sw_term)
            if point:
                feat = QgsFeature(layer.fields())
                feat.setGeometry(point)
                base_attrs = {
                    "id": _safe_str_attr(obj, "Name"),
                    "SwObj": control_obj,
                    "SwTerm": control_term,
                }
                if include_monitored:
                    base_attrs.update({"MonObj": control_obj, "MonTerm": control_term})
                set_attrs(feat, base_attrs)
                for field_name, attr in field_map.items():
                    if field_name in ("State", "Normal"):
                        value = normalize_state(_safe_str_attr(obj, attr))
                    elif "Curve" in field_name or field_name in ("PhFast", "PhDelay", "GrFast", "GrDelay", "type"):
                        value = _safe_str_attr(obj, attr)
                    else:
                        value = _safe_attr(obj, attr, "")
                    set_attr(feat, field_name, str(value) if value is not None else "")
                layer.addFeature(feat)
            update_progress()
        layer.commitChanges()
        print(f"Cantidad de {label} importados: {len(layer)}")

    import_apparatus(switch_layer, swtcontrols, "Swtcontrols", {"Normal": "Normal", "State": "State"}, include_monitored=False)
    import_apparatus(fuse_layer, fuses, "Fuses", {"FuseCurve": "FuseCurve", "RatedCurr": "RatedCurrent", "Delay": "Delay", "Normal": "Normal", "State": "State"})
    import_apparatus(recloser_layer, reclosers, "Reclosers", {"PhFast": "PhaseFast", "PhDelay": "PhaseDelayed", "PhTrip": "PhaseTrip", "PhInst": "PhaseInst", "TDPhFast": "TDPhFast", "TDPhDel": "TDPhDelayed", "GrFast": "GroundFast", "GrDelay": "GroundDelayed", "GrTrip": "GroundTrip", "GrInst": "GroundInst", "TDGrFast": "TDGrFast", "TDGrDel": "TDGrDelayed", "NumFast": "NumFast", "Shots": "Shots", "ReclInt": "RecloseIntervals", "Delay": "Delay", "Reset": "Reset", "State": "State"})
    import_apparatus(relay_layer, relays, "Relays", {"type": "Type", "PhCurve": "PhaseCurve", "GrCurve": "GroundCurve", "PhTrip": "PhaseTrip", "GrTrip": "GroundTrip", "TDPhase": "TDPhase", "TDGround": "TDGround", "PhInst": "PhaseInst", "GrInst": "GroundInst", "OVCurve": "OVCurve", "UVCurve": "UVCurve", "kvbase": "kvbase", "Reset": "Reset", "Shots": "Shots", "ReclInt": "RecloseIntervals", "Delay": "Delay", "BrkTime": "BreakerTime", "State": "State"})

    def import_loadshapes_from_altdss_fallback(loadshape_layer):
        """Fallback cuando no existe LoadShape.dss; no reemplaza al parser DSS con incrustado CSV."""
        messageLabel.setText("Importando LoadShapes...")
        QApplication.processEvents()
        loadshape_layer.startEditing()
        for loadshape in loadshapes:
            loadshape_feature = QgsFeature(loadshape_layer.fields())
            set_attrs(loadshape_feature, {
                "id": _safe_str_attr(loadshape, "Name"),
                "npts": str(_safe_any_attr(loadshape, ("Npts", "Npts"), "")),
                "interval": str(_safe_any_attr(loadshape, ("HrInterval", "Interval"), "")),
                "mult": str(_safe_attr(loadshape, "Mult", "")),
                "csvfile": _safe_str_attr(loadshape, "CSVFile"),
            })
            loadshape_layer.addFeature(loadshape_feature)
        loadshape_layer.commitChanges()
        warn_imported_loadshapes_24h(loadshape_layer)
        print(f"Cantidad de LoadShapes importadas: {len(loadshape_layer)}")

    messageLabel.setText("Importando settings...")
    QApplication.processEvents()
    settings_layers = QgsProject.instance().mapLayersByName("settings")
    if not settings_layers:
        raise Exception("No se encontró la capa 'settings'")
    settings_layer = settings_layers[0]
    settings_layer.startEditing()
    settings_feature = QgsFeature(settings_layer.fields())
    set_attrs(settings_feature, {"id": "caso_base", "frequency": str(_safe_attr(solution, "Frequency", "")), "voltbases": str(_safe_attr(settings, "VoltageBases", "")), "control_mo": "AUTO"})
    settings_layer.addFeature(settings_feature)
    settings_layer.commitChanges()

    messageLabel.setText("Importando librerías DSS...")
    QApplication.processEvents()
    dss_dir = os.path.dirname(dss_path)
    for fname, layer_name, importer in [("LineCode.dss", "linecode", importar_linecode), ("LineGeometry.dss", "linegeometry", importar_linegeometry), ("LineSpacing.dss", "linespacing", importar_linespacing), ("WireData.dss", "wiredata", importar_wiredata), ("CNData.dss", "cndata", importar_cndata), ("TSData.dss", "tsdata", importar_tsdata), ("LoadShape.dss", "loadshape", importar_loadshape), ("TShape.dss", "tshape", importar_tshape), ("XYcurve.dss", "xycurve", importar_xycurve), ("TCC_Curve.dss", "tcccurve", importar_tcccurve), ("XfmrCode.dss", "xfmrcode", importar_xfmrcode)]:
        layers = QgsProject.instance().mapLayersByName(layer_name)
        if layers:
            library_path = os.path.join(dss_dir, fname)
            if layer_name == "loadshape" and not os.path.exists(library_path):
                import_loadshapes_from_altdss_fallback(layers[0])
            else:
                importer(library_path, layers[0])
        else:
            print(f"No se encontró la capa '{layer_name}'")

    messageLabel.setText("Importación completada.")
    progress.setValue(100)
    QApplication.processEvents()
    close_import_progress()
    print("Importación completada.")


def import_dss_legacy(node_layer, line_layer, transformer_layer, generator_layer, pv_system_layer, et_layer, load_layer, switch_layer, capacitor_layer):
    # Abrir un cuadro de diálogo para seleccionar el archivo DSS
    options = QFileDialog.Options()
    options |= QFileDialog.ReadOnly
    dss_path, _ = QFileDialog.getOpenFileName(None, "Seleccionar archivo DSS", "", "Archivos DSS (*.dss);;Todos los archivos (*)", options=options)

    if not dss_path:
        print("No se seleccionó ningún archivo DSS.")
        return
    dss_instance = DSS(dss_path)

    # Inicializar la barra de progreso
    progressMessageBar = iface.messageBar().createMessage("Importando elementos DSS...")
    progress = QProgressBar()
    progress.setMaximum(100)  # Establecer el valor máximo según las etapas esperadas
    progress.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    messageLabel = QLabel("Iniciando importación...")  # Inicializar con un mensaje
    progressMessageBar.layout().addWidget(messageLabel)
    progressMessageBar.layout().addWidget(progress)
    iface.messageBar().pushWidget(progressMessageBar, Qgis.Info)
    progress_level = 0

    _convert_dss_points_to_xyarrays(os.path.dirname(dss_path))

    dss_instance.compilar_DSS()
    dss_instance.resolver_DSS_snapshot(1.0)

    dssCktElement =  dss_instance.dssCktElement
    nodes = dss_instance.dssCircuit.AllBusNames
    lines = dss_instance.dssLines
    transformers = dss_instance.dssTransformers
    loads = dss_instance.dssLoads
    relays = dss_instance.dssRelays
    swtcontrols = dss_instance.dssSwtControls
    vsources = dss_instance.dssVsources
    Capacitors = dss_instance.dssCapacitors
    Generators = dss_instance.dssGenerators
    PVSystems = dss_instance.dssPVSystems
    LoadShapes = dss_instance.dssLoadShapes
    LineCodes = dss_instance.dssLineCodes
    Settings = dss_instance.dssSettings
    dssSolution = dss_instance.dssSolution

    node_count = len(nodes)
    line_count = len(lines)
    transformer_count = len(transformers)
    load_count = loads.Count
    relay_count = relays.Count
    swtcontrols_count = swtcontrols.Count
    vsource_count = vsources.Count
    capacitor_count = Capacitors.Count
    generator_count = Generators.Count
    pvsystem_count = PVSystems.Count
    loadshape_count = LoadShapes.Count
    linecodes_count = LineCodes.Count
    myVBases = Settings.VoltageBases

    print(f"Cantidad de nodos en la red: {node_count}")
    print(f"Cantidad de líneas en la red: {line_count}")
    print(f"Cantidad de transformadores en la red: {transformer_count}")
    print(f"Cantidad de cargas en la red: {load_count}")
    print(f"Cantidad de relays en la red: {relay_count}")
    print(f"Cantidad de swtcontrols en la red: {swtcontrols_count}")
    print(f"Cantidad de Vsource en la red: {vsource_count}")
    print(f"Cantidad de Capacitores en la red: {capacitor_count}")
    print(f"Cantidad de Generadores en la red: {generator_count}")
    print(f"Cantidad de PVSystems en la red: {pvsystem_count}")
    print(f"Cantidad de LoadShapes en la red: {loadshape_count}")
    print(f"Cantidad de LineCodes en la red: {linecodes_count}")
    print(f"Los Voltaje Base son: {myVBases}")

    total_elements = node_count + line_count + transformer_count + load_count + swtcontrols_count + vsource_count + capacitor_count + generator_count + pvsystem_count
    increment_per_element = 100 / total_elements
    messageLabel.setText("Importando nodos...")
    progress.setValue(int(progress_level))
    QApplication.processEvents()


    # Importar nodos
    node_layer.startEditing()
    for node in nodes:
        dss_instance.activar_barra(node)
        x, y = dss_instance.dssBus.x, dss_instance.dssBus.y
        if x != 0 and y != 0:
            node_feature = QgsFeature(node_layer.fields())
            node_feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, y)))
            node_feature.setAttribute("id", node)
            #node_feature.setAttribute("pu1", 0)
            node_layer.addFeature(node_feature)

        progress_level += increment_per_element
        progress.setValue(int(progress_level))
        QApplication.processEvents()

    node_layer.commitChanges()
    print(f"Cantidad de nodos importados: {len(node_layer)}")

    # Importar líneas
    messageLabel.setText("Importando lineas...")
    line_layer.startEditing()
    # Nota: los parámetros, a pesar de estar definidos con algunos caracteres en mayúsculas, la interfaz los expone todo convertido a minúsculas
    # Nota1: los parámetros no expuestos directamente, que deben ser accesados a través de la activación del elemento, sí pueden venir con mayúsculas

    if lines.First != 0:
        while True:
            line_name = lines.Name
            # bus1 = lines.Bus1.split('.')[0]
            # bus2 = lines.Bus2.split('.')[0]
            bus1_base, bus1_phases = split_bus(lines.Bus1)
            bus2_base, bus2_phases = split_bus(lines.Bus2)
            bus1_feature = find_node_by_uuid(node_layer, bus1_base)
            bus2_feature = find_node_by_uuid(node_layer, bus2_base)
            if bus1_feature and bus2_feature:
                bus1_geom = bus1_feature.geometry().asPoint()
                bus2_geom = bus2_feature.geometry().asPoint()
                line_feature = QgsFeature(line_layer.fields())
                line_feature.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(bus1_geom), QgsPointXY(bus2_geom)]))
                line_feature.setAttribute("id", line_name)
                line_feature.setAttribute("start_node", bus1_base)
                line_feature.setAttribute("start_ph", bus1_phases)  # ← fases (antes: start_phases)
                line_feature.setAttribute("end_node", bus2_base)
                line_feature.setAttribute("end_ph", bus2_phases)    # ← fases (antes: end_phases)
                #******<Parametros esenciales***************
                #line_feature.setAttribute("length", str(lines.Length))
                #line_feature.setAttribute("units", str(lines.Units)) # Ocurre que viene en none porque no toma el atributo units=m en el .dss
                line_feature.setAttribute("r1", str(lines.R1))
                line_feature.setAttribute("r0", str(lines.R0))
                line_feature.setAttribute("x1", str(lines.X1))
                line_feature.setAttribute("x0", str(lines.X0))
                line_feature.setAttribute("c1", str(lines.C1))
                line_feature.setAttribute("c0", str(lines.C0))                
                line_feature.setAttribute("phases", str(lines.Phases))
                # (2025-08-18) Se elimina el atributo 'enabled' de líneas: ignorar propiedad DSS
                # dss_instance.activar_elemento(f"Line.{line_name}")
                # Enabled = dssCktElement.Properties("enabled").Val
                # line_feature.setAttribute("enabled", Enabled)
                #******<Parametros adicionales**************
                line_feature.setAttribute("linecode", str(lines.LineCode))
                line_feature.setAttribute("geometry", str(lines.Geometry))
                #line_feature.setAttribute("Rmatrix", str(lines.RMatrix))
                #line_feature.setAttribute("Xmatrix", str(lines.XMatrix))
                #line_feature.setAttribute("Cmatrix", str(lines.CMatrix))
                #line_feature.setAttribute("rg", str(lines.Rg))
                #line_feature.setAttribute("rho", str(lines.Rho))
                #line_feature.setAttribute("seasonrating", str(lines.SeasonRating))
                #line_feature.setAttribute("xg", str(lines.Xg))
                #line_feature.setAttribute("spacing", str(lines.Spacing))
                #line_feature.setAttribute("normamps", str(lines.NormAmps))
                #******>Parametros***************

                ## AQUÍ RECALCULAR EL PARAMETRO lenght en metros
                distance_calculator = QgsDistanceArea()
                distance_calculator.setSourceCrs(line_layer.crs(), QgsProject.instance().transformContext())
                # Establecer el elipsoide para cálculos más precisos. Se utiliza WGS84 por defecto.
                distance_calculator.setEllipsoid('WGS84')
                precise_length = distance_calculator.measureLength(line_feature.geometry())
                # Redondear la longitud a dos decimales y actualizar el atributo 'length'.
                line_feature.setAttribute("length", str(round(precise_length, 2)))
                # Asegurar que la unidad de medida quede establecida en metros.
                line_feature.setAttribute("units", "m")

                line_layer.addFeature(line_feature)


            progress_level += increment_per_element
            progress.setValue(int(progress_level))
            QApplication.processEvents()

            if lines.Next == 0:
                break

    line_layer.commitChanges()    
    print(f"Cantidad de líneas importadas: {len(line_layer)}")

    # Importar transformadores
    messageLabel.setText("Importando Transformadores...")
    transformer_layer.startEditing()

    if transformers.First != 0:
        while True:
            transformer_name = transformers.Name  # Obtener el nombre del transformador actual
            dss_instance.activar_elemento(f"Transformer.{transformer_name}")  # Activar el transformador actual
            barra1, barra2 = dss_instance.obtener_barras_elemento()  # Obtener los nombres de las barras conectadas

            # bus1 = barra1.split('.')[0]
            # bus2 = barra2.split('.')[0]
            bus1, w1_ph = split_bus(barra1)
            bus2, w2_ph = split_bus(barra2)
            bus1_feature = find_node_by_uuid(node_layer, bus1)

            if bus1_feature:
                bus1_geom = bus1_feature.geometry().asPoint()      
                transformer_feature = QgsFeature(transformer_layer.fields())
                transformer_feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(bus1_geom)))
                transformer_feature.setAttribute("id", transformer_name)
                transformer_feature.setAttribute("wdg1_node", bus1)
                transformer_feature.setAttribute("wdg1_ph", w1_ph)  # ← fases (antes: wdg1_phases)
                transformer_feature.setAttribute("wdg2_node", bus2)
                transformer_feature.setAttribute("wdg2_ph", w2_ph)  # ← fases (antes: wdg2_phases)
                #******<Parametros esenciales***************
                transformers.Wdg = 2
                transformer_feature.setAttribute("kv2", str(transformers.kV))
                transformer_feature.setAttribute("kva2", str(transformers.kva))
                transformers.Wdg = 1
                transformer_feature.setAttribute("kv1", str(transformers.kV))
                transformer_feature.setAttribute("kva1", str(transformers.kva))            
                transformer_feature.setAttribute("xhl", str(transformers.Xhl))
                #******<Parametros esenciales no presentes en interfaz*****
                dss_instance.activar_elemento(f"Transformer.{transformer_name}")
                phases = dssCktElement.Properties("phases").Val
                transformer_feature.setAttribute("phases", phases)
                percent_imag = dssCktElement.Properties("%imag").Val
                transformer_feature.setAttribute("%imag", percent_imag)
                percent_loadloss = dssCktElement.Properties("%loadloss").Val
                transformer_feature.setAttribute("%loadloss", percent_loadloss)
                percent_noloadloss = dssCktElement.Properties("%noloadloss").Val
                transformer_feature.setAttribute("%nloadloss", percent_noloadloss)
                conns = dssCktElement.Properties("conns").Val
                transformer_feature.setAttribute("conns", conns)
                ppm_antifloat = dssCktElement.Properties("ppm_antifloat").Val
                transformer_feature.setAttribute("ppm_afloat", ppm_antifloat)
                #******<Parametros adicionales**************
                transformer_feature.setAttribute("nwindings", str(transformers.NumWindings))
                transformer_feature.setAttribute("xfmrcode", str(transformers.XfmrCode))
                transformer_feature.setAttribute("tap", str(transformers.Tap))
                #transformer_feature.setAttribute("coretype", transformers.CoreType)
                #transformer_feature.setAttribute("isdelta", transformers.IsDelta)      
                #transformer_feature.setAttribute("maxtap", transformers.MaxTap)
                #transformer_feature.setAttribute("mintap", transformers.MinTap)
                #transformer_feature.setAttribute("numtaps", transformers.NumTaps)          
                #transformer_feature.setAttribute("numwindings", transformers.NumWindings)
                #transformer_feature.setAttribute("r", transformers.R)
                #transformers.Wdg = 2
                #transformer_feature.setAttribute("rdcohms2", transformers.RdcOhms)
                #transformers.Wdg = 1
                #transformer_feature.setAttribute("rdcohms1", transformers.RdcOhms)
                #transformer_feature.setAttribute("rneut", transformers.Rneut)
                #transformer_feature.setAttribute("tap", transformers.Tap)
                #transformer_feature.setAttribute("xfmrcode", transformers.xfmrcode)  
                #transformer_feature.setAttribute("xht", transformers.Xht)
                #transformer_feature.setAttribute("xlt", transformers.Xlt)
                #transformer_feature.setAttribute("xneut", transformers.Xneut)
                #******>Parametros***************
                transformer_layer.addFeature(transformer_feature)

            progress_level += increment_per_element
            progress.setValue(int(progress_level))
            QApplication.processEvents()  

            if transformers.Next == 0:
                break

    transformer_layer.commitChanges()    
    print(f"Cantidad de transformadores importados: {len(transformer_layer)}")

    # Importar cargas
    messageLabel.setText("Importando Cargas...")
    load_layer.startEditing()

    if loads.First != 0:
        while True:
            load_name = loads.Name  # Obtener el nombre de la carga actual
            dss_instance.activar_elemento(f"Load.{load_name}")  # Activar la carga actual
            barra1 = dss_instance.obtener_barra_elemento()  # Obtener el nombre de la barra conectada

            # bus1 = barra1.split('.')[0]
            bus1, phases = split_bus(barra1)
            bus1_feature = find_node_by_uuid(node_layer, bus1)

            if bus1_feature:
                bus1_geom = bus1_feature.geometry().asPoint()  
                load_feature = QgsFeature(load_layer.fields())
                load_feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(bus1_geom)))
                load_feature.setAttribute("id", load_name)
                load_feature.setAttribute("start_node", bus1)
                load_feature.setAttribute("start_ph", phases)  # ← fases (antes: start_phases)
                #******<Parametros esenciales***************
                load_feature.setAttribute("kv", str(loads.kV))
                load_feature.setAttribute("kw", str(loads.kW))
                load_feature.setAttribute("pf", str(loads.PF))
                #load_feature.setAttribute("status", str(loads.Status)) #Lo toma mal
                load_feature.setAttribute("model", str(loads.Model))
                load_feature.setAttribute("cvrwatts", str(loads.CVRwatts))
                load_feature.setAttribute("cvrvars", str(loads.CVRvars))
                load_feature.setAttribute("class", str(loads.Class))
                load_feature.setAttribute("daily", str(loads.daily)) # Viene siempre los caracteres en minúscula
                #******<Parametros esenciales no presentes en interfaz*****
                dss_instance.activar_elemento(f"Load.{load_name}")
                phases_val = dssCktElement.Properties("phases").Val
                load_feature.setAttribute("phases", phases_val)
                conn = dssCktElement.Properties("conn").Val
                load_feature.setAttribute("conn", conn)
                status = dssCktElement.Properties("status").Val
                load_feature.setAttribute("status", status)
                #******<Parametros adicionales**************
                #...
                #...
                #******>Parametros***************
                load_layer.addFeature(load_feature)

            progress_level += increment_per_element
            progress.setValue(int(progress_level))
            QApplication.processEvents()

            if loads.Next == 0:
                break

    load_layer.commitChanges()
    print(f"Cantidad de cargas importadas: {len(load_layer)}")

    # Importar capacitores
    messageLabel.setText("Importando Capacitores...")
    capacitor_layer.startEditing()

    if Capacitors.First != 0:
        while True:
            capacitor_name = Capacitors.Name  # Obtener el nombre del capacitor actual
            dss_instance.activar_elemento(f"Capacitor.{capacitor_name}")  # Activar el capacitor actual
            barra1 = dss_instance.obtener_barra_elemento()  # Obtener el nombre de la barra conectada

            # bus1 = barra1.split('.')[0]
            bus1, phases = split_bus(barra1)
            bus1_feature = find_node_by_uuid(node_layer, bus1)

            if bus1_feature:
                bus1_geom = bus1_feature.geometry().asPoint()  
                capacitor_feature = QgsFeature(capacitor_layer.fields())
                capacitor_feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(bus1_geom)))
                capacitor_feature.setAttribute("id", capacitor_name)
                capacitor_feature.setAttribute("start_node", bus1)
                capacitor_feature.setAttribute("start_ph", phases)  # ← fases (antes: start_phases)
                #******<Parametros esenciales***************
                capacitor_feature.setAttribute("kv", str(Capacitors.kV))
                capacitor_feature.setAttribute("kvar", str(Capacitors.kvar))
                #******<Parametros esenciales no presentes en interfaz*****
                dss_instance.activar_elemento(f"Capacitor.{capacitor_name}")
                phases_val = dssCktElement.Properties("phases").Val
                capacitor_feature.setAttribute("phases", phases_val)
                #******<Parametros adicionales**************
                #...
                #...
                #******>Parametros***************
                capacitor_layer.addFeature(capacitor_feature)

            progress_level += increment_per_element
            progress.setValue(int(progress_level))
            QApplication.processEvents()

            if Capacitors.Next == 0:
                break

    capacitor_layer.commitChanges()
    print(f"Cantidad de capacitores importados: {len(capacitor_layer)}")

    # Importar generadores
    messageLabel.setText("Importando Generadores...")
    generator_layer.startEditing()

    if Generators.First != 0:
        while True:
            generator_name = Generators.Name  # Obtener el nombre del generador actual
            dss_instance.activar_elemento(f"Generator.{generator_name}")  # Activar el generador actual
            barra1 = dss_instance.obtener_barra_elemento()  # Obtener el nombre de la barra conectada

            # bus1 = barra1.split('.')[0]
            bus1, phases = split_bus(barra1)
            bus1_feature = find_node_by_uuid(node_layer, bus1)

            if bus1_feature:
                bus1_geom = bus1_feature.geometry().asPoint()  
                generator_feature = QgsFeature(generator_layer.fields())
                generator_feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(bus1_geom)))
                generator_feature.setAttribute("id", generator_name)
                generator_feature.setAttribute("start_node", bus1)
                generator_feature.setAttribute("start_ph", phases)  # ← fases (antes: start_phases)
                #******<Parametros esenciales***************
                generator_feature.setAttribute("Phases", str(Generators.Phases))
                generator_feature.setAttribute("kV", str(Generators.kV))
                generator_feature.setAttribute("kW", str(Generators.kW))
                generator_feature.setAttribute("PF", str(Generators.PF))
                #******<Parametros esenciales no presentes en interfaz*****
                dss_instance.activar_elemento(f"Generator.{generator_name}")
                daily = dssCktElement.Properties("daily").Val
                if daily is not None:
                    daily = str(daily).lower()
                generator_feature.setAttribute("daily", daily)
                #******<Parametros adicionales**************
                #...
                #...
                #******>Parametros***************
                generator_layer.addFeature(generator_feature)

            progress_level += increment_per_element
            progress.setValue(int(progress_level))
            QApplication.processEvents()

            if Generators.Next == 0:
                break

    generator_layer.commitChanges()
    print(f"Cantidad de generadores importados: {len(generator_layer)}")

    # Importar sistemas fotovoltaicos
    messageLabel.setText("Importando Sistemas Fotovoltaicos...")
    pv_system_layer.startEditing()

    if PVSystems.First != 0:
        while True:
            pv_system_name = PVSystems.Name  # Obtener el nombre del sistema fotovoltaico actual
            dss_instance.activar_elemento(f"PVSystem.{pv_system_name}")  # Activar el sistema fotovoltaico actual
            barra1 = dss_instance.obtener_barra_elemento()  # Obtener el nombre de la barra conectada

            # bus1 = barra1.split('.')[0]
            bus1, phases = split_bus(barra1)
            bus1_feature = find_node_by_uuid(node_layer, bus1)

            if bus1_feature:
                bus1_geom = bus1_feature.geometry().asPoint()  
                pv_system_feature = QgsFeature(pv_system_layer.fields())
                pv_system_feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(bus1_geom)))
                pv_system_feature.setAttribute("id", pv_system_name)
                pv_system_feature.setAttribute("start_node", bus1)
                pv_system_feature.setAttribute("start_ph", phases)  # ← fases (antes: start_phases)
                #******<Parametros esenciales***************
                pv_system_feature.setAttribute("Irradiance", str(PVSystems.Irradiance))
                pv_system_feature.setAttribute("Pmpp", str(PVSystems.Pmpp))
                #******<Parametros esenciales no presentes en interfaz*****
                dss_instance.activar_elemento(f"PVSystem.{pv_system_name}")
                phases_val = dssCktElement.Properties("phases").Val
                pv_system_feature.setAttribute("phases", phases_val)
                kv = dssCktElement.Properties("kv").Val
                pv_system_feature.setAttribute("kv", kv)
                temperature = dssCktElement.Properties("Temperature").Val
                pv_system_feature.setAttribute("Temperatur", temperature)  # Ojo que el atributo en Opendss es Temperature, pero qgis permite solo 10 caracteres
                kva = dssCktElement.Properties("kVA").Val
                pv_system_feature.setAttribute("kVA", kva)
                effcurve = dssCktElement.Properties("EffCurve").Val
                if effcurve is not None:
                    effcurve = str(effcurve).lower()
                pv_system_feature.setAttribute("EffCurve", effcurve)
                daily = dssCktElement.Properties("daily").Val
                if daily is not None:
                    daily = str(daily).lower()
                pv_system_feature.setAttribute("daily", daily)
                tdaily = dssCktElement.Properties("Tdaily").Val
                if tdaily is not None:
                    tdaily = str(tdaily).lower()
                pv_system_feature.setAttribute("Tdaily", tdaily)
                #******<Parametros adicionales**************
                #...
                #...
                #******>Parametros***************
                pv_system_layer.addFeature(pv_system_feature)

            progress_level += increment_per_element
            progress.setValue(int(progress_level))
            QApplication.processEvents()

            if PVSystems.Next == 0:
                break

    pv_system_layer.commitChanges()
    print(f"Cantidad de sistemas fotovoltaicos importados: {len(pv_system_layer)}")


    # Importar interruptores
    messageLabel.setText("Importando Swtcontrols...")
    switch_layer.startEditing()

    if swtcontrols.First != 0:
        while True:
            swtcontrol_name = swtcontrols.Name  # Obtener el nombre del swtcontrol actual
            switched_obj = swtcontrols.SwitchedObj  # Obtener el SwitchedObj
            linea = switched_obj.split(".")[1]
            switched_term = str(swtcontrols.SwitchedTerm)  # Obtener el SwitchedTerm
            line_ref = f"Line.{linea}"

            # Obtener la línea asociada al Swtcontrol
            line_feat = find_line_by_uuid(line_layer, linea)
            if line_feat:
                # Calcular la posición del interruptor en la línea
                switch_point = find_point_on_line(line_feat, switched_term)
                if switch_point:
                    switch_feature = QgsFeature(switch_layer.fields())
                    switch_feature.setGeometry(switch_point)
                    switch_feature.setAttribute("id", swtcontrol_name)
                    switch_feature.setAttribute("MonObj", line_ref)
                    switch_feature.setAttribute("MonTerm", switched_term)
                    switch_feature.setAttribute("SwObj", line_ref)
                    switch_feature.setAttribute("SwTerm", switched_term)
                    #******<Parametros esenciales no presentes en interfaz*****
                    dss_instance.activar_elemento(f"Swtcontrol.{swtcontrol_name}")
                    #State = dssCktElement.Properties("State").Val
                    raw_state = dssCktElement.Properties("State").Val  # viene "Open"/"Closed"
                    State = (str(raw_state).strip().lower() if raw_state else "closed")
                    if State not in ("open", "closed"):
                        State = "closed"
                    if "Normal" in switch_layer.fields().names():
                        raw_normal = dssCktElement.Properties("Normal").Val
                        Normal = (str(raw_normal).strip().lower() if raw_normal else State)
                        if Normal not in ("open", "closed"):
                            Normal = State
                        switch_feature.setAttribute("Normal", Normal)
                    switch_feature.setAttribute("State", State)
                    #******<Parametros adicionales**************
                    #...
                    #...
                    #******>Parametros***************
                    switch_layer.addFeature(switch_feature)

            progress_level += increment_per_element
            progress.setValue(int(progress_level))
            QApplication.processEvents()

            if swtcontrols.Next == 0:
                break

    switch_layer.commitChanges()
    print(f"Cantidad de Swtcontrols importados: {len(switch_layer)}")




    # Importar Vsources
    messageLabel.setText("Importando Vsources...")
    et_layer.startEditing()

    if vsources.First != 0:
        while True:
            vsource_name = vsources.Name  # Obtener el nombre del Vsource actual
            dss_instance.activar_elemento(f"Vsource.{vsource_name}")  # Activar el Vsource actual
            barra1 = dss_instance.obtener_barra_elemento()  # Obtener el nombre de la barra conectada

            # bus1 = barra1.split('.')[0]
            bus1, phases = split_bus(barra1)
            bus1_feature = find_node_by_uuid(node_layer, bus1)

            if bus1_feature:
                bus1_geom = bus1_feature.geometry().asPoint()  
                et_feature = QgsFeature(et_layer.fields())
                et_feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(bus1_geom)))
                et_feature.setAttribute("id", vsource_name)
                et_feature.setAttribute("start_node", bus1)
                et_feature.setAttribute("start_ph", phases)  # ← fases (antes: start_phases)
                #******<Parametros esenciales***************
                et_feature.setAttribute("pu", str(vsources.pu))
                et_feature.setAttribute("basekv", str(vsources.BasekV))
                #******<Parametros esenciales no presentes en interfaz*****
                dss_instance.activar_elemento(f"Vsource.{vsource_name}")
                r1 = dssCktElement.Properties("r1").Val
                et_feature.setAttribute("r1", r1)
                r0 = dssCktElement.Properties("r0").Val
                et_feature.setAttribute("r0", r0 )
                x1 = dssCktElement.Properties("x1").Val
                et_feature.setAttribute("x1", x1 )
                x0 = dssCktElement.Properties("x0").Val
                et_feature.setAttribute("x0", x0 )
                #******<Asignar phases desde la interfaz***************
                et_feature.setAttribute("phases", str(vsources.Phases))
                #******<Parametros adicionales**************
                #...
                #...
                #******>Parametros***************
                et_layer.addFeature(et_feature)

            progress_level += increment_per_element
            progress.setValue(int(progress_level))
            QApplication.processEvents()

            if vsources.Next == 0:
                break

    et_layer.commitChanges()
    print(f"Cantidad de Vsources importados: {len(et_layer)}")

    # Importar LoadShapes
    messageLabel.setText("Importando LoadShapes...")
    loadshape_layers = QgsProject.instance().mapLayersByName("loadshape")

    if not loadshape_layers:
        raise Exception("No se encontró la capa 'loadshape'")

    loadshape_layer = loadshape_layers[0]
    loadshape_layer.startEditing()


    if LoadShapes.First != 0:
        while True:
            loadshape_name = LoadShapes.Name
            npts = LoadShapes.Npts
            interval = LoadShapes.HrInterval
            #******<Parametros esenciales no presentes en interfaz*****
            dss_instance.activar_elemento(f"LoadShape.{loadshape_name}")
            csvfile = dssCktElement.Properties("csvfile").Val
            Mult = dssCktElement.Properties("Mult").Val
            Pmult = dssCktElement.Properties("Pmult").Val

            loadshape_feature = QgsFeature(loadshape_layer.fields())
            loadshape_feature.setAttribute("id", loadshape_name)
            loadshape_feature.setAttribute("npts", npts)
            loadshape_feature.setAttribute("interval", interval)
            loadshape_feature.setAttribute("mult", Mult)
            loadshape_feature.setAttribute("csvfile", csvfile)
            #******>Parametros***************
            loadshape_layer.addFeature(loadshape_feature)

            if LoadShapes.Next == 0:
                break

    loadshape_layer.commitChanges()
    warn_imported_loadshapes_24h(loadshape_layer)
    print(f"Cantidad de LoadShapes importadas: {len(loadshape_layer)}")


    # Importar Settings
    settings_layers = QgsProject.instance().mapLayersByName("settings")
    if not settings_layers:
        raise Exception("No se encontró la capa 'settings'")
    
    settings_layer = settings_layers[0]
    settings_layer.startEditing()
    id = "caso_base"
    frequency = dssSolution.Frequency
    voltagebases = str(Settings.VoltageBases) if Settings.VoltageBases is not None else ""  # Convertir a string y manejar None
    #******<Parametros***************
    settings_feature = QgsFeature(settings_layer.fields())
    settings_feature.setAttribute("id", id)
    settings_feature.setAttribute("frequency", frequency)
    settings_feature.setAttribute("voltbases", voltagebases)
    settings_feature.setAttribute("control_mo", "AUTO")
    #******>Parametros***************
    settings_layer.addFeature(settings_feature)
    settings_layer.commitChanges()


    # Importar LineCode
    linecode_file = os.path.join(os.path.dirname(dss_path), "LineCode.dss")
    linecode_layers = QgsProject.instance().mapLayersByName("linecode")
    if linecode_layers:
        importar_linecode(linecode_file, linecode_layers[0])
    else:
        print("No se encontró la capa 'linecode'")

    # Importar LineGeometry
    line_geometry_file = os.path.join(os.path.dirname(dss_path), "LineGeometry.dss")
    line_geometry_layers = QgsProject.instance().mapLayersByName("linegeometry")
    if line_geometry_layers:
        importar_linegeometry(line_geometry_file, line_geometry_layers[0])
    else:
        print("No se encontró la capa 'linegeometry'")

    # Importar LineSpacing
    line_spacing_file = os.path.join(os.path.dirname(dss_path), "LineSpacing.dss")
    line_spacing_layers = QgsProject.instance().mapLayersByName("linespacing")
    if line_spacing_layers:
        importar_linespacing(line_spacing_file, line_spacing_layers[0])
    else:
        print("No se encontró la capa 'linespacing'")


    # Importar WireData
    wire_data_file = os.path.join(os.path.dirname(dss_path), "WireData.dss")
    wire_data_layers = QgsProject.instance().mapLayersByName("wiredata")
    if wire_data_layers:
        importar_wiredata(wire_data_file, wire_data_layers[0])
    else:
        print("No se encontró la capa 'wiredata'")

    # Importar CNData
    cndata_file = os.path.join(os.path.dirname(dss_path), "CNData.dss")
    cndata_layers = QgsProject.instance().mapLayersByName("cndata")
    if cndata_layers:
        importar_cndata(cndata_file, cndata_layers[0])
    else:
        print("No se encontró la capa 'cndata'")

    # Importar TSData
    tsdata_file = os.path.join(os.path.dirname(dss_path), "TSData.dss")
    tsdata_layers = QgsProject.instance().mapLayersByName("tsdata")
    if tsdata_layers:
        importar_tsdata(tsdata_file, tsdata_layers[0])
    else:
        print("No se encontró la capa 'tsdata'")


    # Importar XYCurve
    xycurve_data_file = os.path.join(os.path.dirname(dss_path), "XYcurve.dss")
    xycurve_layers = QgsProject.instance().mapLayersByName("xycurve")
    if xycurve_layers:
        importar_xycurve(xycurve_data_file, xycurve_layers[0])
    else:
        print("No se encontró la capa 'xycurve'")


    # Importar TShape
    tshape_data_file = os.path.join(os.path.dirname(dss_path), "TShape.dss")
    tshape_layers = QgsProject.instance().mapLayersByName("tshape")
    if tshape_layers:
        importar_tshape(tshape_data_file, tshape_layers[0])
    else:
        print("No se encontró la capa 'tshape'")


    # Importar XfmrCode
    xfmrcode_data_file = os.path.join(os.path.dirname(dss_path), "XfmrCode.dss")
    xfmrcode_layers = QgsProject.instance().mapLayersByName("xfmrcode")
    if xfmrcode_layers:
        importar_xfmrcode(xfmrcode_data_file, xfmrcode_layers[0])
    else:
        print("No se encontró la capa 'xfmrcode'")


    # Finalización
    iface.messageBar().clearWidgets()  # Limpiar la barra de mensajes

    print("Importación desde OpenDSS completada.")


def split_bus(bus_str: str):
    """Devuelve (nombre_base, fases) tal como usa OpenDSS.
    Ej.: 'feeder1.1.2'  -> ('feeder1', '12')
         'loadB.3'      -> ('loadB',   '3')
         'sourcebus'    -> ('sourcebus','123')  # default trifásico
    """
    parts = bus_str.split('.')
    base   = parts[0]
    phases = ''.join(parts[1:]) or '123'
    return base, phases



def importar_xfmrcode(file_path, xfmrcode_layer):
    """
    Importa objetos XfmrCode desde *file_path* a la capa *xfmrcode_layer*.
    • Cada línea del archivo debe comenzar con:  New "XfmrCode.<nombre>" …
    • Todos los parámetros presentes se copian al campo homónimo de la capa.
      Los no presentes quedan en blanco ("").
    """
    import os, re

    if not os.path.exists(file_path):
        print("Archivo xfmrcode.dss no encontrado")
        return

    if not xfmrcode_layer:
        print("Error: La capa 'xfmrcode' no es válida")
        return

    # Diccionario clave → nombre-de-campo ordenado exactamente como en la capa
    attr_order = [
        "id", "phases", "windings", "kvs", "kvas", "conns", "%rs",
        "xhl", "xht", "xlt", "maxtap", "mintap",
        "%loadloss", "%nloadloss", "ppm_afloat", "%imag"
    ]  # campos definidos al crear la capa :contentReference[oaicite:0]{index=0}

    # RegEx para extraer el nombre (tolera comillas opcionales)
    name_re = re.compile(r'New\s+"?XfmrCode\.([^\s"]+)"?', re.IGNORECASE)

    xfmrcode_layer.startEditing()
    count = 0

    with open(file_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("//"):
                continue

            m = name_re.match(line)
            if not m:
                continue

            code_id = m.group(1).lower()
            tail = line[m.end():].strip()        # resto de la línea tras el nombre
            tokens = tail.split()

            params = {}
            i = 0
            while i < len(tokens):
                if "=" in tokens[i]:
                    key, value = tokens[i].split("=", 1)
                    # Si el valor inicia con '[' y aún no cerró ']', concatenar tokens
                    if value.startswith("[") and not value.endswith("]"):
                        full = value
                        i += 1
                        while i < len(tokens) and not tokens[i].endswith("]"):
                            full += " " + tokens[i]
                            i += 1
                        if i < len(tokens):
                            full += " " + tokens[i]
                        value = full
                    params[key.lower()] = value
                i += 1

            # Aceptar indistintamente ppm_afloat / ppm_antifloat
            if "ppm_antifloat" in params and "ppm_afloat" not in params:
                params["ppm_afloat"] = params["ppm_antifloat"]

            feat = QgsFeature(xfmrcode_layer.fields())
            # Rellenar atributos siguiendo el orden declarado en la capa
            for field in attr_order:
                if field == "id":
                    feat.setAttribute(field, code_id)
                else:
                    feat.setAttribute(field, params.get(field, ""))

            xfmrcode_layer.addFeature(feat)
            count += 1

    xfmrcode_layer.commitChanges()
    print(f"Cantidad de XfmrCode importados: {count}")



def importar_loadshape(file_path, loadshape_layer):
    """
    Importa definiciones de LoadShape desde *file_path* a la capa *loadshape_layer*.

    • Si aparece csvfile=…, se abre el CSV, se redondean los valores a 3 decimales
      y se almacenan en «mult» como una lista de texto.
    • Si aparece mult=[…] / mult=(…)  o  pmult=…, también se redondea a 3 decimales.
    • Los nombres de los objetos se convierten a minúsculas sin el prefijo 'loadshape.'.
    """
    import os, re

    if not os.path.exists(file_path):
        print("Archivo LoadShape.dss no encontrado")
        return
    if not loadshape_layer:
        print("Error: capa de loadshape no válida")
        return

    base_dir = os.path.dirname(file_path)
    loadshape_layer.startEditing()
    creados = 0

    def _strip_inline_comment(text: str) -> str:
        text = text.strip()
        for marker in ("//", "!"):
            pos = text.find(marker)
            if pos != -1:
                text = text[:pos].strip()
        return text

    def _buscar_pat(pat, texto):
        m = re.search(pat, texto, flags=re.I)
        return m.group(1) if m else None

    def _extract_simple_value(text: str, key: str):
        m = re.search(rf"\b{re.escape(key)}\s*=\s*([^\s]+)", text, flags=re.I)
        return m.group(1).strip().strip('"\'') if m else None

    def _extract_array_value(text: str, key: str):
        patterns = [
            rf"\b{re.escape(key)}\s*=\s*\[([^\]]*)\]",
            rf"\b{re.escape(key)}\s*=\s*\(([^\)]*)\)",
            rf"\b{re.escape(key)}\s*=\s*\{{([^\}}]*)\}}",
            rf"\b{re.escape(key)}\s*=\s*\"([^\"]*)\"",
            rf"\b{re.escape(key)}\s*=\s*'([^']*)'",
        ]
        for pat in patterns:
            m = re.search(pat, text, flags=re.I)
            if m:
                return m.group(1).strip()
        return None

    def _parse_float_tokens(raw: str):
        values = []
        if not raw:
            return values
        for token in re.split(r"[,\s]+", raw.strip()):
            if not token:
                continue
            try:
                values.append(round(float(token), 3))
            except ValueError:
                pass
        return values

    def _lista_a_str(valores):
        return "[" + " ".join(str(v) for v in valores) + "]"

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            for linea in f:
                linea = _strip_inline_comment(linea)
                if not linea:
                    continue
                if not linea.lower().startswith("new"):
                    continue

                # ------------- nombre del objeto ---------------
                partes = linea.split(None, 2)
                if len(partes) < 2:
                    continue
                nombre = partes[1].strip('"\'')

                if nombre.lower().startswith("loadshape."):
                    nombre = nombre.split(".", 1)[1]
                nombre = nombre.lower()

                params = partes[2] if len(partes) > 2 else ""

                npts = _buscar_pat(r"npts\s*=\s*(\d+)", params) or ""
                intervalo = (
                    _buscar_pat(r"hrinterval\s*=\s*([\d\.]+)", params)
                    or _buscar_pat(r"sinterval\s*=\s*([\d\.]+)", params)
                    or _buscar_pat(r"interval\s*=\s*([\d\.]+)", params)
                    or ""
                )

                csvfile = _extract_simple_value(params, "csvfile")
                mult_txt = ""

                if csvfile:
                    # -------- leer CSV y redondear ------------
                    csvfile = csvfile.strip('"\'')

                    ruta_csv = (
                        csvfile if os.path.isabs(csvfile) else os.path.join(base_dir, csvfile)
                    )
                    if not os.path.exists(ruta_csv):
                        print(f"• CSV '{csvfile}' no encontrado; se omite")
                        valores = []
                    else:
                        valores = []
                        with open(ruta_csv, "r", encoding="utf-8") as c:
                            for fila in c:
                                fila = _strip_inline_comment(fila).strip().strip('"\'')
                                if fila:
                                    valores.extend(_parse_float_tokens(fila))
                    mult_txt = _lista_a_str(valores)
                else:
                    m_mult = _extract_array_value(params, "mult")
                    if m_mult is None:
                        m_mult = _extract_array_value(params, "pmult")
                    if m_mult is not None:
                        mult_txt = _lista_a_str(_parse_float_tokens(m_mult))

                # ------------- crear feature ------------------
                feat = QgsFeature(loadshape_layer.fields())
                feat.setAttributes([
                    nombre,      # id
                    npts,        # npts
                    intervalo,   # interval
                    mult_txt,    # mult
                    csvfile      # csvfile (None si no aplica)
                ])
                loadshape_layer.addFeature(feat)
                creados += 1

        loadshape_layer.commitChanges()
        warn_imported_loadshapes_24h(loadshape_layer)
        print(f"Importación de LoadShape completada: {creados} objetos.")
    except Exception as e:
        loadshape_layer.rollBack()
        print("Error al importar LoadShape:", e)



def importar_tshape(file_path, tshape_layer):
    if not os.path.exists(file_path):
        print("Archivo TShape.dss no encontrado")
        return

    if not tshape_layer:
        print("Error: La capa de tshape no es válida")
        return

    tshape_layer.startEditing()
    base_dir = os.path.dirname(file_path)

    def _strip_inline_comment(text: str) -> str:
        text = text.strip()
        for marker in ("//", "!"):
            pos = text.find(marker)
            if pos != -1:
                text = text[:pos].strip()
        return text

    def _extract_simple_value(text: str, key: str):
        m = re.search(rf"\b{re.escape(key)}\s*=\s*([^\s]+)", text, flags=re.I)
        return m.group(1).strip().strip('"\'') if m else None

    def _extract_array_value(text: str, key: str):
        patterns = [
            rf"\b{re.escape(key)}\s*=\s*\[([^\]]*)\]",
            rf"\b{re.escape(key)}\s*=\s*\(([^\)]*)\)",
            rf"\b{re.escape(key)}\s*=\s*\{{([^\}}]*)\}}",
            rf"\b{re.escape(key)}\s*=\s*\"([^\"]*)\"",
            rf"\b{re.escape(key)}\s*=\s*'([^']*)'",
        ]
        for pat in patterns:
            m = re.search(pat, text, flags=re.I)
            if m:
                return m.group(1).strip()
        return None

    def _parse_float_tokens(raw: str):
        values = []
        if not raw:
            return values
        for token in re.split(r"[,\s]+", raw.strip()):
            if not token:
                continue
            try:
                values.append(float(token))
            except ValueError:
                pass
        return values

    def _format_temp_canonical(values):
        return "[" + " ".join(str(v) for v in values) + "]"

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            shape_count = 0
            skipped_count = 0
            for line in f:
                line = _strip_inline_comment(line)
                if not line:
                    continue
                if not line.lower().startswith("new tshape"):
                    continue

                try:
                    parts = line.split()
                    if len(parts) < 2:
                        continue

                    tshape_name = parts[1]
                    if "." in tshape_name:
                        tshape_name = tshape_name.split(".", 1)[1]
                    tshape_name = tshape_name.lower()

                    m_npts = re.search(r"\bnpts\s*=\s*(\d+)", line, flags=re.I)
                    if not m_npts:
                        continue
                    npts = int(m_npts.group(1))

                    csvfile = None
                    temps = []

                    temp_raw = _extract_array_value(line, "temp")
                    if temp_raw is not None:
                        temps = _parse_float_tokens(temp_raw)
                    else:
                        csv_filename = _extract_simple_value(line, "csvfile")
                        if not csv_filename:
                            continue

                        csvfile = csv_filename
                        csv_path = csv_filename if os.path.isabs(csv_filename) else os.path.join(base_dir, csv_filename)
                        if not os.path.exists(csv_path):
                            continue

                        with open(csv_path, "r", encoding="utf-8") as csv_file:
                            for csv_line in csv_file:
                                csv_line = _strip_inline_comment(csv_line).strip().strip('"\'')
                                if not csv_line:
                                    continue
                                temps.extend(_parse_float_tokens(csv_line))

                    feat = QgsFeature(tshape_layer.fields())
                    feat.setAttributes([
                        tshape_name,
                        str(npts),
                        _format_temp_canonical(temps),
                        csvfile,
                    ])

                    tshape_layer.addFeature(feat)
                    shape_count += 1
                except Exception:
                    skipped_count += 1
                    continue

        tshape_layer.commitChanges()
        print(f"Importación de TShape completada. Se importaron {shape_count} shapes. Se omitieron {skipped_count} líneas inválidas.")
    except Exception:
        tshape_layer.rollBack()
        raise

def importar_xycurve(file_path, xycurve_layer):
    if not os.path.exists(file_path):
        print("Archivo XYcurve.dss no encontrado")
        return

    if not xycurve_layer:
        print("Error: La capa de xycurve no es válida")
        return

    xycurve_layer.startEditing()
    base_dir = os.path.dirname(file_path)

    def _strip_inline_comment(text: str) -> str:
        text = text.strip()
        for marker in ("//", "!"):
            pos = text.find(marker)
            if pos != -1:
                text = text[:pos].strip()
        return text

    def _extract_simple_value(text: str, key: str):
        m = re.search(rf"\b{re.escape(key)}\s*=\s*([^\s]+)", text, flags=re.I)
        return m.group(1).strip().strip('"\'') if m else None

    def _extract_array_value(text: str, key: str):
        patterns = [
            rf"\b{re.escape(key)}\s*=\s*\[([^\]]*)\]",
            rf"\b{re.escape(key)}\s*=\s*\(([^\)]*)\)",
            rf"\b{re.escape(key)}\s*=\s*\{{([^\}}]*)\}}",
            rf"\b{re.escape(key)}\s*=\s*\"([^\"]*)\"",
            rf"\b{re.escape(key)}\s*=\s*'([^']*)'",
        ]
        for pat in patterns:
            m = re.search(pat, text, flags=re.I)
            if m:
                return m.group(1).strip()
        return None

    def _parse_float_tokens(raw: str):
        nums = []
        if not raw:
            return nums
        for token in re.split(r"[,\s]+", raw.strip()):
            if not token:
                continue
            try:
                nums.append(float(token))
            except ValueError:
                pass
        return nums

    def _to_points_string(nums):
        pairs = []
        i = 0
        while i + 1 < len(nums):
            pairs.append(f"{nums[i]},{nums[i+1]}")
            i += 2
        return "[" + " ".join(pairs) + "]"

    def _xy_arrays_to_points(xs, ys):
        nums = []
        for x, y in zip(xs, ys):
            nums.extend([x, y])
        return _to_points_string(nums)

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            curve_count = 0
            for line in f:
                line = _strip_inline_comment(line)
                if not line:
                    continue
                if not line.lower().startswith("new xycurve"):
                    continue

                try:
                    parts = line.split()
                    if len(parts) < 2:
                        continue

                    curve_name = parts[1]
                    if "." in curve_name:
                        curve_name = curve_name.split(".", 1)[1]
                    curve_name = curve_name.lower()

                    m_npts = re.search(r"\bnpts\s*=\s*(\d+)", line, flags=re.I)
                    if not m_npts:
                        continue
                    npts = int(m_npts.group(1))

                    points_raw = _extract_array_value(line, "points")
                    xarray_raw = _extract_array_value(line, "xarray")
                    yarray_raw = _extract_array_value(line, "yarray")
                    csvfile = None

                    if points_raw is not None:
                        nums = _parse_float_tokens(points_raw)
                        points = _to_points_string(nums)
                    elif xarray_raw is not None and yarray_raw is not None:
                        xs = _parse_float_tokens(xarray_raw)
                        ys = _parse_float_tokens(yarray_raw)
                        if not xs or not ys:
                            continue
                        points = _xy_arrays_to_points(xs, ys)
                        npts = min(len(xs), len(ys))
                    else:
                        csv_filename = _extract_simple_value(line, "csvfile")
                        if not csv_filename:
                            continue
                        csvfile = csv_filename

                        csv_path = csv_filename if os.path.isabs(csv_filename) else os.path.join(base_dir, csv_filename)
                        if not os.path.exists(csv_path):
                            continue

                        nums = []
                        with open(csv_path, "r", encoding="utf-8") as csv_file:
                            for csv_line in csv_file:
                                csv_line = _strip_inline_comment(csv_line).strip().strip('"\'')
                                if not csv_line:
                                    continue
                                nums.extend(_parse_float_tokens(csv_line))
                        points = _to_points_string(nums)

                    feat = QgsFeature(xycurve_layer.fields())
                    feat.setAttributes([
                        curve_name,
                        str(npts),
                        points,
                        csvfile,
                    ])

                    xycurve_layer.addFeature(feat)
                    curve_count += 1
                except Exception:
                    continue

        xycurve_layer.commitChanges()
        print(f"Importación de XYcurve completada. Se importaron {curve_count} curvas.")
    except Exception:
        xycurve_layer.rollBack()
        raise


def importar_tcccurve(file_path, tcccurve_layer):
    if not os.path.exists(file_path):
        print("Archivo TCC_Curve.dss no encontrado")
        return

    if not tcccurve_layer:
        print("Error: La capa de tcccurve no es válida")
        return

    def _strip_inline_comment(text: str) -> str:
        text = text.strip()
        for marker in ("//", "!"):
            pos = text.find(marker)
            if pos != -1:
                text = text[:pos].strip()
        return text

    def _extract_array_value(text: str, key: str):
        patterns = [
            rf"\b{re.escape(key)}\s*=\s*\(([^\)]*)\)",
            rf"\b{re.escape(key)}\s*=\s*\[([^\]]*)\]",
            rf"\b{re.escape(key)}\s*=\s*\{{([^\}}]*)\}}",
            rf"\b{re.escape(key)}\s*=\s*\"([^\"]*)\"",
            rf"\b{re.escape(key)}\s*=\s*'([^']*)'",
        ]
        for pat in patterns:
            m = re.search(pat, text, flags=re.I)
            if m:
                return m.group(1).strip()
        return None

    def _parse_float_tokens(raw: str):
        nums = []
        if not raw:
            return nums
        for token in re.split(r"[,\s]+", raw.strip()):
            if not token:
                continue
            try:
                nums.append(float(token))
            except ValueError:
                pass
        return nums

    def _format_array(nums):
        return "[" + " ".join(str(num) for num in nums) + "]"

    tcccurve_layer.startEditing()
    try:
        curve_count = 0
        skipped_count = 0
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                line = _strip_inline_comment(line)
                if not line:
                    continue
                if not re.match(r"^\s*new\s+tcc_curve\.", line, flags=re.I):
                    continue

                try:
                    m_name = re.match(r"^\s*new\s+tcc_curve\.([^\s]+)", line, flags=re.I)
                    if not m_name:
                        skipped_count += 1
                        continue
                    curve_name = m_name.group(1).strip().lower()

                    m_npts = re.search(r"\bnpts\s*=\s*(\d+)", line, flags=re.I)
                    c_array_raw = _extract_array_value(line, "c_array")
                    t_array_raw = _extract_array_value(line, "t_array")
                    c_values = _parse_float_tokens(c_array_raw)
                    t_values = _parse_float_tokens(t_array_raw)
                    if not curve_name or not c_values or not t_values:
                        skipped_count += 1
                        continue
                    npts = int(m_npts.group(1)) if m_npts else min(len(c_values), len(t_values))

                    feat = QgsFeature(tcccurve_layer.fields())
                    feat.setAttributes([
                        curve_name,
                        str(npts),
                        _format_array(c_values),
                        _format_array(t_values),
                    ])
                    tcccurve_layer.addFeature(feat)
                    curve_count += 1
                except Exception:
                    skipped_count += 1
                    continue

        tcccurve_layer.commitChanges()
        print(f"Importación de TCC_Curve completada. Se importaron {curve_count} curvas. Se omitieron {skipped_count} líneas inválidas.")
    except Exception:
        tcccurve_layer.rollBack()
        raise

def importar_linecode(file_path, linecode_layer):
    if not os.path.exists(file_path):
        print("Archivo LineCode.dss no encontrado")
        return

    if not linecode_layer:
        print("Error: La capa de linecodes no es válida")
        return

    linecode_layer.startEditing()

    with open(file_path, 'r') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('//'):
                continue

            #if line.lower().startswith('new linecode.'):
            if line.startswith('New LineCode.'):
                parts = line.split('New LineCode.')[1].split()
                name = parts[0].lower()
                params = {}
                i = 1
                while i < len(parts):
                    if '=' in parts[i]:
                        key, value = parts[i].split('=')
                        params[key.lower()] = value
                    i += 1

                linecode_feature = QgsFeature()
                linecode_feature.setAttributes([
                    name,
                    params.get('nphases', ''),
                    params.get('r1', ''),
                    params.get('r0', ''),
                    params.get('x1', ''),
                    params.get('x0', ''),
                    params.get('c1', ''),
                    params.get('c0', '')
                ])
                linecode_layer.addFeature(linecode_feature)

    linecode_layer.commitChanges()
    print(f"Cantidad de LineCode importados: {len(linecode_layer)}")



def importar_linegeometry(file_path, line_geometry_layer):
    if not os.path.exists(file_path):
        print("Archivo LineGeometry.dss no encontrado")
        return

    if not line_geometry_layer:
        print("Error: La capa de geometrías de línea no es válida")
        return

    line_geometry_layer.startEditing()

    with open(file_path, 'r') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('//'):
                continue

            if line.startswith('New LineGeometry.'):
                parts = line.split('New LineGeometry.')[1].split()
                name = parts[0].lower()  # Convertir a minúsculas
                params = {}
                i = 1
                while i < len(parts):
                    if '=' in parts[i]:
                        key, value = parts[i].split('=')
                        if value.startswith('('):
                            full_value = value
                            i += 1
                            while i < len(parts) and not parts[i].endswith(')'):
                                full_value += ' ' + parts[i]
                                i += 1
                            if i < len(parts):
                                full_value += ' ' + parts[i]
                            params[key] = full_value
                        else:
                            params[key] = value
                    i += 1

                # Extraer los parámetros opcionales y normalizarlos. "reduce" es una
                # bandera opcional (True/False) en OpenDSS y puede no estar presente.
                spacing = params.get('spacing', '').lower()
                wires = params.get('wires', '').lower()
                cncables = params.get('cncables', '').lower()
                tscables = params.get('tscables', '').lower()
                # Convertir el valor de reduce a minúsculas para mantener el mismo
                # patrón de uso que con otros parámetros como 'spacing' y 'wires'. Si
                # no existe, usar cadena vacía.
                reduce_param = params.get('reduce', '').lower()

                # Crear el feature usando el esquema actual de la capa.
                line_geometry_feature = QgsFeature(line_geometry_layer.fields())
                line_geometry_feature.setAttribute("id", name)
                line_geometry_feature.setAttribute("nconds", params.get('nconds', ''))
                line_geometry_feature.setAttribute("nphases", params.get('nphases', ''))
                line_geometry_feature.setAttribute("spacing", spacing)
                line_geometry_feature.setAttribute("wires", wires)
                line_geometry_feature.setAttribute("cncables", cncables)
                line_geometry_feature.setAttribute("tscables", tscables)
                line_geometry_feature.setAttribute("reduce", reduce_param)
                line_geometry_layer.addFeature(line_geometry_feature)

    line_geometry_layer.commitChanges()
    print(f"Cantidad de LineGeometry importadas: {len(line_geometry_layer)}")



def importar_linespacing(file_path, line_spacing_layer):
    if not os.path.exists(file_path):
        print("Archivo LineSpacing.dss no encontrado")
        return

    if not line_spacing_layer:
        print("Error: La capa de espaciados de línea no es válida")
        return

    line_spacing_layer.startEditing()

    with open(file_path, 'r') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('//'):
                continue

            if line.startswith('New LineSpacing.'):
                parts = line.split('New LineSpacing.')[1].split()
                name = parts[0].lower()  # Convertir a minúsculas
                params = {}
                i = 1
                while i < len(parts):
                    if '=' in parts[i]:
                        key, value = parts[i].split('=')
                        if value.startswith('('):
                            full_value = value
                            i += 1
                            while i < len(parts) and not parts[i].endswith(')'):
                                full_value += ' ' + parts[i]
                                i += 1
                            if i < len(parts):
                                full_value += ' ' + parts[i]
                            params[key] = full_value
                        else:
                            params[key] = value
                    i += 1

                line_spacing_feature = QgsFeature()
                line_spacing_feature.setAttributes([
                    name,
                    params.get('nconds', ''),
                    params.get('nphases', ''),
                    params.get('units', ''),
                    params.get('x', ''),
                    params.get('h', '')
                ])
                line_spacing_layer.addFeature(line_spacing_feature)

    line_spacing_layer.commitChanges()
    print(f"Cantidad de LineSpacing importados: {len(line_spacing_layer)}")

def importar_wiredata(file_path, wire_data_layer):
    if not os.path.exists(file_path):
        print("Archivo WireData.dss no encontrado")
        return

    if not wire_data_layer:
        print("Error: La capa de datos de conductores no es válida")
        return

    wire_data_layer.startEditing()

    with open(file_path, 'r') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('//'):
                continue

            if line.startswith('New WireData.'):
                parts = line.split('New WireData.')[1].split()
                name = parts[0].lower()  # Convertir a minúsculas
                params = {}
                i = 1
                while i < len(parts):
                    if '=' in parts[i]:
                        key, value = parts[i].split('=')
                        params[key] = value
                    i += 1

                wire_data_feature = QgsFeature()
                wire_data_feature.setAttributes([
                    name,
                    params.get('Rdc', ''),
                    params.get('Runits', ''),
                    params.get('diam', ''),
                    params.get('Radunits', ''),
                    params.get('normamps', '')
                ])
                wire_data_layer.addFeature(wire_data_feature)

    wire_data_layer.commitChanges()
    print(f"Cantidad de WireData importados: {len(wire_data_layer)}")


def _parse_dss_params(rest: str) -> Dict[str, str]:
    """
    Parser genérico de parámetros key=value para líneas DSS.
    - Ignora diferencias de mayúsculas/minúsculas en las claves.
    - Mantiene los valores tal como vienen en el archivo.
    """
    params: Dict[str, str] = {}
    if not rest:
        return params

    parts = rest.split()
    i = 0
    while i < len(parts):
        token = parts[i]
        if '=' in token:
            key, value = token.split('=', 1)
            key_norm = key.strip().lower()
            # Para estos tipos (CNData/TSData) los valores esperados son escalares (sin espacios),
            # así que no implementamos lógica de paréntesis multilínea aquí.
            params[key_norm] = value
        i += 1
    return params


def importar_cndata(file_path, cndata_layer):
    if not os.path.exists(file_path):
        print("Archivo CNData.dss no encontrado")
        return

    if not cndata_layer:
        print("Error: La capa de datos de CNData no es válida")
        return

    cndata_layer.startEditing()

    pattern = re.compile(r'^\s*new\s+cndata\.([^\s]+)\s*(.*)$', re.IGNORECASE)
    field_names = {name.lower(): name for name in cndata_layer.fields().names()}

    with open(file_path, 'r') as f:
        for line in f:
            raw_line = line.strip()
            if not raw_line or raw_line.startswith('//'):
                continue

            m = pattern.match(raw_line)
            if not m:
                continue

            name = m.group(1).lower()
            rest = m.group(2) or ""
            params = _parse_dss_params(rest)

            feature = QgsFeature(cndata_layer.fields())
            # id / nombre del objeto
            if "id" in field_names:
                feature.setAttribute(field_names["id"], name)

            # Mapeo de parámetros (claves normalizadas en minúsculas)
            mapping = [
                "runits",
                "radunits",
                "gmrunits",
                "inslayer",
                "diains",
                "diacable",
                "epsr",
                "rac",
                "diam",
                "normamps",
                "gmrac",
                "rstrand",
                "gmrstrand",
                "diastrand",
                "k",
            ]

            for key in mapping:
                if key in field_names and key in params:
                    feature.setAttribute(field_names[key], params[key])

            cndata_layer.addFeature(feature)

    cndata_layer.commitChanges()
    print(f"Cantidad de CNData importados: {len(cndata_layer)}")


def importar_tsdata(file_path, tsdata_layer):
    if not os.path.exists(file_path):
        print("Archivo TSData.dss no encontrado")
        return

    if not tsdata_layer:
        print("Error: La capa de datos de TSData no es válida")
        return

    tsdata_layer.startEditing()

    pattern = re.compile(r'^\s*new\s+tsdata\.([^\s]+)\s*(.*)$', re.IGNORECASE)
    field_names = {name.lower(): name for name in tsdata_layer.fields().names()}

    with open(file_path, 'r') as f:
        for line in f:
            raw_line = line.strip()
            if not raw_line or raw_line.startswith('//'):
                continue

            m = pattern.match(raw_line)
            if not m:
                continue

            name = m.group(1).lower()
            rest = m.group(2) or ""
            params = _parse_dss_params(rest)

            feature = QgsFeature(tsdata_layer.fields())
            # id / nombre del objeto
            if "id" in field_names:
                feature.setAttribute(field_names["id"], name)

            # Mapeo de parámetros (claves normalizadas en minúsculas)
            mapping = [
                "runits",
                "radunits",
                "gmrunits",
                "inslayer",
                "diains",
                "diacable",
                "epsr",
                "rac",
                "diam",
                "normamps",
                "gmrac",
                "diashield",
                "tapelayer",
                "tapelap",
            ]

            for key in mapping:
                if key in field_names and key in params:
                    feature.setAttribute(field_names[key], params[key])

            tsdata_layer.addFeature(feature)

    tsdata_layer.commitChanges()
    print(f"Cantidad de TSData importados: {len(tsdata_layer)}")


def reset_power_flow():
    """Reinicia completamente el flujo de potencia: elimina el subgrupo 'FLUJO DE POTENCIA' y sus archivos."""
    reset_power_flow_results()

def reset_power_flow_results():
    """
    Elimina por completo el subgrupo 'FLUJO DE POTENCIA' dentro de 'CALC', 
    quita sus capas del proyecto y borra del disco los archivos asociados.
    """
    # Indicador de ejecución (spinner) para el reseteo del flujo
    QApplication.setOverrideCursor(Qt.BusyCursor)
    msg = iface.messageBar().createMessage("Flujo de potencia", "Reiniciando resultados…")
    bar = QProgressBar(); bar.setRange(0, 0)
    msg.layout().addWidget(bar)
    handle = iface.messageBar().pushWidget(msg, Qgis.Info)
    
    try:
        proj = QgsProject.instance()
        root = proj.layerTreeRoot()

        # Localizar el grupo raíz "CALC"
        calc_group = next((g for g in root.findGroups() if g.name() == "CALC"), None)
        if not calc_group:
            destroy_power_flow_summary_overlay()
            iface.messageBar().pushMessage("OpenREiD", "No existe el grupo CALC. Nada para limpiar.", Qgis.Info, 3)
            return

        # Localizar el subgrupo "FLUJO DE POTENCIA"
        flujo_group = next((g for g in calc_group.findGroups() if g.name() == "FLUJO DE POTENCIA"), None)
        if not flujo_group:
            # Limpieza de capas huérfanas con nombres esperados dentro de CALC
            expected_names = {"flujo_en_cargas", "flujo_en_lineas", "v_en_nodos", "sumario"}
            removed_any = False
            sources_en_uso = {lyr.source() for lyr in proj.mapLayers().values()}
            for ln in list(calc_group.findLayers()):
                layer = ln.layer()
                try:
                    if layer and layer.name() in expected_names:
                        src = layer.source()
                        proj.removeMapLayer(layer.id())
                        _try_delete_datasource_files(src, sources_en_uso)
                        removed_any = True
                except Exception:
                    pass

            if removed_any:
                destroy_power_flow_summary_overlay()
                iface.messageBar().pushMessage("OpenREiD", "Se limpiaron capas de resultados huérfanas dentro de 'CALC' y sus archivos asociados.", Qgis.Info, 4)
            else:
                destroy_power_flow_summary_overlay()
                iface.messageBar().pushMessage("OpenREiD", "No existe 'FLUJO DE POTENCIA' en CALC. Nada para limpiar.", Qgis.Info, 3)
            return

        # Recolectar todas las capas hoja dentro de "FLUJO DE POTENCIA"
        layer_nodes = [n for n in flujo_group.findLayers()]
        
        # Obtener snapshot de fuentes en uso antes de borrar (para verificar reutilización)
        sources_en_uso = {lyr.source() for lyr in proj.mapLayers().values()}
        
        # Quitar capas del proyecto y borrar archivos
        for ln in layer_nodes:
            layer = ln.layer()
            if layer:
                src = layer.source()
                layer_id = layer.id()
                
                # Descargar capa del proyecto
                proj.removeMapLayer(layer_id)
                
                # Eliminar archivos de datos asociados
                _try_delete_datasource_files(src, sources_en_uso)

        # Eliminar el subgrupo del árbol
        parent = flujo_group.parent()
        if parent:
            parent.removeChildNode(flujo_group)

        # Refrescar canvas
        destroy_power_flow_summary_overlay()
        iface.mapCanvas().refresh()
        QApplication.processEvents()
        
        # Mensaje de confirmación
        iface.messageBar().pushMessage("OpenREiD", "Se eliminó 'FLUJO DE POTENCIA' y sus archivos.", Qgis.Success, 5)
        
    except Exception as e:
        iface.messageBar().pushMessage("OpenREiD", f"Error al reiniciar flujo: {e}", Qgis.Warning, 5)
    finally:
        iface.messageBar().popWidget(handle)
        QApplication.restoreOverrideCursor()
        refresh_power_flow_hour_control()

def _try_delete_datasource_files(src: str, sources_en_uso: set = None):
    """
    Elimina archivos de datos asociados a un datasource de manera segura.
    Para Shapefile: elimina toda la familia de archivos.
    Para otros formatos: elimina solo si no hay otras capas usándolo.
    """
    if not src:
        return
        
    try:
        # Shapefile
        if src.lower().endswith(".shp"):
            _remove_shp_family__pf(src)
        # GeoPackage
        elif src.lower().endswith(".gpkg"):
            if sources_en_uso is None or src not in sources_en_uso:
                _safe_remove_file(src)
        # Otros formatos - eliminar solo si no está en uso
        else:
            if sources_en_uso is None or src not in sources_en_uso:
                _safe_remove_file(src)
    except Exception as e:
        # Log silencioso - no es crítico si no se puede borrar
        pass

def _safe_remove_file(file_path: str):
    """
    Elimina un archivo de manera segura con reintentos.
    """
    if not file_path or not os.path.exists(file_path):
        return
        
    for attempt in range(3):
        try:
            os.remove(file_path)
            return
        except Exception:
            if attempt < 2:  # No es el último intento
                import time
                time.sleep(0.1)  # Pequeña pausa antes del siguiente intento
            else:
                # Último intento: renombrar para que no bloquee futuras operaciones
                try:
                    os.rename(file_path, file_path + ".old")
                except Exception:
                    pass



def power_flow(node_layer, line_layer, load_layer, Modo):
    # Indicar estado ocupado y mostrar barra indeterminada persistente
    QApplication.setOverrideCursor(Qt.BusyCursor)
    msg = iface.messageBar().createMessage("Flujo de potencia", "Calculando…")
    bar = QProgressBar(); bar.setRange(0, 0)
    msg.layout().addWidget(bar)
    handle = iface.messageBar().pushWidget(msg, Qgis.Info)
    try:
        # Paso 1: Exportar archivos DSS
        script_dir = project_path
        power_flow_dir = os.path.join(script_dir, "power-flow")
        # Ensure the directory exists
        if not os.path.exists(power_flow_dir):
            os.makedirs(power_flow_dir)

        export_dss_location(power_flow_dir, node_layer, line_layer, transformer_layer, generator_layer, pv_system_layer, et_layer, load_layer, switch_layer, capacitor_layer, show_progress=(Modo != "DAILY_24H"), include_solve=False)

        # Paso 2: Conectar a la red generada y realizar el cálculo de flujo de potencia
        script_dir = project_path
        master_dss_path = os.path.join(script_dir, "power-flow", "Master.dss")
        _convert_dss_points_to_xyarrays(power_flow_dir)
        dss_instance = DSS(master_dss_path)
        dss_instance.compilar_DSS()
        configured_control_mode = read_control_mode_from_settings()

        if Modo == "SNAPSHOT":
            dss_instance.resolver_DSS_snapshot(1.0, control_mode=configured_control_mode)

        # Paso 3: Leer los resultados del cálculo y actualizar las capas
        node_layer.startEditing()
        for node in node_layer.getFeatures():
            node_id = node['id']
            bus = _find_dss_obj(dss_instance.dssBus, node_id)

            bus_data = {
                "puVMagAngle": _values_list(_safe_attr(bus, "puVMagAngle", [])),
                "puVmagAngle": _values_list(_safe_attr(bus, "puVmagAngle", [])),
                "puVoltages": _values_list(_safe_attr(bus, "puVoltages", [])),
            }
            pu1 = _pu1_from_bus_data(bus_data)
            node.setAttribute("pu1", str(round(pu1, 5)) if pu1 is not None else None)

            voltages = _safe_float(_safe_attr(bus, "kVBase", 0.0))
            voltages_LL = voltages * math.sqrt(3)
            voltages_LL = round(voltages_LL, 3)
            node.setAttribute("kVBaseLL", str(voltages_LL))

            node_layer.updateFeature(node)
        node_layer.commitChanges()

        line_layer.startEditing()
        for line in line_layer.getFeatures():
            line_id = line['id']
            line_obj = _find_dss_obj(dss_instance.dssLines, line_id)
            p_activa, p_reactiva = _p_q_from_total_powers(_safe_attr(line_obj, "TotalPowers", []))
            if not line_obj:
                p_activa, p_reactiva = 0.0, 0.0
            p_activa = round(p_activa, 3)
            line.setAttribute("P.Activa", str(p_activa))

            p_reactiva = round(p_reactiva, 3)
            line.setAttribute("P.Reactiva", str(p_reactiva))

            node_id = line['start_node']
            bus = _find_dss_obj(dss_instance.dssBus, node_id)

            voltages = _safe_float(_safe_attr(bus, "kVBase", 0.0))
            voltages_LL = voltages * math.sqrt(3)
            voltages_LL = round(voltages_LL, 3)
            line.setAttribute("kVBaseLL", str(voltages_LL))

            line_layer.updateFeature(line)
        line_layer.commitChanges()

        load_layer.startEditing()
        for load in load_layer.getFeatures():
            load_id = load['id']
            load_obj = _find_dss_obj(dss_instance.dssLoads, load_id)
            p_activa, p_reactiva = _p_q_from_total_powers(_safe_attr(load_obj, "TotalPowers", []))

            p_activa = abs(p_activa)
            p_activa = round(p_activa, 3)
            load.setAttribute("P.Activa", str(p_activa))

            p_reactiva = abs(p_reactiva)
            p_reactiva = round(p_reactiva, 3)
            load.setAttribute("P.Reactiva", str(p_reactiva))

            load_layer.updateFeature(load)
        load_layer.commitChanges()

        # Forzar la actualización del lienzo y procesar eventos
        iface.mapCanvas().refresh()
        QApplication.processEvents()
    finally:
        # Cerrar el mensaje persistente y restaurar cursor
        iface.messageBar().popWidget(handle)
        QApplication.restoreOverrideCursor()

def _format_24h_series(values):
    items = []
    for value in list(values)[:24]:
        if value is None:
            items.append("")
            continue
        try:
            items.append(f"{float(value):.3f}")
        except Exception:
            items.append("")
    while len(items) < 24:
        items.append("")
    return ",".join(items)


def _series_value_at(series_text, hour, default=""):
    try:
        idx = max(0, min(23, int(hour)))
    except Exception:
        idx = 0
    parts = str(series_text or "").split(",")
    if idx >= len(parts):
        return default
    value = parts[idx].strip()
    return value if value != "" else default


def _set_feature_attr_if_exists(feature, field_name, value):
    if field_name in feature.fields().names():
        feature.setAttribute(field_name, value)


def _field_text(feature, field_name):
    try:
        if field_name in feature.fields().names() and feature[field_name] not in (None, "NULL", "null"):
            return str(feature[field_name]).strip()
    except Exception:
        pass
    return ""


def _parse_shape_points_count(feature, value_fields=("mult",)):
    npts = _field_text(feature, "npts")
    try:
        if npts:
            return int(float(npts))
    except Exception:
        pass
    text = ""
    for value_field in value_fields:
        text = _field_text(feature, value_field)
        if text:
            break
    if not text:
        return None
    text = text.strip()
    if len(text) >= 2 and ((text[0], text[-1]) in (("[", "]"), ("(", ")"), ("{", "}"), ('"', '"'), ("'", "'"))):
        text = text[1:-1]
    values = [token for token in re.split(r"[,\s]+", text.strip()) if token]
    return len(values) if values else None


def _parse_loadshape_points_count(feature):
    return _parse_shape_points_count(feature, ("mult",))


def _loadshape_interval(feature):
    interval = _field_text(feature, "interval")
    try:
        return float(interval) if interval else None
    except Exception:
        return None


def _loadshape_index(loadshape_layer):
    index = {}
    if not loadshape_layer:
        return index
    for feature in loadshape_layer.getFeatures():
        shape_id = _field_text(feature, "id").lower()
        if shape_id:
            index[shape_id] = feature
    return index


def _validate_layer_daily_refs(layer, layer_label, daily_fields, shape_by_id, shape_label="curva", check_interval=True, value_fields=("mult",)):
    issues = []
    if not layer:
        return issues
    for feature in layer.getFeatures():
        elem_id = _field_text(feature, "id") or str(feature.id())
        for daily_field in daily_fields:
            shape_name = _field_text(feature, daily_field)
            if not shape_name:
                continue
            shape_key = shape_name.lower()
            shape = shape_by_id.get(shape_key)
            if shape is None:
                issues.append(f"{layer_label}.{elem_id} {daily_field}={shape_name}: {shape_label} inexistente")
                continue
            npts = _parse_shape_points_count(shape, value_fields)
            reasons = []
            if npts != 24:
                reasons.append(f"npts={npts if npts is not None else 'sin dato'}")
            if check_interval:
                interval = _loadshape_interval(shape)
                if interval is None:
                    reasons.append("interval sin dato")
                elif abs(interval - 1.0) > 1e-9:
                    reasons.append(f"interval={interval:g}")
            if reasons:
                issues.append(f"{layer_label}.{elem_id} {daily_field}={shape_name}: " + ", ".join(reasons))
    return issues


def validate_daily_24h_shapes(load_layer, generator_layer, pv_system_layer):
    loadshape_layers = QgsProject.instance().mapLayersByName("loadshape")
    loadshape_layer = loadshape_layers[0] if loadshape_layers else None
    loadshape_by_id = _loadshape_index(loadshape_layer)
    tshape_layers = QgsProject.instance().mapLayersByName("tshape")
    tshape_layer = tshape_layers[0] if tshape_layers else None
    tshape_by_id = _loadshape_index(tshape_layer)
    issues = []
    if not loadshape_layer:
        return ["No se encontró la capa 'loadshape'."]
    issues.extend(_validate_layer_daily_refs(load_layer, "Load", ("daily",), loadshape_by_id, "LoadShape", True, ("mult",)))
    issues.extend(_validate_layer_daily_refs(generator_layer, "Generator", ("daily",), loadshape_by_id, "LoadShape", True, ("mult",)))
    issues.extend(_validate_layer_daily_refs(pv_system_layer, "PVSystem", ("daily",), loadshape_by_id, "LoadShape", True, ("mult",)))
    if tshape_layer:
        issues.extend(_validate_layer_daily_refs(pv_system_layer, "PVSystem", ("Tdaily",), tshape_by_id, "TShape", False, ("temp",)))
    elif pv_system_layer:
        for feature in pv_system_layer.getFeatures():
            shape_name = _field_text(feature, "Tdaily")
            if shape_name:
                elem_id = _field_text(feature, "id") or str(feature.id())
                issues.append(f"PVSystem.{elem_id} Tdaily={shape_name}: no se encontró la capa 'tshape'")
    return issues


def show_daily_24h_shape_warnings(load_layer, generator_layer, pv_system_layer):
    issues = validate_daily_24h_shapes(load_layer, generator_layer, pv_system_layer)
    if not issues:
        return True
    preview = "\n".join(issues[:20])
    if len(issues) > 20:
        preview += f"\n... y {len(issues) - 20} advertencias más."
    msg = QMessageBox()
    msg.setIcon(QMessageBox.Warning)
    msg.setWindowTitle("Curvas diarias 24 hs")
    msg.setText("Se detectaron curvas diarias referenciadas con configuración no horaria de 24 puntos.")
    msg.setInformativeText(
        preview
        + "\n\nEl cálculo 24 hs espera 24 valores horarios. OpenDSS puede interpolar o aplicar la curva según su definición. ¿Desea continuar?"
    )
    msg.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
    msg.setDefaultButton(QMessageBox.No)
    return msg.exec_() == QMessageBox.Yes


def warn_imported_loadshapes_24h(loadshape_layer):
    if not loadshape_layer:
        return
    issues = []
    for feature in loadshape_layer.getFeatures():
        shape_id = _field_text(feature, "id") or str(feature.id())
        npts = _parse_loadshape_points_count(feature)
        interval = _loadshape_interval(feature)
        reasons = []
        if npts != 24:
            reasons.append(f"npts={npts if npts is not None else 'sin dato'}")
        if interval is not None and abs(interval - 1.0) > 1e-9:
            reasons.append(f"interval={interval:g}")
        if reasons:
            issues.append(f"LoadShape.{shape_id}: " + ", ".join(reasons))
    if issues:
        QgsMessageLog.logMessage(
            "Curvas LoadShape no horarias de 24 puntos:\n" + "\n".join(issues[:50]),
            "OpenREiD",
            Qgis.Warning,
        )
        iface.messageBar().pushWarning(
            "LoadShape",
            f"Se detectaron {len(issues)} curvas con npts/interval distinto de 24 valores horarios. Revise antes de usar Flujo 24 hs.",
        )


def _update_layer_from_24h_series(layer, mapping, hour):
    if not layer or not layer.isValid():
        return False
    fields = layer.fields()
    field_indexes = {
        scalar_field: (fields.indexFromName(scalar_field), fields.indexFromName(series_field))
        for scalar_field, series_field in mapping.items()
        if fields.indexFromName(scalar_field) >= 0 and fields.indexFromName(series_field) >= 0
    }
    if not field_indexes:
        return False
    changes = {}
    for feature in layer.getFeatures():
        attr_changes = {}
        for scalar_idx, series_idx in field_indexes.values():
            attr_changes[scalar_idx] = _series_value_at(feature.attribute(series_idx), hour)
        if attr_changes:
            changes[feature.id()] = attr_changes
    if not changes:
        return False
    if layer.dataProvider().changeAttributeValues(changes):
        return True
    layer.startEditing()
    for fid, attr_changes in changes.items():
        for field_idx, value in attr_changes.items():
            layer.changeAttributeValue(fid, field_idx, value)
    return bool(layer.commitChanges())


def _update_summary_from_24h_series(layer, hour):
    if not layer or not layer.isValid():
        return False
    mapping = {
        "max_pu_v": "maxpu_24h",
        "min_pu_v": "minpu_24h",
        "p_total": "ptot_24h",
        "q_total": "qtot_24h",
        "p_loss_tot": "ploss_24h",
        "q_loss_tot": "qloss_24h",
    }
    try:
        selected_hour = max(0, min(23, int(hour)))
    except Exception:
        selected_hour = 0
    fields = layer.fields()
    field_indexes = {
        scalar_field: (fields.indexFromName(scalar_field), fields.indexFromName(series_field))
        for scalar_field, series_field in mapping.items()
        if fields.indexFromName(scalar_field) >= 0 and fields.indexFromName(series_field) >= 0
    }
    hora_res_idx = fields.indexFromName("hora_res")
    if not field_indexes and hora_res_idx < 0:
        return False
    changes = {}
    for feature in layer.getFeatures():
        attr_changes = {}
        for scalar_idx, series_idx in field_indexes.values():
            attr_changes[scalar_idx] = _series_value_at(feature.attribute(series_idx), selected_hour)
        if hora_res_idx >= 0:
            attr_changes[hora_res_idx] = f"{selected_hour:02d}:00"
        if attr_changes:
            changes[feature.id()] = attr_changes
    if not changes:
        return False
    if layer.dataProvider().changeAttributeValues(changes):
        return True
    layer.startEditing()
    for fid, attr_changes in changes.items():
        for field_idx, value in attr_changes.items():
            layer.changeAttributeValue(fid, field_idx, value)
    return bool(layer.commitChanges())


def update_power_flow_hour(hour):
    global POWER_FLOW_SELECTED_HOUR
    try:
        POWER_FLOW_SELECTED_HOUR = max(0, min(23, int(hour)))
    except Exception:
        POWER_FLOW_SELECTED_HOUR = 0
    project = QgsProject.instance()
    updated_layers = []
    for layer in project.mapLayersByName("v_en_nodos"):
        if _update_layer_from_24h_series(layer, {"pu1": "pu1_24h"}, POWER_FLOW_SELECTED_HOUR):
            updated_layers.append(layer)
    for layer in project.mapLayersByName("flujo_en_lineas"):
        if _update_layer_from_24h_series(layer, {"P_Activa": "P_24h", "P_Reactiva": "Q_24h", "P.Activa": "P_24h", "P.Reactiva": "Q_24h"}, POWER_FLOW_SELECTED_HOUR):
            updated_layers.append(layer)
    for layer in project.mapLayersByName("flujo_en_cargas"):
        if _update_layer_from_24h_series(layer, {"P_Activa": "P_24h", "P_Reactiva": "Q_24h", "P.Activa": "P_24h", "P.Reactiva": "Q_24h"}, POWER_FLOW_SELECTED_HOUR):
            updated_layers.append(layer)
    for layer in project.mapLayersByName("sumario"):
        if _update_summary_from_24h_series(layer, POWER_FLOW_SELECTED_HOUR):
            updated_layers.append(layer)
    for layer in updated_layers:
        layer.triggerRepaint()
    iface.mapCanvas().refresh()
    update_power_flow_summary_overlay()
    if POWER_FLOW_HOUR_OVERLAY is not None:
        POWER_FLOW_HOUR_OVERLAY.hide()


def set_power_flow_hour_selector_visible(visible, hour=0):
    panel = CURRENT_PANEL
    if panel is None:
        return
    if visible and hasattr(panel, "show_powerflow_hour_selector"):
        panel.show_powerflow_hour_selector(hour)
    elif hasattr(panel, "hide_powerflow_hour_selector"):
        panel.hide_powerflow_hour_selector()


def calc_power_flow(node_layer: QgsVectorLayer, line_layer: QgsVectorLayer, load_layer: QgsVectorLayer, Modo):
    """
    Ejecuta el cálculo de flujo como 'power_flow', pero:
      - Clona node/line/load a nuevas capas de RESULTADOS con solo los campos necesarios,
      - Crea campos de resultados EXACTOS:
          node: kVBaseLL
          line: P.Activa, P.Reactiva, kVBaseLL
          load: P.Activa, P.Reactiva
      - Vuelca resultados en esas capas clonadas,
      - Guarda .shp en <proyecto>/CALC/POWER_FLOW/ y agrega al grupo CALC/FLUJO DE POTENCIA.
    No modifica las capas base.
    """
    QApplication.setOverrideCursor(Qt.BusyCursor)
    if Modo == "DAILY_24H":
        msg = iface.messageBar().createMessage("Flujo de potencia 24 hs")
        messageLabel = QLabel("Preparando cálculo 24 hs...")
        bar = QProgressBar(); bar.setRange(0, 24); bar.setValue(0)
        msg.layout().addWidget(messageLabel)
    else:
        msg = iface.messageBar().createMessage("Flujo de potencia (nuevo)", "Calculando…")
        messageLabel = None
        bar = QProgressBar(); bar.setRange(0, 0)
    msg.layout().addWidget(bar)
    handle = iface.messageBar().pushWidget(msg, Qgis.Info)

    try:
        def update_progress_message(text):
            if messageLabel is not None:
                messageLabel.setText(text)
                QApplication.processEvents()

        def update_24h_progress(done, total):
            if messageLabel is not None:
                messageLabel.setText(f"Calculando hora {done}/{total}...")
            bar.setValue(done)
            QApplication.processEvents()

        # === Paso 1: Exportar DSS exactamente igual que en power_flow ===
        update_progress_message("Exportando archivos DSS...")
        script_dir = project_path
        power_flow_dir = os.path.join(script_dir, "power-flow")
        if not os.path.exists(power_flow_dir):
            os.makedirs(power_flow_dir)

        # Usa la misma función existente:
        export_dss_location(power_flow_dir, node_layer, line_layer, transformer_layer, generator_layer, pv_system_layer, et_layer, load_layer, switch_layer, capacitor_layer, show_progress=(Modo != "DAILY_24H"), include_solve=False)

        # === Paso 2: Instanciar y resolver con OpenDSS (DSS-Extensions/AltDSS) ===
        master_dss_path = os.path.join(script_dir, "power-flow", "Master.dss")
        if not os.path.exists(master_dss_path):
            raise FileNotFoundError(f"Master.dss no encontrado: {master_dss_path}")

        _convert_dss_points_to_xyarrays(power_flow_dir)

        update_progress_message("Compilando circuito DSS...")
        dss_instance = DSS(master_dss_path)
        dss_instance.compilar_DSS()
        configured_control_mode = read_control_mode_from_settings()

        if Modo == "DAILY_24H":
            update_progress_message("Validando curvas 24 hs...")
            if not show_daily_24h_shape_warnings(load_layer, generator_layer, pv_system_layer):
                return

        if Modo == "SNAPSHOT":
            dss_instance.resolver_DSS_snapshot(1.0, control_mode=configured_control_mode)
        elif Modo == "DAILY_24H":
            hourly_dss_results = dss_instance.resolver_DSS_daily_24h(1.0, progress_callback=update_24h_progress, control_mode=configured_control_mode)
            update_progress_message("Generando capas de resultados...")
            dss_instance.dssObj("Set Hour=0\nSet Sec=0")
            dss_instance.dssSolution.Solve()
            _dss_results = hourly_dss_results[0] if hourly_dss_results else {}
        else:
            hourly_dss_results = []

        if Modo != "DAILY_24H":
            hourly_dss_results = []
            _dss_results = _collect_dss_results(dss_instance)

        def _get_bus(bus_id):
            return _dss_results.get(str(bus_id).lower(), {})

        def _get_elem(elem_type, elem_id):
            return _dss_results.get(f"{elem_type}.{str(elem_id).lower()}", {})

        def _get_hourly_bus_series(bus_id, value_getter):
            values = []
            key = str(bus_id).lower()
            for hour_results in hourly_dss_results:
                values.append(value_getter(hour_results.get(key, {})))
            return _format_24h_series(values)

        def _get_hourly_elem_series(elem_type, elem_id, value_getter):
            values = []
            key = f"{elem_type}.{str(elem_id).lower()}"
            for hour_results in hourly_dss_results:
                values.append(value_getter(hour_results.get(key, {})))
            return _format_24h_series(values)

        # === Paso 3: Clonar capas a RESULTADOS ===
        node_keep_fields = ["id"]
        line_keep_fields = ["id", "start_node"]
        load_keep_fields = ["id"]

        node_result_defs = [
            {"name": "kVBaseLL", "alias": "kVBaseLL"},
            {"name": "pu1",      "alias": "pu1"},
        ]
        line_result_defs = [
            {"name": "P_Activa",   "alias": "P.Activa"},
            {"name": "P_Reactiva", "alias": "P.Reactiva"},
            {"name": "kVBaseLL",   "alias": "kVBaseLL"},
        ]
        load_result_defs = [
            {"name": "P_Activa",   "alias": "P.Activa"},
            {"name": "P_Reactiva", "alias": "P.Reactiva"},
        ]

        if Modo == "DAILY_24H":
            node_result_defs.append({"name": "pu1_24h", "alias": "pu1_24h", "len": 254})
            line_result_defs.extend([
                {"name": "P_24h", "alias": "P_24h", "len": 254},
                {"name": "Q_24h", "alias": "Q_24h", "len": 254},
            ])
            load_result_defs.extend([
                {"name": "P_24h", "alias": "P_24h", "len": 254},
                {"name": "Q_24h", "alias": "Q_24h", "len": 254},
            ])

        # Nombres de salida y de estilo (ESPAÑOL)
        nodos_out_name = "v_en_nodos"
        lineas_out_name = "flujo_en_lineas"
        cargas_out_name = "flujo_en_cargas"

        v_en_nodos = clone_layer_for_results__pf(
            node_layer,
            node_keep_fields,
            node_result_defs,
            nodos_out_name,
            style_name=nodos_out_name,
            visible_in_legend=True,
        )
        flujo_en_lineas = clone_layer_for_results__pf(
            line_layer,
            line_keep_fields,
            line_result_defs,
            lineas_out_name,
            style_name=lineas_out_name,
            visible_in_legend=False,
        )
        flujo_en_cargas = clone_layer_for_results__pf(
            load_layer,
            load_keep_fields,
            load_result_defs,
            cargas_out_name,
            style_name=cargas_out_name,
            visible_in_legend=False,
        )

        # === Paso 4: Volcar resultados en las NUEVAS capas ===
        v_en_nodos.startEditing()
        for f in v_en_nodos.getFeatures():
            node_id = f['id']
            bus_data = _get_bus(node_id)

            kv = _safe_float(bus_data.get("kVBase", 0.0))
            kv_ll = round(kv * math.sqrt(3), 3)
            f.setAttribute("kVBaseLL", str(kv_ll))

            pu1 = _pu1_from_bus_data(bus_data)
            f.setAttribute("pu1", str(round(pu1, 4)) if pu1 is not None else None)

            if Modo == "DAILY_24H":
                pu1_series = _get_hourly_bus_series(node_id, _pu1_from_bus_data)
                _set_feature_attr_if_exists(f, "pu1_24h", pu1_series)
                f.setAttribute("pu1", _series_value_at(pu1_series, 0))

            v_en_nodos.updateFeature(f)
        v_en_nodos.commitChanges()

        flujo_en_lineas.startEditing()
        for f in flujo_en_lineas.getFeatures():
            line_id = f['id']
            node_id = f['start_node']
            elem_data = _get_elem("line", line_id)
            tp = elem_data.get("TotalPowers", [0.0, 0.0])

            p_act = round(tp[0], 3) if len(tp) > 0 else 0.0
            p_rea = round(tp[1], 3) if len(tp) > 1 else 0.0
            f.setAttribute("P_Activa", str(p_act))
            f.setAttribute("P_Reactiva", str(p_rea))

            if Modo == "DAILY_24H":
                p_series = _get_hourly_elem_series(
                    "line",
                    line_id,
                    lambda elem: elem.get("TotalPowers", [0.0, 0.0])[0] if len(elem.get("TotalPowers", [])) > 0 else 0.0,
                )
                q_series = _get_hourly_elem_series(
                    "line",
                    line_id,
                    lambda elem: elem.get("TotalPowers", [0.0, 0.0])[1] if len(elem.get("TotalPowers", [])) > 1 else 0.0,
                )
                _set_feature_attr_if_exists(f, "P_24h", p_series)
                _set_feature_attr_if_exists(f, "Q_24h", q_series)
                f.setAttribute("P_Activa", _series_value_at(p_series, 0))
                f.setAttribute("P_Reactiva", _series_value_at(q_series, 0))

            bus_data = _get_bus(node_id)
            kv = _safe_float(bus_data.get("kVBase", 0.0))
            f.setAttribute("kVBaseLL", str(round(kv * math.sqrt(3), 3)))

            flujo_en_lineas.updateFeature(f)
        flujo_en_lineas.commitChanges()

        try:
            line_layer.startEditing()
            for line in line_layer.getFeatures():
                node_id = line['start_node']
                bus_data = _get_bus(node_id)
                kv = _safe_float(bus_data.get("kVBase", 0.0))
                line.setAttribute("kVBaseLL", str(round(kv * math.sqrt(3), 3)))
                line_layer.updateFeature(line)
            line_layer.commitChanges()
        except Exception as e:
            QgsMessageLog.logMessage(
                f"calc_power_flow: no se pudo actualizar kVBaseLL en 'lineas': {e}",
                "OpenREiD",
                Qgis.Warning
            )

        flujo_en_cargas.startEditing()
        for f in flujo_en_cargas.getFeatures():
            load_id = f['id']
            elem_data = _get_elem("load", load_id)
            tp = elem_data.get("TotalPowers", [0.0, 0.0])

            p_act = round(abs(tp[0]), 3) if len(tp) > 0 else 0.0
            p_rea = round(abs(tp[1]), 3) if len(tp) > 1 else 0.0
            f.setAttribute("P_Activa", str(p_act))
            f.setAttribute("P_Reactiva", str(p_rea))

            if Modo == "DAILY_24H":
                p_series = _get_hourly_elem_series(
                    "load",
                    load_id,
                    lambda elem: abs(elem.get("TotalPowers", [0.0, 0.0])[0]) if len(elem.get("TotalPowers", [])) > 0 else 0.0,
                )
                q_series = _get_hourly_elem_series(
                    "load",
                    load_id,
                    lambda elem: abs(elem.get("TotalPowers", [0.0, 0.0])[1]) if len(elem.get("TotalPowers", [])) > 1 else 0.0,
                )
                _set_feature_attr_if_exists(f, "P_24h", p_series)
                _set_feature_attr_if_exists(f, "Q_24h", q_series)
                f.setAttribute("P_Activa", _series_value_at(p_series, 0))
                f.setAttribute("P_Reactiva", _series_value_at(q_series, 0))

            flujo_en_cargas.updateFeature(f)
        flujo_en_cargas.commitChanges()

        if Modo == "DAILY_24H":
            summary_data = _summary_data_from_24h_results__pf(hourly_dss_results, 0)
        else:
            summary_data = _collect_power_flow_summary(dss_instance)
            summary_data.update({
                "hora_res": "",
                "maxpu_24h": "",
                "minpu_24h": "",
                "ptot_24h": "",
                "qtot_24h": "",
                "ploss_24h": "",
                "qloss_24h": "",
            })
        create_or_update_summary_layer__pf(summary_data)
        if Modo != "DAILY_24H":
            _clear_power_flow_24h_series__pf()
        init_power_flow_summary_overlay()
        update_power_flow_summary_overlay()

        if Modo == "DAILY_24H":
            update_power_flow_hour(0)

        # === Paso 5: refrescar lienzo ===
        iface.mapCanvas().refresh()
        QApplication.processEvents()
        time.sleep(0.05)

    finally:
        iface.messageBar().popWidget(handle)
        QApplication.restoreOverrideCursor()
        refresh_power_flow_hour_control()

def export_dss_location(export_dir, node_layer, line_layer, transformer_layer, generator_layer, pv_system_layer, et_layer, load_layer, switch_layer, capacitor_layer, show_progress=True, include_solve=True):

    # Inicializar la barra de progreso (sólo barra) y enviar mensajes a consola
    print("Exportando elementos DSS...")
    progress = None
    progress_handle = None
    if show_progress:
        progress = QProgressBar()
        progress.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        progress_handle = iface.messageBar().pushWidget(progress, Qgis.Info)
    # Calcular el total de TIPOS de elementos a exportar
    # Tipos base (siempre se exportan aunque estén vacíos):
    base_types = 12  # Vsource, Line, Transformer, Load, Switch/Fuse/Recloser/Relay, Capacitor, PVSystem, Generator, Buscoords
    total_types = base_types
    # Tipos de librería opcionales: contar sólo si existen en el proyecto
    if QgsProject.instance().mapLayersByName("linecode"): total_types += 1
    if QgsProject.instance().mapLayersByName("linegeometry"): total_types += 1
    if QgsProject.instance().mapLayersByName("linespacing"): total_types += 1
    if QgsProject.instance().mapLayersByName("wiredata"): total_types += 1
    if QgsProject.instance().mapLayersByName("cndata"): total_types += 1
    if QgsProject.instance().mapLayersByName("tsdata"): total_types += 1
    if QgsProject.instance().mapLayersByName("loadshape"): total_types += 1
    if QgsProject.instance().mapLayersByName("tshape"): total_types += 1
    if QgsProject.instance().mapLayersByName("xycurve"): total_types += 1
    if QgsProject.instance().mapLayersByName("tcccurve"): total_types += 1
    if QgsProject.instance().mapLayersByName("xfmrcode"): total_types += 1

    if progress is not None:
        progress.setMaximum(total_types)
    steps_done = 0

    def update_export_progress():
        if progress is not None:
            progress.setValue(steps_done)
            QApplication.processEvents()

    frequency = ""
    voltbases = ""
    for feature in settings_layer.getFeatures():
        frequency = feature["frequency"]
        voltbases = feature["voltbases"]
    control_mode = resolve_control_mode("EXPORT", read_control_mode_from_settings())


    # Aqui crear los archivos vacios en el directorio destino:
    empty_files = [
        "Vsource.dss",
        "LineCode.dss",
        "WireData.dss",
        "CNData.dss",
        "TSData.dss",
        "LineSpacing.dss",
        "LineGeometry.dss",
        "Line.dss",
        "XfmrCode.dss",
        "Transformer.dss",
        "Switch.dss",
        "Fuse.dss",
        "Recloser.dss",
        "Relay.dss",
        "LoadShape.dss",
        "TShape.dss",
        "XYcurve.dss",
        "TCC_Curve.dss",
        "Load.dss",
        "Capacitor.dss",
        "PVSystem.dss",
        "Generator.dss",
        "Buscoords.csv"
    ]
    for fname in empty_files:
        fpath = os.path.join(export_dir, fname)
        if not os.path.exists(fpath):
            with open(fpath, 'w') as f:
                pass  # Crea el archivo vacío

    # Crear el archivo master.dss
    master_dss_path = os.path.join(export_dir, "Master.dss")
    with open(master_dss_path, 'w') as master_file:
        master_file.write("Clear\n")
        #master_file.write("Set DefaultBaseFrequency=50\n")
        master_file.write(f"Set DefaultBaseFrequency={frequency}\n")
        master_file.write("Redirect Vsource.dss\n")
        master_file.write("Redirect LineCode.dss\n")
        master_file.write("Redirect WireData.dss\n")
        master_file.write("Redirect CNData.dss\n")
        master_file.write("Redirect TSData.dss\n")
        master_file.write("Redirect LineSpacing.dss\n")
        master_file.write("Redirect LineGeometry.dss\n")
        master_file.write("Redirect Line.dss\n")
        master_file.write("Redirect XfmrCode.dss\n")
        master_file.write("Redirect Transformer.dss\n")
        master_file.write("Redirect TCC_Curve.dss\n")
        master_file.write("Redirect Switch.dss\n")
        master_file.write("Redirect Fuse.dss\n")
        master_file.write("Redirect Recloser.dss\n")
        master_file.write("Redirect Relay.dss\n")
        master_file.write("Redirect LoadShape.dss\n")
        master_file.write("Redirect TShape.dss\n")
        master_file.write("Redirect XYcurve.dss\n")
        master_file.write("Redirect Load.dss\n")
        master_file.write("Redirect Capacitor.dss\n")
        master_file.write("Redirect PVSystem.dss\n")
        master_file.write("Redirect Generator.dss\n")
        master_file.write(f"Set voltagebases={voltbases}\n")
        master_file.write("Calcvoltagebases\n")
        if include_solve:
            master_file.write("set mode=0\n")
            master_file.write(f"Set ControlMode={control_mode}\n")
            master_file.write("solve\n")
        master_file.write("LatLongCoords Buscoords.csv\n")

    # Crear los archivos DSS para los distintos elementos eléctricos
    create_vsource_dss(et_layer, export_dir)
    steps_done += 1
    update_export_progress()
    create_line_dss(line_layer, export_dir)
    steps_done += 1
    update_export_progress()
    create_transformer_dss(transformer_layer, export_dir)
    steps_done += 1
    update_export_progress()
    create_load_dss(load_layer, export_dir)
    steps_done += 1
    update_export_progress()
    create_switch_dss(switch_layer, export_dir)
    steps_done += 1
    update_export_progress()
    fuse_layers = QgsProject.instance().mapLayersByName("fusibles")
    create_fuse_dss(fuse_layers[0] if fuse_layers else None, export_dir)
    steps_done += 1
    update_export_progress()
    recloser_layers = QgsProject.instance().mapLayersByName("reconectadores")
    create_recloser_dss(recloser_layers[0] if recloser_layers else None, export_dir)
    steps_done += 1
    update_export_progress()
    relay_layers = QgsProject.instance().mapLayersByName("reles")
    create_relay_dss(relay_layers[0] if relay_layers else None, export_dir)
    steps_done += 1
    update_export_progress()
    create_capacitor_dss(capacitor_layer, export_dir)
    steps_done += 1
    update_export_progress()
    create_pv_system_dss(pv_system_layer, export_dir)
    steps_done += 1
    update_export_progress()
    create_generator_dss(generator_layer, export_dir)
    steps_done += 1
    update_export_progress()
    create_buscoords_csv(node_layer, export_dir)
    steps_done += 1
    update_export_progress()

    # Exportar librerías geométricas con mensaje y progreso

    linecode_layers = QgsProject.instance().mapLayersByName("linecode")
    if linecode_layers:
        create_linecode_dss(linecode_layers[0], export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'linecode'")

    linegeometry_layers = QgsProject.instance().mapLayersByName("linegeometry")
    if linegeometry_layers:
        create_linegeometry_dss(linegeometry_layers[0], export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'linegeometry'")

    wiredata_layers = QgsProject.instance().mapLayersByName("wiredata")
    if wiredata_layers:
        create_wiredata_dss(wiredata_layers[0], export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'wiredata'")

    cndata_layers = QgsProject.instance().mapLayersByName("cndata")
    if cndata_layers:
        create_cndata_dss(cndata_layers[0], export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'cndata'")

    tsdata_layers = QgsProject.instance().mapLayersByName("tsdata")
    if tsdata_layers:
        create_tsdata_dss(tsdata_layers[0], export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'tsdata'")

    linespacing_layers = QgsProject.instance().mapLayersByName("linespacing")
    if linespacing_layers:
        create_linespacing_dss(linespacing_layers[0], export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'linespacing'")

    loadshape_layers = QgsProject.instance().mapLayersByName("loadshape")
    if loadshape_layers:
        loadshape_layer = loadshape_layers[0]
        create_loadshape_dss(loadshape_layer, export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'loadshape'")

    tshape_layers = QgsProject.instance().mapLayersByName("tshape")
    if tshape_layers:
        tshape_layer = tshape_layers[0]
        create_tshape_dss(tshape_layer, export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'tshape'")

    xycurve_layers = QgsProject.instance().mapLayersByName("xycurve")
    if xycurve_layers:
        xycurve_layer = xycurve_layers[0]
        create_xycurve_dss(xycurve_layer, export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'xycurve'")

    tcccurve_layers = QgsProject.instance().mapLayersByName("tcccurve")
    if tcccurve_layers:
        tcccurve_layer = tcccurve_layers[0]
        create_tcccurve_dss(tcccurve_layer, export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'tcccurve'")

    xfmrcode_layers = QgsProject.instance().mapLayersByName("xfmrcode")
    if xfmrcode_layers:
        xfmrcode_layer = xfmrcode_layers[0]
        create_xfmrcode_dss(xfmrcode_layer, export_dir)
        steps_done += 1
        update_export_progress()
    else:
        print("No se encontró la capa 'xfmrcode'")


    if progress_handle is not None:
        iface.messageBar().popWidget(progress_handle)
    print("Exportación a OpenDSS completada.")


# === Función auxiliar para exportación de buses con fases ===
def format_bus(base_name, phases_str):
    """Devuelve el nombre de bus en notación OpenDSS: base.1.2.3, base.2.3, etc."""
    if not phases_str or str(phases_str).strip() == '' or str(phases_str) == '123':
        return f"{base_name}.1.2.3"
    return f"{base_name}." + ".".join(str(phases_str))


def create_xfmrcode_dss(xfmrcode_layer, output_directory):
    """Genera el archivo XfmrCode.dss a partir de la capa xfmrcode."""
    import os

    if not xfmrcode_layer:
        print("Capa xfmrcode no disponible.")
        return

    output_path = os.path.join(output_directory, "XfmrCode.dss")
    with open(output_path, 'w') as file:
        for feature in xfmrcode_layer.getFeatures():
            name = feature['id']
            if not name:
                continue
            line = f'New XfmrCode.{name}'

            # Agregar atributos si existen
            def append_param(attr, key=None, wrap_list=False):
                value = feature[attr]
                if value not in [None, '', 'NULL']:
                    val = str(value).strip()
                    if wrap_list and not val.startswith('['):
                        val = f"[{val}]"
                    return f" {key or attr}={val}"
                return ''

            line += append_param("phases")
            line += append_param("windings")
            line += append_param("kvs", wrap_list=True)
            line += append_param("kvas", wrap_list=True)
            line += append_param("conns", wrap_list=True)
            line += append_param("%rs")
            line += append_param("xhl")
            line += append_param("xht")
            line += append_param("xlt")
            line += append_param("maxtap")
            line += append_param("mintap")
            line += append_param("%loadloss")
            line += append_param("%nloadloss")
            line += append_param("ppm_afloat")
            line += append_param("%imag")

            file.write(line + '\n')

    print(f"Archivo XfmrCode.dss generado")



def create_loadshape_dss(loadshape_layer, output_dir):
    """
    Genera LoadShape.dss a partir de *loadshape_layer*.

    • No se exporta el parámetro csvfile bajo ninguna circunstancia.
    • Se añaden npts=…, interval=… y mult=… solo si contienen
      un valor distinto de NULL / cadena vacía.
    """

    if not loadshape_layer or loadshape_layer.featureCount() == 0:
        print("La capa LoadShape está vacía o no se encontró.")
        return

    def _parse_mult_any(value) -> List[float]:
        if value in (None, "", "NULL", "null"):
            return []
        text = str(value).strip()
        if not text:
            return []
        if len(text) >= 2 and ((text[0], text[-1]) in (("[", "]"), ("(", ")"), ("{", "}"), ('"', '"'), ("'", "'"))):
            text = text[1:-1].strip()
        nums: List[float] = []
        for token in re.split(r"[,\s]+", text):
            if not token:
                continue
            try:
                nums.append(float(token))
            except ValueError:
                pass
        return nums

    def _format_mult_canonical(values: List[float]) -> str:
        return "[" + " ".join(str(v) for v in values) + "]"

    filepath = os.path.join(output_dir, "LoadShape.dss")
    with open(filepath, "w", encoding="utf-8") as f:
        for feat in loadshape_layer.getFeatures():
            name     = str(feat["id"]).strip()
            npts     = feat["npts"]
            interval = feat["interval"]
            mult     = feat["mult"]

            params = []
            mult_values = []

            if mult and str(mult).strip().lower() != "null":
                mult_values = _parse_mult_any(mult)

            actual_npts = len(mult_values) if mult_values else None
            if not actual_npts:
                if npts and str(npts).strip().lower() != "null":
                    actual_npts = npts

            if actual_npts:
                params.append(f"npts={actual_npts}")

            if interval and str(interval).strip().lower() != "null":
                params.append(f"interval={interval}")

            if mult_values:
                params.append(f"mult={_format_mult_canonical(mult_values)}")

            # Construcción de la línea DSS
            linea = " ".join(["New LoadShape." + name] + params).strip() + "\n"
            f.write(linea)

    print(f"Archivo LoadShape.dss generado")



def create_tshape_dss(tshape_layer, output_dir):
    if not tshape_layer or tshape_layer.featureCount() == 0:
        print("La capa TShape está vacía o no se encontró.")
        return

    def _parse_temp_any(value) -> List[float]:
        if value in (None, "", "NULL", "null"):
            return []
        text = str(value).strip()
        if not text:
            return []
        if len(text) >= 2 and ((text[0], text[-1]) in (("[", "]"), ("(", ")"), ("{", "}"), ('"', '"'), ("'", "'"))):
            text = text[1:-1].strip()
        nums: List[float] = []
        for token in re.split(r"[,\s]+", text):
            if not token:
                continue
            try:
                nums.append(float(token))
            except ValueError:
                pass
        return nums

    def _format_temp_canonical(values: List[float]) -> str:
        return "[" + " ".join(str(v) for v in values) + "]"

    filepath = os.path.join(output_dir, "TShape.dss")
    with open(filepath, "w") as f:
        for feature in tshape_layer.getFeatures():
            name = feature["id"]
            npts = feature["npts"]
            temp = feature["temp"]
            csvfile = feature["csvfile"]

            # if csvfile and csvfile.strip().lower() != "null":
            #     line = f"New TShape.{name} npts={npts} csvfile={csvfile}\n"
            # else:
            #     line = f"New TShape.{name} npts={npts} temp={temp}\n"

            temp_values = _parse_temp_any(temp)
            temp_canonical = _format_temp_canonical(temp_values)
            line = f"New TShape.{name} npts={npts} temp={temp_canonical}\n"
            f.write(line)

    print(f"Archivo TShape.dss generado")

def create_xycurve_dss(xycurve_layer, output_dir):
    if not xycurve_layer or xycurve_layer.featureCount() == 0:
        print("La capa XYcurve está vacía o no se encontró.")
        return

    def _parse_points_any(value) -> List[float]:
        if value in (None, "", "NULL", "null"):
            return []
        text = str(value).strip()
        if not text:
            return []
        if len(text) >= 2 and ((text[0], text[-1]) in (("[", "]"), ("(", ")"), ("{", "}"), ('"', '"'), ("'", "'"))):
            text = text[1:-1].strip()
        nums: List[float] = []
        for token in re.split(r"[,\s]+", text):
            if not token:
                continue
            try:
                nums.append(float(token))
            except ValueError:
                pass
        return nums

    def _format_xarray_yarray(values: List[float]) -> str:
        pair_count = len(values) // 2
        xs = [str(values[i * 2]) for i in range(pair_count)]
        ys = [str(values[i * 2 + 1]) for i in range(pair_count)]
        return f"Xarray=[{' '.join(xs)}] Yarray=[{' '.join(ys)}]"

    filepath = os.path.join(output_dir, "XYcurve.dss")
    with open(filepath, "w", encoding="utf-8") as f:
        for feature in xycurve_layer.getFeatures():
            name = feature["id"]
            points = feature["points"]

            points_values = _parse_points_any(points)
            actual_npts = len(points_values) // 2
            if not name or actual_npts == 0:
                print(f"XYcurve omitida por falta de puntos válidos: {name}")
                continue

            xarray_yarray = _format_xarray_yarray(points_values)
            line = f"New XYcurve.{name} npts={actual_npts} {xarray_yarray}\n"
            f.write(line)

    print(f"Archivo XYcurve.dss generado")


def create_tcccurve_dss(tcccurve_layer, output_dir):
    if not tcccurve_layer or tcccurve_layer.featureCount() == 0:
        print("La capa TCC_Curve está vacía o no se encontró.")
        return

    def _parse_array_any(value) -> List[float]:
        if value in (None, "", "NULL", "null"):
            return []
        text = str(value).strip()
        if not text:
            return []
        if len(text) >= 2 and ((text[0], text[-1]) in (("[", "]"), ("(", ")"), ("{", "}"), ('"', '"'), ("'", "'"))):
            text = text[1:-1].strip()
        nums: List[float] = []
        for token in re.split(r"[,\s]+", text):
            if not token:
                continue
            try:
                nums.append(float(token))
            except ValueError:
                pass
        return nums

    def _format_array(values: List[float]) -> str:
        return "(" + " ".join(str(value) for value in values) + ")"

    filepath = os.path.join(output_dir, "TCC_Curve.dss")
    with open(filepath, "w", encoding="utf-8") as f:
        for feature in tcccurve_layer.getFeatures():
            field_names = feature.fields().names()
            name = feature["id"] if "id" in field_names else ""
            c_values = _parse_array_any(feature["c_array"] if "c_array" in field_names else "")
            t_values = _parse_array_any(feature["t_array"] if "t_array" in field_names else "")
            if not name or not c_values or not t_values:
                print(f"TCC_Curve omitida por falta de datos válidos: {name}")
                continue
            npts_value = feature["npts"] if "npts" in field_names else ""
            npts = _safe_float(npts_value, None)
            actual_npts = int(npts) if npts is not None and npts > 0 else min(len(c_values), len(t_values))
            f.write(
                f"New TCC_Curve.{name} npts={actual_npts} "
                f"c_array={_format_array(c_values[:actual_npts])} "
                f"t_array={_format_array(t_values[:actual_npts])}\n"
            )

    print("Archivo TCC_Curve.dss generado")

def create_linecode_dss(linecode_layer, folder_path):
    output_path = os.path.join(folder_path, "LineCode.dss")

    with open(output_path, 'w') as f:
        if linecode_layer.featureCount() == 0:
            pass
        else:
            for feat in linecode_layer.getFeatures():
                name = feat["id"]
                nphases = feat["nphases"]
                r1 = feat["r1"]
                r0 = feat["r0"]
                x1 = feat["x1"]
                x0 = feat["x0"]
                c1 = feat["c1"]
                c0 = feat["c0"]
                f.write(f"New LineCode.{name} nphases={nphases} r1={r1} x1={x1} r0={r0} x0={x0} c1={c1} c0={c0}\n")

    print(f"Archivo LineCode.dss generado")


def create_linegeometry_dss(linegeometry_layer, folder_path):
    output_path = os.path.join(folder_path, "LineGeometry.dss")
    with open(output_path, 'w') as f:
        if linegeometry_layer.featureCount() == 0:
            pass
        else:
            for feat in linegeometry_layer.getFeatures():
                name = feat["id"]
                nconds = feat["nconds"]
                nphases = feat["nphases"]
                spacing = feat["spacing"]
                wires = feat["wires"] if "wires" in feat.fields().names() else ''
                cncables = feat["cncables"] if "cncables" in feat.fields().names() else ''
                tscables = feat["tscables"] if "tscables" in feat.fields().names() else ''

                # Normalizar listas posibles para wires/cncables/tscables.
                def _normalize_list(val) -> str:
                    if val in (None, '', 'NULL', 'null'):
                        return ''
                    s = str(val).strip()
                    if s in ('', 'NULL', 'null'):
                        return ''
                    # Quitar paréntesis si ya vienen para normalizar
                    if s.startswith('(') and s.endswith(')'):
                        s = s[1:-1].strip()
                    if s in ('', 'NULL', 'null'):
                        return ''
                    return f"({s})"

                wires_norm = _normalize_list(wires)
                cncables_norm = _normalize_list(cncables)
                tscables_norm = _normalize_list(tscables)

                # Obtener el valor de 'reduce'
                reduce_val = ''
                if "reduce" in [field.name() for field in linegeometry_layer.fields()]:
                    value = feat["reduce"]
                    if value not in (None, '', 'NULL', 'null'):
                        reduce_val = str(value).lower()

                # Construir la línea DSS. Exportar SOLO UN parámetro entre wires, cncables, tscables.
                dss_parts = [
                    f"New LineGeometry.{name}",
                    f"nconds={nconds}",
                    f"nphases={nphases}",
                ]
                if spacing not in (None, '', 'NULL', 'null'):
                    dss_parts.append(f"spacing={spacing}")
                
                # Regla de exclusividad en exportación: solo uno.
                if wires_norm:
                    dss_parts.append(f"wires={wires_norm}")
                elif cncables_norm:
                    dss_parts.append(f"cncables={cncables_norm}")
                elif tscables_norm:
                    dss_parts.append(f"tscables={tscables_norm}")

                if reduce_val:
                    dss_parts.append(f"reduce={reduce_val}")
                
                dss_line = ' '.join(dss_parts) + "\n"
                f.write(dss_line)

    print(f"Archivo LineGeometry.dss generado")

def create_linespacing_dss(linespacing_layer, folder_path):
    output_path = os.path.join(folder_path, "LineSpacing.dss")
    with open(output_path, 'w') as f:
        if linespacing_layer.featureCount() == 0:
            pass
        else:
            for feat in linespacing_layer.getFeatures():
                name = feat["id"]
                nconds = feat["nconds"]
                nphases = feat["nphases"]
                units = feat["units"]
                x = feat["x"]
                h = feat["h"]
                f.write(f"New LineSpacing.{name} nconds={nconds} nphases={nphases} units={units} x={x} h={h}\n")

    print(f"Archivo LineSpacing.dss generado")

def create_wiredata_dss(wiredata_layer, folder_path):
    output_path = os.path.join(folder_path, "WireData.dss")
    with open(output_path, 'w') as f:
        if wiredata_layer.featureCount() == 0:
            pass
        else:
            for feat in wiredata_layer.getFeatures():
                name = feat["id"]
                rdc = feat["Rdc"]
                runits = feat["Runits"]
                diam = feat["diam"]
                radunits = feat["Radunits"]
                normamps = feat["normamps"]
                f.write(f"New WireData.{name} Rdc={rdc} Runits={runits} diam={diam} Radunits={radunits} normamps={normamps}\n")

    print(f"Archivo WireData.dss generado")


def create_cndata_dss(cndata_layer, folder_path):
    output_path = os.path.join(folder_path, "CNData.dss")
    with open(output_path, 'w') as f:
        if cndata_layer.featureCount() == 0:
            pass
        else:
            for feat in cndata_layer.getFeatures():
                name = feat["id"]
                if not name:
                    continue

                # Leer todos los campos esperados según el esquema de la capa
                runits = feat["runits"] if "runits" in feat.fields().names() else ''
                radunits = feat["radunits"] if "radunits" in feat.fields().names() else ''
                gmrunits = feat["gmrunits"] if "gmrunits" in feat.fields().names() else ''
                inslayer = feat["inslayer"] if "inslayer" in feat.fields().names() else ''
                diains = feat["diains"] if "diains" in feat.fields().names() else ''
                diacable = feat["diacable"] if "diacable" in feat.fields().names() else ''
                epsr = feat["epsr"] if "epsr" in feat.fields().names() else ''
                rac = feat["rac"] if "rac" in feat.fields().names() else ''
                diam = feat["diam"] if "diam" in feat.fields().names() else ''
                normamps = feat["normamps"] if "normamps" in feat.fields().names() else ''
                gmrac = feat["gmrac"] if "gmrac" in feat.fields().names() else ''
                rstrand = feat["rstrand"] if "rstrand" in feat.fields().names() else ''
                gmrstrand = feat["gmrstrand"] if "gmrstrand" in feat.fields().names() else ''
                diastrand = feat["diastrand"] if "diastrand" in feat.fields().names() else ''
                k_val = feat["k"] if "k" in feat.fields().names() else ''

                parts = [f"New CNData.{name}"]
                def add_param(label, value):
                    if value not in (None, '', 'NULL'):
                        parts.append(f"{label}={value}")

                add_param("Runits", runits)
                add_param("Radunits", radunits)
                add_param("GMRunits", gmrunits)
                add_param("InsLayer", inslayer)
                add_param("DiaIns", diains)
                add_param("DiaCable", diacable)
                add_param("EpsR", epsr)
                add_param("Rac", rac)
                add_param("diam", diam)
                add_param("normamps", normamps)
                add_param("GMRac", gmrac)
                add_param("Rstrand", rstrand)
                add_param("GMRstrand", gmrstrand)
                add_param("DiaStrand", diastrand)
                add_param("k", k_val)

                line = " ".join(parts) + "\n"
                f.write(line)

    print(f"Archivo CNData.dss generado")


def create_tsdata_dss(tsdata_layer, folder_path):
    output_path = os.path.join(folder_path, "TSData.dss")
    with open(output_path, 'w') as f:
        if tsdata_layer.featureCount() == 0:
            pass
        else:
            for feat in tsdata_layer.getFeatures():
                name = feat["id"]
                if not name:
                    continue

                runits = feat["runits"] if "runits" in feat.fields().names() else ''
                radunits = feat["radunits"] if "radunits" in feat.fields().names() else ''
                gmrunits = feat["gmrunits"] if "gmrunits" in feat.fields().names() else ''
                inslayer = feat["inslayer"] if "inslayer" in feat.fields().names() else ''
                diains = feat["diains"] if "diains" in feat.fields().names() else ''
                diacable = feat["diacable"] if "diacable" in feat.fields().names() else ''
                epsr = feat["epsr"] if "epsr" in feat.fields().names() else ''
                rac = feat["rac"] if "rac" in feat.fields().names() else ''
                diam = feat["diam"] if "diam" in feat.fields().names() else ''
                normamps = feat["normamps"] if "normamps" in feat.fields().names() else ''
                gmrac = feat["gmrac"] if "gmrac" in feat.fields().names() else ''
                diashield = feat["diashield"] if "diashield" in feat.fields().names() else ''
                tapelayer = feat["tapelayer"] if "tapelayer" in feat.fields().names() else ''
                tapelap = feat["tapelap"] if "tapelap" in feat.fields().names() else ''

                parts = [f"New TSData.{name}"]
                def add_param(label, value):
                    if value not in (None, '', 'NULL'):
                        parts.append(f"{label}={value}")

                add_param("Runits", runits)
                add_param("Radunits", radunits)
                add_param("GMRunits", gmrunits)
                add_param("InsLayer", inslayer)
                add_param("DiaIns", diains)
                add_param("DiaCable", diacable)
                add_param("EpsR", epsr)
                add_param("Rac", rac)
                add_param("diam", diam)
                add_param("normamps", normamps)
                add_param("GMRac", gmrac)
                add_param("DiaShield", diashield)
                add_param("TapeLayer", tapelayer)
                add_param("TapeLap", tapelap)

                line = " ".join(parts) + "\n"
                f.write(line)

    print(f"Archivo TSData.dss generado")


def create_vsource_dss(et_layer, folder_path):
    vsource_dss_path = os.path.join(folder_path, "Vsource.dss")
    with open(vsource_dss_path, 'w') as file:
        first = True
        for feature in et_layer.getFeatures():
            id = feature["id"]
            start_node = feature["start_node"]
            start_ph = feature["start_ph"] if "start_ph" in feature.fields().names() else ''
            bus1 = format_bus(start_node, start_ph)
            pu = feature["pu"]
            basekv = feature["basekv"]
            r1 = feature["r1"]
            r0 = feature["r0"]
            x1 = feature["x1"]
            x0 = feature["x0"]
            phases = feature["phases"] if "phases" in feature.fields().names() else ''
            if first:
                file.write(f"New Circuit.{id} bus1={bus1} pu={pu} basekv={basekv} r1={r1} r0={r0} x1={x1} x0={x0} phases={phases}\n")
                first = False
            else:
                file.write(f"New Vsource.{id} bus1={bus1} pu={pu} basekv={basekv} r1={r1} r0={r0} x1={x1} x0={x0} phases={phases}\n")

    print(f"Archivo Vsource.dss generado")


def create_line_dss(line_layer, folder_path):
    line_dss_path = os.path.join(folder_path, "Line.dss")
    with open(line_dss_path, 'w') as file:
        for feature in line_layer.getFeatures():
            id = feature["id"]
            start_node = feature["start_node"]
            end_node = feature["end_node"]
            start_ph = feature["start_ph"] if "start_ph" in feature.fields().names() else ''
            end_ph = feature["end_ph"] if "end_ph" in feature.fields().names() else ''
            bus1 = format_bus(start_node, start_ph)
            bus2 = format_bus(end_node, end_ph)
            length = feature["length"]
            units = feature["units"]
            r1 = feature["r1"]
            r0 = feature["r0"]
            x1 = feature["x1"]
            x0 = feature["x0"]
            c1 = feature["c1"]
            c0 = feature["c0"]
            phases = feature["phases"]
            linecode = feature["linecode"]
            geometry = feature["geometry"]

            ### Las unidades "units" se debe mantener en metros ya que la longitud de linea se calcula en esa unidad
            if linecode and linecode.strip().lower() != "null":
                # (2025-08-18) Se elimina el atributo 'enabled' de líneas del DSS
                file.write(f"New Line.{id} bus1={bus1} bus2={bus2} length={length} units=m phases={phases} linecode={linecode}\n")
                #file.write(f"New Line.{id} bus1={bus1} bus2={bus2} length={length} units={units} enabled={enabled} phases={phases} linecode={linecode}\n")
            elif geometry and geometry.strip().lower() != "null":
                file.write(f"New Line.{id} bus1={bus1} bus2={bus2} length={length} Geometry={geometry} units=m phases={phases}\n")
                #file.write(f"New Line.{id} bus1={bus1} bus2={bus2} length={length} Geometry={geometry} units={units} phases={phases}\n")
            else:
                # (2025-08-18) Se elimina el atributo 'enabled' de líneas del DSS
                file.write(f"New Line.{id} bus1={bus1} bus2={bus2} length={length} units=m r1={r1} r0={r0} x1={x1} x0={x0} c1={c1} c0={c0} phases={phases}\n")
                #file.write(f"New Line.{id} bus1={bus1} bus2={bus2} length={length} units={units} r1={r1} r0={r0} x1={x1} x0={x0} c1={c1} c0={c0} enabled={enabled} phases={phases}\n")
    print(f"Archivo Line.dss generado")



def create_transformer_dss(transformer_layer, folder_path):
    transformer_dss_path = os.path.join(folder_path, "Transformer.dss")
    with open(transformer_dss_path, 'w') as file:
        for feature in transformer_layer.getFeatures():
            id = feature["id"]
            wdg1_node = feature["wdg1_node"]
            wdg2_node = feature["wdg2_node"]
            wdg1_ph = feature["wdg1_ph"] if "wdg1_ph" in feature.fields().names() else ''
            wdg2_ph = feature["wdg2_ph"] if "wdg2_ph" in feature.fields().names() else ''
            bus1 = format_bus(wdg1_node, wdg1_ph)
            bus2 = format_bus(wdg2_node, wdg2_ph)
            phases = feature["phases"]
            kv1 = feature["kv1"]
            kva1 = feature["kva1"]
            kv2 = feature["kv2"]
            kva2 = feature["kva2"]
            xhl = feature["xhl"]
            percent_imag = _clean_dss_value(feature["%imag"], "0")
            percent_loadloss = feature["%loadloss"]
            percent_noloadloss = feature["%nloadloss"]
            conns = _clean_dss_value(feature["conns"])
            ppm_antifloat = feature["ppm_afloat"]
            xfmrcode = feature["xfmrcode"]
            tap = _clean_dss_value(feature["tap"], "1.0")
            nwindings = feature["nwindings"]            

            #file.write(f"New Transformer.{id} phases={phases} wdg=1 bus={bus1} kv={kv1} kVA={kva1} wdg=2 bus={bus2} kv={kv2} kVA={kva2} %imag={percent_imag} %loadloss={percent_loadloss} %noloadloss={percent_noloadloss} XHL={xhl} conns={conns} ppm_antifloat={ppm_antifloat}\n")

            if xfmrcode and xfmrcode.strip().lower() != "null":
                file.write(f"New Transformer.{id} wdg=1 bus={bus1} wdg=2 tap={tap} bus={bus2} xfmrcode={xfmrcode}\n")
            else:
                file.write(f"New Transformer.{id} phases={phases} wdg=1 bus={bus1} kv={kv1} kVA={kva1} wdg=2 tap={tap} bus={bus2} kv={kv2} kVA={kva2} %imag={percent_imag} %loadloss={percent_loadloss} %noloadloss={percent_noloadloss} XHL={xhl} conns={conns} ppm_antifloat={ppm_antifloat}\n")
            
    print(f"Archivo Transformer.dss generado")

def create_load_dss(load_layer, folder_path):
    load_dss_path = os.path.join(folder_path, "Load.dss")
    with open(load_dss_path, 'w') as file:
        for feature in load_layer.getFeatures():
            id = feature["id"]
            start_node = feature["start_node"]
            start_ph = feature["start_ph"] if "start_ph" in feature.fields().names() else ''
            bus1 = format_bus(start_node, start_ph)
            kv = feature["kv"]
            kw = feature["kw"]
            pf = feature["pf"]
            status = feature["status"]
            model = feature["model"]
            cvrwatts = feature["cvrwatts"]
            cvrvars = feature["cvrvars"]
            class_type = feature["class"]
            daily = feature["daily"]
            phases = feature["phases"]
            conn = feature["conn"]

            dss_parts = [f"New Load.{id}"]
            for param_name, value in [
                ("phases", phases),
                ("bus1", bus1),
                ("kv", kv),
                ("kw", kw),
                ("pf", pf),
                ("status", status),
                ("model", model),
                ("CVRwatts", cvrwatts),
                ("CVRvars", cvrvars),
                ("class", class_type),
                ("daily", daily),
                ("conn", conn),
            ]:
                value = _clean_dss_value(value)
                if value:
                    dss_parts.append(f"{param_name}={value}")
            file.write(" ".join(dss_parts) + "\n")

    print(f"Archivo Load.dss generado")

def create_capacitor_dss(capacitor_layer, folder_path):
    capacitor_dss_path = os.path.join(folder_path, "Capacitor.dss")
    with open(capacitor_dss_path, 'w') as file:
        for feature in capacitor_layer.getFeatures():
            id = feature["id"]
            start_node = feature["start_node"]
            start_ph = feature["start_ph"] if "start_ph" in feature.fields().names() else ''
            bus1 = format_bus(start_node, start_ph)
            kv = feature["kv"]
            kvar = feature["kvar"]
            phases = feature["phases"]
            file.write(f"New Capacitor.{id} bus1={bus1} kv={kv} kvar={kvar} phases={phases}\n")

    print(f"Archivo Capacitor.dss generado")

def create_generator_dss(generator_layer, folder_path):
    generator_dss_path = os.path.join(folder_path, "Generator.dss")
    with open(generator_dss_path, 'w') as file:
        for feature in generator_layer.getFeatures():
            id = feature["id"]
            start_node = feature["start_node"]
            start_ph = feature["start_ph"] if "start_ph" in feature.fields().names() else ''
            bus1 = format_bus(start_node, start_ph)
            kv = feature["kV"]
            kw = feature["kW"]
            pf = feature["PF"]
            daily = feature["daily"]
            phases = feature["Phases"] if "Phases" in feature.fields().names() else feature["phases"]
            file.write(f"New Generator.{id} bus1={bus1} phases={phases} kv={kv} kw={kw} pf={pf} daily={daily}\n")

    print(f"Archivo Generator.dss generado")

def create_pv_system_dss(pv_system_layer, folder_path):
    pv_system_dss_path = os.path.join(folder_path, "PVSystem.dss")
    with open(pv_system_dss_path, 'w') as file:
        for feature in pv_system_layer.getFeatures():
            id = feature["id"]
            start_node = feature["start_node"]
            start_ph = feature["start_ph"] if "start_ph" in feature.fields().names() else ''
            bus1 = format_bus(start_node, start_ph)
            irradiance = feature["Irradiance"]
            pmpp = feature["Pmpp"]
            kv = feature["kv"]
            temperature = feature["Temperatur"]
            kva = feature["kVA"]
            effcurve = feature["EffCurve"]
            daily = feature["daily"]
            tdaily = feature["Tdaily"]
            phases = feature["phases"]
            file.write(f"New PVSystem.{id} phases={phases} bus1={bus1} kv={kv} irradiance={irradiance} pmpp={pmpp} temperature={temperature} kva={kva} effcurve={effcurve} daily={daily} tdaily={tdaily}\n")

    print(f"Archivo PVSystem.dss generado")

def create_switch_dss(switch_layer, folder_path):
    switch_dss_path = os.path.join(folder_path, "Switch.dss")
    with open(switch_dss_path, 'w') as file:
        for feature in switch_layer.getFeatures():
            id = feature["id"]
            field_names = feature.fields().names()
            sw_obj = _clean_dss_value(feature["SwObj"]) if "SwObj" in field_names else ""
            sw_term = feature["SwTerm"] if "SwTerm" in field_names else ""
            state = _control_export_state(feature, field_names)

            dss_parts = [f"New Swtcontrol.{id}"]
            if sw_obj not in (None, "", "NULL", "null"):
                dss_parts.append(f"SwitchedObj={sw_obj}")
            if sw_term not in (None, "", "NULL", "null"):
                dss_parts.append(f"SwitchedTerm={sw_term}")
            dss_parts.append(f"Normal={state}")
            dss_parts.append(f"State={state}")
            file.write(" ".join(dss_parts) + "\n")

    print(f"Archivo Switch.dss generado")


def _control_export_state(feature, field_names):
    for field_name in ("State", "Normal"):
        if field_name not in field_names:
            continue
        value = _normalize_control_state_value(feature[field_name], "")
        if value in ("open", "closed"):
            return value
    return "closed"


def _control_export_state_array(feature, field_names):
    return _control_export_field_state_array(feature, field_names, "State")


def _control_export_field_state_array(feature, field_names, field_name):
    state = _normalize_control_state_value(feature[field_name], "") if field_name in field_names else ""
    if state not in ("open", "closed"):
        state = _control_export_state(feature, field_names)
    num_phases = _control_export_phase_count(feature)
    return "[" + " ".join([state] * num_phases) + "]"


def _control_export_phase_count(feature, default=3):
    line_id = _apparatus_line_id(feature)
    if not line_id:
        return default
    candidate_layers = []
    try:
        if line_layer:
            candidate_layers.append(line_layer)
    except Exception:
        pass
    try:
        candidate_layers.extend(QgsProject.instance().mapLayersByName("lineas"))
    except Exception:
        pass
    for candidate_layer in candidate_layers:
        line_feat = find_line_by_uuid(candidate_layer, line_id)
        if line_feat:
            return _normalize_num_phases(_line_num_phases(line_feat, default), default)
    return default


def _write_control_dss(layer, folder_path, filename, class_name, field_to_param, force_normal_from_state=False, state_as_phase_list=False):
    output_path = os.path.join(folder_path, filename)
    with open(output_path, 'w') as file:
        if not layer:
            return
        for feature in layer.getFeatures():
            field_names = feature.fields().names()
            elem_id = feature["id"] if "id" in field_names else feature.id()
            dss_parts = [f"New {class_name}.{elem_id}"]
            for field_name, param_name in field_to_param:
                if force_normal_from_state and field_name in ("Normal", "State"):
                    continue
                if field_name not in field_names:
                    continue
                value = feature[field_name]
                if value in (None, "", "NULL", "null"):
                    continue
                value = _clean_dss_value(value)
                if not value:
                    continue
                dss_parts.append(f"{param_name}={value}")
            if force_normal_from_state:
                if state_as_phase_list:
                    normal = _control_export_field_state_array(feature, field_names, "Normal")
                    state = _control_export_field_state_array(feature, field_names, "State")
                else:
                    normal = _control_export_state(feature, field_names)
                    state = normal
                dss_parts.append(f"Normal={normal}")
                dss_parts.append(f"State={state}")
            file.write(" ".join(dss_parts) + "\n")


def create_fuse_dss(fuse_layer, folder_path):
    _write_control_dss(fuse_layer, folder_path, "Fuse.dss", "Fuse", [
        ("MonObj", "MonitoredObj"),
        ("MonTerm", "MonitoredTerm"),
        ("SwObj", "SwitchedObj"),
        ("SwTerm", "SwitchedTerm"),
        ("FuseCurve", "FuseCurve"),
        ("RatedCurr", "RatedCurrent"),
        ("Delay", "Delay"),
        ("Normal", "Normal"),
        ("State", "State"),
    ], force_normal_from_state=True, state_as_phase_list=True)
    print("Archivo Fuse.dss generado")


def create_recloser_dss(recloser_layer, folder_path):
    _write_control_dss(recloser_layer, folder_path, "Recloser.dss", "Recloser", [
        ("MonObj", "MonitoredObj"),
        ("MonTerm", "MonitoredTerm"),
        ("SwObj", "SwitchedObj"),
        ("SwTerm", "SwitchedTerm"),
        ("PhFast", "PhaseFast"),
        ("PhDelay", "PhaseDelayed"),
        ("PhTrip", "PhaseTrip"),
        ("PhInst", "PhaseInst"),
        ("TDPhFast", "TDPhFast"),
        ("TDPhDel", "TDPhDelayed"),
        ("GrFast", "GroundFast"),
        ("GrDelay", "GroundDelayed"),
        ("GrTrip", "GroundTrip"),
        ("GrInst", "GroundInst"),
        ("TDGrFast", "TDGrFast"),
        ("TDGrDel", "TDGrDelayed"),
        ("NumFast", "NumFast"),
        ("Shots", "Shots"),
        ("ReclInt", "RecloseIntervals"),
        ("Delay", "Delay"),
        ("Reset", "Reset"),
        ("State", "State"),
    ])
    print("Archivo Recloser.dss generado")


def create_relay_dss(relay_layer, folder_path):
    _write_control_dss(relay_layer, folder_path, "Relay.dss", "Relay", [
        ("MonObj", "MonitoredObj"),
        ("MonTerm", "MonitoredTerm"),
        ("SwObj", "SwitchedObj"),
        ("SwTerm", "SwitchedTerm"),
        ("type", "type"),
        ("PhCurve", "Phasecurve"),
        ("GrCurve", "Groundcurve"),
        ("PhTrip", "PhaseTrip"),
        ("GrTrip", "GroundTrip"),
        ("TDPhase", "TDPhase"),
        ("TDGround", "TDGround"),
        ("PhInst", "PhaseInst"),
        ("GrInst", "GroundInst"),
        ("OVCurve", "Overvoltcurve"),
        ("UVCurve", "Undervoltcurve"),
        ("kvbase", "kvbase"),
        ("Reset", "Reset"),
        ("Shots", "Shots"),
        ("ReclInt", "RecloseIntervals"),
        ("Delay", "Delay"),
        ("BrkTime", "Breakertime"),
        ("State", "State"),
    ])
    print("Archivo Relay.dss generado")

def create_buscoords_csv(node_layer, folder_path):
    buscoords_csv_path = os.path.join(folder_path, "Buscoords.csv")
    with open(buscoords_csv_path, 'w') as file:
        for feature in node_layer.getFeatures():
            
            node_id = feature["id"]
            geom = feature.geometry().asPoint()
            x, y = geom.x(), geom.y()
            file.write(f"{node_id},{y},{x}\n")

    print(f"Archivo Buscoords.dss generado")

# ********** Funciones para limpieza de capas *************

def clear_all_layers():
    # Start editing the layers
    clear_settings_layer()
    clear_loadshape_layer()
    clear_linecode_layer()
    clear_linegeometry_layer()
    clear_linespacing_layer()
    clear_wiredata_layer()
    clear_node_layer()
    clear_line_layer()
    clear_generator_layer()
    clear_pv_system_layer()
    clear_load_layer()
    clear_capacitor_layer()
    clear_switch_layer()
    clear_fuse_layer()
    clear_recloser_layer()
    clear_relay_layer()
    clear_transformer_layer()
    clear_et_layer()
    clear_xycurve_layer()
    clear_tshape_layer()
    clear_xfmrcode_layer()

def clear_xfmrcode_layer():
    xfmrcode_layer.startEditing()
    xfmrcode_layer.dataProvider().truncate()
    xfmrcode_layer.commitChanges()

def clear_settings_layer():
    settings_layer.startEditing()
    settings_layer.dataProvider().truncate()
    settings_layer.commitChanges()

def clear_loadshape_layer():
    loadshape_layer.startEditing()
    loadshape_layer.dataProvider().truncate()
    loadshape_layer.commitChanges()

def clear_linecode_layer():
    linecode_layer.startEditing()
    linecode_layer.dataProvider().truncate()
    linecode_layer.commitChanges()

def clear_linegeometry_layer():
    linegeometry_layer.startEditing()
    linegeometry_layer.dataProvider().truncate()
    linegeometry_layer.commitChanges()

def clear_linespacing_layer():
    linespacing_layer.startEditing()
    linespacing_layer.dataProvider().truncate()
    linespacing_layer.commitChanges()

def clear_wiredata_layer():
    wiredata_layer.startEditing()
    wiredata_layer.dataProvider().truncate()
    wiredata_layer.commitChanges()

def clear_node_layer():
    node_layer.startEditing()
    node_layer.dataProvider().truncate()
    node_layer.commitChanges()

def clear_line_layer():
    line_layer.startEditing()
    line_layer.dataProvider().truncate()
    line_layer.commitChanges()

def clear_generator_layer():
    generator_layer.startEditing()
    generator_layer.dataProvider().truncate()
    generator_layer.commitChanges()

def clear_pv_system_layer():
    pv_system_layer.startEditing()
    pv_system_layer.dataProvider().truncate()
    pv_system_layer.commitChanges()

def clear_load_layer():
    load_layer.startEditing()
    load_layer.dataProvider().truncate()
    load_layer.commitChanges()

def clear_capacitor_layer():
    capacitor_layer.startEditing()
    capacitor_layer.dataProvider().truncate()
    capacitor_layer.commitChanges()

def clear_switch_layer():
    switch_layer.startEditing()
    switch_layer.dataProvider().truncate()
    switch_layer.commitChanges()

def clear_fuse_layer():
    if not fuse_layer:
        return
    fuse_layer.startEditing()
    fuse_layer.dataProvider().truncate()
    fuse_layer.commitChanges()

def clear_recloser_layer():
    if not recloser_layer:
        return
    recloser_layer.startEditing()
    recloser_layer.dataProvider().truncate()
    recloser_layer.commitChanges()

def clear_relay_layer():
    if not relay_layer:
        return
    relay_layer.startEditing()
    relay_layer.dataProvider().truncate()
    relay_layer.commitChanges()

def clear_transformer_layer():
    transformer_layer.startEditing()
    transformer_layer.dataProvider().truncate()
    transformer_layer.commitChanges()

def clear_et_layer():
    et_layer.startEditing()
    et_layer.dataProvider().truncate()
    et_layer.commitChanges()

def clear_xycurve_layer():
    xycurve_layers = QgsProject.instance().mapLayersByName("xycurve")
    if xycurve_layers:
        xycurve_layer = xycurve_layers[0]
        xycurve_layer.startEditing()
        xycurve_layer.deleteFeatures([f.id() for f in xycurve_layer.getFeatures()])
        xycurve_layer.commitChanges()

def clear_tshape_layer():
    tshape_layers = QgsProject.instance().mapLayersByName("tshape")
    if tshape_layers:
        tshape_layer = tshape_layers[0]
        tshape_layer.startEditing()
        tshape_layer.deleteFeatures([f.id() for f in tshape_layer.getFeatures()])
        tshape_layer.commitChanges()


def zoom_to_nodes():
    layer = QgsProject.instance().mapLayersByName("nodos")[0]
    canvas = iface.mapCanvas()
    canvas.setExtent(layer.extent())
    canvas.refresh()


def reduce_network():
    # Start editing the layers
    print("Starting network reduction...")
    node_layer.startEditing()
    line_layer.startEditing()
    
    # Step 1: Identify connections of nodes
    node_connections = {}
    for line in line_layer.getFeatures():
        start_node = line['start_node']
        end_node = line['end_node']
        if start_node not in node_connections:
            node_connections[start_node] = []
        if end_node not in node_connections:
            node_connections[end_node] = []
        node_connections[start_node].append(line)
        node_connections[end_node].append(line)    
    print(f"Identified {len(node_connections)} nodes with connections.")

    # Define layers for other elements associated with nodes
    associated_layers = [
        generator_layer,
        pv_system_layer,
        load_layer,
        capacitor_layer,
        et_layer
    ]    
    # Define special layers that use "wdg1_node" and "wdg2_node" for node linkage
    special_layers = {
        transformer_layer: ["wdg1_node", "wdg2_node"]
    }

    nodes_processed = 0
    nodes_eliminated = 0    

    # Step 2: Process each node to determine if it can be eliminated
    for node_id, lines in node_connections.items():

        nodes_processed += 1    

        # Condition 1: Node must connect exactly two lines
        if len(lines) != 2:
            print(f"Node {node_id} skipped - not exactly 2 connections (has {len(lines)})")
            continue
        line1, line2 = lines    

        # Condition 2a: Lines must have the same 'r1' attribute
        if line1['r1'] != line2['r1']:
            print(f"Node {node_id} skipped - connected lines have different 'r1' values ({line1['r1']} vs {line2['r1']}).")
            continue

        # Condition 2: Check if node is associated with any element from specified layers
        associated_with_elements = False
        associated_elements_details = []

        # Check association in regular layers
        for layer in associated_layers:
            features = layer.getFeatures(QgsFeatureRequest(QgsExpression(f'\"start_node\"=\'{node_id}\' OR \"end_node\"=\'{node_id}\'')))
            if any(features):
                associated_with_elements = True
                associated_elements_details.append(layer.name())  

        # Check association in special layers
        for layer, link_fields in special_layers.items():
            for link_field in link_fields:
                features = layer.getFeatures(QgsFeatureRequest(QgsExpression(f'\"{link_field}\"=\'{node_id}\'')))
                if any(features):
                    associated_with_elements = True
                    associated_elements_details.append(f"{layer.name()} ({link_field})")
        if associated_with_elements:
            print(f"Node {node_id} skipped - associated with electrical elements in layers: {', '.join(associated_elements_details)}")
            continue
           
        # Condition 3: Check if either of the lines contain switching/protection devices
        apparatus_layers = [layer for layer in (switch_layer, fuse_layer, recloser_layer, relay_layer) if layer]
        has_switch = any(
            _apparatus_references_line(apparatus, line1['id']) or _apparatus_references_line(apparatus, line2['id'])
            for layer in apparatus_layers
            for apparatus in layer.getFeatures()
        )
        if has_switch:
            print(f"Node {node_id} skipped - associated lines have switching/protection devices.")
            continue
        
        # Step 3: Merge lines and remove the node
        start_node = line1['start_node'] if line1['start_node'] != node_id else line1['end_node']
        end_node = line2['start_node'] if line2['start_node'] != node_id else line2['end_node']
        
        # Find the start and end node features
        start_node_feature = find_node_by_uuid(node_layer, start_node)
        end_node_feature = find_node_by_uuid(node_layer, end_node)
        
        if start_node_feature and end_node_feature:
            print(f"Node {node_id} will be removed - merging lines.")
            # Create new line feature that merges the two lines
            new_line = QgsFeature(line_layer.fields())
            new_line.setGeometry(QgsGeometry.fromPolylineXY([
                QgsPointXY(start_node_feature.geometry().asPoint()),
                QgsPointXY(end_node_feature.geometry().asPoint())
            ]))
            new_line.setAttributes(line1.attributes())
            new_line['start_node'] = start_node
            new_line['end_node'] = end_node
            new_line['length'] = float(line1['length']) + float(line2['length'])
            
            # Add new line and remove old lines
            line_layer.addFeature(new_line)
            line_layer.deleteFeature(line1.id())
            line_layer.deleteFeature(line2.id())
            
            # Remove the node
            node_layer.deleteFeature(find_node_by_uuid(node_layer, node_id).id())
            nodes_eliminated += 1
        else:
            print(f"Error: Could not find start or end node features for node {node_id}.")
    
    # Commit changes to layers
    node_layer.commitChanges()
    line_layer.commitChanges()
    
    print(f"Network reduction completed. Nodes processed: {nodes_processed}, Nodes eliminated: {nodes_eliminated}")




# *************INICIO DEL PROGRAMA PRINCIPAL *********************
# Obtener la capa de nodos y la capa de líneas del proyecto
node_layer_name = "nodos"
line_layer_name = "lineas"
generator_layer_name = "generadores"
pv_system_layer_name = "sistemas_fotovoltaicos"
load_layer_name = "cargas"
capacitor_layer_name = "capacitores"
switch_layer_name = "interruptores"
fuse_layer_name = "fusibles"
recloser_layer_name = "reconectadores"
relay_layer_name = "reles"
transformer_layer_name = "transformadores"
et_layer_name = "estacion_transformadora"
linecode_layer_name = "linecode"
linegeometry_layer_name = "linegeometry"
linespacing_layer_name = "linespacing"
wiredata_layer_name = "wiredata"
loadshape_layer_name = "loadshape"
settings_layer_name = "settings"
xfmrcode_layer_name = "xfmrcode"


node_layer = QgsProject.instance().mapLayersByName(node_layer_name)[0]
line_layer = QgsProject.instance().mapLayersByName(line_layer_name)[0]
generator_layer = QgsProject.instance().mapLayersByName(generator_layer_name)[0]
pv_system_layer = QgsProject.instance().mapLayersByName(pv_system_layer_name)[0]
load_layer = QgsProject.instance().mapLayersByName(load_layer_name)[0]
capacitor_layer = QgsProject.instance().mapLayersByName(capacitor_layer_name)[0]
switch_layer = QgsProject.instance().mapLayersByName(switch_layer_name)[0]
fuse_layers = QgsProject.instance().mapLayersByName(fuse_layer_name)
fuse_layer = fuse_layers[0] if fuse_layers else None
recloser_layers = QgsProject.instance().mapLayersByName(recloser_layer_name)
recloser_layer = recloser_layers[0] if recloser_layers else None
relay_layers = QgsProject.instance().mapLayersByName(relay_layer_name)
relay_layer = relay_layers[0] if relay_layers else None
transformer_layer = QgsProject.instance().mapLayersByName(transformer_layer_name)[0]
et_layer = QgsProject.instance().mapLayersByName(et_layer_name)[0]
linecode_layer = QgsProject.instance().mapLayersByName(linecode_layer_name)[0]
linegeometry_layer = QgsProject.instance().mapLayersByName(linegeometry_layer_name)[0]
linespacing_layer = QgsProject.instance().mapLayersByName(linespacing_layer_name)[0]
wiredata_layer = QgsProject.instance().mapLayersByName(wiredata_layer_name)[0]
loadshape_layer = QgsProject.instance().mapLayersByName(loadshape_layer_name)[0]
settings_layer = QgsProject.instance().mapLayersByName(settings_layer_name)[0]
xfmrcode_layer = QgsProject.instance().mapLayersByName(xfmrcode_layer_name)[0]



# Crear una instancia de la herramienta personalizada
custom_map_tool = CustomMapTool(iface.mapCanvas(), node_layer, line_layer, generator_layer, pv_system_layer, load_layer, switch_layer, transformer_layer, et_layer, capacitor_layer, fuse_layer, recloser_layer, relay_layer)
iface.mapCanvas().setMapTool(custom_map_tool)

# Crear una instancia de la clase y mostrar la caja de herramientas
custom_toolbar_panel = CustomToolbarPanel(custom_map_tool, node_layer, line_layer, generator_layer,pv_system_layer, load_layer, switch_layer, transformer_layer, et_layer, capacitor_layer, fuse_layer, recloser_layer, relay_layer)
custom_toolbar_panel.init_panel()

# Agregar la caja de herramientas a la barra de herramientas principal
iface.addToolBar(custom_toolbar_panel.toolbox)






