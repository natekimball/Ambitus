# Product shot of a porcelain mug with a logo

You are working in a headless Linux container with **Blender 4.5.7** installed (`blender` on PATH). There is no GUI: do your work by writing Python scripts that use `bpy` and running them with `blender -b --python your_script.py`. Input files referenced below are in `/app/starting_assets/`. Save all deliverables directly into `/app` (the working directory) using exactly the file names requested.

## Task

You are provided with one image texture: coffee_roast_logo.png.

Model a white glossy porcelain coffee mug and create a product shot of it with the coffee_roast_logo.png texture applied to the front face of the mug.

Mug material and label:
- Give the mug a white glossy ceramic/porcelain material with clearly visible specular highlights.
- Apply coffee_roast_logo.png to the front face of the mug as the label. The entire logo must be clearly visible — it must not be cut off, wrapped around the sides, stretched, or distorted.
- The logo's original brown colors must be preserved (not inverted, desaturated, recolored, or tinted by the material setup).
- Position the logo horizontally centered on the front face, and vertically in the upper half of the mug's front face (not at the vertical midpoint).

Scene:
- Place the mug on a polished marble countertop surface so that it sits naturally without floating or intersecting the surface. A soft contact shadow must be visible beneath the mug's foot where it meets the surface.
- Add a textured stone or marble slab wall as the backdrop behind the mug.

Lighting:
- Set up a three-point lighting arrangement consisting of a key light, fill light, and rim light.
- The key light should come from the upper-left at roughly 45 degrees.
- The fill light should be softer and positioned opposite the key to gently lift the shadow side.
- The rim light should produce a subtle highlight along the right edge of the mug to separate it from the background.

Camera:
- Position the camera at a three-quarter front angle, roughly level with the mug's rim and angled approximately 15 degrees downward, so the label is clearly visible and the mug fills most of the frame.
- Use a shallow depth of field (approximately f/2.8) so that the mug stays sharp while the background wall is visibly blurred.

Render settings:
- Render with Cycles using at least 128 samples.
- Resolution: 1080x1080 (1:1 square aspect ratio).
- Save the final render as output.png.

Once completed, save the Blender project file as coffee_mug_scene.blend.

