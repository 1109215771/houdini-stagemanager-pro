"""Experimental adapter for Houdini 22.0.368's embedded Stage Manager."""
import json
import os

import hou
import shiboken6
from PySide6 import QtCore, QtGui, QtWidgets
from edit import common as edit_common
from husd import assetutils
from layout.assetgallery import Window as AssetCatalogWindow
from pxr import Ar, Sdf, UsdGeom
from stagemanager.common import Column, Kind
from stagemanager.model import ChangeType, SceneGraphClipboard
from stagemanager import mimedatautils
from stagemanager.panel import StageManagerPanel


class StageManagerBridge(QtCore.QObject):
    def __init__(self, scope, label):
        super().__init__()
        self.scope = scope
        self.label = label
        self.hooks = {}
        self.samples = {}
        self.nodes = {}
        self.last_clicked = {}
        self.context_sample = {}
        self.pick_targets = {}
        self.pick_cursors = {}
        self.transform_clipboard = {}
        scope.cleanups.append(self.close)

    def close(self):
        for tree in tuple(self.hooks):
            self.detach(tree)

    def detach(self, tree):
        original_local, wrapper = self.hooks[tree]
        self.finish_parent_pick(tree)
        if shiboken6.isValid(tree):
            tree.removeEventFilter(self)
            tree.viewport().removeEventFilter(self)
            if vars(tree).get("createContextActions") is wrapper:
                if original_local is None:
                    del tree.createContextActions
                else:
                    tree.createContextActions = original_local
        del self.hooks[tree]
        self.samples.pop(tree, None)
        self.nodes.pop(tree, None)
        self.last_clicked.pop(tree, None)
        self.context_sample.pop(tree, None)

    def attach(self, tree):
        original = tree.createContextActions
        original_local = vars(tree).get("createContextActions")

        def extend(indexes, menu):
            sample = self.context_sample.pop(tree, None)
            original(indexes, menu)
            if not self.scope.active:
                return
            model = tree.model()
            paths = sorted({path for index in indexes if (path := model.getPath(index)) not in (None, "/")})
            if paths:
                menu.addSeparator()
                self.add_transform_menus(tree, paths, menu)
                self.add_parent_actions(tree, paths, menu)
                if sample not in paths:
                    current = model.getPath(tree.currentIndex())
                    sample = current if current in paths else paths[0] if len(paths) == 1 else None
                self.add_similar_menu(tree, sample, menu)
                self.add_reveal_action(tree, sample, menu)
                self.add_catalog_replace_action(tree, paths, menu)
                menu.addAction(
                    "Stage Manager Pro · Copy USD Paths",
                    self.scope.guard(lambda: QtWidgets.QApplication.clipboard().setText("\n".join(paths))),
                )

        self.hooks[tree] = (original_local, extend)
        tree.createContextActions = extend
        tree.installEventFilter(self)
        tree.viewport().installEventFilter(self)

    def poll(self):
        visible = {}
        for widget in QtWidgets.QApplication.allWidgets():
            if isinstance(widget, StageManagerPanel) and widget.isVisible():
                tree = widget.scenegraph_treeview
                if tree.isVisible() and widget.source_node is not None:
                    visible[tree] = widget.source_node
        for tree in self.hooks.keys() - visible.keys():
            self.detach(tree)
        for tree, node in visible.items():
            try:
                if node.type().name() != "stagemanager" or not isinstance(node.parent(), hou.LopNetwork):
                    if tree in self.hooks:
                        self.detach(tree)
                    continue
                if tree not in self.hooks:
                    self.attach(tree)
                if self.nodes.get(tree) != node:
                    self.last_clicked.pop(tree, None)
                    self.context_sample.pop(tree, None)
                    self.finish_parent_pick(tree)
                    self.nodes[tree] = node
                self.sync(tree, node, node.parent().selection())
            except hou.ObjectWasDeleted:
                if tree in self.hooks:
                    self.detach(tree)
        if not self.pick_targets:
            self.label.setText(f"Stage Manager trees connected: {len(self.hooks)}")

    def sync(self, tree, node, paths):
        proxy = tree.model()
        indices = []
        for path in dict.fromkeys(paths):
            source = proxy.getIndexForPath(path)
            if source is not None and source.isValid():
                index = proxy.mapFromSource(source)
                if index.isValid():
                    indices.append(index)
        sample = (node.sessionId(), tuple(paths), tuple(QtCore.QPersistentModelIndex(i) for i in indices))
        if self.samples.get(tree) == sample:
            return
        selection_model = tree.selectionModel()
        rows = QtCore.QItemSelection()
        for index in indices:
            rows.select(index, index)
        flags = QtCore.QItemSelectionModel.SelectionFlag
        # The native inspector slot writes primpattern and drives the viewer.
        # Suppress that side effect for viewport-to-tree updates.
        with QtCore.QSignalBlocker(selection_model):
            first = indices[0] if indices else QtCore.QModelIndex()
            selection_model.setCurrentIndex(first, flags.NoUpdate)
            selection_model.select(rows, flags.ClearAndSelect | flags.Rows)
        if indices:
            tree.scrollTo(first)
        tree.viewport().update()
        self.samples[tree] = sample

    def add_transform_menus(self, tree, paths, menu):
        node = self.nodes.get(tree)
        components = ("translate", "rotate", "scale")
        for verb, handler in (("Copy", self.copy_transform), ("Paste", self.paste_transform)):
            copying = verb == "Copy"
            submenu = QtWidgets.QMenu(menu)
            submenu.setTitle(verb + " Transform")
            menu.addMenu(submenu)
            for name, channels in zip(("Transform", "Position", "Rotation", "Scale"),
                                      (components, *((c,) for c in components))):
                action = submenu.addAction(verb + " " + name)
                action.triggered.connect(
                    self.scope.guard(
                        lambda checked=False, channels=channels, handler=handler: self.run_transform(
                            tree, node, paths, channels, handler
                        )
                    ),
                )
                action.setEnabled(
                    node is not None and (len(paths) == 1 if copying else
                    all(channel in self.transform_clipboard for channel in channels))
                )

    def run_transform(self, tree, node, paths, channels, handler):
        try:
            if self.nodes.get(tree) != node:
                raise ValueError("Stage Manager changed. Reopen the context menu.")
            proxy = tree.model()
            for path in paths:
                index = proxy.getIndexForPath(path)
                if index is None or not index.isValid():
                    raise ValueError(f"Asset is no longer in the Stage Manager tree: {path}")
            handler(node, paths, channels)
        except (hou.Error, ValueError) as exc:
            hou.ui.displayMessage(str(exc), title="Stage Manager Pro")

    @staticmethod
    def world_transform(stage, path):
        prim = stage.GetPrimAtPath(path)
        if not prim or not UsdGeom.Xformable(prim) or prim.IsInstanceProxy():
            raise ValueError(f"No editable asset transform at {path}")
        return edit_common.getWorldXform(stage, path)

    def copy_transform(self, node, paths, channels):
        matrix = self.world_transform(node.stage(), paths[0])
        values = matrix.explode("srt", "xyz")
        self.transform_clipboard = {channel: tuple(values[channel]) for channel in channels}

    def paste_transform(self, node, paths, channels):
        selected = set(paths)
        for path in paths:
            parts = path.split("/")
            if any("/".join(parts[:i]) in selected for i in range(2, len(parts))):
                raise ValueError("Paste to a parent group and its children separately.")

        parm = node.parm("delta")
        pending = node.parm("viewerstatedelta")
        if parm is None or pending is None or parm.isLocked() or pending.isLocked():
            raise ValueError("The Stage Manager transform parameters are not writable.")

        stage = node.stage()
        committed = edit_common.createValidDeltaGeo(parm.eval())
        committed_points = edit_common.makeDeltaPointDict(committed)
        pending_geometry = pending.eval()
        if pending_geometry is None:
            pending_geometry = committed
        geometry = edit_common.createValidDeltaGeo(pending_geometry).freeze()
        points = edit_common.getOrCreatePoints(geometry, paths)
        for path, point in zip(paths, points):
            previous_world = self.world_transform(stage, path)
            old_point = committed_points.get(path)
            old_delta = hou.Matrix4(old_point.attribValue(edit_common.XFORM_ATTR)) if old_point else hou.Matrix4(1)
            base_world = old_delta.inverted() * previous_world
            effective_world = hou.Matrix4(point.attribValue(edit_common.XFORM_ATTR)) * base_world
            values = effective_world.explode("srt", "xyz")
            for channel in channels:
                values[channel] = self.transform_clipboard[channel]
            desired_world = hou.hmath.buildTransform(values, "srt", "xyz")
            new_delta = desired_world * base_world.inverted()
            point.setAttribValue(edit_common.XFORM_ATTR, new_delta.asTuple())

        with hou.undos.group("Stage Manager Pro: Paste Transform"):
            # An external delta write tells the native viewer state to discard
            # its stale cache and clear its temporary viewport overrides.
            parm.set(geometry)
            if pending.eval() is not None:
                pending.set(None)

    def add_parent_actions(self, tree, paths, menu):
        node = self.nodes.get(tree)
        target = self.last_clicked.get(tree)
        can_parent = target in paths and len(paths) > 1
        title = f"Parent to Last Selected ({target})" if can_parent else "Parent to Last Selected"
        action = menu.addAction(title, self.scope.guard(lambda: self.parent_last(tree, paths)))
        action.setEnabled(can_parent)
        menu.addAction("Attach To... (Pick Parent)", self.scope.guard(lambda: self.start_parent_pick(tree, node, paths)))

    def start_parent_pick(self, tree, node, paths):
        if self.nodes.get(tree) == node and node is not None:
            for previous in tuple(self.pick_targets):
                self.finish_parent_pick(previous)
            self.pick_targets[tree] = (node, paths)
            viewport = tree.viewport()
            previous_cursor = (
                viewport.cursor() if viewport.testAttribute(QtCore.Qt.WidgetAttribute.WA_SetCursor) else None
            )
            pixels = QtGui.QPixmap(20, 20)
            pixels.fill(QtCore.Qt.GlobalColor.transparent)
            with QtGui.QPainter(pixels) as painter:
                for color, width in ((QtCore.Qt.GlobalColor.black, 3), (QtCore.Qt.GlobalColor.white, 1)):
                    painter.setPen(QtGui.QPen(color, width))
                    painter.drawLine(4, 10, 16, 10)
                    painter.drawLine(10, 4, 10, 16)
            viewport.setCursor(QtGui.QCursor(pixels, 10, 10))
            self.pick_cursors[tree] = (viewport, previous_cursor)
            QtWidgets.QApplication.instance().installEventFilter(self)
            self.label.setText("Click the new parent in the Scene Graph. Esc cancels.")
            hou.ui.setStatusMessage("Stage Manager Pro: Click the new parent in the Scene Graph. Esc cancels.")
            tree.setFocus()

    def finish_parent_pick(self, tree):
        picked = self.pick_targets.pop(tree, None)
        feedback = self.pick_cursors.pop(tree, None)
        if feedback is not None:
            viewport, cursor = feedback
            if shiboken6.isValid(viewport):
                if cursor is None:
                    viewport.unsetCursor()
                else:
                    viewport.setCursor(cursor)
        if picked is not None:
            QtWidgets.QApplication.instance().removeEventFilter(self)
            self.label.setText(f"Stage Manager trees connected: {len(self.hooks)}")
        return picked

    def eventFilter(self, watched, event):
        if not self.scope.active:
            return False
        kind = event.type()
        if self.pick_targets and kind in (QtCore.QEvent.Type.ShortcutOverride, QtCore.QEvent.Type.KeyPress):
            if event.key() == QtCore.Qt.Key.Key_Escape:
                event.accept()
                if kind == QtCore.QEvent.Type.KeyPress:
                    self.finish_parent_pick(next(iter(self.pick_targets)))
                    hou.ui.setStatusMessage("Stage Manager Pro: Attach canceled.")
                return True
        if kind not in (QtCore.QEvent.Type.ShortcutOverride, QtCore.QEvent.Type.KeyPress, QtCore.QEvent.Type.MouseButtonPress,
                        QtCore.QEvent.Type.MouseButtonRelease, QtCore.QEvent.Type.Drop,
                        QtCore.QEvent.Type.DragMove):
            return False
        tree = watched if watched in self.hooks else watched.parent()
        if tree not in self.hooks:
            return False
        picking = tree in self.pick_targets
        if kind in (QtCore.QEvent.Type.Drop, QtCore.QEvent.Type.DragMove):
            if self.catalog_replacement(tree, event, kind == QtCore.QEvent.Type.Drop):
                return True
            return kind == QtCore.QEvent.Type.Drop and self.drop_keep_world(tree, event)
        if kind == QtCore.QEvent.Type.ShortcutOverride:
            if not picking and event.key() == QtCore.Qt.Key.Key_P and not event.modifiers():
                event.accept()
                return True
            return False
        if kind == QtCore.QEvent.Type.KeyPress:
            if watched is tree and event.key() == QtCore.Qt.Key.Key_P and not event.modifiers() and not picking:
                if not event.isAutoRepeat():
                    self.parent_last(tree)
                return True
            return False
        if watched is not tree.viewport():
            return False
        point = event.position().toPoint()
        index = tree.indexAt(point)
        if event.button() == QtCore.Qt.MouseButton.RightButton:
            if kind == QtCore.QEvent.Type.MouseButtonPress:
                self.context_sample[tree] = tree.model().getPath(index)
            return False
        if event.button() != QtCore.Qt.MouseButton.LeftButton:
            return False
        if index.isValid() and point.x() < tree.visualRect(index).left():
            return False
        path = tree.model().getPath(index) if index.isValid() else None
        if picking:
            if kind == QtCore.QEvent.Type.MouseButtonRelease and path and path != "/":
                node, paths = self.finish_parent_pick(tree)
                QtCore.QTimer.singleShot(0, self.scope.guard(lambda: self.run_parent(tree, node, paths, path)))
            return True
        if kind == QtCore.QEvent.Type.MouseButtonPress:
            self.last_clicked[tree] = path
        return False

    def drop_keep_world(self, tree, event):
        if (event.source() not in (tree, tree.viewport())
                or event.dropAction() != QtCore.Qt.DropAction.MoveAction
                or not event.mimeData().hasFormat(mimedatautils.theCustomMimeType)):
            return False

        proxy = tree.model()
        index = tree.indexAt(event.position().toPoint())
        indicator = tree.dropIndicatorPosition()
        positions = QtWidgets.QAbstractItemView.DropIndicatorPosition
        if indicator in (positions.AboveItem, positions.BelowItem):
            index = index.parent()
        elif indicator == positions.OnViewport:
            index = QtCore.QModelIndex()
        target = proxy.getPath(index) or "/"
        source = proxy.sourceModel()
        indexes = source.getMinimalSortedIndexesFromMimeData(
            event.mimeData(), proxy.mapToSource(index)
        )
        paths = tuple(path for item in indexes if (path := source.getPath(item)) and path != "/")
        # We perform the move ourselves. Returning IgnoreAction to QDrag
        # prevents Qt from also removing the source rows after the drop.
        event.setDropAction(QtCore.Qt.DropAction.IgnoreAction)
        event.accept()
        if paths:
            node = self.nodes.get(tree)
            QtCore.QTimer.singleShot(0, self.scope.guard(lambda: self.run_parent(tree, node, paths, target)))
        return True

    def parent_last(self, tree, paths=None):
        if paths is None:
            model = tree.model()
            paths = tuple(p for index in tree.selectionModel().selectedRows() if (p := model.getPath(index)) and p != "/")
        target = self.last_clicked.get(tree)
        if target not in paths or len(paths) < 2:
            hou.ui.setStatusMessage("Stage Manager Pro: Select children, then Ctrl-click the parent and press P.")
            return
        self.run_parent(tree, self.nodes.get(tree), tuple(p for p in paths if p != target), target)

    def run_parent(self, tree, node, paths, target):
        try:
            if self.nodes.get(tree) != node or node is None:
                raise ValueError("Stage Manager changed. Select the assets again.")
            moved = self.move_under_parent(tree.model(), node, paths, target)
            if moved:
                node.parent().setSelection(moved)
                self.samples.pop(tree, None)
                self.sync(tree, node, moved)
            hou.ui.setStatusMessage(f"Stage Manager Pro: Moved {len(moved)} prim(s).")
        except (hou.Error, ValueError) as exc:
            hou.ui.displayMessage(str(exc), title="Stage Manager Pro")

    def move_under_parent(self, proxy, node, paths, target):
        source = proxy.sourceModel()
        parent_index = source.getIndexForPath(target)
        if parent_index is None or not parent_index.isValid():
            raise ValueError("The target is no longer in the Stage Manager tree.")
        stage = node.stage()
        parent = stage.GetPrimAtPath(target)
        if target != "/" and (not parent or parent.IsInstance() or parent.IsInstanceProxy() or parent.IsInstanceable()):
            raise ValueError("Choose a parent that can contain editable children.")
        if source.data(parent_index.siblingAtColumn(Column.INSTANCEABLE), QtCore.Qt.UserRole):
            raise ValueError("An instanceable prim cannot be used as the parent.")
        if any(target == path or target.startswith(path + "/") for path in paths):
            raise ValueError("Choose a parent outside the selected subtrees.")

        selected = set(paths)
        indexes, destinations = [], {}
        layer = node.activeLayer()
        for path in paths:
            parts = path.split("/")
            if any("/".join(parts[:i]) in selected for i in range(2, len(parts))):
                continue
            if target.rstrip("/") == path.rsplit("/", 1)[0]:
                continue
            index = source.getIndexForPath(path)
            if index is None or not index.isValid() or not layer.GetPrimAtPath(path):
                raise ValueError(f"Cannot move this prim in the active layer: {path}")
            destination = target.rstrip("/") + "/" + parts[-1]
            if destination in destinations or stage.GetPrimAtPath(destination) or layer.GetPrimAtPath(destination):
                raise ValueError(f"The destination already exists: {destination}")
            self.world_transform(stage, path)
            indexes.append(index)
            destinations[destination] = path
        if not indexes:
            return ()

        delta = node.parm("delta")
        pending = node.parm("viewerstatedelta")
        if delta is None or pending is None or delta.isLocked() or pending.isLocked():
            raise ValueError("The Stage Manager transform parameters are not writable.")
        with hou.undos.group("Stage Manager Pro: Parent Prims"):
            if pending.eval() is not None:
                delta.set(pending.eval())
                if pending.eval() is not None:
                    pending.set(None)
            stage = node.stage()
            world = {dest: self.world_transform(stage, old) for dest, old in destinations.items()}
            storage = SceneGraphClipboard()
            source.cutBranches(indexes, storage)
            source.pasteBranches(parent_index, -1, storage)
            stage = node.stage()
            geometry = edit_common.createValidDeltaGeo(delta.eval()).freeze()
            points = edit_common.getOrCreatePoints(geometry, list(destinations))
            for dest, point in zip(destinations, points):
                current = self.world_transform(stage, dest)
                previous_delta = hou.Matrix4(point.attribValue(edit_common.XFORM_ATTR))
                base = previous_delta.inverted() * current
                point.setAttribValue(edit_common.XFORM_ATTR, (world[dest] * base.inverted()).asTuple())
            delta.set(geometry)
        return tuple(destinations)

    def catalog_replacement(self, tree, event, dropping):
        if (not event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier
                or not event.mimeData().hasFormat(hou.qt.mimeType.asset)):
            return False
        model = tree.model()
        index = tree.indexAt(event.position().toPoint())
        target = model.getPath(index)
        if not target or target == "/":
            return False
        selected = {model.getPath(row) for row in tree.selectionModel().selectedRows()} - {None, "/"}
        paths = tuple(sorted(selected)) if target in selected else (target,)
        if not dropping:
            hou.ui.setStatusMessage(f"Stage Manager Pro: Ctrl-drop to replace {len(paths)} asset(s).")
            return False

        data = bytes(event.mimeData().data(hou.qt.mimeType.asset))
        node = self.nodes.get(tree)
        # This is a copy from the catalog. The scene edit runs after Qt
        # finishes the drag, so the tree can safely refresh afterwards.
        event.setDropAction(QtCore.Qt.DropAction.CopyAction)
        event.accept()
        QtCore.QTimer.singleShot(0, self.scope.guard(lambda: self.replace_catalog_assets(tree, node, paths, data)))
        return True

    def replace_catalog_assets(self, tree, node, paths, data):
        def load_asset():
            assets = assetutils.getInfoFromAssetJsonData(data.decode("utf-8"))
            if len(assets) != 1:
                raise ValueError("Drag one replacement asset from the Asset Catalog.")
            return assets[0]

        self.replace_assets(tree, node, paths, load_asset)

    def add_catalog_replace_action(self, tree, paths, menu):
        try:
            [(gallery, _), *_] = self.catalogs_for_tree(tree)
            ids = gallery.getSelectedIds()
            if len(ids) != 1:
                raise ValueError("Select one card in Asset Catalog")
            model = gallery.modelAsGallery()
            data = hou.AssetGalleryDataSource(model.sourceIdentifier(), model.sourceArgs())
            ident = ids[0]
            label = data.label(ident)
            if not label:
                raise ValueError("Select a named asset in Asset Catalog")
        except (hou.Error, ValueError, TypeError, RuntimeError):
            action = menu.addAction("Replace Asset (Select one card in Asset Catalog)")
            action.setEnabled(False)
            return

        def load_asset():
            error = data.prepareItemForUse(ident)
            if error:
                raise ValueError(str(error))
            return {"srcpath": data.filePath(ident), "data": data.blindData(ident), "label": label}

        node = self.nodes.get(tree)
        menu.addAction(
            "Replace with " + label.replace("&", "&&"),
            self.scope.guard(lambda: self.replace_assets(tree, node, paths, load_asset)),
        )

    def replace_assets(self, tree, node, paths, load_asset):
        try:
            if node is None or self.nodes.get(tree) != node or tree.model().sourceModel().source_node != node:
                raise ValueError("Stage Manager changed. Select the targets again.")
            asset = load_asset()
            file_path = hou.text.collapseCommonVars(asset["srcpath"])
            if not file_path:
                raise ValueError("The replacement asset has no source file.")
            variants = json.loads(asset["data"]).get("variants", {}) if asset.get("data") else {}
            source = tree.model().sourceModel()
            layer = node.activeLayer()
            rows = []
            for path in paths:
                index = source.getIndexForPath(path)
                if index is None or not index.isValid() or not layer.GetPrimAtPath(path):
                    raise ValueError(f"Cannot replace this prim in the active layer: {path}")
                branch = index.internalPointer()
                if branch.getData(Column.KIND) == Kind.group.value or not branch.getData(Column.REF_FILE_PATH):
                    raise ValueError(f"Select referenced assets to replace. This row has no replaceable reference: {path}")
                rows.append(index)

            changes = {Column.REF_FILE_PATH: file_path, Column.REF_PRIM_PATH: "", Column.VARIANT_SETS: variants}
            originals = [{column: index.internalPointer().getData(column) for column in changes} for index in rows]
            with hou.undos.group("Stage Manager Pro: Replace Assets"):
                try:
                    for index in rows:
                        for column, value in changes.items():
                            index.internalPointer().setData(column, value)
                    source._updateNodeSetPrimData(rows, ChangeType.EDIT, set_ref_file_path=True)
                except Exception:
                    for index, values in zip(rows, originals):
                        if index.isValid():
                            for column, value in values.items():
                                index.internalPointer().setData(column, value)
                    raise

            node.parent().setSelection(paths)
            self.samples.pop(tree, None)
            self.sync(tree, node, paths)
            hou.ui.setStatusMessage(f"Stage Manager Pro: Replaced {len(paths)} asset(s) with {asset['label']}.")
        except (hou.Error, ValueError, TypeError, KeyError) as exc:
            hou.ui.displayMessage(str(exc), title="Stage Manager Pro")

    def add_similar_menu(self, tree, sample, menu):
        submenu = QtWidgets.QMenu("Select Similar", menu)
        menu.addMenu(submenu)
        node = self.nodes.get(tree)
        for label, with_variants in (("Same Reference File", False), ("Same Reference File and Variants", True)):
            action = submenu.addAction(label)
            action.setEnabled(sample is not None)
            action.triggered.connect(self.scope.guard(
                lambda checked=False, with_variants=with_variants: self.select_similar(tree, node, sample, with_variants)
            ))

    @staticmethod
    def reference_key(branch, layer, cache):
        file_path = branch.getData(Column.REF_FILE_PATH)
        if not file_path:
            return None
        if file_path in cache:
            return cache[file_path]
        cache[file_path] = StageManagerBridge.asset_path_key(file_path, layer)
        return cache[file_path]

    @staticmethod
    def asset_path_key(file_path, layer=None):
        expanded = hou.text.expandString(file_path)
        anchored = Sdf.ComputeAssetPathRelativeToLayer(layer, expanded) if layer is not None else expanded
        resolved = str(Ar.GetResolver().Resolve(anchored))
        identity = resolved or anchored
        return os.path.normcase(os.path.normpath(identity)) if os.path.isabs(identity) else identity

    @staticmethod
    def variant_key(stage, path):
        prim = stage.GetPrimAtPath(path)
        if not prim:
            return None
        sets = prim.GetVariantSets()
        return tuple(sorted((name, sets.GetVariantSelection(name)) for name in sets.GetNames()))

    def select_similar(self, tree, node, sample, with_variants):
        try:
            source = tree.model().sourceModel()
            if node is None or self.nodes.get(tree) != node or source.source_node != node:
                raise ValueError("Stage Manager changed. Reopen the context menu.")
            sample_index = source.getIndexForPath(sample)
            if sample_index is None or not sample_index.isValid():
                raise ValueError("The sample is no longer in the Stage Manager tree.")
            layer = node.activeLayer()
            stage = node.stage()
            matches = []
            references = {}
            with Ar.ResolverContextBinder(stage.GetPathResolverContext()):
                file_key = self.reference_key(sample_index.internalPointer(), layer, references)
                if file_key is None:
                    raise ValueError("Choose an asset with a reference file.")
                variants = self.variant_key(stage, sample) if with_variants else None
                parents = [QtCore.QModelIndex()]
                while parents:
                    parent = parents.pop()
                    for row in range(source.rowCount(parent)):
                        index = source.index(row, 0, parent)
                        parents.append(index)
                        if self.reference_key(index.internalPointer(), layer, references) == file_key:
                            path = source.getPath(index)
                            if not with_variants or self.variant_key(stage, path) == variants:
                                matches.append(path)
            matches = tuple(matches)
            node.parent().setSelection(matches)
            self.samples.pop(tree, None)
            self.sync(tree, node, matches)
            hou.ui.setStatusMessage(f"Stage Manager Pro: Selected {len(matches)} matching asset(s).")
        except (hou.Error, ValueError) as exc:
            hou.ui.displayMessage(str(exc), title="Stage Manager Pro")

    def add_reveal_action(self, tree, sample, menu):
        node = self.nodes.get(tree)
        action = menu.addAction(
            "Reveal in Asset Catalog",
            self.scope.guard(lambda: self.reveal_asset(tree, node, sample)),
        )
        action.setEnabled(sample is not None)

    def reveal_asset(self, tree, node, sample):
        try:
            source = tree.model().sourceModel()
            if node is None or self.nodes.get(tree) != node or source.source_node != node:
                raise ValueError("Stage Manager changed. Reopen the context menu.")
            index = source.getIndexForPath(sample)
            if index is None or not index.isValid():
                raise ValueError("The asset is no longer in the Stage Manager tree.")
            file_path = index.internalPointer().getData(Column.REF_FILE_PATH)
            if not file_path:
                raise ValueError("Choose a row with a reference file.")

            stage = node.stage()
            variants = dict(self.variant_key(stage, sample) or ())
            context = stage.GetPathResolverContext()
            with Ar.ResolverContextBinder(context):
                key = self.asset_path_key(file_path, node.activeLayer())
            catalogs = self.catalogs_for_tree(tree)
            self.reveal_catalog_card(catalogs, key, file_path, variants, context)
        except (hou.Error, ValueError, TypeError, RuntimeError) as exc:
            hou.ui.displayMessage(str(exc), title="Stage Manager Pro")

    @staticmethod
    def catalogs_for_tree(tree):
        panel = tree.parentWidget()
        while panel is not None and not isinstance(panel, StageManagerPanel):
            panel = panel.parentWidget()
        if panel is not None:
            return [(panel.asset_catalog_tab, panel)]

        windows = [widget for widget in QtWidgets.QApplication.allWidgets()
                   if isinstance(widget, AssetCatalogWindow)]
        windows.sort(key=lambda widget: not widget.isVisible())
        if not windows:
            raise ValueError("No Asset Catalog was found for this Scene Graph.")
        return [(window._ag, window) for window in windows]

    @staticmethod
    def show_catalog(gallery, owner):
        if isinstance(owner, StageManagerPanel):
            tools = owner.tools_widget
            if tools.indexOf(gallery) < 0:
                tools.addTab(gallery, "Asset Catalog")
                owner.main_toolbar.source_asset_catalog_action.setChecked(True)
            tools.show()
            tools.setCurrentWidget(gallery)
        elif not owner.isVisible() and owner._panetab is not None:
            owner._panetab.setIsCurrentTab()

    def reveal_catalog_card(self, catalogs, key, file_path, variants, context):
        try:
            matches = []
            with Ar.ResolverContextBinder(context):
                for gallery, owner in catalogs:
                    model = gallery.modelAsGallery()
                    if model is None or not model.sourceIdentifier():
                        continue
                    data = hou.AssetGalleryDataSource(model.sourceIdentifier(), model.sourceArgs())
                    for ident in data.itemIds():
                        path = data.filePath(ident)
                        if path and self.asset_path_key(path) == key:
                            options = self.catalog_card_variants(data, ident)
                            matches.append((gallery, owner, ident, data.label(ident), options))
                    if matches:
                        break

            if not matches:
                raise ValueError(f"No matching card in the open Asset Catalog.\nReference: {file_path}")
            scored = [(len(options), i) for i, (_, _, _, _, options) in enumerate(matches)
                      if all(variants.get(name) == value for name, value in options.items())]
            if scored:
                best = max(score for score, _ in scored)
                candidates = [matches[i] for score, i in scored if score == best]
            else:
                candidates = matches

            if len(candidates) > 1:
                labels = [label + ("  (" + ", ".join(f"{name}={value}" for name, value in sorted(options.items())) + ")"
                                   if options else "")
                          for _, _, _, label, options in candidates]
                choices = hou.ui.selectFromList(labels, exclusive=True, title="Reveal in Asset Catalog")
                if not choices:
                    return
                gallery, owner, ident, label, _ = candidates[choices[0]]
            else:
                gallery, owner, ident, label, _ = candidates[0]

            self.show_catalog(gallery, owner)
            if not self.select_catalog_card(gallery, ident):
                raise ValueError(f"Found {label}, but its card is hidden. Clear the Catalog filters or open its folder and try again.")
            hou.ui.setStatusMessage(f"Stage Manager Pro: Selected {label} in Asset Catalog.")
        except (hou.Error, ValueError, TypeError, RuntimeError) as exc:
            hou.ui.displayMessage(str(exc), title="Stage Manager Pro")

    @staticmethod
    def catalog_card_variants(data, ident):
        raw = data.blindData(ident)
        try:
            decoded = json.loads(raw) if raw else {}
        except (ValueError, TypeError):
            return {}
        options = decoded.get("variants") if isinstance(decoded, dict) else None
        return options if isinstance(options, dict) else {}

    @staticmethod
    def select_catalog_card(gallery, ident):
        model = gallery.modelAsGallery()
        item = model.getIndexByItemId(ident)
        if not item.isValid():
            return False
        views = [view for view in gallery.findChildren(QtWidgets.QAbstractItemView)
                 if view.objectName() in ("QT_AssetGalleryView", "QT_AssetGallerySplitView", "QT_AssetGalleryTreeView")]
        for view in views:
            if not view.isVisibleTo(gallery):
                continue
            current_model = view.model()
            proxies = []
            while isinstance(current_model, QtCore.QAbstractProxyModel) and current_model != model:
                proxies.append(current_model)
                current_model = current_model.sourceModel()
            if current_model != model:
                continue
            index = item
            for proxy in reversed(proxies):
                index = proxy.mapFromSource(index)
            if not index.isValid():
                continue
            if isinstance(view, QtWidgets.QTreeView):
                parent = index.parent()
                while parent.isValid():
                    view.expand(parent)
                    parent = parent.parent()
            view.setCurrentIndex(index)
            view.selectionModel().select(
                index, QtCore.QItemSelectionModel.SelectionFlag.ClearAndSelect |
                QtCore.QItemSelectionModel.SelectionFlag.Rows
            )
            view.scrollTo(index, QtWidgets.QAbstractItemView.ScrollHint.PositionAtCenter)
            return ident in gallery.getSelectedIds()
        return False
