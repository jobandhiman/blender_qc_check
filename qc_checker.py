bl_info = {
    "name": "QC Checker",
    "author": "Joban",
    "version": (1, 0, 0),
    "blender": (3, 0, 0),
    "location": "View3D > Sidebar (N) > QC",
    "description": "Quality-control checks for 3D assets: duplicate materials, ngons, loose geometry, "
                   "orphan data, world/material node clutter, ORM setup, face orientation, modifiers",
    "category": "3D View",
}

import re
import traceback

import bmesh
import bpy
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty,
                       PointerProperty, StringProperty)

MAX_STORED = 500   # max detail lines stored per check
MAX_SHOWN = 12     # max detail lines shown in the panel
SUFFIX_RE = re.compile(r"^(.*)\.(\d{3,})$")


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

def scope_objects(context, s):
    if s.scope == 'SELECTED':
        return list(context.selected_objects)
    if s.scope == 'ALL':
        return list(bpy.data.objects)
    return list(context.scene.objects)


def unique_meshes(context, s):
    """Yield (object, mesh) once per mesh datablock."""
    seen = set()
    for obj in scope_objects(context, s):
        if obj.type != 'MESH' or obj.data is None:
            continue
        key = obj.data.name_full
        if key in seen:
            continue
        seen.add(key)
        if obj.mode == 'EDIT':
            obj.update_from_editmode()
        yield obj, obj.data


def get_materials(context, s, need_nodes=True):
    """Materials in scope (node-based only unless need_nodes is False)."""
    if s.scope == 'ALL':
        mats = list(bpy.data.materials)
    else:
        seen, mats = set(), []
        for obj in scope_objects(context, s):
            for slot in obj.material_slots:
                m = slot.material
                if m and m.name_full not in seen:
                    seen.add(m.name_full)
                    mats.append(m)
    return sorted((m for m in mats
                   if not m.is_grease_pencil and not m.library and (m.node_tree or not need_nodes)),
                  key=lambda m: m.name)


def upstream(sock):
    """Output socket feeding this input socket (skipping reroutes), or None."""
    seen = set()
    while sock.is_linked:
        link = sock.links[0]
        node = link.from_node
        if node.bl_idname == 'NodeReroute' and node.name not in seen:
            seen.add(node.name)
            sock = node.inputs[0]
            continue
        return link.from_socket
    return None


def short_list(names, limit=5):
    names = list(names)
    text = ", ".join(names[:limit])
    if len(names) > limit:
        text += f" (+{len(names) - limit} more)"
    return text


def reachable_nodes(roots):
    """Names of all nodes that feed (directly or indirectly) into the root nodes."""
    seen, stack = set(), list(roots)
    while stack:
        n = stack.pop()
        if n.name in seen:
            continue
        seen.add(n.name)
        for inp in n.inputs:
            for link in inp.links:
                stack.append(link.from_node)
    return seen


def reaches_principled_input(sock, input_name):
    """True if this output socket (through any nodes) ends in Principled BSDF's <input_name>."""
    seen, stack = set(), [sock]
    while stack:
        sk = stack.pop()
        for link in sk.links:
            n = link.to_node
            if n.bl_idname == 'ShaderNodeBsdfPrincipled':
                if link.to_socket.name == input_name:
                    return True
                continue
            if n.name in seen:
                continue
            seen.add(n.name)
            stack.extend(n.outputs)
    return False


def downstream_separate_nodes(sock):
    """Separate Color/RGB nodes fed by this socket (passing through reroutes only)."""
    found, stack, seen = [], [sock], set()
    while stack:
        sk = stack.pop()
        for link in sk.links:
            n = link.to_node
            if n.bl_idname in {'ShaderNodeSeparateColor', 'ShaderNodeSeparateRGB'}:
                found.append(n)
            elif n.bl_idname == 'NodeReroute' and n.name not in seen:
                seen.add(n.name)
                stack.extend(n.outputs)
    return found


# ----------------------------------------------------------------------------
# Duplicate materials
# ----------------------------------------------------------------------------

def find_duplicate_groups():
    """Return [(base_name, original, [duplicates])].

    Materials are grouped by name with the .001/.002 suffix stripped.
    The original is the one with no suffix if it exists, otherwise the one with
    the lowest suffix (e.g. cement_01.003 when only .003 and .004 exist).
    """
    groups = {}
    for mat in bpy.data.materials:
        if mat.library:
            continue
        m = SUFFIX_RE.match(mat.name)
        base, num = (m.group(1), int(m.group(2))) if m else (mat.name, -1)
        groups.setdefault(base, []).append((num, mat))
    result = []
    for base, items in groups.items():
        if len(items) < 2:
            continue
        items.sort(key=lambda t: (t[0], t[1].name))
        result.append((base, items[0][1], [m for _, m in items[1:]]))
    result.sort(key=lambda g: g[0])
    return result


def check_dupes(context, s):
    return [f"{orig.name}  <-  {', '.join(d.name for d in dups)}"
            for _, orig, dups in find_duplicate_groups()]


# ----------------------------------------------------------------------------
# Mesh checks
# ----------------------------------------------------------------------------

def check_ngons(context, s):
    issues = []
    for obj, me in unique_meshes(context, s):
        count = sum(1 for p in me.polygons if p.loop_total > 4)
        if count:
            issues.append(f"{obj.name}: {count} ngon(s)")
    return issues


def check_loose(context, s):
    issues = []
    for obj, me in unique_meshes(context, s):
        bm = bmesh.new()
        bm.from_mesh(me)
        loose_v = sum(1 for v in bm.verts if not v.link_edges)
        loose_e = sum(1 for e in bm.edges if not e.link_faces)
        bm.free()
        if loose_v or loose_e:
            issues.append(f"{obj.name}: {loose_v} loose vert(s), {loose_e} loose/wire edge(s)")
    return issues


def check_orient(context, s):
    """Recalculate normals on a copy and count faces that would flip.

    Reliable for closed meshes; open meshes (planes, cards) can give false positives.
    """
    issues = []
    for obj, me in unique_meshes(context, s):
        bm = bmesh.new()
        bm.from_mesh(me)
        bm.normal_update()
        old = [f.normal.copy() for f in bm.faces]
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
        bm.normal_update()
        flipped = sum(1 for f, o in zip(bm.faces, old) if f.normal.dot(o) < 0)
        bm.free()
        if flipped:
            issues.append(f"{obj.name}: {flipped} face(s) facing the wrong way")
        if obj.matrix_world.determinant() < 0:
            issues.append(f"{obj.name}: negative scale (flips normals)")
    return issues


def check_modifiers(context, s):
    return [f"{obj.name}: {', '.join(m.name for m in obj.modifiers)}"
            for obj in scope_objects(context, s) if obj.modifiers]


# ----------------------------------------------------------------------------
# Data / node checks
# ----------------------------------------------------------------------------

ORPHAN_ATTRS = [
    "objects", "meshes", "materials", "textures", "images", "node_groups", "curves",
    "cameras", "lights", "actions", "armatures", "collections", "fonts", "worlds",
    "particles", "speakers", "lattices", "metaballs", "volumes", "pointclouds",
    "grease_pencils", "lightprobes", "texts", "sounds", "linestyles",
]


def check_orphans(context, s):
    issues = []
    for attr in ORPHAN_ATTRS:
        coll = getattr(bpy.data, attr, None)
        if coll is None:
            continue
        names = [d.name for d in coll
                 if d.users == 0 and not d.library
                 and d.name not in {"Render Result", "Viewer Node"}]
        if names:
            issues.append(f"{attr}: {len(names)} unused - {short_list(names)}")
    return issues


WORLD_ALLOWED = {'ShaderNodeBackground', 'ShaderNodeOutputWorld'}
MAT_ALLOWED = {'ShaderNodeOutputMaterial', 'ShaderNodeBsdfPrincipled', 'ShaderNodeTexImage',
               'ShaderNodeSeparateColor', 'ShaderNodeSeparateRGB', 'ShaderNodeNormalMap',
               'ShaderNodeTexCoord', 'ShaderNodeMapping', 'NodeFrame', 'NodeReroute'}
SEPARATE_IDS = {'ShaderNodeSeparateColor', 'ShaderNodeSeparateRGB'}
CHAN = {1: "Green", 2: "Blue"}
MAT_NAME_RE = re.compile(r"^m_.+_\d{2,}$")   # m_<anything, underscores ok>_NN
TEX_EXTS = (".png", ".tga", ".jpg", ".jpeg")


def node_title(n):
    if n.bl_idname == 'ShaderNodeTexEnvironment' and n.image:
        return f"{n.label or n.name} [{n.image.name}]"
    return n.label or n.name


def check_world(context, s):
    """World shader must contain exactly one Background and one World Output, nothing else."""
    issues = []
    for world in sorted(bpy.data.worlds, key=lambda w: w.name):
        nt = getattr(world, "node_tree", None)
        if not nt or world.users == 0:
            continue
        extra = [n for n in nt.nodes if n.bl_idname not in WORLD_ALLOWED]
        if extra:
            issues.append(f"World '{world.name}': {len(extra)} extra node(s) - "
                          f"{short_list(node_title(n) for n in extra)}")
        bg = sum(1 for n in nt.nodes if n.bl_idname == 'ShaderNodeBackground')
        out = sum(1 for n in nt.nodes if n.bl_idname == 'ShaderNodeOutputWorld')
        if bg != 1 or out != 1:
            issues.append(f"World '{world.name}': expected 1 Background + 1 World Output "
                          f"(found {bg} and {out})")
    return issues


def check_nodes(context, s):
    """Standard layout: Base Color image, ORM image -> Separate Color, Normal image -> Normal Map."""
    issues = []
    for mat in get_materials(context, s):
        nodes = mat.node_tree.nodes
        outs = [n for n in nodes if n.bl_idname == 'ShaderNodeOutputMaterial']
        if not outs:
            issues.append(f"{mat.name}: no Material Output node")
            continue
        active = [n for n in outs if n.is_active_output] or outs[:1]
        used = reachable_nodes(active)

        extra = [n for n in nodes if n.bl_idname != 'NodeFrame' and n.name not in used]
        if extra:
            issues.append(f"{mat.name}: {len(extra)} unused node(s) - "
                          f"{short_list(n.label or n.name for n in extra)}")

        pbrs = [n for n in nodes if n.bl_idname == 'ShaderNodeBsdfPrincipled' and n.name in used]
        if not pbrs:
            issues.append(f"{mat.name}: no Principled BSDF connected to the output")
            continue
        if len(pbrs) > 1:
            issues.append(f"{mat.name}: {len(pbrs)} Principled BSDF nodes")

        odd = [n for n in nodes if n.name in used and n.bl_idname not in MAT_ALLOWED]
        if odd:
            issues.append(f"{mat.name}: non-standard node(s) - {short_list(n.label or n.name for n in odd)}")

        images = [n for n in nodes if n.bl_idname == 'ShaderNodeTexImage' and n.name in used]
        if not images:
            issues.append(f"{mat.name}: empty material, no image textures attached")
        if len(images) > 3:
            issues.append(f"{mat.name}: {len(images)} image nodes (expected max 3: basecolor, ORM, normal)")
        by_img = {}
        for n in images:
            if n.image:
                by_img.setdefault(n.image.name, []).append(n)
        for img, ns in by_img.items():
            if len(ns) > 1:
                issues.append(f"{mat.name}: image '{img}' loaded in {len(ns)} nodes (possible duplicate)")
        for label, ids in (("Normal Map", {'ShaderNodeNormalMap'}), ("Separate Color", SEPARATE_IDS)):
            count = sum(1 for n in nodes if n.bl_idname in ids and n.name in used)
            if count > 1:
                issues.append(f"{mat.name}: {count} {label} nodes (expected 1)")

        pbr = pbrs[0]
        base = upstream(pbr.inputs['Base Color'])
        if base is not None:
            if base.node.bl_idname != 'ShaderNodeTexImage':
                issues.append(f"{mat.name}: Base Color is not fed directly by an image texture")
            elif base.node.image and base.node.image.colorspace_settings.name != 'sRGB':
                issues.append(f"{mat.name}: Base Color image '{base.node.image.name}' "
                              f"should be sRGB (is {base.node.image.colorspace_settings.name})")
        nrm = upstream(pbr.inputs['Normal'])
        if nrm is not None:
            if nrm.node.bl_idname != 'ShaderNodeNormalMap':
                issues.append(f"{mat.name}: Normal input is not fed by a Normal Map node")
            else:
                tex = upstream(nrm.node.inputs['Color'])
                if tex is None or tex.node.bl_idname != 'ShaderNodeTexImage':
                    issues.append(f"{mat.name}: Normal Map color input is not an image texture")
                elif tex.node.image and tex.node.image.colorspace_settings.name != 'Non-Color':
                    issues.append(f"{mat.name}: normal image '{tex.node.image.name}' should be Non-Color")
    return issues


def is_orm_node(node):
    if node.bl_idname != 'ShaderNodeTexImage':
        return False
    text = " ".join(filter(None, [node.name, node.label, node.image.name if node.image else ""]))
    return bool(re.search(r"(?<![a-z])orm", text.lower()) or re.search(r"(?<![A-Z])ORM", text))


def check_orm(context, s):
    """ORM image -> Separate Color (RGB); Green -> Roughness, Blue -> Metallic."""
    issues = []
    for mat in get_materials(context, s):
        nodes = mat.node_tree.nodes
        found = []

        def add(msg, mat=mat, found=found):
            line = f"{mat.name}: {msg}"
            if line not in found:
                found.append(line)

        for pbr in (n for n in nodes if n.bl_idname == 'ShaderNodeBsdfPrincipled'):
            rough = upstream(pbr.inputs['Roughness'])
            metal = upstream(pbr.inputs['Metallic'])
            if rough is None and metal is None:
                if s.orm_require:
                    add("no ORM map (Roughness/Metallic not driven by a texture)")
                continue
            for label, src, idx in (("Roughness", rough, 1), ("Metallic", metal, 2)):
                if src is None:
                    add(f"{label} not connected (expected ORM {CHAN[idx]} channel)")
                    continue
                sep = src.node
                if sep.bl_idname not in SEPARATE_IDS:
                    add(f"{label} is not fed by a Separate Color node (ORM)")
                    continue
                if src.as_pointer() != sep.outputs[idx].as_pointer():
                    add(f"{label} is on the wrong channel, should be {CHAN[idx]}")
                if sep.bl_idname == 'ShaderNodeSeparateColor' and sep.mode != 'RGB':
                    add(f"Separate Color mode is {sep.mode}, should be RGB")
                tex = upstream(sep.inputs[0])
                if tex is None or tex.node.bl_idname != 'ShaderNodeTexImage':
                    add("Separate Color input is not an image texture")
                elif tex.node.image and tex.node.image.colorspace_settings.name != 'Non-Color':
                    add(f"ORM image '{tex.node.image.name}' should be Non-Color")
        for node in nodes:
            if is_orm_node(node):
                if not downstream_separate_nodes(node.outputs[0]):
                    add(f"ORM image '{node.label or node.name}' is not connected to a Separate Color node")
                if node.image and node.image.colorspace_settings.name != 'Non-Color':
                    add(f"ORM image '{node.image.name}' should be Non-Color")
        issues.extend(found)
    return issues


def check_slots(context, s):
    issues = []
    for obj in scope_objects(context, s):
        if obj.type != 'MESH' or not obj.material_slots:
            continue
        if obj.mode == 'EDIT':
            obj.update_from_editmode()
        me = obj.data
        used = {p.material_index for p in me.polygons}
        empty, unused = [], []
        for i, slot in enumerate(obj.material_slots):
            if slot.material is None:
                empty.append(str(i + 1))
            elif me.polygons and i not in used:
                unused.append(f"{i + 1} ({slot.material.name})")
        if empty:
            issues.append(f"{obj.name}: empty slot(s) {', '.join(empty)}")
        if unused:
            issues.append(f"{obj.name}: unused slot(s), no faces assigned - {short_list(unused)}")
    return issues


def check_uvs(context, s):
    issues = []
    for obj, me in unique_meshes(context, s):
        names = [uv.name for uv in me.uv_layers]
        if not names:
            issues.append(f"{obj.name}: no UV map (expected 1 named 'UVMap')")
        elif len(names) > 1:
            issues.append(f"{obj.name}: {len(names)} UV maps ({short_list(names)}), expected 1")
        elif names[0] != "UVMap":
            issues.append(f"{obj.name}: UV map is named '{names[0]}', expected 'UVMap'")
    return issues


def check_colattr(context, s):
    issues = []
    for obj, me in unique_meshes(context, s):
        attrs = me.color_attributes if hasattr(me, "color_attributes") else me.vertex_colors
        names = [a.name for a in attrs]
        if names:
            issues.append(f"{obj.name}: {len(names)} color attribute(s) - {short_list(names)}")
    return issues


def check_matnames(context, s):
    return [f"{m.name}   (expected m_<name>_01)"
            for m in get_materials(context, s, need_nodes=False)
            if not MAT_NAME_RE.match(m.name)]


def check_texnames(context, s):
    def ok(name):
        return name.startswith("t_") and name.lower().endswith(TEX_EXTS)

    images = {}
    for mat in get_materials(context, s):
        for n in mat.node_tree.nodes:
            if n.bl_idname == 'ShaderNodeTexImage' and n.image:
                images[n.image.name] = n.image
    issues = []
    for name, img in sorted(images.items()):
        bad = []
        if not ok(img.name):
            bad.append(f"name '{img.name}'")
        if img.source == 'FILE' and img.filepath:
            fn = bpy.path.basename(img.filepath)
            if not ok(fn):
                bad.append(f"file '{fn}'")
        if bad:
            issues.append("Image " + ", ".join(bad) + "   (expected t_<name>.png/.tga/.jpg/.jpeg)")
    return issues


def check_lowercase(context, s):
    """Material, image, mesh object and geo data names must be all lowercase."""
    issues = []

    def bad(kind, name):
        if name != name.lower():
            issues.append(f"{kind}: {name}")

    for mat in get_materials(context, s, need_nodes=False):
        bad("Material", mat.name)
    images = {}
    for mat in get_materials(context, s):
        for n in mat.node_tree.nodes:
            if n.bl_idname == 'ShaderNodeTexImage' and n.image:
                images[n.image.name] = n.image
    for name, img in sorted(images.items()):
        bad("Image", img.name)
        if img.source == 'FILE' and img.filepath:
            bad("Image file", bpy.path.basename(img.filepath))
    seen = set()
    for obj in scope_objects(context, s):
        if obj.type != 'MESH' or obj.data is None:
            continue
        bad("Mesh object", obj.name)
        if obj.data.name_full not in seen:
            seen.add(obj.data.name_full)
            bad("Geo data", obj.data.name)
    return issues


def check_meshnames(context, s):
    """Mesh object name must equal its geo (mesh data) name."""
    return [f"{obj.name}: geo data is named '{obj.data.name}'"
            for obj in scope_objects(context, s)
            if obj.type == 'MESH' and obj.data is not None and obj.name != obj.data.name]


# key, label, function
CHECKS = [
    ("dupes",     "Duplicate Materials",    check_dupes),
    ("matnames",  "Material Names",         check_matnames),
    ("texnames",  "Texture Names",          check_texnames),
    ("lower",     "Lowercase Names",        check_lowercase),
    ("meshnames", "Mesh = Geo Name",        check_meshnames),
    ("ngons",     "Ngons",                  check_ngons),
    ("loose",     "Loose Verts / Edges",    check_loose),
    ("orient",    "Face Orientation",       check_orient),
    ("uvs",       "UV Maps",                check_uvs),
    ("colattr",   "Color Attributes",       check_colattr),
    ("slots",     "Empty / Unused Slots",   check_slots),
    ("modifiers", "Leftover Modifiers",     check_modifiers),
    ("orphans",   "Extra Data (Purge)",     check_orphans),
    ("world",     "World Shader Nodes",     check_world),
    ("nodes",     "Material Node Setup",    check_nodes),
    ("orm",       "ORM Channel Setup",      check_orm),
]


# ----------------------------------------------------------------------------
# Properties
# ----------------------------------------------------------------------------

class QC_Detail(bpy.types.PropertyGroup):
    text: StringProperty()


class QC_Result(bpy.types.PropertyGroup):
    key: StringProperty()
    status: StringProperty(default="NOT_RUN")  # NOT_RUN / PASS / FAIL
    details: CollectionProperty(type=QC_Detail)
    total: bpy.props.IntProperty()


class QC_Settings(bpy.types.PropertyGroup):
    scope: EnumProperty(
        name="Scope",
        items=[('SCENE', "Scene", "All objects in the current scene"),
               ('SELECTED', "Selected", "Selected objects only"),
               ('ALL', "Whole File", "Every object in the .blend file")],
        default='SCENE')
    chk_dupes: BoolProperty(name="Duplicate Materials", default=True)
    chk_matnames: BoolProperty(name="Material Names", default=True)
    chk_texnames: BoolProperty(name="Texture Names", default=True)
    chk_lower: BoolProperty(name="Lowercase Names", default=True)
    chk_meshnames: BoolProperty(name="Mesh = Geo Name", default=True)
    chk_ngons: BoolProperty(name="Ngons", default=True)
    chk_loose: BoolProperty(name="Loose Verts / Edges", default=True)
    chk_orient: BoolProperty(name="Face Orientation", default=True)
    chk_uvs: BoolProperty(name="UV Maps", default=True)
    chk_colattr: BoolProperty(name="Color Attributes", default=True)
    chk_slots: BoolProperty(name="Empty / Unused Slots", default=True)
    chk_modifiers: BoolProperty(name="Leftover Modifiers", default=True)
    chk_orphans: BoolProperty(name="Extra Data (Purge)", default=True)
    chk_world: BoolProperty(name="World Shader Nodes", default=True)
    chk_nodes: BoolProperty(name="Material Node Setup", default=True)
    chk_orm: BoolProperty(name="ORM Channel Setup", default=True)
    orm_require: BoolProperty(
        name="Flag materials without ORM",
        description="Report Principled materials that have no ORM texture at all",
        default=False)
    rename_original: BoolProperty(
        name="Rename original to clean name",
        description="After merging, rename the surviving material to the name without a number suffix "
                    "(cement_01.003 becomes cement_01)",
        default=True)


def store_result(wm, key, issues):
    res = next((r for r in wm.qc_results if r.key == key), None)
    if res is None:
        res = wm.qc_results.add()
        res.key = key
    res.details.clear()
    res.status = "FAIL" if issues else "PASS"
    res.total = len(issues)
    for line in issues[:MAX_STORED]:
        res.details.add().text = line


def find_result(wm, key):
    return next((r for r in wm.qc_results if r.key == key), None)


# ----------------------------------------------------------------------------
# Operators
# ----------------------------------------------------------------------------

class QC_OT_run_checks(bpy.types.Operator):
    bl_idname = "qc.run_checks"
    bl_label = "Run QC Checks"
    bl_description = "Run the ticked checks"

    only: StringProperty(default="", options={'SKIP_SAVE'})

    def execute(self, context):
        s = context.scene.qc_settings
        wm = context.window_manager
        ran = failed = 0
        for key, label, fn in CHECKS:
            if self.only:
                if key != self.only:
                    continue
            elif not getattr(s, "chk_" + key):
                continue
            try:
                issues = fn(context, s)
            except Exception as exc:
                traceback.print_exc()
                issues = [f"Check crashed: {exc}"]
            store_result(wm, key, issues)
            ran += 1
            failed += bool(issues)
        if not ran:
            self.report({'WARNING'}, "No checks selected")
        else:
            self.report({'WARNING' if failed else 'INFO'},
                        f"QC: {ran} check(s) run, {failed} with issues")
        return {'FINISHED'}


class QC_OT_clear_results(bpy.types.Operator):
    bl_idname = "qc.clear_results"
    bl_label = "Clear Results"
    bl_description = "Clear the reported results"

    only: StringProperty(default="", options={'SKIP_SAVE'})

    def execute(self, context):
        results = context.window_manager.qc_results
        if self.only:
            for i, r in enumerate(results):
                if r.key == self.only:
                    results.remove(i)
                    break
        else:
            results.clear()
        return {'FINISHED'}


class QC_OT_toggle_all(bpy.types.Operator):
    bl_idname = "qc.toggle_all"
    bl_label = "Toggle All"
    state: BoolProperty(default=True)

    def execute(self, context):
        s = context.scene.qc_settings
        for key, _, _ in CHECKS:
            setattr(s, "chk_" + key, self.state)
        return {'FINISHED'}


class QC_OT_fix_dupes(bpy.types.Operator):
    bl_idname = "qc.fix_duplicate_materials"
    bl_label = "Merge Duplicate Materials"
    bl_description = "Reassign everything using a duplicate material to the original, then delete the duplicates"
    bl_options = {'REGISTER', 'UNDO'}

    def invoke(self, context, event):
        if not find_duplicate_groups():
            self.report({'INFO'}, "No duplicate materials found")
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self, width=380)

    def draw(self, context):
        groups = find_duplicate_groups()
        col = self.layout.column()
        col.label(text=f"{len(groups)} group(s) will be merged:")
        for _, orig, dups in groups[:10]:
            col.label(text=f"{orig.name}  <-  {len(dups)} duplicate(s)")
        if len(groups) > 10:
            col.label(text=f"...and {len(groups) - 10} more")
        col.separator()
        col.label(text="Materials that only share a name prefix are merged too.", icon='ERROR')
        col.prop(context.scene.qc_settings, "rename_original")

    def execute(self, context):
        s = context.scene.qc_settings
        merged = 0
        for base, original, dups in find_duplicate_groups():
            for dup in dups:
                dup.user_remap(original)
                bpy.data.materials.remove(dup)
                merged += 1
            if s.rename_original and original.name != base and base not in bpy.data.materials:
                original.name = base
        store_result(context.window_manager, "dupes", check_dupes(context, s))
        self.report({'INFO'}, f"Merged {merged} duplicate material(s)")
        return {'FINISHED'}


class QC_OT_copy_report(bpy.types.Operator):
    bl_idname = "qc.copy_report"
    bl_label = "Copy Report"
    bl_description = "Copy all QC results to the clipboard"

    def execute(self, context):
        wm = context.window_manager
        lines = [f"QC REPORT - {bpy.data.filepath or 'unsaved file'}", ""]
        for key, label, _ in CHECKS:
            res = find_result(wm, key)
            if res is None:
                continue
            lines.append(f"[{res.status}] {label}" + (f" ({res.total})" if res.total else ""))
            lines.extend(f"    {d.text}" for d in res.details)
        wm.clipboard = "\n".join(lines)
        self.report({'INFO'}, "QC report copied to clipboard")
        return {'FINISHED'}


# ----------------------------------------------------------------------------
# UI
# ----------------------------------------------------------------------------

class QC_PT_panel(bpy.types.Panel):
    bl_label = "QC Checker"
    bl_idname = "QC_PT_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "QC"

    def draw(self, context):
        layout = self.layout
        s = context.scene.qc_settings
        wm = context.window_manager

        layout.prop(s, "scope")
        row = layout.row(align=True)
        row.operator("qc.toggle_all", text="All").state = True
        row.operator("qc.toggle_all", text="None").state = False
        row = layout.row(align=True)
        row.operator("qc.run_checks", text="Run Checked", icon='PLAY')
        row.operator("qc.clear_results", text="Clear", icon='X')

        icons = {"PASS": 'CHECKMARK', "FAIL": 'ERROR', "NOT_RUN": 'DOT'}
        for key, label, _ in CHECKS:
            res = find_result(wm, key)
            status = res.status if res else "NOT_RUN"
            box = layout.box()
            row = box.row(align=True)
            row.prop(s, "chk_" + key, text=label)
            if status == "FAIL":
                row.label(text=str(res.total), icon=icons[status])
            else:
                row.label(text="", icon=icons[status])
            row.operator("qc.run_checks", text="", icon='PLAY').only = key
            if res is not None:
                row.operator("qc.clear_results", text="", icon='X').only = key

            if status == "PASS":
                box.label(text="No issues found", icon='CHECKMARK')
            elif status == "FAIL":
                col = box.column(align=True)
                col.scale_y = 0.85
                for d in list(res.details)[:MAX_SHOWN]:
                    col.label(text=d.text)
                if res.total > MAX_SHOWN:
                    col.label(text=f"...and {res.total - MAX_SHOWN} more (use Copy Report)")
            if key == "dupes":
                box.operator("qc.fix_duplicate_materials", icon='AUTOMERGE_ON')
            if key == "orm":
                box.prop(s, "orm_require")

        layout.separator()
        layout.operator("qc.copy_report", icon='COPYDOWN')


# ----------------------------------------------------------------------------
# Registration
# ----------------------------------------------------------------------------

classes = (
    QC_Detail, QC_Result, QC_Settings,
    QC_OT_run_checks, QC_OT_clear_results, QC_OT_toggle_all, QC_OT_fix_dupes, QC_OT_copy_report,
    QC_PT_panel,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.qc_settings = PointerProperty(type=QC_Settings)
    bpy.types.WindowManager.qc_results = CollectionProperty(type=QC_Result)


def unregister():
    del bpy.types.WindowManager.qc_results
    del bpy.types.Scene.qc_settings
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
