#!/bin/bash
set -euo pipefail
cd /app
blender -b --python /solution/make_cube.py
