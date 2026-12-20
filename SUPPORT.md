# Support Policy

## Supported Versions and EOL Window

| Release Line | Status | Support Window |
| --- | --- | --- |
| `v0.2.x` (latest minor) | Active | Bug fixes, security fixes, and compatibility updates |
| Previous minor series | Security only | Critical security fixes for 90 days after the next minor release |
| Older releases | End of Life (EOL) | No fixes; upgrade to the latest release |

Users pinned to exact commit SHAs should move to a newer reviewed release SHA once a security fix is published.

## Supported Platforms and Runtimes

- **Operating systems:** Linux (`x86_64`, ARM64 with compatible preinstalled tools) and macOS (Apple Silicon requires Rosetta for automatic Inso installation). Windows is unsupported.
- **Python:** 3.10 through 3.15 for the runtime and test suite. Development-only audit and pre-commit tools require Python 3.11+.
- **GitHub hosting:** `github.com` and GitHub Enterprise Cloud (`*.ghe.com` Data Residency). Built-in artifact upload is unsupported on self-hosted GitHub Enterprise Server (GHES); use the generated report file outputs with a GHES-compatible uploader instead.

## How to Get Help

- **Bugs and feature requests:** Open an issue in [GitHub Issues](https://github.com/scarowar/insomnia-run/issues) with reproduction steps and the action version or commit SHA.
- **Security vulnerabilities:** Do not open a public issue. Follow [SECURITY.md](SECURITY.md) to submit a private security advisory.
- **Usage documentation:** See the [documentation site](https://scarowar.github.io/insomnia-run/) and [troubleshooting guide](docs/troubleshooting.md).
