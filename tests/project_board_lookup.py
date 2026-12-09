"""TEST FIXTURE ONLY (not production code): answers `GitHubProject.item(number)` from the board a test already
fakes with `active_items`.

Unit tests that fake the scheduler's board do not model the exact GraphQL lookup. Installing this as
`GitHubProject.item` (with `new=`) in a test setup makes the exact lookup see the same fake board, so each
test keeps one fixture and makes no GitHub call.
"""


def item_from_active(self, number: int):
    return next((i for i in self.active_items() if i["number"] == number), None)
