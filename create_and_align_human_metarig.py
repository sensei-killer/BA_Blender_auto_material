import bpy
from types import SimpleNamespace
from mathutils import Vector

# Create a fresh Rigify Human metarig, remove face bones, then align it to the
# source character skeleton. This script is intended to be run inside Blender.
#
# Select the source armature, then run this script. It creates a fresh Rigify
# Human metarig and aligns it to the selected source.
#
# Updated spine policy:
# - Keep the standard Human spine chain, including spine.001 and spine.002.
# - spine.001 is a very short required transition bone and is not used as a
#   main source-mapped torso segment.
# - spine.002 carries the main lower-to-upper torso mapping.

OUTPUT_NAME_SUFFIX = "_metarig_auto"
BACKUP_EXISTING_OUTPUT = True
INITIAL_METARIG_SCALE = 0.38
HEAD_BONE_LENGTH = 0.25
STRUCTURAL_TOE_LENGTH = 0.06
STRUCTURAL_TOE_ROOT_DISTANCE = 0.04

REMOVE_FACE = True
FINGER_PREFIXES = ("thumb", "f_index", "f_middle", "f_ring", "f_pinky")
SPINE_001_HEIGHT_RATIO = 0.003
SPINE_001_MIN_LENGTH = 0.003
MIN_BONE_LENGTH = 0.001

WORLD_Z = Vector((0.0, 0.0, 1.0))
WORLD_X = Vector((1.0, 0.0, 0.0))
WORLD_NEG_Y = Vector((0.0, -1.0, 0.0))

report = {
    "created": [],
    "deleted": [],
    "aligned": [],
    "derived": [],
    "missing_source": [],
    "missing_target": [],
    "warnings": [],
}


def resolve_source_armature():
    selected = [obj for obj in bpy.context.selected_objects if obj.type == "ARMATURE"]
    if len(selected) != 1:
        raise RuntimeError(f"Select exactly one source armature before running. Got {len(selected)} armatures.")
    report["created"].append(f"Using selected source armature: {selected[0].name}")
    return selected[0]


def unique_name(base):
    if bpy.data.objects.get(base) is None:
        return base
    index = 1
    while bpy.data.objects.get(f"{base}.{index:03d}") is not None:
        index += 1
    return f"{base}.{index:03d}"


def output_name_for_source(source):
    return f"{source.name}{OUTPUT_NAME_SUFFIX}"


def archive_existing_output(output_name):
    obj = bpy.data.objects.get(output_name)
    if obj is None:
        return
    if not BACKUP_EXISTING_OUTPUT:
        bpy.data.objects.remove(obj, do_unlink=True)
        report["deleted"].append(f"Removed existing {output_name}")
        return
    new_name = unique_name(f"{output_name}_old")
    obj.name = new_name
    obj.data.name = new_name
    obj.hide_viewport = True
    obj.hide_render = True
    report["created"].append(f"Archived existing output as hidden {new_name}")


def align_metarig_object_to_source(source, metarig):
    metarig.matrix_world = source.matrix_world.copy()
    bpy.context.view_layer.update()
    report["derived"].append(f"Aligned {metarig.name} object transform to {source.name}")


def create_human_metarig(source, unit_scale=1.0):
    output_name = output_name_for_source(source)
    archive_existing_output(output_name)
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="DESELECT")
    before = set(bpy.data.objects)
    bpy.ops.object.armature_human_metarig_add()
    after = set(bpy.data.objects)
    new_objects = [obj for obj in after - before if obj.type == "ARMATURE"]
    obj = bpy.context.object if bpy.context.object and bpy.context.object.type == "ARMATURE" else None
    if obj is None and new_objects:
        obj = new_objects[0]
    if obj is None:
        raise RuntimeError("Rigify human metarig operator did not create an armature")
    obj.name = output_name
    obj.data.name = output_name
    align_metarig_object_to_source(source, obj)
    obj.scale = obj.scale * (INITIAL_METARIG_SCALE / unit_scale)
    bpy.context.view_layer.update()
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
    bpy.context.view_layer.update()
    report["created"].append(f"Created {output_name} from Rigify Human metarig")
    report["derived"].append(f"Scaled {output_name} uniformly to {INITIAL_METARIG_SCALE} and applied scale")
    return obj


def src_bone(source, name):
    bone = source.data.bones.get(name)
    if bone is None:
        report["missing_source"].append(name)
    return bone


def src_head(source, name):
    bone = src_bone(source, name)
    if bone is None:
        return None
    return source.matrix_world @ bone.head_local


def src_tail(source, name):
    bone = src_bone(source, name)
    if bone is None:
        return None
    return source.matrix_world @ bone.tail_local


def midpoint(a, b):
    if a is None or b is None:
        return None
    return a.lerp(b, 0.5)


def average(points):
    valid = [p for p in points if p is not None]
    if not valid:
        return None
    total = Vector((0.0, 0.0, 0.0))
    for p in valid:
        total += p
    return total / len(valid)


def normalized_or(vec, fallback):
    if vec is None or vec.length < 1e-8:
        return fallback.normalized()
    return vec.normalized()


def horizontal_direction(vec, fallback=WORLD_NEG_Y):
    if vec is None:
        flat = Vector((fallback.x, fallback.y, 0.0))
        return normalized_or(flat, WORLD_NEG_Y)
    flat = Vector((vec.x, vec.y, 0.0))
    if flat.length < 1e-8:
        fallback_flat = Vector((fallback.x, fallback.y, 0.0))
        return normalized_or(fallback_flat, WORLD_NEG_Y)
    return flat.normalized()


def to_target_local(target, point_world):
    return target.matrix_world.inverted() @ point_world


def safe_tail(head, tail, fallback_dir=WORLD_Z, fallback_len=MIN_BONE_LENGTH):
    if head is None or tail is None:
        return head, tail
    if (tail - head).length >= MIN_BONE_LENGTH:
        return head, tail
    direction = normalized_or(fallback_dir, WORLD_Z)
    return head, head + direction * max(fallback_len, MIN_BONE_LENGTH)


def original_world_bone_points(target):
    points = {}
    mw = target.matrix_world
    for b in target.data.bones:
        head = mw @ b.head_local
        tail = mw @ b.tail_local
        vec = tail - head
        points[b.name] = {
            "head": head,
            "tail": tail,
            "length": max(vec.length, MIN_BONE_LENGTH),
            "direction": normalized_or(vec, WORLD_Z),
        }
    return points


def source_character_height(source):
    points = []
    for bone in source.data.bones:
        points.append(source.matrix_world @ bone.head_local)
        points.append(source.matrix_world @ bone.tail_local)
    if not points:
        return 1.0
    return max(p.z for p in points) - min(p.z for p in points)


def source_ground_height(source, ground_meshes=None):
    heights = []
    for mesh in ground_meshes or []:
        if mesh is None or mesh.type != "MESH":
            continue
        matrix_world = mesh.matrix_world
        heights.extend((matrix_world @ vertex.co).z for vertex in mesh.data.vertices)
    if heights:
        return min(heights)
    return source.matrix_world.translation.z


def set_edit_bone(edit_bones, target, name, head_world, tail_world, fallback_dir=WORLD_Z):
    eb = edit_bones.get(name)
    if eb is None:
        report["missing_target"].append(name)
        return False
    if head_world is None or tail_world is None:
        report["warnings"].append(f"Skipped {name}: invalid source point")
        return False
    head_world, tail_world = safe_tail(head_world, tail_world, fallback_dir)
    eb.head = to_target_local(target, head_world)
    eb.tail = to_target_local(target, tail_world)
    report["aligned"].append(name)
    return True


def set_edit_bone_by_direction(edit_bones, target, original_points, name, head_world, direction_world=None, length=None):
    original = original_points.get(name, {})
    direction = direction_world if direction_world is not None else original.get("direction", WORLD_Z)
    direction = normalized_or(direction, WORLD_Z)
    bone_len = length if length is not None else original.get("length", MIN_BONE_LENGTH)
    tail_world = head_world + direction * max(bone_len, MIN_BONE_LENGTH) if head_world is not None else None
    return set_edit_bone(edit_bones, target, name, head_world, tail_world, direction)


def align_chain(edit_bones, target, entries):
    for name, head, tail in entries:
        direction = (tail - head) if head is not None and tail is not None else WORLD_Z
        set_edit_bone(edit_bones, target, name, head, tail, direction)


def chain_direction_from_points(points, fallback):
    valid = [p for p in points if p is not None]
    if len(valid) >= 2:
        return normalized_or(valid[-1] - valid[0], fallback)
    return normalized_or(fallback, WORLD_Z)


def delete_face_bones(edit_bones):
    if not REMOVE_FACE:
        return
    roots = [edit_bones.get("face")]
    face_roots = [bone for bone in roots if bone is not None]
    if not face_roots:
        report["warnings"].append("No face root found to remove")
        return
    to_delete = set()

    def collect(bone):
        to_delete.add(bone.name)
        for child in bone.children:
            collect(child)

    for root in face_roots:
        collect(root)

    # Delete leaves first.
    for name in sorted(to_delete, key=lambda n: len(edit_bones[n].children) if edit_bones.get(n) else 0, reverse=True):
        bone = edit_bones.get(name)
        if bone is not None:
            edit_bones.remove(bone)
            report["deleted"].append(name)


def remove_bone_subtree(edit_bones, root_name, reason):
    root = edit_bones.get(root_name)
    if root is None:
        return
    to_delete = []

    def collect(bone):
        for child in bone.children:
            collect(child)
        to_delete.append(bone.name)

    collect(root)
    for name in to_delete:
        bone = edit_bones.get(name)
        if bone is not None:
            edit_bones.remove(bone)
            report["deleted"].append(f"{name} ({reason})")


def delete_missing_optional_fingers(source, edit_bones):
    for side in ("L", "R"):
        present = {i for i in range(len(FINGER_PREFIXES)) if f"Bip001 {side} Finger{i}" in source.data.bones}
        for i, prefix in enumerate(FINGER_PREFIXES):
            if i not in present:
                remove_bone_subtree(edit_bones, f"{prefix}.01.{side}", f"missing {side} {prefix}")

        # Rigify's palm rig starts at palm.01 and needs at least one sibling.
        # The thumb also lives under palm.01, so detach surviving digits first.
        palms = present - {0}
        if 1 not in palms or len(palms) < 2:
            palms.clear()
        for i in range(1, 5):
            palm = edit_bones.get(f"palm.0{i}.{side}")
            if palm is None or i in palms:
                continue
            for child in list(palm.children):
                child.use_connect = False
                child.parent = edit_bones[f"hand.{side}"]
            report["deleted"].append(palm.name)
            edit_bones.remove(palm)


def align_spine(source, target, edit_bones, original_points):
    pelvis_h = src_head(source, "Bip001 Pelvis")
    lower_h = src_head(source, "Bip001 Spine")
    chest_h = src_head(source, "Bip001 Spine1")
    neck_h = src_head(source, "Bip001 Neck")
    head_h = src_head(source, "Bip001 Head")
    neck_mid = midpoint(neck_h, head_h)

    height = source_character_height(source)
    micro_len = max(height * SPINE_001_HEIGHT_RATIO, SPINE_001_MIN_LENGTH)
    spine_axis = chain_direction_from_points([lower_h, chest_h], WORLD_Z)
    micro_tail = lower_h + spine_axis * micro_len if lower_h is not None else None

    head_len = HEAD_BONE_LENGTH
    head_tail = head_h + WORLD_Z * head_len if head_h is not None else None

    align_chain(edit_bones, target, [
        ("spine", pelvis_h, lower_h),
        ("spine.001", lower_h, micro_tail),
        ("spine.002", micro_tail, chest_h),
        ("spine.003", chest_h, neck_h),
        ("spine.004", neck_h, neck_mid),
        ("spine.005", neck_mid, head_h),
        ("spine.006", head_h, head_tail),
    ])
    report["derived"].append(f"spine.001 kept as micro transition bone length={micro_len:.5f}")


def align_finger_chain(edit_bones, target, original_points, side, rig_prefix, first_head, second_head, second_tail):
    suffix = ".L" if side == "L" else ".R"
    b1 = f"{rig_prefix}.01{suffix}"
    b2 = f"{rig_prefix}.02{suffix}"
    b3 = f"{rig_prefix}.03{suffix}"

    if first_head is None:
        report["warnings"].append(f"Skipped {b1}/{b2}/{b3}: missing first finger head")
        return

    fallback_dir = original_points.get(b1, {}).get("direction", WORLD_Z)
    axis = chain_direction_from_points([first_head, second_head], fallback_dir)

    len1 = original_points.get(b1, {}).get("length", MIN_BONE_LENGTH)
    len2 = original_points.get(b2, {}).get("length", MIN_BONE_LENGTH)
    len3 = original_points.get(b3, {}).get("length", MIN_BONE_LENGTH)

    h1 = first_head
    h2 = second_head if second_head is not None else h1 + axis * len1
    if second_tail is not None and second_head is not None:
        len2 = max((second_tail - second_head).length, len2)
    h3 = h2 + axis * len2

    set_edit_bone(edit_bones, target, b1, h1, h2, axis)
    set_edit_bone(edit_bones, target, b2, h2, h3, axis)
    set_edit_bone(edit_bones, target, b3, h3, h3 + axis * len3, axis)
    report["derived"].append(f"{b1}/{b2}/{b3} use joint axis, not source short-bone tail")


def source_toe_points(source, side, ground_z):
    src_side = "L" if side == "L" else "R"
    foot_name = f"Bip001 {src_side} Foot"
    toe_name = f"Bip001 {src_side} Toe0"
    foot_head = src_head(source, foot_name)
    toe = source.data.bones.get(toe_name)
    if toe is not None:
        return foot_head, src_head(source, toe_name), src_tail(source, toe_name)

    toe_rig_name = f"toe.{side}"
    foot_tail = src_tail(source, foot_name)
    toe_head = None
    toe_tail = None
    if foot_head is not None and foot_tail is not None:
        foot_direction = normalized_or(foot_tail - foot_head, WORLD_NEG_Y)
        toe_head = foot_head + foot_direction * STRUCTURAL_TOE_ROOT_DISTANCE
        toe_head.z = ground_z
        toe_tail = toe_head + WORLD_Z * STRUCTURAL_TOE_LENGTH
    report["derived"].append(
        f"{toe_rig_name} uses a grounded vertical structural segment because {toe_name} is absent"
    )
    return foot_head, toe_head, toe_tail


def align_toe(edit_bones, target, side, toe_head, toe_tail):
    suffix = ".L" if side == "L" else ".R"
    name = f"toe{suffix}"
    direction = (toe_tail - toe_head) if toe_head is not None and toe_tail is not None else WORLD_Z
    if set_edit_bone(edit_bones, target, name, toe_head, toe_tail, direction):
        report["derived"].append(f"{name} aligned to the source or grounded structural toe segment")


def derive_heel(target, edit_bones, side, foot_head, toe_head, toe_tail):
    suffix = ".L" if side == "L" else ".R"
    name = f"heel.02{suffix}"
    eb = edit_bones.get(name)
    if eb is None:
        report["missing_target"].append(name)
        return

    if foot_head is None or toe_head is None:
        report["warnings"].append(f"Skipped {name}: missing foot/toe source")
        return

    foot_dir = horizontal_direction(toe_head - foot_head, WORLD_NEG_Y)
    center = foot_head - foot_dir * 0.035
    center.z = min([p.z for p in [foot_head, toe_head, toe_tail] if p is not None])

    half_len = max(eb.length, 0.02) * 0.5
    side_dir = WORLD_X if side == "L" else -WORLD_X
    head = center - side_dir * half_len
    tail = center + side_dir * half_len
    set_edit_bone(edit_bones, target, name, head, tail, side_dir)
    report["derived"].append(f"{name} derived from foot/toe contact")


def align_side(source, target, edit_bones, original_points, side, ground_z):
    src_side = "L" if side == "L" else "R"
    suffix = ".L" if side == "L" else ".R"

    clav = f"Bip001 {src_side} Clavicle"
    upper = f"Bip001 {src_side} UpperArm"
    fore = f"Bip001 {src_side} Forearm"
    hand = f"Bip001 {src_side} Hand"
    finger1 = f"Bip001 {src_side} Finger1"
    finger2 = f"Bip001 {src_side} Finger2"
    finger3 = f"Bip001 {src_side} Finger3"

    hand_tail = average([
        src_head(source, finger1),
        src_head(source, finger2),
        src_head(source, finger3),
    ])
    hand_head = src_head(source, hand)
    if hand_tail is None:
        hand_tail = src_head(source, f"Bip001 {src_side} Finger4")
    if hand_tail is None:
        # FBX hand tails can point across the wrist. Use their length, not their roll.
        axis = hand_head - src_head(source, fore)
        length = (src_tail(source, hand) - hand_head).length
        hand_tail = hand_head + axis.normalized() * min(length, axis.length * 0.5)
        report["derived"].append(f"hand{suffix} continues the forearm without fingers")

    align_chain(edit_bones, target, [
        (f"shoulder{suffix}", src_head(source, clav), src_head(source, upper)),
        (f"upper_arm{suffix}", src_head(source, upper), src_head(source, fore)),
        (f"forearm{suffix}", src_head(source, fore), src_head(source, hand)),
        (f"hand{suffix}", hand_head, hand_tail),
    ])

    thigh = f"Bip001 {src_side} Thigh"
    calf = f"Bip001 {src_side} Calf"
    foot = f"Bip001 {src_side} Foot"
    foot_head, toe_head, toe_tail = source_toe_points(source, side, ground_z)

    align_chain(edit_bones, target, [
        (f"thigh{suffix}", src_head(source, thigh), src_head(source, calf)),
        (f"shin{suffix}", src_head(source, calf), src_head(source, foot)),
        (f"foot{suffix}", foot_head, toe_head),
    ])
    align_toe(edit_bones, target, side, toe_head, toe_tail)
    derive_heel(target, edit_bones, side, foot_head, toe_head, toe_tail)

    pelvis_head = src_head(source, "Bip001 Pelvis")
    thigh_head = src_head(source, thigh)
    set_edit_bone(edit_bones, target, f"pelvis{suffix}", pelvis_head, thigh_head, WORLD_Z)

    palm_sources = {
        "palm.01": src_head(source, finger1),
        "palm.02": src_head(source, finger2),
        "palm.03": src_head(source, finger3),
        "palm.04": src_head(source, f"Bip001 {src_side} Finger4"),
    }
    old_hand_head = original_points.get(f"hand{suffix}", {}).get("head")
    for palm_name, finger_root in palm_sources.items():
        name = f"{palm_name}{suffix}"
        if edit_bones.get(name) is None:
            continue
        old_head = original_points.get(name, {}).get("head")
        offset = (old_head - old_hand_head) if old_head is not None and old_hand_head is not None else Vector((0.0, 0.0, 0.0))
        if hand_head is not None and finger_root is not None:
            head = (hand_head + offset).lerp(finger_root, 0.35)
        else:
            head = finger_root or hand_head
        set_edit_bone_by_direction(edit_bones, target, original_points, name, head)
        report["derived"].append(f"{name} keeps metarig palm direction")

    for i, rig_prefix in enumerate(FINGER_PREFIXES):
        first = f"Bip001 {src_side} Finger{i}"
        second = first + "1"
        if edit_bones.get(f"{rig_prefix}.01{suffix}") is None:
            continue
        align_finger_chain(
            edit_bones,
            target,
            original_points,
            side,
            rig_prefix,
            src_head(source, first),
            src_head(source, second),
            src_tail(source, second),
        )


def align_breast_optional(source, target, edit_bones, original_points):
    optional = [
        ("breast.L", "Bone_Breast_L_01"),
        ("breast.R", "Bone_Breast_R_01"),
    ]
    for target_name, source_name in optional:
        if source.data.bones.get(source_name):
            set_edit_bone_by_direction(
                edit_bones,
                target,
                original_points,
                target_name,
                src_head(source, source_name),
            )
            report["derived"].append(f"{target_name} keeps metarig breast direction")
        else:
            report["warnings"].append(f"Optional source missing: {source_name}")


def disable_ik_toe_for_missing_source(source, target):
    for side in ("L", "R"):
        source_name = f"Bip001 {side} Toe0"
        if source.data.bones.get(source_name) is not None:
            continue
        leg = target.pose.bones.get(f"thigh.{side}")
        parameters = leg.rigify_parameters if leg else None
        if parameters is not None and hasattr(parameters, "extra_ik_toe"):
            parameters.extra_ik_toe = False
            report["derived"].append(f"Disabled extra IK toe control for missing source {source_name}")


def align_metarig(source, target, ground_meshes=None, unit_scale=1.0):
    original_points = original_world_bone_points(target)
    ground_z = source_ground_height(source, ground_meshes)
    if unit_scale != 1.0:
        # Fit in unscaled armature units around the source origin. Baking a
        # 0.01 FBX scale into bones alone enlarges local control travel 100x.
        origin = source.matrix_world.translation
        ground_z = origin.z + (ground_z - origin.z) / unit_scale
        matrix = (source.matrix_world.to_3x3() * (1.0 / unit_scale)).to_4x4()
        matrix.translation = origin
        source = SimpleNamespace(data=source.data, matrix_world=matrix)
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.object.select_all(action="DESELECT")
    target.select_set(True)
    bpy.context.view_layer.objects.active = target
    bpy.ops.object.mode_set(mode="EDIT")

    edit_bones = target.data.edit_bones
    delete_face_bones(edit_bones)
    delete_missing_optional_fingers(source, edit_bones)
    align_spine(source, target, edit_bones, original_points)
    align_breast_optional(source, target, edit_bones, original_points)
    align_side(source, target, edit_bones, original_points, "L", ground_z)
    align_side(source, target, edit_bones, original_points, "R", ground_z)

    bpy.ops.object.mode_set(mode="OBJECT")
    if unit_scale != 1.0:
        target.scale *= unit_scale
        bpy.context.view_layer.update()
    disable_ik_toe_for_missing_source(source, target)


def dedupe_report():
    for key in ("created", "deleted", "aligned", "derived", "missing_source", "missing_target", "warnings"):
        seen = set()
        unique = []
        for item in report[key]:
            if item not in seen:
                unique.append(item)
                seen.add(item)
        report[key] = unique


def print_report():
    dedupe_report()
    print("\n=== Create and align Human metarig report ===")
    for key in ("created", "deleted", "aligned", "derived", "missing_source", "missing_target", "warnings"):
        values = report[key]
        print(f"{key}: {len(values)}")
        if key != "aligned":
            for value in values:
                print(f"  - {value}")
    print("=== End report ===\n")


def main(source=None, ground_meshes=None):
    for values in report.values():
        values.clear()
    source = source or resolve_source_armature()
    scale = source.matrix_world.to_scale()
    uniform = min(scale) > 0 and max(scale) - min(scale) < 1e-5 * max(scale)
    unit_scale = scale.x if uniform and abs(scale.x - 1.0) > 1e-5 else 1.0
    target = create_human_metarig(source, unit_scale)
    align_metarig(source, target, ground_meshes, unit_scale)
    print_report()
    return target


if __name__ == '__main__':
    main()
