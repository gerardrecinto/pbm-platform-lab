#!/usr/bin/env bash
# Run the whole platform on a local minikube: Argo CD builds Istio, Argo Rollouts, monitoring and the app
# from git, then this script proves mTLS, shared state, log shipping and a canary that rolls itself back.
#
#   ./scripts/mesh-demo.sh            # everything
#   REVISION=my-branch ./scripts/mesh-demo.sh
#   STAGE=checks ./scripts/mesh-demo.sh   # skip setup, rerun the checks
#
# Needs Docker, minikube, kubectl, helm, istioctl, openssl, curl and python3. About 5 GB of free Docker memory.
set -euo pipefail
cd "$(dirname "$0")/.."
P=${PROFILE:-pbm-mesh}
REVISION=${REVISION:-main}
STAGE=${STAGE:-all}
K="kubectl --context $P"
WORK=$(mktemp -d)
RECORD=${RECORD:-}
BAD=${BAD:-v2}      # release label for the failing canary
GOOD=${GOOD:-v3}    # release label for the healthy one. Both must differ from the current release.
PF=""
REC=""
ok()   { printf '  PASS  %s\n' "$*"; }
fail() { printf '  FAIL  %s\n' "$*"; exit 1; }
step() { printf '\n== %s\n' "$*"; }
need() { command -v "$1" >/dev/null || { echo "missing $1: $2"; exit 2; }; }
for t in "docker:install Docker Desktop" "minikube:brew install minikube" "kubectl:brew install kubectl" "helm:brew install helm" "istioctl:brew install istioctl" "openssl:" "curl:" "python3:"; do need "${t%%:*}" "${t#*:}"; done
why() { # after a failure: the pods that are not ready, and what Kubernetes says about them
  $K version >/dev/null 2>&1 || return 0
  step "why it failed: pods that are not ready"
  $K get pods -A --no-headers 2>/dev/null | awk '{split($3, r, "/")} $4 != "Completed" && (r[1] != r[2] || $4 != "Running")' | head -20
  step "last warnings"
  $K get events -A --field-selector type=Warning --sort-by=.lastTimestamp \
    -o custom-columns=NS:.metadata.namespace,OBJECT:.involvedObject.name,REASON:.reason,MESSAGE:.message --no-headers 2>/dev/null | tail -20 | cut -c1-400
}
trap 'rc=$?; kill $PF $REC 2>/dev/null || true; [ "$rc" = 0 ] || [ "$rc" = 2 ] || why || true; exit $rc' EXIT

setup() {
  step "cluster"
  minikube status -p "$P" >/dev/null 2>&1 || minikube start -p "$P" --driver=docker --cpus=4 --memory=5800 --kubernetes-version=v1.33.1
  minikube -p "$P" image build -t adjudicator:local . >/dev/null
  step "argo cd"
  helm repo add argo https://argoproj.github.io/argo-helm >/dev/null 2>&1 || true
  helm repo update argo >/dev/null
  helm --kube-context "$P" upgrade --install argocd argo/argo-cd --version 10.20.9 -n argocd --create-namespace \
    -f gitops/argocd/bootstrap/argocd-values.yaml --wait --timeout 8m >/dev/null
  step "tls certificate for the gateway (kept out of git)"
  $K create namespace istio-system --dry-run=client -o yaml | $K apply -f - >/dev/null
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -keyout "$WORK/tls.key" -out "$WORK/tls.crt" \
    -subj "/CN=claims.pbm.local" -addext "subjectAltName=DNS:claims.pbm.local" 2>/dev/null
  $K -n istio-system create secret tls claims-tls --cert="$WORK/tls.crt" --key="$WORK/tls.key" --dry-run=client -o yaml | $K apply -f - >/dev/null
  cp "$WORK/tls.crt" /tmp/pbm-mesh-ca.crt
  step "hand everything to argo cd (revision $REVISION)"
  $K apply -f gitops/argocd/project.yaml -f gitops/argocd/bootstrap/repos.yaml
  sed -e "s|targetRevision: main|targetRevision: $REVISION|" -e "s|{name: revision, value: main}|{name: revision, value: $REVISION}|" \
      -e "s|value: ghcr.io/gerardrecinto/pbm-platform-lab|value: adjudicator|" -e "s|{name: image.tag, value: latest}|{name: image.tag, value: local}|" \
      gitops/argocd/root.yaml | $K apply -f -
  step "waiting for every application to be synced and healthy"
  for i in $(seq 1 90); do
    out=$($K -n argocd get applications -o custom-columns=N:.metadata.name,S:.status.sync.status,H:.status.health.status --no-headers 2>/dev/null || true)
    echo "$out" | awk '{printf "  %s=%s/%s", $1,$2,$3} END {print ""}'
    n=$(echo "$out" | grep -c . || true)
    good=$(echo "$out" | grep -c "Synced *Healthy" || true)
    [ "$n" -ge 8 ] && [ "$good" -eq "$n" ] && break
    [ "$i" -eq 90 ] && { $K -n argocd get applications; fail "applications did not settle in 30 minutes"; }
    sleep 20
  done
  ok "argo cd synced $n applications from git"
}

gw() { # curl through the ingress gateway over TLS
  curl -sS --max-time 10 --resolve claims.pbm.local:8443:127.0.0.1 --cacert /tmp/pbm-mesh-ca.crt "$@"
}
probe() { # probe <namespace> <serviceaccount> <command>: run a one-off curl pod and print what it saw
  local ns=$1 sa=$2 cmd=$3 name=probe-$RANDOM
  $K -n "$ns" create serviceaccount "$sa" >/dev/null 2>&1 || true
  $K -n "$ns" run "$name" --image=curlimages/curl:8.11.1 --restart=Never --overrides="{\"spec\":{\"serviceAccountName\":\"$sa\"}}" \
    --command -- sh -c "sleep 8; $cmd; echo exit=\$?; curl -s -XPOST localhost:15020/quitquitquit >/dev/null 2>&1; exit 0" >/dev/null
  for i in $(seq 1 60); do
    ph=$($K -n "$ns" get pod "$name" -o jsonpath='{.status.phase}' 2>/dev/null || true)
    if [ "$ph" = Succeeded ] || [ "$ph" = Failed ]; then break; fi
    sleep 2
  done
  $K -n "$ns" logs "$name" -c "$name" 2>/dev/null | tr -d '\r'
  $K -n "$ns" delete pod "$name" --wait=false >/dev/null
}

checks() {
  step "reach the app through the TLS gateway"
  $K -n istio-system port-forward svc/istio-ingress 8443:443 >/dev/null 2>&1 &
  PF=$!
  for i in $(seq 1 30); do gw -o /dev/null https://claims.pbm.local:8443/healthz 2>/dev/null && break; sleep 2; done
  out=$(gw -X POST https://claims.pbm.local:8443/claim -d '{"claim_id":"tls-'$RANDOM'","member_id":"M1001","ndc":"00000000202","quantity":30,"days_supply":30,"date_of_service":'$(date +%s)'}')
  echo "  $out"
  echo "$out" | grep -q '"status"' && ok "HTTPS to the gateway, then mTLS to the pod" || fail "no answer through the gateway"
  code=$(gw -o /dev/null -w '%{http_code}' https://claims.pbm.local:8443/metrics || true)
  [ "$code" = 403 ] && ok "paths outside the allow list (/metrics) are denied by the authorization policy (403)" || fail "/metrics answered $code"

  step "refill history is shared by every replica"
  pods=$($K -n claims get pods -l app=adjudicator --field-selector=status.phase=Running -o name | wc -l | tr -d ' ')
  d=$(date +%s)
  first=$(gw -X POST https://claims.pbm.local:8443/claim -d '{"claim_id":"sh-first-'$d'","member_id":"M1002","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":'$d'}')
  echo "  first fill: $first"
  rej=0
  for i in $(seq 1 12); do
    r=$(gw -X POST https://claims.pbm.local:8443/claim -d '{"claim_id":"sh-'$d'-'$i'","member_id":"M1002","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":'$((d+1))'}')
    echo "$r" | grep -q '"reject_code": "79"' && rej=$((rej+1))
  done
  echo "  $pods replicas, 12 refills one day later: $rej rejected as too soon"
  [ "$pods" -ge 2 ] && [ "$rej" -eq 12 ] && ok "every replica rejected the early refill (79)" || fail "a replica did not see the first fill"

  step "mutual TLS"
  out=$(probe default default "curl -sS -m 5 http://adjudicator.claims/healthz")
  echo "$out" | sed 's/^/  outsider (no sidecar): /'
  echo "$out" | grep -qE "exit=(56|52|7)|reset|empty reply" && ok "a pod outside the mesh is refused: plaintext is not accepted" || fail "plaintext got through"
  out=$(probe claims intruder "curl -sS -m 5 http://adjudicator/healthz")
  echo "$out" | sed 's/^/  intruder (in mesh, wrong identity): /'
  echo "$out" | grep -q "RBAC: access denied" && ok "a pod in the mesh with the wrong identity gets 403" || fail "the intruder was not denied"
  out=$(probe claims loadgen "curl -sS -m 5 http://adjudicator/healthz")
  echo "$out" | sed 's/^/  loadgen (allowed identity): /'
  echo "$out" | grep -q '"ok": true' && ok "the allowed identity gets through" || fail "loadgen was denied"
  pod=$($K -n claims get pod -l app=adjudicator -o jsonpath='{.items[0].metadata.name}')
  uri=$(python3 - "$P" "$pod" <<'PY'
import base64, json, subprocess, sys
ctx, pod = sys.argv[1:3]
raw = subprocess.run(["istioctl", "--context", ctx, "-n", "claims", "proxy-config", "secret", pod, "-o", "json"], capture_output=True, text=True).stdout
for s in json.loads(raw)["dynamicActiveSecrets"]:
    if s["name"] == "default":
        pem = base64.b64decode(s["secret"]["tlsCertificate"]["certificateChain"]["inlineBytes"])
        out = subprocess.run(["openssl", "x509", "-noout", "-ext", "subjectAltName"], input=pem, capture_output=True).stdout.decode()
        print(out.split("URI:")[1].strip())
PY
)
  echo "  workload certificate identity: $uri"
  [ "$uri" = "spiffe://cluster.local/ns/claims/sa/adjudicator" ] && ok "the pod holds a short-lived SPIFFE certificate for its service account" || fail "unexpected identity $uri"

  step "claim logs reach the HEC endpoint with the verified caller"
  sleep 4
  logs=$($K -n claims logs deploy/adjudicator-collector --tail=400)
  if grep -q "claim_id" <<<"$logs" && grep -q "spiffe://cluster.local/ns/claims/sa/loadgen" <<<"$logs"; then
    ok "events arrived over HEC and carry the caller identity taken from the mTLS certificate"
  else
    fail "no HEC events with a caller identity"
  fi
}

setrel() { # setrel <release> <fault percent>: the one knob in the parent app
  $K -n argocd patch application root --type merge -p "{\"spec\":{\"source\":{\"helm\":{\"parameters\":[{\"name\":\"revision\",\"value\":\"$REVISION\"},{\"name\":\"image.repository\",\"value\":\"adjudicator\"},{\"name\":\"image.tag\",\"value\":\"local\"},{\"name\":\"release\",\"value\":\"$1\"},{\"name\":\"faultPct\",\"value\":\"$2\"}]}}}}" >/dev/null
}

canary() {
  step "canary: a bad release should roll itself back"
  rec=$WORK/rollout.jsonl; : > "$rec"
  ( while :; do
      $K -n claims get rollout adjudicator -o json 2>/dev/null | python3 -c '
import json,sys,time
try:
    r=json.load(sys.stdin); s=r["status"]
    print(json.dumps({"t":round(time.time(),1),"phase":s.get("phase"),"step":s.get("currentStepIndex"),
      "canary_weight":s.get("canary",{}).get("weights",{}).get("canary",{}).get("weight",0),
      "stable":s.get("stableRS","")[-5:],"message":s.get("message","")[:90]}))
except Exception:
    pass' >> "$rec" || true
      sleep 3
    done ) &
  REC=$!
  setrel "$BAD" 30
  echo "  $BAD pushed with 30% injected failures; watching"
  ph=""
  for i in $(seq 1 90); do
    ph=$($K -n claims get rollout adjudicator -o jsonpath='{.status.phase}' 2>/dev/null || true)
    msg=$($K -n claims get rollout adjudicator -o jsonpath='{.status.message}' 2>/dev/null || true)
    w=$($K -n claims get vs adjudicator -o jsonpath='{.spec.http[0].route[1].weight}' 2>/dev/null || true)
    printf '  %s phase=%s canary=%s%% %s\n' "$(date +%H:%M:%S)" "$ph" "${w:-0}" "$msg"
    [ "$ph" = Degraded ] && break
    sleep 6
  done
  [ "$ph" = Degraded ] && ok "analysis failed on Envoy's success rate and the rollout aborted: $msg" || fail "the bad canary was not stopped"
  sleep 20
  w=$($K -n claims get vs adjudicator -o jsonpath='{.spec.http[0].route[1].weight}')
  [ "${w:-0}" = 0 ] && ok "traffic is back at 100% on the stable version" || fail "canary still has $w% of traffic"

  step "canary: a good release should be promoted"
  setrel "$GOOD" 0
  for i in $(seq 1 90); do
    ph=$($K -n claims get rollout adjudicator -o jsonpath='{.status.phase}' 2>/dev/null || true)
    w=$($K -n claims get vs adjudicator -o jsonpath='{.spec.http[0].route[1].weight}' 2>/dev/null || true)
    printf '  %s phase=%s canary=%s%%\n' "$(date +%H:%M:%S)" "$ph" "${w:-0}"
    [ "$ph" = Healthy ] && break
    sleep 6
  done
  [ "$ph" = Healthy ] && ok "$GOOD passed analysis at 20% and 50% and was promoted" || fail "$GOOD was not promoted"
  echo "  running releases: $($K -n claims get pods -l app=adjudicator -o jsonpath='{.items[*].metadata.labels.release-label}')"
  kill $REC 2>/dev/null || true
  if [ -n "$RECORD" ]; then cp "$rec" "$RECORD"; echo "  timeline saved to $RECORD"; fi
}

case "$STAGE" in
  all) setup; checks; canary ;;
  setup) setup ;;
  checks) checks ;;
  canary) canary ;;
  *) echo "STAGE must be all, setup, checks or canary"; exit 2 ;;
esac
printf '\nPASS\n'
