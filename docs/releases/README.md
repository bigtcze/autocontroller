# Release evidence

Feature and initial releases need `docs/releases/<tag>.evidence.json` at the tag
commit. Patch releases need no evidence. Release notes may also live in
`docs/releases/<tag>.md`.

## Ownership

- One file per feature or initial release, at `docs/releases/<tag>.evidence.json`.
- The owner writes and commits it after a successful `vm-lifecycle.yml` run on the
  exact candidate commit.
- Agents must never create, edit or fabricate this file.

## Schema 2

Exactly these top-level keys, and no others:

| Field | Rule |
| --- | --- |
| `schema` | the integer `2` |
| `tag` | the release tag, for example `v1.1.0` |
| `candidate_sha` | the 40-character lowercase hex commit whose tests and VM run were evaluated |
| `vm_lifecycle_run` | a positive integer GitHub Actions run id of `.github/workflows/vm-lifecycle.yml` |

Shape only. The values below are placeholders, not a valid record:

```json
{
  "schema": 2,
  "tag": "v1.1.0",
  "candidate_sha": "<40 hex characters>",
  "vm_lifecycle_run": 1
}
```

Schema change: schema 1 is removed together with its `live_acceptance` reports, per
#22. A schema 1 file, and any file containing `live_acceptance`, is rejected.

## What the release workflow checks

- The file exists at the tag commit, is valid JSON and matches the schema above.
- `candidate_sha` is an ancestor of the tag commit. Every change between them is under `docs/releases/`.
- `vm_lifecycle_run` is a completed, successful run of `.github/workflows/vm-lifecycle.yml` whose `head_sha` equals `candidate_sha`.
- The jobs `vm (debian-12)`, `vm (debian-13)`, `vm (ubuntu-24.04)` and `vm (ubuntu-26.04)` each succeeded in that run.

## Limits

- The schema check is structural. It does not read any report, and it does not prove the owner's approval.
- The VM run result is verified through the GitHub API (run and job conclusions), not from a file in this repository.
- Changing the schema is an owner-authorized change to `release_policy.py`.
