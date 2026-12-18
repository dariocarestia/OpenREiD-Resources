# plugin.py
import os
from importlib.machinery import SourceFileLoader
from importlib.util import spec_from_loader, module_from_spec

from qgis.PyQt.QtWidgets import QAction, QMessageBox
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtCore import QTimer



import sys, os
if sys.platform == 'win32':
    import winreg
    import ctypes

def register_reid_filetype():
    try:
        ext = ".reid"
        plugin_dir = os.path.dirname(__file__)

        if sys.platform == "win32":
            prog_id = "OpenREiD.Document"
            icon_path = os.path.join(plugin_dir, "resources", "iconos", "reid.ico")

            if not os.path.isfile(icon_path):
                # Si no hay ICO, no seguimos (evita registrar algo roto)
                return

            icon_value = f"\"{icon_path}\",0"

            # 1) .reid -> ProgID
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{ext}") as k_ext:
                winreg.SetValue(k_ext, "", winreg.REG_SZ, prog_id)
                # Extra: setear DefaultIcon también en la extensión ayuda a que el shell lo tome más rápido
                with winreg.CreateKey(k_ext, "DefaultIcon") as k_ext_icon:
                    winreg.SetValue(k_ext_icon, "", winreg.REG_SZ, icon_value)
                # (Opcional) declarar que este ProgID puede abrir la extensión
                with winreg.CreateKey(k_ext, "OpenWithProgids") as k_owp:
                    winreg.SetValueEx(k_owp, prog_id, 0, winreg.REG_NONE, b"")

            # 2) ProgID descriptivo
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{prog_id}") as k_pid:
                winreg.SetValue(k_pid, "", winreg.REG_SZ, "Documento de Red OpenREiD")
                # Nombre “lindo” (algunas vistas lo muestran)
                try:
                    winreg.SetValueEx(k_pid, "FriendlyTypeName", 0, winreg.REG_SZ, "Documento de Red OpenREiD")
                except OSError:
                    pass

            # 3) Icono por defecto en el ProgID (la vía “canónica”)
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{prog_id}\DefaultIcon") as k_pid_icon:
                winreg.SetValue(k_pid_icon, "", winreg.REG_SZ, icon_value)

            # 5) Notificar al shell (refresca íconos/asociaciones sin reiniciar Explorer)
            SHCNE_ASSOCCHANGED = 0x08000000
            SHCNF_IDLIST = 0x0000
            ctypes.windll.shell32.SHChangeNotify(SHCNE_ASSOCCHANGED, SHCNF_IDLIST, None, None)

        elif sys.platform.startswith("linux"):
            icon_path_png = os.path.join(plugin_dir, "resources", "iconos", "reid.png")
            if not os.path.isfile(icon_path_png):
                icon_path_png = os.path.join(plugin_dir, "resources", "iconos", "reid.ico")
                if not os.path.isfile(icon_path_png):
                    return

            mime_content = """<?xml version="1.0" encoding="UTF-8"?>\n<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">\n  <mime-type type="application/x-openreid">\n    <comment>Documento de Red OpenREiD</comment>\n    <glob pattern="*.reid"/>\n    <icon name="application-x-openreid"/>\n  </mime-type>\n</mime-info>"""
            import tempfile, subprocess
            with tempfile.NamedTemporaryFile(mode='w', suffix='.xml', delete=False) as f:
                f.write(mime_content)
                temp_xml = f.name

            try:
                subprocess.run(['xdg-mime', 'install', '--mode', 'user', '--novendor', temp_xml], check=True)
                if icon_path_png.endswith('.png') and os.path.isfile(icon_path_png):
                    subprocess.run(['xdg-icon-resource', 'install', '--context', 'mimetypes', '--size', '48', '--mode', 'user', '--novendor', icon_path_png, 'application-x-openreid'], check=True)
                subprocess.run(['update-mime-database', os.path.expanduser('~/.local/share/mime')], check=False)
            finally:
                if os.path.exists(temp_xml):
                    os.remove(temp_xml)

    except Exception as e:
        from qgis.PyQt.QtWidgets import QMessageBox
        QMessageBox.warning(None, "OpenREiD", f"No se pudo registrar la extensión .reid:\n{e}")




class OpenREiDPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.action = None

    def initGui(self):
        # Ruta del ícono (tu estructura: resources/iconos/mnu-archivo.png)
        icon_path = os.path.join(os.path.dirname(__file__), "resources", "iconos", "mnu-archivo.png")
        icon = QIcon(icon_path) if os.path.exists(icon_path) else QIcon()

        # Acción del plugin
        self.action = QAction(icon, "OpenREiD - Abrir asistente", self.iface.mainWindow())
        self.action.triggered.connect(self.run_bootstrap)

        # Agregar a barra y menú
        # self.iface.addToolBarIcon(self.action)
        # self.iface.addPluginToMenu("&OpenREiD", self.action)

        register_reid_filetype()

        # Si querés auto-ejecutar:
        self.run_bootstrap()

    def unload(self):
        if self.action:
            self.iface.removeToolBarIcon(self.action)
            self.iface.removePluginMenu("&OpenREiD", self.action)

    def run_bootstrap(self):
        """Carga network_manager.py por ruta y ejecuta bootstrap(iface)"""
        try:
            pkg_dir = os.path.dirname(__file__)
            logic_path = os.path.join(pkg_dir, "network_manager.py")
            if not os.path.exists(logic_path):
                QMessageBox.warning(
                    self.iface.mainWindow(),
                    "OpenREiD",
                    "No se encontró 'network_manager.py' dentro del complemento.\n"
                    "Copia tus archivos network_manager.py y create_geometries_4.6.py en la carpeta del plugin OpenREiD."
                )
                return

            loader = SourceFileLoader("create_logic", logic_path)
            spec = spec_from_loader(loader.name, loader)
            logic = module_from_spec(spec)
            loader.exec_module(logic)

            if hasattr(logic, "bootstrap"):
                logic.bootstrap(self.iface)
            else:
                QMessageBox.information(
                    self.iface.mainWindow(),
                    "OpenREiD",
                    "Se cargó 'network_manager.py', pero no se encontró la función bootstrap(iface)."
                )
        except Exception as e:
            QMessageBox.critical(self.iface.mainWindow(), "OpenREiD - Error", str(e))
