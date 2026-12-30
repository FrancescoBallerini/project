## Configuration at a glance

The complete setup, end to end — each step is detailed in the sections
below or in the platform bridge documentation:

1. **Install the platform bridge** of your platform (e.g.
   `project_github` for GitHub): this base module alone processes no
   event.
2. **Set the webhook secret** system parameter of the bridge (e.g.
   `project_github.webhook_secret`): incoming webhook requests are
   authorized against it.
3. **Set the platform API token** system parameter of the bridge
   (e.g. `project_github.token`): it lets Odoo call the platform API.
4. **Map the repository** on the Odoo project: paste the repository
   home page URL (e.g. `https://github.com/myorg/myrepo`) in the
   **Git Project URL** field of the project form.
5. **Deploy the webhook** with the **Create Webhooks** button on the
   same form (the endpoint URL is built from `web.base.url`), or
   configure it by hand on the repository pointing to
   `https://<your-odoo-host>/project_git/webhook/`.
6. Done: reference your tasks from git — an issue key like `ABC-123`
   or an explicit `taskid#<id>` in branch names, commit messages and
   PR/MR titles — and the git activity shows up on the tasks.

## Webhook endpoint

Configure your repositories to send webhooks (push, merge/pull request,
pipeline events) to:

    https://<your-odoo-host>/project_git/webhook/

In the webhook settings of the repository, set a secret token: incoming
requests are authorized against it (each platform bridge implements the
verification method of its platform, e.g. a token header or a payload
signature; the exact repository pages are documented in the bridges).

The webhook can also be deployed automatically: once the project is
mapped (see below) and the system parameters are set, the **Create
Webhooks** button on the Odoo project form (**Project > Configuration >
Projects**, open the project) creates the webhook on the repository
through the platform bridge. Deploying again replaces the webhook, so
the button can be reused after changing the Odoo base URL or the secret.

## System parameters

The credentials are configured on the bridge modules — the examples
below are the GitHub ones, the exact parameter names are in the bridge
documentation — with the developer mode activated, in **Settings >
Technical > Parameters > System Parameters**:

- the **webhook secret** of each platform (e.g.
  `project_github.webhook_secret`): the secret token set on the
  webhooks. Incoming requests are rejected when the parameter of their
  platform is missing or still set to the demo default. A rejected
  request gets an HTTP error status (503 when the parameter is
  missing, 401 when the token or signature does not match), so the
  platform shows the delivery as failed and it can be redelivered
  once the configuration is fixed.
- the **API token** used by Odoo to call the platform (e.g.
  `project_github.token`).

## Recovery of the failed deliveries

The platforms do not reliably retry a webhook delivery that Odoo did
not accept, for example because Odoo was down or the webhook secret was
wrong. The **Project Git: recover failed webhook deliveries** scheduled
action (**Settings > Technical > Automation > Scheduled Actions**) runs
every hour, and asks the platform to send these deliveries again. It
needs no setup besides the API token of the bridge, with the permission
to manage the webhooks (see the bridge documentation); the repositories
of a platform without API token are skipped. Archive the scheduled
action to turn the recovery off.

Each repository has its own queue job, whose result tells how many
deliveries were resent, or what to fix in the configuration. A run
resends at most 5 deliveries per repository, and only one when the last
delivery failed too: the others follow in the next runs, once the
platform reaches Odoo again. The platform keeps the deliveries for a few
days only: older events cannot be recovered.

## Branch deletion

A tracked branch record is kept by default when its branch is deleted
on the platform. Set the `project_git.on_branch_deletion` system
parameter to `delete` to remove the record instead (any other value
means the default, `preserve`). The deletion never cascades: the
related tasks, commits and pull requests are kept, and the pull
requests keep the branch name as plain text.

## Project mapping

Go to **Project > Configuration > Projects**, open the project and set
the repository home page URL (e.g. `https://github.com/myorg/myrepo`)
in the **Git Project URL** field of the **Settings** tab; a trailing
`.git` is tolerated.

A second repository (e.g. a separate development repo) can be mapped
in the **Git Dev Project URL** field: it behaves the same for matching,
and the **Create Webhooks** button deploys the webhook on both.

Pattern-based matching only searches the tasks of the mapped projects:
without a mapped project, pattern keys match nothing. Explicit
`taskid#`/`tid#` references resolve globally and need no mapping.

## Task keys

Pattern matching looks for issue keys (e.g. `ABC-123`) in the reference
fields of the tasks: the name, out of the box. A naming convention is
enough — name your tasks `ABC-123 Fix the login` — but auto-generated
keys scale better: the `project_key` module (same OCA repository) gives
every task a unique key like `PROJ-1` in a dedicated field, and the
matching picks it up automatically (the matching reads the display-name
search fields of the task, which the module extends with its key
field).
