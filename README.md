# pbm-platform-lab

A pharmacy claim adjudicator, delivered the way a regulated platform team would: Helm chart, Flux or Argo CD, VictoriaMetrics with vmagent and vmalert, and a pipeline that scans before it ships. All data is synthetic.

**Live walkthrough:** https://gerardrecinto.github.io/pbm-platform-lab/

## Try one claim

You need Git, Python 3 and curl. This local run uses synthetic data and does not start Kubernetes.

```bash
git clone https://github.com/gerardrecinto/pbm-platform-lab && cd pbm-platform-lab
```

In one terminal, from the repository root:

```bash
python3 app/adjudicator.py
```

In a second terminal, from the same directory:

```bash
curl -sS -X POST http://localhost:8080/claim \
  -H 'Content-Type: application/json' \
  -d '{"claim_id":"c1","member_id":"M1001","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":100}'
```

Expected result:

```json
{"claim_id": "c1", "status": "paid", "tier": 1, "copay": 5.0}
```

If port 8080 is taken, start it with `PORT=8081 python3 app/adjudicator.py` and use 8081 in the curl command.

Send it again and you get the same answer, so a retry never pays twice. Change the member to `M1003` and keep `c1`, and you get a 409: a claim id belongs to one claim. With a new id, `M1003` is rejected with code 65, since that member is not active.

Stop the server with Ctrl-C. Every member, drug and claim is made up.

## Run the platform demo

Check the claim rules locally with Git and Python 3.12 or later.

```bash
git clone https://github.com/gerardrecinto/pbm-platform-lab && cd pbm-platform-lab
python3 -m unittest discover -s app
```

For the full cluster demo, start Docker and install kind, kubectl and Helm. From the repo root:

```
./scripts/e2e.sh
```

It builds the image, starts a kind cluster, installs the chart and the monitoring stack, sends four claims, and checks that VictoriaMetrics received them. It ends with `PASS`. The cluster stays up so you can look around; remove it with `kind delete cluster --name pbm-lab`.

## What a claim does

`POST /claim` checks, in order: member is active (reject 65), drug is on the formulary (70), prior authorization is on file when the drug needs one (75), quantity is within the plan limit (76), and the refill is not too soon (79). Otherwise it is paid with a tier copay. The codes are a small subset of the NCPDP reject codes.

```
curl -sS -X POST localhost:8080/claim -H 'Content-Type: application/json' -d '{"claim_id":"c1","member_id":"M1001","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":100}'
{"claim_id": "c1", "status": "paid", "tier": 1, "copay": 5.0}
```

## Run it on minikube with Argo CD, Istio and a canary

The kind run above is the fast check. This one puts the whole platform on a local minikube cluster: Argo CD builds Istio, Argo Rollouts, the monitoring stack and the app from git, then the script proves mutual TLS, shared refill history, log shipping and a canary that rolls itself back.

```
git clone https://github.com/gerardrecinto/pbm-platform-lab && cd pbm-platform-lab
./scripts/mesh-demo.sh
```

Needs Docker with about 5 GB free, minikube, kubectl, helm, istioctl, openssl and curl. It takes about 10 minutes on a GitHub Actions runner, where the same script runs on a throwaway cluster (`mesh-demo.yml`). Expect longer on a laptop with a cold image cache, mostly image pulls.

What it checks, in order:

| Check | What you see |
|---|---|
| TLS at the gateway | A claim over HTTPS through the Istio ingress gateway is paid |
| Shared refill history | A first fill, then 12 early refills: all rejected with code 79 whichever replica answers |
| mTLS | A pod with no sidecar is refused (connection reset). A pod in the mesh with the wrong service account gets 403. The allowed one gets 200. The pod's certificate is `spiffe://cluster.local/ns/claims/sa/adjudicator` |
| Log shipping | Claim logs reach an HEC receiver and carry the caller identity read from the certificate |
| Bad canary | Release v7 fails 30% of claims on purpose. Argo Rollouts sends it 20%, then 50%; the analysis reads Envoy's success rate and aborts. Traffic returns to the stable version |
| Good canary | Release v8 passes at 20% and 50% and is promoted |

The first version of the analysis had two bugs, both found by this run. It filtered on the canary Service name, so a good release right after an aborted bad one inherited its errors and was aborted. And vmagent scraped every 60 seconds, so a one-minute rate window had almost no samples and a new release had no readings for its first minute. It now filters on the release label Istio puts on every Envoy metric (`destination_canonical_revision`), requires real traffic, and scrapes every 15 seconds. The bad release read 0.697 (30% were injected); a good one reads 1.0.

## Stopping a pod

Kubernetes stops a pod with SIGTERM on every rollout, and a container process ignores it unless it asks for it. The app asks: it keeps answering for `DRAIN_SECONDS` while the Service sends new claims elsewhere, finishes the claims it has, sends the log events still in its queue, then exits. `scripts/e2e.sh` deletes a pod right after 30 claims and fails if it takes 20 seconds or if one of those claim logs is missing.

## What is in here

| Path | What it is |
|---|---|
| `app/` | The adjudicator. Python standard library. Shared refill history in Redis (`store.py`), HEC log sender (`hec.py`), and their tests. |
| `deploy/helm/adjudicator` | Chart with a PodDisruptionBudget, a network policy and a locked-down pod. |
| `gitops/flux` | The release as a Flux HelmRelease. Passes a server dry run against the real Flux CRDs. |
| `gitops/argocd` | A root app of apps. A Helm chart renders the child Applications with sync waves (Istio, Rollouts, monitoring, mesh policy, app), an AppProject, a custom health check so the parent waits, and `ignoreDifferences` so Argo CD does not undo the traffic weights Rollouts writes. Synced from a live minikube cluster. |
| `deploy/mesh` | Namespace with sidecar injection, STRICT mTLS, deny-by-default authorization, one allow policy per workload, and the TLS gateway |
| `observability/stack.yaml` | VictoriaMetrics, vmagent scraping annotated pods, vmalert with four rules. `scripts/alerts-test.sh` shows each one firing and staying quiet, in CI. |
| `.github/workflows/ci.yml` | Tests, Helm lint, Trivy, Semgrep, Gitleaks, a kind end-to-end run, then the image push. |
| `docs/hipaa-mapping.md` | The HIPAA technical safeguards, mapped to what exists and what does not. |

## Limits

- Alerts are evaluated but not sent anywhere: vmalert runs with `-notifier.blackhole`. Point it at an Alertmanager to page someone.
- Refill history is in one Redis with no persistence and no replica. If Redis is down, claims get a 503 instead of a guess.
- The gateway certificate is self-signed and made by the script. A real setup uses cert-manager with an issuer.
- The HEC receiver is the OpenTelemetry Collector's `splunk_hec` receiver. It speaks the same protocol as Splunk but does not check the token, so this proves the protocol and my sender, not Splunk's behavior.
- The mesh namespace warns on pod security instead of enforcing it, because Istio's init container needs `NET_ADMIN`. Istio CNI is the way back to enforcing; I have not tried it.
- The Argo CD setup was synced from a live minikube cluster, once on one laptop, and in CI on a throwaway cluster. It needs internet access to read this repository and pull charts and images. Istio's own chart repository on Google Cloud Storage now returns 403, so the charts come from Istio's OCI registry.
- The canary needs traffic to judge. At 1 to 3 requests a second it takes a minute or two to get its first readings, and it tolerates four empty readings in a row.
