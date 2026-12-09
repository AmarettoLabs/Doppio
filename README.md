<p align="center">
  <img src="web/static/assets/doppio-logo.png" alt="Doppio logo" width="120">
</p>

<h1 align="center">Doppio</h1>

<p align="center">
  <a href="https://github.com/AmarettoLabs/Doppio/actions/workflows/ci.yml"><img src="https://github.com/AmarettoLabs/Doppio/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" alt="License: Apache 2.0"></a>
</p>

![Doppio main view](assets/doppio-home.png)

AmarettoLabs runs a lot of custom coding agents manually, each one a container
with a persona, a model token, a git account and a poll loop. **Doppio** was
born out of the need to automate that work for the simplest of our agents:
today it handles around 20% of them.

Doppio is a web portal to create, deploy, track and manage those agents. Each
agent gets a name, a persona, a standing task, a model (OpenAI / Anthropic /
Mistral or any custom `provider/model` + token), email addresses, and its own
GitHub/GitLab/Gitea account (login + token + repos to watch). One click deploys it as
a Docker container; the worker polls GitHub/GitLab/Gitea for the work its owner
hands it (review requests, mentions, assigned issues and PRs), does it through
its model (with a tool loop: shell, file edits, opening PRs), and streams
everything live to the portal.

> **Security:** the manager drives the host Docker daemon and agents run a
> shell steered by whoever can comment in their repos. Read
> [SECURITY.md](SECURITY.md) before exposing the portal or pointing an agent at
> a repo with untrusted contributors.

## Requirements

- Docker with Compose v2 (to run it)
- Go 1.26+ and Node 22+ (only for development)

## Run it

```sh
./deploy/up.sh     # builds images, ensures network, starts compose (idempotent)
```

Portal at **http://localhost:8080**. It listens on loopback only by default;
to reach it from other machines, set a password and a bind address:

```sh
PORTAL_PASSWORD='a-long-random-secret' BIND_ADDR=0.0.0.0 ./deploy/up.sh
```

Stop with `./deploy/down.sh` (agent containers keep running until stopped
from the portal).

## What agents respond to

For the git provider settings and how agents pick up work, step by step, see
[docs/github.md](docs/github.md) (GitHub, GitLab and Gitea).

Each agent has an **owner** (a git login) and a set of **triggers**. It only
acts when the owner asks: the owner must have assigned it, requested its
review, or written the mention. Requests from anyone else, peers included, are
ignored and logged in the agent's event stream.

| Trigger | What the agent does |
| --- | --- |
| Review requests | Checks out the PR, reviews it against the repo's guidance and submits a GitHub review: approve, request changes or comment, from the verdict line the agent ends with (on GitLab, a note plus an approval; on Gitea, a review with the matching event). Only the text after the agent's `REVIEW:` line is posted. Never pushes. |
| Mentions | Answers in a comment. Never changes code. |
| Assigned issues | Works on a `<login>/<number>-<slug>` branch, implements and tests the change, pushes and opens a PR with `Closes #<number>`, then comments with the link. If the issue is blocked or unclear, it asks instead. |
| Assigned PRs | Checks out the PR's branch, addresses the owner's review comments and pushes. |

Only open issues and PRs create tasks. A queued task can wait a while, so the
worker checks the item again before it starts and before it posts the answer.
If the PR was merged or the issue closed in the meantime, the task ends as
`skipped`: nothing runs or gets posted, and it isn't retried.

A task typed in the portal reaches the model as a message from the owner, not
as git work. The agent answers it and does only what it asks. It doesn't go
looking for assigned issues or PRs, and it doesn't read credentials.

Before reviews and assigned work, the worker updates the repo and puts its
guidance in the prompt. Each repo is cloned once into the agent's workspace
(`repos/<name>`, kept across restarts); a task only fetches, and the local
default branch is fast-forwarded so it matches upstream. The guidance is
every `AGENTS.md`, `CLAUDE.md` and `CONTRIBUTING.md` plus the root
`README.md`, and a list of the other Markdown files for the model to read as
needed. New owner feedback (a comment or a
review) on assigned work starts a new pass, so an agent that asked a question
picks the work up again once you answer. Each new mention is new work too,
even on an item the agent already answered. Assigning the item is what starts
the work; labels don't.

Repos that track progress with status labels get them kept up to date on
assigned work. When a task starts, the worker labels the item `in-progress`.
When it ends, the worker applies the status from the agent's last
`STATUS:` line: `needs-review`, `question`, `on-hold` or `blocked`. It then
removes the item's other status labels, including `ready`. A task that fails
is labeled `blocked`. A task that will be retried keeps `in-progress`. Labels
may be plain (`ready`) or prefixed (`status:ready`). The worker uses
whichever names the repo has, and plain names win if it has both. A repo
without a `ready` label is left alone, and so is a status the repo has no
label for.

If a task breaks because of something around it (the model API, the network,
the workspace), the agent retries it at the next git check, up to 3 attempts.
After that it gives up until the agent is restarted, which usually follows
fixing the cause (a token, the model URL). Tasks that ran and failed (turn
limit, unusable replies) are not retried.

To split the work, create several agents with the same git account and token,
one per trigger, each with the model that suits the job.

Saving a running agent's settings restarts its container so they take effect.
If the agent is busy (a task, or a git check), the restart waits until it's
done and the agent page shows "Restart pending" meanwhile.

### Gitea

Gitea works like GitHub, but the agent's **git base URL is required**: the
server's URL, e.g. `https://gitea.example.com` (there is no public default
server; an `http://` URL works too, and the git credentials follow its
scheme). Reviews are posted with Gitea's events (`APPROVED` / `REQUEST_CHANGES`
/ `COMMENT`), CI results come from the head commit's combined status, and CLI
engines open PRs with `gt` (Gitea's CLI, in the image) using the task's
`GITEA_TOKEN` and `GITEA_INSTANCE_URL` (the base URL). The details are in the
[Gitea section of docs/github.md](docs/github.md#gitea).

## Accounts

CLI engines log in with an account rather than an API key per agent, so logins
are their own objects: the **Accounts** page lists, creates, renames and deletes
them. One account per provider is shared by every agent that uses its engine.

| Kind | Credentials |
| --- | --- |
| API key (Doppio loop) | a pasted key for OpenAI / Anthropic / Mistral / a custom `provider/model` |
| OpenAI-compatible endpoint | base URL + token (e.g. a local LLM; uses the extra hosts / CA bundle settings) |
| Claude Code | the long-lived token from `claude setup-token`, pasted |
| Codex CLI | ChatGPT login: **Log in with ChatGPT** on the Accounts page (device code), or the `~/.codex/auth.json` of a `codex login`, pasted |
| Mistral Vibe | the `MISTRAL_API_KEY` Vibe writes to `~/.vibe/.env`, pasted |

Credentials are stored once under `DATA_DIR/accounts/<id>/` (mode 0600), are
never returned by the API (only which fields are set) and never written to
events or logs. An agent references an account in its settings; the manager
passes the account's credentials into the agent's container on start, read-only.
Deleting an account is refused while an agent still uses it, with the list of
those agents. Existing per-agent API tokens keep working; moving them to an
account is optional.

## Skills

Use the **Skills** page to paste a `SKILL.md` or upload a `.zip` or
`.tar.gz` containing one skill. The YAML frontmatter must include a unique
lowercase slug for `name` and a short `description`. A skill can contain up
to 100 UTF-8 text files totaling 1 MiB. Edit the files in the library and
assign the skill from an agent's page.

Each assignment can apply to all triggers or a checked subset, including
portal tasks. Repository globs such as `org/*` and `group/subgroup/project`
restrict a skill to matching git tasks. Use `*` and `?` within a path
component. The glob and repository must have the same number of components.
Leave repository globs blank to allow any repository and portal
tasks. Library and assignment changes apply from the next task without
restarting the container. Deleting a skill removes all its assignments.

| Engine | Where it receives assigned skills |
| --- | --- |
| Codex CLI | `~/.agents/skills/` in the task HOME |
| Mistral Vibe | A directory in the task HOME added through `VIBE_SKILL_PATHS` |
| Qwen Code | `~/.qwen/skills/` in the task HOME |
| Doppio loop | The prompt lists skill descriptions and paths for the `read_file` tool |

The CLI engines still discover skills shipped by the repository. The worker
removes portal skills with the task HOME and records their names and short
version hashes in the task's events.

## Engines

An agent's **engine** runs its tasks. Four are available: the **Doppio loop**
(the default), Doppio's own tool loop over the agent's model API,
**Mistral Vibe**, which runs the task headless in the prepared repository
(`vibe --prompt-file … --output streaming --agent auto-approve --max-turns N
--workdir <repo> --model <alias>`), and **Qwen Code**, which runs it headless
the same way (`qwen --yolo -o stream-json --max-session-turns N --auth-type
openai -m <model>`, prompt on stdin, the endpoint's URL and key passed in
`OPENAI_BASE_URL`/`OPENAI_API_KEY`), logged in with the
OpenAI-compatible endpoint account — meant for a
local LLM behind such an API, and **Codex CLI** (`codex exec --json
--dangerously-bypass-approvals-and-sandbox --skip-git-repo-check
-C <repo> -m <model> -o <file> -`, prompt on stdin), logged in with a ChatGPT
account. Claude Code is listed in the agent form and will become selectable
when it's added; the agent image already ships it, with `gh`, `glab` and `gt`
(Gitea's CLI) to open pull/merge requests. Whatever the engine, the worker handles the git side: triggers,
workspace, guidance and posting the answer.

### Sessions (Codex, Vibe)

With Codex and Vibe, a piece of work keeps one engine session. An agent
that implements an issue goes on in the same session for each round of
feedback on the pull request it opened, so the persona, the repository
guidance and what it already read are not sent again: the resumed session
gets only the playbook, the workspace, the CI results and the new comments
(`codex exec resume <id>`, `vibe --resume <id>`). Sessions are named after
the work: `write:<provider>:<owner>/<repo>:branch:<branch>` for tasks that
may push (an issue and the pull request from its branch share one),
`read:<provider>:<owner>/<repo>:pr<N>` or `…:issue<N>` for reviews and
mentions. Read-only tasks hold no git token, so they never resume a session
that had one. A session resumes only for the same setup: after a change to
the agent's persona or standing task, its skills or the repository's
guidance files (AGENTS.md, CONTRIBUTING.md…), its model or account, or for
a review after a mention (mentions are not sent the guidance), the task
starts afresh. The guidance is recorded as the run left it, so the agent's
own edits to it on its branch keep the session.

Between tasks the sessions live in the workspace's `.engine-sessions`,
which only the worker (root) reads: a task gets its own session restored
into its engine home and it is moved back afterwards. The worker refuses
links anywhere on those paths, and kills every process of the engine user
(and checks they are gone) before it touches the sessions, so nothing the
engine leaves running can redirect it. The workspace itself is root's and
sticky (mode 1777): the engine can create files there but cannot rename or
remove root's, the store included. A session holds at most 10,000 files and
256 MiB, all of them the engine user's, and every Vibe journal leaves Vibe's
shared home after each run. A session no task used
for 14 days is deleted, and so is one whose resumed run broke (the retry
starts afresh). Both engines summarize the conversation once it reaches
100k tokens, because every request resends the whole context. The Doppio
loop and Qwen Code start every task from scratch.

For the same reason the worker keeps their context lean: their prompt asks
them to read only the parts of files they need and to cut long output;
Codex keeps at most 4,000 tokens of each command's output
(`tool_output_token_limit`), runs without its `goals` and `sleep_tool`
tools, and is not sent the root `AGENTS.md`, which it loads by itself.

The Doppio loop calls the model's tools with the provider's built-in tool
calling (OpenAI-compatible `tools`/`tool_calls`, Anthropic
`tools`/`tool_use`/`tool_result`) and falls back to tool calls as JSON in the
reply when the server does not support it; the agent settings can force either
format.

A CLI engine logs in with a shared **account** instead of an API key per agent:
for Mistral Vibe that is a Mistral account's key (the `MISTRAL_API_KEY` Vibe
writes to `~/.vibe/.env`), which the worker passes to the container and Vibe
picks up from there. Vibe's own sandbox and approval prompts stay off
(`--agent auto-approve`): the agent's Docker container is the sandbox. The
worker streams Vibe's output to the portal (assistant text, tool calls and
results), takes its final message as the task's answer, and reads Vibe's
`export.json` (`--output-dir`) for the outcome and the token usage shown on
the task. Pull/merge requests are opened with `gh` / `glab` / `gt` — the playbooks
say so for CLI engines.

Vibe has its own names for the models a Mistral subscription covers
(`mistral-large-4-0-3`, `mistral-medium-3.5`, `glm-5-3`, `zai-glm-5-3-flash`;
the portal lists them when the engine is Mistral Vibe) and refuses the API
names such as `mistral-large-4` before calling the API. It learns the plan's
list during a run and caches it in its home, `~/.vibe`, which the worker keeps
in the agent's workspace (`.vibe-home/`) so the cache survives container
restarts; the image's `config.toml` (update checks and the commit signature
off) replaces the stored
one at each start. If Vibe still refuses the agent's model, the worker does a
one-line warm-up run so Vibe fetches the list, then runs the task on the
agent's model. Only a model that is still unknown after that (not in the
plan, or a typo) runs on Vibe's default model, with an error on the task. The
key (`.env`) and the run files (`vibe-runs/`) stay in the workspace, never
inside a repository checkout.

Qwen Code does its own tool loop with `--yolo` (its sandbox and approval
prompts stay off; `--sandbox` is never passed, since it would run commands
through Docker or Podman on the host): the agent's container is the sandbox.
The worker streams its `stream-json` output to the portal (assistant text,
tool calls, results), takes its final message as the task's answer and maps
its outcome: turn limit -> failed, usage limit -> retried later, crash,
network or auth error -> retried at the next git check. The endpoint's extra
hosts and CA bundle apply: as a Node CLI, Qwen reads `NODE_EXTRA_CA_CERTS`
(the worker points it at the bundle), not `SSL_CERT_FILE`. Its usage
statistics, self-updates and managed auto-memory are off: the memory pass
would cost an extra model call after every task, for memories the per-task
home discards. So is its commit and PR attribution (`gitCoAuthor`).

No engine signs its work: Vibe's and Qwen's `Co-authored-by` trailers (and
Qwen's AI-attribution git notes and PR line) are off in the image, so an
agent's commits carry only its own name.

Codex CLI logs in with the **Codex account**: the `auth.json` codex writes
after a ChatGPT login. **Log in with ChatGPT** on the Accounts page runs
`codex login --device-auth` in a throwaway container from the agent image and
shows the link to open and the one-time code to enter; when the code is
entered, the login is stored on the account. (Pasting the `auth.json` of a
`codex login` done elsewhere works too.) Each task copies the login into its
own codex home; without one, the agent's own OpenAI API key goes in
`CODEX_API_KEY`. Codex's sandbox and approval prompts stay off: the agent's
container is the sandbox. The worker streams its JSONL events to the portal
(messages, reasoning, commands and their output, file changes), takes its
final message (`-o`) as the task's answer and maps the turn's end: completed
-> done, the plan's usage limit or a rate limit -> retried later, any other
failure (auth, network) -> retried at the next git check. There is no turn
limit, only the task's time limit. Codex's update check and analytics are off.

ChatGPT refresh tokens are single-use, so several agents sharing one login
must never refresh it themselves: the first refresh would lock the others
out. The manager owns the login instead. Every hour it refreshes any login
whose access token expires within two days (codex itself only refreshes an
expired token) and writes the new tokens into each deployed agent using the
account; their next task picks them up, no restart needed. If an agent's
codex refreshes the login anyway, the worker hands the new tokens back and
the manager adopts them, but only a later refresh of the same ChatGPT
account. A refresh that fails shows on the agents' pages; log in again then.

Each task has a time limit (30 minutes by default, set per agent). A task
still running then is stopped and retried at a later git check, like other
infrastructure failures.

The agent's container is the sandbox, hardened: it drops every capability
except the six the worker needs to run engines as another user (`CHOWN`,
`DAC_OVERRIDE`, `FOWNER`, `KILL`, `SETGID`, `SETUID`), cannot gain any, and
runs under memory, CPU and process limits
(`AGENT_MEMORY`/`AGENT_CPUS`/`AGENT_PIDS_LIMIT`, see Configuration; another
capability can be handed back with `AGENT_CAP_ADD`). The engines hold none of
them: they run as a non-root user. Inside it, only the
worker runs privileged; every engine — the Doppio loop's shell tool, the CLIs —
runs as an unprivileged user that cannot read the agent's own tokens in
`/agent/state` and gets a per-task HOME with only what the task needs:
reviews, mentions and portal messages no git token at all, assigned issues
and PRs the git token to push with. The worker reads the config itself,
updates the repository (through a root-owned mirror of it) and posts the
answers. On a pull/merge request (reviews, assigned PRs, mentions on
a PR) the worker also fetches the CI results for the head commit and puts
them in the prompt, failures first: without a token the engine couldn't read
them on a private repository. One key is necessarily in the engine's reach: a CLI engine's model
key or login (`MISTRAL_API_KEY` for Mistral Vibe) is passed into its
environment, so a steered CLI engine can read and spend it. Only the
Doppio loop keeps the model key away from the engine, with the worker.

## Configuration

Manager environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `ADDR` | `:8080` | Listen address |
| `DATA_DIR` | `./data` (`/opt/doppio/data` in compose) | State: store, tokens, agent workspaces |
| `STATIC_DIR` | `./web/build` | Built SPA to serve |
| `PORTAL_PASSWORD` | _(empty = no login)_ | Portal login password |
| `AGENT_IMAGE` | `doppio-agent:latest` | Image for agent containers |
| `AGENT_NETWORK` | `doppio_agents` | Shared Docker network |
| `MANAGER_URL` | `http://manager:8080` | URL agents use to reach the manager |
| `MAX_TASKS_PER_AGENT` | `5` | Finished (done/failed) tasks kept per agent, each with its log, from 1 to 50. Older ones are deleted for good. Pending and running tasks always stay. Each task keeps its newest 1,000 log lines |
| `DOCKER_BIN` | `docker` | Docker CLI binary |
| `AGENT_EXTRA_HOSTS` | _(empty)_ | Comma-separated `name:ip` entries added to every agent's `/etc/hosts` |
| `AGENT_CA_BUNDLE` | _(empty)_ | PEM file of extra CA certificates agents trust, on top of the system ones |
| `AGENT_MEMORY` | `4g` | Memory limit per agent container (docker `--memory` syntax; empty = no limit) |
| `AGENT_CPUS` | `2` | CPU limit per agent container (docker `--cpus` syntax; empty = no limit) |
| `AGENT_PIDS_LIMIT` | `512` | Process limit per agent container (docker `--pids-limit`; empty = no limit) |
| `AGENT_CAP_ADD` | _(empty)_ | Capabilities given back to agent containers on top of the worker's six; all others are dropped |

### Local / self-hosted model servers

Agent containers use Docker's DNS, which can't resolve names that only work
on the host (mDNS `*.local`, LAN names without a search domain), and they
reject self-signed certificates. For a local server such as
`https://llm-server:8443/v1`, map the name and trust its CA:

```sh
mkdir -p /opt/doppio/data/ca && cp llm-server-ca.pem /opt/doppio/data/ca/
AGENT_EXTRA_HOSTS=llm-server:192.168.1.50 \
AGENT_CA_BUNDLE=/opt/doppio/data/ca/llm-server-ca.pem ./deploy/up.sh
```

The bundle must be readable by the manager (under `DATA_DIR` in compose); it
is copied into each agent's state dir when the agent is (re)deployed, and
trusted by the worker and the commands it runs (git, curl, requests). Redeploy
existing agents after changing either setting.

Compose only: `BIND_ADDR` (default `127.0.0.1`) is the host interface the
portal port is published on.

## Development

```sh
go run ./cmd/server            # API on :8080, state in ./data
cd web && npm ci && npm run dev  # UI on :5173, /api proxied to :8080
go test ./...                  # backend tests
cd web && npm run check        # type-check the UI
```

Deploying agents in dev mode needs the agent image
(`docker build -f deploy/Dockerfile.agent -t doppio-agent:latest .`)
and `MANAGER_URL` set to an address the containers can reach, e.g.
`http://host.docker.internal:8080`.

## Layout

```
cmd/server/     Go API — also serves the built SPA
internal/       api (routes/SSE/auth), store (JSON), runtime (docker), model
web/            SvelteKit SPA
deploy/         Dockerfiles, docker-compose.yml, up.sh / down.sh
```

Agent containers run the generic worker `deploy/agent/agent_worker.py`.

### Agent image

`deploy/Dockerfile.agent` builds the image the agent containers run. Besides
the worker (Python + git), it ships what agents need to work a checkout on
their own, at pinned versions (build args at the top of the file):

| Tool | Purpose |
| --- | --- |
| `claude`, `codex`, `vibe`, `qwen` | The coding CLIs, for the CLI engines. |
| `gh`, `glab`, `gt` | Opening pull/merge requests; CLI engines don't have Doppio's `create_pr` tool. |
| `go` | Running `go test ./...` on a checkout (the version `go.mod` builds with). |
| `make`, `gcc` | A repo's `make check`/`make test`; cgo, which `go test -race` needs. |
| `uv` | A Python checkout's `uv sync` and `uv run ...` (ruff, mypy, pytest at the versions the project pins). Its cache, like Go's and npm's, lives in the agent's workspace. |
| `node` + `npm` | Running `npm ci` and `npm run check` in `web/` (Node 22, as in CI and `Dockerfile.manager`). |

Every download is verified with a SHA-256 checksum (a build arg next to its
version, so a bump changes both), and the CLIs' own update checks are off in
the image, so a pinned version is what actually runs. The build picks the
assets for the host architecture: amd64 and arm64 are supported. Mistral
Vibe lives in its own virtual environment (`/opt/vibe`, its commands linked
onto `PATH`), so its dependencies stay out of the system Python that the
worker and the agents' shell use.

The build is multi-stage: every download happens in a build stage (codex,
gh/glab, Go, npm, pip), so the caches and the leftovers never reach the final
image, which is **3.15 GB** on disk. It is dominated by the CLIs themselves
(Claude Code ~340 MB, codex ~320 MB, Mistral Vibe ~400 MB, Qwen Code
~120 MB) and the Go toolchain (~250 MB). CI prints the real size
(`docker image ls doppio-agent:ci`) on every build.

## Contributing

Issues and pull requests are welcome. Please run `go test ./...` and
`npm run check` (in `web/`) before opening a PR. Report security issues
privately as described in [SECURITY.md](SECURITY.md).

## License

Apache License 2.0 — see [LICENSE](LICENSE). Copyright 2026 AmarettoLabs.
