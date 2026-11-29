"""Start Stage Manager Pro after Houdini's GUI is ready."""
import sys
import traceback
from pathlib import Path

import hou


def start_stage_manager_pro():
    try:
        from hutil.PySide import QtCore

        if QtCore.qVersion().split(".", 1)[0] != "6":
            return

        directory = hou.getenv("STAGE_MANAGER_PRO_ROOT")
        if not directory or not (Path(directory) / "stage_manager_pro" / "__init__.py").is_file():
            return

        from stagemanager.model import StageManagerSortAndFilterModel
        from stagemanager.view import SceneGraphTreeView

        if not (
            hasattr(SceneGraphTreeView, "createContextActions")
            and hasattr(StageManagerSortAndFilterModel, "getIndexForPath")
        ):
            return

        if directory not in sys.path:
            sys.path.insert(0, directory)
        import stage_manager_pro

        if not stage_manager_pro.status()["active"]:
            stage_manager_pro.reload_plugin()
    except Exception:
        print("Stage Manager Pro could not start in this Houdini build.", file=sys.stderr)
        traceback.print_exc()


start_stage_manager_pro()