"""Tests for build_rpm pipeline job selection of RoG merge requests."""

from typing import Optional
from unittest import mock

import gitlab
import pytest

from newa.services.rog_service import RoGTool

MR_URL = 'https://gitlab.com/redhat/centos-stream/rpms/nginx/-/merge_requests/139'

HEAD = 'head-sha'
OLD_HEAD = 'old-head-sha'
TARGET = 'target-sha'


def _pipeline(pid: int, jobs: list[str]) -> mock.MagicMock:
    """Build a pipeline mock, a job is given as "name" or "name:status"."""
    pipeline = mock.MagicMock(id=pid, web_url=f'https://gitlab.com/p/{pid}')
    job_mocks = []
    for i, job_spec in enumerate(jobs):
        job_name, _, status = job_spec.partition(':')
        job = mock.MagicMock(id=pid * 10 + i, status=status or 'success')
        job.name = job_name
        job_mocks.append(job)
    pipeline.jobs.list.return_value = job_mocks
    return pipeline


def _not_found() -> gitlab.exceptions.GitlabGetError:
    return gitlab.exceptions.GitlabGetError('404 Not found', response_code=404)


def _tool(
        pipelines: dict[int, tuple[str, list[str]]],
        commits: Optional[dict[str, list[str]]] = None,
        state: str = 'opened') -> RoGTool:
    """Build RoGTool with a mocked connection.

    ``pipelines`` maps pipeline id to (sha, job names), ordered newest first.
    ``commits`` maps a commit sha to its parent shas.
    """
    commits = commits or {}
    with mock.patch('newa.services.rog_service.gitlab.Gitlab') as gl:
        tool = RoGTool(token='dummy')
    objs = {pid: _pipeline(pid, jobs) for pid, (_, jobs) in pipelines.items()}
    jobs = {j.id: j for p in objs.values() for j in p.jobs.list.return_value}
    gp = gl.return_value.projects.get.return_value
    gp.pipelines.get.side_effect = lambda pid: objs[pid]
    gp.jobs.get.side_effect = lambda jid: mock.MagicMock(
        id=jid, status=jobs[jid].status, web_url=f'https://gitlab.com/j/{jid}')

    def get_commit(sha: str) -> mock.MagicMock:
        if sha not in commits:
            raise _not_found()
        return mock.MagicMock(parent_ids=commits[sha])
    gp.commits.get.side_effect = get_commit
    gm = gp.mergerequests.get.return_value
    gm.state = state
    gm.sha = HEAD
    gm.pipelines.list.return_value = [
        mock.MagicMock(id=pid, sha=sha) for pid, (sha, _) in pipelines.items()]
    return tool


def test_latest_pipeline_used():
    tool = _tool({3: (HEAD, ['lint', 'build_rpm']), 2: (HEAD, ['build_rpm'])})
    assert tool.get_mr_build_rpm_pipeline_job(MR_URL).id == 31


def test_pipeline_without_build_rpm_skipped():
    tool = _tool({4: (HEAD, ['lint']), 3: (HEAD, ['lint']), 2: (HEAD, ['lint', 'build_rpm'])})
    assert tool.get_mr_build_rpm_pipeline_job(MR_URL).id == 21


def test_merged_mr_train_pipelines_skipped():
    # replica of nginx MR 139: merge train pipelines report the source revision
    # but have no build_rpm job, the build is in a merged results pipeline whose
    # merge commit has the current source revision as a parent
    tool = _tool(
        {
            6: (HEAD, ['find_builds_to_promote']),
            5: (HEAD, ['check_tickets_merge_train']),
            2: ('merge-1', ['check_tickets', 'build_rpm']),
            1: ('merge-0', ['check_tickets', 'build_rpm']),
            },
        commits={'merge-1': [TARGET, HEAD], 'merge-0': [TARGET, OLD_HEAD]},
        state='merged')
    assert tool.get_mr_build_rpm_pipeline_job(MR_URL).id == 21


def test_merged_mr_latest_pipeline_used():
    tool = _tool(
        {3: ('merge-1', ['build_rpm']), 2: (HEAD, ['build_rpm'])},
        commits={'merge-1': [TARGET, HEAD]},
        state='merged')
    assert tool.get_mr_build_rpm_pipeline_job(MR_URL).id == 30


def test_successful_job_preferred():
    # newer pipelines of the current revision have a failed, canceled and
    # running build_rpm job, an older one has a successful job
    tool = _tool({
        5: (HEAD, ['lint', 'build_rpm:failed']),
        4: (HEAD, ['build_rpm:canceled']),
        3: (HEAD, ['build_rpm:running']),
        2: (HEAD, ['build_rpm']),
        1: (HEAD, ['build_rpm']),
        })
    assert tool.get_mr_build_rpm_pipeline_job(MR_URL).id == 20


def test_newest_unsuccessful_job_used_as_fallback(caplog):
    tool = _tool({
        3: (HEAD, ['lint']),
        2: (HEAD, ['build_rpm:failed']),
        1: (HEAD, ['build_rpm:canceled']),
        })
    job = tool.get_mr_build_rpm_pipeline_job(MR_URL)
    assert job.id == 20
    assert ('No successful build_rpm job found for the current revision head-sha of MR '
            f'{MR_URL}, using job https://gitlab.com/j/20 with status "failed"') in caplog.text


def test_successful_job_of_obsolete_revision_not_preferred():
    tool = _tool({3: (HEAD, ['build_rpm:failed']), 2: (OLD_HEAD, ['build_rpm'])})
    assert tool.get_mr_build_rpm_pipeline_job(MR_URL).id == 30


def test_obsolete_revision_not_used():
    # the pipeline of the current revision has no build_rpm job (yet),
    # a build of an obsolete revision must not be used
    tool = _tool(
        {3: (HEAD, ['lint']), 2: ('merge-0', ['build_rpm']), 1: (OLD_HEAD, ['build_rpm'])},
        commits={'merge-0': [TARGET, OLD_HEAD]})
    with pytest.raises(Exception, match=r'Failed to find pipeline job "build_rpm" in 1 pipeline'):
        tool.get_mr_build_rpm_pipeline_job(MR_URL)


def test_no_pipeline_for_current_revision():
    tool = _tool({2: (OLD_HEAD, ['build_rpm'])})
    with pytest.raises(Exception, match='Failed to find a pipeline for the current revision'):
        tool.get_mr_build_rpm_pipeline_job(MR_URL)


def test_no_build_rpm_anywhere():
    tool = _tool({3: (HEAD, ['lint']), 2: (HEAD, ['lint'])})
    with pytest.raises(Exception, match='Failed to find pipeline job "build_rpm"'):
        tool.get_mr_build_rpm_pipeline_job(MR_URL)


def test_no_pipelines():
    tool = _tool({})
    with pytest.raises(Exception, match='Failed to find any pipeline'):
        tool.get_mr_build_rpm_pipeline_job(MR_URL)


def test_project_not_found():
    with mock.patch('newa.services.rog_service.gitlab.Gitlab') as gl:
        tool = RoGTool(token='dummy')
    gl.return_value.projects.get.side_effect = _not_found()
    match = 'Failed to find project "redhat/centos-stream/rpms/nginx" of MR'
    with pytest.raises(Exception, match=match):
        tool.get_mr_build_rpm_pipeline_job(MR_URL)


def test_merge_request_not_found():
    with mock.patch('newa.services.rog_service.gitlab.Gitlab') as gl:
        tool = RoGTool(token='dummy')
    gp = gl.return_value.projects.get.return_value
    gp.mergerequests.get.side_effect = _not_found()
    with pytest.raises(Exception, match=f'Failed to find merge request "{MR_URL}"'):
        tool.get_mr_build_rpm_pipeline_job(MR_URL)


def test_other_gitlab_errors_propagated():
    with mock.patch('newa.services.rog_service.gitlab.Gitlab') as gl:
        tool = RoGTool(token='dummy')
    gl.return_value.projects.get.side_effect = gitlab.exceptions.GitlabGetError(
        '500 Server error', response_code=500)
    with pytest.raises(gitlab.exceptions.GitlabGetError):
        tool.get_mr_build_rpm_pipeline_job(MR_URL)
