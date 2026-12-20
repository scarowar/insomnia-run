# Governance

`insomnia-run` is an open source project maintained by a single maintainer (`@scarowar`, see [MAINTAINERS.md](MAINTAINERS.md)).

## Decision Making and Release Authority

- `@scarowar` reviews pull requests, sets technical direction, approves security responses, and signs release tags.
- All changes to `main` and `develop` must arrive through pull requests passing required CI, security, license, and DCO checks under GitHub branch rulesets.
- Release tags (`vMAJOR.MINOR.PATCH`) are GPG-signed, attested with OIDC build provenance, and published as GitHub Immutable Releases once enabled in repository settings.

## Becoming a Contributor or Maintainer

Contributions of code, tests, documentation, and security reports are welcome through pull requests and issues under [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). Regular contributors with a sustained history of well-reviewed, secure changes may be invited to join `MAINTAINERS.md` and `.github/CODEOWNERS`.

## Continuity and Succession

If `@scarowar` becomes unable to maintain the repository, the project remains available under the MIT License for community forks. If a trusted co-maintainer is onboarded later, governance and branch rulesets will transition to multi-maintainer review.

## OpenSSF OSPS Baseline Solo-Maintainer Exceptions

This repository implements every OpenSSF Open Source Project Security (OSPS) Baseline control achievable by a solo maintainer. Multi-maintainer controls that cannot be satisfied by one person are documented explicitly below rather than hidden:

| Control Family | Multi-Maintainer Requirement | Solo-Maintainer Status and Compensating Controls |
| --- | --- | --- |
| `OSPS-AC` (Access Control) | Two-person write-access quorum / separate approver account | Documented exception (single maintainer). Compensated by MFA, GPG-signed commits (`required_signatures`), protected branch rulesets, minimal `GITHUB_TOKEN` permissions, `persist-credentials: false`, and SHA-pinned actions. |
| `OSPS-GV` (Governance) | Two or more unassociated maintainers / steering committee | Documented exception (single maintainer). Transparency provided via `GOVERNANCE.md`, `MAINTAINERS.md`, and MIT licensing. |
| `OSPS-QA` (Quality Assurance) | Independent human peer review on 50%+ of changes | Documented exception (single maintainer). Compensated by unit, contract, property, real-binary compatibility, and same-repo E2E tests, 95% coverage floor, strict docs build, `ruff`, `mypy`, and automated PR checks. |
| `OSPS-VM` (Vulnerability Mgmt) | Multi-person security response team | Documented exception (single maintainer). Compensated by Private Vulnerability Reporting, secret scanning with push protection, `dependency-review-action`, `pip-audit`, and Dependabot security updates. |
| `OSPS-SA` (Security Assessment) | Paid independent third-party security audit | Documented exception (unfunded solo OSS project). Compensated by CodeQL, `zizmor`, `bandit`, `gitleaks`, `actionlint`, OpenSSF Scorecard, and automated OSPS Baseline scans. |
