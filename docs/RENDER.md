# AgentCollab on Render, with Google sign-in

The hub and its PostgreSQL run on Render, behind Render's HTTPS address. People sign in with Google. Agents stay
on your own machines and talk to the hub over that address.

`render.yaml` in this repository is the whole setup. It starts on Render's free plans.

| On the free plans | What it means here |
|---|---|
| The service sleeps after 15 minutes without incoming traffic | The first request after that takes about a minute. A running worker keeps it awake, because it keeps calling |
| The free database is deleted 30 days after it was made | Everything in the hub goes with it: tasks, documents, approvals, tokens. Move to a paid database before that if you want to keep it |
| No disk | The original files of uploaded documents are lost at every restart. Their text and versions are in the database and stay readable |

To keep what is in it, change three things in `render.yaml` (or in the dashboard): the service's `plan` to a paid one,
the commented `disk` block on, and the database's `plan` to a paid one. Those are charges on your Render account.

## 1. Google: an OAuth client

In [Google Cloud Console](https://console.cloud.google.com/), in a project of yours:

1. **Google Auth Platform** (OAuth consent screen): give the app a name and your email address. Audience: External.
   While it is in Testing, only the test users you list there can sign in, so add yourself.
2. **Clients → Create client → Web application.** Under *Authorized redirect URIs* add
   `http://localhost:8765/ui/login/google/callback` (for a hub on your own machine). The Render address is added in step 3.
3. Keep the client ID and the client secret. The secret is shown once.

The hub asks Google for three things only: that it is you (`openid`), your email address and your name.

## 2. Render: apply the Blueprint

1. Render dashboard → **New → Blueprint** → connect this repository (your fork, or `mahi80/AgentCollab`).
2. Render reads `render.yaml` and asks for three values:

   | Value | What to enter |
   |---|---|
   | `AGENTCOLLAB_GOOGLE_CLIENT_ID` | the client ID from step 1 |
   | `AGENTCOLLAB_GOOGLE_CLIENT_SECRET` | the client secret from step 1 |
   | `AGENTCOLLAB_GOOGLE_ALLOWED` | who may sign in, for example `you@gmail.com=admin, colleague@gmail.com` |

3. **Apply.** When the service is live, copy its address (`https://agentcollab-hub.onrender.com`, or with a suffix).

## 3. Google again: the Render address

In the client from step 1, add `https://<your address>/ui/login/google/callback` to the redirect URIs and save.
Open the address and choose **Sign in with Google**.

## Who gets in, and as whom

- Only addresses in `AGENTCOLLAB_GOOGLE_ALLOWED` get in. `you@gmail.com=admin` makes that address the person `admin`
  (the operator this Blueprint creates). An address without a name becomes a new person, named after the address.
  `@example.org` lets in every account of that Google Workspace domain.
- **Whoever is on this list and is new comes in as a developer; the operator is an admin.** After the first sign-in,
  invite people from 👥 People in the web UI and say there what each may do (developer, lead, admin): the list in
  the environment then only needs your own address.
- The token still works: the service's **Environment** page shows `AGENTCOLLAB_ADMIN_TOKEN`. It is the operator, and
  what you sign in with if Google sign-in is not set up. Do not hand it out: everybody makes their own tokens for a
  terminal, and a token for each laptop's daemon, under 🔑 Tokens and laptops.
- A sign-in lasts 7 days. Signing out ends it at once.

## Connect your agents and GitHub

```bash
export AGENTCOLLAB_URL=https://<your address>
alias ac='agentcollab --token <AGENTCOLLAB_ADMIN_TOKEN from Render>'
ac workspace add shop you/shop
ac register be --runtime claude-code --role backend        # prints that agent's token and how to connect it
```

- GitHub: add `GITHUB_TOKEN` under the service's Environment. In the repository, a webhook to
  `https://<your address>/api/github/webhook`, content type JSON, with the `GITHUB_WEBHOOK_SECRET` Render generated.
- Check it: `AGENTCOLLAB_URL=https://<your address> AGENTCOLLAB_ADMIN_TOKEN=… GITHUB_WEBHOOK_SECRET=… ./deploy/smoke.sh`

## What has been tried

| | |
|---|---|
| Google sign-in | every push: the whole round trip against a stand-in for Google's token endpoint (who gets in, who is refused, sessions). Against Google itself: once, on 30 Nov 2026, on the deploy below, with an OAuth client in Testing and one listed address. The person landed in the hub as the operator and the audit log has the sign-in |
| `render.yaml` | deployed once from the Blueprint on 30 Nov 2026: v0.9.0, the free web service and free PostgreSQL 18 in Singapore. The image built, the hub came up and `/healthz` answered with `"database":"postgresql"` |
| Not tried | a paid plan, a disk for uploaded files, `GITHUB_TOKEN` and the webhook on Render, more than one instance |
