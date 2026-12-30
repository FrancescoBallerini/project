Connect your GitHub repositories, step by step:

1. **Configure the base module first**: webhook endpoint and project
   mapping are documented in `project_git`.

2. **Set the `project_github.webhook_secret` system parameter** to the
   secret shared with the GitHub webhooks; in Odoo, with the developer
   mode activated, set the parameter from **Settings > Technical >
   Parameters > System Parameters**. GitHub signs every webhook
   payload with this secret (`X-Hub-Signature-256` header) and the
   module verifies the signature; requests are rejected when the
   parameter is missing or still set to the demo default.

3. **Set the `project_github.token` system parameter** to a GitHub
   personal access token (classic or fine-grained). Create the token
   on GitHub from your avatar menu, **Settings > Developer settings >
   Personal access tokens**; in Odoo, with the developer mode
   activated, set the parameter from **Settings > Technical >
   Parameters > System Parameters**. This token lets Odoo call the
   GitHub API: fetch the PR commits, post messages on the PR, deploy
   the webhook, retry CI jobs (this last one needs the `repo` scope on
   a classic token, or the Actions read and write permission on a
   fine-grained one).

   Deploying the webhook and recovering the failed deliveries need the
   permission to manage the webhooks: the `admin:repo_hook` scope on a
   classic token, or the Webhooks read and write permission on a
   fine-grained one. GitHub keeps the deliveries for 3 days.

   PR commit tracking relies entirely on this fetch: without the token
   no PR commit is tracked (the GitHub webhook data does not include
   usable commit information to fall back on).

   A missing token — or the demo default shipped by the module — makes
   the API calls fail with an explicit error: replace it with a real
   token.

   The GitHub API rate limits are handled automatically (the library
   waits for the limit reset before going on): a single token
   comfortably serves a normal activity, but with a high event volume
   consider a token dedicated to this integration.

4. **Deploy the webhook** with the **Create Webhooks** button on the
   project form (**Project > Configuration > Projects**, open the
   project; to configure it by hand instead, use the repository page on
   GitHub, **Settings > Webhooks**, and set **Content type** to
   `application/json`: deliveries sent as form data are rejected). The
   webhook is subscribed to push and pull request events and uses
   `project_github.webhook_secret` as HMAC secret.

5. **Optionally, map GitHub users to Odoo users**: go to **Settings >
   Users & Companies > Users**, open the user and fill the **Github
   Username** field with their GitHub login. The author of each pull
   request is matched against this field and shown on the PR record as
   **Created by User** (left empty when no user matches).
