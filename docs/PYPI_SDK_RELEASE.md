# Python SDK distribution and PyPI release

## Distribution-name gate

The repository currently declares `modelguard` in `pyproject.toml`. That name is
already registered on PyPI by an unrelated project. Do not attempt to publish this
distribution under `modelguard`, and do not assume a near-match is available.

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

From a clean checkout and a supported Python environment:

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

The existing import package remains `modelguard`; the distribution name must be
resolved separately before publication.
