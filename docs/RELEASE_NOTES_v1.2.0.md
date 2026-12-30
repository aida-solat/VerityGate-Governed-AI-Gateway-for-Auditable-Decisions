# VerityGate v1.2.0

Published June 17, 2026. The annotated tag identifies commit `5e8d91b`. [GitHub release](https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/releases/tag/v1.2.0) · [Tagged source](https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/tree/v1.2.0)

## What shipped

- Terraform templates for the backend on AWS ECS/Fargate and Azure Container Apps, with managed PostgreSQL and Redis.
- Compose services for PostgreSQL, Redis, OpenTelemetry Collector, Prometheus and Grafana. The release included a Redis adapter. The tagged API still selected its in-memory cache.
- Additional example policies for healthcare and anti-money-laundering workflows, alongside deployment and threat-model documentation.
- A GitHub Actions workflow for tests, frontend build and container publication. Cloud deployment steps were examples.

## Build provenance

Backend tests and frontend lint/build passed on the tagged commit. The image publication job failed at the backend image step. The next main commit, `a01aa4b`, normalized image names to lowercase and successfully published the images. These are distinct source revisions. [Tagged commit CI](https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/actions/runs/27683227252) · [Follow-up CI](https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/actions/runs/27683429612)

The published release provides GitHub's source archives and has no separately uploaded binaries. The backend and frontend version fields in the tagged source still read `0.1.0`. The [v1.2.1 release](RELEASE_NOTES_v1.2.1.md) corrects the version metadata.
