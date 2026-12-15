import runpy
import sys
from pathlib import Path


script_directory = str(Path(__file__).resolve().parent)
if script_directory not in sys.path:
    sys.path.insert(0, script_directory)

from tvbox import application as tvbox_application

# Embedded mod_wsgi reloads the entry script but retains imported modules.
# Load the catalog once per script generation, leaving in-flight requests intact.
emby_application = runpy.run_path(str(Path(script_directory) / "emby.py"))["application"]


def application(environ, start_response):
    path = environ.get("PATH_INFO", "")
    if path == "/emby" or path.startswith("/emby/"):
        return emby_application(environ, start_response)
    return tvbox_application(environ, start_response)
