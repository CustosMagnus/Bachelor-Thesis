"""Desktop synchroniser. The UI owns the timeline; workers own all video decoders."""
from pathlib import Path
from time import monotonic

from PySide6.QtCore import Qt, QTimer, QSignalBlocker, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton,
    QComboBox, QFileDialog, QSlider, QSpinBox, QTabWidget, QPlainTextEdit,
    QProgressBar, QLineEdit, QFormLayout, QApplication, QSizePolicy,
)

from gui.video_display import Panel
from video_processing.alignment import suggest
from video_processing.media import probe, export
from video_processing.session import CAMERA_IDS, Camera, Session, ROOT, bounds, describe
from video_processing.video_processor import Job, check_boards


def row(*items):
    layout = QHBoxLayout()
    for item in items:
        if item is None:
            layout.addStretch()
        else:
            layout.addWidget(item)
    return layout


def button(label, action):
    b = QPushButton(label)
    b.clicked.connect(lambda: action())
    return b


def spin():
    box = QSpinBox()
    box.setKeyboardTracking(False)
    box.setMinimumWidth(90)
    return box


class main_window(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("GoPro synchronisation")
        self.setStyleSheet("""
            QWidget { font-family: 'Segoe UI'; font-size: 13px; color: #dbe6ef; }
            QWidget, QTabWidget::pane { background: #131d29; }
            QTabWidget::pane { border: 1px solid #334155; }
            QTabBar::tab { padding: 8px 16px; color: #a6b7cc; }
            QTabBar::tab:selected { color: #63e4cc; border-bottom: 2px solid #38cbb2; }
            QPushButton, QComboBox, QSpinBox, QLineEdit {
              background: #253549; border: 1px solid #41536a; border-radius: 4px; padding: 4px 7px; }
            QPushButton:hover, QComboBox:hover { background: #334b66; }
            QPushButton:focus, QSpinBox:focus { border-color: #55cdbb; }
            QPushButton#primary:enabled { background:#1c766b; border-color:#47c7b6; color:white; }
            QPushButton:disabled, QComboBox:disabled, QSpinBox:disabled { color: #788ba1; background: #1e2938; }
            QSlider::groove:horizontal { height: 5px; background: #445769; border-radius: 2px; }
            QSlider::sub-page:horizontal, QProgressBar::chunk { background: #269f92; }
            QSlider::handle:horizontal { background: #94e3d6; width: 12px; margin: -5px 0; border-radius: 5px; }
            QSlider::handle:disabled { background: #586879; }
            QProgressBar { border: 1px solid #445769; text-align: center; min-height: 17px; }
            QPlainTextEdit { padding: 10px; border: 1px solid #35475a; font-family: Consolas; }
        """)
        screen = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1320, screen.width() - 50), min(940, screen.height() - 65))
        self.job = self.enlarged = self.session = None
        self.selected = 0
        self.history = []
        self.method = "Manual"
        self.timer = QTimer(self, interval=33)
        self.timer.timeout.connect(self.advance)
        self.tabs = QTabWidget()
        self.work, self.settings, self.output = QWidget(), QWidget(), QWidget()
        for tab, label in [(self.work, "Synchronise"), (self.settings, "Settings"), (self.output, "Output")]:
            self.tabs.addTab(tab, label)
        layout = QVBoxLayout(self)
        layout.addWidget(self.tabs)
        self.status = QLabel("Open videos. Find a common event, then press S to lock the cameras.")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status.setMaximumHeight(52)
        self.overall = QProgressBar()
        self.overall.setMaximumWidth(170)
        self.cancel = button("Cancel", self.stop_job)
        self.cancel.setEnabled(False)
        footer = row(self.status, self.overall, self.cancel)
        footer.setStretch(0, 1)
        layout.addLayout(footer)
        self.setup_work()
        self.setup_settings()
        self.setup_output()
        self.shortcuts = []
        self.bind("Space", self.play)
        self.bind("S", self.toggle_lock)
        self.bind("I", lambda: self.mark(self.first))
        self.bind("O", lambda: self.mark(self.last))
        self.bind("Ctrl+Z", self.undo)
        self.bind("Esc", lambda: self.enlarge(None))
        for i in range(4):
            self.bind(str(i + 1), lambda i=i: self.select(i))
        for key, direction in [("Left", -1), ("Right", 1)]:
            for mod, step in [("", 1), ("Shift+", 10), ("Ctrl+", None)]:
                self.bind(mod + key, lambda d=direction, s=step: self.move(d, s))
        self.refresh()

    def setup_work(self):
        layout = QVBoxLayout(self.work)
        self.mode = QComboBox()
        self.mode.addItems(["Flash", "Audio", "Timecode"])
        self.mode.setToolTip("Flash: strongest rising edge within ±3 s of each playhead. "
                             "Audio: first 120 s. Timecode: common camera clock required.")
        self.auto = button("Suggest sync", self.propose)
        self.lock = button("Lock sync  S", self.toggle_lock)
        self.play_btn = button("Play", self.play)
        self.reset = button("Reset sync", self.reset_sync)
        self.back = button("Undo", self.undo)
        layout.addLayout(row(button("New", self.clear), button("Load session", self.load_session),
                             None, self.mode, self.auto, self.back, self.reset, self.lock, self.play_btn))
        grid = QGridLayout()
        layout.addLayout(grid, 1)
        self.panels = [Panel(i) for i in range(4)]
        for i, p in enumerate(self.panels):
            grid.addWidget(p, i // 2, i % 2)
            p.load.clicked.connect(lambda checked=False, i=i: self.open_video(i))
            p.remove.clicked.connect(lambda checked=False, i=i: self.replace(i, None))
            p.changed.connect(lambda n, i=i: self.navigate(i, n))
            p.preview.selected.connect(lambda i=i: self.select(i))
            p.preview.enlarged.connect(lambda i=i: self.enlarge(i))
            p.painted.connect(self.refresh)
            p.error.connect(self.warn)
        self.controls = QWidget()
        bottom = QVBoxLayout(self.controls)
        bottom.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.controls)
        self.timeline = QSlider(Qt.Orientation.Horizontal)
        self.playhead, self.first, self.last = spin(), spin(), spin()
        self.timeline.valueChanged.connect(self.jump)
        self.timeline.sliderReleased.connect(self.fetch_all)
        self.playhead.valueChanged.connect(self.jump)
        self.first.valueChanged.connect(self.range_changed)
        self.last.valueChanged.connect(self.range_changed)
        self.counter = QLabel()
        bottom.addLayout(row(QLabel("Sync = 0"), self.timeline, self.playhead, self.counter))
        self.board = button("Check ChArUco", self.quick_check)
        self.render = button("Export lossless", self.render_clips)
        self.render.setObjectName("primary")
        self.lock.setObjectName("primary")
        self.save = button("Save session", self.save_session)
        bottom.addLayout(row(button("In  I", lambda: self.mark(self.first)), self.first,
                             button("Out  O", lambda: self.mark(self.last)), self.last,
                             button("Full range", self.reset_range), None,
                             self.save, self.board, self.render))

    def setup_settings(self):
        form = QFormLayout(self.settings)
        self.folder = QLineEdit(str(ROOT / "sessions"))
        self.config = QLineEdit(str(ROOT / "test/config.toml"))
        self.mode_export = QComboBox()
        self.mode_export.addItems(["Auto", "NVDEC + NVENC", "NVENC", "CPU"])
        self.quality = QComboBox()
        self.quality.addItems(["Lossless H.264 · large files", "Compact H.264 · lossy"])
        self.quality.currentIndexChanged.connect(
            lambda i: self.render.setText("Export compact" if i else "Export lossless"))
        self.parallel = spin()
        self.parallel.setRange(1, 4)
        self.parallel.setValue(2)
        form.addRow("Export folder", row(self.folder, button("Browse", self.browse_folder)))
        form.addRow("Board config", row(self.config, button("Browse", self.browse_board)))
        form.addRow("H.264 encoder", self.mode_export)
        form.addRow("Encoding quality", self.quality)
        form.addRow("Concurrent exports", self.parallel)
        tips = QLabel(
            "Auto tries NVIDIA decoding + encoding, then NVIDIA encoding, then CPU. "
            "Video-only exports, no frame-rate conversion. Lossless preserves decoded 8-bit YUV 4:2:0 "
            "pixels and may need over 100 MB/s per camera. Compact encoding can change corner detection.\n\n"
            "1–4 selects a camera. Arrows step one frame, Shift steps 10, Ctrl steps about a second. "
            "Space plays or pauses. S locks or unlocks. I / O set inclusive crop boundaries. "
            "Click a preview to select it, double-click to enlarge, scroll to zoom. Esc returns to the grid.\n\n"
            "Drag over a light in each view to select the flash area. Right-click resets zoom and region. "
            "Flash searches ±3 seconds. Audio compares the first two minutes. Timecode requires synchronised clocks. "
            "Review suggestions before locking. Use a second common event near the end to check actual drift.\n\n"
            "The quick check samples originals at matching frame offsets, about once per second. "
            "Only a full calibration can confirm the result.")
        tips.setWordWrap(True)
        form.addRow(tips)

    def setup_output(self):
        layout = QVBoxLayout(self.output)
        self.progress = {}
        for name in CAMERA_IDS:
            bar = QProgressBar()
            bar.hide()
            layout.addWidget(bar)
            self.progress[name] = bar
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        layout.addWidget(self.log, 1)
        self.open_folder = button("Open last session folder", self.show_folder)
        self.open_folder.setEnabled(False)
        layout.addWidget(self.open_folder)

    def browse_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Session destination", self.folder.text())
        if path:
            self.folder.setText(path)

    def browse_board(self):
        path, _ = QFileDialog.getOpenFileName(self, "Board settings", self.config.text(), "TOML (*.toml)")
        if path:
            self.config.setText(path)

    def show_folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.last_folder)))

    def bind(self, key, action):
        shortcut = QShortcut(QKeySequence(key), self.work)
        shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        shortcut.activated.connect(
            lambda: action() if not self.job and self.tabs.currentWidget() == self.work else None)
        self.shortcuts.append(shortcut)

    def loaded(self):
        return [p for p in self.panels if p.clip]

    def ready(self):
        return bool(self.loaded()) and all(p.pos == p.shown for p in self.loaded())

    def refresh(self):
        locked = self.session is not None
        ready = self.ready() and not self.timer.isActive()
        for p in self.panels:
            if not locked:
                p.offset = None
            p.load.setEnabled(not locked)
            p.name.setEnabled(not locked)
            p.remove.setEnabled(not locked and bool(p.clip))
            p.step.setEnabled(not locked and bool(p.clip))
            if p.property("active") != (p.slot == self.selected):
                p.setProperty("active", p.slot == self.selected)
                p.preview.active = p.slot == self.selected
                p.preview.update()
        self.auto.setText("Check 2nd flash" if locked else "Suggest sync")
        self.auto.setToolTip("Search ±3 s from here for a second pulse and compare offsets."
                             if locked else "Propose positions for manual review.")
        self.mode.setEnabled(not locked)
        self.auto.setEnabled(ready and len(self.loaded()) >= 2)
        self.lock.setEnabled(locked or ready)
        self.lock.setText("Edit sync  S" if locked else "Lock sync  S")
        self.controls.setEnabled(locked)
        self.reset.setEnabled(bool(self.loaded()))
        self.back.setEnabled(bool(self.history))
        for b in (self.board, self.render, self.save):
            b.setEnabled(locked and ready)
        self.play_btn.setEnabled(bool(self.loaded()))
        self.play_btn.setText("Pause" if self.timer.isActive() else "Play")
        self.counter.setText(f"{self.last.value() - self.first.value() + 1} frames" if locked else "Unlocked")

    def warn(self, message):
        self.timer.stop()
        self.status.setText(str(message))
        self.log.appendPlainText(str(message))
        self.refresh()

    def select(self, i):
        self.selected = i
        if self.enlarged is not None and i != self.enlarged:
            self.enlarge(i)
        self.refresh()

    def enlarge(self, slot):
        self.enlarged = None if self.enlarged == slot else slot
        for p in self.panels:
            p.setVisible(self.enlarged is None or p.slot == self.enlarged)

    def replace(self, i, clip):
        self.timer.stop()
        if clip and any(p.clip and p.clip.path == clip.path for p in self.loaded() if p.slot != i):
            self.warn("That recording is already loaded.")
            return
        self.session = None
        self.history.clear()
        self.method = "Manual"
        p = self.panels[i]
        p.attach(clip)
        if clip:
            stem = Path(clip.path).stem
            if stem.startswith("vid_") and stem[4:] in CAMERA_IDS:
                p.name.setCurrentText(stem[4:])
        self.select(i)
        self.status.setText("Select the same event in each camera or use Suggest sync. Press S to lock.")

    def open_video(self, i):
        self.timer.stop()
        path, _ = QFileDialog.getOpenFileName(self, "Select recording", "",
                                              "Video (*.mp4 *.MP4 *.avi *.mov *.MOV *.mkv)")
        if path:
            self.start_job("Loading recording", lambda stop, cb: probe(path, stop),
                           lambda clip: self.replace(i, clip))
        self.refresh()

    def cameras(self):
        cams = tuple(Camera(p.name.currentText(), p.clip, p.pos, p.preview.roi) for p in self.loaded())
        bounds(cams)
        return cams

    def remember(self):
        self.history.append((self.session, self.method, [p.pos for p in self.loaded()], self.selected))
        self.history = self.history[-50:]

    def undo(self):
        if not self.history:
            return
        self.timer.stop()
        session, self.method, positions, self.selected = self.history.pop()
        if session:
            for panel, c in zip(self.loaded(), session.cameras):
                panel.name.setCurrentText(c.name)
            self.set_session(session, positions[0] - session.cameras[0].anchor)
        else:
            self.session = None
            for p, n in zip(self.loaded(), positions):
                p.request(n)
        self.refresh()

    def clear(self):
        self.enlarge(None)
        self.reset_sync()
        for panel in self.panels:
            panel.attach(None)
            panel.name.setCurrentText(f"B{panel.slot + 1}")
        self.history.clear()
        self.status.setText("Open the next recordings and choose the same event in each view.")
        self.refresh()

    def reset_sync(self):
        self.timer.stop()
        self.remember()
        self.session = None
        self.method = "Manual"
        for panel in self.loaded():
            panel.request(0)
        self.refresh()

    def toggle_lock(self):
        self.timer.stop()
        if not self.session and not self.ready():
            return
        try:
            self.remember()
            if self.session:
                for p, c in zip(self.loaded(), self.session.cameras):
                    p.request(c.anchor)
                self.session = None
                self.method = "Manual"
                self.status.setText("Fine-tune each camera at the sync event and lock again.")
            else:
                cams = self.cameras()
                self.set_session(Session(cams, *bounds(cams), self.method))
                self.status.setText("Locked. Navigate all cameras together. Mark In / Out or export the full overlap.")
            self.refresh()
        except ValueError as exc:
            self.warn(exc)

    def set_session(self, session, pos=0):
        self.session = session
        self.method = session.method
        lo, hi = bounds(session.cameras)
        for p, c in zip(self.loaded(), session.cameras):
            p.offset = c.anchor + lo
        for w, value in [(self.timeline, pos), (self.playhead, pos),
                         (self.first, session.start), (self.last, session.end)]:
            with QSignalBlocker(w):
                w.setRange(lo, hi)
                w.setValue(value)
        self.jump(pos)

    def range_changed(self):
        if not self.session:
            return
        self.remember()
        low, high = self.first.value(), self.last.value()
        value = self.sender().value()
        if low > high:
            low = high = value
        self.set_session(Session(self.session.cameras, low, high, self.method), value)

    def mark(self, box):
        if self.session and self.ready():
            box.setValue(self.timeline.value())

    def reset_range(self):
        self.remember()
        cams = self.session.cameras
        self.set_session(Session(cams, *bounds(cams), self.method), self.timeline.value())

    def jump(self, pos):
        if not self.session:
            return
        pos = max(self.timeline.minimum(), min(pos, self.timeline.maximum()))
        for w in (self.timeline, self.playhead):
            with QSignalBlocker(w):
                w.setValue(pos)
        for panel, c in zip(self.loaded(), self.session.cameras):
            panel.request(c.anchor + pos, self.timeline.isSliderDown())
        self.refresh()

    def fetch_all(self):
        for p in self.loaded():
            p.fetch()

    def navigate(self, i, n):
        if not self.session and self.panels[i].clip:
            self.panels[i].request(n, self.panels[i].slider.isSliderDown())
            self.select(i)

    def move(self, direction, step):
        if self.session:
            self.jump(self.timeline.value() + direction * (step or round(self.session.cameras[0].clip.fps)))
        else:
            p = self.panels[self.selected]
            if p.clip:
                self.navigate(self.selected, p.pos + direction * (step or round(p.clip.fps)))

    def play(self):
        if self.timer.isActive():
            self.timer.stop()
        elif self.session or self.panels[self.selected].clip:
            self.timer.start()
        self.refresh()

    def advance(self):
        if self.ready():
            if self.session:
                end = self.timeline.value() == self.timeline.maximum()
            else:
                p = self.panels[self.selected]
                end = not p.clip or p.pos == p.clip.frames - 1
            if end:
                self.play()
            else:
                self.move(1, 1)

    def propose(self):
        try:
            cams = self.cameras()
        except ValueError as exc:
            self.warn(exc)
            return
        method = "Flash" if self.session else self.mode.currentText()

        def preview(positions):
            if self.session:
                offsets = [n - c.anchor for n, c in zip(positions, self.session.cameras)]
                if min(offsets) <= 0:
                    self.warn("Select a second light pulse after the sync event.")
                    return
                report = ["Second flash: frames from the original sync event"]
                for c, position, offset in zip(cams, positions, offsets):
                    report.append(f"{c.name}  ·  source frame {position}  ·  +{offset} frames")
                report.append(f"Observed spread: {max(offsets) - min(offsets)} frames. "
                              "Confirm this is the same light pulse in every view.")
                self.log.appendPlainText("\n".join(report))
                self.tabs.setCurrentWidget(self.output)
                self.status.setText("Second event checked. Sync points and crop unchanged.")
                return
            self.remember()
            for p, pos in zip(self.loaded(), positions):
                p.request(pos)
            self.method = f"{method} suggestion + manual review"
            self.status.setText(f"{method} suggestion. Check all views and fine-tune before pressing S.")

        self.start_job(f"Analysing {method.lower()}", lambda stop, cb: suggest(cams, method, stop, cb),
                       preview, cams)

    def saved(self, folder):
        self.last_folder = folder
        self.open_folder.setEnabled(True)
        self.log.appendPlainText(str(folder))
        self.status.setText(f"Saved in {folder}")

    def save_session(self):
        if self.session and self.ready():
            if not self.folder.text().strip():
                self.warn("Choose a session folder in Settings.")
                return
            try:
                self.saved(self.session.new_folder(self.folder.text()))
            except OSError as exc:
                self.warn(exc)

    def load_session(self):
        self.timer.stop()
        self.refresh()
        file, _ = QFileDialog.getOpenFileName(self, "Load selections", self.folder.text(),
                                              "Saved sync (synchronisation.json)")
        if not file:
            return

        def validate(stop, cb):
            saved = Session.load(file)
            for c in saved.cameras:
                if not Path(c.clip.path).is_file():
                    raise ValueError(f"Local video missing: {c.clip.path}")
                if probe(c.clip.path, stop) != c.clip:
                    raise ValueError(f"Source file changed: {c.clip.path}")
            return saved

        def restore(session):
            self.clear()
            for p, c in zip(self.panels, session.cameras):
                p.attach(c.clip)
                p.name.setCurrentText(c.name)
                p.preview.roi = c.roi
            self.selected = 0
            self.set_session(session, session.start)
            self.status.setText("Restored synchronisation and crop. Frame 0 is the sync event.")

        self.start_job("Checking source files", validate, restore)

    def quick_check(self):
        session, config = self.session, Path(self.config.text())
        if not config.is_file():
            self.warn("Select the board configuration in Settings.")
            return

        def show(result):
            self.log.appendPlainText(result)
            self.status.setText("Sample check complete. See Output for detections and warnings.")
            self.tabs.setCurrentWidget(self.output)

        self.start_job("Checking ChArUco", lambda stop, cb: check_boards(session, config, stop, cb),
                       show, session.cameras, True)

    def render_clips(self):
        session = self.session
        folder, mode, parallel = self.folder.text(), self.mode_export.currentText(), self.parallel.value()
        lossless = self.quality.currentIndex() == 0
        if not folder.strip():
            self.warn("Choose an export folder in Settings.")
            return

        def complete(result):
            destination, report = result
            self.saved(destination)
            message = describe(report["deviation"])
            for item in report["outputs"]:
                self.log.appendPlainText(f"{item['filename']}  ·  {item['encoder']}  ·  "
                                         f"{item['frames']} frames  ·  {item['rate']} fps")
            self.log.appendPlainText(f"Verified in {report['elapsed_seconds']:.1f} s\n{message}\n")
            self.status.setText(message.splitlines()[0])
            self.tabs.setCurrentWidget(self.output)

        self.start_job("Exporting", lambda stop, cb: export(session, folder, mode, parallel, stop, cb, lossless),
                       complete, session.cameras, True)

    def start_job(self, title, task, finished, cameras=(), show=False):
        if self.job is not None:
            return
        self.timer.stop()
        self.work.setEnabled(False)
        self.settings.setEnabled(False)
        self.cancel.setEnabled(True)
        self.started = monotonic()
        self.overall.setValue(0)
        self.status.setText(title + "…")
        self.title = title
        self.percent = {c.name: 0 for c in cameras}
        for name, bar in self.progress.items():
            bar.setVisible(name in self.percent)
            bar.setFormat(name + "   %p%")
            bar.setValue(0)
        if show:
            self.tabs.setCurrentWidget(self.output)
            self.log.appendPlainText(f"\n{title}…")
        self.job = Job(task)
        self.job.progress.connect(self.advance_job)
        self.finish_callback = finished
        self.job.finished.connect(self.end_job)
        self.job.start()

    def advance_job(self, name, fraction, phase):
        if self.sender() != self.job or name not in self.percent:
            return
        self.progress[name].setFormat(f"{name}   {phase}   %p%")
        self.progress[name].setValue(round(100 * fraction))
        self.percent[name] = fraction
        overall = sum(self.percent.values()) / len(self.percent)
        self.overall.setValue(round(100 * overall))
        if overall > .01:
            remaining = (monotonic() - self.started) * (1 - overall) / overall
            self.status.setText(f"{self.title} · about {remaining:.0f} s remaining")

    def stop_job(self):
        if self.job:
            self.cancel.setEnabled(False)
            self.status.setText("Cancelling…")
            self.job.stop.set()

    def end_job(self):
        job, self.job = self.job, None
        self.work.setEnabled(True)
        self.settings.setEnabled(True)
        self.cancel.setEnabled(False)
        try:
            if job.error:
                self.warn(job.error)
            else:
                self.overall.setValue(100)
                for name in self.percent:
                    self.progress[name].setValue(100)
                self.finish_callback(job.result)
        finally:
            job.deleteLater()
            self.refresh()

    def closeEvent(self, event):
        if self.job:
            self.stop_job()
            event.ignore()
            self.job.finished.connect(self.close)
            return
        for p in self.panels:
            p.shutdown()
        super().closeEvent(event)
