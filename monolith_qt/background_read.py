"""Deliver a bounded background read to its owner on the Qt event thread."""

from PySide6.QtCore import QObject, QRunnable, Signal


class ReadResult(QObject):
    ready = Signal(int, object, str)


class ReadJob(QRunnable):
    def __init__(self, serial, read, keep_alive=None):
        super().__init__()
        self.serial, self.read, self.keep_alive = serial, read, keep_alive
        self.result = ReadResult()

    def run(self):
        try:
            value = self.read()
        except Exception as exc:
            self.result.ready.emit(self.serial, None, str(exc))
        else:
            self.result.ready.emit(self.serial, value, "")
