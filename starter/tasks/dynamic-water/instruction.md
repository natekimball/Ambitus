# Animated water surface with ripples, rendered to video

You are working in a headless Linux container with **Blender 4.5.7** installed (`blender` on PATH). There is no GUI: do your work by writing Python scripts that use `bpy` and running them with `blender -b --python your_script.py`. Input files referenced below are in `/app/starting_assets/`. Save all deliverables directly into `/app` (the working directory) using exactly the file names requested.

## Task

Create an interactive, 10x10m water body that ripples and makes waves in contact with a 1m sphere moving along the water. Create a rain particle system that also ripples in the water, with 3D raindrops. The original raindrops model should be hidden and only be visible in the particle system. The resolution of the water body should be adjustable through an unapplied subdivision modifier. Every element must be named according to its function, and they should all be stored in a Collection called “Dynamic_Water”. The raindrops and water body must have a water material applied to them. The water material must be translucent with an IOR of 1.333, Transmission of 1, and Render Method set to Blended. Export a video render as mp4 that is 250 frames long at 24 frames per second called “output.mp4”. In the video, the camera should be angled at a three-quarter angle slightly above the water, looking down so the water body is fully visible, lit from a diffuse light coming from the top and slightly to the left of the water body. Once the task is completed, save the Blender project as “dynamic_water_body.blend”.

