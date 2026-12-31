# Copyright 2020, Jarsa
# Copyright 2026 Francesco Ballerini
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html).

import logging
from urllib.parse import urljoin

import gitlab  # pylint: disable=W7935
from gitlab.exceptions import GitlabAuthenticationError

from odoo import _, api, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Prefix of the GitLab webhook signing tokens (Standard Webhooks
# secret format, GitLab >= 19.1): a webhook_secret sysparam value
# carrying it selects the signature verification and the signing_token
# hook attribute; any other value is treated as a legacy plain-text
# secret token.
SIGNING_SECRET_PREFIX = "whsec_"


class ProjectGitAuth(models.AbstractModel):
    _inherit = "project.git.auth"

    @api.model
    def _get_gitlab_instance_root(self, url):
        """Instance root (with a trailing slash) of a GitLab
        project-level URL: the key suffix of the per-instance sysparams
        (project_gitlab.token.<instance root>,
        project_gitlab.webhook_secret.<instance root>)."""
        return urljoin(url, "../..")

    @api.model
    def _connect_gitlab(self, url):
        """Connect to the gitlab instance hosting the given project URL
        and return the gitlab client object.

        retry_transient_errors makes the client retry on the spot the
        server errors, network failures and timeouts, on top of the
        rate limits it retries by default (waiting for the Retry-After
        delay).

        :param str url: a project-level URL (e.g. project web_url); the
            instance root is derived from it, and selects the per-instance
            token sysparam (project_gitlab.token.<instance root>)
        """
        token_key = self.env["project.project"]._get_api_token_key_gitlab(url)
        return gitlab.Gitlab(
            self._get_gitlab_instance_root(url),
            private_token=self._get_token_param(token_key),
            retry_transient_errors=True,
        )

    @api.model
    def _gitlab_api_user_error(self, err, project_url):
        """Actionable UserError for a python-gitlab API error, to raise
        from it. The original traceback is logged here: the HTTP layer
        logs a UserError without it."""
        _logger.warning("GitLab API error while calling %s", project_url, exc_info=err)
        if isinstance(err, GitlabAuthenticationError):
            # The token passed the demo-default guard but the instance
            # rejects it: expired, revoked or mistyped
            token_key = self.env["project.project"]._get_api_token_key_gitlab(
                project_url
            )
            return UserError(
                _(
                    "GitLab rejected the API call (%(error)s): check the "
                    "token of the %(key)s system parameter.",
                    error=err.error_message,
                    key=token_key,
                )
            )
        if err.response_code == 404:
            # GitLab also answers 404 (not 403) for a private project
            # the token cannot see, to not disclose its existence
            return UserError(
                _(
                    'GitLab cannot find the project "%(path)s" (from the '
                    "repository URL %(url)s): check how the URL is written, "
                    "and that the API token can access the repository.",
                    path=self.env["project.project"]._git_project_path(project_url),
                    url=project_url,
                )
            )
        return UserError(_("GitLab API error: %s", err.error_message))
