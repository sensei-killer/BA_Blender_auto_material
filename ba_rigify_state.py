"""Restore only data touched by a Rigify conversion when a Python step fails."""

from math import pi

import bpy
from mathutils import Matrix, Vector


class ConversionRecoveryError(RuntimeError):
    """Conversion left changes behind that must remain undoable."""


def _closer_to_bind_pose(obj, bones, relative):
    """Check the dominant deform weight against the two possible FBX bind frames."""
    anchors = {g.index: bones[g.name].head_local for g in obj.vertex_groups
               if g.name.startswith("Bip001 ") and g.name in bones}
    used = set()
    current = aligned = 0.0
    count = 0
    for vertex in obj.data.vertices:
        for g in vertex.groups:
            if g.weight > 0.5 and g.group in anchors:
                anchor = anchors[g.group]
                used.add(g.group)
                current += (relative @ vertex.co - anchor).length
                aligned += (vertex.co - anchor).length
                count += 1
                break
    return count >= 32 and len(used) >= 2 and aligned * 3 < current


def mismatched_fbx_meshes(rig, meshes):
    """Identify a duplicated -90 degree X correction, not a normally rotated FBX."""
    bones = rig.data.bones
    lids = ("Bip001 eye_L", "Bip001 eye_R")
    if not all(name in bones for name in lids):
        return []
    span = (bones[lids[0]].head_local - bones[lids[1]].head_local).length
    if span < 1e-5:
        return []
    inverse = rig.matrix_world.inverted_safe()
    quarter_turn = Matrix.Rotation(-pi / 2, 4, 'X')
    candidates = []
    confirmed = False
    for obj in meshes:
        if (obj.type != 'MESH' or obj.parent != rig or obj.parent_type != 'OBJECT'
                or obj.find_armature() != rig or obj.constraints or obj.animation_data
                or not obj.is_editable or obj.library or obj.data.library):
            continue
        relative = inverse @ obj.matrix_world
        if any(abs(x - y) > 1e-4 for a, b in zip(relative, quarter_turn) for x, y in zip(a, b)):
            continue
        if obj.children or not _closer_to_bind_pose(obj, bones, relative):
            continue
        candidates.append(obj)
        if not all(name in obj.vertex_groups for name in lids):
            continue
        # Both lids must be near their own bones only in the unrotated frame.
        for name in lids:
            index = obj.vertex_groups[name].index
            points = [v.co for v in obj.data.vertices if any(g.group == index and g.weight > 0.5 for g in v.groups)]
            if not points:
                break
            center = sum(points, Vector()) / len(points)
            anchor = bones[name].head_local
            if (center - anchor).length > span * 0.2 or (relative @ center - anchor).length < span * 2:
                break
        else:
            confirmed = True
    return candidates if confirmed else []


def align_fbx_meshes(context, rig, meshes):
    affected = mismatched_fbx_meshes(rig, meshes)
    if not affected:
        return None
    original = {obj: obj.matrix_world.copy() for obj in affected}
    try:
        for obj in affected:
            obj.matrix_world = rig.matrix_world
        context.view_layer.update()
    except Exception as exc:
        for obj, matrix in original.items():
            obj.matrix_world = matrix
        context.view_layer.update()
        raise ConversionRecoveryError(f"Could not align FBX meshes: {exc}") from exc
    return "Corrected FBX bind axes: " + ", ".join(obj.name for obj in affected)


def copy_value(value):
    if isinstance(value, bpy.types.ID):
        return value
    if hasattr(value, 'copy'):
        return value.copy()
    if hasattr(value, '__len__') and not isinstance(value, str):
        return tuple(value)
    return value


def constraint_state(constraint):
    values = {}
    for prop in constraint.bl_rna.properties:
        if prop.is_readonly or prop.identifier == 'rna_type' or prop.type == 'COLLECTION':
            continue
        try:
            values[prop.identifier] = copy_value(getattr(constraint, prop.identifier))
        except (AttributeError, TypeError):
            continue
    return constraint, values


def restore_drivers(owner, backup):
    if owner.animation_data:
        for curve in list(owner.animation_data.drivers):
            owner.animation_data.drivers.remove(curve)
    if backup is None or backup.animation_data is None:
        return
    drivers = owner.animation_data_create().drivers
    for original in backup.animation_data.drivers:
        curve = drivers.from_existing(src_driver=original)
        for variable in curve.driver.variables:
            for target in variable.targets:
                if target.id == backup:
                    target.id = owner


class ConversionState:
    def __init__(self, context, source, meshes, weighted_meshes):
        self.context = context
        self.selected = list(context.selected_objects)
        self.active = context.view_layer.objects.active
        self.mode = self.active.mode if self.active else 'OBJECT'
        self.objects_before = set(bpy.data.objects)
        self.collections_before = set(bpy.data.collections)
        self.data_before = {name: set(getattr(bpy.data, name)) for name in ('meshes', 'armatures', 'actions', 'texts')}
        weighted_meshes = set(weighted_meshes)
        touched = set(meshes) | {source}
        touched.update(o for o in bpy.data.objects if o.parent == source or o.get('_ba_owner_rig') == source)
        touched.update(o for o in bpy.data.objects if o.name in ('hair_spec_normal', 'face_light_dot', source.name + '_metarig_auto'))
        self.states = []
        self.driver_trees = set()
        self.drivers = {}
        for obj in touched:
            state = {
                'object': obj, 'name': obj.name, 'data_name': obj.data.name if obj.data else None,
                'parent': obj.parent, 'parent_type': obj.parent_type, 'parent_bone': obj.parent_bone,
                'world': obj.matrix_world.copy(), 'parent_inverse': obj.matrix_parent_inverse.copy(),
                'hidden': obj.hide_get(), 'hide_viewport': obj.hide_viewport, 'hide_render': obj.hide_render,
                'owner': obj.get('_ba_owner_rig'), 'role': obj.get('_ba_control_role'),
                'constraints': [constraint_state(c) for c in obj.constraints],
                'modifiers': [(m, m.name, m.object) for m in obj.modifiers if m.type == 'ARMATURE'],
            }
            if obj in meshes:
                if obj in weighted_meshes:
                    state['mesh'] = obj.data
                    state['groups'] = [(g.name, g.lock_weight) for g in obj.vertex_groups]
                    state['active_group'] = obj.vertex_groups.active_index
                for slot in obj.material_slots:
                    if slot.material and slot.material.node_tree:
                        tree = slot.material.node_tree
                        self.driver_trees.add(tree)
            self.states.append(state)

    def begin(self):
        # Let Blender copy the complete FCurves, including user modifiers/flags.
        for tree in self.driver_trees:
            backup = tree.copy() if tree.animation_data and tree.animation_data.drivers else None
            self.drivers[tree] = backup
        for state in self.states:
            if 'mesh' in state:
                state['object'].data = state['mesh'].copy()

    def rollback(self):
        context = self.context
        errors = []
        try:
            if context.object and context.object.mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
        except RuntimeError as exc:
            errors.append(f'Cannot leave current mode: {exc}')
        for state in self.states:
            obj = state['object']
            try:
                obj.name = state['name']
                if obj.data and state['data_name']:
                    obj.data.name = state['data_name']
                if 'mesh' in state and obj.data != state['mesh']:
                    obj.vertex_groups.clear()
                    for name, locked in state['groups']:
                        obj.vertex_groups.new(name=name).lock_weight = locked
                    obj.data = state['mesh']
                    obj.vertex_groups.active_index = state['active_group']
                previous = {m for m, _, _ in state['modifiers']}
                for mod in list(obj.modifiers):
                    if mod.type == 'ARMATURE' and mod not in previous:
                        obj.modifiers.remove(mod)
                for mod, name, target in state['modifiers']:
                    mod.name, mod.object = name, target
                obj.parent, obj.parent_type, obj.parent_bone = state['parent'], state['parent_type'], state['parent_bone']
                obj.matrix_parent_inverse = state['parent_inverse']
                obj.matrix_world = state['world']
                obj.hide_viewport, obj.hide_render = state['hide_viewport'], state['hide_render']
                obj.hide_set(state['hidden'])
                for key, value in (('_ba_owner_rig', state['owner']), ('_ba_control_role', state['role'])):
                    if value is None:
                        if key in obj:
                            del obj[key]
                    else:
                        obj[key] = value
                old_constraints = {c for c, _ in state['constraints']}
                for constraint in list(obj.constraints):
                    if constraint not in old_constraints:
                        obj.constraints.remove(constraint)
                for constraint, values in state['constraints']:
                    for key, value in values.items():
                        setattr(constraint, key, value)
            except Exception as exc:
                errors.append(f'{state["name"]}: {exc}')
        for tree, drivers in self.drivers.items():
            try:
                restore_drivers(tree, drivers)
            except Exception as exc:
                errors.append(f'{tree.name}: {exc}')
        if not errors:
            for obj in set(bpy.data.objects) - self.objects_before:
                bpy.data.objects.remove(obj, do_unlink=True)
            for collection in set(bpy.data.collections) - self.collections_before:
                bpy.data.collections.remove(collection)
            self.release_new_data(failed=True)
        try:
            bpy.ops.object.select_all(action='DESELECT')
            for obj in self.selected:
                obj.select_set(True)
            context.view_layer.objects.active = self.active
            if self.active and self.mode != 'OBJECT':
                bpy.ops.object.mode_set(mode=self.mode)
            context.view_layer.update()
        except RuntimeError as exc:
            errors.append(f'Cannot restore selection/mode: {exc}')
        return errors

    def release_new_data(self, failed=False):
        for backup in self.drivers.values():
            if backup is not None:
                bpy.data.node_groups.remove(backup)
        self.drivers.clear()
        for name, previous in self.data_before.items():
            collection = getattr(bpy.data, name)
            for item in set(collection) - previous:
                if item.users == 0 or (failed and name == 'texts' and item.use_fake_user and item.users == 1):
                    collection.remove(item)
