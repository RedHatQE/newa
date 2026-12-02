"""Tests for parsing Jira issues fixed by RoG merge requests."""

from unittest import mock

from newa.services.rog_service import RoGTool


def make_commit(message, title=None):
    """Create a mock MR commit object with the given message."""
    commit = mock.MagicMock()
    commit.message = message
    commit.title = title or message.splitlines()[0]
    return commit


def make_gm(description, commits):
    """Create a mock merge request with the given description and commits."""
    gm = mock.MagicMock()
    gm.description = description
    gm.commits.return_value = commits
    return gm


class TestJiraKeysFromResolves:

    def test_parses_resolves_lines(self):
        text = ('Resolves: RHEL-136096, Update to 3.27.0\n'
                'Resolves: RHEL-157524, openCryptoki soft token\n')

        keys = RoGTool._jira_keys_from_resolves(text)

        assert keys == ['RHEL-136096', 'RHEL-157524']

    def test_ignores_issue_keys_outside_resolves_lines(self):
        text = ('Update to 3.27.0, fixing CVE-2026-40253\n'
                'Resolves: RHEL-136096\n'
                'Some prose mentioning RHEL-999999 randomly\n')

        keys = RoGTool._jira_keys_from_resolves(text)

        assert keys == ['RHEL-136096']

    def test_multiple_keys_on_one_line(self):
        keys = RoGTool._jira_keys_from_resolves(
            'Resolves: RHEL-136096, RHEL-157524 and RHEL-157679\n')

        assert keys == ['RHEL-136096', 'RHEL-157524', 'RHEL-157679']

    def test_markdown_decorated_trailer(self):
        text = ('- **Resolves:** RHEL-136096, Update to 3.27.0\n'
                '* Resolves: RHEL-157524\n'
                '> Resolves: RHEL-157679\n')

        keys = RoGTool._jira_keys_from_resolves(text)

        assert keys == ['RHEL-136096', 'RHEL-157524', 'RHEL-157679']

    def test_trailer_word_not_part_of_larger_word(self):
        keys = RoGTool._jira_keys_from_resolves('SomeResolves: RHEL-1\n')

        assert keys == []

    def test_prose_without_colon_ignored(self):
        keys = RoGTool._jira_keys_from_resolves(
            'This change resolves RHEL-136096 and others\n')

        assert keys == []

    def test_non_rhel_keys_ignored(self):
        keys = RoGTool._jira_keys_from_resolves('Resolves: RHEL-136096, SECENGSP-42\n')

        assert keys == ['RHEL-136096']

    def test_case_insensitive_trailer(self):
        keys = RoGTool._jira_keys_from_resolves('resolves: RHEL-1\n')

        assert keys == ['RHEL-1']

    def test_empty_text(self):
        assert RoGTool._jira_keys_from_resolves('') == []
        assert RoGTool._jira_keys_from_resolves(None) == []


class TestGetMrJiraIssues:

    def test_description_and_commits_merged(self):
        gm = make_gm(
            'Resolves: RHEL-136096, Update to 3.27.0\n',
            [make_commit('Fix something\n\nResolves: RHEL-157524\n')])

        issues = RoGTool(token='token').get_mr_jira_issues(gm)

        assert issues == ['RHEL-136096', 'RHEL-157524']

    def test_duplicates_removed(self):
        gm = make_gm(
            'Resolves: RHEL-136096\n',
            [make_commit('Resolves: RHEL-136096\n'),
             make_commit('Resolves: RHEL-136096, and RHEL-157524\n')])

        issues = RoGTool(token='token').get_mr_jira_issues(gm)

        assert issues == ['RHEL-136096', 'RHEL-157524']

    def test_commit_title_used_when_message_missing(self):
        commit = mock.MagicMock(spec=['title'])
        commit.title = 'Resolves: RHEL-42'
        gm = make_gm('', [commit])

        issues = RoGTool(token='token').get_mr_jira_issues(gm)

        assert issues == ['RHEL-42']

    def test_commits_failure_falls_back_to_description(self):
        gm = mock.MagicMock()
        gm.description = 'Resolves: RHEL-136096\n'
        gm.commits.side_effect = Exception('temporary failure')

        issues = RoGTool(token='token').get_mr_jira_issues(gm)

        assert issues == ['RHEL-136096']

    def test_no_issues(self):
        gm = make_gm('A description without any trailer\n', [])

        issues = RoGTool(token='token').get_mr_jira_issues(gm)

        assert issues == []
