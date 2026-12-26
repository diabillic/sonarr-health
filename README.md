# sonarr-health

A small service that watches one or more Sonarr v4 or v5 instances (SABnzbd + Trakt lists), fixes the
routine breakages itself, and hands anything unusual to an LLM (via OpenCode Go) for a
diagnosis that lands in your notifications. Runs as a systemd service in a Proxmox LXC, deployed by GitHub
Actions on a self-hosted runner in a second LXC.

## What it does each cycle

| Problem | Detection | Fix |
|---|---|---|
| Trakt list auth broken | Token `expires` in the past, or list named in the `ImportListStatusCheck` health warning **and** the provider test fails | Back-date `expires` (PUT with `forceSave=true`), run `ImportListSync` for that list so Sonarr renews via its stored refresh token, verify with the provider test. If the refresh token is dead, notify with the one-click re-auth path. Retries at most every `TRAKT_RETRY_HOURS`. |
| Import blocked, clean files available | `trackedDownloadState=importBlocked`; manual-import candidates have series + episodes and no rejections (e.g. "matched to series by ID") | `ManualImport` command for those files (samples etc. left behind) |
| Import blocked, TBA episode title | Queue or manual-import rejection says the episode has a TBA/TBD title | Run `RefreshSeries` for that series (at most every `TBA_REFRESH_MINUTES`, default 60) followed by `RefreshMonitoredDownloads` so it imports once the title updates; escalate only if still TBA after `TBA_ESCALATE_HOURS` (default 48) |
| Import blocked, release is useless | Every candidate permanently rejected as not-an-upgrade / sample / already imported | Remove from SABnzbd + blocklist, no re-search |
| No files eligible for import | Queue message says "No files found are eligible for import" for `NO_ELIGIBLE_FILES_HOURS` (default 8) | Remove from download client + blocklist + re-search |
| Import blocked, anything else | Unknown rejection, no files visible (path mapping) | Escalate |
| Files gone | A queue message says the path "does not exist or is not accessible", still there after `IMPORT_PENDING_MINUTES` | Remove from the Sonarr queue only: no blocklist, no re-search, and the job stays in the download client in case it's a path mapping problem |
| Download lost its series | Finished download Sonarr no longer matches by name (e.g. grabbed under a foreign title), but history says it was grabbed for a series still in Sonarr | One file grabbed for one episode: Sonarr rechecks it against that episode, then it's imported or handled like any blocked import. Anything else: escalate. Never removed as an orphan |
| Orphaned download | Finished download with no series in the queue **and** no manual-import candidate matching a library series, and history has no grab of it for a series still in Sonarr (e.g. the series was deleted after the grab), for `ORPHAN_MINUTES` (60) | Remove from SABnzbd (files deleted), no blocklist, no re-search. More than `MAX_ORPHANS_PER_CYCLE` (3) at once: remove nothing, escalate |
| Stuck importing | `importPending`/`importing` for `IMPORT_PENDING_MINUTES` | `RefreshMonitoredDownloads` once; escalate at 3× threshold |
| Failed in SABnzbd but not processed | `failedPending` for `FAILED_PENDING_MINUTES` | Remove + blocklist + search again |
| Stalled download | `sizeleft` unchanged for `STALL_MINUTES` | Remove + blocklist + search again |
| Many stalls at once / download client health warning | ≥ `MASS_STALL_THRESHOLD` stalled, or `DownloadClient*` health issue | **No blocklisting** (SABnzbd is probably paused or out of disk); escalate |
| Other health warnings/errors | `/api/v3/health` | Notify + escalate (`HEALTH_IGNORE` filters noise) |

Season packs are one download with many queue records; everything is grouped by
`downloadId` so each download is acted on once.

## Sonarr versions

Works with **Sonarr v4 and v5** (checked against v5.0.0.2742). The agent talks to `/api/v3`, which v4
uses and v5 still serves, though v5 marks it deprecated (`GET /api` reports `"current": "v5"`,
`"deprecated": ["v3"]`). Everything the agent reads from v3 is unchanged on v5; v5 only adds fields.
It stays on v3 until the v5 API's manual import and write calls (import list fixes, queue removal,
commands) are verified: v5's `/manualimport` behaves differently. If a later v5 release drops v3, every
cycle reports Sonarr as unreachable with a 404, which is the cue to move the client to `/api/v5`.

Sonarr v5 adds an `AllowedHostsCheck` health warning while **Settings → General → Allowed Hosts** is
empty, which the agent reports like any other warning. Either fill in Allowed Hosts (include the host in
`SONARR_URL`, or the agent's requests get rejected) or add `AllowedHostsCheck` to `HEALTH_IGNORE`.

## LLM diagnosis (OpenCode Go)

Set `OPENCODE_API_KEY` (from the [OpenCode console](https://opencode.ai/console), Go plan) to
enable. Unresolved findings go to `OPENCODE_MODEL` (default `glm-5.3`) through OpenCode Go's
OpenAI-compatible endpoint `https://opencode.ai/inference/go/openai/v1/chat/completions`, with
read-only tools: health, queue, manual-import candidates, recent logs, import lists, and root
folders / remote path mappings / download clients / disk space. Secrets are redacted before
anything is sent. The same issue set is only escalated once per `ESCALATE_COOLDOWN_HOURS`, so a
persistent warning costs one diagnosis a day, not one per cycle.

The model must be one Go serves over **Chat Completions** (e.g. `glm-5.3`, `glm-5.3`, `kimi-k3`,
`deepseek-v4-pro`, `mimo-v2.6-pro`); Responses-API and Anthropic-Messages models on Go won't
work with this client. List models: `curl https://opencode.ai/inference/go/v1/models`.

`LLM_ACTIONS=true` additionally lets the model remove/blocklist a queue item, import specific
files, or run `RefreshMonitoredDownloads` / `ImportListSync` / `CheckHealth`. Off by default.

## #announce posts

With `ANNOUNCE_WEBHOOK_URL` set, the agent posts Sonarr's activity to a Discord channel. It reads
Sonarr's history every `ANNOUNCE_SECONDS` (60) on its own thread, so posts are at most a minute late,
and nothing in Sonarr needs configuring.

- **One message per download, with the status in the title,** so a Discord notification says what
  happened:
  - "New release grabbed: …" or "Upgrade grabbed: …" (yellow). It's an upgrade when every episode already has a
    file, and the post shows
    old → new quality.
  - "Imported: …" (green) when it imports.
  - "Upgrade imported: …" (blue) when it replaced a file, with old → new quality.
  - "Replacement grabbed: …" and "Replacement imported: …" instead, when someone picked a copy of lower quality
    than the file it replaces. What the app chose itself is always called an upgrade: its profile can score a
    lower quality higher.
  - "Download failed: …" (red) when it fails, with the reason.
- **An outcome is a new message,** and the grab's is deleted: Discord notifies on a new message but not on
  an edit. So a download notifies twice, and the channel still shows it once. One that's over before the agent
  reads its grab notifies only once, with the outcome.
- **Season packs** are one message too. If only some episodes are in, it says "Partly imported: …" and
  counts "4 of 12 imported"; later episodes edit it without notifying again.
- **New series** get a "New series added" post (purple) once the series has a file, unless a download of
  it was just announced: that's for series whose files were already on disk.
- **What a post shows:** Episodes, Airs (in the container's `TZ`) and Network, then Size and
  Quality, then the file's media info (Audio: languages, codec and channels; Subtitles: languages),
  then the episode overview, the poster and the fanart. A grab shows the audio languages parsed from
  the release; the rest of the media info is added when the file imports. The title links to the
  series when `SONARR_PUBLIC_URL` is set.
- **What it never posts:** history records also hold indexer download links carrying Prowlarr's API key.
  Posts are built from an allow-list of fields, so those links never appear. A download client's failure
  reason is posted with links and `key=value` secrets taken out.
- **Catching up:** after a restart or a Discord outage, missed events are posted in order. Events older
  than `ANNOUNCE_MAX_AGE_HOURS` (24, at least 1) are skipped, and so is everything from before the first
  start. A manual import of several episodes is one post.
- **Failures:** if posting keeps failing (three polls in a row), an alert goes to `NOTIFY_URLS`, and a
  "recovered" note follows. Two cases are skipped instead of retried, each with one alert:
  - the webhook was deleted in Discord, or `ANNOUNCE_WEBHOOK_URL` isn't a Discord webhook URL (also logged
    at start);
  - Discord rejects a post, for example over a `SONARR_PUBLIC_URL` without `https://`. The alert gives
    Discord's reason.
- **Its state** lives in `announce.json` beside `state.json` (with `announce-<slug>.json` for each
  additional instance in `SONARR_INSTANCES`). When an instance includes the optional `announce_tag`
  field (e.g. `Anime`), its `#announce` posts and import-list cards end their title with `[Anime]`
  ("Imported: … [Anime]").

To set it up:
1. Create a webhook in the channel (Channel settings → Integrations → Webhooks).
2. Set it as the `ANNOUNCE_WEBHOOK_URL` secret and redeploy.

## Import-list review cards

When `DISCORD_BOT_TOKEN` and `LIST_REVIEW_CHANNEL_ID` are set, the agent posts an interactive card to Discord whenever an enabled import list adds a new series, titled `Added by list: <name> (<year>)`:

- **Import-list tag prerequisite:** Sonarr's `/api/v3` API does not report which series came from an import list directly, so configure a tag on each enabled import list in Sonarr (**Settings → Import Lists → Tags**). The agent matches newly added series whose `tags` overlap with any enabled auto-add import list's tags (and logs a one-time reminder if an enabled list has no tags).
- **List settings:** in **Settings → Import Lists**, set **Monitor** to `None` and turn off **Search for Missing Episodes** on each list. Sonarr otherwise downloads the series before you've seen the card.
- **Add:** monitors the series with all its seasons and episodes (except specials) and starts an automatic search. If Sonarr can't be reached, the card keeps its buttons so you can try again.
- **Remove:** cancels any active queue download for the series, deletes the series and its files, and adds an import-list exclusion (`addImportListExclusion=true`) so the list won't re-add it.
- **Safety & persistence:** First run baselines existing series without posting; more than 15 new list additions in one cycle sends one summary warning instead of flooding the channel; button clicks require `DISCORD_ALLOWED_USERS` (fail-closed when empty) and honour `DRY_RUN=true`. State lives in `list-review.json` beside `state.json` and keeps buttons active across restarts for 14 days. A series you never act on stays in Sonarr unmonitored.
- The bot uses `Intents.none()` and only responds to `sonarr_list:*` component IDs, so it can safely share a Discord bot token with other agents. It needs View Channel, Send Messages, and Embed Links in `LIST_REVIEW_CHANNEL_ID`.

## Deployment

Every push to `main` runs the tests. The deploy job then sends the build context (the generated
`Dockerfile` and `.dockerignore`, `requirements.txt` and the package) and a rendered `agent.env` to
a Docker host. There, the root-owned `agent-deploy` builds the image and replaces the container,
and rolls back if the new one doesn't stay up. Each build pulls the newest base image and runs
`apt-get full-upgrade`, so every deployed image is fully patched. State lives in the
`sonarr-data` volume.

| Variable | Expected value |
|---|---|
| `AGENT_HOST` | Address of the Docker host. |
| `PRIORITY` | `high` (default) or `low`. Picks the deploying runner (`[self-hosted, proxmox]` or `[self-hosted, low-priority]`) and sets the container label `homelab.priority`. |
| `BUS_HOST_PORT` | Optional. Host port for the agent bus when several agents share a host. The container still listens on `AGENT_BUS_PORT`. |

To prepare a Docker host, run `deploy/docker-host.sh` from the dockerfile repository. It
installs `agent-deploy`, creates the `deploy` user, allows only the given runners in, and turns
on unattended security upgrades. The LXC deployment below (`deploy/provision.sh`) still works as
an alternative.

### LXC deployment (alternative)

```
 GitHub ──push──▶ runner LXC (gh-runner) ──ssh deploy@──▶ agent LXC (sonarr) ──▶ Sonarr API
                  self-hosted, labels               systemd: sonarr.service
                  proxmox,lan                       /opt/sonarr, /etc/sonarr/agent.env
```

Both LXCs are unprivileged Debian on the Proxmox host, using DHCP (add reservations for
their MACs).

**Every push to `main`:** tests run on a GitHub-hosted runner, then (once you've set up your own
runner and `AGENT_HOST`) the deploy job renders `agent.env` from repo variables + secrets, rsyncs
code to `deploy@AGENT_HOST:staging/`, and runs `sudo sonarr-install`. That root-owned
installer (the only thing `deploy` may sudo) rebuilds the venv if `requirements.txt` changed,
swaps in the new code, writes the systemd unit, restarts, and **rolls back to the previous
release** if the service isn't up after 20s. Pull requests run tests only.

### One-time provisioning

From an admin workstation with root SSH to the Proxmox host and the GitHub CLI (`gh`) logged in,
run this inside your clone of the repo:

```bash
PVE_HOST=root@<proxmox-ip> deploy/provision.sh   # STORAGE=, BRIDGE=, VLAN=, RUNNER_CTID=, AGENT_CTID= to override
```

It creates both LXCs (re-runs reuse them by hostname), installs and registers a self-hosted
runner for your repository, generates the runner's deploy key and authorises it on the agent,
pins the agent's SSH host key on the runner, and sets the `AGENT_HOST` repo variable. The target
repository is detected from the clone (`gh repo view`); set `GH_REPO=owner/name` to override.

`deploy/lxc/sonarr-install` is installed root-owned at bootstrap and deliberately **not**
updated by CI deploys. After changing it, re-run `deploy/provision.sh`.

### Self-hosted runners and public repositories

GitHub advises against attaching self-hosted runners to public repositories, because a pull
request from a fork could run code on your hardware. This workflow runs tests on GitHub-hosted
runners and never runs the deploy job for pull requests, but to be safe:

- Deploy from a **private** copy of this repository, or
- If you keep it public, set Settings → Actions → General → "Fork pull request workflows" to
  require approval for all outside collaborators, and never add the `self-hosted` label to a job
  that runs on `pull_request`.

## Secrets and variables (required before the first deploy)

This repository contains **no secrets**. Add them yourself under **GitHub → Settings → Secrets and
variables → Actions** before the first deploy. The deploy job stops with a clear error if a
required value is missing. Every setting is also documented in `.env.example`.

### Secrets

| Secret | Required | Expected value |
|---|---|---|
| `SONARR_INSTANCES` | **yes** (or legacy vars) | One or more instances, one per line or `;`-separated: `Name \| url \| api_key [\| public_url] [\| announce_tag]`. Example: `Main TV \| http://sonarr:8989 \| 0123456789abcdef0123456789abcdef \| https://tv.example.invalid; Anime \| http://sonarr-anime:8990 \| 0123456789abcdef0123456789abcdef \| \| Anime`. Takes precedence over `SONARR_URL` / `SONARR_API_KEY` unless unset or `REPLACE_ME` / `UNSET`. |
| `SONARR_API_KEY` | legacy | Sonarr's API key: Sonarr → Settings → General → Security → API Key. A 32-character hex string, e.g. `0123456789abcdef0123456789abcdef`. Required only when `SONARR_INSTANCES` is not configured. |
| `NOTIFY_URLS` | recommended | One or more [Apprise](https://github.com/caronc/apprise/wiki) URLs, comma separated, e.g. `discord://<webhook_id>/<webhook_token>`, `ntfy://ntfy.sh/<topic>`, `pover://<user_key>@<app_token>`. Without it, findings only go to the agent's log. |
| `OPENCODE_API_KEY` | optional | An [OpenCode](https://opencode.ai/console) API key on the Go plan. Enables LLM diagnosis; leave unset to run rules only. |
| `ANNOUNCE_WEBHOOK_URL` | optional | A Discord webhook (`https://discord.com/api/webhooks/<id>/<token>`) for [#announce posts](#announce-posts). Unset: no posts. |

### Variables

| Variable | Required | Expected value |
|---|---|---|
| `AGENT_HOST` | **yes** | IP or hostname of the agent LXC. `provision.sh` sets it; the deploy job is skipped until it exists. |
| `SONARR_URL` | legacy | Sonarr's base URL as reachable **from the agent LXC**, e.g. `http://sonarr:8989`. Required only when `SONARR_INSTANCES` is not configured. |
| `SONARR_PUBLIC_URL` | optional | URL you open in a browser, used for links in notifications (single-instance fallback). Defaults to `SONARR_URL`. |
| `DRY_RUN` | optional | `true` (default) logs what it would do; set `false` once you trust it. |
| `LLM_ACTIONS` | optional | `false` (default). `true` lets the model remove/blocklist queue items, import files and run safe commands. |
| `INTERVAL_MINUTES`, `STALL_MINUTES`, `MASS_STALL_THRESHOLD`, `HEALTH_IGNORE`, `OPENCODE_MODEL`, `OPENCODE_BASE_URL` | optional | Overrides; see `.env.example` for defaults. |
| `QUIET_WINDOWS` | optional | Daily `HH:MM-HH:MM` windows in the machine's local time, comma separated, with no checks, e.g. `05:00-05:30` during a nightly backup. |
| `ANNOUNCE_SECONDS`, `ANNOUNCE_MAX_AGE_HOURS`, `ANNOUNCE_NAME` | optional | #announce posts: how often history is read (60, at least 30), how far back to catch up (24 h, at least 1), and the name posts appear under (default "Release Bot", with the app's icon as its avatar and beside the event line). |

Changing a variable or secret takes effect on the next deploy: re-run the workflow
(Actions → test-and-deploy → Run workflow).

### Operating

```bash
ssh root@<agent-ip> journalctl -u sonarr -f      # live log
ssh root@<agent-ip> systemctl status sonarr
cat /opt/sonarr/app/REVISION                     # deployed commit
```

State (stall timers, cooldowns, notification dedupe) is `/var/lib/sonarr/state.json`
(with `state-<slug>.json` alongside it for each additional instance in `SONARR_INSTANCES`);
deleting a state file just restarts its timers.

The container has a Docker health check (`python -m sonarr.health`): it turns `unhealthy` when a
check cycle is more than 15 minutes overdue (`INTERVAL_MINUTES` plus 15) or the agent bus stops
answering `/health`. `docker inspect --format '{{json .State.Health}}' sonarr` shows why.

## Agent bus (MCP for an assistant such as Hermes Agent)

Optional. When `AGENT_BUS_TOKEN` is set, the agent serves its tools at `http://<agent>:8765/mcp`
(Streamable HTTP MCP, bearer token) so an assistant you chat with, for example
[Hermes Agent](https://hermes-agent.nousresearch.com) on Discord, can answer questions with live
data: `agent_status`, `agent_last_diagnosis`, `agent_run_check` and the agent's domain tools.
When multiple instances are configured via `SONARR_INSTANCES`, every domain tool accepts an optional
`instance` parameter (matching an instance slug, defaulting to the first instance), and
`agent_status` / `agent_last_diagnosis` also include a per-instance `instances` map.

**Actions always need your approval.** MCP clients generally run any tool their model picks, so
destructive tools never run unapproved. `APPROVAL_MODE` picks who asks you:

- **`code`** (default, enforced by the agent): a call only queues the action and the agent sends a
  one-time 6-digit code to `APPROVAL_NOTIFY_URLS`, a channel your assistant **cannot read**. You
  give the assistant the code and it calls `confirm_action(action_id, code)`, which runs exactly
  the stored call. Codes expire in 15 minutes, work once, and three wrong codes cancel.
- **`client`** (buttons in your assistant): the Hermes plugin [`integrations/hermes/homelab-approvals`](integrations/hermes/homelab-approvals) shows
  **Allow / Deny** buttons before every destructive agent tool, and the agent trusts that. Each
  action is announced to `APPROVAL_NOTIFY_URLS` **before** it runs (if the announcement fails, it
  doesn't run) and its result after, so you see everything that runs. Trade-off: if your assistant
  runs shell commands unsandboxed, its model could read the bus token and call the agent directly,
  bypassing the buttons; `code` mode isn't affected by that.

Without `APPROVAL_NOTIFY_URLS`, actions are refused in both modes.

Install the plugin: copy the folder to `~/.hermes/plugins/homelab-approvals/`, run
`hermes plugins enable homelab-approvals`, and restart the gateway. It gates the MCP servers named
in `AGENT_BUS_SERVERS` (default: every `mcp_servers` entry, minus `AGENT_BUS_UNWATCHED_SERVERS`).
Only tools annotated `readOnlyHint: true` and `destructiveHint: false` skip the prompt (list cached
60 s); anything else, including a tool it hasn't seen yet, asks. If it can't read a server's tool
list, every tool on it asks.

How long Hermes waits for an answer is `approvals.timeout` in `~/.hermes/config.yaml` (seconds,
default 300). Discord buttons expire sooner: `approvals.discord_prompt_timeout` is capped by Hermes
at 900. After that, reply `/approve` or `/deny` in the same channel until `approvals.timeout`
runs out. While an approval is pending, that conversation waits on it.

| Kind | Name | Expected value |
|---|---|---|
| secret | `AGENT_BUS_TOKEN` | A long random string, also given to your MCP client as `Authorization: Bearer <token>`. Unset disables the endpoint. |
| variable | `APPROVAL_MODE` | `code` (default) or `client` (see above) |
| secret | `APPROVAL_NOTIFY_URLS` | Apprise URL(s) for a channel the assistant can't see, e.g. a Discord webhook `https://discord.com/api/webhooks/<id>/<token>` for a channel where the assistant's bot is denied View Channel. |
| variable | `AGENT_BUS_PORT` | optional, default `8765` |
| variable | `BOT_ALERT_URL` | optional: POST alerts to a bot endpoint instead of `NOTIFY_URLS` (falls back to `NOTIFY_URLS`) |

Example Hermes `~/.hermes/config.yaml` entry (token kept in `~/.hermes/.env`):

```yaml
mcp_servers:
  sonarr:
    url: "http://192.168.1.21:8765/mcp"
    headers:
      Authorization: "Bearer ${AGENT_BUS_TOKEN}"
    timeout: 180
```

## Develop

```bash
pip install -r requirements.txt pytest
pytest -q
python -m sonarr --once   # with SONARR_URL / SONARR_API_KEY / STATE_PATH exported
```
