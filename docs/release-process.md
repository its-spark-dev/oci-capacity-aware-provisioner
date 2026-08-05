# Release process

## Versioning

`pyproject.toml`'s `project.version` is the single source of truth. Nothing else
hard-codes a version:

- `oci_capacity_provisioner.__version__` reads the installed distribution
  metadata via `importlib.metadata`.
- `oci-capacity-provisioner version` prints that.
- CI asserts the two agree, and the release workflow asserts the git tag agrees
  with both.

Semantic versioning. Before 1.0.0, minor versions may change behaviour; the
CHANGELOG says when they do.

**A guardrail ceiling changing is always at least a minor release**, and always
gets its own CHANGELOG entry under a heading that names the number. Someone
relying on the old ceiling deserves to find out from the release notes rather
than from a bill.

## Cutting a release

### 1. Confirm the tree is clean and current

```bash
git switch main && git pull
git status --porcelain     # must be empty
```

### 2. Update the version

```bash
# pyproject.toml
version = "0.2.0"
```

### 3. Update the CHANGELOG

Move everything under `## [Unreleased]` into a new dated section, and add the
comparison links at the bottom.

```markdown
## [0.2.0] - 2026-05-01

### Added
- ...
```

### 4. Write the release note

`docs/releases/vX.Y.Z.md`, following the structure of
[v0.1.0](releases/v0.1.0.md): Summary, Highlights, Safety guardrails,
Installation, Quick start, Supported platforms, Known limitations, Security
notes, Upgrade notes, Full changelog link.

The GitHub Release body must be consistent with this file.

### 5. Verify everything, for real

```bash
make check           # lint, types, unit tests, simulated e2e, build
make verify-install  # the built wheel, in a clean throwaway venv
make scan            # secrets and attribution
make demo            # the full flow, simulated
```

Then confirm the version is coherent everywhere:

```bash
grep '^version' pyproject.toml
.venv/bin/oci-capacity-provisioner version
head -20 CHANGELOG.md
```

If a real tenancy is available, also run the read-only integration suite:

```bash
OCI_CAPACITY_RUN_INTEGRATION=1 make integration
```

### 6. Commit and open a pull request

```bash
git switch -c release/v0.2.0
git add pyproject.toml CHANGELOG.md docs/releases/v0.2.0.md
git commit -m "chore: prepare v0.2.0 release"
git push -u origin release/v0.2.0
gh pr create --fill
```

Wait for CI. Merge.

### 7. Tag

```bash
git switch main && git pull

git tag -a v0.2.0 -m "OCI Capacity-Aware Provisioner v0.2.0"
git push origin v0.2.0
```

Annotated tags only. Never force-push a tag: if a tag is wrong, delete it, fix
the problem, and cut the next patch version.

### 8. Publish the GitHub Release

The tag push triggers `.github/workflows/release.yml`, which re-runs the full
check suite, builds the wheel and sdist, verifies the wheel installs into a
clean environment, and generates `SHA256SUMS.txt`.

```bash
gh release create v0.2.0 \
    --title "OCI Capacity-Aware Provisioner v0.2.0" \
    --notes-file docs/releases/v0.2.0.md
```

The workflow then attaches the artifacts. If the release did not exist when the
workflow ran, re-run it from the Actions tab, or upload manually:

```bash
gh release upload v0.2.0 dist/*
```

### 9. Verify the published release

```bash
gh release view v0.2.0

# Install exactly what a user would get
python3.12 -m venv /tmp/release-check
/tmp/release-check/bin/pip install \
    "git+https://github.com/its-spark-dev/oci-capacity-aware-provisioner@v0.2.0"
/tmp/release-check/bin/oci-capacity-provisioner version
rm -rf /tmp/release-check
```

## PyPI

**0.1.0 is not published to PyPI**, and the release workflow has no publish step
and no PyPI token. Installing from a git tag or a downloaded wheel is the
supported path.

Publishing later would mean claiming the distribution name, enabling Trusted
Publishing (OIDC, no long-lived token), adding a `publish` job gated on the
release being non-draft, and announcing it in the release notes. Nothing in the
current setup blocks that.

## Release checklist

- [ ] `main` is clean and up to date
- [ ] `pyproject.toml` version bumped
- [ ] `CHANGELOG.md` has a dated section and updated comparison links
- [ ] `docs/releases/vX.Y.Z.md` written
- [ ] Any guardrail change is called out explicitly in both
- [ ] `make check` passes
- [ ] `make verify-install` passes
- [ ] `make scan` passes
- [ ] `make demo` runs cleanly
- [ ] `oci-capacity-provisioner version` matches `pyproject.toml`
- [ ] Release PR merged, CI green on `main`
- [ ] Annotated tag `vX.Y.Z` created and pushed
- [ ] GitHub Release published with the release note as its body
- [ ] Wheel, sdist, and `SHA256SUMS.txt` attached
- [ ] A clean install from the tag works

## If a release is broken

Do not delete or move a published tag — someone may already have installed from
it.

1. Fix the problem on `main`.
2. Cut the next patch version.
3. Mark the broken release as a pre-release in the GitHub UI and add a note at
   the top of its body pointing at the fixed version.
