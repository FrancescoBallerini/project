# Copyright 2018, Jarsa
# Copyright 2026 Francesco Ballerini
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html).

import logging
from collections import Counter
from urllib.parse import urlparse

from odoo import _, api, fields, models

from .project_git_utils import WEBHOOK_ROUTE

_logger = logging.getLogger(__name__)

# Deliveries resent to one repository by a single recovery run: GitLab
# allows 5 resends per minute, the next runs take care of the others.
# https://docs.gitlab.com/api/project_webhooks/#resend-a-project-webhook-event
MAX_RESENT_DELIVERIES = 5


class ProjectProject(models.Model):
    _inherit = "project.project"

    git_project_url = fields.Char(
        string="Git Project URL",
        help="URL of the repository on the git hosting platform",
    )
    git_dev_project_url = fields.Char(
        string="Git Dev Project URL",
        help="URL of the repository on the git hosting platform",
    )

    def create_project_webhook(self):
        for project in self:
            if project.git_project_url:
                project._create_project_webhook(project.git_project_url)
            if project.git_dev_project_url:
                project._create_project_webhook(project.git_dev_project_url)
        return True

    @api.model
    def _git_project_path(self, project_url):
        """Namespace path of the repository as expected by the platform
        API, tolerating URLs with a trailing ``.git``."""
        return urlparse(project_url).path.strip("/").removesuffix(".git")

    @api.model
    def _get_url_platform(self, project_url):
        """Platform hosting the given repository URL.

        Each platform bridge claims its URLs along the detection chain:
        specific claims come before super() (e.g. GitHub recognizing its
        own host), catch-all claims after it (e.g. GitLab accepting any
        self-hosted instance). Without any bridge no platform is
        recognized.
        """
        return ""

    def _get_webhook_url(self):
        base_url = self.env["ir.config_parameter"].sudo().get_param(key="web.base.url")
        return base_url.strip("/") + WEBHOOK_ROUTE

    @api.model
    def _is_webhook_url(self, url):
        """Whether the URL set on a platform webhook is the one of this
        database. Odoo also serves the route without its trailing slash."""
        return (url or "").rstrip("/") == self._get_webhook_url().rstrip("/")

    def _create_project_webhook(self, project_url):
        platform = self._get_url_platform(project_url)
        if not hasattr(self, f"_create_project_webhook_{platform}"):
            _logger.warning(
                "No webhook deployment implementation for platform %r", platform
            )
            return
        getattr(self, f"_create_project_webhook_{platform}")(project_url)

    # ---- Recovery of the failed webhook deliveries ----

    @api.model
    def _cron_reprocess_failed_deliveries(self):
        """Enqueue one recovery job for each repository mapped on the
        projects.

        The platforms do not reliably retry a delivery that Odoo did not
        accept (Odoo down, unreachable, or answering with an HTTP error):
        the event would be lost. The jobs ask the platform to send it
        again, so that it goes through the webhook controller like any
        other event. The events already turned into a queue job are out
        of scope: queue_job has its own retries.
        """
        projects = self.search(
            [
                "|",
                ("git_project_url", "!=", False),
                ("git_dev_project_url", "!=", False),
            ]
        )
        # The same repository can be mapped on more projects, with or
        # without the trailing .git: one job is enough. A dict instead of
        # a set keeps the order.
        project_urls = dict.fromkeys(
            project_url.strip().rstrip("/").removesuffix(".git")
            for project in projects
            for project_url in (project.git_project_url, project.git_dev_project_url)
            if project_url
        )
        channel = self.env["project.git.utils"]._get_project_git_queue_job_channel()
        git_pull_request = self.env["project.git.pull.request"]
        platform_labels = dict(
            git_pull_request._fields["source"].get_description(self.env)["selection"]
        )
        missing_token_keys = Counter()
        for project_url in project_urls:
            platform = self._get_url_platform(project_url)
            # Platforms without a recovery implementation are skipped
            if not hasattr(self, f"_reprocess_failed_deliveries_{platform}"):
                continue
            # Without the API token the job could only fail, every hour:
            # do not create it
            token_key = getattr(self, f"_get_api_token_key_{platform}")(project_url)
            if not self.env["project.git.auth"]._is_token_param_set(token_key):
                missing_token_keys[token_key] += 1
                continue
            self.with_delay(
                channel=channel.complete_name,
                description=_(
                    "%(platform)s: Recover failed webhook deliveries of %(path)s",
                    platform=platform_labels.get(platform, platform),
                    path=self._git_project_path(project_url),
                ),
                # A slow run must not overlap with the next one
                identity_key=f"project_git.delivery_recovery:{project_url}",
            )._reprocess_failed_deliveries(project_url)
        # One line per parameter, not per repository
        for token_key, repository_count in missing_token_keys.items():
            _logger.info(
                "Webhook delivery recovery: system parameter %s not configured, "
                "skipped %s repositories",
                token_key,
                repository_count,
            )

    @api.model
    def _reprocess_failed_deliveries(self, project_url):
        """Queue job method: recover the failed deliveries of a
        repository through its platform bridge.

        :return: outcome of the run, shown as result of the queue job
        :rtype: str
        """
        platform = self._get_url_platform(project_url)
        return getattr(self, f"_reprocess_failed_deliveries_{platform}")(project_url)

    @api.model
    def _select_deliveries_to_resend(self, attempts, secret_key, reachable=False):
        """Choose which deliveries the current run has to resend.

        Nothing is stored in Odoo: the choice only depends on the delivery
        log of the platform, which also bounds the retries, as it forgets
        the old deliveries after some days.

        :param list attempts: delivery log of the webhook, most recent
            first. Each attempt is a dict with the keys:
            - id: identifier of the attempt on the platform
            - event_key: identifier of the event, shared by all the
              attempts to deliver it
            - status_code: HTTP status answered by Odoo, 0 without answer
        :param str secret_key: system parameter of the webhook secret
        :param bool reachable: whether the caller already knows that Odoo
            accepts the deliveries of this webhook
        :return: the attempts to resend, in order
        :rtype: list(dict)
        """
        if not attempts:
            return []

        def is_delivered(attempt):
            return 200 <= attempt["status_code"] < 300

        # Group by event: an event delivered at least once is recovered,
        # whatever the outcome of its other attempts
        attempts_by_event = {}
        for attempt in attempts:
            attempts_by_event.setdefault(attempt["event_key"], []).append(attempt)
        failed_attempts = [
            event_attempts[0]
            for event_attempts in attempts_by_event.values()
            if not any(is_delivered(attempt) for attempt in event_attempts)
        ]
        # Start from the event tried least recently. An event that keeps
        # failing goes to the end of the queue at every attempt, so it
        # cannot hold back the others.
        failed_attempts.reverse()

        last_attempt = attempts[0]
        if reachable or is_delivered(last_attempt):
            return failed_attempts[:MAX_RESENT_DELIVERIES]
        if last_attempt["status_code"] == 503:
            # The controller answers 503 when the webhook secret is not
            # configured. This can be checked here: resending is useless
            # until the secret is set, and safe afterwards.
            if not self.env["project.git.auth"]._is_token_param_set(secret_key):
                return []
            return failed_attempts[:MAX_RESENT_DELIVERIES]
        # The last delivery failed, and Odoo may still be unreachable from
        # the platform: resend a single event as a probe. The next run
        # reads its outcome from the log.
        return failed_attempts[:1]

    @api.model
    def _get_delivery_recovery_summary(self, resent, refused):
        return _(
            "Deliveries resent: %(resent)s, refused by the platform: %(refused)s",
            resent=resent,
            refused=refused,
        )

    @api.model
    def _get_webhook_not_found_message(self):
        return _(
            "No active webhook to %s on the repository: nothing to recover.",
            self._get_webhook_url(),
        )
