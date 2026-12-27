# Release Policy

netbox-ops uses GitHub Flow: integrate changes through PRs to `main` and publish stable versions explicitly from that branch. The integrated source may be ahead of the latest published release.

## Versioning

Use Semantic Versioning (`MAJOR.MINOR.PATCH`) and tags such as `v0.5.0`.

- **PATCH**: compatible bug fixes.
- **MINOR**: new features; during `0.x`, also use a minor bump for breaking changes and explain them.
- **MAJOR**: breaking changes after reaching `1.0`.

The tag, `netbox_ops/__init__.py` version, README source-version marker, and release notes must agree. The latest published stable release remains the distribution reference until a new release is explicitly published.

## Publish a release

1. Make sure the intended changes are integrated into `main`, all release blockers are resolved, and applicable PR and integrated CI passes. Freeze integration while validating and publishing the release candidate.
2. Update `netbox_ops/__init__.py`, current-version documentation, and `CHANGELOG.md` in a PR to `main` if needed. Record the exact integrated candidate commit. The upgrade VM suites also run on integrated pushes that change their definitions, the package version or CI routing policy; version and routing policy changes trigger both.
3. Open **Actions → Build Release → Run workflow**, select `main`, and enter the planned stable tag (for example, `v0.6.0`). Leave **Publish after validation** unchecked to build and inspect a candidate without publishing.
4. Before publication, verify successful runs of **VM E2E - NetBox upgrades** and **VM integration - netbox-ops self-upgrade**, covering every required job, including controlled failures and recovery. Reuse passing PR, push, scheduled or manual runs with the required coverage. Record the candidate commit, tested checkout commit or tree and run links for each suite. Evidence applies when the tested tree is identical or differs only in documentation such as Markdown and release notes that the suite does not use as test inputs. Review the full diff and record why any differences leave the suite applicable. If code, packaging inputs other than release notes, workflow definitions, fixtures or other test inputs changed, or coverage or provenance is uncertain, run the affected suite on the exact candidate. The Build Release validation still covers the exact candidate, including its release notes and generated assets.
5. When ready to publish, run **Build Release** again on `main` with **Publish after validation** checked. The required CI tests and candidate validation must pass on the selected commit first. The publication job uses the artifacts from that run, creates the annotated tag and a draft GitHub Release, uploads the archive, SHA-256 and compatibility manifest, verifies their digests, and publishes the draft. The generated release notes become the release description.
6. Check the workflow result and the published release. Published release-pair testing is tracked in #132.

The workflow does not publish automatically on a merge. Publication runs are serialized across versions. If publication is interrupted, rerun it with the same tag and unchanged `main` commit: a matching annotated tag and draft can be reused, and only missing assets are uploaded. An already published matching release is verified without modification.

If a tag points to another commit, an existing asset differs, a release is incomplete but already public, or the release notes differ, the workflow stops without replacing anything. Review the conflict manually. GitHub may leave an incomplete upload entry after a server error; inspect it before retrying. If `main` has advanced, do not move the tag or rebuild an existing release from different code.

The job uses the repository's GitHub Actions token with contents-write permission only for publication. Repository rules must permit that token to create release tags. If the rules block it, publication fails rather than bypassing them.

## Build a candidate locally

Use Python 3.12 or newer, Git, tar and gzip:

```bash
bash scripts/build-release.sh
python3 scripts/release-candidate.py validate dist/netbox-ops-vX.Y.Z.tar.gz vX.Y.Z
```

The build reads the version, changelog and compatibility requirements from the
committed package. It rejects version mismatches, missing release notes, unsafe
archive entries and non-executable installer scripts. The compatibility policy
is committed in `netbox_ops/release_requirements.json`; review it whenever the
supported environment or mandatory upgrade path changes. The manifest is
encoded and validated with the self-upgrade consumer's schema.

For a tagged revision containing the release requirements file, the same
builder accepts the existing tag as its argument. Historical packages without
the compatibility policy cannot be rebuilt with the new validator; their
original published assets remain unchanged.

The pre-release self-upgrade VM tests use the official builder to produce
unpublished fixture candidates without creating tags or publishing releases.
The NetBox upgrade suite uses real upstream releases on disposable Ubuntu
24.04 overlays. PostgreSQL integration on Ubuntu 22.04 and Rocky Linux 9 is
separate evidence, not full upgrade validation on those platforms. The first
manual upgrade from v0.5.0 is described in [self-upgrade recovery](SELF_UPGRADE_RECOVERY.md).
Testing a pair of actual published self-upgrade-capable releases remains #132.

Before releasing changes to restore, upgrade, installation, or other destructive operations, validate the affected paths in a disposable environment. Where RHEL/Debian behavior differs, test the relevant platform. State known limitations openly; defer a stable release if a critical safety path has not been validated.

## Hotfixes

For an urgent bug in a released version:

1. Review the differences between the latest published tag and `main`. If all integrated changes are suitable for the intended release, create a short-lived branch from `main`, fix the issue, and update the version and changelog as appropriate.
2. Open a PR to `main`, run relevant tests, and merge.
3. Follow the normal release gates and publish a new version only when all included changes are ready.

If an urgent patch must exclude unreleased changes already integrated into `main`, the current publication workflow does not support a separate maintenance branch. Do not publish those changes as a patch or move an existing tag. Stop and agree on a separately reviewed maintenance-release procedure before proceeding.

If a release causes problems, stop deployment and prepare a corrective patch. Do not assume reverting code also reverses database or backup changes.

## GitHub settings

Protect `main` by requiring PRs and passing CI, prohibiting force pushes and deletion, and permitting squash merges for normal changes. Keep review requirements practical for a solo-maintained project. Squash merge in-scope PRs after applicable CI, review and branch protection requirements are satisfied. The maintainer must expressly authorize release publication. Branch protection must be configured in GitHub settings; this document does not enable it.
