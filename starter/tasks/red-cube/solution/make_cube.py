import bpy, math
bpy.ops.wm.read_factory_settings(use_empty=True)
sc = bpy.context.scene
bpy.ops.mesh.primitive_cube_add(size=2, location=(0, 0, 0))
cube = bpy.context.object; cube.name = "RedCube"
mat = bpy.data.materials.new("Red"); mat.use_nodes = True
mat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (1, 0, 0, 1)
mat.diffuse_color = (1, 0, 0, 1)  # Workbench uses the viewport colour
cube.data.materials.append(mat)
bpy.ops.object.light_add(type="SUN", location=(4, -4, 8)); bpy.context.object.data.energy = 3
bpy.ops.object.camera_add(location=(6, -6, 4.5), rotation=(math.radians(60), 0, math.radians(45)))
sc.camera = bpy.context.object
sc.render.engine = "BLENDER_WORKBENCH"; sc.display.shading.light = "STUDIO"; sc.display.shading.color_type = "MATERIAL"
sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 640, 480, 100
bpy.ops.wm.save_as_mainfile(filepath="/app/red_cube.blend")
sc.render.image_settings.file_format = "PNG"; sc.render.filepath = "/app/output.png"
bpy.ops.render.render(write_still=True)
