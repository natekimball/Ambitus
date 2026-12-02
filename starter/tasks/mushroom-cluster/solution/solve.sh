#!/bin/bash
set -euo pipefail
cd /app
blender -b --python /solution/render_golden.py -- /solution/solve.json
