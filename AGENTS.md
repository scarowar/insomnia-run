# AGENTS.md

Instructions for AI coding agents working in `scarowar/insomnia-run`.

## Toolchain

- Use Python 3.12 and `uv 0.13.1` for local development. CI tests Python 3.10 through 3.15.
- Install locked dependencies without modifying `uv.lock`:

```sh
uv sync --frozen --dev --no-build --no-install-project
uv pip install --no-deps --editable .
```

## Required Verification Before Pushing

Run these checks fresh and confirm exit code 0 before opening or updating a pull request:

```sh
uv lock --check
uv run --frozen --no-sync --no-build pytest -q --cov=insomnia_run --cov=scripts --cov-fail-under=95
uv run --frozen --no-sync --no-build ruff check src/ tests/ scripts/ benchmarks/
uv run --frozen --no-sync --no-build ruff format --check src/ tests/ scripts/ benchmarks/
uv run --frozen --no-sync --no-build mypy src/insomnia_run scripts benchmarks --ignore-missing-imports
uv run --frozen --no-sync --no-build mypy --python-version 3.10 src/insomnia_run --ignore-missing-imports
uv run --frozen --no-sync --no-build zensical build --strict
uv run --frozen --no-sync --no-build bandit -r src/insomnia_run scripts
uv run --frozen --no-sync --no-build zizmor --offline .
uv run --frozen --no-sync --no-build pre-commit run actionlint --all-files
```

## Security and Workflow Invariants

- Never weaken credential redaction in `src/insomnia_run/privacy.py` (including `len(value) >= 8` for environment values tested in `tests/test_privacy.py`).
- Never use `pull_request_target` in `.github/workflows/`.
- Pin every third-party GitHub Action to a full 40-character commit SHA with a version comment.
- Start non-container workflow jobs with `step-security/harden-runner`, set `timeout-minutes <= 25`, declare explicit top-level `permissions`, and set `persist-credentials: false` on `actions/checkout`.
- Never interpolate `${{ ... }}` expressions directly inside shell `run:` blocks; pass values through `env:`.
- Keep changes small, focused, and covered by regression tests.

## Commits

- Sign commits with both GPG and DCO (`git commit -S -s`). Never pass `--no-gpg-sign`.
- Use an imperative subject line of at most 72 characters with a prefix (`fix:`, `feat:`, `docs:`, `test:`, `ci:`, `chore:`, `refactor:`).
- Leave a blank line and include a body wrapped at 80 characters or fewer (enforced by `gitlint`).
- Follow the AI contribution disclosure policy in `CONTRIBUTING.md`.
