#!/bin/bash
# Copy _shared/ into every task. Tasks with solution/.custom keep their own oracle.
set -euo pipefail
cd "$(dirname "$0")/.."
for t in tasks/*/; do
  mkdir -p "$t/environment/assets" "$t/tests" "$t/solution"
  cp _shared/Dockerfile "$t/environment/Dockerfile"
  cp _shared/test.sh _shared/grade.py _shared/judge.py "$t/tests/"
  [ -e "$t/solution/.custom" ] || cp _shared/solve.sh _shared/render_golden.py "$t/solution/"
  chmod +x "$t/tests/test.sh" "$t/solution/solve.sh"
  touch "$t/environment/assets/.keep"
done
echo "synced $(ls -d tasks/*/ | wc -l | tr -d ' ') tasks"
