"""Follow the head only through the native constraint on each master."""

import bpy

if __package__:
    from .ba_control_templates import ControlBuildState, activate
    from .ba_rigify_state import ConversionRecoveryError
else:
    from ba_control_templates import ControlBuildState, activate
    from ba_rigify_state import ConversionRecoveryError


EYE_MASTER = "Eye_ctrl_all"
EYE_INPUT = "BA_mch_eye_input"
PIVOTS = {
    EYE_MASTER: "BA_mch_eye_follow",
    "Face_ctrl_board": "BA_mch_face_follow",
    "mouth_main": "BA_mch_mouth_follow",
}
PROPERTY = "Follow Head Rotation"
CONSTRAINT = "BA Follow Head Rotation"
COLLECTION = "BA Head Mechanism"


def rotation_constraint(master):
    return master.constraints.get(CONSTRAINT)


def head_target(rig, name):
    bones = rig.data.bones
    parent = bones[name].parent
    if not parent or parent.name != PIVOTS[name]:
        return parent
    if parent.parent:
        return parent.parent  # Older boards inherited translation through the pivot.
    c = rotation_constraint(rig.pose.bones[name])
    # During Rigify migration the rest bones arrive before their pose constraints.
    return bones.get(c.subtarget if c and c.type == 'COPY_TRANSFORMS' else "DEF-spine.006")


def capture(rig, name):
    master = rig.pose.bones[name]
    native = rotation_constraint(master)
    if master.parent and master.parent.name == PIVOTS[name]:
        # Earlier test rigs stored the switch on a hidden Copy Rotation constraint.
        legacy = master.parent.constraints.get(CONSTRAINT)
        c = native or legacy
        kind = 'COPY_TRANSFORMS' if native else 'COPY_ROTATION'
        head = head_target(rig, name)
        if (not c or (native and legacy) or c.type != kind or c.target != rig or not head
                or c.subtarget != head.name or PROPERTY not in master):
            raise RuntimeError("Incomplete head follow setup: " + name)
        if native:
            if (c.space_object != rig or c.space_subtarget != master.parent.name
                    or (name == EYE_MASTER and EYE_INPUT not in rig.pose.bones)):
                raise RuntimeError("Unexpected head follow setup: " + name)
            if master.parent.parent and (master.parent.constraints or c.mix_mode != 'BEFORE_FULL'
                                         or c.owner_space != 'CUSTOM' or c.target_space != 'CUSTOM'):
                raise RuntimeError("Customized head constraint left unchanged: " + name)
        elif (not master.parent.parent or len(master.parent.constraints) != 1 or c.mix_mode != 'REPLACE'
              or c.owner_space != 'POSE' or c.target_space != 'POSE'
              or not all((c.use_x, c.use_y, c.use_z)) or any((c.invert_x, c.invert_y, c.invert_z))
              or (name == EYE_MASTER and EYE_INPUT in rig.pose.bones)):
            raise RuntimeError("Customized legacy head constraint left unchanged: " + name)
        return bool(master[PROPERTY]), c.mute
    if (native or PIVOTS[name] in rig.data.bones or PROPERTY in master
            or (name == EYE_MASTER and EYE_INPUT in rig.data.bones)):
        raise RuntimeError("Conflicting head follow setup: " + name)


def remove_driver(rig, name):
    c = rotation_constraint(rig.pose.bones[name])
    if c:
        c.driver_remove("influence")


def _hide_mechanism(rig, bone):
    group = rig.data.collections.get(COLLECTION)
    if not group:
        group = rig.data.collections.new(COLLECTION)
        group.is_visible = False
    for old in list(bone.collections):
        old.unassign(bone)
    group.assign(bone)


def _drive(rig, curve, path):
    driver = curve.driver
    driver.type = 'AVERAGE'
    var = driver.variables.new()
    var.type = 'SINGLE_PROP'
    var.targets[0].id = rig
    var.targets[0].data_path = path


def _eye_links(rig):
    for side in ("L", "R"):
        owner = rig.pose.bones.get("Eye_input." + side)
        if owner:
            yield owner.constraints["Eye Overall Input"]
        else:
            yield rig.pose.bones["Eye_mch." + side].constraints["Eye Overall Transform"]


def _bind(rig, name, head_name, enabled, muted):
    master = rig.pose.bones[name]
    pivot = master.parent
    _hide_mechanism(rig, pivot.bone)
    if name == EYE_MASTER:
        # LOCAL constraint targets include the orbit of the board. Read only
        # the animator's location channels so turning the head cannot steer gaze.
        raw = rig.pose.bones[EYE_INPUT]
        _hide_mechanism(rig, raw.bone)
        for i in range(3):
            _drive(rig, raw.driver_add("location", i), master.path_from_id("location") + f"[{i}]")
        for link in _eye_links(rig):
            link.subtarget = EYE_INPUT
    master[PROPERTY] = bool(enabled)
    master.id_properties_ui(PROPERTY).update(default=True, description="Rotate this control with the head")
    c = master.constraints.new('COPY_TRANSFORMS')
    c.name = CONSTRAINT
    c.target, c.subtarget = rig, head_name
    # A fixed rest frame makes the constraint apply the head delta before
    # the keyed offset. Muting it removes translation as well as rotation.
    c.owner_space = c.target_space = 'CUSTOM'
    c.space_object, c.space_subtarget = rig, pivot.name
    c.mix_mode = 'BEFORE_FULL'
    c.mute = muted
    _drive(rig, c.driver_add("influence"), master.path_from_id() + '["' + PROPERTY + '"]')


def ensure(context, rig, name, previous=None):
    """Only new controls read the scene default; migration restores the saved switches."""
    legacy = capture(rig, name) if previous is None else None
    pivot_name = PIVOTS[name]
    bone = rig.data.bones[name]
    native = legacy is not None and rotation_constraint(rig.pose.bones[name]) is not None
    if native and not bone.parent.parent:
        return False
    head = head_target(rig, name)
    if not head or (previous is not None and bone.parent.name != pivot_name):
        raise RuntimeError("Missing head parent for " + name)
    head_name = head.name
    switches = previous or legacy or (getattr(context.scene, 'ba_follow_head_rotation', True), False)
    state = ControlBuildState(context, rig)
    if native:
        # Keep existing animation, drivers and the constraint's mute switch intact.
        try:
            activate(context, rig, 'EDIT')
            rig.data.edit_bones[pivot_name].parent = None
            state.restore_context()
        except Exception as exc:
            activate(context, rig, 'EDIT')
            rig.data.edit_bones[pivot_name].parent = rig.data.edit_bones[head_name]
            state.restore_context()
            raise ConversionRecoveryError(f"Could not detach head pivot for {name}: {exc}") from exc
        return True
    had_group = COLLECTION in rig.data.collections
    try:
        activate(context, rig, 'EDIT')
        bones = rig.data.edit_bones
        head = bones[head_name]
        pivot = bones[pivot_name] if previous or legacy else bones.new(pivot_name)
        pivot.head, pivot.tail, pivot.roll = head.head, head.tail, head.roll
        pivot.parent = None
        pivot.use_deform = pivot.use_inherit_rotation = False
        bones[name].parent = pivot
        if name == EYE_MASTER:
            raw = bones.get(EYE_INPUT) or bones.new(EYE_INPUT)
            raw.head, raw.tail, raw.roll = head.head, head.tail, head.roll
            raw.parent = head
            raw.use_deform = False
        bpy.ops.object.mode_set(mode='OBJECT')
        _bind(rig, name, head_name, *switches)
        state.restore_context()
        if legacy:
            stack = rig.pose.bones[pivot_name].constraints
            stack[CONSTRAINT].driver_remove("influence")
            stack.remove(stack[CONSTRAINT])
            context.view_layer.update()
    except Exception as exc:
        # Migrated rigs belong to the conversion transaction and are discarded on failure.
        if previous is None:
            activate(context, rig)
            master = rig.pose.bones[name]
            c = rotation_constraint(master)
            if c:
                remove_driver(rig, name)
                master.constraints.remove(c)
            if not legacy and PROPERTY in master:
                del master[PROPERTY]
            if name == EYE_MASTER and EYE_INPUT in rig.pose.bones:
                for link in _eye_links(rig):
                    link.subtarget = EYE_MASTER
                rig.pose.bones[EYE_INPUT].driver_remove("location")
            activate(context, rig, 'EDIT')
            bones = rig.data.edit_bones
            if name == EYE_MASTER and EYE_INPUT in bones:
                bones.remove(bones[EYE_INPUT])
            if legacy:
                bones[pivot_name].parent = bones[head_name]
            else:
                bones[name].parent = bones[head_name]
                if pivot_name in bones:
                    bones.remove(bones[pivot_name])
            bpy.ops.object.mode_set(mode='OBJECT')
            if not had_group and COLLECTION in rig.data.collections:
                rig.data.collections.remove(rig.data.collections[COLLECTION])
            state.restore_context()
        raise ConversionRecoveryError(f"Could not attach head follow to {name}: {exc}") from exc
    return True
