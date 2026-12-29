"""Background operations shared by the synchronisation window."""
import os
import threading
import traceback
from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtCore import QThread, Signal

from video_processing.media import Cancelled, run
from video_processing.session import ROOT


class Job(QThread):
    progress = Signal(str, float, str)

    def __init__(self, function):
        super().__init__()
        self.function = function
        self.stop = threading.Event()
        self.result = self.error = None

    def run(self):
        try:
            self.result = self.function(self.stop, self.progress.emit)
        except Cancelled:
            self.error = "Cancelled. Your sync and crop selections are unchanged."
        except Exception as exc:
            self.error = str(exc)
            traceback.print_exc()


def check_boards(session, config, stop, update):
    interpreter = Path(os.environ.get("ANIPOSE_PYTHON", Path.home() /
                                      "anaconda3/envs/anipose_py310_v2/python.exe"))
    if not interpreter.is_file():
        raise ValueError("Set ANIPOSE_PYTHON to the Python executable in anipose_py310_v2.")
    lines = []

    def report(line):
        if line.startswith("PROGRESS "):
            _, name, value = line.split()
            update(name, float(value), "ChArUco")
        else:
            lines.append(line)

    with TemporaryDirectory(prefix="sync_check_") as folder:
        spec = Path(folder) / "selection.json"
        session.save(spec)
        run([str(interpreter), "-u", "-X", "utf8", str(ROOT / "video_processing/board_check.py"),
             str(spec), str(config)], stop, report)
    return "\n".join(lines)
