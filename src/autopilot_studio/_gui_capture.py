"""Scaled image preview with physical-pixel selection and result overlays."""

from math import ceil, floor

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QWidget

from ._gui_tool_commands import Area


class FramePreview(QWidget):
    selected = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(180, 130)
        self.image = QImage()
        self.selection: Area | None = None
        self.boxes: tuple[Area, ...] = ()
        self._start: QPointF | None = None
        self._cursor: QPointF | None = None

    def set_frame(self, image: QImage, boxes: tuple[Area, ...] = ()) -> None:
        self.image = image
        self.boxes = boxes
        self._start = self._cursor = None
        self.update()

    def _target(self) -> QRectF:
        if self.image.isNull():
            return QRectF()
        scale = min(self.width() / self.image.width(), self.height() / self.image.height())
        width, height = self.image.width() * scale, self.image.height() * scale
        return QRectF((self.width() - width) / 2, (self.height() - height) / 2, width, height)

    def rectangle(self, start: QPointF, end: QPointF) -> Area | None:
        target = self._target()
        if not target.contains(start) or end == start:
            return None
        drag = QRectF(start, end).normalized().intersected(target)
        if drag.isEmpty():
            return None
        scale = self.image.width() / target.width()
        left = floor((drag.left() - target.left()) * scale)
        top = floor((drag.top() - target.top()) * scale)
        right = min(self.image.width(), ceil((drag.right() - target.left()) * scale))
        bottom = min(self.image.height(), ceil((drag.bottom() - target.top()) * scale))
        return left, top, right - left, bottom - top

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._target().contains(
            event.position()
        ):
            self._start = self._cursor = event.position()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._start is not None:
            self._cursor = event.position()
            self.update()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._start is not None and event.button() == Qt.MouseButton.LeftButton:
            area = self.rectangle(self._start, event.position())
            self._start = self._cursor = None
            if area is not None:
                self.selected.emit(area)
            self.update()
        else:
            super().mouseReleaseEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), self.palette().alternateBase())
            if self.image.isNull():
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.accessibleName())
                return
            target = self._target()
            painter.drawImage(target, self.image)
            scale = target.width() / self.image.width()
            selection = self.selection
            if self._start is not None and self._cursor is not None:
                selection = self.rectangle(self._start, self._cursor)
            painter.setClipRect(target)
            for boxes, color in (
                (self.boxes, "#49f095"),
                ((selection,) if selection else (), "#5bcaff"),
            ):
                for x, y, width, height in boxes:
                    rect = QRectF(
                        target.left() + x * scale,
                        target.top() + y * scale,
                        max(3.0, width * scale),
                        max(3.0, height * scale),
                    )
                    painter.setPen(QPen(QColor("#18212a"), 4))
                    painter.drawRect(rect)
                    painter.setPen(QPen(QColor(color), 2))
                    painter.drawRect(rect)
