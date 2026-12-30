# Copyright 2018, Jarsa
# Copyright 2026 Francesco Ballerini
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html).

import logging
from datetime import datetime, timedelta
from urllib.parse import urlparse

from github import GithubException, RateLimitExceededException

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# GitHub keeps the deliveries, and can redeliver them, for 3 days.
# https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks
DELIVERY_RETENTION = timedelta(days=3)


class ProjectProject(models.Model):
    _inherit = "project.project"

    github_ci_available = fields.Boolean(
        compute="_compute_github_ci_available",
        help="Technical field showing the CI job retry button: whether "
        "one of the repository URLs of the project is hosted on GitHub",
    )

    @api.depends("git_project_url", "git_dev_project_url")
    def _compute_github_ci_available(self):
        for project in self:
            project.github_ci_available = any(
                project._is_github_repository_url(project_url)
                for project_url in (
                    project.git_project_url,
                    project.git_dev_project_url,
                )
            )

    @api.model
    def _is_github_repository_url(self, project_url):
        """Whether the repository URL is hosted on GitHub: github.com
        only, like the GitHub connection (no Enterprise base URL)."""
        if not project_url:
            return False
        return urlparse(project_url).netloc in ("github.com", "www.github.com")

    @api.model
    def _get_url_platform(self, project_url):
        # Specific claim: the GitHub connection supports github.com
        # only, no Enterprise base URL (claim before super())
        if self._is_github_repository_url(project_url):
            return "github"
        return super()._get_url_platform(project_url)

    def action_open_ci_job_retry_github(self):
        """Open the CI job retry wizard on the first project repository
        hosted on GitHub (production first, same rule that shows the
        button)."""
        self.ensure_one()
        repository = False
        for candidate, project_url in (
            ("production", self.git_project_url),
            ("development", self.git_dev_project_url),
        ):
            if self._is_github_repository_url(project_url):
                repository = candidate
                break
        # This CI job retry is a GitHub-only feature
        if not repository:
            raise UserError(
                _("The CI job retry is available on GitHub repositories only.")
            )
        wizard = self.env["project.github.ci.job.retry"].create(
            {"project_id": self.id, "git_project_url_type": repository}
        )
        return wizard.action_load_jobs()

    @api.model
    def _get_api_token_key_github(self, project_url=None):
        """System parameter of the API token: a single one, as the bridge
        supports github.com only."""
        return "project_github.token"

    @api.model
    def _get_webhook_secret_key_github(self, project_url=None):
        """System parameter of the webhook secret (see
        _get_api_token_key_github)."""
        return "project_github.webhook_secret"

    def _create_project_webhook_github(self, project_url):
        git_auth = self.env["project.git.auth"]
        github_client = git_auth._connect_github()
        odoo_url = self._get_webhook_url()
        try:
            github_repo = github_client.get_repo(self._git_project_path(project_url))
            for hook in github_repo.get_hooks():
                if self._is_webhook_url(hook.config.get("url")):
                    hook.delete()
            github_repo.create_hook(
                # The secret signs the payload (X-Hub-Signature-256), which
                # is how the controller authorizes and recognizes GitHub
                # events
                name="web",
                config={
                    "url": odoo_url,
                    "content_type": "json",
                    "secret": self.env["ir.config_parameter"]
                    .sudo()
                    .get_param(self._get_webhook_secret_key_github(project_url)),
                    "insecure_ssl": "0",
                },
                events=["push", "pull_request"],
                active=True,
            )
        except GithubException as err:
            raise git_auth._github_api_user_error(err, project_url) from err

    @api.model
    def _reprocess_failed_deliveries_github(self, project_url):
        """Ask GitHub to redeliver the events that Odoo did not accept
        (see _cron_reprocess_failed_deliveries)."""
        github_client = self.env["project.git.auth"]._connect_github()
        try:
            github_repo = github_client.get_repo(self._git_project_path(project_url))
            # An inactive webhook was switched off by hand: leave it alone
            hook = next(
                (
                    hook
                    for hook in github_repo.get_hooks()
                    if hook.active and self._is_webhook_url(hook.config.get("url"))
                ),
                None,
            )
            if not hook:
                return self._get_webhook_not_found_message()
            deliveries = self._select_deliveries_to_resend(
                attempts=self._get_delivery_attempts_github(github_repo, hook),
                secret_key=self._get_webhook_secret_key_github(project_url),
            )
            return self._resend_deliveries_github(github_repo, hook, deliveries)
        except RateLimitExceededException:
            # Also a 403, but temporary: let the job fail
            raise
        except GithubException as err:
            if err.status not in (401, 403, 404):
                raise
            # A configuration problem does not solve itself: the job ends
            # with an explanation, instead of adding a failed job per hour
            return self._get_delivery_recovery_error_github(err, project_url)

    @api.model
    def _get_delivery_attempts_github(self, github_repo, hook):
        """Delivery log of the webhook, in the format expected by
        _select_deliveries_to_resend."""
        oldest_date = datetime.utcnow() - DELIVERY_RETENTION
        attempts = []
        # Most recent first
        for delivery in github_repo.get_hook_deliveries(hook.id):
            # Not delivery.delivered_at: GitHub sends the UTC date with
            # nanoseconds, which PyGithub cannot parse on Python < 3.11.
            # Up to the seconds is enough here.
            delivered_at = delivery.raw_data["delivered_at"][:19]
            if datetime.fromisoformat(delivered_at) < oldest_date:
                break
            attempts.append(
                {
                    "id": delivery.id,
                    # A redelivery keeps the guid of the original delivery
                    "event_key": delivery.guid or delivery.id,
                    "status_code": delivery.status_code or 0,
                }
            )
        return attempts

    @api.model
    def _resend_deliveries_github(self, github_repo, hook, deliveries):
        resent = refused = 0
        for delivery in deliveries:
            try:
                # PyGithub does not wrap the redelivery endpoint, so the
                # request goes through its requester
                github_repo.requester.requestJsonAndCheck(
                    "POST",
                    f"{github_repo.url}/hooks/{hook.id}/deliveries/"
                    f"{delivery['id']}/attempts",
                )
                resent += 1
            except GithubException as err:
                # Only this delivery is refused (e.g. no longer in the
                # log): go on with the others. Any other error (missing
                # permission, rate limit...) concerns all of them.
                if err.status not in (400, 404, 422):
                    raise
                _logger.info(
                    "GitHub refused to redeliver %s on %s: %s",
                    delivery["id"],
                    github_repo.url,
                    err,
                )
                refused += 1
        return self._get_delivery_recovery_summary(resent=resent, refused=refused)

    @api.model
    def _get_delivery_recovery_error_github(self, err, project_url):
        """Actionable text for a configuration problem met by the
        recovery."""
        if err.status != 403:
            git_auth = self.env["project.git.auth"]
            return str(git_auth._github_api_user_error(err, project_url))
        message = _(
            "GitHub denied the access to the webhooks of %(url)s: the token of "
            "the %(key)s system parameter needs the Webhooks read and write "
            "permission (fine-grained token) or the admin:repo_hook scope "
            "(classic token).",
            url=project_url,
            key=self._get_api_token_key_github(project_url),
        )
        _logger.warning(message)
        return message
