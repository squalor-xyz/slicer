# Releasing

`squalor-slicer` on PyPI is a wrapper around the
[slicer-go](https://github.com/squalor-xyz/slicer-go) binary, and takes its version.
A version tag `vX.Y.Z` on `main` publishes the binaries of the slicer-go release
`vX.Y.Z`, so publish that release first, with its archives and `SHA256SUMS` attached.

`.github/workflows/publish.yml` runs the tests, refuses a tag that is not `vX.Y.Z`,
downloads the slicer-go release (and fails if there is none), checks every archive
against `SHA256SUMS`, builds one wheel per platform with `packaging/build_wheels.py`,
checks that the installed Linux wheel reports the version, and uploads the wheels.
There is no source distribution: on a platform without a wheel, pip keeps to the last
version that has one, 1.24.0.

After publishing succeeds, it creates a GitHub Release using the version's dated
changelog section. The release job uses GitHub's automatic token; no local GitHub
CLI authentication is needed. A failed release job can be rerun without republishing
the package, and an existing GitHub Release is left unchanged.
There is no API token, and slicer-go needs none to this repository. Later releases
reuse the same publisher.

Pushing the tag is a separate step. Do it from the commit the release should be,
after the GitHub environment below exists.

## First publish

The PyPI account and the trusted publisher are configured. The publisher is:

- PyPI project name: `squalor-slicer`
- Owner: `squalor-xyz`
- Repository: `slicer`
- Workflow: `publish.yml`
- Environment: `pypi`

The GitHub environment must be named exactly `pypi` and must hold no secrets.
Create it under the repository's Settings → Environments if it is missing. A
blank environment name on the publisher, or any other name, does not match the
workflow.

## Checklist

From a clean `main`, with full git history (`slicer verify` reads it):

```sh
python3 -m unittest discover -s tests -t tests
PYTHONPATH=src python3 -m slicer check
PYTHONPATH=src python3 -m slicer verify
```

Move the `[Unreleased]` notes in `CHANGELOG.md` into a section for the version
you are releasing, and leave `[Unreleased]` empty.

Leave `__version__` in `src/slicer/__init__.py` alone: it is the version of the Python
implementation, which slicer-go's parity checks pin, and it does not set the released
version.

Commit. Then tag and push the tag for the slicer-go version you are releasing:

```sh
git tag vX.Y.Z
git push origin vX.Y.Z
```

Watch the Publish workflow, including its GitHub Release job. When it is green, the package is at
<https://pypi.org/project/squalor-slicer/>. `pip install squalor-slicer` then
`slicer --version` should print that version. A version number cannot be
uploaded again.
