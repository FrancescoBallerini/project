# Copyright 2026 Francesco Ballerini
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html).

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from gitlab.exceptions import (
    GitlabAuthenticationError,
    GitlabError,
    GitlabHttpError,
)

from odoo.tools import mute_logger

from ..models.project_git_auth import ProjectGitAuth
from .common import GITLAB_INSTANCE_ROOT, GITLAB_REPO_URL, ProjectGitlabCase

HOOK_URL = "https://odoo.example.com/project_git/webhook/"
# Made-up ids of the mocked project and webhook
PROJECT_ID = 42
HOOK_ID = 7
# Made-up idempotency keys: GitLab gives one to each event, and all the
# attempts to deliver the event share it
KEY_A = "aaaaaaaa-242f-11e5-81e1-aaaaaaaaaaaa"
KEY_B = "bbbbbbbb-242f-11e5-81e1-bbbbbbbbbbbb"
KEY_C = "cccccccc-242f-11e5-81e1-cccccccccccc"
KEY_D = "dddddddd-242f-11e5-81e1-dddddddddddd"
KEY_E = "eeeeeeee-242f-11e5-81e1-eeeeeeeeeeee"
KEY_F = "ffffffff-242f-11e5-81e1-ffffffffffff"
HOOK_PATH = f"/projects/{PROJECT_ID}/hooks/{HOOK_ID}"
LOGGER = "odoo.addons.project_gitlab.models.project_project"


class TestDeliveryRecoveryGitlab(ProjectGitlabCase):
    """Recovery of the failed deliveries through the GitLab API. What to
    resend is chosen by the base, and tested there."""

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param(
            "web.base.url", "https://odoo.example.com"
        )
        self.hook = SimpleNamespace(id=HOOK_ID, url=HOOK_URL, alert_status="executable")
        self.client = MagicMock(name="gitlab_client")
        self.gitlab_repo = self.client.projects.get.return_value
        self.gitlab_repo.id = PROJECT_ID
        self.gitlab_repo.hooks.list.return_value = [
            SimpleNamespace(id=1, url="https://ci.example.com/hook"),
            self.hook,
        ]

    @staticmethod
    def _event(id_event, key, status, **values):
        """Entry of the webhook log, as returned by the GitLab API. The status is
        a string, and the key is shared by all the attempts of an event."""
        return {
            "id": id_event,
            "url": HOOK_URL,
            "request_headers": {"Idempotency-Key": key},
            "request_data": {"object_kind": "push"},
            "response_status": status,
            **values,
        }

    def _reprocess(self):
        """Run the recovery of the repository against the mocked GitLab, and
        return its outcome."""
        with patch.object(ProjectGitAuth, "_connect_gitlab", return_value=self.client):
            return self.env["project.project"]._reprocess_failed_deliveries(
                GITLAB_REPO_URL
            )

    def _posted_paths(self):
        """API paths called with a POST (resends and webhook tests), in order."""
        return [call.args[0] for call in self.client.http_post.call_args_list]

    def test_resend_failed_events(self):
        """The log of GitLab is read correctly: the attempts with the same key
        are one event, and "internal error" means that GitLab got no answer.
        Only the events never accepted are resent, the oldest first. The ones
        that GitLab would refuse in any case are left out."""
        self.client.http_list.return_value = [
            # Accepted at the first attempt
            self._event(9, KEY_A, "200"),
            # B: failed (5), then accepted. C: failed twice (4 and 7)
            self._event(8, KEY_B, "201"),
            self._event(7, KEY_C, "502"),
            self._event(6, KEY_D, "internal error"),  # No answer from Odoo
            self._event(5, KEY_B, "internal error"),
            self._event(4, KEY_C, "502"),
            # Refused by GitLab whatever happens, as sent to an old URL or
            # too large: not even tried
            self._event(3, KEY_E, "502", url="https://old.example.com/"),
            self._event(2, KEY_F, "502", request_data={"oversize": True}),
            # Without idempotency key: the event UUID, then the id
            self._event(1, None, "502", request_headers={"X-Gitlab-Event-UUID": KEY_B}),
            self._event(0, None, "502", request_headers=None),
        ]
        result = self._reprocess()
        self.client.http_list.assert_called_once_with(
            f"{HOOK_PATH}/events", iterator=True
        )
        self.assertEqual(
            self._posted_paths(),
            [f"{HOOK_PATH}/events/{id_event}/resend" for id_event in (0, 6, 7)],
        )
        self.assertEqual(result, "Deliveries resent: 3, refused by the platform: 0")

    def test_missing_webhook(self):
        """Without a webhook to this Odoo there is nothing to recover: the job
        says so, and does not read the delivery log."""
        self.gitlab_repo.hooks.list.return_value = []
        self.assertIn("No active webhook", self._reprocess())
        self.client.http_list.assert_not_called()

    def test_disabled_webhook_is_reenabled(self):
        """GitLab disables a webhook that keeps failing, for some time or for
        good. The recovery sends a test delivery first: when Odoo accepts it,
        GitLab enables the webhook again, and the failed events are resent in
        the same run."""
        # The last deliveries failed, but Odoo has just accepted the test:
        # no probe
        self.client.http_list.return_value = [
            self._event(2, KEY_B, "502"),
            self._event(1, KEY_A, "502"),
        ]
        for alert_status in ("disabled", "temporarily_disabled"):
            with self.subTest(alert_status=alert_status):
                self.hook.alert_status = alert_status
                self.client.http_post.reset_mock()
                result = self._reprocess()
                self.assertEqual(
                    self._posted_paths(),
                    [
                        f"{HOOK_PATH}/test/push_events",
                        f"{HOOK_PATH}/events/1/resend",
                        f"{HOOK_PATH}/events/2/resend",
                    ],
                )
                self.assertIn("Webhook re-enabled", result)

    @mute_logger(LOGGER)
    def test_webhook_still_disabled(self):
        """When the webhook cannot be re-enabled, nothing is resent and the job
        tells why: Odoo did not accept the test (422), or the GitLab server is
        too old to run it by API (404). A long error is shortened."""
        self.hook.alert_status = "disabled"
        for status, message in ((422, "test failed"), (404, "GitLab 16.11")):
            with self.subTest(status=status):
                # The error can be a whole HTML page
                self.client.http_post.side_effect = GitlabHttpError(
                    "<p>error</p> " * 500, response_code=status
                )
                result = self._reprocess()
                self.assertIn(message, result)
                self.assertLess(len(result), 400)
        self.client.http_list.assert_not_called()

    @mute_logger(LOGGER)
    def test_incomplete_delivery_log(self):
        """GitLab can be set to log only a part of the deliveries. The events
        to recover are unknown, so nothing is resent and the job tells which
        setting to change. A disabled webhook is re-enabled anyway."""
        self.hook.log_successful_deliveries = False
        self.hook.log_failed_deliveries = True
        self.assertIn("Delivery logging", self._reprocess())
        self.hook.log_successful_deliveries = True
        self.hook.log_failed_deliveries = False
        self.assertIn("Delivery logging", self._reprocess())
        self.client.http_post.assert_not_called()
        self.hook.alert_status = "disabled"
        result = self._reprocess()
        self.assertIn("Webhook re-enabled", result)
        self.assertIn("Delivery logging", result)
        self.assertEqual(self._posted_paths(), [f"{HOOK_PATH}/test/push_events"])
        self.client.http_list.assert_not_called()

    def test_complete_delivery_log(self):
        """With both settings enabled, the failed events are resent as on the
        servers without these settings."""
        self.hook.log_successful_deliveries = True
        self.hook.log_failed_deliveries = True
        self.client.http_list.return_value = [self._event(1, KEY_A, "502")]
        self._reprocess()
        self.assertEqual(self._posted_paths(), [f"{HOOK_PATH}/events/1/resend"])

    def test_server_without_alert_status(self):
        """An old GitLab server does not tell whether the webhook is disabled:
        it is considered enabled, and no test delivery is sent."""
        del self.hook.alert_status
        self.client.http_list.return_value = []
        self._reprocess()
        self.client.http_post.assert_not_called()

    def test_server_without_events_api(self):
        """An old GitLab server has no API for the delivery log (404): the job
        tells which version is required, instead of failing."""
        self.client.http_list.side_effect = GitlabHttpError(
            "404 Not Found", response_code=404
        )
        self.assertIn("GitLab 17.4", self._reprocess())

    def test_refused_event_does_not_stop_the_others(self):
        """GitLab can refuse a single event (422): it is counted in the outcome
        of the job, and the next ones are still resent."""
        self.client.http_list.return_value = [
            self._event(3, KEY_C, "200"),
            self._event(2, KEY_B, "502"),
            self._event(1, KEY_A, "502"),
        ]
        self.client.http_post.side_effect = [
            GitlabHttpError("cannot be retried", response_code=422),
            {},
        ]
        result = self._reprocess()
        self.assertEqual(len(self._posted_paths()), 2)
        self.assertEqual(result, "Deliveries resent: 1, refused by the platform: 1")

    @mute_logger(LOGGER, "odoo.addons.project_gitlab.models.project_git_auth")
    def test_configuration_errors_end_the_job_with_a_message(self):
        """A wrong project URL, token or permission does not solve itself.
        The job ends with a message that tells what to fix: if it failed,
        there would be one more failed job every hour."""
        token_key = f"project_gitlab.token.{GITLAB_INSTANCE_ROOT}"
        for error, message in (
            (
                GitlabError("404 Project Not Found", response_code=404),
                'cannot find the project "acme/demo-repo"',
            ),
            (
                GitlabAuthenticationError("401 Unauthorized", response_code=401),
                token_key,
            ),
            (GitlabError("403 Forbidden", response_code=403), "Maintainer"),
        ):
            with self.subTest(status=error.response_code):
                self.gitlab_repo.hooks.list.side_effect = error
                self.assertIn(message, self._reprocess())

    def test_temporary_errors_fail_the_job(self):
        """A server error is temporary, and there is nothing to fix in the
        configuration: the job fails with the original error."""
        self.gitlab_repo.hooks.list.side_effect = GitlabError(
            "502 Bad Gateway", response_code=502
        )
        with self.assertRaises(GitlabError):
            self._reprocess()
