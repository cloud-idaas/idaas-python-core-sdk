# Contributing

Use Python 3.9 or later. Install development dependencies with
`python -m pip install -e '.[dev]'`; `uv sync --extra dev` is also supported
with the development lockfile. Activate that environment before running checks.

Before opening a pull request, run:

```sh
python -m ruff check .
python scripts/check_code_size.py
python -m mypy cloud_idaas/core
python -m pytest --cov=cloud_idaas.core --cov-branch --cov-fail-under=80
python -m build
python -m twine check --strict dist/*
python scripts/check_distributions.py dist
```

Keep tests offline, using fake credentials and controlled clocks/transports.
Include a regression test for behavior changes and check related SDK contracts.
Public APIs need type annotations and concise docstrings; update migration notes
and the changelog when callers are affected. Do not commit tokens, keys, local
configuration, internal endpoints or unredacted logs.

Describe the problem, resulting behavior and validation in the pull request.
Report vulnerabilities privately following [SECURITY.md](SECURITY.md).
Maintainers follow [the release checklist](docs/RELEASING.md) for publication.
