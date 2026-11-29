<!-- Shared Workflows manages this release guide -->
# GitHub releases

The `github-release` part checks a signed tag and the passing `ci / verdict` for its exact commit. For a hosted build, it collects files from that commit or runs a package script. For a named kind with `local-build`, it verifies a draft of files built outside GitHub Actions. Use the fixed release caller and configure the kind in `.github/ci-config.yml`. See the [pipeline consumer kit](https://github.com/CrankyAnt/SharedWorkflows/tree/v1/actions/pipeline/consumer-kit#the-release-part).

## Prepare a local build

The owner enables [immutable releases](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases) and protects release tags against changes and deletion. The owner installs `crankyant-publication-checks` on this repository, accepts its `Administration: read` permission, and sets the repository variable `PUBLICATION_CHECKS_APP_CLIENT_ID` and secret `PUBLICATION_CHECKS_APP_PRIVATE_KEY`. Only workflows use the App key from repository secrets. The release workflow uses a short-lived installation token for this repository with `Administration: read` to check immutability. Agents stage and dispatch through the owner's login.

Configure `local-build` on a named kind and commit that configuration before signing the tag. Use a tracked notes file for the first release or whenever there is no eligible notes base. The usual `title`, `notes`, `notes-base`, `prerelease` and `latest` rules apply. The `local-build` kind publishes its draft on success, so leave `draft` at its default `false`.

```yaml
version: 1
parts:
  github-release:
    allowed-signers: .github/allowed_signers
    release-kinds:
      - name: preview
        tags: ["preview/*"]
        prerelease: true
        keep-releases: 3
        notes: docs/preview-notes.md
        local-build:
          files: [ExampleMod.zip]
          archives:
            ExampleMod.zip: [manifest.json, plugins/ExampleMod.dll]
          claims: [loads-in-game]
          verifier: ci/verify-release.sh
```

Use `files` to list the exact player asset names. Use ZIP for archives and list every regular file inside each one under `archives`. Archive paths use `/` and match case exactly. Leave directory entries out of the list. List only files meant to ship. Exclude test builds and game assemblies. Extra files and unsafe archive entries stop verification. The optional Bash `verifier` runs from the tagged checkout and receives the absolute path to the directory of submitted assets as its only argument. Use it for package checks that depend on the game's manifest, version fields or test-build markers. It runs without publication permissions or the App key. A failure stops publication.

Run the tests in [Repository instructions](#repository-instructions) for each declared claim. The maintainer signs the results for the submitted files. Maintainer observations and agent-run tests can support the statement. Reuse development results only when they cover the shipped payload, the actual files the game loaded, and the relevant game, loader, dependency and runtime inputs. When an input changes, rerun the tests for the claims it affects. Keep raw logs and other test material out of the draft. The workflow checks the signed claims and the package. The maintainer and agents run the game tests.

## Sign the submission

Use the configured SSH signing key to create an annotated tag with `git -c gpg.format=ssh tag -s`. For publication, the workflow reads `allowed-signers` and the file it names from the protected default branch. Add new public keys there before use. Remove a key from that policy to revoke it for publication. If the allowed signers file restricts namespaces, include `git` and the namespaces below for the appropriate keys.

Create `compatibility.intoto.json` with one [in-toto Statement v1](https://github.com/in-toto/attestation/blob/main/spec/v1/statement.md) and the [SCAI v0.3 predicate](https://github.com/in-toto/attestation/blob/main/spec/predicates/scai.md). Use one subject per player file and one `attribute` per configured claim. Set each `result` to `pass` only after the test passes. Use nonblank strings for the tested `game` and `loader` versions. Map each relevant dependency's name to the tested version in `dependencies` and use `{}` when there are none. Replace the example digest with the file's lowercase hexadecimal SHA-256 digest.

```json
{
  "_type": "https://in-toto.io/Statement/v1",
  "subject": [
    {
      "name": "ExampleMod.zip",
      "digest": {"sha256": "1111111111111111111111111111111111111111111111111111111111111111"}
    }
  ],
  "predicateType": "https://in-toto.io/attestation/scai/v0.3",
  "predicate": {
    "attributes": [
      {
        "attribute": "loads-in-game",
        "conditions": {"result": "pass", "game": "1.2.3", "loader": "4.5.6", "dependencies": {"ExampleLibrary": "2.0.0"}}
      }
    ]
  }
}
```

Sign the statement's exact bytes in the compatibility namespace using an authorized SSH key. `ssh-keygen` writes `compatibility.intoto.json.sig` beside the statement. In the commands below, `$key` is the path to the signing key configured for Git. A public-key path also works if `ssh-agent` has its matching key loaded. See the [OpenSSH signing commands](https://man.openbsd.org/ssh-keygen#-Y).

```bash
ssh-keygen -Y sign -f "$key" -n shared-workflows/compatibility compatibility.intoto.json
```

Create `release-record.json` with the repository's `owner/name`, the configured kind name, the exact annotated tag object from `git rev-parse "refs/tags/$tag"`, and its commit from `git rev-parse "refs/tags/$tag^{commit}"`. Use lowercase hexadecimal SHA-256 digests for each player file, the evidence statement and its signature. `redistribution: true` authorizes publication and states that the files in this submission may be redistributed. The signer must make that decision before signing.

```json
{
  "repository": "Owner/ExampleMod",
  "kind": "preview",
  "tag-object": "1111111111111111111111111111111111111111",
  "commit": "2222222222222222222222222222222222222222",
  "player-files": {"ExampleMod.zip": "1111111111111111111111111111111111111111111111111111111111111111"},
  "evidence": {
    "compatibility.intoto.json": "2222222222222222222222222222222222222222222222222222222222222222",
    "compatibility.intoto.json.sig": "3333333333333333333333333333333333333333333333333333333333333333"
  },
  "redistribution": true
}
```

Sign the exact release record bytes with the same key as the tag. The command writes `release-record.json.sig`. Keep both JSON files unchanged after signing.

```bash
ssh-keygen -Y sign -f "$key" -n shared-workflows/release-record release-record.json
```

## Stage the draft and dispatch

1. Push the signed tag and confirm that its commit has a completed, passing `ci / verdict`. A tag push for a `local-build` kind leaves the draft unpublished.
2. Stage one GitHub draft for the existing tag. Upload the declared player files, `release-record.json`, `release-record.json.sig`, `compatibility.intoto.json` and `compatibility.intoto.json.sig`. GitHub must retain the exact asset names. The workflow supplies `verification.json`.
3. From the protected default branch, run the fixed release caller by hand with its `tag` input set to the existing tag. For a default branch named `main`, use `gh workflow run release.yml --ref main -f tag="$tag"`.
4. Leave the draft and its assets untouched after dispatch. Keep the tag protected and immutability enabled until the outcome is settled. Only the release workflow writes to the draft and its assets during that time.
5. Read the run summary. If the run was interrupted or its outcome is unclear, rerun for the same tag while the draft and tag stay untouched. The workflow reads GitHub state before resuming and reports any conflict. If a check failed before publication and the draft needs correction, wait for the final outcome before editing it. Recompute digests and sign the updated records if the submitted bytes change.

The workflow checks the tag, draft and complete asset set just before publishing. It reads the release back from GitHub and compares the immutable release with the approved asset names and digests. If the read-back differs, check the discrepancy in the failed run. That run leaves older releases available.

## Verify a published release

GitHub's attestation covers the tag, commit and all release assets, including `verification.json`. This hosted record identifies the successful `ci / verdict` and its run, the revision of the signer policy and the digests that the workflow checked. The release notes describe the hosted checks and the signed compatibility claims. Verify the attestation with `gh release verify "$tag"` and verify each downloaded asset with `gh release verify-asset "$tag" <file>`. See the [GitHub CLI release verification commands](https://cli.github.com/manual/gh_release_verify) and [asset verification commands](https://cli.github.com/manual/gh_release_verify-asset).

To verify the two SSH signatures after a key rotation or revocation, get the allowed signers file with `git show <revision>:<path>` using `signer-policy.revision` and `signer-policy.path` from `verification.json`. Verify the annotated tag with Git against that file. Use the indicated namespaces for the records. Compare the tag object, commit and SHA-256 digests with the release record and the evidence statement. Keep old policy revisions and public keys reachable so players can perform those checks for retained releases.

Sync maintains this guide through the next heading. Under that heading, map each claim to the test steps and expected results for this game. Explain what to record during development tests and how to identify which claims to retest after a game, loader or dependency update. Document any other distribution channels there. GitHub publication can proceed independently of them.

## Repository instructions
