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
# Refill history must be shared: fill on one replica, ask for the same refill early on the other.
pods=($(kubectl -n claims get pods -l app=adjudicator -o jsonpath='{.items[*].metadata.name}'))
[ "${#pods[@]}" -ge 2 ] || { echo "FAIL: need two adjudicator replicas"; exit 1; }
kubectl -n claims port-forward "pod/${pods[0]}" 18081:8080 >/dev/null 2>&1 &
PA=$!
kubectl -n claims port-forward "pod/${pods[1]}" 18082:8080 >/dev/null 2>&1 &
PB=$!
trap 'kill $PF $PA $PB 2>/dev/null || true' EXIT
for i in $(seq 1 30); do curl -sf localhost:18081/healthz >/dev/null && curl -sf localhost:18082/healthz >/dev/null && break; sleep 1; done
curl -s localhost:18081/claim -d '{"claim_id":"s1","member_id":"M1002","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":5000}' | grep -q '"status": "paid"' || { echo "FAIL: first fill was not paid"; exit 1; }
curl -s localhost:18082/claim -d '{"claim_id":"s2","member_id":"M1002","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":5001}' | grep -q '"reject_code": "79"' || { echo "FAIL: the second replica did not see the first fill"; exit 1; }
echo "shared refill history across ${pods[0]} and ${pods[1]}: ok"
# The collector must have received the claim logs over HEC.
got=0
for i in $(seq 1 20); do
  logs=$(kubectl -n claims logs deploy/adjudicator-collector 2>/dev/null || true)
  # A here-string, not a pipe: grep -q exits early and pipefail would count the writer's SIGPIPE as a failure.
  grep -q 'claim_id' <<<"$logs" && { got=1; break; }
  curl -s localhost:18081/claim -d '{"claim_id":"hec-'$i'","member_id":"M1001","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":'$((9000+i*100))'}' >/dev/null
  sleep 2
done
[ "$got" = 1 ] || { echo "FAIL: no claim events at the HEC receiver"; kubectl -n claims logs deploy/adjudicator-collector --tail=20; kubectl -n claims logs "${pods[0]}" -c adjudicator --tail=10; exit 1; }
echo "HEC receiver got the claim logs: ok"
kubectl -n monitoring rollout status deploy/victoriametrics deploy/vmagent deploy/vmalert --timeout=120s
kubectl -n monitoring port-forward svc/victoriametrics 18428:8428 >/dev/null 2>&1 &
PF2=$!
trap 'kill $PF $PF2 $PA $PB 2>/dev/null || true' EXIT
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
# vmalert has to load every rule and get an answer for it from VictoriaMetrics.
kubectl -n monitoring port-forward deploy/vmalert 18880:8880 >/dev/null 2>&1 &
PV=$!
trap 'kill $PF $PF2 $PA $PB $PV 2>/dev/null || true' EXIT
want=$(grep -c -- '- alert:' observability/stack.yaml)
rules=""
for i in $(seq 1 40); do
  rules=$(curl -sf localhost:18880/api/v1/rules | python3 -c 'import sys,json
rs=[r for g in json.load(sys.stdin)["data"]["groups"] for r in g["rules"]]
print(sum(r["health"]=="ok" and not r.get("lastError") and r["lastEvaluation"][:4]>"2000" for r in rs))' 2>/dev/null || true)
  [ "$rules" = "$want" ] && break
  sleep 3
done
[ "$rules" = "$want" ] || { echo "FAIL: ${rules:-0} of $want alert rules work"; curl -s localhost:18880/api/v1/rules; exit 1; }
echo "vmalert evaluates all $want rules: ok"
# Stopping a pod must not wait out the 30 second grace period or lose the logs it still holds.
# Last, because the pod takes its counters with it.
for i in $(seq 1 30); do
  curl -s localhost:18081/claim -d '{"claim_id":"last-'$i'","member_id":"M1001","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":100}' >/dev/null
done
t0=$SECONDS
kubectl -n claims delete pod "${pods[0]}" >/dev/null
took=$((SECONDS - t0))
[ "$took" -lt 20 ] || { echo "FAIL: the pod took ${took}s to stop, so it was killed instead of stopping itself"; exit 1; }
logs=$(kubectl -n claims logs deploy/adjudicator-collector)
for i in $(seq 1 30); do
  grep -q "last-$i\b" <<<"$logs" || { echo "FAIL: the log for claim last-$i was lost when the pod stopped"; exit 1; }
done
echo "pod stopped in ${took}s and all of its claim logs arrived: ok"
kubectl -n claims rollout status deploy/adjudicator --timeout=120s >/dev/null
echo PASS
