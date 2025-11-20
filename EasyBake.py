# EasyBake for Blender 4.5+
# Original idea: Bram Eulaers (CC0)
# This version refactored and extended for Blender 4.5
# - Modular structure
# - Metalness bake (via Emit trick)
# - Position map bake
# - "One-click" multi-pass baking

bl_info = {
    "name": "EasyBake (4.5 Refactor)",
    "author": "Bram Eulaers, refactor by Jake Boulton",
    "version": (2, 0, 1),
    "blender": (4, 5, 0),
    "location": "3D View > N-panel > EasyBake",
    "description": "Simple one-click texture baking for hi→low workflows",
    "category": "3D View",
}

import bpy
import os
from bpy.props import (
    PointerProperty,
    BoolProperty,
    StringProperty,
    IntProperty,
    FloatProperty,
)
from bpy.types import PropertyGroup, Operator, Panel


# ------------------------------------------------------------------------
# Utility helpers
# ------------------------------------------------------------------------


def _ensure_directory(path: str) -> bool:
    """Return True if folder exists or can be created."""
    if not path:
        return False
    norm = bpy.path.abspath(path)
    try:
        os.makedirs(norm, exist_ok=True)
    except OSError:
        return False
    return os.access(norm, os.W_OK)


def _set_active_and_selection(low_obj, high_obj=None):
    """Make low the active object and select relevant objects for baking."""
    view_layer = bpy.context.view_layer
    # Clear selection
    for obj in view_layer.objects:
        obj.select_set(False)

    # Select lowpoly target
    if low_obj is None:
        return

    low_obj.select_set(True)
    view_layer.objects.active = low_obj

    # Select highpoly source(s)
    if high_obj is not None:
        high_obj.select_set(True)


def _get_materials_from_object(obj):
    """Return a set of materials used by the object."""
    mats = set()
    if not obj:
        return mats
    for slot in obj.material_slots:
        if slot.material and slot.material.use_nodes:
            mats.add(slot.material)
    return mats


def _create_bake_image(name, width, height):
    img = bpy.data.images.new(name=name, width=width, height=height)
    img.colorspace_settings.name = "Non-Color"
    return img


def _add_bake_nodes(low_obj, bake_image):
    """
    Add one Image Texture node pointing to bake_image
    to each material used on low_obj.

    Returns dict {material: image_node} for later cleanup.
    """
    mat_nodes = {}
    if not low_obj:
        return mat_nodes

    for mat in _get_materials_from_object(low_obj):
        nodes = mat.node_tree.nodes
        tex = nodes.new("ShaderNodeTexImage")
        tex.image = bake_image
        tex.select = True
        nodes.active = tex
        mat_nodes[mat] = tex
    return mat_nodes


def _remove_bake_nodes(mat_nodes):
    """Remove the bake image nodes we added."""
    for mat, node in mat_nodes.items():
        if mat and mat.node_tree and node in mat.node_tree.nodes:
            mat.node_tree.nodes.remove(node)


def _set_cycles_bake_settings(
    settings, scene, use_selected_to_active, use_cage, cage_obj
):
    """Configure Cycles bake settings from EasyBakeSettings."""
    bake = scene.render.bake

    bake.margin = settings.margin
    bake.use_clear = True
    bake.use_selected_to_active = use_selected_to_active

    # Normal map is tangent space by default; others ignore this.
    bake.normal_space = "TANGENT"

    # Cage options
    bake.use_cage = False
    bake.cage_extrusion = settings.cage_extrusion

    if use_cage and cage_obj is not None:
        bake.use_cage = True
        bake.cage_object = cage_obj.name
    else:
        bake.cage_object = ""


def _save_bake_image(bake_image, settings, suffix: str):
    """Save current bake image to disk with given suffix."""
    folder = bpy.path.abspath(settings.folder)
    prefix = settings.prefix or ""
    filename = f"{prefix}{suffix}.png"
    filepath = os.path.join(folder, filename)

    bake_image.filepath_raw = filepath
    bake_image.file_format = "PNG"
    bake_image.save()


def _bake_pass(
    pass_type: str, samples: int, settings, low_obj, high_obj, bake_image, suffix: str
):
    """Generic bake pass: assumes bake nodes are set up and Cycles is active."""
    scene = bpy.context.scene
    scene.cycles.samples = max(1, samples)

    use_selected_to_active = high_obj is not None
    _set_cycles_bake_settings(
        settings, scene, use_selected_to_active, settings.use_cage, settings.cage_obj
    )

    _set_active_and_selection(low_obj, high_obj if use_selected_to_active else None)

    bpy.ops.object.bake(
        type=pass_type,
        target="IMAGE_TEXTURES",
        use_clear=True,
    )

    _save_bake_image(bake_image, settings, suffix)


# ------------------------------------------------------------------------
# Metalness bake (via Emission trick)
# ------------------------------------------------------------------------


class _MetalBakeContext:
    """Helper to track temporary materials for metallic baking."""

    def __init__(self):
        # {obj: [(slot_index, original_mat, temp_mat)]}
        self.per_object_slots = {}


def _make_metallic_temp_material(orig_mat):
    """
    Duplicate a material and rewire it so that whatever drives Principled Metallic
    is emitted as pure Emission (for EMIT baking).
    """
    mat = orig_mat.copy()
    mat.name = orig_mat.name + "_EB_METAL_TEMP"
    nt = mat.node_tree
    nodes = nt.nodes
    links = nt.links

    principled = None
    out_node = None

    for n in nodes:
        if n.type == "BSDF_PRINCIPLED" and principled is None:
            principled = n
        if n.type == "OUTPUT_MATERIAL" and getattr(n, "is_active_output", True):
            out_node = n

    if principled is None or out_node is None:
        # No principled / no output; nothing smart we can do
        return mat

    # Create emission node
    emit = nodes.new("ShaderNodeEmission")

    metallic_input = principled.inputs.get("Metallic")
    if metallic_input is not None:
        # If something is connected to Metallic, route that into Emission Color
        if metallic_input.is_linked:
            for link in metallic_input.links:
                links.new(link.from_socket, emit.inputs["Color"])
        else:
            # Constant metallic value
            val = metallic_input.default_value
            emit.inputs["Color"].default_value = (val, val, val, 1.0)
    else:
        emit.inputs["Color"].default_value = (0.0, 0.0, 0.0, 1.0)

    # Disconnect existing Surface links
    surf_input = out_node.inputs.get("Surface")
    if surf_input is not None:
        for link in list(surf_input.links):
            links.remove(link)

        links.new(emit.outputs["Emission"], surf_input)

    return mat


def _prepare_metallic_materials(low_obj) -> _MetalBakeContext:
    """
    For each material slot on low_obj, create a metallic temp material
    and assign it. Returns context for later restoration.
    """
    ctx = _MetalBakeContext()
    if not low_obj:
        return ctx

    slots_info = []
    for i, slot in enumerate(low_obj.material_slots):
        if slot.material is None:
            continue
        orig = slot.material
        temp = _make_metallic_temp_material(orig)
        slot.material = temp
        slots_info.append((i, orig, temp))

    ctx.per_object_slots[low_obj] = slots_info
    return ctx


def _restore_metallic_materials(ctx: _MetalBakeContext):
    """Restore original materials and remove temp ones."""
    for obj, slots_info in ctx.per_object_slots.items():
        for slot_index, orig_mat, temp_mat in slots_info:
            if obj and 0 <= slot_index < len(obj.material_slots):
                obj.material_slots[slot_index].material = orig_mat
            # Remove temp material from bpy.data (if not used elsewhere)
            if temp_mat and temp_mat.users == 0:
                bpy.data.materials.remove(temp_mat, do_unlink=True)


def _bake_metallic(settings, low_obj, high_obj, bake_image):
    """
    Do metallic bake as EMIT using temporary emission-only materials.
    """
    # Prepare temp materials
    ctx = _prepare_metallic_materials(low_obj)

    try:
        _bake_pass(
            "EMIT",
            settings.samples_metallic,
            settings,
            low_obj,
            high_obj,
            bake_image,
            settings.suffix_metallic,
        )
    finally:
        _restore_metallic_materials(ctx)


# ------------------------------------------------------------------------
# Properties
# ------------------------------------------------------------------------


class EasyBakeSettings(PropertyGroup):
    # Core objects
    low_obj: PointerProperty(
        name="Lowpoly",
        type=bpy.types.Object,
        description="Lowpoly target object (receives baked textures)",
    )
    high_obj: PointerProperty(
        name="Highpoly",
        type=bpy.types.Object,
        description="Highpoly source object (optional for selected-to-active baking)",
    )
    use_selected_to_active: BoolProperty(
        name="Use Selected to Active",
        description="Bake from highpoly to lowpoly using Selected to Active",
        default=True,
    )

    # Cage options
    use_cage: BoolProperty(
        name="Use Cage",
        description="Use custom cage object for baking",
        default=False,
    )
    cage_obj: PointerProperty(
        name="Cage",
        type=bpy.types.Object,
        description="Cage object to use for Selected to Active baking",
    )
    cage_extrusion: FloatProperty(
        name="Cage Extrusion",
        description="Inflate lowpoly when not using cage object",
        default=0.1,
        min=0.0,
        soft_max=10.0,
    )

    # Output
    folder: StringProperty(
        name="Folder",
        description="Folder to save baked textures",
        subtype="DIR_PATH",
        default="//",
    )
    prefix: StringProperty(
        name="Prefix",
        description="Filename prefix for baked textures",
        default="EB_",
    )

    width: IntProperty(
        name="Width",
        default=2048,
        min=1,
    )
    height: IntProperty(
        name="Height",
        default=2048,
        min=1,
    )
    margin: IntProperty(
        name="Margin",
        default=4,
        min=0,
        soft_max=32,
    )

    # Pass toggles & settings

    # Normal
    bake_normal: BoolProperty(name="Normal", default=True)
    suffix_normal: StringProperty(name="Normal Suffix", default="_N")
    samples_normal: IntProperty(name="Normal Samples", default=64, min=1)

    # Diffuse (albedo)
    bake_diffuse: BoolProperty(name="Diffuse", default=False)
    suffix_diffuse: StringProperty(name="Diffuse Suffix", default="_D")
    samples_diffuse: IntProperty(name="Diffuse Samples", default=64, min=1)

    # AO
    bake_ao: BoolProperty(name="Ambient Occlusion", default=False)
    suffix_ao: StringProperty(name="AO Suffix", default="_AO")
    samples_ao: IntProperty(name="AO Samples", default=64, min=1)

    # Roughness
    bake_roughness: BoolProperty(name="Roughness", default=False)
    suffix_roughness: StringProperty(name="Roughness Suffix", default="_R")
    samples_roughness: IntProperty(name="Roughness Samples", default=64, min=1)

    # Emission
    bake_emit: BoolProperty(name="Emission", default=False)
    suffix_emit: StringProperty(name="Emission Suffix", default="_E")
    samples_emit: IntProperty(name="Emission Samples", default=32, min=1)

    # Metallic (via EMIT trick)
    bake_metallic: BoolProperty(
        name="Metallic",
        description="Bake metallic channel via emission trick",
        default=False,
    )
    suffix_metallic: StringProperty(name="Metallic Suffix", default="_M")
    samples_metallic: IntProperty(name="Metallic Samples", default=16, min=1)

    # Position
    bake_position: BoolProperty(
        name="Position",
        description="Bake world-space position map",
        default=False,
    )
    suffix_position: StringProperty(name="Position Suffix", default="_POS")
    samples_position: IntProperty(name="Position Samples", default=16, min=1)


# ------------------------------------------------------------------------
# Operator
# ------------------------------------------------------------------------


class EASYBAKE_OT_Bake(Operator):
    """Bake all enabled passes for the selected low/high objects"""

    bl_idname = "easybake.bake"
    bl_label = "Bake"
    bl_options = {"UNDO"}

    def _validate(self, settings: EasyBakeSettings):
        if settings.low_obj is None:
            self.report({"WARNING"}, "Assign a Lowpoly object.")
            return False

        if settings.use_selected_to_active and settings.high_obj is None:
            self.report(
                {"WARNING"},
                "Selected to Active is enabled but no Highpoly object is set.",
            )
            return False

        if not _ensure_directory(settings.folder):
            self.report({"WARNING"}, "Invalid or unwritable output folder.")
            return False

        if settings.width <= 0 or settings.height <= 0:
            self.report({"WARNING"}, "Width and Height must be > 0.")
            return False

        if not any(
            [
                settings.bake_normal,
                settings.bake_diffuse,
                settings.bake_ao,
                settings.bake_roughness,
                settings.bake_emit,
                settings.bake_metallic,
                settings.bake_position,
            ]
        ):
            self.report({"WARNING"}, "No bake passes enabled.")
            return False

        return True

    def execute(self, context):
        scene = context.scene
        settings: EasyBakeSettings = scene.easybake

        if not self._validate(settings):
            return {"CANCELLED"}

        low = settings.low_obj
        high = settings.high_obj if settings.use_selected_to_active else None

        # Store original renderer
        orig_engine = scene.render.engine
        scene.render.engine = "CYCLES"

        # Create bake image and nodes
        bake_image = _create_bake_image("EasyBakeTemp", settings.width, settings.height)
        mat_nodes = _add_bake_nodes(low, bake_image)

        try:
            # Normal
            if settings.bake_normal:
                _bake_pass(
                    "NORMAL",
                    settings.samples_normal,
                    settings,
                    low,
                    high,
                    bake_image,
                    settings.suffix_normal,
                )

            # Diffuse (color only)
            if settings.bake_diffuse:
                # Configure diffuse filter: color only
                scene.render.bake.use_pass_direct = False
                scene.render.bake.use_pass_indirect = False
                scene.render.bake.use_pass_color = True
                _bake_pass(
                    "DIFFUSE",
                    settings.samples_diffuse,
                    settings,
                    low,
                    high,
                    bake_image,
                    settings.suffix_diffuse,
                )

            # AO
            if settings.bake_ao:
                _bake_pass(
                    "AO",
                    settings.samples_ao,
                    settings,
                    low,
                    high,
                    bake_image,
                    settings.suffix_ao,
                )

            # Roughness
            if settings.bake_roughness:
                _bake_pass(
                    "ROUGHNESS",
                    settings.samples_roughness,
                    settings,
                    low,
                    high,
                    bake_image,
                    settings.suffix_roughness,
                )

            # Emission
            if settings.bake_emit:
                _bake_pass(
                    "EMIT",
                    settings.samples_emit,
                    settings,
                    low,
                    high,
                    bake_image,
                    settings.suffix_emit,
                )

            # Metallic via emission trick
            if settings.bake_metallic:
                _bake_metallic(settings, low, high, bake_image)

            # Position
            if settings.bake_position:
                _bake_pass(
                    "POSITION",
                    settings.samples_position,
                    settings,
                    low,
                    high,
                    bake_image,
                    settings.suffix_position,
                )

        finally:
            # Cleanup
            _remove_bake_nodes(mat_nodes)

            # Remove temporary image from data
            if bake_image and bake_image.users == 0:
                bpy.data.images.remove(bake_image, do_unlink=True)

            # Restore renderer
            scene.render.engine = orig_engine

        self.report({"INFO"}, "EasyBake finished.")
        return {"FINISHED"}


# ------------------------------------------------------------------------
# UI
# ------------------------------------------------------------------------


class EASYBAKE_PT_Panel(Panel):
    bl_label = "EasyBake"
    bl_idname = "EASYBAKE_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "EasyBake"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        settings: EasyBakeSettings = scene.easybake

        # Objects
        box = layout.box()
        col = box.column(align=True)
        col.label(text="Objects")
        col.prop(settings, "low_obj")
        col.prop(settings, "high_obj")
        col.prop(settings, "use_selected_to_active")

        # Cage
        col.separator()
        col.prop(settings, "use_cage")
        row = col.row()
        row.enabled = settings.use_cage
        row.prop(settings, "cage_obj")
        row = col.row()
        row.enabled = not settings.use_cage
        row.prop(settings, "cage_extrusion")

        # Output
        box = layout.box()
        col = box.column(align=True)
        col.label(text="Output")
        col.prop(settings, "folder")
        col.prop(settings, "prefix")
        row = col.row(align=True)
        row.prop(settings, "width")
        row.prop(settings, "height")
        col.prop(settings, "margin")

        # Passes
        box = layout.box()
        col = box.column(align=True)
        col.label(text="Passes")

        # Normal
        row = col.row(align=True)
        row.prop(settings, "bake_normal", text="Normal")
        row.prop(settings, "suffix_normal", text="")
        row.prop(settings, "samples_normal", text="S")

        # Diffuse
        row = col.row(align=True)
        row.prop(settings, "bake_diffuse", text="Diffuse")
        row.prop(settings, "suffix_diffuse", text="")
        row.prop(settings, "samples_diffuse", text="S")

        # AO
        row = col.row(align=True)
        row.prop(settings, "bake_ao", text="AO")
        row.prop(settings, "suffix_ao", text="")
        row.prop(settings, "samples_ao", text="S")

        # Roughness
        row = col.row(align=True)
        row.prop(settings, "bake_roughness", text="Roughness")
        row.prop(settings, "suffix_roughness", text="")
        row.prop(settings, "samples_roughness", text="S")

        # Emission
        row = col.row(align=True)
        row.prop(settings, "bake_emit", text="Emission")
        row.prop(settings, "suffix_emit", text="")
        row.prop(settings, "samples_emit", text="S")

        # Metallic
        row = col.row(align=True)
        row.prop(settings, "bake_metallic", text="Metallic")
        row.prop(settings, "suffix_metallic", text="")
        row.prop(settings, "samples_metallic", text="S")

        # Position
        row = col.row(align=True)
        row.prop(settings, "bake_position", text="Position")
        row.prop(settings, "suffix_position", text="")
        row.prop(settings, "samples_position", text="S")

        # Bake button
        layout.separator()
        layout.operator("easybake.bake", icon="RENDER_STILL")


# ------------------------------------------------------------------------
# Registration
# ------------------------------------------------------------------------

classes = (
    EasyBakeSettings,
    EASYBAKE_OT_Bake,
    EASYBAKE_PT_Panel,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.easybake = PointerProperty(type=EasyBakeSettings)


def unregister():
    del bpy.types.Scene.easybake
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
