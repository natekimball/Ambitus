import bpy
def objs(t=None): return [o for o in bpy.data.objects if t is None or o.type == t]
def _cubes(): return [o for o in objs("MESH") if len(o.data.vertices) == 8 and len(o.data.polygons) == 6]
def image_size(ctx): return ctx["image"]["size"] == (640, 480), str(ctx["image"]["size"])
def cube_exists(ctx): return bool(_cubes()), f"cubes={[c.name for c in _cubes()]}"
def _base(m):
    if m.use_nodes:
        for n in m.node_tree.nodes:
            if n.type == "BSDF_PRINCIPLED" and not n.inputs["Base Color"].is_linked: return tuple(n.inputs["Base Color"].default_value[:3])
    return tuple(m.diffuse_color[:3])
def red_material(ctx):
    for c in _cubes():
        for s in c.material_slots:
            if s.material:
                r, g, b = _base(s.material)
                if r > 0.7 and g < 0.3 and b < 0.3: return True, f"{s.material.name} {(round(r,2),round(g,2),round(b,2))}"
    return False, "no red material on a cube"
def camera_and_light(ctx): return bool(objs("CAMERA")) and bool(objs("LIGHT"))
