# Releasing VerityGate

A release identifies one source commit. The Git tag, GitHub Release, API version, dashboard package version and release notes should identify the same version. Container images published by the main workflow use the full commit SHA and a moving `latest` tag.

## Prepare the release commit

1. Choose an unused version using [Semantic Versioning](https://semver.org). Update `backend/app/__init__.py` and `frontend/package.json` together.
2. Move the relevant **Unreleased** items into a dated section in the [changelog](../CHANGELOG.md). Add `docs/RELEASE_NOTES_v<version>.md`, update the changelog comparison links and link the notes in the [documentation index](README.md).
3. From the repository root, set `release_tag` to the proposed tag and run `python3 scripts/check_release.py --tag "$release_tag"`. Review `git diff --cached --name-status` before committing.
4. Merge the reviewed changes. On GitHub, check the **push to main** run for that exact SHA. Confirm backend tests, frontend lint/build and image publication succeeded. Use that full SHA when tagging the release.

## Tag and publish

Set `release_sha` to the full main commit SHA verified above. With the new `release_tag` and `release_sha` set in the shell, create the annotated tag and push it:

```bash
git tag -a "${release_tag:?set the new tag}" "${release_sha:?set the tested commit}" -m "VerityGate $release_tag"
git push origin "refs/tags/$release_tag"
```

The tag workflow checks its name against both component versions and runs the test jobs. After that run succeeds, publish the GitHub Release using the notes from the tagged source:

```bash
git show "$release_tag:docs/RELEASE_NOTES_${release_tag}.md" |
  gh release create "$release_tag" --verify-tag \
    --title "VerityGate $release_tag" --notes-file -
```

Check the published release URL, source archives and associated commit. Link container images by the SHA for that commit. See the [v1.2.0 provenance notes](RELEASE_NOTES_v1.2.0.md) for a case where the successful image build used a later commit.
