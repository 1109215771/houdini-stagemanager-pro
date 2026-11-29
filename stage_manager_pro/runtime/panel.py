"""Hot-reloadable controls for the embedded Stage Manager adapter."""
from PySide6 import QtWidgets

from .settings import POLL_MS
from .stage_manager import StageManagerBridge


def build(root, scope, state):
    layout = QtWidgets.QVBoxLayout(root)
    status = QtWidgets.QLabel("Waiting for a visible Stage Manager Scene Graph", root)
    layout.addWidget(status)
    root.snapshot = lambda: {}

    bridge = StageManagerBridge(scope, status)
    scope.timer(root, POLL_MS, bridge.poll)
