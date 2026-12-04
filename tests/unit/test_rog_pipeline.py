"""Tests for build_rpm pipeline job selection of RoG merge requests."""

from unittest import mock

import pytest

from newa.services.rog_service import RoGTool

MR_URL = 'https://gitlab.com/redhat/centos-stream/rpms/nginx/-/merge_requests/139'


def _pipeline(pid: int, jobs: list[str]) -> mock.MagicMock:
    pipeline = mock.MagicMock(id=pid, web_url=f'https://gitlab.com/p/{pid}')
    job_mocks = []
    for i, job_name in enumerate(jobs):
        job = mock.MagicMock(id=pid * 10 + i)
        job.name = job_name
        job_mocks.append(job)
    pipeline.jobs.list.return_value = job_mocks
    return pipeline


def _tool(state: str, pipelines: dict[int, list[str]]) -> RoGTool:
    """Build RoGTool with a mocked connection, pipelines are ordered newest first."""
    with mock.patch('newa.services.rog_service.gitlab.Gitlab') as gl:
        tool = RoGTool(token='dummy')
    objs = {pid: _pipeline(pid, jobs) for pid, jobs in pipelines.items()}
    gp = gl.return_value.projects.get.return_value
    gp.pipelines.get.side_effect = lambda pid: objs[pid]
    gp.jobs.get.side_effect = lambda jid: f'job-{jid}'
    gm = gp.mergerequests.get.return_value
    gm.state = state
    gm.pipelines.list.return_value = [mock.MagicMock(id=pid) for pid in pipelines]
    return tool


def test_latest_pipeline_used():
    tool = _tool('opened', {3: ['lint', 'build_rpm'], 2: ['build_rpm']})
    assert tool.get_mr_build_rpm_pipeline_job(MR_URL) == 'job-31'


def test_pipeline_without_build_rpm_skipped():
    # failed merge train pipelines have no build_rpm job
    tool = _tool('opened', {4: ['lint'], 3: ['lint'], 2: ['lint', 'build_rpm']})
    assert tool.get_mr_build_rpm_pipeline_job(MR_URL) == 'job-21'


def test_merged_mr_skips_latest_pipeline():
    tool = _tool('merged', {3: ['build_rpm'], 2: ['build_rpm']})
    assert tool.get_mr_build_rpm_pipeline_job(MR_URL) == 'job-20'


def test_no_build_rpm_anywhere():
    tool = _tool('opened', {3: ['lint'], 2: ['lint']})
    with pytest.raises(Exception, match='Failed to find pipeline job "build_rpm"'):
        tool.get_mr_build_rpm_pipeline_job(MR_URL)


def test_no_pipelines():
    tool = _tool('merged', {3: ['build_rpm']})
    with pytest.raises(Exception, match='Failed to identify proper pipeline'):
        tool.get_mr_build_rpm_pipeline_job(MR_URL)
