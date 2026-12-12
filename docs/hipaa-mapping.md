# HIPAA Security Rule: what this lab does and does not cover

This is a lab with synthetic data. It is not certified and handles no PHI. The table maps the technical safeguards in 45 CFR 164.312 to what exists in this repo, so a reviewer can check each line.

| Safeguard | What the repo does | Where to check | Gap |
|---|---|---|---|
| Access control (a)(1) | The pod runs non-root, read-only filesystem, no capabilities, no service account token. The network policy limits ingress to port 8080. | `deploy/helm/adjudicator/templates/deployment.yaml` | No per-user access control. One shared bearer token. |
| Audit controls (b) | One JSON log line per claim with the outcome, and a Splunk HEC envelope with `LOG_FORMAT=hec`. | `app/adjudicator.py` `log_line` | Logs go to stdout and, with `HEC_URL`, to an HEC receiver. Each line carries the caller identity from the mTLS certificate. No tamper-proof store. |
| Integrity (c)(1) | Same `claim_id` returns the same answer. Concurrent claims cannot both pay one refill. | `test_same_claim_id...`, `test_concurrent_claims...` | State is in memory and per pod. A restart forgets it. |
| Authentication (d) | `API_TOKEN` makes `POST /claim` require a bearer token, compared in constant time. | `Token` test | Bearer token, plus service identity: Istio mutual TLS with an allow list of service accounts (`deploy/mesh/mesh.yaml`). Proven on minikube by `scripts/mesh-demo.sh`. |
| Transmission security (e)(1) | TLS at the Istio ingress gateway, then STRICT mutual TLS between pods. | `deploy/mesh/mesh.yaml`, `scripts/mesh-demo.sh` | The gateway certificate is self-signed and made by the script. Use cert-manager with a real issuer. |
| Minimum necessary | Logs carry no member id and no drug code. A test fails if either appears. | `test_claim_metrics_and_hec_log_without_member_or_drug` | |

Delivery controls that support the above: Trivy config and filesystem scans, Semgrep, and Gitleaks run on every pull request, and the image is only pushed from `main` after the tests, scans and the kind end-to-end run pass.
