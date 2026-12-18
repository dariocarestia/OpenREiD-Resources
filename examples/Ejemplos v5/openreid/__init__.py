# OpenREiD QGIS Plugin - __init__.py

from .plugin import OpenREiDPlugin

def classFactory(iface):
    return OpenREiDPlugin(iface)
