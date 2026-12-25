"""Release facts of one project: the baseline release, unreleased PRs and their attribution."""
from __future__ import annotations

import time
from datetime import datetime, timezone

import release_policy as releases
import controller_base
import controller_github

# The decision prompt carries at most this many unreleased rows; counts and the gate use every row.
RELEASE_FACTS_ROW_LIMIT = 100

# Without a coordinator, the baseline release, its tag target and the merged-PR search are reused for at most this long.
# The search result is rechecked then, so delayed search indexing is still caught.
RELEASE_RECHECK_SECONDS = 1800


class ReleaseFacts:
    """Reads and caches what is unreleased since the latest published release."""

    def __init__(self,state):
        self.state=state

    def release_facts(self, baseline: dict | None, baseline_sha: str | None, main: str, *,
                      fresh: bool = False, state: dict | None = None, idle: bool = False) -> dict | None:
        """Compact, stable facts for the decision. None (plus a notice) when GitHub data is incomplete.

        Fails closed: a truncated PR search, an unreadable comparison, or more than 100 unreleased
        PRs (the gate needs every row to judge Renovate-only scope) yields no facts at all.

        Cache: one merged-PR search per pass. The stored facts are reused only when the baseline, its SHA, its
        publish time, main, the search total and the sorted PR numbers are all unchanged, so a PR that appears
        in the index later always changes the key. Only the per-PR data is cached (by number), and advisory
        verdicts are always looked up again from the advisory IDs named in Renovate PRs.

        `fresh=True` (before coordinator creation or publishing) bypasses both caches: every PR is read again
        and the snapshot is replaced.
        """
        tag = baseline.get("tag_name") if baseline else None
        published_at = baseline.get("published_at") if baseline else None
        try:
            total, numbers = self.merged_search(baseline, main, idle=idle and not fresh)
        except controller_base.GitHubRateLimited:
            raise
        except (ValueError, controller_base.ControllerError) as exc:
            self.state.notice("release-facts", f"release facts unavailable; no release decision ({exc})")
            return None
        pre_key = {"baseline": tag, "baseline_sha": baseline_sha, "main": main, "published_at": published_at,
                   "search_total": total, "numbers": numbers}
        cached = self.load_facts_snapshot()
        cached_facts = cached.get("facts") if isinstance(cached.get("facts"), dict) else {}
        if cached and cached.get("pre_key") == pre_key and not fresh:
            ids = cached.get("advisory_ids") if isinstance(cached.get("advisory_ids"), list) else None
            try:
                advisories = releases.verified_high_severity(ids, controller_github.gh_json) if ids is not None else None
            except controller_base.GitHubRateLimited:
                raise
            except (ValueError, controller_base.ControllerError) as exc:
                self.state.notice("release-facts", f"release facts unavailable; no release decision ({exc})")
                return None
            if advisories is not None:
                facts = dict(cached_facts, security=advisories)
                return self.with_attribution_flag(self.with_maintenance_flag(facts, baseline), baseline, main, state)
        try:
            prs = self.fetch_unreleased_prs(published_at, numbers, fresh=fresh)
            ahead = 0
            if tag:
                data = controller_github.gh_json("api", f"repos/{self.state.repo}/compare/{tag}...{main}")
                ahead = data.get("ahead_by") if isinstance(data, dict) else None
                if isinstance(ahead, bool) or not isinstance(ahead, int):
                    raise ValueError("commit comparison unavailable")
            # Advisory IDs come from Renovate PR bodies only; the verdict is looked up on every pass.
            ids = sorted({ident for p in prs if releases.renovate_pr(p, self.state.repo)
                          for ident in releases.security_advisory_ids(p.get("body") or "")})
            advisories = releases.verified_high_severity(ids, controller_github.gh_json)
        except controller_base.GitHubRateLimited:
            raise
        except (ValueError, controller_base.ControllerError) as exc:
            self.state.notice("release-facts", f"release facts unavailable; no release decision ({exc})")
            return None
        # Every row decides the Renovate-only scope and the counts; only the first 100 rows reach the AI.
        rows = [{"n": int(p["number"]), "title": str(p.get("title") or "")[:200],
                 "renovate": releases.renovate_pr(p, self.state.repo)} for p in prs]
        renovate_count = sum(1 for row in rows if row["renovate"])
        facts = {"baseline": tag, "baseline_sha": baseline_sha, "main": main,
                 "commits_ahead": ahead, "unreleased": rows[:RELEASE_FACTS_ROW_LIMIT],
                 "unreleased_total": len(rows), "non_renovate_total": len(rows) - renovate_count,
                 "renovate_count": renovate_count, "maintenance_eligible": False,
                 # Always False by design: one coordinator slot, and a pending FEATURE coordinator absorbs new scope by requalification, never by a second release.
                 "unfinished_work": 0, "pending_feature": False,
                 "security": advisories}
        self.save_facts_snapshot({"pre_key": pre_key, "facts": dict(facts), "advisory_ids": ids})
        return self.with_attribution_flag(self.with_maintenance_flag(facts, baseline), baseline, main, state)

    def merged_search(self, baseline: dict | None, main: str, *, idle: bool) -> tuple[int, list[int]]:
        """Merged-PR search since the baseline. An idle pass reuses a stored result for RELEASE_RECHECK_SECONDS.

        Only the idle path may reuse it, and only for the same baseline tag. The result is stored with the
        baseline cache, so a later search (after the window) sees any PR the index has added in the meantime.
        """
        tag = baseline.get("tag_name") if baseline else None
        cache = self.load_facts_snapshot().get("baseline_cache")
        # A moved main always searches again: the unreleased set is what a new commit can change.
        if idle and isinstance(cache, dict) and cache.get("tag") == tag and cache.get("search_main") == main \
                and time.time() - float(cache.get("search_at", 0) or 0) < RELEASE_RECHECK_SECONDS \
                and isinstance(cache.get("search_numbers"), list) and isinstance(cache.get("search_total"), int):
            return cache["search_total"], [int(n) for n in cache["search_numbers"]]
        total, numbers = releases.merged_pr_numbers(self.state.repo, self.state.base_branch,
                                                    baseline.get("published_at") if baseline else None, controller_github.gh_json)
        if isinstance(cache, dict) and cache.get("tag") == tag:
            cache.update(search_at=time.time(), search_main=main, search_total=total, search_numbers=numbers)
            self._write_facts({**self.load_facts_snapshot(), "baseline_cache": cache})
        return total, numbers

    def attribution_rows(self, baseline: dict) -> list[dict]:
        """Unreleased merged PRs since the baseline as the attribution check needs them: {"n", "renovate"}.

        Fresh reads only. Raises ValueError or ControllerError on any unreadable answer.
        """
        total, numbers = releases.merged_pr_numbers(self.state.repo, self.state.base_branch, baseline.get("published_at"), controller_github.gh_json)
        prs = self.fetch_unreleased_prs(baseline.get("published_at"), numbers, fresh=True)
        return [{"n": int(p["number"]), "renovate": releases.renovate_pr(p, self.state.repo)} for p in prs]

    def technical_commit_attribution(self, baseline: dict, sha: str) -> tuple[str | None, list[str]]:
        """(reason, unattributed). Reason is None when every commit from the baseline to `sha` is a verified
        unreleased Renovate PR. `unattributed` lists the SHAs with no verified Renovate PR, and is non-empty only
        for a definitive answer: a readable commit list in which some commit is not attributed. An unreadable or
        truncated answer is a refusal with `unattributed` empty, so it is never stored as a direct commit.

        Fresh reads only (no cache). Fails closed on every error.
        """
        try:
            rows = self.attribution_rows(baseline)
            shas = releases.compare_commit_shas(self.state.repo, baseline["tag_name"], sha, controller_github.gh_json)
            bad = releases.unattributed_commits(self.state.repo, self.state.base_branch, shas, rows, controller_github.gh_json)
        except controller_base.GitHubRateLimited:
            raise
        except (ValueError, controller_base.ControllerError) as exc:
            return f"commit attribution unavailable ({exc})", []
        if bad:
            return f"{len(bad)} commit(s) not attributable to a verified Renovate PR (first {bad[0][:12]})", bad
        return None, []

    def fetch_unreleased_prs(self, published_at: str | None, numbers: list[int], *, fresh: bool = False) -> list[dict]:
        """Unreleased merged PRs for `numbers`, with per-PR data cached by number (a merged PR does not change).

        A cached PR is re-checked for merge time and base; anything that no longer qualifies is dropped.
        `fresh=True` reads every PR again and does not use the cache.
        """
        cache = {} if fresh else self.load_pr_cache()
        current = {}
        for number in numbers:
            pr = cache.get(str(number)) if isinstance(cache.get(str(number)), dict) else None
            if pr is None:
                # A merged fork PR is read (never raises): it is simply not a verified Renovate PR.
                pr = controller_github.pr_data(self.state.repo, number, merged_fork_ok=True)
            current[str(number)] = releases.slim_pr(pr)
        # Only a changed mapping is written: an unchanged pass does not rewrite the file.
        if current != self.load_pr_cache():
            self.save_pr_cache(current)
        return releases.unreleased_prs(self.state.repo, self.state.base_branch, published_at, controller_github.gh_json,
                                       lambda repo, n: current[str(n)], numbers=numbers)

    def load_pr_cache(self) -> dict:
        state = self.state.db.load_cache(self.state.name, "pr")
        return state if isinstance(state, dict) else {}

    def save_pr_cache(self, cache: dict):
        with self.state.db.write() as tx:
            tx.set_cache(self.state.name, "pr", cache, at=time.time())

    def with_attribution_flag(self, facts: dict, baseline: dict | None, main: str, state: dict | None) -> dict:
        """Set `unattributed_commits` from the coordinator's persisted refusal for this baseline and main.

        Not cached: applied to every read, so the facts cache key does not change with it. True only while the
        stored refusal names the same baseline tag and a candidate that is still an ancestor of main (the caller
        drops it otherwise). When True, one synthetic non-Renovate row (`n` None) is added to `unreleased` and
        counted in `non_renovate_total`, so the AI sees the unattributed work as data and the gate refuses
        technical types on the usual Renovate-only rule. The decision key changes with the flag, so the AI is
        asked once and the answer is cached under that key.
        """
        coord = (state or {}).get("coordinator") if isinstance(state, dict) else None
        refusal = coord.get("attribution_refused") if isinstance(coord, dict) else None
        base_tag = baseline.get("tag_name") if baseline else None
        # Matches the main it was verified against: the refused candidate itself, or a later main it was confirmed
        # to be an ancestor of when the candidate moved (refusal_survives_move stores that main).
        flagged = bool(isinstance(refusal, dict) and refusal.get("baseline") == base_tag
                       and main in (refusal.get("candidate"), refusal.get("verified_main")))
        facts["unattributed_commits"] = flagged
        if flagged:
            unreleased = [dict(row) for row in facts.get("unreleased", []) if isinstance(row, dict)]
            unreleased.append({"n": None, "title": "commit(s) on main without a pull request", "renovate": False})
            facts["unreleased"] = unreleased
            facts["unreleased_total"] = int(facts.get("unreleased_total", 0)) + 1
            facts["non_renovate_total"] = int(facts.get("non_renovate_total", 0)) + 1
        return facts

    def with_maintenance_flag(self, facts: dict, baseline: dict | None) -> dict:
        """Set `maintenance_eligible` from the stored Renovate count and the current date (not cached)."""
        days = int(self.state.release_cfg.get("maintenance_days", 14))
        minimum = int(self.state.release_cfg.get("maintenance_min_renovate_prs", 3))
        facts["maintenance_eligible"] = bool(baseline) \
            and releases.released_since(baseline, datetime.now(timezone.utc)) >= days \
            and int(facts.get("renovate_count", 0)) >= minimum
        return facts

    def _write_facts(self, snapshot: dict):
        with self.state.db.write() as tx:
            tx.set_cache(self.state.name, "facts", snapshot, at=time.time())

    def load_facts_snapshot(self) -> dict:
        state = self.state.db.load_cache(self.state.name, "facts")
        if not isinstance(state, dict):
            return {}
        cache = state.get("baseline_cache")
        if cache is not None:
            release = cache.get("release") if isinstance(cache, dict) else None
            valid = isinstance(cache, dict) and cache.get("version") == 1 and "release" in cache \
                and (release is None or (isinstance(release, dict)
                     and set(release) == {"tag_name", "published_at"}))
            if not valid:
                state.pop("baseline_cache", None)
                self._write_facts(state)
        return state

    def save_facts_snapshot(self, snapshot: dict):
        # The baseline cache lives in the same cache row under its own key and survives a facts write.
        kept = self.load_facts_snapshot().get("baseline_cache")
        self._write_facts({**snapshot, "baseline_cache": kept} if kept else snapshot)

    def idle_baseline(self, *, fresh: bool = False) -> tuple[dict | None, str | None]:
        """(scheduling fields of the latest release, its tag target), cached unless fresh is requested."""
        cache = self.load_facts_snapshot().get("baseline_cache")
        now = time.time()
        if not fresh and isinstance(cache, dict) and now - float(cache.get("at", 0) or 0) < RELEASE_RECHECK_SECONDS:
            return cache["release"], cache.get("tag_sha")
        release = self.release_latest()
        baseline = {key: release[key] for key in ("tag_name", "published_at")} if release else None
        baseline_sha = controller_github.tag_target(self.state.repo, baseline["tag_name"]) if baseline else None
        if baseline and not baseline_sha:
            raise controller_base.ControllerError(f"Release {baseline['tag_name']} has no resolvable tag")
        self.save_baseline_cache({"version": 1, "at": now, "tag": baseline["tag_name"] if baseline else None,
                                  "release": baseline, "tag_sha": baseline_sha})
        return baseline, baseline_sha

    def save_baseline_cache(self, cache: dict | None):
        snapshot = self.load_facts_snapshot()
        if cache is None:
            snapshot.pop("baseline_cache", None)
        else:
            snapshot["baseline_cache"] = cache
        self._write_facts(snapshot)

    def drop_baseline_cache(self):
        """Forget the cached baseline and its search. Called on every release mutation this controller makes."""
        self.save_baseline_cache(None)

    def release_latest(self) -> dict | None:
        return releases.latest_release(self.state.repo,controller_github.gh_api_pages)
