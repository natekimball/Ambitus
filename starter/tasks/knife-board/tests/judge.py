"""Visual grading with an LLM judge, then final reward.
usage: judge.py rubric.json programmatic.json report.json
Skips visual criteria (reported as skipped) when ANTHROPIC_API_KEY is unset.
"""
import base64, json, os, subprocess, sys, urllib.request

rubric = json.load(open(sys.argv[1]))
try:
    prog = json.load(open(sys.argv[2]))
except FileNotFoundError:
    prog = {'missing_deliverables': [], 'results': [], 'error': 'grade.py produced no output (Blender crashed?) - see grade.log'}
out = sys.argv[3]
d = rubric['deliverables']
visual = [c for c in rubric['criteria'] if c['kind'] == 'visual']
results = list(prog['results'])
api_key = os.environ.get('ANTHROPIC_API_KEY', '')
model = os.environ.get('JUDGE_MODEL', 'claude-sonnet-5')

def frames():
    """Return list of (media_type, b64) images to show the judge."""
    imgs = []
    if d.get('image') and os.path.exists('/app/' + d['image']):
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', '/app/' + d['image'],
                        '-vf', 'scale=1280:-2', '/tmp/judge_0.jpg'], check=True)
        imgs.append('/tmp/judge_0.jpg')
    if d.get('video') and os.path.exists('/app/' + d['video']):
        for i, t in enumerate(('0.5', '4', '8')):
            p = f'/tmp/judge_v{i}.jpg'
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-ss', t, '-i', '/app/' + d['video'],
                            '-frames:v', '1', '-vf', 'scale=1280:-2', p], check=True)
            if os.path.exists(p):
                imgs.append(p)
    return [('image/jpeg', base64.b64encode(open(p, 'rb').read()).decode()) for p in imgs]

if visual and not prog['missing_deliverables'] and not prog.get('error'):
    if not api_key:
        for c in visual:
            results.append({**c, 'passed': None, 'note': 'skipped: ANTHROPIC_API_KEY not set'})
    else:
        content = [{'type': 'image', 'source': {'type': 'base64', 'media_type': m, 'data': b}} for m, b in frames()]
        crit = '\n'.join(f"{c['id']}: {c['text']}" for c in visual)
        content.append({'type': 'text', 'text':
            "You are grading a 3D render produced by an agent in Blender against a rubric. "
            "The images above are the agent's output (for a video, three sampled frames). "
            "Be strict: a criterion passes only if it is clearly satisfied in the image(s).\n\n"
            f"Criteria:\n{crit}\n\n"
            'Respond with only JSON: {"<id>": {"passed": true|false, "note": "<one sentence>"}, ...} '
            'with one entry per criterion id.'})
        req = urllib.request.Request('https://api.anthropic.com/v1/messages',
            data=json.dumps({'model': model, 'max_tokens': 2048,
                             'messages': [{'role': 'user', 'content': content}]}).encode(),
            headers={'x-api-key': api_key, 'anthropic-version': '2023-06-01', 'content-type': 'application/json'})
        try:
            resp = json.load(urllib.request.urlopen(req, timeout=180))
            text = ''.join(b.get('text', '') for b in resp['content'])
            text = text[text.find('{'):text.rfind('}') + 1]
            verdict = json.loads(text)
            for c in visual:
                v = verdict.get(c['id'], {})
                results.append({**c, 'passed': bool(v.get('passed', False)), 'note': v.get('note', '')})
        except Exception as e:  # noqa
            for c in visual:
                results.append({**c, 'passed': None, 'note': f'judge error: {e}'})

evaluated = [r for r in results if r['passed'] is not None]
total = sum(r['weight'] for r in evaluated)
got = sum(r['weight'] for r in evaluated if r['passed'])
reward = 0.0 if prog['missing_deliverables'] or prog.get('error') or not total else got / total
json.dump({'reward': round(reward, 4), 'error': prog.get('error'), 'missing_deliverables': prog['missing_deliverables'],
           'judge_model': model if api_key else None, 'results': results}, open(out, 'w'), indent=2)
