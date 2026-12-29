"""Launch the synchroniser with its project-local interpreter when available."""
import os
import subprocess
import sys
from pathlib import Path


def main():
    script = Path(__file__).resolve()
    env = script.parent / ".venv-sync"
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if python.is_file() and Path(sys.prefix).resolve() != env.resolve():
        return subprocess.call([str(python), str(script), *sys.argv[1:]])

    from PySide6.QtWidgets import QApplication
    from gui.gui import main_window

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = main_window()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
