"""Planar face controls drive axis-aligned mechanism parents, not deform bones."""

import json
from math import cos, pi, radians, sin

import bpy
from mathutils import Matrix, Vector

if __package__:
    from . import ba_head_follow as follow
    from .ba_control_templates import ControlBuildState, activate, copy_colors, join_template, verify_links, widget_collection
    from .ba_rigify_state import ConversionRecoveryError, constraint_state, copy_value
else:
    import ba_head_follow as follow
    from ba_control_templates import ControlBuildState, activate, copy_colors, join_template, verify_links, widget_collection
    from ba_rigify_state import ConversionRecoveryError, constraint_state, copy_value


FACE_TARGETS = {}
for _side in ("L", "R"):
    for _index in (1, 2):
        FACE_TARGETS[f"Bip001 Xtra_eyeblow{_side}{_index}"] = f"Face_ctrl_brow.{_side}.{_index}"
    FACE_TARGETS[f"Bip001 eye_{_side}"] = f"Face_ctrl_upper.{_side}"
    for _index in (1, 2):
        FACE_TARGETS[f"Bip001 eye_{_side}_{_index}"] = f"Face_ctrl_upper.{_side}.{_index}"
    FACE_TARGETS[f"Bip001 bone_eye_D_{_side}"] = f"Face_ctrl_lower.{_side}"
    for _index in ("01", "02"):
        FACE_TARGETS[f"Bip001 bone_eye_D_{_side}_{_index}"] = f"Face_ctrl_lower.{_side}.{_index}"

CONTROL_TARGETS = {control: target for target, control in FACE_TARGETS.items()}
LID_SEGMENTS = {name for name in FACE_TARGETS if name.endswith(("_1", "_2", "_01", "_02"))}
POSE_TOLERANCE = 5e-5
MCH_NAMES = {target: control.replace("Face_ctrl_", "Face_mch_", 1)
             for target, control in FACE_TARGETS.items()}
GENERATED_NAMES = tuple(CONTROL_TARGETS)
BOARD_BONE_NAME = "Face_ctrl_board"
MOUTH_BOARD_DROP = 1.7
BROW_MASTERS = {side: "Face_ctrl_brow_all." + side for side in ("L", "R")}
BROW_PARENT = {f"Face_ctrl_brow.{side}.{i}": master
               for side, master in BROW_MASTERS.items() for i in (1, 2)}
PAIRED_ROWS = {
    "Face_ctrl_brow_both": tuple(BROW_MASTERS.values()),
    "Face_ctrl_upper_both": ("Face_ctrl_upper.L", "Face_ctrl_upper.R"),
    "Face_ctrl_lower_both": ("Face_ctrl_lower.L", "Face_ctrl_lower.R"),
}
PAIR_TARGETS = {control: master for master, row in PAIRED_ROWS.items() for control in row}
BLINK_CONTROL = "Face_ctrl_blink"
BLINK_GUIDE = "Face_ctrl_blink_guide"
BLINK_BONES = (BLINK_CONTROL, BLINK_GUIDE)
BLINK_LIMIT = "BA Blink Travel"
BLINK_CLOSE = "BA Close Eyes"
BLINK_WIDE = "BA Widen Eyes"
# Fractions of the neutral lid gap. Lash meshes meet before their bone origins do.
BLINK_UPPER_DROP = 0.83
BLINK_LOWER_LIFT = 0.08
BLINK_BROW_DROP = 0.12
BLINK_UPPER_LIFT = 0.20
BLINK_TRAVEL = 0.30
BLINK_LINKS = {
    BLINK_CONTROL: (BLINK_LIMIT,),
    "Face_ctrl_upper_both": (BLINK_CLOSE, BLINK_WIDE),
    "Face_ctrl_lower_both": (BLINK_CLOSE,),
    "Face_ctrl_brow_both": (BLINK_CLOSE,),
}
OPTIONAL_MASTERS = tuple(BROW_MASTERS.values()) + tuple(PAIRED_ROWS) + BLINK_BONES
CONTROL_BONES = (BOARD_BONE_NAME,) + GENERATED_NAMES + OPTIONAL_MASTERS
SETUP_BONES = CONTROL_BONES + tuple(MCH_NAMES.values())
CONSTRAINT_NAME = "BA Face Control"
BROW_CONSTRAINT = "BA Brow Overall"
PAIR_CONSTRAINT = "BA Face Both"
# Mean distance between the two upper lid corners on the hand-tuned CH0333 rig.
REFERENCE_LID_WIDTH = 0.06014423
ROLE_KEY = "_ba_face_control_role"
COLLECTION_KEY = "_ba_face_control_collection"
WIDGET_KEY = "_ba_face_control_widget"
WIDGET_ROLE_KEY = "_ba_face_control_widget_role"
WIDGET_VERSION = 2
BOARD_WIDGET_VERSION = 3
POSE_PROPERTIES = (
    "rotation_mode", "matrix_basis", "lock_location", "lock_rotation",
    "lock_rotation_w", "lock_rotations_4d", "lock_scale", "custom_shape",
    "use_custom_shape_bone_size", "custom_shape_scale_xyz",
    "custom_shape_rotation_euler", "custom_shape_translation", "custom_shape_wire_width",
)
BONE_PROPERTIES = ("use_local_location", "use_inherit_rotation", "inherit_scale", "hide", "hide_select")
ROLE_COLORS = {
    "board": (0.56, 0.72, 0.86), "brow": (0.98, 0.62, 0.16),
    "upper": (0.16, 0.78, 0.68), "lower": (0.94, 0.34, 0.38),
    "blink": (1.0, 0.78, 0.18), "blink_guide": (0.64, 0.8, 0.94),
}


class FaceControlError(RuntimeError):
    """Face controls cannot be created without disturbing existing data."""


class FaceControlRecoveryError(ConversionRecoveryError):
    """An interrupted setup must retain the operator's Undo boundary."""


def _matrix_error(left, right):
    return max(abs(left[i][j] - right[i][j]) for i in range(4) for j in range(4))


def _role_for_control(name):
    if name in BLINK_BONES:
        return "blink" if name == BLINK_CONTROL else "blink_guide"
    return "brow" if "brow" in name else "upper" if "upper" in name else "lower"


def _pose_state(pose_bone):
    return {prop: copy_value(getattr(pose_bone, prop)) for prop in POSE_PROPERTIES}


def _restore_properties(owner, properties):
    for prop, value in properties.items():
        setattr(owner, prop, value)


def _original_parent(armature, target):
    parent = armature.data.bones[target].parent
    if parent and parent.name == MCH_NAMES[target]:
        parent = parent.parent
    return parent.name if parent else None


def _control_parent(armature, target):
    master = BROW_PARENT.get(FACE_TARGETS[target])
    if master and armature.data.bones.get(master):
        return master
    return FACE_TARGETS.get(_original_parent(armature, target), BOARD_BONE_NAME)


def validate_editable(context, armature):
    if armature is None or armature.type != "ARMATURE":
        raise FaceControlError("Select an armature for face controls")
    if armature.library or armature.data.library or not armature.is_editable or armature.data.users != 1:
        raise FaceControlError("Face controls require an editable, local, single-user armature")
    if context.mode not in {"OBJECT", "POSE"}:
        raise FaceControlError("Add face controls in Object or Pose Mode")
    if context.view_layer.objects.get(armature.name) != armature or not armature.visible_get():
        raise FaceControlError("The face-control armature must be visible in the active view layer")


def _targets(armature):
    return {name: control for name, control in FACE_TARGETS.items() if name in armature.data.bones}


def _unused_handles(armature):
    return {handle for name in LID_SEGMENTS if name not in armature.data.bones
            for handle in (FACE_TARGETS[name], MCH_NAMES[name])}


def validate_targets(armature):
    bones = armature.data.bones
    missing = [name for name in FACE_TARGETS if name not in LID_SEGMENTS and name not in bones]
    if missing:
        raise FaceControlError("Missing eyebrow/eyelid bones: " + ", ".join(missing))
    orphaned = sorted(name for name in _unused_handles(armature) if name in bones)
    if orphaned:
        raise FaceControlError("Face handles without target bones: " + ", ".join(orphaned))
    parent = _original_parent(armature, "Bip001 eye_L")
    if parent is None or _original_parent(armature, "Bip001 eye_R") != parent:
        raise FaceControlError("Left and right eyelids must share their original head parent")


def _bone_spec(bone):
    return {"head": bone.head_local.copy(), "length": bone.length,
            "frame": bone.matrix_local.to_quaternion().to_matrix()}


def face_frame(armature):
    """Rest-space landmarks shared by the two facial boards."""
    bones = armature.data.bones
    if "Bip001 eye_L" not in bones or "Bip001 eye_R" not in bones:
        raise FaceControlError("Missing left or right eye landmark")
    left, right = bones["Bip001 eye_L"], bones["Bip001 eye_R"]
    midpoint = (left.head_local + right.head_local) * 0.5
    span = (left.head_local - right.head_local).length
    if span < 1e-5:
        raise FaceControlError("Left and right eye bones must have distinct positions")
    horizontal = (left.head_local - right.head_local).normalized()
    vertical = Vector((0.0, 0.0, 1.0))
    # Imported FBX armatures can retain Y-up until transforms are applied.
    head = bones.get("Bip001 Head") or bones.get("DEF-spine.006")
    pelvis = bones.get("Bip001 Pelvis") or bones.get("DEF-spine")
    if head and pelvis:
        up = head.head_local - pelvis.head_local
        if abs(up.y) > abs(up.z):
            vertical = Vector((0.0, 1.0 if up.y > 0 else -1.0, 0.0))
    vertical = vertical - horizontal * vertical.dot(horizontal)
    if vertical.length < 1e-5:
        raise FaceControlError("Could not determine the face-control board's vertical axis")
    vertical.normalize()
    frame = Matrix((horizontal, vertical, horizontal.cross(vertical))).transposed()
    return span, midpoint, frame


def board_frame(armature):
    span, midpoint, frame = face_frame(armature)
    bones = armature.data.bones
    existing_board = bones.get(BOARD_BONE_NAME)
    mouth = bones.get("mouth_main")
    eye_control = bones.get("Eye_ctrl_all")
    if eye_control and eye_control.matrix_local.col[1].to_3d().dot(frame.col[1]) < 0.9:
        eye_control = None
    if eye_control:
        frame = eye_control.matrix_local.to_quaternion().to_matrix()
    if existing_board and existing_board.matrix_local.col[1].to_3d().dot(frame.col[1]) > 0.99:
        frame = existing_board.matrix_local.to_quaternion().to_matrix()
        center = existing_board.head_local.copy()
    elif mouth and mouth.parent and mouth.parent.name == follow.PIVOTS["mouth_main"]:
        # Adding the eye rig later can change the default depth. Keep both boards coplanar.
        frame = mouth.matrix_local.to_quaternion().to_matrix()
        center = mouth.head_local + frame.col[1] * (span * MOUTH_BOARD_DROP)
    else:
        normal = frame.col[2]
        depth = (eye_control.head_local - midpoint).dot(normal) if eye_control else span * 2.2
        if depth > span * 8:
            depth = span * 2.2
        center = midpoint + frame @ Vector((span * 1.94, span * 0.035, depth))
    return span, center, frame


def panel_layout(armature):
    """Keep edited control placement; complete a missing side in board-local space."""
    validate_targets(armature)
    span, center, frame = board_frame(armature)
    bones = armature.data.bones
    specs = {}
    for target, control in _targets(armature).items():
        side = 1.0 if ".L" in control else -1.0
        role = _role_for_control(control)
        row = {"brow": 0.385, "upper": -0.035, "lower": -0.385}[role]
        x = span * side * 0.4
        if role == "brow":
            x += span * side * (-0.12 if control.endswith(".1") else 0.12)
        elif control.endswith((".1", ".01")):
            x -= span * side / 6.0
        elif control.endswith((".2", ".02")):
            x += span * side / 6.0
        specs[control] = {"head": center + frame @ Vector((x, row * span, 0.0)),
                          "length": span * 0.16, "frame": frame.copy()}
        if bones.get(control):
            spec = _bone_spec(bones[control])
            # Normalize the old prototype's axes only while its controls are neutral.
            spec["normalized"] = max(abs(spec["frame"][i][j] - frame[i][j])
                                      for i in range(3) for j in range(3)) > 0.0001
            if spec["normalized"]:
                spec["frame"] = frame.copy()
            specs[control] = spec
    for control in specs:
        if bones.get(control):
            continue
        other = control.replace(".L", ".R", 1) if ".L" in control else control.replace(".R", ".L", 1)
        if bones.get(other):
            spec = specs[other]
            local = frame.transposed() @ (spec["head"] - center)
            local.x = -local.x
            specs[control] = {"head": center + frame @ local,
                              "length": spec["length"], "frame": spec["frame"].copy(),
                              "normalized": spec.get("normalized", False)}
    positions = [frame.transposed() @ (spec["head"] - center) for spec in specs.values()]
    # Fit the rows inside one square, with the diamond grips outside its sides.
    radius = max(max(abs(p.x) for p in positions) + span * 0.125,
                 max(abs(p.y) for p in positions) + span * 0.16)
    bounds = (-radius, radius, -radius, radius)
    return {"span": span, "center": center, "frame": frame, "bounds": bounds,
            "specs": specs, "parent": _original_parent(armature, "Bip001 eye_L")}


def _legacy_constraints(armature, target):
    constraints = armature.pose.bones[target].constraints
    return [c for c in constraints if c.type == "COPY_TRANSFORMS" and c.target == armature
            and (c.subtarget == FACE_TARGETS[target]
                 or (c.name == CONSTRAINT_NAME and not c.subtarget))]


def _validate_upgrade(armature):
    for name in CONTROL_BONES:
        bone = armature.data.bones.get(name)
        if bone:
            if name in OPTIONAL_MASTERS:
                raise FaceControlError("A bone name conflicts with face controls: " + name)
            role = "board" if name == BOARD_BONE_NAME else CONTROL_TARGETS[name]
            if bone.use_deform or bone.get(ROLE_KEY) != role:
                raise FaceControlError("A bone name conflicts with face controls: " + name)
            if _matrix_error(armature.pose.bones[name].matrix_basis, Matrix.Identity(4)) > 1e-5:
                raise FaceControlError("Reset existing face-control poses before upgrading: " + name)
            if armature.pose.bones[name].constraints:
                raise FaceControlError("Existing face controls have custom constraints: " + name)
    if any(armature.data.bones.get(name) for name in CONTROL_BONES):
        anim = armature.animation_data
        if anim and (anim.action or anim.nla_tracks or anim.drivers):
            raise FaceControlError("Upgrade face controls before adding armature animation or drivers")
    # Some FBX lid rotations retain small round-off errors. Never reset the source pose.
    for target in _targets(armature):
        if _matrix_error(armature.pose.bones[target].matrix_basis, Matrix.Identity(4)) > POSE_TOLERANCE:
            raise FaceControlError("Reset eyebrow/eyelid poses before adding mechanism bones: " + target)
        named = armature.pose.bones[target].constraints.get(CONSTRAINT_NAME)
        if named and named not in _legacy_constraints(armature, target):
            raise FaceControlError("An existing face-control constraint conflicts with setup: " + target)


def validate_hierarchy(armature):
    validate_targets(armature)
    unused = _unused_handles(armature)
    missing = [name for name in SETUP_BONES if name not in OPTIONAL_MASTERS and name not in unused
               and armature.data.bones.get(name) is None]
    if missing:
        raise FaceControlError("Incomplete face controls; regenerate the board before Rigify conversion. Missing: " + ", ".join(missing))
    bones = armature.data.bones
    board = bones[BOARD_BONE_NAME]
    head = follow.head_target(armature, BOARD_BONE_NAME)
    if head is None or head.name != _original_parent(armature, "Bip001 eye_L"):
        raise FaceControlError("The face-control board must follow the head")
    for name in OPTIONAL_MASTERS:
        if bones.get(name) and bones[name].parent != board:
            raise FaceControlError("Face master must be parented to the board: " + name)
    for target, control in _targets(armature).items():
        if bones[target].parent != bones[MCH_NAMES[target]]:
            raise FaceControlError("Original face bone must be parented to its mechanism: " + target)
        actual_parent = bones[control].parent
        if actual_parent is None or actual_parent.name != _control_parent(armature, target):
            raise FaceControlError("Face-control parent hierarchy is incompatible: " + control)
        if _legacy_constraints(armature, target):
            raise FaceControlError("A direct face-control constraint remains on the deform bone: " + target)
    if any(bones[name].use_deform for name in SETUP_BONES if bones.get(name)):
        raise FaceControlError("Face controls and mechanism bones must not deform the mesh")


def _matches_copy(c, armature, control):
    return (c.type == "COPY_TRANSFORMS" and c.target == armature and c.subtarget == control
            and c.owner_space == c.target_space == "LOCAL" and c.mix_mode == "BEFORE_SPLIT")


def _matches_pair(c, armature, master):
    return (master and armature.data.bones.get(master) and c.name == PAIR_CONSTRAINT
            and c.type == "COPY_LOCATION" and c.target == armature and c.subtarget == master
            and c.owner_space == c.target_space == "LOCAL" and c.use_offset
            and not c.use_x and c.use_y and not c.use_z and not c.invert_y)


def _matches_blink(c, armature, owner):
    if c.name not in BLINK_LINKS[owner] or c.owner_space != "LOCAL":
        return False
    if owner == BLINK_CONTROL:
        return c.type == "LIMIT_LOCATION" and c.use_min_y and c.use_max_y and c.min_y < 0 < c.max_y
    return (c.type == "TRANSFORM" and c.target == armature and c.subtarget == BLINK_CONTROL
            and c.target_space == "LOCAL" and c.map_from == c.map_to == "LOCATION"
            and c.map_to_y_from == "Y" and c.mix_mode == "ADD")


def _missing_eyelid_links(armature):
    missing = []
    for side, sign in (("L", 1), ("R", -1)):
        upper, lower = f"upper.{side}", f"lower.{side}"
        # Both sides share the board axes. Reflecting across X negates Y/Z rotations.
        rules = (
            (upper, upper, "LOCATION", -0.035, (0, 0, -0.005)),
            (upper + ".1", upper, "ROTATION", -0.035, (-5, 15 * sign, -30 * sign)),
            (upper + ".1", upper, "LOCATION", -0.035, (0, 0.010, 0)),
            (lower, lower, "LOCATION", 0.005, (0, 0, 0.005)),
        )
        for owner, row, output, travel, delta in rules:
            mechanism, control = "Face_mch_" + owner, "Face_ctrl_" + row
            if mechanism not in armature.pose.bones:
                continue
            stack = armature.pose.bones[mechanism].constraints
            # Keep existing mappings, including renamed, muted and hand-tuned ones.
            if not any(c.type == "TRANSFORM" and c.subtarget == control and c.map_to == output
                       for c in stack):
                missing.append((mechanism, control, output, travel, delta))
    return missing


def capture_setup(armature):
    if not any(armature.data.bones.get(name) for name in SETUP_BONES):
        return None
    validate_hierarchy(armature)
    bones = armature.data.bones
    constraints, missing_links = [], []
    missing_masters = [name for name in BROW_MASTERS.values() if not bones.get(name)]
    missing_pairs = [name for name in PAIRED_ROWS if not bones.get(name)]
    missing_blink = [name for name in BLINK_BONES if not bones.get(name)]
    missing_blink_links = [(owner, link) for owner, links in BLINK_LINKS.items() for link in links
                           if not bones.get(owner) or not armature.pose.bones[owner].constraints.get(link)]
    missing_pair_links = []
    for name in CONTROL_BONES:
        master = PAIR_TARGETS.get(name)
        if master and (not bones.get(name) or not armature.pose.bones[name].constraints):
            missing_pair_links.append((name, master))
        if not bones.get(name):
            continue
        pose = armature.pose.bones[name]
        if pose.custom_shape is None:
            raise FaceControlError("Missing shape on face control: " + name)
        if name == BOARD_BONE_NAME:
            if any(c.name != follow.CONSTRAINT for c in pose.constraints):
                raise FaceControlError("Unexpected constraints on face control: " + name)
        elif name in BLINK_LINKS:
            for c in pose.constraints:
                if not _matches_blink(c, armature, name):
                    raise FaceControlError("Unexpected blink constraint: " + name + " / " + c.name)
                constraints.append((name, c.type, constraint_state(c)[1]))
        elif pose.constraints:
            if len(pose.constraints) != 1 or not _matches_pair(pose.constraints[0], armature, master):
                raise FaceControlError("Unexpected constraints on face control: " + name)
            c = pose.constraints[0]
            constraints.append((name, c.type, constraint_state(c)[1]))
        role = bones[name].get(ROLE_KEY)
        if name in BROW_MASTERS.values():
            # A duplicated brow handle retains its original role in the hand-built board.
            if role != name and not (BROW_PARENT.get(role) == name
                                     and pose.custom_shape == armature.pose.bones[role].custom_shape):
                raise FaceControlError("Conflicting brow master: " + name)
        elif role != ("board" if name == BOARD_BONE_NAME else name):
            raise FaceControlError("Conflicting face control: " + name)
    targets = _targets(armature)
    for target, control in targets.items():
        mechanism = MCH_NAMES[target]
        stack = armature.pose.bones[mechanism].constraints
        primary = stack.get(CONSTRAINT_NAME)
        if (bones[mechanism].get(ROLE_KEY) != mechanism or primary is None
                or not _matches_copy(primary, armature, control)):
            raise FaceControlError("Face mechanism constraint is missing or incompatible: " + mechanism)
        master = BROW_PARENT.get(control)
        if master:
            if len(stack) == 1:
                missing_links.append((mechanism, master))
            elif not (bones.get(master) and len(stack) == 2 and _matches_copy(stack[0], armature, master)):
                raise FaceControlError("Unexpected brow constraint or order: " + mechanism)
        else:
            # Hand-tuned eyelids may add depth and rotation driven by their row's handle.
            drivers = {control, _control_parent(armature, target)} - {BOARD_BONE_NAME}
            for c in stack:
                if c != primary and not (c.type == "TRANSFORM" and c.target == armature
                                         and c.subtarget in drivers and c.owner_space == c.target_space == "LOCAL"):
                    raise FaceControlError("Unexpected eyelid constraint: " + mechanism + " / " + c.name)
        constraints.extend((mechanism, c.type, constraint_state(c)[1]) for c in stack)
    names = tuple(n for n in SETUP_BONES if bones.get(n)) + tuple(targets)
    return {"source": armature, "constraints": constraints,
            "follow": follow.capture(armature, BOARD_BONE_NAME),
            "missing_masters": missing_masters, "missing_links": missing_links,
            "missing_pairs": missing_pairs, "missing_pair_links": missing_pair_links,
            "missing_blink": missing_blink, "missing_blink_links": missing_blink_links,
            "missing_eyelids": _missing_eyelid_links(armature),
            "pose": {name: _pose_state(armature.pose.bones[name]) for name in names},
            "bones": {name: {prop: copy_value(getattr(armature.data.bones[name], prop))
                             for prop in BONE_PROPERTIES} for name in names}}


class FaceBuildState(ControlBuildState):
    def __init__(self, context, armature):
        super().__init__(context, armature)
        self.new_constraints, self.removed_constraints = [], []
        self.objects, self.meshes = [], []
        self.old_bones = {}
        self.old_pose = {}
        self.old_collections = {c.name: (c.is_visible, COLLECTION_KEY in c, c.get(COLLECTION_KEY))
                                for c in armature.data.collections}
        self.target_matrices = {name: armature.pose.bones[name].matrix.copy() for name in _targets(armature)}
        for name in SETUP_BONES + tuple(FACE_TARGETS):
            bone = armature.data.bones.get(name)
            if bone is None:
                continue
            self.old_bones[name] = {
                "matrix": bone.matrix_local.copy(), "length": bone.length,
                "parent": bone.parent.name if bone.parent else None, "connected": bone.use_connect,
                "deform": bone.use_deform, "role": bone.get(ROLE_KEY), "has_role": ROLE_KEY in bone,
                "collections": [c.name for c in bone.collections],
                "properties": {p: copy_value(getattr(bone, p)) for p in BONE_PROPERTIES},
                "color": (bone.color.palette, tuple(bone.color.custom.normal),
                          tuple(bone.color.custom.select), tuple(bone.color.custom.active)),
            }
            pose = armature.pose.bones[name]
            self.old_pose[name] = _pose_state(pose)
            self.old_bones[name]["pose_color"] = (pose.color.palette, tuple(pose.color.custom.normal),
                                                   tuple(pose.color.custom.select), tuple(pose.color.custom.active))

    def rollback(self):
        activate(self.context, self.armature)
        for owner, name in reversed(self.new_constraints):
            c = self.armature.pose.bones[owner].constraints.get(name)
            if c:
                self.armature.pose.bones[owner].constraints.remove(c)
        activate(self.context, self.armature, "EDIT")
        edit_bones = self.armature.data.edit_bones
        for name in self.old_bones:
            edit_bones[name].use_connect = False
            edit_bones[name].parent = None
        for name, values in self.old_bones.items():
            bone = edit_bones[name]
            bone.matrix, bone.length = values["matrix"], values["length"]
            bone.use_deform = values["deform"]
        for name, values in self.old_bones.items():
            edit_bones[name].parent = edit_bones.get(values["parent"])
            edit_bones[name].use_connect = values["connected"]
        for name in reversed(self.new_bones):
            bone = edit_bones.get(name)
            if bone:
                edit_bones.remove(bone)
        bpy.ops.object.mode_set(mode="OBJECT")
        for name, values in self.old_bones.items():
            bone = self.armature.data.bones[name]
            if values["has_role"]:
                bone[ROLE_KEY] = values["role"]
            elif ROLE_KEY in bone:
                del bone[ROLE_KEY]
            _restore_properties(bone, values["properties"])
            for collection in list(bone.collections):
                collection.unassign(bone)
            for collection_name in values["collections"]:
                self.armature.data.collections[collection_name].assign(bone)
            _restore_properties(self.armature.pose.bones[name], self.old_pose[name])
            for owner, key in ((bone, "color"), (self.armature.pose.bones[name], "pose_color")):
                palette, normal, selected, active = values[key]
                owner.color.palette = palette
                owner.color.custom.normal, owner.color.custom.select, owner.color.custom.active = normal, selected, active
        for owner, index, kind, values in self.removed_constraints:
            constraints = self.armature.pose.bones[owner].constraints
            constraint = constraints.new(kind)
            _restore_properties(constraint, values)
            constraints.move(len(constraints) - 1, index)
        for collection in list(self.armature.data.collections):
            if collection.name not in self.old_collections:
                self.armature.data.collections.remove(collection)
            else:
                visible, has_role, role = self.old_collections[collection.name]
                collection.is_visible = visible
                if has_role:
                    collection[COLLECTION_KEY] = role
                elif COLLECTION_KEY in collection:
                    del collection[COLLECTION_KEY]
        for obj in self.objects:
            bpy.data.objects.remove(obj, do_unlink=True)
        for mesh in self.meshes:
            if mesh.users == 0:
                bpy.data.meshes.remove(mesh)


def _button_geometry(role):
    if role == "blink":
        return [[(-0.34, 0), (-0.24, 0.15), (0.24, 0.15), (0.34, 0),
                 (0.24, -0.15), (-0.24, -0.15), (-0.34, 0)]]
    if role == "blink_guide":
        lid = [(-0.32, 0), (-0.16, 0.12), (0, 0.15), (0.16, 0.12), (0.32, 0)]
        pupil = [(0.07 * cos(i * pi / 4), 1.48 + 0.07 * sin(i * pi / 4)) for i in range(9)]
        return [[(0, -1), (0, 1)], [(-0.16, -1), (0.16, -1)], [(-0.16, 1), (0.16, 1)],
                [(-0.44, 0), (-0.28, 0)], [(0.28, 0), (0.44, 0)],
                [(x, 1.48 + y) for x, y in lid] + [(x, 1.48 - y) for x, y in reversed(lid[:-1])],
                pupil, [(x, -1.4 - y) for x, y in lid]]
    if role.endswith("_both"):
        # Stagger the outer grips so both lids remain selectable when closed.
        side = 1 if role == "lower_both" else -1
        frame = [(-1, -0.65), (-0.94, -1), (0.94, -1), (1, -0.65),
                 (1, 0.65), (0.94, 1), (-0.94, 1), (-1, 0.65), (-1, -0.65)]
        grip = [(1, 0), (1.12, 0), (1.22, 0.8), (1.32, 0), (1.22, -0.8), (1.12, 0)]
        return [frame, [(side * x, y) for x, y in grip]]
    if role == "brow_all":
        return [[(-1, 0), (0, 1), (1, 0), (0, -1), (-1, 0)]]
    if role == "brow":
        return [[(-1, 0), (-0.65, 0.62), (0.65, 0.62), (1, 0), (0.65, -0.62), (-0.65, -0.62), (-1, 0)]]
    arc = [(cos(pi - i * pi / 8), sin(pi - i * pi / 8)) for i in range(9)]
    sign = 1 if role == "upper" else -1
    return [[(x, y * 0.72 * sign) for x, y in arc] + [(1, -0.48 * sign), (-1, -0.48 * sign), arc[0]]]


def _board_geometry(bounds):
    left, right, bottom, top = bounds
    return [[(left, bottom), (right, bottom), (right, top), (left, top), (left, bottom)]]


def _is_default_grid(shape):
    # Hand-edited boards retain the original metadata. Only replace an intact v2 grid.
    if (shape.type != "MESH" or shape.library or shape.get(WIDGET_KEY) != 2
            or shape.get(WIDGET_ROLE_KEY) != "board"):
        return False
    mesh = shape.data
    if len(mesh.vertices) != 11 or len(mesh.edges) != 7 or mesh.polygons:
        return False
    try:
        left, right, bottom, top = map(float, json.loads(shape.get("_ba_face_widget_layout", "")))
    except (TypeError, ValueError):
        return False
    points = _board_geometry((left, right, bottom, top))[0] + [(0, bottom), (0, top)]
    for y in (bottom + (top - bottom) / 3, top - (top - bottom) / 3):
        points.extend([(left, y), (right, y)])
    return (all((v.co - Vector((x, y, 0))).length < 1e-6 for v, (x, y) in zip(mesh.vertices, points))
            and {tuple(sorted(e.vertices)) for e in mesh.edges} ==
            {(0, 1), (1, 2), (2, 3), (3, 4), (5, 6), (7, 8), (9, 10)})


def ensure_widget(context, state, role, bounds=None):
    signature = json.dumps([round(value, 7) for value in bounds]) if bounds else "button"
    version = BOARD_WIDGET_VERSION if role == "board" else WIDGET_VERSION
    shape = next((o for o in context.scene.objects if o.type == "MESH" and not o.library
                  and o.get(WIDGET_KEY) == version and o.get(WIDGET_ROLE_KEY) == role
                  and o.get("_ba_face_widget_layout") == signature), None)
    if shape:
        return shape
    collection = widget_collection(context, state)
    lines = _board_geometry(bounds) if role == "board" else _button_geometry(role)
    vertices, edges = [], []
    for line in lines:
        start = len(vertices)
        vertices.extend((x, y, 0) for x, y in line)
        edges.extend((start + i, start + i + 1) for i in range(len(line) - 1))
    mesh = bpy.data.meshes.new("WGT-BA-Face-" + role)
    state.meshes.append(mesh)
    mesh.from_pydata(vertices, edges, [])
    mesh.update()
    shape = bpy.data.objects.new("WGT-BA-Face-" + role, mesh)
    state.objects.append(shape)
    shape[WIDGET_KEY], shape[WIDGET_ROLE_KEY] = version, role
    shape["_ba_face_widget_layout"] = signature
    collection.objects.link(shape)
    shape.hide_viewport = shape.hide_render = True
    shape.hide_set(True)
    return shape


def organize_controls(armature):
    for role, title, names in (("controls", "BA Face Controls", CONTROL_BONES),
                               ("mechanism", "BA Face Mechanism", tuple(MCH_NAMES.values()))):
        collection = next((c for c in armature.data.collections
                           if c.get(COLLECTION_KEY) == role
                           or (role == "controls" and c.get(COLLECTION_KEY) is True)), None)
        if collection is None:
            collection = armature.data.collections.new(title)
        collection[COLLECTION_KEY] = role
        collection.is_visible = role == "controls"
        for name in names:
            bone = armature.data.bones.get(name)
            if bone is None:
                continue
            bone[ROLE_KEY] = "board" if name == BOARD_BONE_NAME else name
            for previous in list(bone.collections):
                previous.unassign(bone)
            collection.assign(bone)


def _set_bone_color(pose_bone, role):
    pose_bone.color.palette = "CUSTOM"
    color = ROLE_COLORS[role]
    pose_bone.color.custom.normal = color
    pose_bone.color.custom.select = tuple(min(1, value * 1.18) for value in color)
    pose_bone.color.custom.active = (1, 0.88, 0.48)


def _create_bone(armature, state, name, spec, parent):
    bone = armature.data.edit_bones.get(name)
    if bone is None:
        bone = armature.data.edit_bones.new(name)
        state.new_bones.append(name)
    bone.use_connect = False
    matrix = spec["frame"].to_4x4()
    matrix.translation = spec["head"]
    bone.matrix, bone.length = matrix, max(spec["length"], 0.0001)
    bone.parent = armature.data.edit_bones.get(parent)
    bone.use_deform = False
    bone.use_local_location = True
    return bone


def _configure_controls(context, armature, state, layout):
    frames = layout["specs"]
    for name in (BOARD_BONE_NAME, *frames):
        pose = armature.pose.bones[name]
        board = name == BOARD_BONE_NAME
        role = "board" if board else _role_for_control(name)
        pose.rotation_mode = "XYZ"
        pose.custom_shape = ensure_widget(context, state, role, layout["bounds"] if board else None)
        pose.custom_shape_translation = pose.custom_shape_rotation_euler = (0, 0, 0)
        pose.use_custom_shape_bone_size = False
        if board:
            pose.custom_shape_scale_xyz = (1, 1, 1)
        else:
            distances = [(frames[name]["head"] - spec["head"]).length
                         for other, spec in frames.items() if other != name]
            width = min(layout["span"] * 0.07, min(distances) * 0.32)
            pose.custom_shape_scale_xyz = (width, layout["span"] * 0.055, 1)
        pose.custom_shape_wire_width = 1.5 if board else 2.5
        pose.lock_location = (False, False, True) if board else (False, False, False)
        pose.lock_rotation = (True, True, True) if board else (False, False, False)
        pose.lock_scale = (True, True, True)
        old = state.old_pose.get(name)
        if old is None and not board:
            other = name.replace(".L", ".R", 1) if ".L" in name else name.replace(".R", ".L", 1)
            old = state.old_pose.get(other)
        if old and (board or not frames[name].get("normalized")):
            for prop in ("lock_location", "lock_rotation", "lock_rotation_w", "lock_scale"):
                setattr(pose, prop, old[prop])
        _set_bone_color(pose, role)


def _add_copy(armature, state, mechanism, control, name):
    stack = armature.pose.bones[mechanism].constraints
    c = stack.new("COPY_TRANSFORMS")
    c.name = name
    state.new_constraints.append((mechanism, c.name))
    c.target, c.subtarget = armature, control
    # LOCAL keeps board motion out and applies each control's own delta just once.
    c.owner_space = c.target_space = "LOCAL"
    c.mix_mode = "BEFORE_SPLIT"
    if name == BROW_CONSTRAINT:
        stack.move(len(stack) - 1, 0)


def _lid_width(bones):
    widths = [(bones[f"Bip001 eye_{s}_1"].head_local - bones[f"Bip001 eye_{s}_2"].head_local).length
              for s in ("L", "R") if f"Bip001 eye_{s}_1" in bones and f"Bip001 eye_{s}_2" in bones]
    if widths and min(widths) > 1e-5:
        return sum(widths) / len(widths)
    # Without corner landmarks, estimate width in the armature's own units.
    return (bones["Bip001 eye_L"].head_local - bones["Bip001 eye_R"].head_local).length * 0.4


def _lid_gap(bones, vertical, travel):
    gaps = [vertical.dot(bones["Bip001 eye_" + side].head_local - bones["Bip001 bone_eye_D_" + side].head_local)
            for side in ("L", "R")]
    return sum(gaps) * .5 if min(gaps) > 1e-5 else travel


def _complete_eyelids(armature, state, missing):
    if not missing:
        return
    scale = _lid_width(armature.data.bones) / REFERENCE_LID_WIDTH
    for mechanism, control, output, travel, delta in missing:
        stack = armature.pose.bones[mechanism].constraints
        c = stack.new("TRANSFORM")
        c.name = "Transformation"
        state.new_constraints.append((mechanism, c.name))
        c.target, c.subtarget = armature, control
        c.owner_space = c.target_space = "LOCAL"
        c.map_from, c.map_to = "LOCATION", output
        if output == "ROTATION":
            c.map_to_x_from = c.map_to_y_from = c.map_to_z_from = "Y"
        else:
            c.map_to_x_from, c.map_to_y_from, c.map_to_z_from = "X", "Y", "Y"
        c.mix_mode = c.mix_mode_rot = "ADD"
        c.use_motion_extrapolate = False
        if travel < 0:
            c.from_min_y = travel * scale
        else:
            c.from_max_y = travel * scale
        if output == "ROTATION":
            c.to_min_x_rot, c.to_min_y_rot, c.to_min_z_rot = map(radians, delta)
            # Repair a missing rotation before the existing inner-corner offset.
            for i, other in enumerate(stack):
                if other.type == "TRANSFORM" and other.subtarget == control and other.map_to == "LOCATION":
                    stack.move(len(stack) - 1, i)
                    break
        elif travel < 0:
            c.to_min_x, c.to_min_y, c.to_min_z = Vector(delta) * scale
        else:
            c.to_max_x, c.to_max_y, c.to_max_z = Vector(delta) * scale


def _complete_brows(context, armature, state, setup):
    missing = setup["missing_masters"]
    specs = {}
    for master in missing:
        children = [name for name, parent in BROW_PARENT.items() if parent == master]
        a, b = (armature.data.bones[n] for n in children)
        distance = (a.head_local - b.head_local).length
        if distance < 1e-5:
            raise FaceControlError("Brow handles overlap: " + master)
        specs[master] = (children, dict(_bone_spec(a), head=(a.head_local + b.head_local) * .5,
                                       length=distance * .66), distance)
    if missing:
        activate(context, armature, "EDIT")
        for master, (children, spec, _) in specs.items():
            parent = _create_bone(armature, state, master, spec, BOARD_BONE_NAME)
            for child in children:
                armature.data.edit_bones[child].parent = parent
        bpy.ops.object.mode_set(mode="OBJECT")
        for master, (children, _, distance) in specs.items():
            bone = armature.data.bones[master]
            for col in list(bone.collections):
                col.unassign(bone)
            for col in armature.data.bones[children[0]].collections:
                col.assign(bone)
            pose = armature.pose.bones[master]
            pose.rotation_mode = "XYZ"
            pose.lock_location = (True, False, False)
            pose.lock_scale = (True, True, True)
            pose.custom_shape = ensure_widget(context, state, "brow_all")
            pose.use_custom_shape_bone_size = False
            pose.custom_shape_scale_xyz = (distance * .16, distance * .22, 1)
            pose.custom_shape_wire_width = 2.5
            _set_bone_color(pose, "brow")
    for master in BROW_MASTERS.values():
        armature.data.bones[master][ROLE_KEY] = master
    for mechanism, master in setup["missing_links"]:
        _add_copy(armature, state, mechanism, master, BROW_CONSTRAINT)


def _configure_pair_widget(context, armature, state, pose, half_width, span):
    role = _role_for_control(pose.name)
    pose.custom_shape = ensure_widget(context, state, role + "_both")
    pose.use_custom_shape_bone_size = False
    height = 0.1 if role == "brow" else 0.075
    pose.custom_shape_scale_xyz = (half_width, span * height, 1)
    pose.custom_shape_wire_width = 1.75
    _set_bone_color(pose, role)
    if role == "brow":
        return

    # Keep the default lid handles apart at full closure without moving bone pivots.
    handles = [armature.pose.bones[n] for n in GENERATED_NAMES
               if n in armature.pose.bones and _role_for_control(n) == role]
    if all(p.custom_shape.get(WIDGET_ROLE_KEY) == role and p.custom_shape.get(WIDGET_KEY) == WIDGET_VERSION
           and not p.custom_shape_translation.length for p in handles):
        offset = span * (0.11 if role == "upper" else -0.06)
        for handle in [pose, *handles]:
            handle.custom_shape_translation.y = offset


def _complete_pairs(context, armature, state, setup):
    missing = setup["missing_pairs"] + setup["missing_blink"]
    if missing:
        bones = armature.data.bones
        board = bones[BOARD_BONE_NAME]
        span = (bones["Bip001 eye_L"].head_local - bones["Bip001 eye_R"].head_local).length
        frame = board.matrix_local.to_quaternion().to_matrix()
        half_width = max(abs((bones[n].head_local - board.head_local).dot(frame.col[0]))
                         for n in GENERATED_NAMES if n in bones) + span * 0.085
        activate(context, armature, "EDIT")
        for master in missing:
            if master in BLINK_BONES:
                origin = armature.data.edit_bones[BOARD_BONE_NAME].head
                head = origin + frame.col[0] * (half_width * 1.32 + span * 0.18)
            else:
                a, b = (armature.data.edit_bones[n] for n in PAIRED_ROWS[master])
                head = (a.head + b.head) * 0.5
            spec = {"head": head, "frame": frame, "length": span * 0.1}
            _create_bone(armature, state, master, spec, BOARD_BONE_NAME)
        bpy.ops.object.mode_set(mode="OBJECT")
        for master in missing:
            pose = armature.pose.bones[master]
            pose.bone[ROLE_KEY] = master
            for col in list(pose.bone.collections):
                col.unassign(pose.bone)
            for col in armature.data.bones[BOARD_BONE_NAME].collections:
                col.assign(pose.bone)
            pose.rotation_mode = "XYZ"
            pose.lock_location = (True, master == BLINK_GUIDE, True)
            pose.lock_rotation = pose.lock_scale = (True, True, True)
            if master in BLINK_BONES:
                role = _role_for_control(master)
                pose.bone.hide_select = master == BLINK_GUIDE
                pose.custom_shape = ensure_widget(context, state, role)
                pose.use_custom_shape_bone_size = False
                pose.custom_shape_scale_xyz = (span * BLINK_TRAVEL, span * BLINK_TRAVEL, 1)
                pose.custom_shape_wire_width = 2.5 if master == BLINK_CONTROL else 1.5
                _set_bone_color(pose, role)
            else:
                _configure_pair_widget(context, armature, state, pose, half_width, span)

    # Feed the summed local Y into the existing row controls, including corner mappings.
    for control, master in setup["missing_pair_links"]:
        c = armature.pose.bones[control].constraints.new("COPY_LOCATION")
        c.name = PAIR_CONSTRAINT
        state.new_constraints.append((control, c.name))
        c.target, c.subtarget = armature, master
        c.owner_space = c.target_space = "LOCAL"
        c.use_x = c.use_z = False
        c.use_y = c.use_offset = True


def _complete_blink(armature, state, missing):
    if not missing:
        return
    bones = armature.data.bones
    vertical = bones[BOARD_BONE_NAME].matrix_local.col[1].to_3d()
    slider = armature.pose.bones[BLINK_CONTROL]
    travel = (bones["Bip001 eye_L"].head_local - bones["Bip001 eye_R"].head_local).length * BLINK_TRAVEL
    gap = _lid_gap(bones, vertical, travel)
    for owner, name in missing:
        stack = armature.pose.bones[owner].constraints
        c = stack.new("LIMIT_LOCATION" if name == BLINK_LIMIT else "TRANSFORM")
        c.name = name
        state.new_constraints.append((owner, c.name))
        c.owner_space = "LOCAL"
        if name == BLINK_LIMIT:
            c.use_min_y = c.use_max_y = c.use_transform_limit = True
            c.min_y, c.max_y = -travel, travel
            continue
        # Separate half-ranges keep zero neutral and retain manual offsets on both rows.
        c.target, c.subtarget = armature, BLINK_CONTROL
        c.target_space = "LOCAL"
        c.map_from = c.map_to = "LOCATION"
        c.map_to_y_from = "Y"
        c.mix_mode = "ADD"
        c.use_motion_extrapolate = False
        limit = slider.constraints[BLINK_LIMIT]
        if name == BLINK_WIDE:
            c.from_max_y, c.to_max_y = limit.max_y, gap * BLINK_UPPER_LIFT
        else:
            c.from_min_y = limit.min_y
            c.to_min_y = gap * {
                "Face_ctrl_upper_both": -BLINK_UPPER_DROP,
                "Face_ctrl_lower_both": BLINK_LOWER_LIFT,
                "Face_ctrl_brow_both": -BLINK_BROW_DROP,
            }[owner]


def _fit_face_template(context, armature, rig):
    validate_targets(armature)
    span, center, frame = board_frame(armature)
    bones = armature.data.bones
    scale = span / rig["reference_span"]
    gap_scale = _lid_gap(bones, frame.col[1], span * BLINK_TRAVEL) / rig["reference_gap"]
    width_scale = _lid_width(bones) / rig["reference_width"]
    # Board travel follows eye spacing. The lids close over the actual gap;
    # corner mappings follow eye width, without scaling their rotation angles.
    for pose in rig.pose.bones:
        if pose.custom_shape:
            pose.custom_shape_scale_xyz.x *= scale
            pose.custom_shape_scale_xyz.y *= scale
            pose.custom_shape_translation *= scale
        for c in pose.constraints:
            if c.type == "LIMIT_LOCATION":
                c.min_y *= scale
                c.max_y *= scale
            elif c.type == "TRANSFORM":
                blink = c.subtarget == BLINK_CONTROL
                c.from_min_y *= scale if blink else width_scale
                c.from_max_y *= scale if blink else width_scale
                if c.map_to == "LOCATION":
                    for key in ("to_min_y", "to_max_y", "to_min_z", "to_max_z"):
                        setattr(c, key, getattr(c, key) * (gap_scale if blink else width_scale))

    pivot = Vector(rig["board_anchor"])
    rotation = frame @ rig.data.bones[BOARD_BONE_NAME].matrix_local.to_3x3().transposed()
    activate(context, rig, "EDIT")
    edit = rig.data.edit_bones
    for name in _unused_handles(armature):
        edit.remove(edit[name])
    for bone in edit:
        length = bone.length
        matrix = rotation.to_4x4() @ bone.matrix
        matrix.translation = center + rotation @ (bone.head - pivot) * scale
        bone.matrix = matrix
        bone.length = length * scale
    for target in _targets(armature):
        name = MCH_NAMES[target]
        edit[name].translate(bones[target].head_local - edit[name].head)


def _install_board(context, armature, state):
    unused = _unused_handles(armature)
    generated = [name for name in SETUP_BONES if name not in unused]
    controls = [name for name in CONTROL_BONES if name not in unused]
    join_template(state, "BA_Face_Controls", generated, controls, 39, _fit_face_template, placeholders=unused)
    targets = _targets(armature)
    activate(context, armature, "EDIT")
    edit = armature.data.edit_bones
    edit[BOARD_BONE_NAME].parent = edit["Bip001 eye_L"].parent
    for target, control in targets.items():
        original = edit[target]
        mechanism = edit[MCH_NAMES[target]]
        mechanism.parent = original.parent
        parent = original.parent.name if original.parent else None
        edit[control].parent = edit[BROW_PARENT.get(control, FACE_TARGETS.get(parent, BOARD_BONE_NAME))]
        original.use_connect = False
        original.parent = mechanism
    bpy.ops.object.mode_set(mode="OBJECT")
    verify_links(context, armature, generated)


def _build_board(context, armature, state):
    """Upgrade pre-mechanism boards in place, keeping edited control positions."""
    layout = panel_layout(armature)
    targets = _targets(armature)
    original_parents = {target: _original_parent(armature, target) for target in targets}
    for target in targets:
        constraints = armature.pose.bones[target].constraints
        removed = [(list(constraints).index(c), c.type, constraint_state(c)[1])
                   for c in _legacy_constraints(armature, target)]
        for index, kind, values in removed:
            state.removed_constraints.append((target, index, kind, values))
            constraints.remove(constraints[values["name"]])
    activate(context, armature, "EDIT")
    _create_bone(armature, state, BOARD_BONE_NAME,
                 {"head": layout["center"], "frame": layout["frame"], "length": layout["span"] * 0.22},
                 layout["parent"])
    for control in targets.values():
        _create_bone(armature, state, control, layout["specs"][control], BOARD_BONE_NAME)
    for target, control in targets.items():
        parent = FACE_TARGETS.get(original_parents[target], BOARD_BONE_NAME)
        armature.data.edit_bones[control].parent = armature.data.edit_bones[parent]
        original = armature.data.edit_bones[target]
        spec = dict(layout["specs"][control], head=original.head.copy())
        _create_bone(armature, state, MCH_NAMES[target], spec, original_parents[target])
        original.use_connect = False
        original.parent = armature.data.edit_bones[MCH_NAMES[target]]
    bpy.ops.object.mode_set(mode="OBJECT")
    for target, control in targets.items():
        _add_copy(armature, state, MCH_NAMES[target], control, CONSTRAINT_NAME)
    _configure_controls(context, armature, state, layout)
    organize_controls(armature)


def _blink_upgrade_would_move_brows(armature, setup):
    slider = armature.pose.bones.get(BLINK_CONTROL)
    return (("Face_ctrl_brow_both", BLINK_CLOSE) in setup["missing_blink_links"]
            and slider is not None and slider.location.y < -1e-6)


def generate_face_controls(context, armature, *, complete_eyelids=True):
    validate_editable(context, armature)
    changed = _generate_face_controls(context, armature, complete_eyelids)
    return follow.ensure(context, armature, BOARD_BONE_NAME) or changed


def _generate_face_controls(context, armature, complete_eyelids):
    validate_targets(armature)
    setup = None
    upgrade_grid = False
    if any(armature.data.bones.get(name) for name in MCH_NAMES.values()):
        setup = capture_setup(armature)
        if _blink_upgrade_would_move_brows(armature, setup):
            raise FaceControlError("Center the blink slider (Alt+G) before upgrading the face control board")
        upgrade_grid = _is_default_grid(armature.pose.bones[BOARD_BONE_NAME].custom_shape)
        brow_ready = not setup["missing_links"] and not setup["missing_masters"] and all(
            armature.data.bones[n].get(ROLE_KEY) == n for n in BROW_MASTERS.values())
        pairs_ready = not setup["missing_pairs"] and not setup["missing_pair_links"]
        blink_ready = not setup["missing_blink"] and not setup["missing_blink_links"]
        if (brow_ready and pairs_ready and blink_ready and not upgrade_grid
                and not (complete_eyelids and setup["missing_eyelids"])):
            return False
    else:
        _validate_upgrade(armature)
    state = FaceBuildState(context, armature)
    try:
        if setup is None:
            legacy = (any(name in armature.data.bones for name in CONTROL_BONES)
                      or any(_legacy_constraints(armature, name) for name in _targets(armature)))
            if legacy or not complete_eyelids:
                _build_board(context, armature, state)
            else:
                _install_board(context, armature, state)
            setup = capture_setup(armature)
        elif upgrade_grid:
            board = armature.pose.bones[BOARD_BONE_NAME]
            board.custom_shape = ensure_widget(context, state, "board", panel_layout(armature)["bounds"])
        _complete_brows(context, armature, state, setup)
        _complete_pairs(context, armature, state, setup)
        _complete_blink(armature, state, setup["missing_blink_links"])
        if complete_eyelids:
            _complete_eyelids(armature, state, setup["missing_eyelids"])
        context.view_layer.update()
        changed = [name for name, matrix in state.target_matrices.items()
                   if _matrix_error(matrix, armature.pose.bones[name].matrix) > POSE_TOLERANCE]
        if changed:
            raise FaceControlError("Setup would change the existing facial pose: " + ", ".join(changed))
        verified = capture_setup(armature)
        if verified["missing_links"]:
            raise FaceControlError("Brow master setup incomplete")
        if verified["missing_pairs"] or verified["missing_pair_links"]:
            raise FaceControlError("Paired face controls incomplete")
        if verified["missing_blink"] or verified["missing_blink_links"]:
            raise FaceControlError("Blink control incomplete")
        if complete_eyelids and verified["missing_eyelids"]:
            raise FaceControlError("Eyelid setup incomplete")
        state.restore_context()
    except Exception as exc:
        errors = state.recover()
        if errors:
            raise FaceControlRecoveryError("Face-control setup recovery incomplete: " + "; ".join(errors)) from exc
        raise FaceControlError(f"Face-control setup failed: {exc}; original data restored") from exc
    return True


def restore_migrated_controls(context, armature, setup):
    """Restore mechanism constraints and original poses after extra-bone migration."""
    validate_hierarchy(armature)
    for name, properties in setup["bones"].items():
        _restore_properties(armature.data.bones[name], properties)
    for name, properties in setup["pose"].items():
        _restore_properties(armature.pose.bones[name], properties)
    for owner, kind, values in setup["constraints"]:
        constraints = armature.pose.bones[owner].constraints
        if constraints.get(values["name"]):
            raise FaceControlError("Migrated face constraint already exists: " + values["name"])
        c = constraints.new(kind)
        for prop, value in values.items():
            setattr(c, prop, armature if prop == "target" and value == setup["source"] else value)
    organize_controls(armature)
    copy_colors(setup["source"], armature, SETUP_BONES)
    follow.ensure(context, armature, BOARD_BONE_NAME, setup["follow"])
    context.view_layer.update()
    # Migrating a posed legacy board must not change its current expression.
    if _blink_upgrade_would_move_brows(armature, setup):
        return
    neutral = all(abs(armature.pose.bones[control].location.y) < 1e-6
                  for _, control, *_ in setup["missing_eyelids"])
    generate_face_controls(context, armature, complete_eyelids=neutral)
