# Accounts: several people, one SwarmForge

Off by default. With `auth.enabled`, the web interface asks people to sign in with GitHub, and each
account works in its own workspace with its own GitHub access.

## What each person gets

* **Their own workspace.** Conversations, projects, runs, git copies, chat uploads and outputs,
  knowledge notes, logs and the queue worker live in a separate folder with a separate database:
  `<workdir>/accounts/<account id>/`. Requests from one account never open another account's database,
  so a conversation or project id from someone else's workspace is simply "not found".
* **Their own GitHub access.** Signing in also connects GitHub. Runs clone, push and open pull
  requests with that person's token, limited to the repositories they installed the GitHub App on.
  The shared `GITHUB_TOKEN` and the server's `gh auth token` are never used while accounts are on.
* **GitHub repositories only.** Folders on the server, `file://` and other git hosts are refused for
  everyone except the owner.

The **owner** (`auth.owner`) keeps the workspace that existed before accounts were turned on: the
same database, runs and notes, in place, with nothing copied. Only the owner can change settings,
and only the owner keeps the optional chat shell (`chatbot.enable_shell`), because it reads files in
the server's folder. Everyone shares the configuration: models, limits, budgets and the model
provider key, so model spending from every account is billed to that one key.

## 1. Create the GitHub App (in the owner's GitHub account)

GitHub → Settings → Developer settings → GitHub Apps → **New GitHub App**:

| Field | Value |
| --- | --- |
| GitHub App name | anything unique, for example `swarmforge-yourname` |
| Homepage URL | your `auth.public_url`, for example `https://swarmforge.example.com` |
| Callback URL | `https://swarmforge.example.com/auth/github/callback` |
| Expire user authorization tokens | **on** (SwarmForge refreshes them) |
| Request user authorization (OAuth) during installation | off (people sign in from SwarmForge instead) |
| Enable Device Flow | off |
| Webhook | **Active: off** |
| Repository permissions | Contents: Read and write · Pull requests: Read and write · Issues: Read-only · Metadata: Read-only (automatic) |
| Account permissions | none |
| Where can this GitHub App be installed? | **Any account**, so invited people can install it on their own repositories |

Create it, then on the app's page note the **Client ID**, click **Generate a new client secret**,
and note the app's URL name (the `slug` in `github.com/apps/<slug>`).

An OAuth App also works (Developer settings → OAuth Apps, same callback URL): set
`auth.github_scopes: "repo read:user"`. It gives access to every repository the person can reach,
so the GitHub App is preferred.

## 2. Configure the server

`.env` next to `swarmforge.yaml`:

```
SWARMFORGE_SECRET_KEY=<output of: swarmforge accounts key>
SWARMFORGE_GITHUB_CLIENT_SECRET=<the client secret from step 1>
```

Keep a copy of the secret key: stored GitHub tokens cannot be read without it (people would only
need to sign in again). To rotate it, put the new key first, comma-separated:
`SWARMFORGE_SECRET_KEY=new,old`.

`swarmforge.yaml`:

```yaml
auth:
  enabled: true
  public_url: https://swarmforge.example.com
  github_client_id: Iv23li...
  github_app_slug: swarmforge-yourname
  owner: your-github-login
  allowed_logins: [friend-one, friend-two]   # invite list; the owner is always allowed
sandbox:
  mode: docker                               # required with accounts
```

Then start the web interface as usual (`python -m swarmforge.webapp`). With accounts it serves every
account itself, so `--db` and `--runs-root` are not used. People who are not on the list see an
"invite only" page, and nothing from their GitHub account is stored.

## 3. What invited people do

1. Open the address and choose **Sign in with GitHub**, then approve the app.
2. Open **Account** in the sidebar and choose **Choose repositories on GitHub** to install the app on
   the repositories SwarmForge may work in. Public repositories can be read without this.

**Account** also shows whether GitHub is connected, has **Remove GitHub access** and **Sign out**.

## Managing accounts

```
swarmforge accounts list               # who signed in, owner, GitHub connected, workspace folder
swarmforge accounts disable LOGIN      # signs them out and blocks sign-in; their data stays
swarmforge accounts enable LOGIN
```

## How it is protected

* Sign-in uses GitHub's OAuth flow with a one-time `state` tied to the browser and PKCE.
* Sessions are random tokens stored only as hashes, in `HttpOnly`, `Secure`, `SameSite=Lax`
  `__Host-` cookies, and expire after `auth.session_days` (14 by default).
* GitHub tokens are encrypted with AES-GCM in `<workdir>/accounts.db` (created with mode 600), and
  each one only decrypts for the account row it was written for. They are refreshed before they
  expire; one refresh at a time, because GitHub refresh tokens work once.
* Each account's workspace app keeps the existing protections: CSRF token, same-origin checks,
  workspace identity on every write, size limits.
* Agent sandboxes never receive tokens (unchanged): command environments drop anything named
  `*KEY*`, `*TOKEN*` or `*SECRET*`.

## Limits of this version

* Model spending is shared: there is no per-account budget yet beyond the existing per-task and
  per-project limits.
* Each account runs its own queue worker with `limits.max_concurrent_agents`, so several busy
  accounts run several workers' worth of sandboxes at once. Size the server for that.
* Agent containers of different accounts run on one Docker host. They do not share files, but the
  Docker host is the boundary; keep `sandbox.network: none` unless a run needs the network.
* Turning `auth.enabled` off again serves the owner's workspace as before; other accounts' folders
  stay on disk untouched.
* Only the web interface (`python -m swarmforge.webapp`) knows about accounts. The Streamlit
  dashboard and the `swarmforge` command line work on the owner's workspace with the owner's own
  `GITHUB_TOKEN`, as before; keep the Streamlit dashboard on localhost.
