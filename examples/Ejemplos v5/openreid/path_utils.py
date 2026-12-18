import os
import sys


def get_openreid_base_path():
    """
    Returns the base path for OpenREiD data in the user's AppData/Data directory.
    Typically: C:\\Users\\<User>\\AppData\\Roaming\\QGIS\\QGIS3\\OpenREiD on Windows
    or ~/.local/share/QGIS/QGIS3/OpenREiD on Linux
    """
    if sys.platform == "win32":
        app_data = os.getenv("APPDATA")
        if not app_data:
            app_data = os.path.expanduser("~")
    else:
        app_data = os.getenv("XDG_DATA_HOME", os.path.join(os.path.expanduser("~"), ".local", "share"))

    return os.path.join(app_data, "QGIS", "QGIS3", "OpenREiD")
