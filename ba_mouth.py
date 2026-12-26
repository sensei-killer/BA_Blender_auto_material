"""Bind the mouth atlas to one character's existing EyeMouth patch."""

from collections import defaultdict
from math import floor, pi

from mathutils import Matrix, Vector
import bpy

if __package__:
    from . import ba_head_follow as follow
    from . import ba_control_templates as templates
    from .ba_face_controls import MOUTH_BOARD_DROP, FaceControlError, board_frame, face_frame
    from .ba_rigify_state import ConversionRecoveryError
    from .ba_utils import material_name_key
else:
    import ba_head_follow as follow
    import ba_control_templates as templates
    from ba_face_controls import MOUTH_BOARD_DROP, FaceControlError, board_frame, face_frame
    from ba_rigify_state import ConversionRecoveryError
    from ba_utils import material_name_key


class MouthError(RuntimeError):
    """No safe mouth binding is possible for this selection."""


MAIN, SELECT = "mouth_main", "mouth_select"
CONTROLS = (MAIN, SELECT)
CARD = "_ba_mouth_card"
COLLECTION = "BA Mouth Controls"


def is_board(obj):
    """Only the two-bone legacy/template rig, never the character itself."""
    return (obj is not None and obj.type == 'ARMATURE'
            and len(obj.data.bones) == 2 and all(n in obj.data.bones for n in CONTROLS))


def is_card(obj):
    return obj.type == 'MESH' and (obj.get(CARD) or is_board(obj.parent))


def _selection(context):
    if context.mode not in {'OBJECT', 'POSE'}:
        raise MouthError("Add mouth controls in Object or Pose Mode")
    rigs = set()
    meshes = []
    for obj in context.selected_objects:
        if is_board(obj) and obj.parent and obj.parent.type == 'ARMATURE':
            rigs.add(obj.parent)
        elif obj.type == 'ARMATURE' and not is_board(obj):
            rigs.add(obj)
        elif obj.type == 'MESH' and not is_card(obj):
            rig = obj.find_armature()
            if rig and not is_board(rig):
                rigs.add(rig)
                meshes.append(obj)
    if len(rigs) != 1:
        raise MouthError("Select one character armature or its bound body mesh")
    rig = rigs.pop()
    if not meshes:
        meshes = [o for o in context.visible_objects
                  if o.type == 'MESH' and not is_card(o) and o.find_armature() == rig]
    return rig, meshes


def _islands(mesh, slots):
    """Walk only faces using EyeMouth, never through neighboring skin materials."""
    by_vertex = defaultdict(list)
    remaining = set()
    for face in mesh.polygons:
        if face.material_index in slots:
            remaining.add(face.index)
            for vertex in face.vertices:
                by_vertex[vertex].append(face.index)
    while remaining:
        pending = [remaining.pop()]
        faces, vertices = [], set()
        while pending:
            index = pending.pop()
            faces.append(index)
            for vertex in mesh.polygons[index].vertices:
                if vertex in vertices:
                    continue
                vertices.add(vertex)
                for neighbor in by_vertex[vertex]:
                    if neighbor in remaining:
                        remaining.remove(neighbor)
                        pending.append(neighbor)
        yield faces, vertices


def _mouth_grid(mesh, faces, vertices, to_face):
    triangles = sum(len(mesh.polygons[i].vertices) - 2 for i in faces)
    if (len(vertices), triangles) in {(25, 32), (47, 66)}:
        return True
    if triangles != 32 or not 25 < len(vertices) <= 96:
        return False
    # FBX can split a grid vertex at a seam. Compare in eye-span units;
    # never weld the mesh or change its per-loop UVs.
    unique = []
    for index in vertices:
        point = to_face @ mesh.vertices[index].co
        if all((point - other).length > 1e-5 for other in unique):
            unique.append(point)
    return len(unique) == 25


def _near_mesh_eyes(mesh, bone_groups, to_face, center):
    # Some imported head meshes have different axes from the skeleton.
    # Only trust a second frame if BOTH pupil landmarks moved with the patch.
    eyes = {"bip001 xtra_eyel": [], "bip001 xtra_eyer": []}
    for vertex in mesh.vertices:
        for group in vertex.groups:
            name = bone_groups.get(group.group)
            if name in eyes and group.weight > 0.5:
                eyes[name].append(vertex.co)
    if not all(eyes.values()):
        return False
    left, right = (to_face @ (sum(points, Vector()) / len(points)) for points in eyes.values())
    axis = left - right
    midpoint = (left + right) * 0.5
    delta = center - midpoint
    return (0.5 < axis.length < 1.3 and midpoint.length > 2
            and abs(delta.dot(axis.normalized())) < 0.15 and 0.2 < delta.length < 1.0)


def _matches(obj, faces, vertices, uv, to_face, bone_groups):
    mesh = obj.data
    # The template halves the original quarter-atlas UVs into one 8x8 cell.
    coords = [uv.data[i].uv for f in faces for i in mesh.polygons[f].loop_indices]
    bounds = [(min(axis), max(axis)) for axis in zip(*coords)]
    if not all(0 <= lo < 0.125 < hi <= 0.25 for lo, hi in bounds):
        return False
    center = sum((mesh.vertices[i].co for i in vertices), Vector()) / len(vertices)
    offset = to_face @ center
    in_face = abs(offset.x) <= 0.2 and abs(offset.z) <= 0.75 and -1.4 < offset.y < -0.1

    # Selection masks and other non-bone vertex groups do not affect skinning.
    weights = defaultdict(float)
    for index in vertices:
        for group in mesh.vertices[index].groups:
            if group.weight > 0.01 and group.group in bone_groups:
                weights[bone_groups[group.group]] += group.weight
    anchors = {'bip001 head', 'def-spine.006', 'bone_mouth'}
    if not weights:
        return False
    exclusive = weights.keys() <= anchors
    if exclusive and in_face and 'bone_mouth' in weights:
        return True
    if not _mouth_grid(mesh, faces, vertices, to_face):
        return False
    if exclusive and in_face and len(vertices) == 25:
        return True

    # Mixed skinning and nonstandard meshes need the actual mouth atlas footprint.
    (u0, u1), (v0, v1) = bounds
    if not (u0 < 0.03 and u1 > 0.22 and v0 < 0.10 and v1 > 0.18):
        return False
    anchored = sum(weight for name, weight in weights.items() if name in anchors)
    if anchored < 0.6 * sum(weights.values()):
        return False
    return in_face or (exclusive and offset.length > 2 and _near_mesh_eyes(mesh, bone_groups, to_face, offset))


def find_patch(rig, meshes):
    """Return stable face indices across Rigify's mesh copy and weight remap."""
    try:
        span, eyes, frame = face_frame(rig)
    except FaceControlError as exc:
        raise MouthError(str(exc)) from exc
    world_to_face = (Matrix.Scale(1 / span, 4) @ frame.transposed().to_4x4()
                     @ Matrix.Translation(-eyes) @ rig.matrix_world.inverted_safe())
    candidates = []
    for obj in meshes:
        if obj.find_armature() != rig:
            continue
        slots = {i for i, slot in enumerate(obj.material_slots)
                 if material_name_key(slot.name).lower().endswith('_eyemouth')}
        if not slots:
            continue
        uv = next((layer for layer in obj.data.uv_layers if layer.active_render), None)
        if uv is None:
            continue
        to_face = world_to_face @ obj.matrix_world
        bone_groups = {g.index: g.name.lower() for g in obj.vertex_groups if g.name in rig.data.bones}
        for faces, vertices in _islands(obj.data, slots):
            if _matches(obj, faces, vertices, uv, to_face, bone_groups):
                candidates.append((obj, faces))
    if not candidates:
        raise MouthError("No matching EyeMouth patch found on this character")
    if len(candidates) != 1:
        raise MouthError("Multiple mouth patches found; select just one body mesh")
    obj, faces = candidates[0]
    if obj.library or obj.data.library or not obj.is_editable or obj.data.is_editmode:
        raise MouthError("Mouth setup requires an editable local mesh in Object Mode")
    return obj, faces


def _selector_targets(group):
    if not group.animation_data:
        return
    for curve in group.animation_data.drivers:
        for variable in curve.driver.variables:
            if variable.type == 'TRANSFORMS' and variable.targets[0].bone_target == 'mouth_select':
                yield variable.targets[0]


def _selector_node(material):
    if material and material.node_tree:
        return next((n for n in material.node_tree.nodes if n.type == 'GROUP'
                     and n.node_tree and material_name_key(n.node_tree) == 'ba_mouth'), None)


def _board_parts(collection):
    board = next((o for o in collection.objects if is_board(o)), None)
    card = next((o for o in collection.objects if o.type == 'MESH' and o.parent == board), None)
    if not board or not card:
        raise MouthError("Invalid mouth board template")
    material = next((m for m in card.data.materials if m and material_name_key(m) == 'Mouth'), None)
    node = _selector_node(material)
    if not node:
        raise MouthError("Missing Mouth material in the board template")
    axes = {t.transform_type for t in _selector_targets(node.node_tree) if t.id == board}
    if axes != {'LOC_X', 'LOC_Y'}:
        raise MouthError("The mouth template is missing its selector drivers")
    return board, card, material


def _rest_parent(head):
    # Blender bone parenting starts at the tail, not the head.
    return head.matrix_local @ Matrix.Translation((0, head.length, 0))


def migrate_boards(source, target):
    """Reparent in rest space before general migration bakes the current head pose."""
    for board in source.children:
        if not is_board(board) or board.parent_type != 'BONE' or board.parent_bone != 'Bip001 Head':
            continue
        old = source.matrix_world @ _rest_parent(source.data.bones[board.parent_bone])
        new = target.matrix_world @ _rest_parent(target.data.bones['DEF-spine.006'])
        inverse = new.inverted() @ old @ board.matrix_parent_inverse
        board.parent = target
        board.parent_bone = 'DEF-spine.006'
        board.matrix_parent_inverse = inverse


def _organize(rig):
    collection = rig.data.collections.get(COLLECTION) or rig.data.collections.new(COLLECTION)
    for name in CONTROLS:
        bone = rig.data.bones[name]
        for old in list(bone.collections):
            old.unassign(bone)
        collection.assign(bone)


def _attach_card(card, rig):
    # Bone parenting starts at the tail. The template atlas lies in XZ.
    master = rig.data.bones[MAIN]
    side = rig.data.bones[SELECT].length * 8
    card[CARD] = True
    card.parent = rig
    card.parent_type = 'BONE'
    card.parent_bone = MAIN
    card.matrix_parent_inverse = Matrix.Translation((0, -master.length, 0))
    card.matrix_basis = Matrix.Rotation(-pi / 2, 4, 'X') @ Matrix.Scale(side, 4)
    card.hide_render = True


def _place_board(state, template):
    context, rig = state.context, state.armature
    span, center, frame = board_frame(rig)
    head = rig.data.bones.get('DEF-spine.006') or rig.data.bones.get('Bip001 Head')
    if not head:
        raise MouthError("No compatible head bone found")
    head_name = head.name
    cell = span * 1.8 / 8
    center -= frame.col[1] * (span * MOUTH_BOARD_DROP)
    templates.link_widgets(state, template, CONTROLS)
    templates.activate(context, rig, 'EDIT')
    edit = rig.data.edit_bones
    for name in CONTROLS:
        bone = edit.new(name)
        state.new_bones.append(bone.name)
        bone.parent = edit[head_name if name == MAIN else MAIN]
        bone.use_deform = False
        bone.head = center if name == MAIN else center + frame @ Vector((-3.5 * cell, 3.5 * cell, 0))
        bone.tail = bone.head + frame.col[1] * cell
        bone.align_roll(frame.col[2])
    bpy.ops.object.mode_set(mode='OBJECT')
    _organize(rig)
    templates.copy_colors(template, rig, CONTROLS)
    for name in CONTROLS:
        src, pose = template.pose.bones[name], rig.pose.bones[name]
        pose.custom_shape = src.custom_shape
        pose.custom_shape_wire_width = src.custom_shape_wire_width
        pose.custom_shape_scale_xyz = (8, 8, 8) if name == MAIN else (1, 1, 1)
        pose.use_custom_shape_bone_size = True
    _limit_selector(rig)
    follow.ensure(context, rig, MAIN)
    state.new_bones.append(follow.PIVOTS[MAIN])


def _limit_selector(rig):
    pose = rig.pose.bones[SELECT]
    pose.lock_location = (False, False, True)
    pose.lock_rotation = pose.lock_scale = (True, True, True)
    pose.lock_rotation_w = True
    c = pose.constraints.new('LIMIT_LOCATION')
    c.name = "BA Mouth Atlas"
    c.owner_space = 'LOCAL'
    c.use_transform_limit = True
    c.use_min_x = c.use_min_y = c.use_min_z = True
    c.use_max_x = c.use_max_y = c.use_max_z = True
    c.max_x = 7 * pose.bone.length
    c.min_y = -c.max_x


def _bind_selector(group, rig):
    # TRANSFORM_SPACE reads raw local channels, even beyond the limit constraint.
    # Select the nearest cell and clamp both ends before the shader's modulo.
    cell = rig.data.bones[SELECT].length
    for curve in group.animation_data.drivers:
        driver = curve.driver
        for var in driver.variables:
            target = var.targets[0]
            if var.type != 'TRANSFORMS' or target.bone_target != SELECT:
                continue
            target.id = rig
            sign = '-' if target.transform_type == 'LOC_Y' else ''
            driver.expression = f"min(7,max(0,floor({sign}{var.name}/{cell:.10g}+0.5)))"


class MouthBuildState(templates.ControlBuildState):
    def __init__(self, context, rig):
        super().__init__(context, rig)
        self.collections = set(rig.data.collections.keys())

    def rollback(self):
        if not self.new_bones:
            return
        rig = self.armature
        templates.activate(self.context, rig)
        # Unlink the temporary card and selector drivers before removing their bones.
        self.remove_imports()
        if follow.PIVOTS[MAIN] in self.new_bones:
            follow.remove_driver(rig, MAIN)
        templates.activate(self.context, rig, 'EDIT')
        for name in reversed(self.new_bones):
            bone = rig.data.edit_bones.get(name)
            if bone:
                rig.data.edit_bones.remove(bone)
        bpy.ops.object.mode_set(mode='OBJECT')
        for name in (COLLECTION, follow.COLLECTION):
            col = rig.data.collections.get(name)
            if col and not col.bones and name not in self.collections:
                rig.data.collections.remove(col)


def _check_rig(rig):
    if rig.library or rig.data.library or not rig.is_editable or rig.data.users != 1 or not rig.visible_get():
        raise MouthError("Mouth controls require a visible, editable, single-user armature")
    if any(n in rig.data.bones for n in (*CONTROLS, follow.PIVOTS[MAIN])):
        raise MouthError("Conflicting mouth bones on this character")


def _remove_rig(board):
    data = board.data
    bpy.data.objects.remove(board, do_unlink=True)
    if not data.users:
        bpy.data.armatures.remove(data)


def install_patch(context, rig, patch):
    _check_rig(rig)
    obj, faces = patch
    original = obj.data
    old_slots = [(i, original.polygons[i].material_index) for i in faces]
    slot = len(original.materials)
    state = MouthBuildState(context, rig)
    try:
        collection = templates.append_collection('mouth', state.imported, ('materials', 'node_groups', 'images'))
        board, card, material = _board_parts(collection)
        _place_board(state, board)
        _bind_selector(_selector_node(material).node_tree, rig)
        card.modifiers.clear()
        card.vertex_groups.clear()
        _attach_card(card, rig)
        _remove_rig(board)
        context.scene.collection.children.link(collection)
        if original.users > 1:
            obj.data = original.copy()
        obj.data.materials.append(material)
        for i in faces:
            obj.data.polygons[i].material_index = slot
        obj.data.update()
        state.restore_context()
    except Exception as exc:
        try:
            if obj.data != original:
                copy = obj.data
                obj.data = original
                bpy.data.meshes.remove(copy)
            elif len(original.materials) > slot:
                for i, index in old_slots:
                    original.polygons[i].material_index = index
                original.materials.pop(index=slot)
                original.update()
            errors = state.recover()
            if errors:
                raise RuntimeError('; '.join(errors))
        except Exception as recovery:
            raise ConversionRecoveryError(f"Mouth setup failed: {exc}; rollback failed: {recovery}") from exc
        raise MouthError(f"Mouth setup failed: {exc}") from exc


def existing_board(rig):
    boards = [o for o in rig.children if is_board(o) or o.get(CARD)]
    if len(boards) > 1:
        raise MouthError("Multiple mouth boards found on this character")
    if boards and not is_board(boards[0]):
        if (not all(n in rig.data.bones for n in CONTROLS)
                or rig.data.bones[SELECT].parent != rig.data.bones[MAIN]
                or boards[0].parent_bone != MAIN):
            raise MouthError("Incomplete mouth controls on this character")
    return boards[0] if boards else None


def _binding(rig, meshes):
    bindings = [(slot, node) for obj in meshes if not is_card(obj) and obj.find_armature() == rig
                for slot in obj.material_slots if (node := _selector_node(slot.material))]
    if len(bindings) != 1:
        raise MouthError("Existing board needs exactly one bound Mouth material")
    slot, node = bindings[0]
    targets = list(_selector_targets(node.node_tree))
    if {t.transform_type for t in targets} != {'LOC_X', 'LOC_Y'}:
        raise MouthError("Existing mouth material has incomplete selector drivers")
    return slot, node, targets


def ensure_independent(context, rig, card, meshes):
    """Shift+D and Rigify can leave both characters driving the same material."""
    slot, node, targets = _binding(rig, meshes)
    if all(t.id == rig for t in targets):
        return False
    original = slot.material
    slots = [slot] + [s for s in card.material_slots if s.material == original]
    if any(s.link == 'DATA' and s.id_data.data.users > 1 for s in slots):
        raise MouthError("Make the duplicated character mesh single-user before rebinding its mouth")
    material = group = None
    try:
        material = original.copy()
        group = node.node_tree.copy()
        material.node_tree.nodes[node.name].node_tree = group
        _bind_selector(group, rig)
        for s in slots:
            s.material = material
        context.view_layer.update()
    except Exception as exc:
        try:
            for s in slots:
                if s.material == material:
                    s.material = original
            if material:
                bpy.data.materials.remove(material)
            if group:
                bpy.data.node_groups.remove(group)
        except Exception as recovery:
            raise ConversionRecoveryError(f"Mouth rebind failed: {exc}; rollback failed: {recovery}") from exc
        raise MouthError(f"Mouth rebind failed: {exc}") from exc
    return True


def restore_migrated(context, source, rig, card, meshes):
    # Extra bone migration restores rest coordinates but not widgets, pose or constraints.
    _organize(rig)
    templates.copy_colors(source, rig, CONTROLS)
    for name in CONTROLS:
        src, dst = source.pose.bones[name], rig.pose.bones[name]
        dst.rotation_mode = src.rotation_mode
        dst.matrix_basis = src.matrix_basis.copy()
        # Rigify bakes the source object scale into the copied rest bones.
        dst.location = src.location * (dst.bone.length / src.bone.length)
        dst.custom_shape = src.custom_shape
        dst.custom_shape_scale_xyz = src.custom_shape_scale_xyz
        dst.custom_shape_wire_width = src.custom_shape_wire_width
    _limit_selector(rig)
    follow.ensure(context, rig, MAIN, follow.capture(source, MAIN))
    _attach_card(card, rig)
    ensure_independent(context, rig, card, meshes)


def _animated(obj):
    anim = obj.animation_data
    return anim and (anim.action or anim.drivers or anim.nla_tracks)


def upgrade_board(context, board, meshes):
    """Upgrade an unanimated, standalone mouthre without replacing its atlas."""
    rig = board.parent
    _check_rig(rig)
    children = list(board.children)
    if (len(children) != 1 or children[0].type != 'MESH' or board.library or board.data.users != 1
            or _animated(board) or _animated(board.data) or board.constraints
            or any(p.constraints or p.custom_shape for p in board.pose.bones)
            or not board.pose.bones[MAIN].matrix_basis.is_identity):
        raise MouthError("Animated or customized mouth rig left unchanged")
    card = children[0]
    if (card.data.users != 1 or card.library or card.data.library or _animated(card) or card.constraints
            or len(card.modifiers) != 1 or card.modifiers[0].type != 'ARMATURE'
            or card.modifiers[0].object != board or card.vertex_groups.keys() != [MAIN]):
        raise MouthError("Customized mouth atlas left unchanged")
    slot, node, targets = _binding(rig, meshes)
    material, group = slot.material, node.node_tree
    if (any(t.id != board for t in targets) or material.users != 2 or group.users != 1
            or material not in list(card.data.materials) or slot.id_data.data.users != 1
            or len(board.users_collection) != 1 or board.parent_type != 'BONE'
            or bpy.data.user_map(subset={board})[board] - {context.scene, board.users_collection[0], card, group}):
        raise MouthError("Shared or externally referenced mouth rig left unchanged")
    state = MouthBuildState(context, rig)
    active = board.data.bones.active if context.active_object == board else None
    active_name = active.name if active else SELECT
    try:
        collection = templates.append_collection('mouth', state.imported, ('materials', 'node_groups', 'images'))
        template, _, _ = _board_parts(collection)
        _place_board(state, template)
        # Keep the new wire shapes, not a second copy of the template atlas.
        keep = {p.custom_shape for p in template.pose.bones}
        keep.update(o.data for o in list(keep))
        keep.add(templates.widget_collection(context))
        keys = {(o.name, o.as_pointer()) for o in keep}
        templates.remove_imports({k: entries - keys for k, entries in state.imported.items()})
        old = board.pose.bones[SELECT].location
        selector = rig.pose.bones[SELECT]
        selector.location = Vector((floor(old.x * 8) % 8, -(floor(-old.y * 8) % 8), 0)) * selector.bone.length
        state.restore_context()
        ensure_independent(context, rig, card, meshes)
    except Exception as exc:
        errors = state.recover()
        if errors:
            raise ConversionRecoveryError(f"Mouth upgrade failed: {exc}; rollback failed: {errors}") from exc
        raise MouthError(f"Mouth upgrade failed: {exc}") from exc
    try:
        if state.active == board:
            templates.activate(context, rig, state.mode)
            if state.mode == 'POSE':
                pose = rig.pose.bones[active_name]
                rig.data.bones.active = pose.bone
                selection = pose if hasattr(pose, "select") else pose.bone
                selection.select = True
        card.modifiers.clear()
        card.vertex_groups.clear()
        _attach_card(card, rig)
        if not material.users:
            bpy.data.materials.remove(material)
            if not group.users:
                bpy.data.node_groups.remove(group)
        _remove_rig(board)
        context.view_layer.update()
    except Exception as exc:
        raise ConversionRecoveryError(f"Could not finish the mouth upgrade: {exc}") from exc
    return True


def setup_mouth(context):
    rig, meshes = _selection(context)
    board = existing_board(rig)
    if board:
        if is_board(board):
            return upgrade_board(context, board, meshes)
        try:
            follow.capture(rig, MAIN)
        except RuntimeError as exc:
            raise MouthError(str(exc)) from exc
        rebound = ensure_independent(context, rig, board, meshes)
        return follow.ensure(context, rig, MAIN) or rebound
    patch = find_patch(rig, meshes)
    install_patch(context, rig, patch)
    return True
