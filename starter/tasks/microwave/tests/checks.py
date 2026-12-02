import bpy

def objs(t=None): return [o for o in bpy.data.objects if t is None or o.type == t]
def scene(): return bpy.context.scene
def res(): s=scene(); return (s.render.resolution_x*s.render.resolution_percentage//100, s.render.resolution_y*s.render.resolution_percentage//100)
def render_settings(ctx):
    ok = scene().render.engine == "CYCLES" and res() == (1920, 1080) and ctx["image"]["size"] == (1920, 1080)
    return ok, f"engine={scene().render.engine} res={res()} png={ctx['image']['size']}"
def text_labels(ctx):
    n = len(objs("FONT")); return n >= 6, f"text objects={n}"
def materials_variety(ctx):
    used = {s.material for o in objs() for s in o.material_slots if s.material}
    def transmissive(m):
        return m.use_nodes and any(n.type in ("BSDF_GLASS", "BSDF_TRANSPARENT", "BSDF_REFRACTION") or (n.type == "BSDF_PRINCIPLED" and n.inputs["Transmission Weight"].default_value > 0.5) for n in m.node_tree.nodes)
    return len(used) >= 4 and any(transmissive(m) for m in used), f"{len(used)} materials, glass={any(transmissive(m) for m in used)}"
def lighting(ctx):
    w = scene().world
    return bool(w and w.use_nodes and len(w.node_tree.nodes) > 1) and len(objs("LIGHT")) >= 2, f"lights={len(objs('LIGHT'))}"
def enough_parts(ctx):
    return len(objs("MESH")) >= 8 and len(objs("CAMERA")) >= 1, f"meshes={len(objs('MESH'))}"
