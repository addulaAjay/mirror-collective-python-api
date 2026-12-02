"""Resolving an email that matches more than one user row.

The users table can hold several rows for one address: a Cognito user that is
later deleted leaves its DynamoDB profile behind, and a fresh signup on the
same address then creates a second row with a new sub. Cognito itself enforces
one account per email (UsernameAttributes=["email"], case-insensitive), so only
one of those rows is ever live — but both remain queryable here. Production had
25 such orphans on 2026-12-02.

get_user_by_email took Items[0], whichever the GSI happened to return first.
That resolved stacey.finster@themirrorcollective.com to a dormant April row
rather than the May account she actually uses, so every echo sent to her was
linked to an account she never signs into: the email arrived, the inbox stayed
empty.

The tie-break keys on activity, not billing — identity resolution should not
depend on whether someone is paying. Tested as a pure function because
conftest.py patches DynamoDBService globally, and because the ordering rule is
worth stating independently of DynamoDB.
"""

from src.app.services.dynamodb_service import _rank_profile_rows

GHOST = {
    "user_id": "ghost",
    "email": "stacey@example.com",
    "created_at": "2026-04-08T01:04:48Z",
    "last_login_at": "2026-04-08T11:52:59Z",
}
LIVE = {
    "user_id": "live",
    "email": "stacey@example.com",
    "created_at": "2026-05-07T18:02:13Z",
    "last_login_at": "2026-12-02T14:25:48Z",
}


def _winner(items):
    return _rank_profile_rows(items)[0]["user_id"]


class TestDuplicateEmailResolution:
    def test_prefers_the_most_recently_active_row(self):
        assert _winner([GHOST, LIVE]) == "live"

    def test_order_from_the_index_does_not_decide(self):
        # The GSI returns rows in no meaningful order; both orderings must agree.
        assert _winner([LIVE, GHOST]) == "live"
        assert _winner([GHOST, LIVE]) == "live"

    def test_falls_back_to_created_at_when_nobody_has_logged_in(self):
        older = {**GHOST, "last_login_at": None}
        newer = {**LIVE, "last_login_at": None}

        assert _winner([older, newer]) == "live"

    def test_other_activity_timestamps_count_as_activity(self):
        # A row touched by a subscription check or Cognito sync is live even
        # with no recorded login — which is exactly Stacey's real row.
        #
        # The quiet row is deliberately the NEWER of the two by created_at, so
        # only the activity field can produce the right answer. An earlier
        # version of this test had it the other way round and still passed
        # when the activity list was narrowed to last_login_at alone.
        quiet = {
            "user_id": "quiet",
            "email": "stacey@example.com",
            "created_at": "2026-06-01T00:00:00Z",
        }
        busy = {
            "user_id": "live",
            "email": "stacey@example.com",
            "created_at": "2026-05-07T18:02:13Z",
            "last_subscription_check": "2026-12-02T14:25:48Z",
        }

        assert _winner([quiet, busy]) == "live"
        assert _winner([busy, quiet]) == "live"

    def test_a_row_with_no_timestamps_never_wins(self):
        # A malformed row must not sort as "greatest" and hijack the address.
        undated = {"user_id": "undated", "email": "stacey@example.com"}

        assert _winner([undated, LIVE]) == "live"
        assert _winner([LIVE, undated]) == "live"

    def test_every_row_is_returned_so_the_caller_can_report_duplicates(self):
        ranked = _rank_profile_rows([GHOST, LIVE])

        assert [r["user_id"] for r in ranked] == ["live", "ghost"]


class TestDegenerateInputs:
    def test_a_single_row_is_returned_unchanged(self):
        assert _rank_profile_rows([LIVE]) == [LIVE]

    def test_no_rows_yields_no_rows(self):
        assert _rank_profile_rows([]) == []

    def test_rows_with_identical_timestamps_do_not_raise(self):
        a = {**LIVE, "user_id": "a"}
        b = {**LIVE, "user_id": "b"}

        assert len(_rank_profile_rows([a, b])) == 2
