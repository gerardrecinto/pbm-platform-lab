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

Stop the server with Ctrl-C. The records are synthetic; this is an interview lab, not a real claims system.

## Run the platform demo

You need Docker, kind, kubectl and Helm.

```
git clone https://github.com/gerardrecinto/pbm-platform-lab && cd pbm-platform-lab
./scripts/e2e.sh
```

It builds the image, starts a kind cluster, installs the chart and the monitoring stack, sends four claims, and checks that VictoriaMetrics received them. It ends with `PASS`.

## What a claim does

`POST /claim` checks, in order: member is active (reject 65), drug is on the formulary (70), prior authorization is on file when the drug needs one (75), quantity is within the plan limit (76), and the refill is not too soon (79). Otherwise it is paid with a tier copay. The codes are a small subset of the NCPDP reject codes.

```
curl -sS -X POST localhost:8080/claim -H 'Content-Type: application/json' -d '{"claim_id":"c1","member_id":"M1001","ndc":"00000000101","quantity":30,"days_supply":30,"date_of_service":100}'
{"claim_id": "c1", "status": "paid", "tier": 1, "copay": 5.0}
```

## What is in here

| Path | What it is |
|---|---|
| `app/` | The adjudicator. Python standard library, 12 tests. |
| `deploy/helm/adjudicator` | Chart with a PodDisruptionBudget, a network policy and a locked-down pod. |
| `gitops/flux`, `gitops/argocd` | The same release as a Flux HelmRelease and as an Argo CD Application. The Flux file passes a server dry run against the real Flux CRDs. |
| `observability/stack.yaml` | VictoriaMetrics, vmagent scraping annotated pods, vmalert with three rules. |
| `.github/workflows/ci.yml` | Tests, Helm lint, Trivy, Semgrep, Gitleaks, a kind end-to-end run, then the image push. |
| `docs/hipaa-mapping.md` | The HIPAA technical safeguards, mapped to what exists and what does not. |

## Limits

- Refill history lives in memory in each pod. Two replicas do not share it. A real system needs a shared store.
- No TLS in the lab. Put it behind an ingress or a mesh.
- Splunk output is the HEC envelope format, tested against a string check, not against a Splunk instance.
- The Flux and Argo CD files point at this repo and the image the pipeline pushes. They were validated, not synced from a live cluster.
