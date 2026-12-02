"""Programmatic grading, run inside Blender: blender -b --python grade.py -- rubric.json out.json

rubric.json: {"deliverables": {"blend": "x.blend", "image": "output.png"|null, "video": "output.mp4"|null},
              "criteria": [{"id", "weight", "text", "kind": "programmatic"|"visual"}]}
Programmatic criteria are evaluated by a same-named function in /tests/checks.py
(`def <id>(ctx) -> bool | (bool, str)`). Any exception counts as FAIL.
"""
import json, os, struct, subprocess, sys, traceback
sys.path.insert(0, '/tests')
import bpy  # noqa

rubric_path, out_path = sys.argv[sys.argv.index('--') + 1:][:2]
rubric = json.load(open(rubric_path))
d = rubric['deliverables']
results, missing = [], []

def png_size(p):
    with open(p, 'rb') as f:
        h = f.read(24)
    if h[:8] != b'\x89PNG\r\n\x1a\n':
        return None
    return struct.unpack('>II', h[16:24])

def video_info(p):
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_frames',
                          '-show_entries', 'stream=nb_read_frames,r_frame_rate,width,height',
                          '-of', 'json', p], capture_output=True, text=True).stdout
    s = json.loads(out)['streams'][0]
    num, den = s['r_frame_rate'].split('/')
    return {'frames': int(s['nb_read_frames']), 'fps': int(num) / int(den),
            'width': s['width'], 'height': s['height']}

ctx = {'cwd': '/app', 'image': None, 'video': None, 'bpy': bpy}
for key in ('blend', 'image', 'video'):
    name = d.get(key)
    if name and not os.path.exists(os.path.join('/app', name)):
        missing.append(name)
if not missing:
    bpy.ops.wm.open_mainfile(filepath=os.path.join('/app', d['blend']))
    if d.get('image'):
        ctx['image'] = {'path': os.path.join('/app', d['image']), 'size': png_size(os.path.join('/app', d['image']))}
    if d.get('video'):
        try:
            ctx['video'] = video_info(os.path.join('/app', d['video']))
        except Exception as e:  # noqa
            ctx['video'] = {'error': str(e)}
    import checks  # /tests/checks.py
    for c in rubric['criteria']:
        if c['kind'] != 'programmatic':
            continue
        try:
            r = getattr(checks, c['id'])(ctx)
            ok, note = (r if isinstance(r, tuple) else (bool(r), ''))
        except Exception:
            ok, note = False, traceback.format_exc().strip().splitlines()[-1]
        results.append({'id': c['id'], 'weight': c['weight'], 'kind': 'programmatic', 'passed': bool(ok), 'note': note})
        print(f"[{'PASS' if ok else 'FAIL'}] {c['id']} {note}")

json.dump({'missing_deliverables': missing, 'results': results}, open(out_path, 'w'), indent=2)
