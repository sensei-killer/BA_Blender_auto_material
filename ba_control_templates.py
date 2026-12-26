"""Append one controller kit, fit it in armature space and join it into the rig."""

from pathlib import Path

import bpy


LIBRARY = Path(__file__).resolve().parent / "shaders" / "ba_node_groups.blend"
WIDGET_SET = "_ba_widgets"
LEGACY_WIDGET_KEYS = ("_ba_eye_widget", "_ba_face_control_widget")


def activate(context, armature, mode="OBJECT"):
    if context.object and context.object.mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="DESELECT")
    armature.select_set(True)
    context.view_layer.objects.active = armature
    if mode != "OBJECT":
        bpy.ops.object.mode_set(mode=mode)


def copy_colors(source, armature, names):
    for name in names:
        if name not in source.data.bones or name not in armature.data.bones:
            continue
        for src, dst in ((source.data, armature.data), (source.pose, armature.pose)):
            original, color = src.bones[name].color, dst.bones[name].color
            color.palette = original.palette
            for key in ("normal", "select", "active"):
                setattr(color.custom, key, tuple(getattr(original.custom, key)))


class ControlBuildState:
    def __init__(self, context, armature):
        self.context, self.armature = context, armature
        self.selected = list(context.selected_objects)
        self.active = context.view_layer.objects.active
        self.mode = self.active.mode if self.active else "OBJECT"
        self.selected_bones = {p.name for p in armature.pose.bones
                               if getattr(p, "select", getattr(p.bone, "select", False))}
        self.active_bone = armature.data.bones.active.name if armature.data.bones.active else None
        self.imported = {}
        self.new_bones = []
        self.join_pending = False

    def recover(self):
        errors = []
        # Until the join, fitting only edits the temporary armature.
        steps = [] if self.join_pending and not self.new_bones else [self.rollback]
        for step in (*steps, self.restore_context, self.remove_imports):
            try:
                step()
            except Exception as exc:
                errors.append(str(exc))
        return errors

    def restore_context(self):
        activate(self.context, self.armature)
        for p in self.armature.pose.bones:
            selection = p if hasattr(p, "select") else p.bone
            selection.select = p.name in self.selected_bones
        bones = self.armature.data.bones
        bones.active = bones.get(self.active_bone) if self.active_bone else None
        bpy.ops.object.select_all(action="DESELECT")
        for obj in self.selected:
            obj.select_set(True)
        self.context.view_layer.objects.active = self.active
        if self.active and self.mode != "OBJECT":
            bpy.ops.object.mode_set(mode=self.mode)
        self.context.view_layer.update()

    def remove_imports(self):
        remove_imports(self.imported)


def remove_imports(imported):
    # Limit cleanup to the append itself, not other objects created during setup.
    for kind, created in imported.items():
        blocks = getattr(bpy.data, kind)
        for block in list(blocks):
            if (block.name, block.as_pointer()) in created:
                blocks.remove(block, do_unlink=True)


def _inventory(kind):
    return {(block.name, block.as_pointer()) for block in getattr(bpy.data, kind)}


def append_collection(name, imported, extra_data=()):
    if not LIBRARY.is_file():
        raise FileNotFoundError(str(LIBRARY))
    kinds = ("objects", "collections", "armatures", "meshes", *extra_data)
    before = {kind: _inventory(kind) for kind in kinds}
    try:
        with bpy.data.libraries.load(str(LIBRARY), link=False) as (src, dst):
            if name not in src.collections:
                raise ValueError("Missing control template: " + name)
            dst.collections = [name]
    finally:
        imported.update({kind: _inventory(kind) - previous for kind, previous in before.items()})
    return dst.collections[0]


def _append(state, name):
    root = append_collection(name, state.imported)
    if not root or len(root.objects) != 1 or root.objects[0].type != "ARMATURE":
        raise ValueError("Invalid control template: " + name)
    state.context.scene.collection.children.link(root)
    state.context.view_layer.update()
    return root, root.objects[0]


def widget_collection(context, state=None):
    scene = context.scene.collection
    for collection in scene.children_recursive:
        if collection.get(WIDGET_SET) and not collection.library:
            return collection
    collection = bpy.data.collections.new("BA Widgets")
    if state is not None:
        state.imported.setdefault("collections", set()).add((collection.name, collection.as_pointer()))
    collection[WIDGET_SET] = True
    scene.children.link(collection)
    return collection


def consolidate_widgets(context):
    """Move only plugin-owned widgets after the enclosing operator succeeds."""
    changed = False
    for old in list(context.scene.collection.children):
        if old.library or old.users != 1 or old.get(WIDGET_SET):
            continue
        if not any(old.get(key) for key in LEGACY_WIDGET_KEYS):
            continue
        shapes = [o for o in old.objects if not o.library and o.type == "MESH"
                  and any(o.get(key) for key in LEGACY_WIDGET_KEYS)]
        if not shapes:
            continue
        dest = widget_collection(context)
        for obj in shapes:
            if obj.name not in dest.objects:
                dest.objects.link(obj)
            old.objects.unlink(obj)
        if not old.objects and not old.children:
            bpy.data.collections.remove(old)
        changed = True
    return changed


def _shape_key(obj):
    return (obj.get("_ba_face_control_widget_role"), tuple(tuple(v.co) for v in obj.data.vertices),
            tuple(tuple(e.vertices) for e in obj.data.edges))


def link_widgets(state, rig, controls):
    # Appending the armature also loads its referenced shapes, without their collection.
    shapes = dict.fromkeys(rig.pose.bones[name].custom_shape for name in controls)
    if any(not obj or obj.type != "MESH" or obj.users_collection for obj in shapes):
        raise ValueError("Missing or invalid control widgets: " + rig.name)
    widgets = widget_collection(state.context, state)
    # Share only identical wire shapes. A locally edited widget belongs to its original rig.
    cache = {_shape_key(obj): obj for obj in widgets.objects
             if obj.type == "MESH" and not obj.modifiers and not obj.data.polygons
             and any(obj.get(key) for key in (*LEGACY_WIDGET_KEYS, "_ba_mouth_widget"))}
    for obj in shapes:
        other = cache.get(_shape_key(obj))
        if other is None:
            widgets.objects.link(obj)
            continue
        for pose in rig.pose.bones:
            if pose.custom_shape == obj:
                pose.custom_shape = other
        if not obj.users:
            mesh = obj.data
            bpy.data.objects.remove(obj)
            if not mesh.users:
                bpy.data.meshes.remove(mesh)


def _merge():
    if bpy.ops.object.join() != {"FINISHED"}:
        raise RuntimeError("Could not join control template")


def join_template(state, name, generated, controls, count, fit, placeholders=()):
    """Fit edits the temporary rig and leaves it in Edit Mode for final validation."""
    context, armature = state.context, state.armature
    state.join_pending = True
    activate(context, armature)
    original = set(armature.data.bones.keys())
    expected = set(generated)
    if original & expected:
        raise ValueError("Conflicting control bones: " + name)
    root, rig = _append(state, name)
    if (rig.data.users != 1 or rig.animation_data or rig.data.animation_data
            or set(rig.data.bones.keys()) != expected.union(placeholders)
            or sum(len(p.constraints) for p in rig.pose.bones) != count):
        raise ValueError("Invalid control bones or constraints: " + name)
    if root.children:
        raise ValueError("Unexpected child collections in control template: " + name)
    rig.matrix_world = armature.matrix_world.copy()
    context.view_layer.update()
    result = fit(context, armature, rig)
    bpy.ops.object.mode_set(mode="OBJECT")
    if set(rig.data.bones.keys()) != expected:
        raise ValueError("Unexpected bones after fitting: " + name)
    link_widgets(state, rig, controls)
    temporary = rig.data.name
    activate(context, armature)
    rig.select_set(True)
    if set(context.selected_objects) != {armature, rig}:
        raise RuntimeError("Could not isolate the armatures for joining")
    try:
        _merge()
    finally:
        state.new_bones.extend(set(armature.data.bones.keys()) - original)
    if set(state.new_bones) != expected or root.objects:
        raise RuntimeError("Incomplete control template join: " + name)
    state.join_pending = False
    orphan = bpy.data.armatures.get(temporary)
    if orphan and not orphan.users:
        bpy.data.armatures.remove(orphan)
    bpy.data.collections.remove(root)
    return result


def verify_links(context, armature, names):
    armature.update_tag()
    context.view_layer.update()
    for name in names:
        for c in armature.pose.bones[name].constraints:
            if hasattr(c, "subtarget") and (c.target != armature or c.subtarget not in armature.data.bones
                                           or not c.is_valid):
                raise ValueError("Broken control constraint: " + name + " / " + c.name)
