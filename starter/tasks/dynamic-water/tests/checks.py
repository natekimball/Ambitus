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

def video_length(ctx):
    v = ctx["video"]; return v and v.get("frames") == 250 and abs(v.get("fps", 0) - 24) < 0.01, str(v)
def _plane():
    return [o for o in objs("MESH") if 9 <= o.dimensions.x <= 11 and 9 <= o.dimensions.y <= 11 and o.dimensions.z < 2]
def _sphere():
    return [o for o in objs("MESH") if all(0.8 <= d <= 1.2 for d in o.dimensions) and len(o.data.vertices) > 50]
def _emitters(): return [o for o in bpy.data.objects if o.particle_systems]
def core_objects(ctx):
    return bool(_plane()) and bool(_sphere()) and bool(_emitters()), f"planes={len(_plane())} spheres={len(_sphere())} emitters={len(_emitters())}"
def collection(ctx):
    c = bpy.data.collections.get("Dynamic_Water")
    if not c: return False, "no Dynamic_Water collection"
    names = {o.name for o in c.all_objects}
    need = [_plane(), _sphere(), _emitters()]
    return all(any(o.name in names for o in group) for group in need), f"{len(names)} objects in collection"
def subsurf_unapplied(ctx):
    return any(m.type == "SUBSURF" for p in _plane() for m in p.modifiers)
def _drops():
    out = []
    for e in _emitters():
        for ps in e.particle_systems:
            st = ps.settings
            if st.render_type == "OBJECT" and st.instance_object: out.append(st.instance_object)
            if st.render_type == "COLLECTION" and st.instance_collection: out += [o for o in st.instance_collection.all_objects if o.type == "MESH"]
    return out
def _hidden(o):
    if o.hide_render or o.hide_viewport: return True
    if o.name not in bpy.context.view_layer.objects: return True  # in an excluded collection
    return o.hide_get()
def _is_water(m):
    if not (m and m.use_nodes): return False
    for n in m.node_tree.nodes:
        if n.type == "BSDF_PRINCIPLED":
            ior = n.inputs["IOR"].default_value; tr = n.inputs["Transmission Weight"].default_value
            return abs(ior - 1.333) < 0.01 and tr >= 0.99 and m.surface_render_method == "BLENDED"
    return False
def water_material(ctx):
    plane_ok = any(_is_water(s.material) for p in _plane() for s in p.material_slots)
    drop_ok = any(_is_water(s.material) for d in _drops() for s in d.material_slots)
    return plane_ok and drop_ok, f"plane={plane_ok} drop={drop_ok}"
def raindrop_hidden(ctx):
    drops = _drops()
    if drops and all(_hidden(d) for d in drops): return True, [d.name for d in drops]
    return False, f"visible drops: {[d.name for d in drops if not _hidden(d)]}"
