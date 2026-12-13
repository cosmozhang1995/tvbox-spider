import sys
from pathlib import Path


script_directory = str(Path(__file__).resolve().parent)
if script_directory not in sys.path:
    sys.path.insert(0, script_directory)

from tvbox import application
