#!/usr/bin/env bash
# Build the image, run it on a throwaway kind cluster with the monitoring stack, send claims, check the numbers.
set -euo pipefail
cd "$(dirname "$0")/.."
CLUSTER=${CLUSTER:-pbm-lab}
existing=$(kind get clusters 2>/dev/null || true)
grep -qx "$CLUSTER" <<<"$existing" || kind create cluster --name "$CLUSTER" --wait 120s
docker build -q -t adjudicator:dev .
kind load docker-image adjudicator:dev --name "$CLUSTER"
kubectl apply -f observability/stack.yaml
helm upgrade --install adjudicator deploy/helm/adjudicator -n claims --create-namespace --wait --timeout 120s
kubectl -n claims port-forward svc/adjudicator 18080:80 >/dev/null 2>&1 &
PF=$!
trap 'kill $PF 2>/dev/null || true' EXIT
for i in $(seq 1 30); do curl -sf localhost:18080/healthz >/dev/null && break; sleep 1; done
post() { curl -s -X POST localhost:18080/claim -d "$1"; echo; }
post '{"claim_id":"e1","member_id":"M1001","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":100}'
post '{"claim_id":"e2","member_id":"M1003","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":100}'
post '{"claim_id":"e3","member_id":"M1001","ndc":"00000000404","quantity":4,"days_supply":28,"date_of_service":100}'
post '{"claim_id":"e4","member_id":"M1002","ndc":"00000000404","quantity":4,"days_supply":28,"date_of_service":100}'
kubectl -n monitoring rollout status deploy/victoriametrics deploy/vmagent deploy/vmalert --timeout=120s
kubectl -n monitoring port-forward svc/victoriametrics 18428:8428 >/dev/null 2>&1 &
PF2=$!
trap 'kill $PF $PF2 2>/dev/null || true' EXIT
for i in $(seq 1 30); do curl -sf localhost:18428/health >/dev/null && break; sleep 1; done
echo "waiting for vmagent to scrape..."
n=0
for i in $(seq 1 40); do
  n=$( (curl -sf 'localhost:18428/api/v1/query' --data-urlencode 'query=sum(claims_total)' 2>/dev/null | python3 -c 'import sys,json
try:
    r=json.load(sys.stdin)["data"]["result"]; print(int(float(r[0]["value"][1])) if r else 0)
except Exception:
    print(0)') || echo 0)
  [ "$n" -ge 4 ] && { echo "VictoriaMetrics sees $n claims"; break; }
  sleep 3
done
[ "$n" -ge 4 ] || { echo "FAIL: claims never reached VictoriaMetrics"; exit 1; }
echo PASS
