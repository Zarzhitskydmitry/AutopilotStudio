"""Local Python editing features using the standard-library lexer and parser."""

import builtins
import io
import keyword
import tokenize
import warnings
from collections.abc import Callable

from PySide6.QtCore import QPoint, QRect, QSignalBlocker, QStringListModel, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFontDatabase,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QResizeEvent,
    QSyntaxHighlighter,
    QTextBlockUserData,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
)
from PySide6.QtWidgets import QCompleter, QListView, QPlainTextEdit, QTextEdit, QWidget

_WORDS = set(keyword.kwlist) | set(keyword.softkwlist)
_BUILTINS = {name for name in vars(builtins) if not name.startswith("_")}
_COLORS = {
    "keyword": ("#7533a1", "#d9a1f0"),
    "string": ("#17643a", "#97d9ac"),
    "comment": ("#535f70", "#a9b5c5"),
    "number": ("#965117", "#f0bb85"),
    "error": ("#a82b31", "#ff9da0"),
}
_KINDS = {
    tokenize.COMMENT: "comment",
    tokenize.STRING: "string",
    tokenize.FSTRING_START: "string",
    tokenize.FSTRING_MIDDLE: "string",
    tokenize.FSTRING_END: "string",
    tokenize.NUMBER: "number",
}


def _column(line: str, offset: int) -> int:
    return len(line[:offset].encode("utf-16-le")) // 2


class PythonHighlight(QSyntaxHighlighter):
    def __init__(self, document: QTextDocument, color: Callable[[str], QColor]) -> None:
        super().__init__(document)
        self.color = color
        self.tokens: dict[int, list[tuple[int, int, str]]] = {}

    def highlightBlock(self, text: str) -> None:
        for start, length, kind in self.tokens.get(self.currentBlock().blockNumber(), ()):
            self.setFormat(start, length, self.color(kind))


class _Breakpoint(QTextBlockUserData):
    enabled = True


class _LineNumbers(QWidget):
    def __init__(self, editor: PythonEditor) -> None:
        super().__init__(editor)
        self.editor = editor

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            cursor = self.editor.cursorForPosition(QPoint(0, round(event.position().y())))
            self.editor.toggle_breakpoint(cursor)
        else:
            super().mousePressEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        editor = self.editor
        painter = QPainter(self)
        painter.fillRect(event.rect(), editor.palette().alternateBase())
        painter.setPen(editor.palette().text().color())
        block = editor.firstVisibleBlock()
        height = editor.fontMetrics().height()
        while block.isValid():
            top = round(
                editor.blockBoundingGeometry(block).translated(editor.contentOffset()).top()
            )
            if top > event.rect().bottom():
                break
            if block.isVisible() and top + height >= event.rect().top():
                marker = block.userData()
                if isinstance(marker, _Breakpoint) and marker.enabled:
                    painter.setBrush(editor._color("error"))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.drawEllipse(4, top + (height - 8) // 2, 8, 8)
                    painter.setPen(editor.palette().text().color())
                painter.drawText(
                    0,
                    top,
                    self.width() - 7,
                    height,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    str(block.blockNumber() + 1),
                )
            block = block.next()
        painter.end()


class PythonEditor(QPlainTextEdit):
    def __init__(self, text: str = "", *, python: bool = True) -> None:
        super().__init__(text)
        self.is_python = python
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        fixed_font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        fixed_font.setPointSizeF(max(10, fixed_font.pointSizeF(), self.font().pointSizeF()))
        self.setFont(fixed_font)
        self.setTabStopDistance(4 * self.fontMetrics().horizontalAdvance(" "))
        self.line_numbers = _LineNumbers(self)
        self.blockCountChanged.connect(self._layout_gutter)
        self.updateRequest.connect(self._update_gutter)
        self.highlighter = PythonHighlight(self.document(), self._color)
        self.syntax_error: SyntaxError | None = None
        self.symbols: list[str] = []
        self.completion_model = QStringListModel(self)
        self.completer = QCompleter(self.completion_model, self)
        self.popup = QListView()
        self.completer.setPopup(self.popup)
        self.completer.setWidget(self)
        self.completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.completer.activated.connect(self.insert_completion)
        self.analysis_timer = QTimer(self)
        self.analysis_timer.setSingleShot(True)
        self.analysis_timer.setInterval(180)
        self.analysis_timer.timeout.connect(self.analyze)
        self.textChanged.connect(self.analysis_timer.start)
        self._layout_gutter()
        self.analyze()

    def _color(self, key: str) -> QColor:
        return QColor(_COLORS[key][self.palette().base().color().lightness() < 128])

    def _layout_gutter(self) -> None:
        width = 23 + self.fontMetrics().horizontalAdvance("9" * len(str(self.blockCount())))
        self.setViewportMargins(width, 0, 0, 0)
        area = self.contentsRect()
        self.line_numbers.setGeometry(area.left(), area.top(), width, area.height())

    def toggle_breakpoint(self, cursor: QTextCursor | None = None) -> None:
        if self.is_python:
            block = (cursor or self.textCursor()).block()
            marker = block.userData()
            if isinstance(marker, _Breakpoint):
                marker.enabled = not marker.enabled
            else:
                block.setUserData(_Breakpoint())
            self.line_numbers.update()

    def breakpoint_lines(self) -> list[int]:
        lines: list[int] = []
        block = self.document().firstBlock()
        while block.isValid():
            marker = block.userData()
            if isinstance(marker, _Breakpoint) and marker.enabled:
                lines.append(block.blockNumber() + 1)
            block = block.next()
        return lines

    def _update_gutter(self, rect: QRect, delta: int) -> None:
        if delta:
            self.line_numbers.scroll(0, delta)
        else:
            self.line_numbers.update(0, rect.y(), self.line_numbers.width(), rect.height())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._layout_gutter()

    def analyze(self) -> None:
        self.analysis_timer.stop()
        if not self.is_python:
            return
        source = self.toPlainText()
        names = _WORDS | _BUILTINS
        highlights: dict[int, list[tuple[int, int, str]]] = {}
        lines = source.split("\n")
        try:
            for token in tokenize.generate_tokens(io.StringIO(source).readline):
                kind = _KINDS.get(token.type)
                if token.type == tokenize.NAME:
                    names.add(token.string)
                    if token.string in _WORDS:
                        kind = "keyword"
                if kind is not None:
                    first, last = token.start[0] - 1, token.end[0] - 1
                    for row in range(first, last + 1):
                        line = lines[row]
                        start = _column(line, token.start[1]) if row == first else 0
                        end = _column(line, token.end[1] if row == last else len(line))
                        highlights.setdefault(row, []).append((start, end - start, kind))
        except tokenize.TokenError, SyntaxError:
            pass
        self.highlighter.tokens = highlights
        with QSignalBlocker(self):
            self.highlighter.rehighlight()
        self.symbols = sorted(names)
        if self.popup.isVisible():
            self._suggest(self.completer.completionPrefix())
        self.syntax_error = None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                compile(source, "<editor>", "exec", dont_inherit=True)
        except SyntaxError as error:
            self.syntax_error = error
        self._underline()

    def _underline(self) -> None:
        error = self.syntax_error
        if error is None or error.lineno is None:
            self.setExtraSelections([])
            return
        block = self.document().findBlockByNumber(error.lineno - 1)
        if not block.isValid():
            self.setExtraSelections([])
            return
        selection = QTextEdit.ExtraSelection()
        selection.cursor = QTextCursor(block)
        line = block.text()
        start = min(len(line), max(0, (error.offset or 1) - 1))
        end = min(len(line), max(start + 1, (error.end_offset or start + 2) - 1))
        selection.cursor.setPosition(block.position() + _column(line, start))
        selection.cursor.setPosition(
            block.position() + _column(line, end), QTextCursor.MoveMode.KeepAnchor
        )
        selection.format.setUnderlineColor(self._color("error"))
        selection.format.setUnderlineStyle(QTextCharFormat.UnderlineStyle.WaveUnderline)
        if start == end:
            selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
            shade = self._color("error")
            shade.setAlpha(40)
            selection.format.setBackground(shade)
        self.setExtraSelections([selection])

    def _word(self) -> QTextCursor:
        cursor = self.textCursor()
        cursor.select(QTextCursor.SelectionType.WordUnderCursor)
        return cursor

    def insert_completion(self, value: str) -> None:
        cursor = self._word()
        cursor.insertText(value)
        self.setTextCursor(cursor)
        self.popup.hide()

    def _suggest(self, prefix: str) -> None:
        self.completion_model.setStringList(
            [name for name in self.symbols if name.startswith(prefix) and name != prefix]
        )
        self.completer.setCompletionPrefix(prefix)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        popup = self.popup
        if popup.isVisible() and event.key() in (
            Qt.Key.Key_Enter,
            Qt.Key.Key_Return,
            Qt.Key.Key_Escape,
            Qt.Key.Key_Tab,
            Qt.Key.Key_Backtab,
        ):
            event.ignore()
            return
        explicit = event.key() == Qt.Key.Key_Space and bool(
            event.modifiers() & Qt.KeyboardModifier.ControlModifier
        )
        if not explicit or not self.is_python:
            super().keyPressEvent(event)
        if not self.is_python or self.isReadOnly():
            return
        prefix = self._word().selectedText()
        typed = event.text().isidentifier() or event.text().isdigit()
        if not explicit and (not typed or len(prefix) < 2):
            popup.hide()
            return
        if explicit and self.analysis_timer.isActive():
            self.analyze()
        self._suggest(prefix)
        if not self.completer.completionCount():
            popup.hide()
            return
        popup.setCurrentIndex(self.completer.completionModel().index(0, 0))
        rect = self.cursorRect()
        rect.setWidth(
            max(180, popup.sizeHintForColumn(0) + popup.verticalScrollBar().sizeHint().width())
        )
        self.completer.complete(rect)
