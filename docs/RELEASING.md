# Releasing the Python SDK

## Candidate checks

1. Update the project version, changelog and migration notes. Confirm supported Python versions and public API compatibility with the related SDKs.
2. Run `python -m pip install '.[dev]'`, `python -m ruff check .`, `python scripts/check_code_size.py`, `python -m mypy cloud_idaas/core` and `python -m pytest --cov=cloud_idaas.core --cov-branch --cov-fail-under=80`.
3. Build from a clean checkout with `python -m build` and run `python -m twine check --strict dist/*`. Run `python scripts/check_distributions.py dist` to verify the public file inventory, required documents and selected sensitive content patterns. Review new files and endpoint examples separately. Confirm that the wheel contains only `cloud_idaas/` and package metadata, with no `docs/`, `samples/` or development namespaces. Install it into a clean environment and import it outside the source directory. Check its installed version and automatic User-Agent.
4. Test related authentication plugins and consumer SDKs against the candidate wheels. Pass the candidate wheel paths together to `python -m pip install` in a fresh environment, then run `pip check` and their test suites. Do not substitute one component's version for another.
5. Confirm that source distributions contain the license, contribution/security instructions and migration notes and contain no credentials, local environment files, private endpoints or internal-only documentation.

## Dependency resolution

Core keeps a development lockfile for its published third-party dependencies. After changing development dependencies, run `uv lock` and `uv lock --check`.

The plugin and PAM library repositories declare their requirements in `pyproject.toml` and do not commit local `uv.lock` files. Generate a fresh local environment instead of using a stale frozen lock. Until a required Core candidate is published, install its wheel explicitly for integration tests. Consumer applications maintain their own deployment locks.

## GitHub and PyPI

Configure the PyPI trusted publisher for the repository's `publish.yml` workflow and `pypi` environment. Configure environment reviewers and restrict publishing to release tags in GitHub settings; these protections are not defined by workflow YAML alone.

Sync the reviewed source to the public repository without importing private history. Review the public diff and record the internal candidate and corresponding public commit in the release record. Build from that public commit and tag it only after it lands on the default branch. Use `v<project.version>`. A tag/version mismatch stops publication. The release workflow runs the shared CI checks on Python 3.9–3.14, builds and validates distributions, installs the wheel in isolation, then publishes those checked artifacts through OIDC. Never store a PyPI token in source files.

Publish Core before plugins or consumer packages that raise its minimum version. Verify the published Core can be resolved from PyPI before publishing those dependents. Verify each published wheel's version, import, dependency resolution and User-Agent in a fresh environment.

## Failed or defective releases

If publication fails, inspect the failed job and PyPI's actual files before retrying. To retry an existing version, run the publish workflow with its existing release tag. The workflow tests and builds the commit selected by that tag. Do not force-move a released tag or rebuild and overwrite an existing version. If a defective package was published, yank it when appropriate, prepare a new version and repeat candidate checks; assess dependents before changing their constraints.
