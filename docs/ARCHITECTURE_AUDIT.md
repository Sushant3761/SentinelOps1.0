# SentinelOps repository audit (current checkout)

**Audit basis:** source tree, README, `docs/architecture.md`, selected runbooks and safety docs, Python/npm manifests, Dockerfiles, CloudFormation templates, Git metadata, and CI workflows. This is a static inspection; no tests or deployments were run. Claims below describe the checked-out code, not independently verified behavior in a live AWS account.

## Repository identity and provenance

The checkout is still substantially Beacon: Python distribution `beacon` (version 0.6.0), package `src/beacon`, Beacon-named AWS resources, and copyright/license files remain. Git `origin` points to `Sushant3761/SentinelOps` (`upstream` has been removed; the repository previously tracked `Prashant-thakur77/Beacon` as baseline provenance at commit `66a8ea8`). The root `README.md` has since been updated for SentinelOps with attribution preserved in `LICENSE` and `NOTICE`. Preserve the MIT license and upstream attribution for inherited portions; this audit does not establish authorship of individual commits.

## Existing architecture and technology

- **Backend:** Python 3.12, `boto3`, LiteLLM, Cordon, Genji; optional Strands Agents and AWS Lambda Powertools. Lambdas use container images (`Dockerfile`, `Dockerfile.agent`).
- **Frontend:** React 18, TypeScript 5.6, Vite 5; static console built from `web/` and hosted by S3/CloudFront or a Lambda URL path.
- **AWS:** CloudFormation; Lambda; EventBridge; Step Functions; DynamoDB; Bedrock (Nova models); CloudWatch Logs/alarms/metrics; SNS; S3/CloudFront; IAM/STS/SSM; EC2 security groups and ECS service updates. Demo template provisions ECS/Fargate and RDS.
- **External services:** AssemblyAI Voice Agent and transcription APIs; optional Telegram, Twilio, PagerDuty, GitHub pull-request API. Specific integrations are configuration-dependent.
- **Tests/CI:** pytest, moto, Ruff, mypy, cfn-lint; frontend TypeScript/Vite build. `.github/workflows/build.yaml` runs these on pushes/PRs and publishes tagged container images. `deploy.yaml` is manually dispatched and assumes an AWS OIDC role.

## Module map and responsibilities

`src/beacon/` contains the application. Main paths:

| Area | Modules | Responsibility evidenced by source/docs |
|---|---|---|
| Alarm triage | `handler`, `events`, `config`, `analyzer`, `triage`, `budget`, `prefetch`, `logs`, `diagnose`, `rca` | Handle alarm/event inputs, collect logs/context, budget model input, produce incident analysis and persist/notify. |
| AWS access and state | `aws`, `store`, `changes`, `observability` | AWS client setup, DynamoDB incident/change persistence, change ledger, operational telemetry. |
| Remediation | `remediate`, `approvals`, `contracts`, `remediation/{base,registry,actions_ecs,actions_sg,verify}` | Allowlisted actions, dry-run/approval checks, execution, post-condition verification, and recurring contracts. |
| Voice and tools | `voice_turn`, `voice_handler`, `voice_loop`, `voice_tools`, `voice_brief`, `turn_context`, `consent_phrase`, `certificate`, `caller` | HTTP Lambda endpoints, conversational tool flow, speech paths, transcript consent checks, approval evidence. |
| Other interfaces | `dashboard_api`, `static_site`, `reports`, `notifier`, `telegram`, `telegram_bot`, `phone/*`, `aai` | Console/dashboard APIs, notification channels, Telegram webhook/voice notes, Twilio media bridge, AssemblyAI calls. |
| Source-control integration | `fix_pr` | Construct/open a GitHub PR for a supported infrastructure fix when configured. |

`web/src/` contains the console: `App.tsx` and `components/` render incident/night-board, analytics, reports, safety and conversation views; `api.ts` calls backend endpoints; `voice/` implements browser voice transports and playback; `replay.ts` and `public/replay/` support replay data.

## Request and event flows

1. **Alarm flow (documented and represented in templates):** CloudWatch alarm → EventBridge → triage Lambda → log/metric and change context plus Bedrock analysis → DynamoDB incident and SNS notification. A contract match may start a Step Functions remediation execution.
2. **Human-assisted fix (documented):** console request → voice-turn Lambda/tool call → registered remediation action dry run → proposal → transcript-bound approval record → Step Functions → remediator Lambda → execution and repeated verification → incident state/notification.
3. **Voice:** browser obtains a short-lived AssemblyAI token via passcode-protected Lambda endpoint; AssemblyAI Voice Agent returns tool calls to the browser, which invokes the Beacon endpoint. AWS Transcribe/Polly cascade code also remains. Phone and Telegram use separate adapters and their own documented paths.
4. **Change ledger:** CloudTrail events are routed through EventBridge to a changes Lambda and DynamoDB table, for correlation during triage.
5. **Console:** static frontend hosted through S3/CloudFront or configured fallback, calls public Lambda Function URLs. Templates configure CORS and passcode headers; Function URLs use `AuthType: NONE`, so application-level auth and throttling matter.

These are repository-defined paths. Live routing, deployed policies and account settings were not inspected.

## Existing functionality (as implemented/documented)

Alarm-driven AWS incident triage; Bedrock-assisted analysis; incident/change storage; console and replay; browser/phone voice and Telegram interfaces; read-only evidence and dashboard views; allowlisted ECS/security-group remediation with dry run, approval gating, kill switch and verification; scoped time-limited contracts; notifications; optional GitHub PR workflow; audit/reporting and consent evidence. Features are configuration- and environment-dependent; the repository includes local/moto/demo paths, not proof every optional integration is deployed.

## Configuration, dependencies, and infrastructure

Configuration is primarily environment variables wired by CloudFormation (examples include model/region, table names, passcode, apply switch, parameter-store paths, integrations and concurrency). Secrets are intended to come from GitHub Actions secrets or SSM SecureString; local direct environment variables are also supported. Python dependencies are defined in `pyproject.toml` and pinned runtime requirement files; frontend dependencies are in `web/package.json` and lockfile. There is no root `package.json` or `.env` file in the listed tree.

CloudFormation is split across base (`template.yaml`), remediation, console and demo workload templates. The deployment workflow is manual and includes OIDC role assumption. CI’s deploy credentials are not stored in source by design.

## Security and operational findings

- **No literal credential pattern found** in a targeted scan for AWS access key IDs, private key headers, or common GitHub token forms. This is not a full secret scan and cannot rule out secrets in history, binary files, other formats, or deployed settings. Test fixtures contain intentionally fake token/secret strings.
- Public Lambda Function URLs are explicitly unauthenticated at AWS’s URL layer; app-level passcode/webhook checks are therefore critical. CORS is not authentication. Review rate limiting, passcode lifecycle, brute-force resistance, and endpoint exposure before any production use.
- Browser voice access returns temporary AWS credentials for microphone/transcription behavior; verify their exact scope and lifetime against current IAM template before deployment.
- Remediation has high impact by design. Templates/docs describe action allowlists, tag scoping, separate roles, approval records, an apply kill switch, dry runs, and verification. These safeguards still require account-level policy review and adversarial testing.
- Consent evidence includes third-party voice/transcription services and potentially sensitive incident/recording data. Retention, access controls, deletion, regional processing, and privacy obligations need explicit operational decisions.
- Model output must remain advisory and constrained by deterministic schemas/allowlists; test prompt injection via logs, malformed provider responses, retries/idempotency, and stale approval races.
- Monitoring exists in templates for Lambda errors and Powertools/X-Ray/logging; verify alarms, retention, dashboards, cost limits and alert delivery in the target account.
- Pinning is mixed: runtime requirements are pinned while `pyproject.toml` ranges and frontend semver ranges allow resolution drift; lockfiles and image rebuilds need controlled update policy.

## Technical debt and inherited inventory

The repository retains the Beacon brand, module namespace, package metadata/author, stack/resource prefixes, README, docs, demo, templates, tests, scripts, video materials, and integrations. Inherited implementation inventory is therefore the **whole checked-out Beacon tree absent documented, attributable SentinelOps changes**; exact line-level authorship cannot be established from static inspection. The legacy AWS speech cascade coexists with the current AssemblyAI path. Multiple interaction channels and optional integrations increase test and operational surface. Numerous historical/hackathon planning/submission docs remain alongside operational docs. Root README links to an external live console and Beacon resources, which should be treated as inherited references, not SentinelOps deployments.

The audit does not claim functionality merely because it appears in planning prose. Implementation status must be checked at each module/template and validated in a controlled environment.
