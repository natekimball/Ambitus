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

def square_render(ctx): return ctx["image"]["size"] == (1080, 1080), str(ctx["image"]["size"])
def cycles_samples(ctx):
    s = scene(); return s.render.engine == "CYCLES" and s.cycles.samples >= 128, f"{s.render.engine} samples={getattr(s.cycles,'samples',None)}"
def logo_texture_used(ctx): return bool(mats_using_image("coffee_roast_logo"))
def three_lights(ctx): return len(objs("LIGHT")) >= 3, f"lights={len(objs('LIGHT'))}"
def camera_dof(ctx):
    c = scene().camera
    return bool(c and c.data.dof.use_dof and c.data.dof.aperture_fstop <= 4), f"fstop={c.data.dof.aperture_fstop if c else None}"
