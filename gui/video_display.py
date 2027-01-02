"""One decoder per camera. A new seek replaces any pending request."""
import threading
from collections import OrderedDict

import cv2
from PySide6.QtCore import Qt, QThread, Signal, QTimer, QRectF, QPointF, QSignalBlocker
from PySide6.QtGui import QImage, QPainter, QColor, QPen
from PySide6.QtWidgets import (QWidget, QComboBox, QLabel, QVBoxLayout, QHBoxLayout,
                               QSlider, QPushButton, QSpinBox, QSizePolicy)

from video_processing.media import open_capture, seek
from video_processing.session import CAMERA_IDS


class Decoder(QThread):
    ready = Signal(int, QImage)
    detail = Signal(int, QImage)
    failed = Signal(int, str)

    def __init__(self, clip):
        super().__init__()
        self.clip = clip
        self.lock = threading.Condition()
        self.pending = None
        self.closing = False
        self.cache = OrderedDict()
        self.next_frame = 0

    def request(self, pos):
        with self.lock:
            self.pending = pos
            self.lock.notify()

    def close(self):
        with self.lock:
            self.closing = True
            self.lock.notify()

    def read(self, cap, pos, full=False):
        if not full and pos in self.cache:
            self.cache.move_to_end(pos)
            return self.cache[pos]
        if pos != self.next_frame:
            seek(cap, pos)
        ok, frame = cap.read()
        if not ok:
            self.next_frame = None
            raise IOError(f"Cannot read frame {pos}")
        self.next_frame = pos + 1
        scale = min(1., 720 / max(frame.shape[:2]))
        if scale < 1 and not full:
            frame = cv2.resize(frame, None, fx=scale, fy=scale)
        h, w = frame.shape[:2]
        image = QImage(frame.data, w, h, frame.strides[0], QImage.Format.Format_BGR888).copy()
        if full:
            return image
        self.cache[pos] = image
        while len(self.cache) > 72:
            self.cache.popitem(last=False)
        return image

    def run(self):
        try:
            cap = open_capture(self.clip.path)
        except Exception as exc:
            self.failed.emit(-1, str(exc))
            return
        try:
            while True:
                with self.lock:
                    self.lock.wait_for(lambda: self.closing or self.pending is not None)
                    if self.closing:
                        break
                    pos, self.pending = self.pending, None
                try:
                    self.ready.emit(pos, self.read(cap, pos))
                except Exception as exc:
                    self.failed.emit(pos, str(exc))
                    continue
                # Wait until the user stops dragging. Do one sequential pass around the target.
                with self.lock:
                    if self.lock.wait_for(lambda: self.closing or self.pending is not None, .18):
                        continue
                for n in range(max(0, pos - 25), min(self.clip.frames, pos + 26)):
                    with self.lock:
                        if self.closing or self.pending is not None:
                            break
                    try:
                        if n == pos and max(self.clip.width, self.clip.height) > 720:
                            self.detail.emit(n, self.read(cap, n, full=True))
                        else:
                            self.read(cap, n)
                    except Exception:
                        break
        finally:
            cap.release()


class Preview(QWidget):
    selected = Signal()
    enlarged = Signal()

    def __init__(self):
        super().__init__()
        self.image = QImage()
        self.active = False
        self.roi = self.origin = None
        self.zoom = 1.
        self.centre = QPointF(.5, .5)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(120, 85)
        self.setToolTip("Double-click to enlarge • scroll to zoom • drag over the flash region • right-click to reset")

    def target(self):
        size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        w, h = size.width() * self.zoom, size.height() * self.zoom
        x = self.width() / 2 - w * self.centre.x()
        y = self.height() / 2 - h * self.centre.y()
        return QRectF(x, y, w, h)

    def point(self, event):
        r = self.target()
        x = (event.position().x() - r.x()) / max(1, r.width())
        y = (event.position().y() - r.y()) / max(1, r.height())
        return QPointF(min(1., max(0., x)), min(1., max(0., y)))

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#111922"))
        if self.active:
            p.setPen(QPen(QColor("#43cdb7"), 2))
            p.drawRect(self.rect().adjusted(0, 0, -1, -1))
        if self.image.isNull():
            p.setPen(QColor("#acbfd2"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No preview")
            return
        r = self.target()
        p.drawImage(r, self.image)
        if self.roi:
            x, y, w, h = self.roi
            p.setPen(QPen(QColor("#4be7c7"), 2))
            p.drawRect(QRectF(r.x() + x * r.width(), r.y() + y * r.height(), w * r.width(), h * r.height()))

    def mouseDoubleClickEvent(self, event):
        self.origin = None
        self.enlarged.emit()

    def mousePressEvent(self, event):
        self.selected.emit()
        if event.button() == Qt.MouseButton.RightButton:
            self.reset()
        elif not self.image.isNull():
            self.origin = self.point(event)

    def reset(self):
        self.origin = self.roi = None
        self.zoom = 1.
        self.centre = QPointF(.5, .5)
        self.update()

    def mouseMoveEvent(self, event):
        if self.origin is not None:
            r = QRectF(self.origin, self.point(event)).normalized()
            if r.width() > .01 and r.height() > .01:
                self.roi = r.getRect()
                self.update()

    def mouseReleaseEvent(self, event):
        self.origin = None

    def wheelEvent(self, event):
        if self.image.isNull():
            return
        self.centre = self.point(event)
        self.zoom = min(6., max(1., self.zoom * 1.2 ** (event.angleDelta().y() / 120)))
        if self.zoom == 1:
            self.centre = QPointF(.5, .5)
        self.update()


class Panel(QWidget):
    changed = Signal(int)
    painted = Signal()
    error = Signal(str)

    def __init__(self, slot):
        super().__init__()
        self.clip = self.decoder = None
        self.pos = self.shown = -1
        self.slot = slot
        self.offset = None
        self.preview = Preview()
        self.name = QComboBox()
        self.name.addItems(CAMERA_IDS)
        self.name.setCurrentText(f"B{slot + 1}")
        self.name.setFixedWidth(65)
        self.load = QPushButton("Open video")
        self.remove = QPushButton("×")
        self.remove.setFixedWidth(30)
        self.remove.setToolTip("Remove this camera")
        self.caption = QLabel("Choose a recording")
        self.caption.setTextFormat(Qt.TextFormat.PlainText)
        self.caption.setMinimumWidth(60)
        self.caption.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.stats = QLabel()
        self.stats.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.stats.setTextFormat(Qt.TextFormat.PlainText)
        self.stats.setStyleSheet("font-size: 11px")
        self.previous = QPushButton("−1")
        self.next = QPushButton("+1")
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.frame = QSpinBox()
        self.frame.setKeyboardTracking(False)
        self.frame.setMinimumWidth(78)
        self.step = QWidget()
        for control in [self.previous, self.next]:
            control.setFixedWidth(38)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(4)
        top = QHBoxLayout()
        for w in (self.name, self.load, self.caption, self.remove):
            top.addWidget(w)
        top.setStretch(2, 1)
        layout.addLayout(top)
        layout.addWidget(self.preview, 1)
        layout.addWidget(self.stats)
        bottom = QHBoxLayout(self.step)
        bottom.setContentsMargins(0, 0, 0, 0)
        for w in (self.previous, self.slider, self.next, self.frame):
            bottom.addWidget(w)
        layout.addWidget(self.step)
        self.slider.valueChanged.connect(self.changed.emit)
        self.frame.valueChanged.connect(self.changed.emit)
        self.previous.clicked.connect(lambda: self.changed.emit(self.pos - 1))
        self.next.clicked.connect(lambda: self.changed.emit(self.pos + 1))
        self.throttle = QTimer(self, interval=45, singleShot=True)
        self.throttle.timeout.connect(self.fetch)
        self.slider.sliderReleased.connect(self.fetch)
        self.step.setEnabled(False)

    def attach(self, clip):
        self.shutdown()
        self.clip = clip
        self.preview.image = QImage()
        self.preview.reset()
        self.preview.active = self.property("active") is True
        self.shown = self.pos = -1
        self.caption.setText(clip.path.replace("\\", "/").split("/")[-1] if clip else "Choose a recording")
        self.caption.setToolTip(clip.path if clip else "")
        self.stats.clear()
        self.step.setEnabled(bool(clip))
        if clip:
            self.decoder = Decoder(clip)
            self.decoder.ready.connect(self.render)
            self.decoder.detail.connect(self.show_detail)
            self.decoder.failed.connect(self.failure)
            self.decoder.start()
            self.request(0)

    def request(self, pos, dragging=False):
        self.pos = max(0, min(pos, self.clip.frames - 1))
        for w in (self.slider, self.frame):
            with QSignalBlocker(w):
                w.setRange(0, self.clip.frames - 1)
                w.setValue(self.pos)
        if self.shown != self.pos:
            self.stats.setText(f"Loading frame {self.pos}…")
        if dragging:
            if not self.throttle.isActive():
                self.throttle.start()
        else:
            self.fetch()

    def fetch(self):
        self.throttle.stop()
        if self.decoder:
            self.decoder.request(self.pos)

    def render(self, pos, image):
        if self.sender() != self.decoder or pos != self.pos:
            return
        self.preview.image = image
        self.preview.update()
        self.shown = pos
        c = self.clip
        sync = f"offset +{self.offset} f" if self.offset is not None else f"TC {c.timecode or '—'}"
        self.stats.setText(f"{pos} / {c.frames - 1}  ·  {pos / c.fps:.4f} s  ·  {c.fps:.5f} fps"
                           f"  ·  {c.width}×{c.height}  ·  {sync}")
        self.stats.setToolTip(self.stats.text())
        self.painted.emit()

    def show_detail(self, pos, image):
        if self.sender() == self.decoder and self.shown == self.pos == pos:
            self.preview.image = image
            self.preview.update()

    def failure(self, pos, message):
        if self.sender() == self.decoder and pos in (-1, self.pos):
            self.shown = -1
            self.stats.setText(message)
            self.error.emit(message)

    def shutdown(self):
        self.throttle.stop()
        if self.decoder:
            self.decoder.close()
            self.decoder.wait()
            self.decoder = None
