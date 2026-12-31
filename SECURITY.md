# Security Policy

## Supported versions

VerityGate is under active development. Security fixes target the `main`
branch and the latest tagged release.

The [release history](CHANGELOG.md) identifies the latest tag and its source commit.

## Reporting a vulnerability

**Please do not report security vulnerabilities through public GitHub issues.**

Report privately using GitHub's
[private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability):
open the repository's **Security** tab and choose **Report a vulnerability**.

Please include:

- a description of the issue and its impact,
- steps to reproduce or a proof of concept,
- affected versions or commit, and
- any suggested mitigation.

You can expect an initial acknowledgement within a few business days. We will
work with you on a coordinated disclosure timeline and credit you in the
release notes unless you prefer to remain anonymous.

## Scope notes

VerityGate runs offline with a deterministic mock provider by default. It has no
authentication: do not expose it beyond a trusted machine or network. Real providers read API keys from the process environment or the git-ignored
local `backend/.env` file. The database stores raw prompts and outputs. See
the [threat model](docs/THREAT_MODEL.md) for the scope of ledger verification,
reviewer identity and storage protections.

---

Maintained by **Deciwa**.
