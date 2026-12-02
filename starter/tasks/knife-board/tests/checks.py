import bpy, math

def objs(t=None): return [o for o in bpy.data.objects if t is None or o.type == t]
def mats_using_image(name_sub):
    out = []
    for m in bpy.data.materials:
        if m.use_nodes and any(n.type == "TEX_IMAGE" and n.image and name_sub.lower() in n.image.name.lower() for n in m.node_tree.nodes):
            out.append(m)
    return out
def mat_base_color(m):
    if not m.use_nodes: return tuple(m.diffuse_color[:3])
    for n in m.node_tree.nodes:
        if n.type == "BSDF_PRINCIPLED":
            bc = n.inputs["Base Color"]
            if bc.is_linked: return None
            return tuple(bc.default_value[:3])
    return tuple(m.diffuse_color[:3])
def near(c, target, tol=0.25):
    return c is not None and all(abs(a-b) <= tol for a, b in zip(c, target))
def scene(): return bpy.context.scene
def res(): s=scene(); return (s.render.resolution_x*s.render.resolution_percentage//100, s.render.resolution_y*s.render.resolution_percentage//100)

NAMES = ["magnetic_board", "carving_knife", "bread_knife", "chef_knife", "paring_knife", "honing_steel"]
def _get(): return [bpy.data.objects.get(n) for n in NAMES]
def named_objects(ctx):
    missing = [n for n, o in zip(NAMES, _get()) if o is None or o.type != "MESH"]; return not missing, f"missing={missing}"
def uv_unwrapped(ctx):
    for o in _get():
        if o is None or not o.data.uv_layers: return False, f"{o and o.name} has no UVs"
        uv = o.data.uv_layers.active.data
        if any(not (-0.01 <= l.uv.x <= 1.01 and -0.01 <= l.uv.y <= 1.01) for l in uv): return False, f"{o.name} UVs outside 0-1"
    return True
def wood_textures(ctx):
    wood = set(mats_using_image("Wood"))
    on = [o.name for o in _get() if o and any(s.material in wood for s in o.material_slots)]
    return "magnetic_board" in on and len(on) >= 5, f"wood on {on}"
def aluminum_material(ctx):
    metals = [m for m in bpy.data.materials if m.use_nodes and any(n.type == "BSDF_PRINCIPLED" and (n.inputs["Metallic"].default_value >= 0.8 or n.inputs["Metallic"].is_linked) for n in m.node_tree.nodes)]
    for m in metals:
        users = [o.name for o in _get() if o and any(s.material == m for s in o.material_slots)]
        if len(users) >= 4: return True, f"{m.name} on {users}"
    return False, f"{len(metals)} metallic materials, none shared by 4+ objects"
def sun_and_camera(ctx):
    return any(o.data.type == "SUN" for o in objs("LIGHT")) and len(objs("CAMERA")) >= 1
