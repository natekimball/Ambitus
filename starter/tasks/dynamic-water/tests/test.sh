#!/bin/bash
# Grader entrypoint: programmatic checks in Blender, then the LLM judge, then reward.txt.
set -u
mkdir -p /logs/verifier
cd /app
blender -b --python /tests/grade.py -- /tests/rubric.json /logs/verifier/programmatic.json \
  > /logs/verifier/grade.log 2>&1 || echo "grade.py exited non-zero (see grade.log)"
python3 /tests/judge.py /tests/rubric.json /logs/verifier/programmatic.json /logs/verifier/report.json \
  > /logs/verifier/judge.log 2>&1 || echo "judge.py exited non-zero (see judge.log)"
python3 - <<'PY'
import json, pathlib
rep = json.load(open('/logs/verifier/report.json'))
pathlib.Path('/logs/verifier/reward.txt').write_text(f"{rep['reward']:.4f}\n")
print(json.dumps(rep, indent=2))
PY
