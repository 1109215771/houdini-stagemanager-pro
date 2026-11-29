"""Stable host. Restart Houdini when changing this module."""
import sys
import traceback
from importlib.util import module_from_spec, spec_from_loader
from itertools import count
from pathlib import Path

import hou
from PySide6 import QtCore, QtWidgets

_RUNTIME = Path(__file__).with_name("runtime")
_ORDER = ("settings", "stage_manager", "panel")
_serial = count(1)
_window = None


def _main_thread():
    app = QtWidgets.QApplication.instance()
    if app is None or QtCore.QThread.currentThread() != app.thread():
        raise RuntimeError("Run this command in Houdini's UI thread.")


class Generation:
    def __init__(self):
        self.number = next(_serial)
        self.name = f"{__package__}._generation_{self.number}"
        self.active = False
        self.widget = None
        self.cleanups = []

    def load(self):
        sources = {}
        for name in _ORDER:
            path = _RUNTIME / f"{name}.py"
            sources[name] = (path, compile(path.read_bytes(), str(path), "exec"))
        package = module_from_spec(spec_from_loader(self.name, None, is_package=True))
        sys.modules[self.name] = package
        for name, (path, code) in sources.items():
            qualified = f"{self.name}.{name}"
            module = module_from_spec(spec_from_loader(qualified, None))
            module.__file__ = str(path)
            sys.modules[qualified] = module
            setattr(package, name, module)
            exec(code, module.__dict__)
        return package.panel

    def guard(self, callback):
        def guarded(*args, **kwargs):
            if self.active:
                return callback(*args, **kwargs)
        return guarded

    def connect(self, signal, callback):
        slot = self.guard(callback)
        signal.connect(slot)
        self.cleanups.append(lambda: signal.disconnect(slot))

    def timer(self, parent, milliseconds, callback):
        timer = QtCore.QTimer(parent)
        self.connect(timer.timeout, callback)
        timer.start(milliseconds)
        self.cleanups.append(timer.stop)

    def hip_event(self, callback):
        slot = self.guard(callback)
        hou.hipFile.addEventCallback(slot)
        self.cleanups.append(lambda: hou.hipFile.removeEventCallback(slot))

    def dispose(self):
        self.active = False
        failures = []
        for cleanup in reversed(self.cleanups):
            try:
                cleanup()
            except Exception:
                failures.append(cleanup)
                traceback.print_exc()
        self.cleanups = list(reversed(failures))
        if failures:
            return False
        if self.widget is not None:
            self.widget.hide()
            self.widget.deleteLater()
            self.widget = None
        for name in tuple(sys.modules):
            if name == self.name or name.startswith(self.name + "."):
                del sys.modules[name]
        return True


class Window(QtWidgets.QDialog):
    def __init__(self):
        super().__init__(hou.qt.mainWindow())
        self.setWindowTitle("Stage Manager Pro")
        self.resize(420, 190)
        self.current = None
        self.pending_cleanup = []
        self.busy = False
        layout = QtWidgets.QVBoxLayout(self)
        self.reload_button = QtWidgets.QPushButton("Reload Plugin")
        self.reload_button.clicked.connect(self.reload_runtime)
        layout.addWidget(self.reload_button)
        self.content = QtWidgets.QWidget()
        self.content.setLayout(QtWidgets.QVBoxLayout())
        layout.addWidget(self.content)
        self.message = QtWidgets.QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)

    def retire(self, generation):
        if generation.widget is not None:
            self.content.layout().removeWidget(generation.widget)
            generation.widget.hide()
        if not generation.dispose():
            self.pending_cleanup.append(generation)

    def retry_cleanup(self):
        pending, self.pending_cleanup = self.pending_cleanup, []
        for generation in pending:
            self.retire(generation)
        return not self.pending_cleanup

    def reload_runtime(self):
        if self.busy:
            return False
        self.busy = True
        self.reload_button.setEnabled(False)
        candidate = None
        try:
            if not self.retry_cleanup():
                raise RuntimeError("Previous cleanup failed. See the Python Shell traceback.")
            snapshot = self.current.widget.snapshot() if self.current else {}
            candidate = Generation()
            panel = candidate.load()
            # Own the root before plugin code can allocate children or register events.
            candidate.widget = QtWidgets.QWidget(self.content)
            candidate.widget.hide()
            panel.build(candidate.widget, candidate, snapshot)
            self.content.layout().addWidget(candidate.widget)

            previous, self.current = self.current, None
            if previous:
                self.retire(previous)
                if self.pending_cleanup:
                    raise RuntimeError("Old callbacks could not be removed. Retry Reload Plugin.")
            candidate.widget.show()
            candidate.active = True
            self.current, candidate = candidate, None
            self.message.setText(f"Active generation {self.current.number}")
            return True
        except Exception as exc:
            traceback.print_exc()
            if candidate is not None:
                self.retire(candidate)
            self.message.setText(f"Reload failed: {exc}. See Python Shell.")
            return False
        finally:
            self.reload_button.setEnabled(True)
            self.busy = False

    def reject(self):
        self.close()

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
            return
        if self.current:
            previous, self.current = self.current, None
            self.retire(previous)
        if not self.retry_cleanup():
            self.message.setText("Cleanup failed. See Python Shell, then retry closing.")
            event.ignore()
            return
        self.message.clear()
        event.accept()


def _host():
    global _window
    _main_thread()
    if _window is None:
        _window = Window()
    return _window


def show():
    window = _host()
    if window.current is None:
        window.reload_runtime()
    window.show()
    window.raise_()
    window.activateWindow()


def reload_plugin():
    return _host().reload_runtime()


def close():
    _main_thread()
    return _window.close() if _window is not None else True


def status():
    _main_thread()
    current = _window.current if _window is not None else None
    return {
        "generation": current.number if current else None,
        "active": bool(current and current.active),
        "resources": len(current.cleanups) if current else 0,
        "pending_cleanup": len(_window.pending_cleanup) if _window is not None else 0,
        "runtime_modules": sorted(
            name for name in sys.modules if name.startswith(__package__ + "._generation_")
        ),
    }
