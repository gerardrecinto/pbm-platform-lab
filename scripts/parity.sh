#!/usr/bin/env bash
# The walkthrough rules (site/rules.js) must give the same answers as the service (app/adjudicator.py).
set -euo pipefail
cd "$(dirname "$0")/.."
python3 - <<'PY' > /tmp/parity-py.json
import json, sys
sys.path.insert(0, "app")
import adjudicator as a
cases = json.load(open("scripts/parity_cases.json"))
adj = a.Adjudicator(a.load("members.json"), a.load("formulary.json"), [tuple(x) for x in a.load("prior_auths.json")])
out = []
for c in cases:
    r = adj.adjudicate(dict(c, claim_id=None))
    r.pop("claim_id")
    out.append(r)
print(json.dumps(out, sort_keys=True))
PY
node -e '
const {adjudicate} = require("./site/rules.js");
const cases = require("./scripts/parity_cases.json");
const last = {};
console.log(JSON.stringify(cases.map(c => adjudicate(c, last).result)));
' > /tmp/parity-js.json
python3 - <<'PY'
import json
a = json.load(open("/tmp/parity-py.json")); b = json.load(open("/tmp/parity-js.json"))
norm = lambda r: {k: (float(v) if k == "copay" else v) for k, v in r.items()}
bad = [i for i, (x, y) in enumerate(zip(a, b)) if norm(x) != norm(y)]
assert len(a) == len(b) and not bad, f"mismatch at cases {bad}: {[ (a[i], b[i]) for i in bad]}"
print(f"parity ok: {len(a)} cases")
PY
