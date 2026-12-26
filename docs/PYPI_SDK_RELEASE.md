# Python SDK distribution and PyPI release

## Distribution-name gate

The repository currently declares `modelguard` in `pyproject.toml`. Verify the exact normalized name against the live PyPI project API and intended publisher account before any release; do not assume that the distribution name is available or that a similarly named project is related.

Before changing the project metadata:

1. Select a distinct distribution name that clearly identifies this SDK as the
   ModelGuard platform's integration client.
2. Check the exact normalized name against the live PyPI project API and confirm it
   can be registered by the intended publisher account.
3. Check close variants and import-package collisions to reduce user confusion.
4. Record the approved distribution name, import name, repository URL and maintainer
   account in the release decision before making a metadata change.

The distribution name and Python import package name do not have to match. Keep the
import API stable if the distribution name changes.

## Build qualification

From a clean checkout and a supported Python environment (Python 3.12 and newer; CI currently targets 3.12–3.14):

```sh
python -m pip install --upgrade build twine
python -m build
python -m twine check dist/*
python -m pip install --no-deps --target /tmp/modelguard-sdk-check dist/*.whl
PYTHONPATH=/tmp/modelguard-sdk-check python -c "import modelguard; print('SDK import OK')"
```

Also install the wheel in a fresh virtual environment outside the repository and run
an integration smoke test against a clean self-hosted API. Verify that the sdist
contains the source modules, license, README and typing metadata, and excludes
credentials, local databases, caches and test artifacts.

## Publication

Use PyPI Trusted Publishing from GitHub Actions rather than a long-lived upload token.
Configure the exact repository, workflow filename and release environment in the
intended PyPI project settings. Test the complete workflow against TestPyPI first,
then publish the same verified artifacts to PyPI from a protected release tag.

Never publish from an unreviewed branch or from an unverified build. Verify the uploaded
wheel and sdist hashes, install the published distribution in a clean environment,
and confirm that its metadata points to the official ModelGuard repository and docs.

## Current status

- [ ] Choose and verify an available distribution name.
- [ ] Update `pyproject.toml`, package metadata and installation docs consistently.
- [ ] Commit a lockfile for the SDK's release/build tooling where applicable.
- [ ] Configure TestPyPI and production PyPI Trusted Publishing.
- [ ] Run the complete release build and clean-install smoke tests.
- [ ] Publish only after the platform release gates are satisfied.

The existing import package remains `modelguard`; verify the distribution name separately before publication. No package has been published as part of this integration.
