# Copyright 2026 Francesco Ballerini
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html).

import logging
from unittest.mock import patch

from odoo.addons.queue_job.tests.common import trap_jobs

from ..models.project_project import MAX_RESENT_DELIVERIES
from .common import GITHUB_REPO_URL, GITLAB_REPO_URL, ProjectGitCase

SECRET_KEY = "project_git.test.webhook_secret"
TOKEN_KEY = "project_git.test.token"
LOGGER = "odoo.addons.project_git.models.project_project"


class TestDeliveryRecovery(ProjectGitCase):
    """Platform-agnostic side of the recovery of the failed deliveries:
    the scheduled action and the choice of what to resend. A fake
    platform stands in for the bridges, which may not be installed."""

    def setUp(self):
        super().setUp()
        self.Project = self.env["project.project"]
        self.set_param = self.env["ir.config_parameter"].sudo().set_param

    def _run_cron(self, platform="fake"):
        """Run the scheduled action with every repository hosted on the
        given platform, and return the trapped jobs."""
        project_class = type(self.Project)
        with patch.object(
            project_class, "_get_url_platform", return_value=platform
        ), patch.object(
            project_class,
            "_reprocess_failed_deliveries_fake",
            create=True,
            return_value="done",
        ), patch.object(
            project_class,
            "_get_api_token_key_fake",
            create=True,
            return_value=TOKEN_KEY,
        ), trap_jobs() as trap:
            self.Project._cron_reprocess_failed_deliveries()
        return trap.enqueued_jobs

    def test_cron_enqueues_one_job_per_repository(self):
        self.set_param(TOKEN_KEY, "s3cr3t-t0k3n")
        # Same repository as the main URL of the GitLab project, which
        # carries the trailing .git
        self.github_project.git_dev_project_url = f"{GITLAB_REPO_URL}/"
        jobs = self._run_cron()
        self.assertEqual(
            sorted(job.args[0] for job in jobs), [GITHUB_REPO_URL, GITLAB_REPO_URL]
        )
        for job in jobs:
            self.assertEqual(job.method_name, "_reprocess_failed_deliveries")
            self.assertEqual(job.channel, "root.project_git")
            self.assertEqual(
                job.identity_key, f"project_git.delivery_recovery:{job.args[0]}"
            )

    def test_cron_skips_repositories_without_token(self):
        for token in (False, "token"):
            self.set_param(TOKEN_KEY, token)
            with self.subTest(token=token):
                # The level by number: Odoo gives the "INFO" name to its
                # own, higher, RUNBOT level
                with self.assertLogs(LOGGER, logging.INFO) as logs:
                    self.assertFalse(self._run_cron())
                # One line per parameter, not per repository
                self.assertEqual(len(logs.output), 1)
                self.assertIn(TOKEN_KEY, logs.output[0])
                self.assertIn("skipped 2 repositories", logs.output[0])

    def test_cron_skips_platforms_without_recovery(self):
        self.set_param(TOKEN_KEY, "s3cr3t-t0k3n")
        self.assertFalse(self._run_cron(platform="other"))

    def test_job_dispatches_to_the_platform(self):
        project_class = type(self.Project)
        with patch.object(
            project_class, "_get_url_platform", return_value="fake"
        ), patch.object(
            project_class,
            "_reprocess_failed_deliveries_fake",
            create=True,
            return_value="done",
        ) as reprocess:
            result = self.Project._reprocess_failed_deliveries(GITHUB_REPO_URL)
        reprocess.assert_called_once_with(GITHUB_REPO_URL)
        self.assertEqual(result, "done")

    def _select_ids_to_resend(self, *log, **kwargs):
        """Ids selected from a delivery log given as (event, status) pairs,
        oldest first: the id of an attempt is its position in the log."""
        attempts = [
            {"id": index, "event_key": event_key, "status_code": status_code}
            for index, (event_key, status_code) in enumerate(log, start=1)
        ]
        attempts.reverse()
        return [
            attempt["id"]
            for attempt in self.Project._select_deliveries_to_resend(
                attempts=attempts, secret_key=SECRET_KEY, **kwargs
            )
        ]

    def test_select_events_never_delivered(self):
        """Only the events that Odoo never accepted are resent. One accepted
        attempt is enough, even when a later one failed: the platform keeps
        the failed attempts in its log, and the event must not be resent at
        every run."""
        self.assertEqual(self._select_ids_to_resend(), [])
        self.assertEqual(self._select_ids_to_resend(("a", 200)), [])
        # Failed, then recovered
        self.assertEqual(self._select_ids_to_resend(("a", 502), ("a", 200)), [])
        # Delivered, then failed when resent by hand
        self.assertEqual(
            self._select_ids_to_resend(("a", 200), ("a", 502), ("b", 200)), []
        )
        # The last attempt is the one to resend. The event tried least
        # recently goes first, so "a" cannot hold back "b".
        # "c" was accepted, so Odoo is reachable: without it, only one
        # event would be resent, as a probe
        self.assertEqual(
            self._select_ids_to_resend(("a", 0), ("b", 500), ("a", 401), ("c", 200)),
            [2, 3],
        )

    def test_select_is_limited_per_run(self):
        """A run resends a limited number of events, starting from the
        oldest ones: GitLab limits the resends per minute. The next runs
        take care of the others.

        The log has two failed events more than the limit: only the first
        ones are selected, and the last two are left out. The final accepted
        delivery tells that Odoo is reachable, so there is no probe."""
        failures = [
            (f"event {index}", 502) for index in range(MAX_RESENT_DELIVERIES + 2)
        ]
        self.assertEqual(
            self._select_ids_to_resend(*failures, ("ok", 200)),
            list(range(1, MAX_RESENT_DELIVERIES + 1)),
        )

    def test_select_probe_when_last_delivery_failed(self):
        """When the last delivery failed, Odoo may still be unreachable: a
        single event is resent as a probe, to avoid a series of failures
        (GitLab disables the webhooks that keep failing). If Odoo accepts
        it, the last delivery is no longer a failed one, and the next run
        resends the others."""
        log = [("a", 502), ("b", 502), ("c", 0)]
        self.assertEqual(self._select_ids_to_resend(*log), [1])
        # The caller knows that Odoo is reachable again
        self.assertEqual(self._select_ids_to_resend(*log, reachable=True), [1, 2, 3])

    def test_select_after_missing_secret(self):
        """Odoo answers 503 when the webhook secret is not configured. The
        recovery can read the parameter by itself, so it does not need a
        probe: it resends nothing while the secret is missing, and all the
        events once it is set."""
        log = [("a", 503), ("b", 503)]
        # Without a configured secret, no delivery is selected
        self.assertEqual(self._select_ids_to_resend(*log), [])
        self.set_param(SECRET_KEY, "token")
        self.assertEqual(self._select_ids_to_resend(*log), [])
        # Configured in the meantime: no need for a probe
        self.set_param(SECRET_KEY, "s3cr3t")
        self.assertEqual(self._select_ids_to_resend(*log), [1, 2])
