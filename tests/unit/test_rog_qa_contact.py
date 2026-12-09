"""Tests for determining the QA contact of RoG merge requests."""

import logging
from unittest import mock

import pytest

from newa.cli.commands.event_cmd import QA_CONTACT_MAX_ISSUES, get_prevalent_qa_contact
from newa.models.artifacts import ErratumContentType, RoG
from newa.services.jira_connection import JiraConnection, JiraField
from newa.utils.templates import render_template

LOGGER = logging.getLogger(__name__)

FIELD_ID = 'customfield_12345642'


def make_connection(issues):
    """Create a mocked Jira connection returning given issue fields.

    Each issue is a (key, email) tuple; email is None when the issue
    has no QA contact set.
    """
    connection = mock.MagicMock(spec=JiraConnection)
    connection.field_map = {
        'QA Contact': JiraField(
            name='QA Contact', id_=FIELD_ID, type_='user', items=None)}
    connection.search_issues_v3.return_value = {
        'issues': [
            {'key': key, 'fields': {FIELD_ID: None if email is None
                                    else {'emailAddress': email}}}
            for (key, email) in issues],
        }
    return connection


class TestGetPrevalentQaContact:

    def test_returns_most_frequent_contact(self):
        # the most frequent contact is not the first one encountered, so
        # that returning the first contact without counting would fail
        connection = make_connection([
            ('RHEL-1', 'beta@redhat.com'),
            ('RHEL-2', 'alpha@redhat.com'),
            ('RHEL-3', 'alpha@redhat.com'),
            ])

        assert get_prevalent_qa_contact(
            connection, ['RHEL-1', 'RHEL-2', 'RHEL-3'], LOGGER) \
            == 'alpha@redhat.com'

    def test_tie_resolved_by_first_encountered_contact(self):
        connection = make_connection([
            ('RHEL-1', 'beta@redhat.com'),
            ('RHEL-2', 'alpha@redhat.com'),
            ])

        assert get_prevalent_qa_contact(
            connection, ['RHEL-1', 'RHEL-2'], LOGGER) == 'beta@redhat.com'

    def test_no_contact_set(self):
        connection = make_connection([
            ('RHEL-1', None),
            ('RHEL-2', None),
            ])

        assert get_prevalent_qa_contact(
            connection, ['RHEL-1', 'RHEL-2'], LOGGER) is None

    def test_contact_without_email_is_ignored(self):
        connection = make_connection([
            ('RHEL-1', 'alpha@redhat.com'),
            ('RHEL-2', None),
            ])
        # RHEL-2 has a contact set but without an email address
        connection.search_issues_v3.return_value['issues'][1]['fields'][FIELD_ID] = \
            {'name': 'ksrot'}

        assert get_prevalent_qa_contact(
            connection, ['RHEL-1', 'RHEL-2'], LOGGER) == 'alpha@redhat.com'

    def test_search_failure_returns_none(self):
        connection = make_connection([])
        connection.search_issues_v3.side_effect = Exception('boom')

        assert get_prevalent_qa_contact(
            connection, ['RHEL-1'], LOGGER) is None

    def test_missing_qa_contact_field_returns_none(self):
        connection = make_connection([('RHEL-1', 'alpha@redhat.com')])
        connection.field_map = {}

        assert get_prevalent_qa_contact(
            connection, ['RHEL-1'], LOGGER) is None

    def test_search_uses_jql_and_field_id(self):
        connection = make_connection([('RHEL-1', 'alpha@redhat.com')])

        get_prevalent_qa_contact(connection, ['RHEL-1', 'RHEL-2'], LOGGER)

        # issue link types are not needed, only the field map is loaded
        connection.ensure_field_map_loaded.assert_called_once_with()
        connection.ensure_metadata_loaded.assert_not_called()
        connection.search_issues_v3.assert_called_once_with(
            'key in (RHEL-1, RHEL-2)', fields=[FIELD_ID], max_results=2)

    def test_number_of_issues_is_capped(self):
        connection = make_connection([('RHEL-1', 'alpha@redhat.com')])
        keys = [f'RHEL-{i}' for i in range(1, QA_CONTACT_MAX_ISSUES + 11)]

        get_prevalent_qa_contact(connection, keys, LOGGER)

        expected = keys[:QA_CONTACT_MAX_ISSUES]
        connection.search_issues_v3.assert_called_once_with(
            f'key in ({", ".join(expected)})', fields=[FIELD_ID],
            max_results=QA_CONTACT_MAX_ISSUES)

    def test_malformed_response_is_tolerated(self):
        connection = make_connection([])
        connection.search_issues_v3.return_value = {
            'issues': [
                'not-a-dict',
                {'key': 'RHEL-1'},
                {'key': 'RHEL-2', 'fields': 'not-a-dict'},
                {'key': 'RHEL-3', 'fields': {FIELD_ID: 'not-a-dict'}},
                {'key': 'RHEL-4', 'fields': {FIELD_ID: {'emailAddress': 42}}},
                {'key': 'RHEL-5', 'fields': {FIELD_ID: {'emailAddress': 'alpha@redhat.com'}}},
                ],
            }

        assert get_prevalent_qa_contact(
            connection, ['RHEL-1', 'RHEL-2', 'RHEL-3', 'RHEL-4', 'RHEL-5'], LOGGER) \
            == 'alpha@redhat.com'

    def test_null_issues_in_response(self):
        connection = make_connection([])
        connection.search_issues_v3.return_value = {'issues': None}

        assert get_prevalent_qa_contact(connection, ['RHEL-1'], LOGGER) is None

    def test_tie_resolved_by_merge_request_order_not_jira_order(self):
        # Jira returns the issues in a different order than the MR lists them
        connection = make_connection([
            ('RHEL-2', 'alpha@redhat.com'),
            ('RHEL-1', 'beta@redhat.com'),
            ])

        assert get_prevalent_qa_contact(
            connection, ['RHEL-1', 'RHEL-2'], LOGGER) == 'beta@redhat.com'

    def test_hidden_email_is_reported(self, caplog):
        # e.g. Jira Cloud omitting emailAddress due to user privacy settings
        connection = make_connection([('RHEL-1', None), ('RHEL-2', None)])
        for issue in connection.search_issues_v3.return_value['issues']:
            issue['fields'][FIELD_ID] = {'accountId': '5b10ac8d82e05b22cc7d4ef5'}

        with caplog.at_level(logging.WARNING):
            assert get_prevalent_qa_contact(
                connection, ['RHEL-1', 'RHEL-2'], LOGGER) is None

        assert any("QA contact is set on Jira issues ['RHEL-1', 'RHEL-2'] but its "
                   "email address is not visible" in r.getMessage()
                   for r in caplog.records)

    def test_qa_contact_is_not_logged_at_info(self, caplog):
        connection = make_connection([('RHEL-1', 'alpha@redhat.com')])

        with caplog.at_level(logging.DEBUG):
            assert get_prevalent_qa_contact(
                connection, ['RHEL-1'], LOGGER) == 'alpha@redhat.com'

        assert not [r for r in caplog.records if r.levelno >= logging.INFO]
        assert any('alpha@redhat.com' in r.getMessage()
                   for r in caplog.records if r.levelno == logging.DEBUG)


class FailingIterable:
    """Yield given items, then raise - simulates a failure while loading."""

    def __init__(self, items):
        self.items = items

    def __iter__(self):
        yield from self.items
        raise RuntimeError('boom')


def make_link_type(name):
    link_type = mock.MagicMock()
    link_type.name = name
    link_type.inward = f'{name} inward'
    link_type.outward = f'{name} outward'
    return link_type


QA_CONTACT_FIELD = {'name': 'QA Contact', 'id': FIELD_ID, 'schema': {'type': 'user'}}


class TestJiraMetadataLoading:

    def make_connection(self, conn):
        connection = JiraConnection(url='https://jira.example.com', token='token')
        # get_connection() returns an already established connection as is
        connection._connection = conn
        return connection

    def test_field_map_failure_leaves_no_partial_map(self):
        conn = mock.MagicMock()
        conn.fields.return_value = FailingIterable([QA_CONTACT_FIELD])
        connection = self.make_connection(conn)

        with pytest.raises(RuntimeError):
            connection.ensure_field_map_loaded()
        assert connection.field_map == {}

        # retried on the next call
        conn.fields.return_value = [QA_CONTACT_FIELD]
        connection.ensure_field_map_loaded()
        assert connection.field_map['QA Contact'].id_ == FIELD_ID

    def test_link_types_failure_leaves_no_partial_map(self):
        conn = mock.MagicMock()
        conn.fields.return_value = [QA_CONTACT_FIELD]
        conn.issue_link_types.return_value = FailingIterable([make_link_type('Blocks')])
        connection = self.make_connection(conn)

        with pytest.raises(RuntimeError):
            connection.ensure_metadata_loaded()
        assert connection.issue_link_types_map == {}
        # the field map loaded fine and is kept
        assert 'QA Contact' in connection.field_map

        # link types are retried on the next call
        conn.issue_link_types.return_value = [
            make_link_type('Blocks'), make_link_type('Relates')]
        connection.ensure_metadata_loaded()
        assert set(connection.issue_link_types_map) == {
            'Blocks inward', 'Blocks outward', 'Relates inward', 'Relates outward'}
        conn.fields.assert_called_once_with()

    def test_field_map_loading_does_not_need_link_types(self):
        conn = mock.MagicMock()
        conn.fields.return_value = [QA_CONTACT_FIELD]
        connection = self.make_connection(conn)

        connection.ensure_field_map_loaded()

        conn.issue_link_types.assert_not_called()


class TestQaContactSerialization:

    def _make_rog(self, qa_contact):
        return RoG(
            id='https://gitlab.com/redhat/centos-stream/rpms/bash/-/merge_requests/1',
            content_type=ErratumContentType.RPM,
            title='Update to 5.3',
            build_task_id='123456',
            build_target='rhel-10',
            jira_issues=['RHEL-136096'],
            qa_contact=qa_contact)

    def test_round_trip(self):
        rog = self._make_rog('alpha@redhat.com')

        assert RoG.from_yaml(rog.to_yaml()).qa_contact == 'alpha@redhat.com'

    def test_round_trip_without_qa_contact(self):
        rog = self._make_rog('')

        assert RoG.from_yaml(rog.to_yaml()).qa_contact == ''

    def test_defaults_to_empty_string(self):
        # event files written before qa_contact existed lack the key
        rog = self._make_rog('alpha@redhat.com')
        data = rog.to_yaml().replace('qa_contact: alpha@redhat.com\n', '')
        assert 'qa_contact' not in data

        assert RoG.from_yaml(data).qa_contact == ''

    def test_unset_qa_contact_renders_empty(self):
        # an empty assignee leaves a created Jira issue unassigned,
        # whereas None would be rendered as the string "None"
        rog = self._make_rog('')

        assert render_template('{{ ROG.qa_contact }}', ROG=rog) == ''
