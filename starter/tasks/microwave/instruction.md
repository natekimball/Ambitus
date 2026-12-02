# Model and render a textured microwave

You are working in a headless Linux container with **Blender 4.5.7** installed (`blender` on PATH). There is no GUI: do your work by writing Python scripts that use `bpy` and running them with `blender -b --python your_script.py`. Input files referenced below are in `/app/starting_assets/`. Save all deliverables directly into `/app` (the working directory) using exactly the file names requested.

## Task

Model a microwave in the center of the scene. The microwave should be composed of clearly distinguishable parts: the main body, the door, the control panel, the power dial, a black door-release button, and four supporting legs. The overall shape should maintain accurate rectangular proportions typical of a standard microwave.

You are provided with the following texture maps in /app/starting_assets/:
- /app/starting_assets/metal009_4k-jpg/Metal009_4K-JPG_Color.jpg (and associated maps)
- /app/starting_assets/clock.png
- /app/starting_assets/numbers.png
- /app/starting_assets/cyclorama_hard_light_2k.hdr

Apply Metal009_4K-JPG_Color.jpg to the entire exterior body of the microwave with no noticeable stretching, tiling seams, or misalignment. Apply clock.png to the rectangular display in the upper right corner of the control panel. Apply numbers.png to the square section below the action buttons. Both must be properly aligned and scaled so their content is readable without distortion.

The control panel should contain two rows of 3 buttons each with a separator between them. Each button should have a visible text label indicating the following functions in order: Popcorn, Keep Warm, Auto Defrost, Quick 30s, Less, More.

The power dial should be cylindrical with a noticeable bevel on top. Include text labels next to the dial: "Time" on the left and "Start" on the right. Below the dial, place the door-release button using a black material with enough roughness to avoid excessive shininess.

The microwave door should use two materials: Metal009_4K-JPG_Color.jpg on the perimeter frame, and a matte black material in the center area. The door should have a rectangular viewing window with rounded corners that reveals the interior. Below the window, place a rectangular tag with the text "San-Sumg" in italics. The interior should be white with a rotating plate and two smooth orange lights on each side simulating the microwave being on.

The model should stand on four cylindrical rubber legs with beveled edges and a black material.

Light the scene using the provided cyclorama_hard_light_2k.hdr HDRI, along with an additional support light to emphasize the edges and silhouette. The background should be black, and the model should appear suspended without resting on any visible surface. Position the camera directly in front of and centered on the microwave. Render the image using Cycles at 1920x1080 resolution. Save the rendered image as output.png. Save your Blender project as microwave.blend.

