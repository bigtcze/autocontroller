# Definition of done

An Issue is the unit of work. It is done only when all hold:

1. Every acceptance criterion of the Issue is implemented, or an explicit owner
   decision on the Issue removes it. Unimplemented gates are never claimed.
2. Behavior changes and bug fixes have risk-proportionate offline behavioral
   regression coverage (new or existing tests), judged against the acceptance
   criteria and expected behavior; negative and security cases are covered where
   relevant. No new tests are required where existing coverage suffices or for
   documentation/prompt wording alone. Proof that a test fails on old or broken
   code is not required.
3. Before the independent review (item 4) approves the exact committed tree, only focused checks run. After that approval,
   on that clean tree and before push, `bash scripts/check-syntax.sh` and one full `bash scripts/offline-tests.sh` (or
   `mise run ci`) pass with reported real output (`.agents/TEST_STRATEGY.md`, "Commands").
4. An independent review (`oracle` subagent) assessed the real diff against the
   acceptance criteria and these contracts, including unnecessary complexity,
   duplication and test relevance; avoidable overengineering introduced by the
   PR is a blocking finding, and blocking findings are fixed.
5. One PR containing `Closes #<n>`; the `required` check is green on the exact
   head SHA; the PR is ready (not draft) only after review.
6. After merge, the `required.yml` push run on the exact merge commit is green.
7. README/docs/contracts are updated for user-visible or contract changes;
   compatibility obligations are preserved or migrated. An intentional change to
   the Overview includes its reviewed, refreshed README screenshots
   (`docs/images`) in the same PR; see `docs/DEVELOPMENT.md`, "README screenshots".
8. An engineering Issue authorizes its engineering work only, not a release,
   release scheduling or version selection. Releases, tags and deployments are
   made only by the controller's release coordination or by the owner, never by
   the coding agent (see `RELEASE_QUALITY.md`).
