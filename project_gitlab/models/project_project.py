# Copyright 2018, Jarsa
# Copyright 2026 Francesco Ballerini
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html).

import logging
import textwrap
from urllib.parse import urlparse

from gitlab.exceptions import GitlabError

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .project_git_auth import SIGNING_SECRET_PREFIX

_logger = logging.getLogger(__name__)


class ProjectProject(models.Model):
    _inherit = "project.project"

    gitlab_ci_available = fields.Boolean(
        compute="_compute_gitlab_ci_available",
        help="Technical field showing the CI job retry button: whether "
        "one of the repository URLs of the project is hosted on GitLab",
    )

    @api.depends("git_project_url", "git_dev_project_url")
    def _compute_gitlab_ci_available(self):
        for project in self:
            project.gitlab_ci_available = any(
                project._is_gitlab_repository_url(project_url)
                for project_url in (
                    project.git_project_url,
                    project.git_dev_project_url,
                )
            )

    @api.model
    def _is_gitlab_repository_url(self, project_url):
        """Whether the repository URL is hosted on GitLab."""
        if not project_url:
            return False
        # gitlab.com and the self-hosted instances carrying "gitlab" in
        # the host name
        if "gitlab" in urlparse(project_url).netloc:
            return True
        # Self-hosted instance on a custom domain: nothing in the URL
        # says GitLab, so the configured API token sysparam of its
        # instance root is what declares the host as a GitLab one
        return bool(
            self.env["ir.config_parameter"]
            .sudo()
            .get_param(self._get_api_token_key_gitlab(project_url))
        )

    @api.model
    def _get_url_platform(self, project_url):
        # Catch-all claim: any host no other platform recognizes is
        # treated as a GitLab instance (claim after super())
        return super()._get_url_platform(project_url) or "gitlab"

    @api.model
    def _get_api_token_key_gitlab(self, project_url):
        """System parameter of the API token of the GitLab instance
        hosting the repository."""
        git_auth = self.env["project.git.auth"]
        return "project_gitlab.token." + git_auth._get_gitlab_instance_root(project_url)

    @api.model
    def _get_webhook_secret_key_gitlab(self, project_url):
        """System parameter of the webhook secret of the GitLab instance
        hosting the repository."""
        git_auth = self.env["project.git.auth"]
        return "project_gitlab.webhook_secret." + git_auth._get_gitlab_instance_root(
            project_url
        )

    def _create_project_webhook_gitlab(self, project_url):
        git_auth = self.env["project.git.auth"]
        gl = git_auth._connect_gitlab(url=project_url)
        webhook_secret = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param(self._get_webhook_secret_key_gitlab(project_url))
        )
        # The secret format selects the hook attribute: a signing
        # token (whsec_, GitLab >= 19.1) or the legacy plain secret
        secret_attribute = (
            "signing_token"
            if webhook_secret and webhook_secret.startswith(SIGNING_SECRET_PREFIX)
            else "token"
        )
        odoo_url = self._get_webhook_url()
        try:
            gitlab_project = gl.projects.get(self._git_project_path(project_url))
            # get_all: the first page alone may miss the stale hook
            for hook in gitlab_project.hooks.list(get_all=True):
                if self._is_webhook_url(hook.url):
                    hook.delete()
            gitlab_project.hooks.create(
                {
                    "url": odoo_url,
                    "push_events": True,
                    "merge_requests_events": True,
                    "pipeline_events": True,
                    "enable_ssl_verification": True,
                    # Needed by the recovery of the failed deliveries (see
                    # _is_delivery_log_complete_gitlab)
                    "log_successful_deliveries": True,
                    "log_failed_deliveries": True,
                    secret_attribute: webhook_secret,
                }
            )
        except GitlabError as err:
            raise git_auth._gitlab_api_user_error(err, project_url) from err

    def action_open_ci_job_retry_gitlab(self):
        """Open the CI job retry wizard on the first project repository
        hosted on GitLab (production first, same rule that shows the
        button)."""
        self.ensure_one()
        repository = False
        for candidate, project_url in (
            ("production", self.git_project_url),
            ("development", self.git_dev_project_url),
        ):
            if self._is_gitlab_repository_url(project_url):
                repository = candidate
                break
        # The CI job retry is a GitLab-only feature
        if not repository:
            raise UserError(
                _("The CI job retry is available on GitLab repositories only.")
            )
        wizard = self.env["project.gitlab.ci.job.retry"].create(
            {"project_id": self.id, "git_project_url_type": repository}
        )
        return wizard.action_load_jobs()

    @api.model
    def _reprocess_failed_deliveries_gitlab(self, project_url):
        """Ask GitLab to resend the events that Odoo did not accept, and
        re-enable the webhook if GitLab disabled it (see
        _cron_reprocess_failed_deliveries)."""
        gl = self.env["project.git.auth"]._connect_gitlab(url=project_url)
        try:
            gitlab_project = gl.projects.get(self._git_project_path(project_url))
            hook = next(
                (
                    hook
                    for hook in gitlab_project.hooks.list(get_all=True)
                    if self._is_webhook_url(hook.url)
                ),
                None,
            )
            if not hook:
                return self._get_webhook_not_found_message()
            # python-gitlab does not wrap the endpoints used below
            # (events, resend, test): they are called by path
            hook_path = f"/projects/{gitlab_project.id}/hooks/{hook.id}"
            # GitLab disables a webhook after repeated failures, and sends
            # nothing while it is disabled. Old servers have no status.
            is_disabled = getattr(hook, "alert_status", "executable") != "executable"
            if is_disabled:
                error_message = self._reenable_webhook_gitlab(gl, hook_path)
                if error_message:
                    # Still disabled: a resend would not leave GitLab
                    return error_message
            try:
                if self._is_delivery_log_complete_gitlab(hook):
                    attempts = self._get_delivery_attempts_gitlab(gl, hook_path, hook)
                    deliveries = self._select_deliveries_to_resend(
                        attempts=attempts,
                        secret_key=self._get_webhook_secret_key_gitlab(project_url),
                        # Odoo has just accepted the test that re-enabled it
                        reachable=is_disabled,
                    )
                    summary = self._resend_deliveries_gitlab(gl, hook_path, deliveries)
                else:
                    summary = _(
                        "GitLab does not log all the deliveries of the webhook, so "
                        "the ones to recover are unknown: enable both the "
                        "successful and the failed deliveries under Delivery "
                        "logging, in the webhook settings on GitLab."
                    )
                    _logger.warning("%s: %s", project_url, summary)
            except GitlabError as err:
                # The project and the webhook exist: the endpoint does not
                if err.response_code != 404:
                    raise
                summary = _(
                    "This GitLab server cannot resend the failed deliveries: "
                    "GitLab 17.4 or later is required."
                )
                _logger.info("%s: %s", project_url, summary)
            if is_disabled:
                return _("Webhook re-enabled. %s", summary)
            return summary
        except GitlabError as err:
            if err.response_code not in (401, 403, 404):
                raise
            # A configuration problem does not solve itself: the job ends
            # with an explanation, instead of adding a failed job per hour
            return self._get_delivery_recovery_error_gitlab(err, project_url)

    @api.model
    def _reenable_webhook_gitlab(self, gl, hook_path):
        """Re-enable a webhook disabled by GitLab. The only way is a test
        delivery accepted by Odoo. GitLab sends the last push of the
        default branch: processing it again has no effect.

        :return: the reason why the webhook is still disabled, if any
        """
        try:
            gl.http_post(f"{hook_path}/test/push_events")
        except GitlabError as err:
            if err.response_code == 404:
                message = _(
                    "The webhook is disabled, and this GitLab server cannot "
                    "re-enable it by API: GitLab 16.11 or later is required. "
                    "Test the webhook from its page on GitLab."
                )
            elif err.response_code == 422:
                message = _(
                    "The webhook is disabled and its test failed (%s): it will "
                    "be tested again by the next run.",
                    # GitLab reports the whole body answered by the
                    # endpoint, e.g. the HTML error page of a proxy
                    textwrap.shorten(str(err.error_message), width=200),
                )
            else:
                raise
            _logger.warning("%s: %s", hook_path, message)
            return message
        return False

    @api.model
    def _is_delivery_log_complete_gitlab(self, hook):
        """Whether GitLab logs all the deliveries of the webhook. Without
        the successful ones, a recovered event would look like a lost one,
        and it would be resent at every run.

        Since GitLab 19.7 the log can be turned off, and a new webhook
        only logs the failed deliveries by default. Older servers have no
        such settings, and log everything.
        https://docs.gitlab.com/user/project/integrations/webhooks/#turn-delivery-logs-on-or-off-for-a-webhook
        """
        return getattr(hook, "log_successful_deliveries", True) and getattr(
            hook, "log_failed_deliveries", True
        )

    @api.model
    def _get_delivery_attempts_gitlab(self, gl, hook_path, hook):
        """Delivery log of the webhook (last 7 days), in the format
        expected by _select_deliveries_to_resend."""
        attempts = []
        # Most recent first. No per_page: this endpoint accepts at most
        # its default (20). No status filter: it cannot select the
        # deliveries without an HTTP answer.
        for event in gl.http_list(f"{hook_path}/events", iterator=True):
            if not self._is_event_resendable_gitlab(event, hook):
                continue
            headers = event.get("request_headers") or {}
            # "internal error" when GitLab got no HTTP answer
            status = str(event.get("response_status"))
            attempts.append(
                {
                    "id": event["id"],
                    # A resend keeps the idempotency key of the original
                    # delivery
                    "event_key": headers.get("Idempotency-Key")
                    or headers.get("X-Gitlab-Event-UUID")
                    or event["id"],
                    "status_code": int(status) if status.isdigit() else 0,
                }
            )
        return attempts

    @api.model
    def _is_event_resendable_gitlab(self, event, hook):
        """GitLab refuses to resend an event sent to a previous URL of the
        webhook, or whose body was not logged (e.g. too large). Leave them
        out: they would take the place of the recoverable ones at every
        run."""
        return event.get("url") == hook.url and event.get("request_data") not in (
            {},
            {"oversize": True},
            {"non_object": True},
        )

    @api.model
    def _resend_deliveries_gitlab(self, gl, hook_path, deliveries):
        resent = refused = 0
        for delivery in deliveries:
            try:
                gl.http_post(f"{hook_path}/events/{delivery['id']}/resend")
                resent += 1
            except GitlabError as err:
                # Only this delivery is refused, or Odoo did not answer:
                # go on with the others. Any other error (missing
                # permission, rate limit...) concerns all of them.
                if err.response_code != 422:
                    raise
                _logger.info(
                    "GitLab could not resend %s/events/%s: %s",
                    hook_path,
                    delivery["id"],
                    err.error_message,
                )
                refused += 1
        return self._get_delivery_recovery_summary(resent=resent, refused=refused)

    @api.model
    def _get_delivery_recovery_error_gitlab(self, err, project_url):
        """Actionable text for a configuration problem met by the
        recovery."""
        if err.response_code != 403:
            git_auth = self.env["project.git.auth"]
            return str(git_auth._gitlab_api_user_error(err, project_url))
        message = _(
            "GitLab denied the access to the webhooks of %(url)s: the token of "
            "the %(key)s system parameter needs the api scope and at least the "
            "Maintainer role on the project.",
            url=project_url,
            key=self._get_api_token_key_gitlab(project_url),
        )
        _logger.warning(message)
        return message
