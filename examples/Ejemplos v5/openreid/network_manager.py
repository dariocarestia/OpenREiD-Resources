# -*- coding: utf-8 -*-
"""
OpenREiD – Shim para integrar gestión de documentos (.reid) con la lógica existente
v4 (simple y efectiva)
===============================================
- Botón único "Gestión de Redes" (Nueva/Abrir/Guardar/Guardar como) **una sola vez**.
- Al abrir/crear una red, se desempaqueta en AppDataLocation/OpenREiD/temp y se abre el proyecto .qgz interno.
- Antes de crear la UI de edición, se elimina CUALQUIER barra de herramientas previa
  de OpenREiD (heurística por nombres de botones), evitando duplicados entre cambios de red.
- Carga dinámica de TU openreid_editor.py y construcción de CustomMapTool + CustomToolbarPanel.
"""

import os
import shutil
import zipfile
import time
import stat
from pathlib import Path
from typing import Optional, Tuple, Set
from zipfile import ZipFile, BadZipFile
from datetime import datetime
import json

from PyQt5.QtCore import QStandardPaths, QSize
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import (
    QAction, QFileDialog, QMessageBox, QMenu, QToolBar, QToolButton,
    QApplication, QDialog, QVBoxLayout, QFormLayout, QLineEdit, QPushButton,
    QHBoxLayout, QDialogButtonBox, QWidget
)

from qgis.core import QgsProject, Qgis, QgsVectorLayer, QgsMessageLog
from qgis.utils import iface
from qgis.PyQt.QtWidgets import QSizePolicy
from qgis.PyQt.QtCore import QTimer


# --- Control de esquema de red (.reid) ---
CURRENT_SCHEMA_VERSION = "5"         # subir SOLO cuando cambie la estructura de capas/atributos
MIN_COMPAT_SCHEMA = {"5"}            # esquemas que esta versión puede abrir
PLUGIN_VERSION = "1.2.0"             # opcional/estético en el manifiesto
MANIFEST_NAME = "openreid.json"      # nombre del manifiesto dentro del .reid

# ====== OpenREiD: EditorSession (control liviano de UI) ======
class EditorSession:
    def __init__(self):
        self.logic = None
        self.map_tool = None
        self.panel = None

    def destroy_ui(self):
        # Desactivar map tool si está activa
        try:
            canvas = iface.mapCanvas()
            if self.map_tool and canvas.mapTool() == self.map_tool:
                canvas.unsetMapTool(self.map_tool)
        except Exception:
            pass
        # Quitar capa temporal si la tool la expone
        try:
            if self.map_tool and hasattr(self.map_tool, "removeTempLineLayer"):
                self.map_tool.removeTempLineLayer()
        except Exception:
            pass
        # Cerrar panel si lo expone
        try:
            if self.panel and hasattr(self.panel, "close"):
                self.panel.close()
        except Exception:
            pass

        # Eliminar cualquier barra de herramientas de edición OpenREiD que hubiera quedado viva
        _purge_old_edit_toolbars()

        self.logic = None
        self.map_tool = None
        self.panel = None

    def build_ui(self):
        self.destroy_ui()
        self.logic, self.map_tool, self.panel = _build_ui_once()
        return bool(self.panel)

# Singleton de sesión
SESSION = EditorSession()


# -----------------------------------------------------------------------------------------
# Rutas del plugin y datos
# -----------------------------------------------------------------------------------------
def plugin_root() -> Path:
    return Path(__file__).resolve().parent

def icons_dir() -> Path:
    return plugin_root() / "resources" / "iconos"

def templates_dir() -> Path:
    return plugin_root() / "templates"

def appdata_root() -> Path:
    base = Path(QStandardPaths.writableLocation(QStandardPaths.AppDataLocation))
    root = base / "OpenREiD"
    root.mkdir(parents=True, exist_ok=True)
    return root

def temp_dir() -> Path:
    d = appdata_root() / "temp"
    # Solo asegura existencia; NO borrar aquí (unzip_to se ocupa de limpiar cuando corresponde)
    d.mkdir(parents=True, exist_ok=True)
    return d

def qicon(name: str) -> QIcon:
    p = icons_dir() / name
    return QIcon(str(p)) if p.exists() else QIcon()

# -----------------------------------------------------------------------------------------
# Utilidades zip
# -----------------------------------------------------------------------------------------
# --- begin: robust delete helper ---
from pathlib import Path

def _robust_rmtree(path: Path, retries: int = 5, delay: float = 0.2):
    if not path or not Path(path).exists():
        return
    last_err = None
    for _ in range(retries):
        try:
            def _onerror(func, p, exc_info):
                try:
                    os.chmod(p, stat.S_IWRITE)
                except Exception:
                    pass
                try:
                    func(p)
                except Exception:
                    pass
            shutil.rmtree(str(path), onerror=_onerror)
            return
        except Exception as e:
            last_err = e
            time.sleep(delay)
    # Intento final sin silenciar
    if last_err:
        shutil.rmtree(str(path))  # deja propagar excepción si falla
# --- end: robust delete helper ---
def unzip_to(zip_path: Path, dest_dir: Path):
    if dest_dir.exists():
        _robust_rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(zip_path), "r") as zf:
        zf.extractall(str(dest_dir))

def zip_dir(src_dir: Path, dst_zip_path: Path) -> Path:
    dst = Path(dst_zip_path)
    if dst.suffix.lower() != ".reid":
        dst = dst.with_suffix(".reid")
    if dst.exists():
        dst.unlink()
    with zipfile.ZipFile(str(dst), "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(str(src_dir)):
            for f in files:
                full = Path(root) / f
                rel = full.relative_to(src_dir)
                zf.write(str(full), arcname=str(rel))
    return dst

# -----------------------------------------------------------------------------------------
# Manifiesto de esquema (.reid)
# -----------------------------------------------------------------------------------------
def _write_manifest_json(tmp_dir: Path) -> None:
    """
    Escribe el manifiesto openreid.json en tmp_dir con la versión de esquema actual.
    Debe llamarse SIEMPRE antes de comprimir la red a .reid.
    """
    man = {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "created_with": f"OpenREiD {PLUGIN_VERSION}",
        "created_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }
    (tmp_dir / MANIFEST_NAME).write_text(
        json.dumps(man, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

def _read_manifest_from_reid(reid_path: Path) -> dict | None:
    """
    Lee el manifiesto desde el .reid SIN descomprimir.
    Devuelve dict o None si falta o el zip está dañado.
    """
    try:
        with ZipFile(reid_path, "r") as z:
            with z.open(MANIFEST_NAME) as f:
                return json.loads(f.read().decode("utf-8"))
    except (KeyError, BadZipFile, json.JSONDecodeError):
        return None

def _is_schema_compatible(man: dict | None) -> bool:
    """
    True si el manifiesto existe y el schema_version es compatible.
    """
    if not man:
        return False
    v = str(man.get("schema_version", "")).strip()
    return v in MIN_COMPAT_SCHEMA

# -----------------------------------------------------------------------------------------
# Comprobación mínima de capas
# -----------------------------------------------------------------------------------------
ESSENTIAL_LAYERS = ["nodos", "lineas"]

def layers_ready() -> bool:
    pj = QgsProject.instance()
    return all(pj.mapLayersByName(n) for n in ESSENTIAL_LAYERS)

# -----------------------------------------------------------------------------------------
# Heurística para detectar y quitar toolbars de edición de OpenREiD (evita duplicados)
# -----------------------------------------------------------------------------------------
# Nombres oficiales del toolbar de edición (primera línea de defensa)
_EDIT_TOOLBAR_OBJECTNAMES: Set[str] = {"OpenREiD_EditToolbar"}

# Objetos de botones que tu panel crea (según openreid_editor.py); pueden ampliarse.
_OPENREID_BUTTON_OBJECTS: Set[str] = {
    # edición
    "nodo", "linea", "transformador", "carga", "capacitor", "interruptor",
    "generador", "sistema_fotovoltaico", "estacion_transformadora",
    # utilidades conocidas del panel
    "importar", "exportar", "calcular", "visualizar", "borrar", "seleccionar",
}

def _is_openreid_edit_toolbar(tb: QToolBar) -> bool:
    """
    Devuelve True si el toolbar es (o parece ser) el de edición de OpenREiD.
    1) Regla fuerte por objectName (match exacto o comienza con 'OpenREiD_Edit')
    2) Fallback heurístico por botones/tooltip (lógica existente)
    """
    try:
        # --- 1) Chequeo directo por objectName (rápido y seguro)
        name = (tb.objectName() or "")
        if name in _EDIT_TOOLBAR_OBJECTNAMES:
            return True
        lower = name.lower()
        if lower.startswith("openreid_edit"):
            return True

        # --- 2) Fallback heurístico (lógica existente)
        btns = tb.findChildren(QToolButton)
        hits = 0
        for b in btns:
            obj = (b.objectName() or "").lower()
            if obj in _OPENREID_BUTTON_OBJECTS:
                hits += 1
            tip = (b.toolTip() or "").lower()
            if any(key in tip for key in ("nodo", "línea", "linea", "transformador", "carga")):
                hits += 1
        return hits >= 3  # umbral prudente
    except Exception:
        return False


def _purge_old_edit_toolbars():
    """Quita cualquier toolbar de edición OpenREiD remanente, excepto el toolbar de Gestión de Redes."""
    mw = iface.mainWindow()
    for tb in mw.findChildren(QToolBar):
        try:
            if tb.objectName() == "OpenREiD_DocToolbar":
                continue
            if _is_openreid_edit_toolbar(tb):
                mw.removeToolBar(tb)
                tb.deleteLater()
        except Exception:
            pass

# -----------------------------------------------------------------------------------------
# Gestor de documentos
# -----------------------------------------------------------------------------------------
class DocumentManager:
    def __init__(self, on_project_ready_callback):
        self.last_save_path: Optional[Path] = None
        self.on_project_ready = on_project_ready_callback
        # Estado de modificaciones no guardadas
        self._dirty: bool = False

    def _find_project_qgz(self) -> Optional[Path]:
        projects = sorted(temp_dir().glob("*.qgz"), key=lambda p: p.name.lower())
        if not projects:
            return None
        if self.last_save_path:
            expected = self.last_save_path.with_suffix(".qgz").name.lower()
            for project in projects:
                if project.name.lower() == expected:
                    return project
        return projects[0]

    def _current_network_stem(self) -> str:
        if self.last_save_path:
            return self.last_save_path.stem or "Red1"
        project_qgz = self._find_project_qgz()
        if project_qgz:
            return project_qgz.stem or "Red1"
        return "Red1"

    def _normalize_project_qgz_name(self, stem: str) -> Optional[Path]:
        safe_stem = (stem or "Red1").strip() or "Red1"
        target = temp_dir() / f"{safe_stem}.qgz"
        current = self._find_project_qgz()
        if current is None:
            return None
        try:
            if current.resolve() != target.resolve():
                if target.exists():
                    target.unlink()
                current.rename(target)
            for project in temp_dir().glob("*.qgz"):
                try:
                    if project.resolve() != target.resolve():
                        project.unlink()
                except Exception:
                    pass
            return target
        except Exception:
            return current

    # ----- Dirty state API -----
    def is_dirty(self) -> bool:
        return bool(self._dirty)

    def mark_dirty(self):
        self._dirty = True

    def clear_dirty(self):
        self._dirty = False

    def _update_actions_state(self):
        """Actualiza el estado de las acciones del menú según si hay red abierta."""
        global _DOC_TB
        if _DOC_TB and hasattr(_DOC_TB, '_actions'):
            has_network = self.has_open_network()
            for action in _DOC_TB._actions.values():
                action.setEnabled(has_network)

    # ----- Estado de red abierta -----
    def has_open_network(self) -> bool:
        try:
            # Consideramos que hay red si hay capas cargadas en el proyecto
            return bool(QgsProject.instance().mapLayers())
        except Exception:
            return False

    def new_network(self):
        tpl = templates_dir() / "template.reid"
        if not tpl.exists():
            QMessageBox.warning(iface.mainWindow(), "OpenREiD",
                                "No se encontró templates/template.reid dentro del plugin.")
            return
        # Liberar UI y proyecto ANTES de tocar el temp (evita locks sobre archivos en Windows)
        try:
            SESSION.destroy_ui()
        except Exception:
            pass
        try:
            QgsProject.instance().clear()
        except Exception:
            pass

        # Limpieza proactiva del temp (por si quedó basura de sesiones previas)
        try:
            td = temp_dir()
            if td.exists():
                _robust_rmtree(td)
        except Exception:
            pass

        # Ahora sí, descomprimir la nueva red al temp
        unzip_to(tpl, temp_dir())
        self.last_save_path = None
        self._open_temp_project()
        iface.messageBar().pushMessage("OpenREiD",
            "Nueva red creada desde plantilla.", level=Qgis.Info, duration=2)

    def open_network(self):
        options = QFileDialog.Options()
        options |= QFileDialog.ReadOnly
        path, _ = QFileDialog.getOpenFileName(None, "Abrir red OpenREiD", "", "Red OpenREiD (*.reid)", options=options)

        if not path:
            return
        reid_path = Path(path)
        man = _read_manifest_from_reid(reid_path)
        if not _is_schema_compatible(man):
            QMessageBox.warning(
                iface.mainWindow() if iface else None,
                "OpenREiD",
                "La red seleccionada no es compatible con esta versión de OpenREiD (esquema de datos distinto o manifiesto ausente). Para evitar errores, no se abrirá."
            )
            return

        # Liberar UI y proyecto ANTES de tocar el temp (evita locks sobre archivos en Windows)
        try:
            SESSION.destroy_ui()
        except Exception:
            pass
        try:
            QgsProject.instance().clear()
        except Exception:
            pass

        # Limpieza proactiva del temp (por si quedó basura de sesiones previas)
        try:
            td = temp_dir()
            if td.exists():
                _robust_rmtree(td)
        except Exception:
            pass

        # Compatible: recién ahora descomprimir y abrir proyecto temporal
        unzip_to(reid_path, temp_dir())
        self.last_save_path = reid_path
        self._open_temp_project(zoom_to_node_extent=True)
        iface.messageBar().pushMessage("OpenREiD",
            f"Abriste: {reid_path.name}", level=Qgis.Info, duration=2)

    def save_network(self):
        if self.last_save_path is None:
            self.save_as_network()
            return
        # NUEVO: persistir proyecto y ediciones en temp
        if not self._flush_project_to_temp(self.last_save_path.stem):
            return
        try:
            # Escribir manifiesto antes de comprimir
            _write_manifest_json(temp_dir())
            out = zip_dir(temp_dir(), self.last_save_path)
            iface.messageBar().pushMessage("OpenREiD",
                f"Guardado: {out.name}", level=Qgis.Success, duration=5)
            self.clear_dirty()
        except Exception as e:
            QMessageBox.critical(iface.mainWindow(), "OpenREiD - Guardar", str(e))

    def save_as_network(self):
        options = QFileDialog.Options()
        options |= QFileDialog.ReadOnly
        default_path = str(Path.home() / f"{self._current_network_stem()}.reid")
        if self.last_save_path:
            default_path = str(self.last_save_path.parent / f"{self.last_save_path.stem}.reid")
        path, _ = QFileDialog.getSaveFileName(None, "Guardar red como…", default_path, "Red OpenREiD (*.reid)", options=options)

        if not path:
            return
        target_path = Path(path)
        if target_path.suffix.lower() != ".reid":
            target_path = target_path.with_suffix(".reid")
        # NUEVO: persistir proyecto y ediciones en temp
        if not self._flush_project_to_temp(target_path.stem):
            return
        try:
            # Escribir manifiesto antes de comprimir
            _write_manifest_json(temp_dir())
            out = zip_dir(temp_dir(), target_path)
            self.last_save_path = out
            iface.messageBar().pushMessage("OpenREiD",
                f"Guardado como: {out.name}", level=Qgis.Success, duration=5)
            self.clear_dirty()
        except Exception as e:
            QMessageBox.critical(iface.mainWindow(), "OpenREiD - Guardar como", str(e))

    def close_current_network(self, parent=None) -> bool:
        """ Cierra la red actual con confirmación si hay cambios.
        Retorna True si se cerró (guardando o descartando), False si el usuario canceló.
        """
        if not self.has_open_network():
            # Nada abierto: considerar como cerrado exitoso
            return True

        # Confirmación si hay cambios
        if self.is_dirty():
            box = QMessageBox(parent or iface.mainWindow())
            box.setWindowTitle("OpenREiD")
            box.setText("Hay cambios sin guardar. ¿Qué deseas hacer?")
            btn_save    = box.addButton("Guardar", QMessageBox.AcceptRole)
            btn_discard = box.addButton("Descartar", QMessageBox.DestructiveRole)
            btn_cancel  = box.addButton("Cancelar", QMessageBox.RejectRole)
            box.setIcon(QMessageBox.Warning)
            # (opcional) fijar por defecto "Guardar"
            try:
                box.setDefaultButton(btn_save)
            except Exception:
                pass
            box.exec_()

            clicked = box.clickedButton()
            if clicked == btn_cancel:
                return False
            if clicked == btn_save:
                # Si nunca se guardó, save_network llamará internamente a save_as_network()
                self.save_network()
            # Si es "Descartar", continuar sin guardar
            
        # Limpieza de UI/estado/proyecto
        try:
            SESSION.destroy_ui()
        except Exception:
            pass
        try:
            QgsProject.instance().clear()
        except Exception:
            pass

        self.last_save_path = None
        self.clear_dirty()

        # Actualizar estado de acciones
        self._update_actions_state()

        try:
            iface.messageBar().pushMessage("OpenREiD", "Red cerrada", level=Qgis.Info, duration=2)
        except Exception:
            pass
        return True

    def import_external_layer(self):
        """Importa una capa externa (shapefile) al proyecto actual."""
        # 1) Selector de archivo (mismo estilo que "Abrir red")
        options = QFileDialog.Options()
        options |= QFileDialog.ReadOnly
        shp_path, _ = QFileDialog.getOpenFileName(
            iface.mainWindow(),
            "Seleccionar Shapefile",
            "",  # ruta inicial
            "Shapefile (*.shp);;Todos los archivos (*)",
            options=options
        )
        if not shp_path:
            return

        # 2) Cargar temporalmente para validar
        base_name = os.path.splitext(os.path.basename(shp_path))[0]
        tmp_layer = QgsVectorLayer(shp_path, base_name, "ogr")
        if not tmp_layer or not tmp_layer.isValid():
            self._warn("No fue posible cargar la capa seleccionada.")
            return

        # 3) Validar CRS
        crs_ok = (tmp_layer.crs().authid() == "EPSG:4326")
        if not crs_ok:
            self._warn("La capa no está en EPSG:4326 (WGS84). No se importará.")
            return

        # 4) Copiar familia de archivos a carpeta temp del proyecto activo
        temp_dir_path = temp_dir()
        if not temp_dir_path or not temp_dir_path.exists():
            self._warn("No se encontró la carpeta de trabajo temporal de la red.")
            return

        src_dir = os.path.dirname(shp_path)
        stem = os.path.splitext(os.path.basename(shp_path))[0]
        exts = ["shp", "shx", "dbf", "prj", "cpg", "qpj"]

        for ext in exts:
            src = os.path.join(src_dir, f"{stem}.{ext}")
            if os.path.isfile(src):
                dst = temp_dir_path / f"{stem}.{ext}"
                try:
                    shutil.copy2(src, str(dst))  # sobrescribe si existe
                except Exception as e:
                    self._warn(f"No se pudo copiar {stem}.{ext}: {e}")
                    return

        # 5) Agregar la capa desde la copia en temp
        copied_shp = temp_dir_path / f"{stem}.shp"

        # Resolver colisión de nombres en el proyecto
        layer_name = stem
        existing_names = {lyr.name() for lyr in QgsProject.instance().mapLayers().values()}
        if layer_name in existing_names:
            i = 2
            while f"{stem} ({i})" in existing_names:
                i += 1
            layer_name = f"{stem} ({i})"

        final_layer = QgsVectorLayer(str(copied_shp), layer_name, "ogr")
        if not final_layer or not final_layer.isValid():
            self._warn("Se copió la capa pero no fue posible agregarla al proyecto.")
            return

        pj = QgsProject.instance()

        # Asegurar grupo INFO debajo de LIBRERÍAS
        info_group = self._ensure_info_group()

        # Agregar la capa SIN colocarla en la leyenda aún
        pj.addMapLayer(final_layer, False)

        # Insertarla dentro de INFO (arriba del grupo)
        info_group.insertLayer(0, final_layer)

        self._info("Capa importada y agregada al grupo INFO.")
        self.mark_dirty()  # Marcar como modificado

    def export_cim100(self):
        """Exporta la red activa a CIM100 usando OpenDSS."""
        if not self.has_open_network():
            self._warn("No hay una red activa para exportar.")
            return

        # Defaults del formulario
        default_dir = str(Path.home())
        default_name = "red"
        if self.last_save_path:
            try:
                default_dir = str(self.last_save_path.parent)
                default_name = self.last_save_path.stem or default_name
            except Exception:
                pass

        dialog = QDialog(iface.mainWindow())
        dialog.setWindowTitle("Exportar CIM100")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()

        path_edit = QLineEdit(default_dir)
        path_btn = QPushButton("Explorar…")
        path_row = QHBoxLayout()
        path_row.addWidget(path_edit)
        path_row.addWidget(path_btn)
        path_container = QWidget()
        path_container.setLayout(path_row)
        form.addRow("Ruta:", path_container)

        name_edit = QLineEdit(default_name)
        form.addRow("Nombre de la red (archivo):", name_edit)

        subgeo_edit = QLineEdit("subregion")
        geo_edit = QLineEdit("region")
        substation_edit = QLineEdit("subname")
        form.addRow("Sub Región (subgeo):", subgeo_edit)
        form.addRow("Región (geo):", geo_edit)
        form.addRow("Subestación (substation):", substation_edit)

        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Exportar")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancelar")
        layout.addWidget(buttons)

        def _pick_dir():
            options = QFileDialog.Options()
            options |= QFileDialog.ReadOnly
            picked = QFileDialog.getExistingDirectory(
                iface.mainWindow(),
                "Seleccionar carpeta destino para CIM100",
                path_edit.text().strip() or default_dir,
                options=options,
            )
            if picked:
                path_edit.setText(picked)

        path_btn.clicked.connect(_pick_dir)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)

        if dialog.exec_() != QDialog.Accepted:
            return

        output_dir = (path_edit.text() or "").strip()
        network_name = (name_edit.text() or "").strip()
        subgeo = (subgeo_edit.text() or "subregion").strip() or "subregion"
        geo = (geo_edit.text() or "region").strip() or "region"
        substation = (substation_edit.text() or "subname").strip() or "subname"

        if not output_dir:
            self._warn("Debe seleccionar una ruta de salida.")
            return
        if not network_name:
            self._warn("Debe ingresar un nombre de archivo para la red.")
            return

        output_path = Path(output_dir) / f"{network_name}.xml"

        # Cargar módulo de lógica ya inicializado por la sesión
        logic = SESSION.logic
        if logic is None:
            self._warn("No se encontró la lógica de OpenREiD cargada. Abra o cree una red nuevamente.")
            return

        pj = QgsProject.instance()

        def _layer(name: str):
            layers = pj.mapLayersByName(name)
            return layers[0] if layers else None

        node = _layer("nodos")
        line = _layer("lineas")
        gen = _layer("generadores")
        pv = _layer("sistemas_fotovoltaicos")
        load = _layer("cargas")
        sw = _layer("interruptores")
        trafo = _layer("transformadores")
        et = _layer("estacion_transformadora")
        cap = _layer("capacitores")

        required = [node, line, gen, pv, load, sw, trafo, et, cap]
        if any(x is None for x in required):
            self._warn("Faltan capas de la red para exportar CIM100.")
            return

        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)

            # Exportar DSS al temporal de la red y compilar
            export_tmp = temp_dir() / "cim100-export-dss"
            if export_tmp.exists():
                _robust_rmtree(export_tmp)
            export_tmp.mkdir(parents=True, exist_ok=True)

            logic.export_dss_location(str(export_tmp), node, line, trafo, gen, pv, et, load, sw, cap)
            logic._convert_dss_points_to_xyarrays(str(export_tmp))

            master_dss_path = export_tmp / "Master.dss"
            if not master_dss_path.exists():
                self._warn("No se pudo generar Master.dss para la exportación CIM100.")
                return

            dss_instance = logic.DSS(str(master_dss_path))
            dss_instance.compilar_DSS()
            dss_instance.exportar_CIM100(
                substation=substation,
                geo=geo,
                subgeo=subgeo,
                output_xml_path=str(output_path),
            )

            self._info(f"Exportación CIM100 completada: {output_path}")
        except Exception as e:
            self._warn(f"Error al exportar CIM100: {e}")

    def _warn(self, msg: str):
        """Muestra un mensaje de advertencia."""
        try:
            iface.messageBar().pushWarning("OpenREiD", msg)
        except Exception:
            QMessageBox.warning(iface.mainWindow(), "OpenREiD", msg)

    def _info(self, msg: str):
        """Muestra un mensaje informativo."""
        try:
            iface.messageBar().pushInfo("OpenREiD", msg)
        except Exception:
            QMessageBox.information(iface.mainWindow(), "OpenREiD", msg)

    def _flush_project_to_temp(self, project_stem: Optional[str] = None) -> bool:
        """Confirma ediciones pendientes y guarda el proyecto .qgz interno antes de zippear."""
        pj = QgsProject.instance()
        # 1) Confirmar ediciones pendientes en capas vectoriales
        try:
            for lyr in pj.mapLayers().values():
                try:
                    if isinstance(lyr, QgsVectorLayer) and getattr(lyr, "isEditable", lambda: False)():
                        if not lyr.commitChanges():
                            # Si falla, intentar revertir y abortar
                            try:
                                lyr.rollBack()
                            except Exception:
                                pass
                            self._warn(f"No se pudieron confirmar cambios en la capa '{lyr.name()}'.")
                            return False
                except Exception as e:
                    self._warn(f"Error al confirmar la capa '{getattr(lyr, 'name', lambda:'?')()}': {e}")
                    return False
        except Exception:
            # No abortar por un error global inesperado, pero informar
            self._warn("Error al procesar capas para confirmar ediciones.")
            return False

        # 2) Guardar el proyecto en temp/<nombre_red>.qgz
        try:
            stem = (project_stem or self._current_network_stem() or "Red1").strip() or "Red1"
            qgz = temp_dir() / f"{stem}.qgz"
            previous_file_name = pj.fileName()
            pj.setFileName(str(qgz))
            ok = pj.write()
            if not ok:
                try:
                    pj.setFileName(previous_file_name)
                except Exception:
                    pass
                self._warn("No se pudo guardar el proyecto QGIS interno antes de empaquetar.")
                return False
            for project in temp_dir().glob("*.qgz"):
                try:
                    if project.resolve() != qgz.resolve():
                        project.unlink()
                except Exception:
                    pass
        except Exception as e:
            self._warn(f"Excepción al guardar el proyecto QGIS interno: {e}")
            return False

        return True

    def _ensure_info_group(self):
        """
        Asegura que exista un grupo 'INFO' ubicándolo debajo de 'LIBRERÍAS'.
        - Si 'LIBRERÍAS' existe, crea 'INFO' inmediatamente después en el root.
        - Si no existe 'LIBRERÍAS', crea 'INFO' al final del root.
        Devuelve el QgsLayerTreeGroup de 'INFO'.
        """
        pj = QgsProject.instance()
        root = pj.layerTreeRoot()

        lib = root.findGroup("LIBRERÍAS")
        info = root.findGroup("INFO")

        if info is None:
            if lib is not None:
                # Crear 'INFO' inmediatamente debajo de 'LIBRERÍAS'
                try:
                    children = list(root.children())
                    lib_idx = children.index(lib)
                    info = root.insertGroup(lib_idx + 1, "INFO")
                except Exception:
                    # Fallback seguro
                    info = root.addGroup("INFO")
            else:
                # No hay 'LIBRERÍAS': crear 'INFO' al final
                info = root.addGroup("INFO")

        return info

    def _open_temp_project(self, zoom_to_node_extent=False):
        qgz = self._find_project_qgz()
        if qgz is None or not qgz.exists():
            QMessageBox.warning(iface.mainWindow(), "OpenREiD",
                                "No se encontró el proyecto QGIS interno en la carpeta temporal.")
            return
        if self.last_save_path:
            qgz = self._normalize_project_qgz_name(self.last_save_path.stem) or qgz
        canvas = iface.mapCanvas()
        try:
            canvas.freeze(True)
        except Exception:
            pass

        try:
            # Desmontar la UI previa ANTES de cambiar de proyecto
            try:
                SESSION.destroy_ui()
            except Exception:
                pass

            QgsProject.instance().clear()
            ok = QgsProject.instance().read(str(qgz))
            if not ok:
                QMessageBox.critical(iface.mainWindow(), "OpenREiD",
                                     "No se pudo abrir el proyecto QGIS interno.")
                return

            if zoom_to_node_extent:
                _set_extent_to_nodes(refresh=False)

            self.clear_dirty()

            if callable(self.on_project_ready):
                self.on_project_ready()

            # Actualizar estado de acciones
            self._update_actions_state()

            # Conectar señales de edición para marcar dirty
            try:
                self._watch_layers_for_changes()
            except Exception:
                pass

            def refresh_layer_tree():
                tree = iface.layerTreeView()
                for layer in QgsProject.instance().mapLayers().values():
                    layer.triggerRepaint()
                    tree.refreshLayerSymbology(layer.id())

                # Invalida por completo el buffer visual del árbol. Un repaint
                # parcial no alcanza cuando QGIS cambia de proyecto varias veces.
                tree.setUpdatesEnabled(False)
                tree.doItemsLayout()
                tree.setUpdatesEnabled(True)
                QApplication.processEvents()
                tree.viewport().repaint()

            QTimer.singleShot(0, refresh_layer_tree)
        finally:
            try:
                canvas.freeze(False)
                canvas.refresh()
            except Exception:
                pass

    # ----- Helpers privados -----
    def _watch_layers_for_changes(self):
        """Conecta señales relevantes de capas vectoriales a mark_dirty() de forma robusta entre versiones."""
        pj = QgsProject.instance()
        for layer in pj.mapLayers().values():
            try:
                if isinstance(layer, QgsVectorLayer):
                    # Helper que traga cualquier firma (0..n args)
                    def _bind(sig):
                        if sig:
                            try:
                                sig.connect(lambda *a, _self=self: _self.mark_dirty())
                            except Exception:
                                pass

                    # Pre-commit (edición en curso)
                    _bind(getattr(layer, "editingStarted", None))
                    _bind(getattr(layer, "featureAdded", None))
                    _bind(getattr(layer, "featuresAdded", None))  # algunas versiones la tienen
                    _bind(getattr(layer, "featureDeleted", None))
                    _bind(getattr(layer, "geometryChanged", None))
                    _bind(getattr(layer, "attributeValueChanged", None))
                    _bind(getattr(layer, "editingStopped", None))

                    # Post-commit (cambios confirmados) — firmas también varían
                    _bind(getattr(layer, "committedFeaturesAdded", None))
                    _bind(getattr(layer, "committedFeaturesRemoved", None))
                    _bind(getattr(layer, "committedAttributeValuesChanges", None))
                    _bind(getattr(layer, "committedGeometriesChanges", None))
            except Exception:
                # Ignorar capas no vectoriales o ya conectadas
                pass


# -----------------------------------------------------------------------------------------
# Barra mínima de Gestión de Redes
# -----------------------------------------------------------------------------------------
_DOC: Optional[DocumentManager] = None
_DOC_TB: Optional[QToolBar] = None

def _ensure_doc_toolbar() -> QToolBar:
    """Crea el toolbar (una sola vez) con el botón de Gestión de Redes."""
    global _DOC_TB
    if _DOC_TB is not None:
        return _DOC_TB

    tb = QToolBar("OpenREiD")
    tb.setObjectName("OpenREiD_DocToolbar")
    tb.setIconSize(QSize(25, 25))
    iface.addToolBar(tb)

    btn = QToolButton()
    btn.setObjectName("gestion_redes")
    btn.setIcon(qicon("mnu-archivo.png"))
    btn.setIconSize(QSize(25, 25))

    btn.setToolTip("Gestión de Redes (.reid)")
    btn.setPopupMode(QToolButton.InstantPopup)

    menu = QMenu(btn)
    act_new    = QAction("Nueva red", tb)
    act_open   = QAction("Abrir…", tb)
    act_import = QAction("Importar Capa Externa", tb)
    act_export_cim100 = QAction("Exportar CIM100", tb)
    act_save   = QAction("Guardar", tb)
    act_saveas = QAction("Guardar como…", tb)
    act_close  = QAction("Cerrar", tb)
    menu.addAction(act_new)
    menu.addAction(act_open)
    menu.addAction(act_import)
    menu.addAction(act_export_cim100)
    menu.addSeparator()
    menu.addAction(act_save)
    menu.addAction(act_saveas)
    menu.addSeparator()
    menu.addAction(act_close)

    btn.setMenu(menu)
    tb.addWidget(btn)


    # Conectar cuando exista _DOC
    def _connect(dm: 'DocumentManager'):
        act_new.triggered.connect(dm.new_network)
        act_open.triggered.connect(dm.open_network)
        act_import.triggered.connect(dm.import_external_layer)
        act_export_cim100.triggered.connect(dm.export_cim100)
        act_save.triggered.connect(dm.save_network)
        act_saveas.triggered.connect(dm.save_as_network)
        def _on_close():
            closed = dm.close_current_network(iface.mainWindow())
            if not closed:
                return
        act_close.triggered.connect(_on_close)
        
        # Inicialmente deshabilitar acciones que requieren red abierta
        act_import.setEnabled(False)
        act_export_cim100.setEnabled(False)
        act_save.setEnabled(False)
        act_saveas.setEnabled(False)
        act_close.setEnabled(False)

    tb._connect_doc = _connect  # type: ignore[attr-defined]
    tb._actions = {
        'import': act_import,
        'export_cim100': act_export_cim100,
        'save': act_save,
        'saveas': act_saveas,
        'close': act_close
    }
    _DOC_TB = tb
    return tb

# -----------------------------------------------------------------------------------------
# Integración con openreid_editor.py (carga por SourceFileLoader)
# -----------------------------------------------------------------------------------------
def _build_ui_once() -> Tuple[object, object, object]:
    """Importa dinámicamente openreid_editor.py y construye la UI de edición.
    Devuelve (logic, map_tool, panel). Si falla, devuelve (None, None, None).
    """
    pj = QgsProject.instance()
    def layer_named(name: str):
        lst = pj.mapLayersByName(name)
        return lst[0] if lst else None

    node = layer_named("nodos")
    line = layer_named("lineas")
    gen  = layer_named("generadores")
    pv   = layer_named("sistemas_fotovoltaicos")
    load = layer_named("cargas")
    sw   = layer_named("interruptores")
    fuse = layer_named("fusibles")
    recloser = layer_named("reconectadores")
    relay = layer_named("reles")
    trafo= layer_named("transformadores")
    et   = layer_named("estacion_transformadora")
    cap  = layer_named("capacitores")

    if not node or not line:
        QMessageBox.warning(iface.mainWindow(), "OpenREiD",
                            "Faltan capas esenciales (nodos/lineas).")
        return None, None, None

    # Import dinámico del script grande
    try:
        from importlib.machinery import SourceFileLoader
        from importlib.util import spec_from_loader, module_from_spec
        logic_path = plugin_root() / "openreid_editor.py"
        loader = SourceFileLoader("openreid_editor", str(logic_path))
        spec = spec_from_loader(loader.name, loader)
        logic = module_from_spec(spec)
        loader.exec_module(logic)
    except Exception as e:
        QMessageBox.critical(iface.mainWindow(), "OpenREiD",
                             f"No se pudo importar openreid_editor.py: {e}")
        return None, None, None

    # Instanciar tool y panel del 12.6
    try:
        # Por seguridad, eliminar toolbars previas antes de construir
        _purge_old_edit_toolbars()

        canvas = iface.mapCanvas()
        map_tool = logic.CustomMapTool(canvas, node, line, gen, pv, load, sw, trafo, et, cap, fuse, recloser, relay)
        panel = logic.CustomToolbarPanel(map_tool, node, line, gen, pv, load, sw, trafo, et, cap, fuse, recloser, relay)
        panel.init_panel()
        try:
            panel.handle_visualization_action(panel.current_visualization_mode)
        except Exception as e:
            QgsMessageLog.logMessage(f"OpenREiD: no se pudieron aplicar estilos iniciales: {e}", "OpenREiD", Qgis.Warning)
        iface.messageBar().pushMessage(
            "OpenREiD", "Toolbar OpenREiD cargado",
            level=Qgis.Success, duration=2
        )
        
        # Forzar refresco de la leyenda después de aplicar estilos
        QTimer.singleShot(0, lambda: [
            (lyr.triggerRepaint(), iface.layerTreeView().refreshLayerSymbology(lyr.id()))
            for lyr in QgsProject.instance().mapLayers().values()
        ])
        
        return logic, map_tool, panel
    except Exception as e:
        QMessageBox.critical(iface.mainWindow(), "OpenREiD",
                             f"No se pudo inicializar la UI de edición: {e}")
        return None, None, None

# -----------------------------------------------------------------------------------------
# Bootstrap público
# -----------------------------------------------------------------------------------------
def bootstrap(_iface=None):
    """Entrypoint para botón del plugin o consola de QGIS."""
    tb = _ensure_doc_toolbar()

    # Crear gestor de documentos con callback para cargar tu barra al abrir proyecto
    global _DOC
    _DOC = DocumentManager(on_project_ready_callback=_on_project_ready)
    tb._connect_doc(_DOC)  # type: ignore[attr-defined]


    # Dejar sólo el botón de Gestión de Redes visible/activo por ahora
    # (El resto de la barra se crea recién cuando haya proyecto y capas listas)
    return True

def _on_project_ready():
    if layers_ready():
        SESSION.build_ui()


def _set_extent_to_nodes(refresh=True):
    layers = QgsProject.instance().mapLayersByName("nodos")
    if not layers:
        return
    layer = layers[0]
    canvas = iface.mapCanvas()
    canvas.setExtent(layer.extent())
    if refresh:
        canvas.refresh()


def zoom_to_nodes():
    """Hace zoom a la extensión de la capa 'nodos'."""
    _set_extent_to_nodes(refresh=True)
