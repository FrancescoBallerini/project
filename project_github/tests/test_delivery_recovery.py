# Copyright 2026 Francesco Ballerini
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html).

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from github import GithubException, RateLimitExceededException
from github.GithubException import BadCredentialsException
from github.HookDelivery import HookDeliverySummary

from odoo.tools import mute_logger

from ..models.project_git_auth import ProjectGitAuth
from .common import ProjectGithubCase

REPO_URL = "https://github.com/acme/webhook-demo"
API_URL = "https://api.github.com/repos/acme/webhook-demo"
HOOK_URL = "https://odoo.example.com/project_git/webhook/"
# Made-up id of the mocked webhook
HOOK_ID = 7
# Made-up guids: GitHub gives one to each event, and all the attempts to
# deliver the event share it
GUID_A = "aaaaaaaa-242f-11e5-81e1-aaaaaaaaaaaa"
GUID_B = "bbbbbbbb-242f-11e5-81e1-bbbbbbbbbbbb"
GUID_C = "cccccccc-242f-11e5-81e1-cccccccccccc"
GUID_D = "dddddddd-242f-11e5-81e1-dddddddddddd"
GUID_E = "eeeeeeee-242f-11e5-81e1-eeeeeeeeeeee"
LOGGER = "odoo.addons.project_github.models.project_project"


class TestDeliveryRecoveryGithub(ProjectGithubCase):
    """Recovery of the failed deliveries through the GitHub API. What to
    resend is chosen by the base, and tested there."""

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param(
            "web.base.url", "https://odoo.example.com"
        )
        self.hook = SimpleNamespace(id=HOOK_ID, active=True, config={"url": HOOK_URL})
        self.repo = MagicMock(name="github_repo", url=API_URL)
        self.repo.get_hooks.return_value = [
            SimpleNamespace(id=1, active=True, config={"url": "https://ci.test/"}),
            self.hook,
        ]
        self.request = self.repo.requester.requestJsonAndCheck

    def _set_deliveries(self, *deliveries):
        """Delivery log from (id, guid, status, age in days) tuples, most
        recent first. Real PyGithub objects, with the dates in the format
        sent by GitHub (nanoseconds)."""
        now = datetime.utcnow().replace(microsecond=0)
        self.repo.get_hook_deliveries.return_value = [
            HookDeliverySummary(
                requester=MagicMock(is_not_lazy=True),
                headers={},
                attributes={
                    "id": id_delivery,
                    "guid": guid,
                    "status_code": status_code,
                    "delivered_at": (now - timedelta(days=age)).isoformat()
                    + ".099460025Z",
                },
            )
            for id_delivery, guid, status_code, age in deliveries
        ]

    def _reprocess(self):
        """Run the recovery of the repository against the mocked GitHub, and
        return its outcome."""
        client = MagicMock(name="github_client")
        client.get_repo.return_value = self.repo
        with patch.object(ProjectGitAuth, "_connect_github", return_value=client):
            return self.env["project.project"]._reprocess_failed_deliveries(REPO_URL)

    def _resent_ids(self):
        """Ids of the deliveries that GitHub was asked to redeliver, in order."""
        prefix = f"{API_URL}/hooks/{HOOK_ID}/deliveries/"
        ids = []
        for call in self.request.call_args_list:
            verb, url = call.args
            self.assertEqual(verb, "POST")
            self.assertTrue(url.startswith(prefix) and url.endswith("/attempts"), url)
            ids.append(int(url.removeprefix(prefix).removesuffix("/attempts")))
        return ids

    def test_redeliver_failed_events(self):
        """The log of GitHub is read correctly: the attempts with the same guid
        are one event, a delivery without status got no answer, and the ones
        older than 3 days are ignored, as GitHub cannot redeliver them. Only
        the events never accepted are redelivered, the oldest first."""
        self._set_deliveries(
            # Accepted at the first attempt
            (16, GUID_A, 200, 0),
            # B: failed (12), then accepted. C: failed twice (11 and 14)
            (15, GUID_B, 200, 0),
            (14, GUID_C, 502, 0),
            (13, GUID_D, None, 1),  # No answer from Odoo
            (12, GUID_B, 502, 1),
            (11, GUID_C, 502, 1),
            (10, GUID_E, 502, 4),  # No longer redeliverable
        )
        result = self._reprocess()
        self.repo.get_hook_deliveries.assert_called_once_with(HOOK_ID)
        self.assertEqual(self._resent_ids(), [13, 14])
        self.assertEqual(result, "Deliveries resent: 2, refused by the platform: 0")

    def test_missing_or_inactive_webhook(self):
        """Without an active webhook to this Odoo there is nothing to recover:
        the job says so, and does not read the delivery log. An inactive
        webhook was switched off by hand, so it is left alone."""
        self.hook.active = False
        self.assertIn("No active webhook", self._reprocess())
        self.repo.get_hooks.return_value = []
        self.assertIn("No active webhook", self._reprocess())
        self.repo.get_hook_deliveries.assert_not_called()

    def test_refused_delivery_does_not_stop_the_others(self):
        """GitHub can refuse a single delivery (422): it is counted in the
        outcome of the job, and the next ones are still redelivered."""
        self._set_deliveries(
            (3, GUID_C, 200, 0), (2, GUID_B, 502, 0), (1, GUID_A, 502, 0)
        )
        self.request.side_effect = [
            GithubException(422, {"message": "Validation Failed"}, None),
            ({}, None),
        ]
        result = self._reprocess()
        self.assertEqual(self._resent_ids(), [1, 2])
        self.assertEqual(result, "Deliveries resent: 1, refused by the platform: 1")

    @mute_logger(LOGGER, "odoo.addons.project_github.models.project_git_auth")
    def test_configuration_errors_end_the_job_with_a_message(self):
        """A wrong repository URL, token or permission does not solve itself.
        The job ends with a message that tells what to fix: if it failed,
        there would be one more failed job every hour."""
        for error, message in (
            (
                GithubException(404, {"message": "Not Found"}, None),
                'cannot find the repository "acme/webhook-demo"',
            ),
            (
                BadCredentialsException(401, {"message": "Bad credentials"}, None),
                "project_github.token",
            ),
            (GithubException(403, {"message": "Forbidden"}, None), "admin:repo_hook"),
        ):
            with self.subTest(status=error.status):
                self.repo.get_hooks.side_effect = error
                self.assertIn(message, self._reprocess())

    @mute_logger(LOGGER)
    def test_missing_write_permission_stops_the_run(self):
        """A token with read permission only can read the log, but cannot
        redeliver. All the deliveries would be refused (403), so the run stops
        at the first one and the job tells which permission is needed."""
        self._set_deliveries(
            (3, GUID_C, 200, 0), (2, GUID_B, 502, 0), (1, GUID_A, 502, 0)
        )
        self.request.side_effect = GithubException(403, {"message": "Forbidden"}, None)
        self.assertIn("read and write", self._reprocess())
        self.assertEqual(self._resent_ids(), [1])

    def test_temporary_errors_fail_the_job(self):
        """A server error or the rate limit are temporary, and there is nothing
        to fix in the configuration: the job fails with the original error.
        The rate limit is also a 403, like a missing permission, but it must
        not be reported as one."""
        for error in (
            GithubException(502, {"message": "Bad Gateway"}, None),
            RateLimitExceededException(403, {"message": "Rate limit"}, None),
        ):
            with self.subTest(status=error.status):
                self.repo.get_hooks.side_effect = error
                with self.assertRaises(type(error)):
                    self._reprocess()
