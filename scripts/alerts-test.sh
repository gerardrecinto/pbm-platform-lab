#!/usr/bin/env bash
# Run the alert rules the cluster gets against made-up series, and check which ones fire.
# Uses vmalert-tool from PATH (or VMALERT_TOOL), and Docker when there is none.
set -euo pipefail
cd "$(dirname "$0")/.."
VERSION=$(sed -n 's|.*image: victoriametrics/vmalert:||p' observability/stack.yaml)
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
chmod 755 "$dir"
# The rules are read out of the ConfigMap, so the test cannot drift from what is deployed.
python3 - "$dir/rules.yml" <<'PY'
import sys, textwrap
text = open("observability/stack.yaml").read()
rules = text.split("  rules.yml: |\n", 1)[1].split("\n---", 1)[0]
open(sys.argv[1], "w").write(textwrap.dedent(rules) + "\n")
PY
cp observability/alerts_test.yaml "$dir/"
tool=${VMALERT_TOOL:-$(command -v vmalert-tool || true)}
if [ -n "$tool" ]; then
  out=$(cd "$dir" && "$tool" unittest --files=alerts_test.yaml 2>&1) || { echo "$out"; exit 1; }
else
  out=$(docker run --rm -v "$dir:/t:ro" -w /t "victoriametrics/vmalert-tool:$VERSION" unittest --files=alerts_test.yaml 2>&1) || { echo "$out"; exit 1; }
fi
echo "$out"
# The tool has to say so: an exit code of 0 with no result is not a pass.
grep -q SUCCESS <<<"$out"
