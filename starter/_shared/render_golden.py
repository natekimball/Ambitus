"""Oracle: install golden.blend under the required name and render it.
solve.json: blend, image|null, video|null, samples, scale, time_limit_sec, resolution, fstop, relink."""
import json, os, shutil, sys
import bpy

cfg = json.load(open(sys.argv[sys.argv.index('--') + 1]))
target = os.path.join('/app', cfg['blend'])
shutil.copy('/solution/golden.blend', target)
bpy.ops.wm.open_mainfile(filepath=target)
bpy.ops.file.find_missing_files(directory='/app/starting_assets')
# relink: {image name: asset path} for images the artist referenced from their own disk.
for img_name, asset in cfg.get('relink', {}).items():
    img = bpy.data.images.get(img_name)
    if img:
        img.filepath = os.path.join('/app/starting_assets', asset)
        img.reload()
bpy.ops.file.make_paths_absolute()
sc = bpy.context.scene
# Saved overrides: bring the file in line with the prompt's output spec.
if cfg.get('resolution'):
    sc.render.resolution_x, sc.render.resolution_y = cfg['resolution']
    sc.render.resolution_percentage = 100
if cfg.get('fstop') and sc.camera:
    sc.camera.data.dof.use_dof = True
    sc.camera.data.dof.aperture_fstop = cfg['fstop']
bpy.ops.wm.save_mainfile(filepath=target)
# Render-time only: keep the oracle cheap.
if sc.render.engine == 'CYCLES':
    sc.cycles.samples = cfg.get('samples', 16)
    sc.cycles.time_limit = cfg.get('time_limit_sec', 600)
    sc.cycles.device = 'CPU'
    sc.cycles.use_denoising = False
elif 'EEVEE' in sc.render.engine:
    sc.eevee.taa_render_samples = cfg.get('samples', 16)
sc.render.resolution_percentage = cfg.get('scale', 100)
if cfg.get('image'):
    sc.render.image_settings.file_format = 'PNG'
    sc.render.filepath = os.path.join('/app', cfg['image'])
    bpy.ops.render.render(write_still=True)
if cfg.get('video'):
    sc.render.image_settings.file_format = 'FFMPEG'
    sc.render.ffmpeg.format = 'MPEG4'
    sc.render.ffmpeg.codec = 'H264'
    sc.render.filepath = os.path.join('/app', cfg['video'])
    bpy.ops.render.render(animation=True)
    # Blender appends the frame range to the filename.
    for f in os.listdir('/app'):
        if f.startswith(cfg['video'].rsplit('.', 1)[0]) and f.endswith('.mp4') and f != cfg['video']:
            os.replace(os.path.join('/app', f), os.path.join('/app', cfg['video']))
