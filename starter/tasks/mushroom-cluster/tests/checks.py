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

def eevee_render(ctx):
    return "EEVEE" in scene().render.engine and ctx["image"]["size"] == (1920, 1080), f"{scene().render.engine} {ctx['image']['size']}"
def _assigned(m): return any(s.material == m for o in objs("MESH") for s in o.material_slots)
def materials(ctx):
    targets = {"white": (1, 1, 1), "red": (0.8, 0.05, 0.05), "beige": (0.85, 0.75, 0.55), "brown": (0.35, 0.2, 0.08)}
    found = {k: any(near(mat_base_color(m), t, 0.3) and _assigned(m) for m in bpy.data.materials) for k, t in targets.items()}
    return all(found.values()), str(found)
def spot_lighting(ctx):
    n = len([o for o in objs("LIGHT") if o.data.type == "SPOT"]); return n >= 3, f"spots={n}"
def camera_and_meshes(ctx):
    return len(objs("CAMERA")) >= 1 and len(objs("MESH")) >= 5, f"meshes={len(objs('MESH'))}"
