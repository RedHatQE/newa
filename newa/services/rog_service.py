"""RoG (GitLab) service integration."""

import logging
import re
from typing import TYPE_CHECKING, Optional

import gitlab

try:
    from attrs import field, frozen
except ModuleNotFoundError:
    from attr import field, frozen

from newa.models.artifacts import ErratumContentType, RoG
from newa.models.base import Arch
from newa.utils.helpers import no_tls_verify
from newa.utils.parsers import NVRParser

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# RHEL Jira issue key, e.g. RHEL-136096
JIRA_ISSUE_RE = re.compile(r'\b(RHEL-[1-9][0-9]*)\b')
# A trailer line referencing fixed issues, e.g. "Resolves: RHEL-136096, ...".
# The trailer may be decorated with markdown (bullets, bold, quotes,
# indentation, ...) on either side of the colon, the decoration is not
# part of the match. The colon is required so that the word "Resolves"
# appearing in prose does not match.
RESOLVES_RE = re.compile(
    r'(?:^|\W)Resolves\b\W*:\W*(.*)$', re.IGNORECASE)


def _extract_build(text: str) -> str:
    """Extract a build name from the source side of a 'source -> target' line.

    Ignores any markdown decoration around the build name (bullets, bold
    labels, links): when the text contains a markdown link, its label is
    used; otherwise the last whitespace-separated token is used, stripped
    of markdown decoration characters.
    """
    # a markdown link label, e.g. "[build](url)"
    match = re.search(r'\[([^\[\]]+)\]', text)
    if match:
        return match.group(1).strip('*` ').strip()
    tokens = text.split()
    if not tokens:
        return ''
    return tokens[-1].strip('*`').strip()


@frozen
class RoGTool:
    """Interface to RoG instance."""

    token: str = field()
    url: str = 'https://gitlab.com'
    # actual GitLab connection.
    connection: gitlab.Gitlab = field(init=False)

    @connection.default
    def connection_factory(self) -> gitlab.Gitlab:
        return gitlab.Gitlab(self.url, private_token=self.token,
                             ssl_verify=not no_tls_verify())

    def add_comment(self, mr_url: str, comment: str) -> None:
        """Add a private/internal comment to a GitLab merge request.

        Args:
            mr_url: The URL of the merge request
            comment: The comment text to add
        """
        _, gm = self.get_project_and_mr(mr_url)
        gm.notes.create({'body': comment, 'internal': True})

    def parse_mr_project_and_number(self, url: str) -> tuple[str, str]:
        if not url.startswith(self.url):
            raise Exception(f'Merge-request URL "{url}" does not start with "{self.url}"')
        r = re.match(f'^{re.escape(self.url)}/(.*)/-/merge_requests/([0-9]+)', url)
        if not r:
            raise Exception(f'Failed parsing project from MR "{url}", incorrect URL?')
        project = r.group(1)
        number = r.group(2)
        return (project, number)

    def get_project_and_mr(self, url: str) -> tuple[
            'gitlab.v4.objects.Project', 'gitlab.v4.objects.ProjectMergeRequest']:
        """Return GitLab project and merge request objects for a merge request URL."""
        (project, number) = self.parse_mr_project_and_number(url)
        try:
            gp = self.connection.projects.get(project)
        except gitlab.exceptions.GitlabGetError as e:
            if e.response_code == 404:
                raise Exception(f'Failed to find project "{project}" of MR "{url}"') from e
            raise
        try:
            gm = gp.mergerequests.get(number)
        except gitlab.exceptions.GitlabGetError as e:
            if e.response_code == 404:
                raise Exception(f'Failed to find merge request "{url}"') from e
            raise
        return (gp, gm)

    @staticmethod
    def _pipeline_builds_revision(
            gp: 'gitlab.v4.objects.Project',
            pipeline: 'gitlab.v4.objects.ProjectMergeRequestPipeline',
            sha: str) -> bool:
        """Tell whether a merge request pipeline was run for the given source revision.

        Head (detached) and merge train pipelines report the source revision
        itself. Merged results pipelines run on a temporary merge commit whose
        parents are the target branch and the source revision.
        """
        if pipeline.sha == sha:
            return True
        try:
            commit = gp.commits.get(pipeline.sha)
        except gitlab.exceptions.GitlabGetError as e:
            if e.response_code == 404:
                return False
            raise
        return sha in (commit.parent_ids or [])

    def get_mr_build_rpm_pipeline_job(self, url: str) -> 'gitlab.v4.objects.ProjectJob':
        """Return the build_rpm job of the newest pipeline built for the current MR revision.

        Newer pipelines (e.g. merge train ones) may not contain the build_rpm job,
        older pipelines may have been run for an obsolete revision of the MR.
        Only pipelines run for the current source revision are considered.
        A successful build_rpm job is preferred, when there is none the newest
        build_rpm job is returned regardless of its status.
        """
        gp, gm = self.get_project_and_mr(url)
        # get the latest pipelines, newest first
        pipelines = gm.pipelines.list(order_by='id', sort='desc', per_page=20, get_all=False)
        if not pipelines:
            raise Exception(f'Failed to find any pipeline of MR "{url}" (state "{gm.state}").')
        # check pipelines lazily, newest first, the revision check may need
        # an extra API call per pipeline
        matching = 0
        fallback_job_id: Optional[int] = None
        for pipeline in pipelines:
            if not self._pipeline_builds_revision(gp, pipeline, gm.sha):
                logger.debug('Pipeline %s of MR %s was not run for current revision %s, '
                             'skipping it', pipeline.id, url, gm.sha)
                continue
            matching += 1
            gpi = gp.pipelines.get(pipeline.id)
            build_jobs = [j for j in gpi.jobs.list(get_all=True) if j.name == 'build_rpm']
            if not build_jobs:
                logger.debug('Pipeline %s of MR %s has no build_rpm job, trying previous one',
                             gpi.web_url, url)
                continue
            for j in build_jobs:
                if j.status == 'success':
                    return gp.jobs.get(j.id)
            logger.debug('Pipeline %s of MR %s has no successful build_rpm job (status "%s"), '
                         'trying previous one', gpi.web_url, url, build_jobs[0].status)
            if fallback_job_id is None:
                fallback_job_id = build_jobs[0].id
        if fallback_job_id is not None:
            job = gp.jobs.get(fallback_job_id)
            logger.warning('No successful build_rpm job found for the current revision %s '
                           'of MR %s, using job %s with status "%s"',
                           gm.sha, url, job.web_url, job.status)
            return job
        if not matching:
            raise Exception(
                f'Failed to find a pipeline for the current revision {gm.sha} of MR "{url}" '
                f'(state "{gm.state}", {len(pipelines)} pipeline(s) checked).')
        raise Exception(
            f'Failed to find pipeline job "build_rpm" in {matching} pipeline(s) '
            f'for the current revision {gm.sha} of MR "{url}" '
            f'(state "{gm.state}", {len(pipelines)} pipeline(s) checked).')

    @staticmethod
    def _konflux_arch_skipped(
            job: 'gitlab.v4.objects.ProjectJob',
            arch: str) -> Optional[bool]:
        """Tell whether a Konflux per-arch rpmbuild task was skipped.

        Reads the ``build_logs/rpmbuild-<arch>.log`` artifact of the job.
        Returns ``None`` when the artifact does not exist (e.g. it has expired),
        other GitLab errors are propagated.
        """
        try:
            content = job.artifact(f'build_logs/rpmbuild-{arch}.log')
        except gitlab.exceptions.GitlabGetError as e:
            if e.response_code == 404:
                return None
            raise
        if isinstance(content, bytes):
            content = content.decode('utf-8', errors='replace')
        if not isinstance(content, str):
            return None
        return 'Step skipped - architecture' in content

    def get_mr_promoted_builds(
            self, gm: 'gitlab.v4.objects.ProjectMergeRequest') -> set[str]:
        """Extract promoted builds from OSCI Bot comments on a merge request.

        Once a merge request is merged and its build is promoted, OSCI Bot
        leaves a comment similar to this one:

            Promoted Build(s)

                rhel: opencryptoki-3.27.0-1.el10_3.1,draft_4170018
                    -> opencryptoki-3.27.0-1.el10_3.1

        The draft build gets renamed, the ',draft_N' suffix is dropped.
        Returns the set of draft builds that were promoted. The promoted
        name itself is intentionally not taken from the comment - callers
        should derive it locally by stripping the draft suffix.
        """
        promotions: set[str] = set()
        try:
            notes = gm.notes.list(get_all=True)
        except Exception as error:
            # promotion data is an optional enhancement, do not let a
            # transient failure to read MR notes abort event processing,
            # fall back to the build parsed from the pipeline log
            logging.warning(
                'Failed to read notes from MR %s (%s), ignoring possible build promotions',
                gm.web_url, error)
            return promotions
        for note in notes:
            body = getattr(note, 'body', '') or ''
            if 'Promoted Build' not in body:
                continue
            logging.debug('Found promotion comment on MR %s', gm.web_url)
            # limit parsing to the "Promoted Build(s)" section only, so that
            # other sections of the comment (e.g. "Moving Build(s)" renaming
            # build targets) are not mistaken for build promotions
            split = re.split(r'Promoted Build\(s\)', body, maxsplit=1)
            if len(split) < 2:
                continue
            section = re.split(r'Moving Build', split[1], maxsplit=1)[0]
            # the section consists of "source -> target" lines; do not rely
            # on the exact markdown decoration (bullets, bold labels,
            # links...) around the build names, just look for the build
            # tokens themselves
            for line in section.splitlines():
                if '->' not in line:
                    continue
                (left, _, right) = line.partition('->')
                source = _extract_build(left)
                if source:
                    promotions.add(source)
        logging.debug('Promoted builds found on MR %s: %s', gm.web_url, promotions)
        return promotions

    @staticmethod
    def _jira_keys_from_resolves(text: str) -> list[str]:
        """Extract RHEL Jira issue keys from "Resolves:" trailer lines.

        Only ``RHEL-<number>`` keys are recognized, and only on lines
        containing the "Resolves:" trailer (possibly decorated with
        markdown such as bullets, bold or quotes), so that issue-like
        tokens appearing elsewhere in the text (e.g. CVE identifiers in
        prose) are not mistaken for Jira issues. A single line may
        reference multiple issues.
        """
        keys: list[str] = []
        for line in (text or '').splitlines():
            match = RESOLVES_RE.search(line)
            if not match:
                continue
            keys.extend(JIRA_ISSUE_RE.findall(match.group(1)))
        return keys

    def get_mr_jira_issues(
            self, gm: 'gitlab.v4.objects.ProjectMergeRequest') -> list[str]:
        """Collect Jira issues fixed by a merge request.

        Issues are parsed from "Resolves:" trailer lines in the MR
        description and in the descriptions of the MR's commits. The
        resulting list is deduplicated while preserving the order in
        which the issues were found.
        """
        issues: list[str] = []
        issues.extend(self._jira_keys_from_resolves(
            getattr(gm, 'description', '') or ''))
        try:
            # iterate lazily, do not materialize the full commit list
            commits = gm.commits(get_all=True)
            for commit in commits:
                message = getattr(commit, 'message', None) \
                    or getattr(commit, 'title', '') or ''
                issues.extend(self._jira_keys_from_resolves(message))
        except Exception as error:
            # commit data is an optional enhancement, do not let a transient
            # failure to list MR commits abort event processing
            logging.warning(
                'Failed to list commits of MR %s (%s), ignoring Jira issues '
                'referenced in commit descriptions', gm.web_url, error)
        # deduplicate, preserving the order of first appearance
        return list(dict.fromkeys(issues))

    def get_mr(self, url: str) -> RoG:
        _, gm = self.get_project_and_mr(url)
        title = gm.title
        # MR labels, exposed in the event metadata for downstream tooling
        labels = list(gm.labels or [])
        # get job log
        job = self.get_mr_build_rpm_pipeline_job(url)
        log = job.trace().decode("utf-8")
        konflux_build = bool(re.search(
            'Preparing Konflux build \\(click to expand\\)', log))
        if konflux_build:
            r = re.search(r'Build imported as https://.*taskID=([0-9]+)', log)
        else:
            r = re.search(r'Created task: ([0-9]+)', log)
        # parse task id
        if not r:
            raise Exception(
                f'Failed to parse build Task ID from "build_rpm" job "{job.web_url}" '
                f'(job status "{job.status}")')
        task_id = r.group(1)
        # parse build target
        r = re.search(r'using target (rhel.*?),', log)
        if not r:
            raise Exception(f'Failed to parse build target from "build_rpm" job "{job.web_url}"')
        target = r.group(1)
        # parse architectures
        if konflux_build:
            build_reqs = re.findall(
                r'(rpmbuild)-(\S+).*Succeeded', log)
        else:
            # try Brew build approach
            build_reqs = re.findall(
                r'buildArch \((.*?.src.rpm), (.*?)\): open.*-> closed', log)
        if not build_reqs:
            raise Exception(
                f'Failed to parse SRPM and build tasks from "build_rpm" job "{job.web_url}"')
        # architectures the Konflux pipeline was asked to build for, used when
        # the per-arch rpmbuild log is not available; None when unknown
        requested_archs: Optional[list[str]] = None
        requested = re.search(
            r'- name: build-architectures\s*\n\s*value: \[([^\]]*)\]', log)
        if requested:
            requested_archs = [
                a.strip().strip('\'"').replace('-', '_')
                for a in requested.group(1).split(',') if a.strip()] or None
        archs: list[Arch] = []
        srpm = ''
        build = ''
        for r in build_reqs:
            # for Brew build read SRPM right away
            if not konflux_build:
                srpm = r[0]
            # replace x86-64 with x86_64
            arch_name = r[1].replace('-', '_')
            try:
                arch = Arch(arch_name)
            except ValueError:
                logger.warning(
                    f'Ignoring unknown architecture "{arch_name}" in "build_rpm" '
                    f'job "{job.web_url}"')
                continue
            # the Konflux task status table lists every per-arch rpmbuild
            # task as Succeeded, including those skipped for arches not
            # selected for the build; consult the task log to tell them apart
            if konflux_build:
                skipped = self._konflux_arch_skipped(job, r[1])
                if skipped is None:
                    skipped = (requested_archs is not None
                               and arch_name not in requested_archs)
                    logger.warning(
                        f'Log of rpmbuild-{r[1]} is not available in "build_rpm" '
                        f'job "{job.web_url}", treating {arch_name} as '
                        f'{"skipped" if skipped else "built"}')
                elif skipped:
                    logger.debug(f'Konflux task rpmbuild-{r[1]} was skipped')
                if skipped:
                    continue
            if arch not in archs:
                archs.append(arch)
        if not archs:
            raise Exception(
                f'Failed to parse architectures from "build_rpm" job "{job.web_url}"')
        if konflux_build:
            # parse NVR from the pipeline log
            # it is mentioned multiple times in the log and we need its last occurence
            nvr_matches = re.findall(r'DRAFT_BUILD_NVR=(\S+)', log)
            if nvr_matches:
                build = nvr_matches[-1]
        else:
            # parse NVR and component from SRPM
            build = srpm.replace('.src.rpm', '')
            # a Brew draft build has a ',draft_N' suffix which the SRPM
            # filename does not carry; the real build name is reported by
            # the pipeline in the gate tag check of the just-built task,
            # e.g. 'libreswan-4.12-2.el8_10.8,draft_4182873: COMPLETE'.
            # Match only that line so that a historical draft build with
            # the same NVR mentioned elsewhere in the log is not mistaken
            # for the current build.
            drafts = re.findall(
                re.escape(build) + r',draft_[0-9]+: COMPLETE', log)
            if drafts:
                build = drafts[-1].removesuffix(': COMPLETE')
        if not build:
            raise Exception(
                f'Failed to parse build NVR from "build_rpm" job "{job.web_url}"')
        # once the MR is merged and the build is promoted, the ',draft_N'
        # suffix is dropped; OSCI Bot leaves a comment about the promotion.
        # The comment is used only as a signal that the promotion happened -
        # the promoted build name is derived locally by stripping the
        # draft suffix, so that a forged comment cannot introduce an
        # arbitrary build name
        promotions = self.get_mr_promoted_builds(gm)
        if build in promotions:
            promoted_build = re.sub(r',draft_[0-9]+$', '', build)
            if promoted_build != build:
                logging.debug('Using promoted build "%s" instead of "%s"',
                              promoted_build, build)
                build = promoted_build
        nvr = NVRParser(build)
        builds = [build]
        components = [nvr.name]
        # Jira issues fixed by the MR, parsed from the MR description and
        # commit descriptions ("Resolves:" trailer lines)
        jira_issues = self.get_mr_jira_issues(gm)
        # Architectures are returned as built; release-specific filtering
        # (Arch.architectures) needs the Testing Farm compose and is done by
        # the caller once the compose has been derived from the build target.
        return RoG(
            id=url,
            content_type=ErratumContentType.RPM,
            title=title,
            build_task_id=task_id,
            build_target=target,
            archs=archs,
            builds=builds,
            components=components,
            labels=labels,
            jira_issues=jira_issues)
