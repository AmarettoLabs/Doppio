#!/usr/bin/env python3
"""Generic agent worker, run inside the per-agent container by the manager.

Config is read from AGENT_CONFIG (a JSON file mounted read-only, written by
the manager with mode 0600):

    {"agent": {...full agent config incl. secrets...},
     "managerUrl": "http://manager:8080",
     "managerToken": "..."}

Loop: claim pending tasks from the manager (manual tasks from the portal, or
mention/assigned tasks this worker creates itself), run them through the
configured LLM provider, post the reply back to the git host when the task
came from a mention, and stream every step as an event to the manager so the
portal can show live logs and discussions.

The worker runs as root (it must read AGENT_CONFIG, mode 0600); everything the
model steers (the shell tool, the CLI engines) runs as an unprivileged user
that cannot read /agent/state — see the "engine user" section.
"""
import datetime
import fnmatch
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

CFG_PATH = os.environ.get("AGENT_CONFIG", "/agent/config.json")
# The shared account's credentials, written by the manager next to the config
# (read-only mount); absent when the agent uses its own API token.
ACCOUNT_PATH = os.environ.get("AGENT_ACCOUNT", "/agent/state/account.json")
WS = os.environ.get("AGENT_WORKSPACE", "/agent/workspace")
TASK_POLL_SECONDS = 5

DEFAULT_BASE = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "mistral": "https://api.mistral.ai/v1",
}


def log(*a):
    print("[doppio]", *a, flush=True)


def load_account():
    """The shared account's credentials (field -> value), or {} when the agent
    has no account. Never logged."""
    try:
        with open(ACCOUNT_PATH) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def apply_account(agent, account):
    """Overlay the shared account on the agent config: an API-key account
    replaces the model token/base, a CLI account (claude-code, codex, vibe)
    hands its credentials to the engine instead of an API key."""
    if not account:
        return agent
    out = dict(agent)
    if account.get("apiToken"):
        out["apiToken"] = account["apiToken"]
    if account.get("baseURL"):
        out["apiBase"] = account["baseURL"]
    if account.get("token"):
        out["accountToken"] = account["token"]  # e.g. claude setup-token
    if account.get("apiKey"):
        out["accountToken"] = account["apiKey"]  # e.g. Vibe's MISTRAL_API_KEY
    if account.get("authJson"):
        out["codexAuth"] = account["authJson"]  # Codex's auth.json (ChatGPT login)
    return out


def normalize_login(s):
    return (s or "").strip().lstrip("@")


def normalize_repo(r):
    """Accept 'owner/repo', URLs ('https://github.com/owner/repo.git',
    'git@host:owner/repo.git') and strip suffixes -> 'owner/repo'."""
    r = (r or "").strip().rstrip("/")
    if r.endswith(".git"):
        r = r[:-4]
    if "://" in r:  # https://host/owner/repo
        r = r.split("://", 1)[1].split("/", 1)[-1]
    elif r.startswith("git@"):  # git@host:owner/repo
        r = r.split(":", 1)[-1]
    return r.strip("/")


SYSTEM_CA = "/etc/ssl/certs/ca-certificates.crt"
CA_BUNDLE = "/tmp/doppio-ca-bundle.pem"  # the live bundle of a running worker
_ssl_ctx = None


def setup_extra_ca(bundle=CA_BUNDLE):
    """Trust the extra CAs the manager mounted (DOPPIO_EXTRA_CA) on top of the
    system ones, for this worker and for the commands its shell tool runs
    (git, curl, python requests...). NODE_EXTRA_CA_CERTS covers the Node-based
    CLIs (claude, qwen) and npm, which ignore SSL_CERT_FILE. bundle is where
    the combined file goes; tests pass their own path, so running the suite
    inside an agent never touches the live one."""
    global _ssl_ctx
    extra = os.environ.get("DOPPIO_EXTRA_CA")
    if not extra:
        return
    with open(bundle, "w") as out:
        if os.path.exists(SYSTEM_CA):
            with open(SYSTEM_CA) as f:
                out.write(f.read().rstrip("\n") + "\n")
        with open(extra) as f:
            out.write(f.read())
    for k in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
              "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS"):
        os.environ[k] = bundle
    _ssl_ctx = ssl.create_default_context(cafile=bundle)
    log("trusting extra CA certificates from", extra)


def http_json(method, url, headers, body=None, timeout=30):
    """HTTP request returning parsed JSON; HTTP errors carry the response body."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {e.code} from {url}: {detail}") from e
    return json.loads(raw) if raw else None


def looks_like_no_tool_support(msg):
    """Whether a 400/422 API error complains about the tools/tool_choice
    parameter itself: the server does not implement tool definitions. Only
    such errors may switch the loop to the text format; anything else (a bad
    message sequence, a missing field...) is a conversation bug that switching
    cannot fix."""
    low = (msg or "").lower()
    if not re.search(r"http 4(?:00|22)\b", low):
        return False
    # The parameter as its own word (tools, tool_choice, functions...), not
    # the message fields tool_calls/tool_use/tool_result, which point at a
    # conversation bug.
    if not re.search(r"(?<![a-z_])(tools?|tool_choice|functions?|function_call)(?![a-z_])", low):
        return False
    return any(k in low for k in (
        "support", "not implemented", "unknown", "unrecognized", "invalid",
        "forbidden", "not permitted", "not allowed", "param", "field",
        "argument",
    ))


class Manager:
    """Client for the manager's internal API."""

    def __init__(self, cfg):
        self.base = cfg["managerUrl"].rstrip("/")
        self.token = cfg["managerToken"]
        self.agent_id = cfg["agent"]["id"]

    def req(self, method, path, body=None):
        return http_json(
            method,
            self.base + path,
            {"Content-Type": "application/json", "X-Manager-Token": self.token},
            body,
        )

    def emit(self, type_, content, task_id=None):
        try:
            self.req(
                "POST",
                f"/api/internal/agents/{self.agent_id}/events",
                {"type": type_, "content": content, "taskId": task_id or ""},
            )
        except Exception as e:  # never die because the manager is unreachable
            log("emit failed:", e)

    def skills(self):
        return self.req("GET", f"/api/internal/agents/{self.agent_id}/skills")

    def next_task(self):
        return self.req("GET", f"/api/internal/agents/{self.agent_id}/next-task")

    def create_task(self, kind, title, inp, source=""):
        return self.req(
            "POST",
            f"/api/internal/agents/{self.agent_id}/tasks",
            {"kind": kind, "title": title, "input": inp, "source": source},
        )

    def report_codex_auth(self, auth_json):
        """Hand the manager an auth.json this agent's codex refreshed on its
        own: ChatGPT refresh tokens are single-use, so the shared copy is
        dead until the manager adopts the new one. Returns whether it did."""
        try:
            res = self.req("POST", f"/api/internal/agents/{self.agent_id}/codex-auth",
                           {"authJson": auth_json})
        except Exception as e:
            log("codex login report failed:", e)
            return False
        return bool((res or {}).get("adopted"))

    def finish(self, task_id, status, output="", error=""):
        try:
            self.req(
                "POST",
                f"/api/internal/tasks/{task_id}/finish",
                {"status": status, "output": output, "error": error},
            )
        except Exception as e:
            log("finish failed:", e)

    def set_poll(self, last_iso, next_iso):
        """Tell the manager when the last git poll ran and when the next one is.
        next_iso None means a check is in progress (the portal shows a spinner)."""
        try:
            self.req(
                "POST",
                f"/api/internal/agents/{self.agent_id}/poll",
                {"lastPollAt": last_iso, "nextPollAt": next_iso},
            )
        except Exception as e:
            log("set_poll failed:", e)


# Cap on one reply, unless the agent sets maxReplyTokens. Without one, a
# model that starts repeating itself keeps generating until the context is
# full; a local server keeps going after we time out (an hour of blocked GPU
# once). Hosted APIs stop when we give up, and reasoning models count their
# thinking in the cap, so they get more room. Keep in sync with
# model.HostedMaxReplyTokens / LocalMaxReplyTokens.
HOSTED_MAX_REPLY_TOKENS = 32768
LOCAL_MAX_REPLY_TOKENS = 8192
LLM_TIMEOUT = 300


def reply_token_cap(agent):
    if (agent.get("maxReplyTokens") or 0) > 0:
        return agent["maxReplyTokens"]
    default = DEFAULT_BASE.get(agent.get("provider"))
    base = (agent.get("apiBase") or "").strip().rstrip("/")
    hosted = default is not None and base in ("", default.rstrip("/"))
    return HOSTED_MAX_REPLY_TOKENS if hosted else LOCAL_MAX_REPLY_TOKENS


class ReplyTruncated(Exception):
    """The reply hit the agent's reply cap: usually a model looping."""


class NoToolSupport(Exception):
    """The server rejected the tool definitions; the caller may fall back to
    the text format (only before any native turn was sent, see doppio_engine)."""


class Reply:
    """One assistant reply: its text and its tool calls as (id, name, args)
    in order. A reply without tool calls is a final answer."""

    def __init__(self, text="", calls=None):
        self.text = text
        self.calls = calls or []  # [(id, name, args)]

    def __repr__(self):
        return f"Reply({self.text[:40]!r}, {[(n, a) for _, n, a in self.calls]!r})"

    @classmethod
    def from_openai(cls, out):
        """Parse a chat-completions reply."""
        message = (out.get("choices") or [{}])[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, list):  # some servers return content blocks
            content = "".join(b.get("text", "") for b in content if isinstance(b, dict))
        calls = []
        for i, tc in enumerate(message.get("tool_calls") or []):
            fn = (tc or {}).get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except json.JSONDecodeError:
                    args = None
            if fn.get("name") and isinstance(args, dict):
                calls.append((tc.get("id") or f"call_{i}", fn["name"], dict(args)))
        return cls(content or "", calls)

    @classmethod
    def from_anthropic(cls, out):
        """Parse an Anthropic messages reply."""
        text, calls = [], []
        for i, b in enumerate(out.get("content") or []):
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                text.append(b.get("text", ""))
            elif b.get("type") == "tool_use":
                calls.append((b.get("id") or f"call_{i}", b.get("name"), dict(b.get("input") or {})))
        return cls("".join(text), calls)

    def to_openai(self):
        """The reply as assistant message(s) for the next request."""
        msg = {"role": "assistant", "content": self.text or None}
        if self.calls:
            msg["tool_calls"] = [
                {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                for cid, name, args in self.calls]
        return [msg]

    def to_anthropic(self):
        """The reply as assistant message(s) for the next request."""
        blocks = [{"type": "text", "text": self.text}] if self.text else []
        blocks += [{"type": "tool_use", "id": cid, "name": name, "input": args}
                   for cid, name, args in self.calls]
        return [{"role": "assistant", "content": blocks}]


class ToolResults:
    """The outcomes of one reply's tool calls, sent back to the model in the
    next request. OpenAI wants one tool message per call; Anthropic wants
    them all in one user message."""

    def __init__(self, results):
        self.results = results  # [(call_id, output)]

    def to_openai(self):
        return [{"role": "tool", "tool_call_id": cid, "content": out} for cid, out in self.results]

    def to_anthropic(self):
        return [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": cid, "content": out} for cid, out in self.results]}]


class UserMessage:
    """A plain user message: the task prompt or a nudge."""

    def __init__(self, content):
        self.content = content

    def to_openai(self):
        return [{"role": "user", "content": self.content}]

    def to_anthropic(self):
        return [{"role": "user", "content": self.content}]


def openai_tools():
    """The Doppio tools as OpenAI tool definitions."""
    return [{"type": "function", "function": spec} for spec in TOOL_DEFS.values()]


def anthropic_tools():
    """The Doppio tools as Anthropic tool definitions."""
    return [{"name": spec["name"], "description": spec["description"],
             "input_schema": spec["parameters"]} for spec in TOOL_DEFS.values()]


def tool_spec(agent, native):
    """The tool instructions that go with the system prompt: the provider's
    built-in tool calling, or tool calls as JSON in the reply. The leading
    separator keeps them off the persona and standing task."""
    repos = ", ".join(normalize_repo(r) for r in (agent.get("gitRepos") or [])) or "(none configured)"
    spec = TOOL_SPEC_NATIVE if native else TOOL_SPEC
    return "\n\n" + spec.replace("{repos}", repos)


def llm_call(agent, system, messages, tools=False):
    """One chat call to the agent's provider. Returns the assistant reply as
    a Reply; raises ReplyTruncated when it was cut off at the reply cap, and
    NoToolSupport when the server rejects the tool definitions. tools=False
    sends no tool definitions (the text format)."""
    provider = agent["provider"]
    model = agent["model"]
    key = agent.get("apiToken") or ""
    base = (agent.get("apiBase") or DEFAULT_BASE.get(provider, "")).rstrip("/")
    cap = reply_token_cap(agent)
    spec = tool_spec(agent, tools)
    if provider == "anthropic":
        url = base + "/v1/messages"
        body = {
            "model": model,
            "max_tokens": cap,
            "system": system + spec,
            "messages": [b for m in messages for b in m.to_anthropic()],
        }
        if tools:
            body["tools"] = anthropic_tools()
        headers = {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
    else:  # openai, mistral: OpenAI-compatible chat completions
        url = base + "/chat/completions"
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system + spec}]
            + [b for m in messages for b in m.to_openai()],
        }
        if tools:
            body["tools"] = openai_tools()
        # OpenAI's newer models reject max_tokens; others (Mistral, vLLM, ...)
        # all take it.
        body["max_completion_tokens" if provider == "openai" else "max_tokens"] = cap
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    try:
        out = http_json("POST", url, headers, body, timeout=LLM_TIMEOUT)
    except RuntimeError as e:
        if tools and looks_like_no_tool_support(str(e)):
            raise NoToolSupport(str(e)) from e
        raise
    if provider == "anthropic":
        if out.get("stop_reason") == "max_tokens":
            raise ReplyTruncated(f"reply cut off at {cap} tokens")
        return Reply.from_anthropic(out)
    if out["choices"][0].get("finish_reason") == "length":
        raise ReplyTruncated(f"reply cut off at {cap} tokens")
    return Reply.from_openai(out)


# ---------- git providers ----------


def gh_base(agent):
    """api.github.com, or a GitHub Enterprise base (gitBaseURL[/api/v3])."""
    base = (agent.get("gitBaseURL") or "").rstrip("/")
    if not base:
        return "https://api.github.com"
    if "/api/v3" not in base and "api.github.com" not in base:
        base += "/api/v3"
    return base


def gh_req(agent, method, url, body=None):
    return http_json(
        method,
        url,
        {
            "Authorization": "Bearer " + (agent.get("gitToken") or ""),
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
        body,
    )


def gl_req(agent, method, path, body=None):
    base = (agent.get("gitBaseURL") or "https://gitlab.com").rstrip("/")
    return http_json(
        method,
        base + path,
        {"PRIVATE-TOKEN": agent.get("gitToken") or "", "Content-Type": "application/json"},
        body,
    )


def gt_base(agent):
    """<gitBaseURL>/api/v1: Gitea's API root. Gitea has no public default
    server, so gitBaseURL is required (the API validates it)."""
    return (agent.get("gitBaseURL") or "").rstrip("/") + "/api/v1"


def gt_req(agent, method, path, body=None):
    # Gitea takes the token as the password of any user, or bare as
    # "Authorization: token <token>".
    return http_json(
        method,
        gt_base(agent) + path,
        {"Authorization": "token " + (agent.get("gitToken") or ""),
         "Content-Type": "application/json"},
        body,
    )


def _tag(data, repo):
    out = []
    for it in (data or {}).get("items", []):
        it["_kind"] = "pull_requests" if "pull_request" in it else "issues"
        it["_repo"] = repo
        out.append(it)
    return out


TRIGGERS = ("review_requests", "mentions", "assigned_issues", "assigned_prs")
ASSIGNED_TRIGGERS = ("assigned_issues", "assigned_prs")

# Task kind recorded for each trigger (assigned issues and PRs are told apart
# by the task source, e.g. "github:o/r#issues:3" vs "...#pull_requests:4").
TRIGGER_KIND = {
    "review_requests": "review",
    "mentions": "mention",
    "assigned_issues": "assigned",
    "assigned_prs": "assigned",
}


def agent_triggers(agent):
    """The triggers the agent responds to; all of them when unset."""
    return set(agent.get("triggers") or TRIGGERS)


def _github_search(agent, mgr, repo, qualifier, kind_q, login):
    """Open items of repo matching qualifier:login, falling back to a global
    search filtered to repo when the repo-scoped one fails (422/404 usually
    means the token cannot see the repo that way)."""
    q = f"repo:{repo} {qualifier}:{login} {kind_q}"
    url = gh_base(agent) + "/search/issues?" + urllib.parse.urlencode({"q": q, "per_page": 30})
    try:
        return (gh_req(agent, "GET", url) or {}).get("items", [])
    except Exception as e:
        log("repo-scoped query failed:", q, e)
        if mgr:
            mgr.emit("log", f"repo-scoped search failed for {repo} ({q}): {e}; trying a global search")
    gq = f"{qualifier}:{login} {kind_q}"
    gurl = gh_base(agent) + "/search/issues?" + urllib.parse.urlencode({"q": gq, "per_page": 50})
    try:
        gdata = gh_req(agent, "GET", gurl) or {}
    except Exception as e2:
        log("global query failed:", gq, e2)
        if mgr:
            mgr.emit("error", f"github poll failed ({gq}): {e2}")
        return []
    return [it for it in gdata.get("items", [])
            if (it.get("repository_url") or "").endswith("/repos/" + repo)]


# GitHub search qualifiers per trigger.
GITHUB_QUERIES = (
    ("mentions", "is:issue", "mentions"),
    ("mentions", "is:pull-request", "mentions"),
    ("assignee", "is:issue", "assigned_issues"),
    ("assignee", "is:pull-request", "assigned_prs"),
    ("reviewer", "is:pull-request", "review_requests"),
)


def find_git_items(agent, mgr=None):
    """Open items of the watched repos matching the agent's triggers, each
    tagged with _repo, _kind and _trigger. One bad repo/query does not abort
    the rest; errors are reported."""
    login = normalize_login(agent.get("gitLogin"))
    triggers = agent_triggers(agent)
    items = []
    for raw_repo in agent.get("gitRepos") or []:
        repo = normalize_repo(raw_repo)
        if "/" not in repo:
            if mgr:
                mgr.emit("error", f"skipping malformed repo {raw_repo!r} (want owner/repo)")
            continue
        if agent.get("gitProvider") == "github":
            for qualifier, kind_q, trigger in GITHUB_QUERIES:
                if trigger not in triggers:
                    continue
                for it in _github_search(agent, mgr, repo, qualifier, kind_q, login):
                    if it.get("state") != "open":
                        continue
                    it["_kind"] = "pull_requests" if "pull_request" in it else "issues"
                    it["_trigger"] = trigger
                    it["_repo"] = repo
                    items.append(it)
            if triggers & {"review_requests", "assigned_prs"}:
                # Search indexing lags; also list open PRs directly and match
                # requested reviewers / assignees client-side (deterministic).
                try:
                    prs = gh_req(agent, "GET", f"{gh_base(agent)}/repos/{repo}/pulls?state=open&per_page=50") or []
                    for p in prs:
                        reviewers = {r.get("login") for r in p.get("requested_reviewers", [])}
                        assignees = {a.get("login") for a in p.get("assignees", [])}
                        for trigger, hit in (("review_requests", login in reviewers),
                                             ("assigned_prs", login in assignees)):
                            if hit and trigger in triggers:
                                items.append(dict(p, _kind="pull_requests", _repo=repo, _trigger=trigger))
                except Exception as e:
                    log("pulls list failed:", repo, e)
                    if mgr:
                        mgr.emit("error", f"github pulls list failed for {repo}: {e}")
        elif agent.get("gitProvider") == "gitlab":
            proj = urllib.parse.quote(repo, safe="")
            for kind, path, trigger in (
                ("issues", f"/api/v4/projects/{proj}/issues?assignee_username={login}&state=opened", "assigned_issues"),
                ("merge_requests", f"/api/v4/projects/{proj}/merge_requests?assignee_username={login}&state=opened", "assigned_prs"),
                ("merge_requests", f"/api/v4/projects/{proj}/merge_requests?reviewer_username={login}&state=opened", "review_requests"),
                ("issues", f"/api/v4/projects/{proj}/search?scope=issues&search=" + urllib.parse.quote("@" + login), "mentions"),
            ):
                if trigger not in triggers:
                    continue
                try:
                    for it in gl_req(agent, "GET", path) or []:
                        if it.get("state") not in (None, "opened"):
                            continue
                        it["_kind"] = kind
                        it["_trigger"] = trigger
                        it["_repo"] = repo
                        items.append(it)
                except Exception as e:
                    log("gitlab fetch failed:", path, e)
                    if mgr:
                        mgr.emit("error", f"gitlab poll failed for {repo} ({path}): {e}")
        elif agent.get("gitProvider") == "gitea":
            # Gitea has no search API like GitHub's: list the repo's open
            # items and match assignees / reviewers client-side. The PR
            # objects carry head.sha, which review requests are keyed by.
            for path, trigger in (
                (f"/repos/{repo}/issues?state=open&type=issues&assigned_by={urllib.parse.quote(login)}", "assigned_issues"),
                (f"/repos/{repo}/issues?state=open&mentioned_by={urllib.parse.quote(login)}", "mentions"),
            ):
                if trigger not in triggers:
                    continue
                try:
                    for it in gt_list(agent, path):
                        if it.get("state") != "open":
                            continue
                        # The issues endpoint returns PRs too; they carry a
                        # pull_request object, plain issues carry null.
                        it["_kind"] = "pull_requests" if it.get("pull_request") else "issues"
                        it["_trigger"] = trigger
                        it["_repo"] = repo
                        items.append(it)
                except Exception as e:
                    log("gitea fetch failed:", path, e)
                    if mgr:
                        mgr.emit("error", f"gitea poll failed for {repo} ({path}): {e}")
            if triggers & {"review_requests", "assigned_prs"}:
                try:
                    for p in gt_list(agent, f"/repos/{repo}/pulls?state=open"):
                        # Gitea sends null (not []) when a PR has no reviewers
                        # or assignees, and logins match case-insensitively.
                        reviewers = [r.get("login") for r in p.get("requested_reviewers") or []]
                        assignees = [a.get("login") for a in p.get("assignees") or []]
                        for trigger, hit in (("review_requests", any(same_login(r, login) for r in reviewers)),
                                             ("assigned_prs", any(same_login(a, login) for a in assignees))):
                            if hit and trigger in triggers:
                                items.append(dict(p, _kind="pull_requests", _repo=repo, _trigger=trigger))
                except Exception as e:
                    log("pulls list failed:", repo, e)
                    if mgr:
                        mgr.emit("error", f"gitea pulls list failed for {repo}: {e}")
    # dedupe by (repo, kind, number, trigger): the same PR can be both a
    # review request and an assigned PR, which are different jobs. Prefer the
    # copy from the PR listing: search results have no head SHA, which
    # review requests are keyed by.
    out = {}
    for it in items:
        num = it.get("number") or it.get("iid")
        key = (it.get("_repo", ""), it.get("_kind"), num, it.get("_trigger"))
        if key not in out or ("head" in it and "head" not in out[key]):
            out[key] = it
    return list(out.values())


def item_ref(agent, repo, it):
    num = it.get("number") or it.get("iid")
    return f"{agent.get('gitProvider')}:{repo}#{it.get('_kind', 'issues')}:{num}"


def item_url(it):
    return it.get("html_url") or it.get("web_url") or ""


def item_title(it):
    return it.get("title") or ""


def item_body(it):
    return (it.get("body") or it.get("description") or "")[:4000]


def item_updated(it):
    return it.get("updated_at") or ""


def recent_comments(agent, it, n=10):
    """Best-effort fetch of the last n comments for context, oldest first.
    On PRs this includes reviews and review comments (with file/line)."""
    try:
        repo, num = it["_repo"], item_number(it)
        out = []
        if agent.get("gitProvider") == "github":
            base = f"{gh_base(agent)}/repos/{repo}"
            for c in gh_list(agent, f"{base}/issues/{num}/comments"):
                out.append((c.get("created_at") or "", (c.get("user") or {}).get("login", "?"), c.get("body") or ""))
            if it.get("_kind") == "pull_requests":
                for r in gh_list(agent, f"{base}/pulls/{num}/reviews"):
                    if r.get("body") or r.get("state") in ("APPROVED", "CHANGES_REQUESTED"):
                        out.append((r.get("submitted_at") or "", (r.get("user") or {}).get("login", "?"),
                                    f"[review: {r.get('state', '').lower()}] {r.get('body') or ''}"))
                for c in gh_list(agent, f"{base}/pulls/{num}/comments"):
                    where = f"{c.get('path')}:{c.get('line') or c.get('original_line') or '?'}"
                    out.append((c.get("created_at") or "", (c.get("user") or {}).get("login", "?"),
                                f"[on {where}] {c.get('body') or ''}"))
        elif agent.get("gitProvider") == "gitlab":
            proj = urllib.parse.quote(repo, safe="")
            for c in gl_list(agent, f"/api/v4/projects/{proj}/{it['_kind']}/{num}/notes?sort=asc"):
                if not c.get("system"):
                    out.append((c.get("created_at") or "", (c.get("author") or {}).get("username", "?"), c.get("body") or ""))
        elif agent.get("gitProvider") == "gitea":
            base = f"/repos/{repo}"
            for c in gt_list(agent, f"{base}/issues/{num}/comments"):
                out.append((c.get("created_at") or "", (c.get("user") or {}).get("login", "?"), c.get("body") or ""))
            if it.get("_kind") == "pull_requests":
                for r in gt_list(agent, f"{base}/pulls/{num}/reviews"):
                    if r.get("state") not in GITEA_SUBMITTED_REVIEWS:
                        continue
                    if r.get("body") or r.get("state") in ("APPROVED", "REQUEST_CHANGES"):
                        out.append((r.get("submitted_at") or "", (r.get("user") or {}).get("login", "?"),
                                    f"[review: {r.get('state', '').lower()}] {r.get('body') or ''}"))
                    # Gitea lists review comments per review, not in one call.
                    for c in gt_list(agent, f"{base}/pulls/{num}/reviews/{r.get('id')}/comments"):
                        where = f"{c.get('path')}:{c.get('position') or c.get('original_position') or '?'}"
                        out.append((c.get("created_at") or "", (c.get("user") or {}).get("login", "?"),
                                    f"[on {where}] {c.get('body') or ''}"))
        out.sort(key=lambda x: x[0])
        return [(author, body[:1500]) for _, author, body in out[-n:]]
    except Exception as e:
        log("comment fetch failed:", e)
    return []


def gh_list(agent, url, max_pages=10):
    """GET a paginated GitHub list endpoint (oldest first), up to max_pages."""
    out = []
    sep = "&" if "?" in url else "?"
    for page in range(1, max_pages + 1):
        batch = gh_req(agent, "GET", f"{url}{sep}per_page=100&page={page}") or []
        out += batch
        if len(batch) < 100:
            break
    return out


def gl_list(agent, path, max_pages=10):
    """GET a paginated GitLab list endpoint, up to max_pages."""
    out = []
    sep = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        batch = gl_req(agent, "GET", f"{path}{sep}per_page=100&page={page}") or []
        out += batch
        if len(batch) < 100:
            break
    return out


_gt_page_sizes = {}  # gt_base -> the server's page cap


def gt_page_size(agent):
    """The Gitea server's page cap ([api] MAX_RESPONSE_ITEMS, 50 by default).
    A page shorter than the cap ends a list, so assuming 50 on a server that
    caps lower would silently cut every list after its first page. Read once
    per server; None (page until a page comes back empty) when unknown."""
    base = gt_base(agent)
    if base not in _gt_page_sizes:
        try:
            n = int((gt_req(agent, "GET", "/settings/api") or {}).get("max_response_items") or 0)
        except Exception as e:
            log("gitea api settings unavailable, paging until an empty page:", e)
            return None  # not cached: retried on the next list
        _gt_page_sizes[base] = n if n > 0 else None
    return _gt_page_sizes[base]


def gt_list(agent, path, max_pages=10):
    """GET a paginated Gitea list endpoint, up to max_pages. A page shorter
    than the server's page cap ends the list."""
    out = []
    sep = "&" if "?" in path else "?"
    size = gt_page_size(agent)
    for page in range(1, max_pages + 1):
        limit = f"limit={size}&" if size else ""
        batch = gt_req(agent, "GET", f"{path}{sep}{limit}page={page}") or []
        out += batch
        if not batch or (size and len(batch) < size):
            break
    return out


# Gitea's review list also holds review requests (REQUEST_REVIEW) and
# drafts (PENDING); only these states are reviews someone submitted.
GITEA_SUBMITTED_REVIEWS = ("APPROVED", "REQUEST_CHANGES", "COMMENT")


def item_number(it):
    return it.get("number") or it.get("iid")


def same_login(a, b):
    """Git logins are case-insensitive."""
    return bool(a) and normalize_login(a).lower() == normalize_login(b).lower()


def item_author(it):
    return (it.get("user") or {}).get("login") or (it.get("author") or {}).get("username") or ""


def owner_activity(agent, it):
    """The owner's comments (and, on PRs, reviews and review comments) on
    the item, as (created_at, body) pairs. Cached on the item for the pass."""
    if "_owner_activity" not in it:
        it["_owner_activity"] = _fetch_owner_activity(agent, it)
    return it["_owner_activity"]


def _fetch_owner_activity(agent, it):
    owner = normalize_login(agent.get("ownerLogin"))
    repo, num = it["_repo"], item_number(it)
    out = []
    if agent.get("gitProvider") == "github":
        base = f"{gh_base(agent)}/repos/{repo}"
        for c in gh_list(agent, f"{base}/issues/{num}/comments"):
            if same_login((c.get("user") or {}).get("login"), owner):
                out.append((c.get("created_at") or "", c.get("body") or ""))
        if it.get("_kind") == "pull_requests":
            for r in gh_list(agent, f"{base}/pulls/{num}/reviews"):
                if same_login((r.get("user") or {}).get("login"), owner) and r.get("submitted_at"):
                    out.append((r["submitted_at"], r.get("body") or ""))
            for c in gh_list(agent, f"{base}/pulls/{num}/comments"):
                if same_login((c.get("user") or {}).get("login"), owner):
                    out.append((c.get("created_at") or "", c.get("body") or ""))
    elif agent.get("gitProvider") == "gitlab":
        proj = urllib.parse.quote(repo, safe="")
        for n in gl_list(agent, f"/api/v4/projects/{proj}/{it['_kind']}/{num}/notes?sort=asc"):
            if not n.get("system") and same_login((n.get("author") or {}).get("username"), owner):
                out.append((n.get("created_at") or "", n.get("body") or ""))
    elif agent.get("gitProvider") == "gitea":
        base = f"/repos/{repo}"
        for c in gt_list(agent, f"{base}/issues/{num}/comments"):
            if same_login((c.get("user") or {}).get("login"), owner):
                out.append((c.get("created_at") or "", c.get("body") or ""))
        if it.get("_kind") == "pull_requests":
            for r in gt_list(agent, f"{base}/pulls/{num}/reviews"):
                if r.get("state") not in GITEA_SUBMITTED_REVIEWS:
                    continue
                if same_login((r.get("user") or {}).get("login"), owner) and r.get("submitted_at"):
                    out.append((r["submitted_at"], r.get("body") or ""))
                for c in gt_list(agent, f"{base}/pulls/{num}/reviews/{r.get('id')}/comments"):
                    if same_login((c.get("user") or {}).get("login"), owner):
                        out.append((c.get("created_at") or "", c.get("body") or ""))
    return out


def mentions_login(text, login):
    return re.search(r"(?<![\w-])@" + re.escape(login) + r"(?![\w-])", text or "", re.IGNORECASE) is not None


def last_request_actor(agent, it):
    """Who last assigned the agent to the item, or last requested its review
    (depending on the item's trigger). "" when unknown."""
    login = normalize_login(agent.get("gitLogin")).lower()
    repo, num = it["_repo"], item_number(it)
    review = it.get("_trigger") == "review_requests"
    if agent.get("gitProvider") == "github":
        actor = ""
        for e in gh_list(agent, f"{gh_base(agent)}/repos/{repo}/issues/{num}/events"):
            if review:
                hit = e.get("event") == "review_requested" and \
                    ((e.get("requested_reviewer") or {}).get("login") or "").lower() == login
            else:
                hit = e.get("event") == "assigned" and ((e.get("assignee") or {}).get("login") or "").lower() == login
            if hit:
                # In this API the "actor" of an assigned event is the assignee;
                # who did it is "assigner" (and "review_requester" for review
                # requests). Fall back to actor if GitHub ever drops them.
                who = e.get("review_requester" if review else "assigner") or e.get("actor") or {}
                actor = who.get("login") or ""
        return actor
    if agent.get("gitProvider") == "gitlab":
        proj = urllib.parse.quote(repo, safe="")
        phrase = "requested review from" if review else "assigned to"
        actor = ""
        for n in gl_list(agent, f"/api/v4/projects/{proj}/{it['_kind']}/{num}/notes?sort=asc"):
            body = n.get("body") or ""
            if n.get("system") and phrase in body and mentions_login(body.split(phrase, 1)[1], login):
                actor = (n.get("author") or {}).get("username") or ""
        return actor
    if agent.get("gitProvider") == "gitea":
        # The timeline's assignees/review_request entries name the target in
        # "assignee" and who did it in "user"; removed_assignee marks a
        # removal (un-assignment, withdrawn review request).
        actor = ""
        for e in gt_list(agent, f"/repos/{repo}/issues/{num}/timeline"):
            if e.get("type") != ("review_request" if review else "assignees") or e.get("removed_assignee"):
                continue
            if ((e.get("assignee") or {}).get("login") or "").lower() == login:
                actor = (e.get("user") or {}).get("login") or ""
        return actor
    return ""


def gitea_reviewed_after_request(agent, it):
    """True when the agent's latest review on the PR is newer than the latest
    review request for it. Gitea keeps a reviewer in requested_reviewers after
    they reviewed (GitHub drops them there), so without this every new head
    SHA would look like a fresh review request."""
    repo, num = it["_repo"], item_number(it)
    login = normalize_login(agent.get("gitLogin"))
    reviewed = ""
    for r in gt_list(agent, f"/repos/{repo}/pulls/{num}/reviews"):
        if r.get("state") in GITEA_SUBMITTED_REVIEWS and same_login((r.get("user") or {}).get("login"), login):
            reviewed = max(reviewed, r.get("submitted_at") or "")
    if not reviewed:
        return False
    requested = ""
    for e in gt_list(agent, f"/repos/{repo}/issues/{num}/timeline"):
        if e.get("type") == "review_request" and not e.get("removed_assignee") \
                and same_login((e.get("assignee") or {}).get("login"), login):
            requested = max(requested, e.get("created_at") or "")
    # Both times come from the same server, in the same format.
    return bool(requested) and reviewed > requested


def owner_requested(agent, it, since=""):
    """(ok, reason): whether the owner asked for this work. Assignments and
    review requests must have been made by the owner; a mention must be
    written by the owner (in the description or a comment newer than since)."""
    owner = normalize_login(agent.get("ownerLogin"))
    if not owner:
        return False, "the agent has no owner set"
    trigger = it.get("_trigger")
    if trigger == "mentions":
        if latest_owner_mention(agent, it) > since:
            return True, ""
        return False, f"not mentioned by {owner}"
    actor = last_request_actor(agent, it)
    what = "review requested" if trigger == "review_requests" else "assigned"
    if same_login(actor, owner):
        return True, ""
    return False, f"{what} by {actor or 'someone else'}, not {owner}"


def latest_owner_mention(agent, it):
    """Time of the owner's latest mention of the agent on the item (in its
    description or a comment/review), "" if none. Mentions are keyed by it,
    so each new mention is new work."""
    owner = normalize_login(agent.get("ownerLogin"))
    login = normalize_login(agent.get("gitLogin"))
    times = [ts for ts, body in owner_activity(agent, it) if mentions_login(body, login)]
    if same_login(item_author(it), owner) and mentions_login(it.get("body") or it.get("description"), login):
        times.append(it.get("created_at") or "")
    return max(times, default="")


def feedback_marker(agent, it):
    """Timestamp of the owner's latest comment/review on the item ("" if
    none). Assigned work is keyed by it, so new feedback is new work."""
    return max((ts for ts, _ in owner_activity(agent, it)), default="")


def parse_source(source):
    """'github:owner/repo#issues:12@suffix' -> ('github', 'owner/repo',
    'issues', '12'). The @suffix (head SHA or feedback time) is dropped."""
    provider, rest = source.split(":", 1)
    repo, tail = rest.split("#", 1)
    kind, num = tail.split(":", 1)
    return provider, normalize_repo(repo), kind, num.split("@", 1)[0]


def post_comment(agent, source, body):
    """Post the LLM reply as a comment on the task's source item."""
    provider, repo, kind, num = parse_source(source)
    if provider == "github":
        gh_req(agent, "POST", f"{gh_base(agent)}/repos/{repo}/issues/{num}/comments", {"body": body})
    elif provider == "gitlab":
        proj = urllib.parse.quote(repo, safe="")
        gl_req(agent, "POST", f"/api/v4/projects/{proj}/{kind}/{num}/notes", {"body": body})
    elif provider == "gitea":
        # Issues and PRs share the issues endpoint in Gitea.
        gt_req(agent, "POST", f"/repos/{repo}/issues/{num}/comments", {"body": body})


# A review's last line gives its verdict; the worker strips it and submits the
# rest as a GitHub review with that event (a GitLab approval for "approve").
# The review itself starts after a "REVIEW:" line, so anything the model writes
# before it in its final message (a last note about its checks) is not posted.
REVIEW_START_RE = re.compile(r"^[ \t*_`>#-]*REVIEW[ \t]*:[*_`]*[ \t]*", re.MULTILINE)
VERDICT_RE = re.compile(r"^[\s*_`>-]*verdict\s*:\s*[*_`]*\s*(approve|request changes|comment)\b[^\n]*$",
                        re.IGNORECASE | re.MULTILINE)
REVIEW_EVENTS = {"approve": "APPROVE", "request changes": "REQUEST_CHANGES", "comment": "COMMENT"}


def split_verdict(answer):
    """(review body, GitHub review event). The body is what follows the last
    "REVIEW:" line (the whole answer without one), minus the verdict line. The
    last verdict line wins; without one the review is a plain COMMENT."""
    found = list(VERDICT_RE.finditer(answer))
    event = "COMMENT"
    if found:
        m = found[-1]
        answer = answer[:m.start()] + answer[m.end():]
        event = REVIEW_EVENTS[m.group(1).lower()]
    starts = list(REVIEW_START_RE.finditer(answer))
    if starts:
        after = answer[starts[-1].end():]
        # A marker with nothing after it: keep what came before rather than post nothing.
        answer = after if after.strip() else answer[:starts[-1].start()]
    return answer.strip(), event


def post_review(agent, source, answer):
    """Submit a review task's answer as a pull request review whose event
    follows its verdict line. Returns the event used. GitHub refuses
    approving or requesting changes on one's own PR: that falls back to a
    COMMENT review so the findings are still posted."""
    body, event = split_verdict(answer)
    provider, repo, kind, num = parse_source(source)
    if provider == "github":
        url = f"{gh_base(agent)}/repos/{repo}/pulls/{num}/reviews"
        try:
            gh_req(agent, "POST", url, {"body": body, "event": event})
        except RuntimeError:
            if event == "COMMENT":
                raise
            event = "COMMENT"
            gh_req(agent, "POST", url, {"body": body, "event": event})
        return event
    if provider == "gitlab":
        proj = urllib.parse.quote(repo, safe="")
        gl_req(agent, "POST", f"/api/v4/projects/{proj}/{kind}/{num}/notes", {"body": body})
        if event == "APPROVE":
            gl_req(agent, "POST", f"/api/v4/projects/{proj}/{kind}/{num}/approve", {})
        return event
    if provider == "gitea":
        # Gitea's review events are APPROVED / REQUEST_CHANGES / COMMENT.
        event = {"APPROVE": "APPROVED"}.get(event, event)
        url = f"/repos/{repo}/pulls/{num}/reviews"
        try:
            gt_req(agent, "POST", url, {"body": body, "event": event})
        except RuntimeError:
            if event == "COMMENT":
                raise
            event = "COMMENT"
            gt_req(agent, "POST", url, {"body": body, "event": event})
        return event
    raise ValueError(f"unknown provider in {source!r}")


# ---------- status labels ----------
# Some repos track an assigned item's progress with labels: the owner adds
# `ready` when assigning it, the worker puts `in-progress` on it when a task
# starts and the agent's final status (`needs-review`, `question`, `on-hold`,
# `blocked`) when it ends, removing the item's other status labels. A repo
# names them plainly (`ready`) or with a `status:` prefix (`status:ready`):
# the worker writes whichever names the repo has, preferring plain ones. A
# repo without a ready label does not track status this way and is left alone.
STATUSES = ("ready", "in-progress", "needs-review", "question", "on-hold", "blocked")
STATUS_PREFIX = "status:"
STATUS_RE = re.compile(r"^[\s*_`>-]*status\s*:\s*[*_`]*\s*(needs[ -]review|question|on[ -]hold|blocked)\b[^\n]*$",
                       re.IGNORECASE | re.MULTILINE)
# A pull request's web page: /pull/ (GitHub), /pulls/ (Gitea),
# /merge_requests/ (GitLab). The whole URL is matched so that API URLs
# (GitHub's /repos/o/r/pulls/3, any /api/ path) don't count as links.
PR_LINK_RE = re.compile(r"\S*/(pull|pulls|merge_requests)/\d+")


def links_pr(text):
    return any("/api/" not in m.group(0) and "api.github" not in m.group(0)
               for m in PR_LINK_RE.finditer(text or ""))


def label_status(name):
    """The status a label stands for ("ready" for `ready` or `status:ready`), or None."""
    n = (name or "").strip().lower()
    if n.startswith(STATUS_PREFIX):
        n = n[len(STATUS_PREFIX):].strip()
    return n if n in STATUSES else None


def split_status(answer):
    """(answer without its status line, status). The last `STATUS:` line wins.
    Without one: "needs-review" when the answer links a pull request, else
    "question" (the answer is waiting on the owner)."""
    found = list(STATUS_RE.finditer(answer))
    if found:
        m = found[-1]
        status = m.group(1).lower().replace(" ", "-")
        return (answer[:m.start()] + answer[m.end():]).strip(), status
    return answer.strip(), "needs-review" if links_pr(answer) else "question"


def repo_status_labels(agent, repo):
    """{status: label name} of the repo's status labels; {} when the repo has
    no ready label."""
    if agent.get("gitProvider") == "github":
        names = [lb.get("name") or "" for lb in gh_list(agent, f"{gh_base(agent)}/repos/{repo}/labels")]
    elif agent.get("gitProvider") == "gitea":
        names = [lb.get("name") or "" for lb in gt_list(agent, f"/repos/{repo}/labels")]
    else:
        proj = urllib.parse.quote(repo, safe="")
        names = [lb.get("name") or "" for lb in gl_list(agent, f"/api/v4/projects/{proj}/labels")]
    found = {}
    for n in names:
        s = label_status(n)
        if s and (s not in found or not n.lower().startswith(STATUS_PREFIX)):
            found[s] = n
    return found if "ready" in found else {}


def set_status(agent, source, status):
    """Put the repo's label for status on the source item and take its other
    status labels (of either naming) off. Returns the label, or "" when the
    repo has none for status (nothing is changed then)."""
    provider, repo, kind, num = parse_source(source)
    want = repo_status_labels(agent, repo).get(status)
    if not want:
        return ""
    labels = fetch_item(agent, repo, kind, num).get("labels") or []
    current = [lb if isinstance(lb, str) else lb.get("name") or "" for lb in labels]
    drop = [n for n in current if label_status(n) and n.lower() != want.lower()]
    has = any(n.lower() == want.lower() for n in current)
    if provider == "github":
        base = f"{gh_base(agent)}/repos/{repo}/issues/{num}/labels"
        if not has:
            gh_req(agent, "POST", base, {"labels": [want]})
        for n in drop:
            gh_req(agent, "DELETE", f"{base}/{urllib.parse.quote(n, safe='')}")
    elif provider == "gitea":
        # Gitea takes label names on add but ids on remove.
        base = f"/repos/{repo}/issues/{num}/labels"
        if not has:
            gt_req(agent, "POST", base, {"labels": [want]})
        for lb in labels:
            if not isinstance(lb, dict):
                continue
            name = lb.get("name") or ""
            if label_status(name) and name.lower() != want.lower():
                gt_req(agent, "DELETE", f"{base}/{lb.get('id')}")
    else:
        proj = urllib.parse.quote(repo, safe="")
        gl_req(agent, "PUT", f"/api/v4/projects/{proj}/{kind}/{num}",
               {"add_labels": want, "remove_labels": ",".join(drop)})
    return want


def report_status(mgr, agent, t, status):
    """set_status for a task's item; failures are logged, never fatal."""
    try:
        label = set_status(agent, t["source"], status)
        if label:
            mgr.emit("action", f"labeled {t['source']} {label}", task_id=t["id"])
    except Exception as e:
        mgr.emit("error", f"could not set the {status} label on {t['source']}: {e}", task_id=t["id"])


def item_noun(it):
    if it.get("_kind") == "merge_requests":
        return "merge request"
    return "pull request" if it.get("_kind") == "pull_requests" else "issue"


def render_task_input(agent, repo, it):
    """The item's context for a task: what happened, title, description,
    recent discussion. The playbook and workspace are added when it runs."""
    noun, num = item_noun(it), item_number(it)
    owner = normalize_login(agent.get("ownerLogin"))
    what = {
        "review_requests": f"{owner} requested your review on {noun} #{num}",
        "mentions": f"{owner} mentioned you on {noun} #{num}",
        "assigned_issues": f"{owner} assigned you {noun} #{num}",
        "assigned_prs": f"{owner} assigned you {noun} #{num}",
    }.get(it.get("_trigger"), f"activity on {noun} #{num}")
    lines = [
        f"{what} in {repo} ({item_url(it)}).",
        f"Title: {item_title(it)}",
        "Description:",
        item_body(it) or "(none)",
    ]
    comments = recent_comments(agent, it)
    if comments:
        lines.append("Recent comments (oldest first):")
        for author, cbody in comments:
            lines.append(f"- {author}: {cbody}")
    return "\n".join(lines)


def poll_git(mgr, agent, state, state_path):
    if not agent.get("gitToken") or not agent.get("gitLogin"):
        return
    provider = agent.get("gitProvider")
    repos = [normalize_repo(r) for r in (agent.get("gitRepos") or [])]
    repos = [r for r in repos if "/" in r]
    if not repos:
        return
    login = normalize_login(agent["gitLogin"])
    what = ", ".join(t.replace("_", " ") for t in TRIGGERS if t in agent_triggers(agent))
    mgr.emit("log", f"checking {provider} for {what} of @{login} in {', '.join(repos)}")
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now = now_dt.isoformat()
    nxt = (now_dt + datetime.timedelta(seconds=agent.get("pollSeconds", 1800))).isoformat()
    mgr.set_poll(now, None)  # checking: no next time until this pass is over
    try:
        check_git_items(mgr, agent, state, state_path, now)
    finally:
        mgr.set_poll(now, nxt)


def work_ref(agent, it):
    """Dedupe key of one unit of work. Review requests are keyed by head SHA
    (a new push is new work), assigned work by the owner's latest feedback
    (a new comment or review is new work), mentions by the owner's latest
    mention (a new mention is new work)."""
    ref = item_ref(agent, it["_repo"], it)
    trigger = it.get("_trigger")
    if trigger == "review_requests":
        sha = (it.get("head") or {}).get("sha") or it.get("sha") or ""
        return ref + "@" + sha[:12] if sha else ref
    if trigger in ("assigned_issues", "assigned_prs"):
        return ref + "@" + (feedback_marker(agent, it) or "assigned")
    if trigger == "mentions":
        ts = latest_owner_mention(agent, it)
        return ref + "@" + ts if ts else ref
    return ref


def check_git_items(mgr, agent, state, state_path, now):
    """One git pass: turn the owner's new requests into tasks."""
    handled = set(state.get("handled", []))
    ignored = state.get("ignored", {})
    items = find_git_items(agent, mgr)
    if "baseline" not in state:
        # First pass only records what exists; old mentions/assignments are not
        # answered. Review requests are state, not history: they are left
        # unhandled so a pending review is picked up on the next pass.
        state["baseline"] = now
        state["mentions_keyed_by_time"] = True
        n = 0
        for it in items:
            if it.get("_trigger") == "review_requests":
                continue
            handled.add(work_ref(agent, it))
            n += 1
        state["handled"] = sorted(handled)
        save_state(state_path, state)
        mgr.emit("log", f"baseline recorded: {n} existing item(s) will not be answered")
        return
    seen = set()
    # Assigned work goes first. An owner's mention on an item the owner
    # assigned to the agent is feedback on that work: the assigned task (keyed
    # by the owner's latest feedback, the mention included) handles it, and
    # an answer-only mention task must not take its place.
    items.sort(key=lambda it: it.get("_trigger") not in ASSIGNED_TRIGGERS)
    assigned = set()  # items whose owner-assigned work is queued or done
    for it in items:
        repo, trigger = it["_repo"], it["_trigger"]
        try:
            ref = work_ref(agent, it)
            seen.add(ref)
        except Exception as e:
            mgr.emit("error", f"could not check {item_ref(agent, repo, it)}: {e}")
            continue
        base = item_ref(agent, repo, it)
        if ref in handled or (ref == base + "@assigned" and base in handled):
            if trigger in ASSIGNED_TRIGGERS:
                assigned.add(base)
            continue  # (the second test: handled before assigned work was keyed by feedback)
        if trigger == "mentions" and base in assigned:
            # Covered by the assigned task; marked handled so the mention
            # isn't answered later if the agent is unassigned.
            handled.add(ref)
            continue
        if trigger == "mentions" and base in handled and not state.get("mentions_keyed_by_time"):
            # Handled when mentions were keyed by item only: count the
            # current mention as handled, later ones are new work.
            handled.add(ref)
            continue
        if trigger != "review_requests" and item_updated(it) and item_updated(it) <= state["baseline"]:
            handled.add(ref)
            continue
        try:
            ok, why = owner_requested(agent, it, since=state["baseline"])
        except Exception as e:
            mgr.emit("error", f"could not check who asked for {ref}: {e}")
            continue
        if not ok:
            # Not handled: if the owner asks later, it becomes work then.
            if ignored.get(ref) != why:
                ignored[ref] = why
                mgr.emit("log", f"ignoring {ref}: {why}")
            continue
        ignored.pop(ref, None)
        if trigger == "review_requests" and agent.get("gitProvider") == "gitea":
            try:
                already = gitea_reviewed_after_request(agent, it)
            except Exception as e:
                mgr.emit("error", f"could not check the agent's reviews on {ref}: {e}")
                already = False
            if already:
                # Not marked handled, so a later review request (a timeline
                # entry newer than the agent's review) is still picked up.
                continue
        handled.add(ref)
        try:
            kind = TRIGGER_KIND[trigger]
            title = f"[{trigger.replace('_', ' ')}] {item_title(it) or ref} ({repo})"
            mgr.create_task(kind, title, render_task_input(agent, repo, it), ref)
            mgr.emit("action", f"new work picked up: {ref}")
            if trigger in ASSIGNED_TRIGGERS:
                assigned.add(base)
        except Exception as e:
            mgr.emit("error", f"could not create task for {ref}: {e}")
    state["handled"] = sorted(handled)
    state["mentions_keyed_by_time"] = True
    state["ignored"] = {r: why for r, why in ignored.items() if r in seen}  # forget items that went away
    save_state(state_path, state)


def save_state(state_path, state):
    # Write then rename, so a restart mid-save can't leave a truncated file.
    try:
        tmp = state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, state_path)
    except Exception as e:
        log("state save failed:", e)


# ---------- workspace preparation & playbooks ----------

GUIDANCE_NAMES = ("agents.md", "claude.md", "contributing.md")
GUIDANCE_FILE_CHARS = 8000
GUIDANCE_TOTAL_CHARS = 32000
MAX_LISTED_DOCS = 150


def git(repo_dir, *args, check=True):
    """git in a checkout, always as the engine user: after a task the
    checkout and its .git belong to it, so the hooks, filters and config in
    there are things the model can plant. They only ever run as the engine
    user (the worker's own git stays in the root-owned mirrors, see
    root_git)."""
    r = subprocess.run(engine_argv(["git", "-C", repo_dir, *args]),
                       capture_output=True, text=True, timeout=SHELL_TIMEOUT,
                       env=git_env())
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:500]}")
    return r.stdout.strip()


# The worker's root git runs nowhere else than in a repo's bare mirror
# (update_mirror below): the token-needing fetches are the point, and a
# mirror is root-owned, so no hooks, config or anything else the engine
# could plant is ever read by it. A checkout's .git belongs to the engine
# user after its task (git below runs there, as the engine user), and its
# config must never meet root: `url.*.insteadOf`, `credential.helper = !…`,
# `include.path`, a `gitdir:` file, ... all of them make git run commands.
MIRRORS = os.environ.get("AGENT_MIRRORS", "/agent/mirrors")


def mirror_path(repo):
    """Path of the repo's bare mirror: root-owned, read-only for the engine
    user, which fetches it for its checkouts instead of the tokened
    upstream."""
    return os.path.join(MIRRORS, "repos", f"{repo}.git")


def engine_gitconfig():
    """The global config the engine user's git reads (git_env points
    GIT_CONFIG_GLOBAL at it): worker-written, so the engine user cannot
    change what its git honors."""
    return os.path.join(MIRRORS, "gitconfig")


def trust_mirror(m):
    """Let the engine user's git read the mirror: root-owned as it is, git
    would refuse it as a clone/fetch source ("dubious ownership"). The
    safe.directory exception is honored only from a global config, hence
    the worker writes it into engine_gitconfig."""
    if engine_uid_gid() is None:
        return  # no drop: the mirror is the same user's, nothing to allow
    p = engine_gitconfig()
    have = subprocess.run(["git", "config", "--file", p, "--get-all", "safe.directory"],
                          capture_output=True, text=True)
    if m not in have.stdout.splitlines():
        subprocess.run(["git", "config", "--file", p, "--add", "safe.directory", m],
                       capture_output=True, text=True, check=True)
        os.chmod(p, 0o644)


def root_git(mirror, *args, check=True):
    """The worker's root git: it alone holds the git token (the credential
    store setup_git writes). Runs in a mirror only, never in a checkout."""
    argv = ["git", "-C", mirror, *args]
    r = subprocess.run(argv, capture_output=True, text=True, timeout=SHELL_TIMEOUT)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:500]}")
    return r.stdout.strip()


def update_mirror(provider, repo, url, num=0):
    """Make the repo's bare mirror hold upstream (heads, and refs/prs/<num>
    for this item's head when set), and return the mirror with upstream's
    default branch. Root git, in the mirror only (see root_git): the
    checkouts are updated from the mirror by the engine user instead, so
    they never need the git token."""
    m = mirror_path(repo)
    have = os.path.isdir(m)
    if have and root_git(m, "config", "--get", "remote.doppio.url",
                         check=False).strip().lower() != url.lower():
        have = False  # a mirror of a former base URL: redo it
    if not have:
        # Only the worker (root) writes here, so a mirror built now is
        # trusted however many tasks ran before.
        if os.path.lexists(m) and not os.path.isdir(m):
            os.unlink(m)
        shutil.rmtree(m, ignore_errors=True)
        os.makedirs(os.path.dirname(m), exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", m],
                       capture_output=True, text=True, timeout=SHELL_TIMEOUT, check=True)
        root_git(m, "config", "remote.doppio.url", url)
    root_git(m, "fetch", "-q", "--prune", url, "+refs/heads/*:refs/heads/*")
    if num:
        pr = f"refs/merge-requests/{num}/head" if provider == "gitlab" else f"refs/pull/{num}/head"
        root_git(m, "fetch", "-q", url, f"+{pr}:refs/prs/{num}")
    base = "main"
    m_ = re.search(r"ref:\s*refs/heads/(\S+)",
                   root_git(m, "ls-remote", "--symref", url, "HEAD", check=False))
    if m_:
        base = m_.group(1)
    # So a fresh clone from the mirror checks out the default branch.
    root_git(m, "symbolic-ref", "HEAD", f"refs/heads/{base}")
    trust_mirror(m)
    return m, base


def clone_url(agent, repo):
    if agent.get("gitProvider") == "gitlab":
        base = (agent.get("gitBaseURL") or "https://gitlab.com").rstrip("/")
    elif agent.get("gitProvider") == "gitea":
        # Gitea can be hosted under a subpath, so keep the whole base URL.
        base = (agent.get("gitBaseURL") or "").rstrip("/")
    else:
        u = urllib.parse.urlparse(agent.get("gitBaseURL") or "https://github.com")
        base = f"{u.scheme}://{u.netloc}"
    return f"{base}/{repo}.git"


def slugify(text, n=40):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:n].rstrip("-") or "work"


def issue_branch(agent, num, title):
    return f"{normalize_login(agent.get('gitLogin')).lower()}/{num}-{slugify(title)}"


def fetch_item(agent, repo, kind, num):
    provider = agent.get("gitProvider")
    if provider == "github":
        path = "pulls" if kind == "pull_requests" else "issues"
        return gh_req(agent, "GET", f"{gh_base(agent)}/repos/{repo}/{path}/{num}") or {}
    if provider == "gitea":
        # Gitea's API is GitHub-shaped here: /pulls for PRs, /issues otherwise.
        path = "pulls" if kind == "pull_requests" else "issues"
        return gt_req(agent, "GET", f"/repos/{repo}/{path}/{num}") or {}
    proj = urllib.parse.quote(repo, safe="")
    return gl_req(agent, "GET", f"/api/v4/projects/{proj}/{kind}/{num}") or {}


def item_closed(agent, t):
    """'merged' or 'closed' when the git item a task came from is no longer
    open, else ''. Tasks wait in the queue (and run for a while): the PR may
    be merged or the issue closed by the time the agent gets to it. A failed
    lookup counts as open: the task goes ahead as it would have."""
    try:
        _, repo, kind, num = parse_source(t["source"])
        item = fetch_item(agent, repo, kind, num)
    except Exception as e:
        log("item state lookup failed:", t.get("source"), e)
        return ""
    state = (item.get("state") or "").lower()
    if item.get("merged") or item.get("merged_at") or state == "merged":
        return "merged"
    if state in ("closed", "locked"):
        return "closed"
    return ""


def skip_closed(mgr, t, why, output=""):
    """Finish a task whose item is closed without acting on it."""
    msg = f"skipped: {t['source']} was {why}; not acting on it"
    mgr.emit("status", msg, task_id=t["id"])
    mgr.finish(t["id"], "skipped", output=output or msg)
    return "skipped"


CI_MAX_LISTED = 30
CI_PAGE_SIZE = 100
CI_MAX_PAGES = 10  # 1000 checks; more than that is reported as incomplete

# GitHub check-run conclusions / commit-status states, GitLab job and
# pipeline statuses, and Gitea commit statuses (which also have "warning",
# counted as failed like Gitea's own combined state does), grouped the way a
# reviewer reads them.
_CI_FAILED = {"failure", "timed_out", "action_required", "startup_failure", "error", "failed", "canceled", "cancelled", "warning"}
_CI_PASSED = {"success", "neutral", "skipped", "passed"}


def _ci_pages(fetch, key, page_size=CI_PAGE_SIZE):
    """Every item of a paged CI listing: fetch(page) returns a page (a list,
    or a dict holding the list under key). Totals must cover all pages: a
    failure on page 2 must not read as "all passed". Returns (items,
    complete); complete is False when CI_MAX_PAGES full pages were read.
    page_size is the provider's page cap; None when unknown (then only
    total_count or an empty page ends the listing)."""
    items = []
    for page in range(1, CI_MAX_PAGES + 1):
        got = fetch(page) or ([] if key is None else {})
        batch = (got if key is None else got.get(key)) or []
        items.extend(batch)
        total = None if key is None else got.get("total_count")
        if not batch or (page_size and len(batch) < page_size) or (total is not None and len(items) >= total):
            return items, True
    return items, False


def ci_results(agent, provider, repo, item):
    """The CI results for a pull/merge request's head commit, one line per
    check, as text for the task's prompt (or "" without a head commit).

    The worker fetches them with the agent's token: the engine has no token
    on review tasks, so on a private repository it cannot see CI at all, and
    an engine that can't run the repo's full checks locally (missing
    toolchains) otherwise has nothing to go on."""
    if provider in ("github", "gitea"):
        sha = (item.get("head") or {}).get("sha") or ""
    else:
        sha = item.get("sha") or ""
    if not sha:
        return ""
    checks = []  # (name, state, detail)
    complete = True
    try:
        if provider == "github":
            base = f"{gh_base(agent)}/repos/{repo}/commits/{sha}"
            runs, done_runs = _ci_pages(lambda page: gh_req(
                agent, "GET", f"{base}/check-runs?per_page={CI_PAGE_SIZE}&page={page}"), "check_runs")
            for r in runs:
                state = r.get("conclusion") or r.get("status") or "unknown"
                title = ((r.get("output") or {}).get("title") or "").strip()
                checks.append((r.get("name") or "?", state, title))
            statuses, done_st = _ci_pages(lambda page: gh_req(
                agent, "GET", f"{base}/status?per_page={CI_PAGE_SIZE}&page={page}"), "statuses")
            for st in statuses:
                checks.append((st.get("context") or "?", st.get("state") or "unknown",
                               (st.get("description") or "").strip()))
            complete = done_runs and done_st
        elif provider == "gitea":
            # Gitea Actions report through commit statuses: the combined
            # status endpoint, whose entries carry "status" (not "state").
            # It pages at the server's cap and carries total_count.
            size = gt_page_size(agent)
            limit = f"limit={size}&" if size else ""
            statuses, done = _ci_pages(lambda page: gt_req(
                agent, "GET", f"/repos/{repo}/commits/{sha}/status?{limit}page={page}"), "statuses",
                page_size=size)
            for st in statuses:
                checks.append((st.get("context") or "?", st.get("status") or "unknown",
                               (st.get("description") or "").strip()))
            complete = done
        else:
            pipe = item.get("head_pipeline") or {}
            if pipe.get("id"):
                proj = urllib.parse.quote(repo, safe="")
                # The pipeline's own status always counts: it is the verdict,
                # and it covers whatever the job lists below miss.
                checks.append(("pipeline", pipe.get("status") or "unknown", ""))
                # /jobs leaves out trigger (bridge) jobs, which start
                # downstream pipelines: those are listed by /bridges.
                complete = True
                for kind in ("jobs", "bridges"):
                    jobs, done = _ci_pages(lambda page, kind=kind: gl_req(
                        agent, "GET", f"/api/v4/projects/{proj}/pipelines/{pipe['id']}/{kind}"
                                      f"?per_page={CI_PAGE_SIZE}&page={page}"), None)
                    complete = complete and done
                    for j in jobs:
                        name = f"{j.get('stage') or '?'}: {j.get('name') or '?'}"
                        if kind == "bridges":
                            name += " (trigger)"
                        checks.append((name, j.get("status") or "unknown", ""))
    except Exception as e:
        return (f"CI on the head commit `{sha[:7]}`: could not be fetched ({str(e)[:150]}). "
                "Say so in your answer if CI results matter for it.")
    if not checks:
        return f"CI on the head commit `{sha[:7]}`: no checks reported."
    def group(state):
        state = state.lower()
        return "failed" if state in _CI_FAILED else "passed" if state in _CI_PASSED else "pending"
    counts = {"failed": 0, "pending": 0, "passed": 0}
    for _, state, _ in checks:
        counts[group(state)] += 1
    # Failures first, then pending, then the rest: what needs attention leads.
    order = {"failed": 0, "pending": 1, "passed": 2}
    checks.sort(key=lambda c: (order[group(c[1])], c[0].lower()))
    lines = [f"- {name}: {state}" + (f" ({detail[:200]})" if detail else "")
             for name, state, detail in checks[:CI_MAX_LISTED]]
    if len(checks) > CI_MAX_LISTED:
        lines.append(f"- ... and {len(checks) - CI_MAX_LISTED} more")
    summary = ", ".join(f"{n} {k}" for k, n in counts.items() if n)
    if not complete:
        summary += (f" (only the first {CI_MAX_PAGES * CI_PAGE_SIZE} per list were read: "
                    "the totals are incomplete and a failure may be missing)")
    return (f"CI on the head commit `{sha[:7]}` (fetched for you when the task started; you have no "
            f"token to query it yourself): {len(checks)} checks, {summary}.\n" + "\n".join(lines) +
            "\nRun what you can locally. Where you can't (a missing tool), rely on these results "
            "and say which checks you didn't run yourself.")


def open_pr_for_branch(agent, repo, branch):
    """URL of the open PR/MR whose head is branch, or ""."""
    if agent.get("gitProvider") == "github":
        owner = repo.split("/")[0]
        q = urllib.parse.urlencode({"head": f"{owner}:{branch}", "state": "open"})
        prs = gh_req(agent, "GET", f"{gh_base(agent)}/repos/{repo}/pulls?{q}") or []
        return prs[0].get("html_url", "") if prs else ""
    if agent.get("gitProvider") == "gitea":
        # Gitea's pulls list has no head filter: match client-side, and only
        # PRs of this repo (not forks) count.
        for p in gt_list(agent, f"/repos/{repo}/pulls?state=open"):
            head = p.get("head") or {}
            head_repo = (head.get("repo") or {}).get("full_name") or ""
            if head.get("ref") == branch and head_repo.lower() == repo.lower():
                return p.get("html_url", "")
        return ""
    proj = urllib.parse.quote(repo, safe="")
    q = urllib.parse.urlencode({"source_branch": branch, "state": "opened"})
    mrs = gl_req(agent, "GET", f"/api/v4/projects/{proj}/merge_requests?{q}") or []
    return mrs[0].get("web_url", "") if mrs else ""


def checkout_branch(repo_dir, branch, default):
    """Check out branch: the local one if any, else the remote one, else a
    new one from origin/default. Runs as the engine user (see git); the
    remote-tracking refs come from the fetch prepare_task just did."""
    if git(repo_dir, "branch", "--list", branch):
        git(repo_dir, "checkout", branch)
        if git(repo_dir, "rev-parse", "--quiet", "--verify", f"refs/remotes/origin/{branch}", check=False):
            git(repo_dir, "merge", "--ff-only", f"origin/{branch}", check=False)
    elif git(repo_dir, "rev-parse", "--quiet", "--verify", f"refs/remotes/origin/{branch}", check=False):
        git(repo_dir, "checkout", "-b", branch, "--track", f"origin/{branch}")
    else:
        git(repo_dir, "checkout", "-b", branch, f"origin/{default}")


def fast_forward_default(repo_dir, base):
    """Move the local default branch up to origin's, so a `main` the agent
    looks at isn't days old. Only a fast-forward: local commits on it are
    left alone."""
    if not git(repo_dir, "branch", "--list", base):
        return
    if git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD", check=False) == base:
        git(repo_dir, "merge", "--ff-only", "-q", f"origin/{base}", check=False)
    elif subprocess.run(engine_argv(["git", "-C", repo_dir, "merge-base", "--is-ancestor", base, f"origin/{base}"]),
                        capture_output=True, timeout=SHELL_TIMEOUT, env=git_env()).returncode == 0:
        git(repo_dir, "update-ref", f"refs/heads/{base}", f"origin/{base}", check=False)


GUIDANCE_READ_BYTES = 1 << 20


def read_repo_file(repo_dir, rel, limit=GUIDANCE_READ_BYTES):
    """The first limit bytes of a regular file in the checkout, or None. A
    checkout holds what a pull request (an outsider's, for a review) put
    there: a link to a root file, a FIFO, /dev/zero. Root follows no link on
    the way, opens only a regular file and reads a bounded amount."""
    try:
        path = engine_path(repo_dir, rel)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError):
        return None
    try:
        import stat
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return os.read(fd, limit)
    except OSError:
        return None
    finally:
        os.close(fd)


def guidance_files(repo_dir):
    """(the repository's Markdown files, the guidance among them)."""
    files = [f for f in git(repo_dir, "ls-files", "-z", check=False).split("\0") if f.lower().endswith(".md")]
    def wanted(f):
        name = os.path.basename(f).lower()
        return name in GUIDANCE_NAMES or f.lower() == "readme.md"
    picked = sorted((f for f in files if wanted(f)), key=lambda f: (f.count("/"), f.lower()))
    return files, picked


def guidance_digest(repo_dir):
    """A digest of the guidance files' paths and contents as checked out,
    the ones an engine loads by itself (AGENTS.md for Codex) included: a
    session that read other guidance does not resume (see session_setup)."""
    import hashlib
    h = hashlib.sha256()
    for f in guidance_files(repo_dir)[1]:
        content = read_repo_file(repo_dir, f)
        if content is None:
            content = b"(unreadable)"
        h.update(json.dumps(f).encode() + b"\0" + hashlib.sha256(content).digest())
    return h.hexdigest()


def repo_guidance(repo_dir, preloaded=()):
    """The repo's agent/contributor guidance (AGENTS.md, CLAUDE.md,
    CONTRIBUTING.md at any depth, the root README) and the list of its other
    Markdown files. Files in preloaded (paths from the repository root) are
    ones the engine loads into its instructions by itself: only named here,
    so they are not sent twice."""
    files, picked = guidance_files(repo_dir)
    parts, total = [], 0
    for f in picked:
        if f in preloaded:
            parts.append(f"--- {f} (already in your instructions: do not read it again) ---")
            continue
        raw = read_repo_file(repo_dir, f)
        if raw is None:
            continue
        text = raw.decode("utf-8", errors="replace")
        if len(text) > GUIDANCE_FILE_CHARS:
            text = text[:GUIDANCE_FILE_CHARS] + f"\n[... truncated; read the rest with read_file if needed]"
        if total + len(text) > GUIDANCE_TOTAL_CHARS:
            parts.append(f"--- {f} (not included: too long, read it with read_file) ---")
            continue
        total += len(text)
        parts.append(f"--- {f} ---\n{text}")
    others = [f for f in files if f not in picked]
    listed = others[:MAX_LISTED_DOCS]
    more = f" (and {len(others) - len(listed)} more)" if len(others) > len(listed) else ""
    out = ["Repository guidance (follow it):", *(parts or ["(no AGENTS.md, CLAUDE.md, CONTRIBUTING.md or README.md)"])]
    if listed:
        out.append(f"Other Markdown files in the repository{more}; read the ones relevant to this task:")
        out.append(", ".join(listed))
    return "\n".join(out)


# Codex and Vibe pay for their context on every step: each request resends
# the whole conversation, every command's output included.
CONTEXT_RULES_ENGINES = ("codex", "vibe")
CONTEXT_RULES = """\
Keep your context small: everything you read is sent again with every later step.
- Read the parts of files you need (`rg -n`, `sed -n 'a,bp'`), not whole files, and do not read again what is already in this prompt or what you read before.
- Combine related commands in one step, and cut long output (`| tail -n 40`, `| rg pattern`, `-q` flags).
- Run the tests for what you changed first, the full suite once at the end."""
# What Codex puts in its instructions by itself: the repository's root
# AGENTS.md (it also loads those between the root and the working
# directory, which is the root here).
CODEX_PRELOADED = ("AGENTS.md",)

# The CLI engines (vibe, codex, claude, qwen) open pull/merge requests with
# gh / glab instead of Doppio's create_pr tool, so their playbooks say so.
CLI_PR_LINE = ("open one with the `gh` CLI (GitHub: `gh pr create --repo {repo} --head {branch} "
               "--base {base} --title ... --body ...`, the body ending with `Closes #{num}`; "
               "GitLab: `glab mr create --source-branch {branch} --target-branch {base} "
               "--title ... --description ...`) — there is no create_pr tool here")
# Gitea has no gh/glab in the image: the official gt CLI opens the PR, with
# GITEA_INSTANCE_URL (the base URL) and GITEA_TOKEN from the environment
# (set next to GH_TOKEN/GITLAB_TOKEN on tasks that may push).
CLI_PR_LINE_GITEA = ("open one with the `gt` CLI (`gt pr create --no-input --head {branch} "
                     "--base {base} --title ... --body ...`, the body ending with `Closes #{num}`; "
                     "it prints the new pull request's URL) — there is no create_pr tool here")

PLAYBOOKS = {
    "review_requests": """\
Your job: review this pull request. The pull request's head is checked out in {repo_dir}.
1. Read the repository guidance below, the changed files and the code that calls them.
2. Read the diff (`git -C {repo_dir} diff origin/{base}...HEAD`). Check that it does what the description says, look for bugs (edge cases, error paths, concurrent use, secrets or security), check that tests cover the change and that it follows the guidance. Run the tests or the build when the change touches code.
3. Do not commit, push or open pull requests, and do not post the review yourself.

Your final answer is submitted for you as your review, word for word, so write it to the author:
- Begin it with a line `REVIEW:`. Only what follows that line is posted: put nothing before it.
- Start with one sentence: your verdict and the main reason.
- Then list only your findings, the most important first. For each: `path:line`, what is wrong, a concrete case where it breaks, and the fix. Mark each one "must fix" or "nit".
- Do not retell the diff or go through the files one by one: the author knows what they changed. With no findings, say so in one sentence and say what you checked (for example the tests you ran).
- Only claim what you checked. If you could not verify something, say so instead of guessing. Leave out test failures that have nothing to do with this change.
- Keep it short and plain: no headings for a short review, no notes about your process or tools.
End with one last line giving your verdict, exactly one of:
VERDICT: approve (no "must fix" findings; nits alone don't block)
VERDICT: request changes (at least one "must fix")
VERDICT: comment (you have questions you need answered before you can decide)""",
    "mentions": """\
Your job: answer the owner's latest mention. The repository is checked out in {repo_dir} if you need to look at the code.
Only answer: do not change code, commit, push or open pull requests. If the owner asks for code changes, say that the issue should be assigned for implementation.
Your final answer is posted for you as a comment there, word for word: do not post it yourself, and leave out notes about your process or tools. Be concise and lead with the answer.""",
    "assigned_issues": """\
Your job: implement this issue. The branch `{branch}` is checked out in {repo_dir}.{existing}
1. Read the repository guidance below, the other documentation relevant to the change (see the list of Markdown files) and any file the issue refers to.
2. If the issue is blocked (for example by another open issue or pull request), unclear, or needs a decision from the owner, do not write code: your final answer is your question(s) to the owner.
3. Otherwise make the change on `{branch}`, add or update tests, and run the checks the guidance asks for (tests, linters, formatters). Fix failures before going on.
4. Commit with clear messages and push: `git -C {repo_dir} push -u origin {branch}`. Never push to `{base}`, never force-push, never merge.
5. If there is no pull request for `{branch}` yet, {pr_line}.
Your final answer is posted for you as a comment on the issue, word for word (do not post it yourself): a short summary of what you did and the pull request link, or your questions.
End your final answer with one last line giving the status, exactly one of:
STATUS: needs-review (the pull request is ready for the owner's review)
STATUS: question (you need an answer from the owner)
STATUS: on-hold (you are waiting on an owner decision asked elsewhere)
STATUS: blocked (you could not finish: say why)
That line sets the status label for you and is not posted. Do not add or remove status labels (ready, in-progress, needs-review, question, on-hold, blocked) yourself.""",
    "assigned_prs": """\
Your job: follow up on this pull request. Its branch `{branch}` is checked out in {repo_dir}.{fork}
1. Read the repository guidance below and the files relevant to the change.
2. Address the owner's review comments and feedback in the discussion. If there is none, check that the pull request is complete (tests, the checks the guidance asks for, a description that matches the change) and fix what is missing.
3. If feedback is unclear or needs a decision, ask instead of guessing.
4. Commit with clear messages and push to `{branch}`. Never force-push, never merge.
Your final answer is posted for you as a comment on the pull request, word for word (do not post it yourself): a short summary of what changed, or your questions.
End your final answer with one last line giving the status, exactly one of:
STATUS: needs-review (the pull request is ready for the owner's review)
STATUS: question (you need an answer from the owner)
STATUS: on-hold (you are waiting on an owner decision asked elsewhere)
STATUS: blocked (you could not finish: say why)
That line sets the status label for you and is not posted. Do not add or remove status labels (ready, in-progress, needs-review, question, on-hold, blocked) yourself.""",
}


# A task typed in the portal ("manual") is a message from the owner, not git
# work. Without this, the model gets only the agent's standing instructions
# ("Work on the assigned task...") and a bare "Hello" sends it hunting for
# work, through credential files and the git host's API.
CHAT_PLAYBOOK = """\
This is a message from your owner, sent from the Doppio portal. It is not a git task: no repository is checked out for it and no issue or pull request comes with it.
Do what the message asks and nothing more. If it is a greeting or a question, just answer it. Do not go looking for assigned issues, pull requests or other work on your own: the worker picks up git work by itself and gives it to you as separate tasks.
Do not read credentials (files under /agent/state, .git-credentials, tokens in the environment) and never put a secret in your answer.
Your final answer is shown to your owner in the portal, word for word."""


def task_trigger(t):
    """The trigger a git task came from, from its kind and source."""
    kind = t.get("kind")
    if kind == "review":
        return "review_requests"
    if kind == "mention":
        return "mentions"
    if kind == "assigned":
        _, _, src_kind, _ = parse_source(t["source"])
        return "assigned_issues" if src_kind == "issues" else "assigned_prs"
    return None


def repo_path(agent, repo):
    """The clone of owner/name: repos/<name>, kept between tasks and restarts
    (each task only fetches). If repos/<name> already holds a clone of
    another repository (same name, other owner), this one goes to
    repos/<owner>-<name> instead."""
    owner, name = repo.split("/")[-2:] if "/" in repo else ("", repo)
    want = clone_url(agent, repo).lower()
    # The fallback names are checked the same way: repos/<owner>-<name> may
    # itself hold another repo's clone (say x/foo-bar for foo/bar).
    for sub in [name, f"{owner}-{name}"] + [f"{owner}-{name}-{i}" for i in range(2, 10)]:
        d = os.path.join(WS, "repos", sub)
        if not os.path.isdir(os.path.join(d, ".git")):
            return d
        url = git(d, "config", "--get", "remote.origin.url", check=False)
        if not url or url.lower() == want:
            return d
    raise RuntimeError(f"no free directory under repos/ for {repo}")


def prepare_task(agent, t):
    """Clone/fetch the task's repository, check out what the trigger needs
    and return the playbook + workspace + guidance text that goes before
    the task input. The worker's git runs as root in the repo's bare mirror
    only (update_mirror); everything that touches a checkout runs as the
    engine user, so no hook or config the engine planted in .git ever runs
    as root."""
    trigger = task_trigger(t)
    provider, repo, kind, num = parse_source(t["source"])
    repo_dir = repo_path(agent, repo)
    url = clone_url(agent, repo)
    need_head = trigger in ("review_requests", "assigned_prs") or (trigger == "mentions" and kind != "issues")
    mirror, base = update_mirror(provider, repo, url, num if need_head else 0)
    # From here on the checkout is the engine user's: git in it (hooks,
    # filters, config included) runs as the engine user too.
    chown_to_engine(repo_dir)
    if os.path.isdir(os.path.join(repo_dir, ".git")):
        git(repo_dir, "fetch", "-q", "--prune", mirror, "+refs/heads/*:refs/remotes/origin/*")
    else:
        # A brand-new checkout: whatever sits at the path is engine junk
        # (the engine user owns the workspace root), so make it empty and
        # let the engine user clone the mirror - no token to be had there.
        os.makedirs(os.path.dirname(repo_dir), exist_ok=True)
        if os.path.lexists(repo_dir) and not os.path.isdir(repo_dir):
            os.unlink(repo_dir)
        else:
            shutil.rmtree(repo_dir, ignore_errors=True)
        os.makedirs(repo_dir)
        chown_to_engine(repo_dir, recursive=False)
        # --no-hardlinks: a hardlinked object is the mirror's own inode, and
        # the next task's chown of the checkout would hand it to the engine
        # user (where hardlinks to root's files are allowed at all).
        git(repo_dir, "clone", "-q", "--no-hardlinks", mirror, ".")
        # Clone set origin to the mirror; pushes go to upstream with the
        # task's token, so point the remote at it again.
        git(repo_dir, "remote", "set-url", "origin", url)
    if need_head:
        git(repo_dir, "fetch", "-q", mirror, f"refs/prs/{num}")  # FETCH_HEAD for this item's head
    git(repo_dir, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{base}", check=False)
    if git(repo_dir, "status", "--porcelain"):
        # Leftovers from an earlier task: keep them in a stash, start clean.
        # The engine user's git has no global config: pass the identity along.
        login = normalize_login(agent.get("gitLogin")) or "agent"
        email = (agent.get("emails") or [f"{login}@users.noreply.github.com"])[0]
        git(repo_dir, "-c", f"user.name={login}", "-c", f"user.email={email}",
            "stash", "push", "-u", "-m", f"doppio: leftovers before task {t['id']}")
    fast_forward_default(repo_dir, base)
    # A CLI engine has no create_pr tool: its playbook opens the PR with
    # gh/glab, or with gt on Gitea.
    cli = (agent.get("engine") or "doppio") != "doppio"
    if cli:
        pr_line = CLI_PR_LINE_GITEA if provider == "gitea" else CLI_PR_LINE
    else:
        pr_line = ("open one with create_pr (repo {repo}, head `{branch}`, base "
                   "`{base}`) whose body explains the change and ends with `Closes #{num}`")
    vars_ = {"repo": repo, "repo_dir": repo_dir, "base": base, "num": num, "branch": "", "existing": "",
             "fork": "", "pr_line": pr_line}  # {branch} etc. are filled in below
    if trigger == "review_requests" or (trigger == "mentions" and kind != "issues"):
        item = fetch_item(agent, repo, kind, num)
        vars_["base"] = (item.get("base") or {}).get("ref") or item.get("target_branch") or base
        git(repo_dir, "checkout", "-q", "--detach", "FETCH_HEAD")
    elif trigger == "assigned_issues":
        item = fetch_item(agent, repo, kind, num)
        branch = issue_branch(agent, num, item.get("title"))
        checkout_branch(repo_dir, branch, base)
        vars_["branch"] = branch
        pr = open_pr_for_branch(agent, repo, branch)
        if pr:
            vars_["existing"] = f" A pull request for it already exists ({pr}): continue the work there."
    elif trigger == "assigned_prs":
        item = fetch_item(agent, repo, kind, num)
        head = item.get("head") or {}
        branch = head.get("ref") or item.get("source_branch") or ""
        head_repo = (head.get("repo") or {}).get("full_name") or repo
        if provider == "gitlab" and item.get("source_project_id") not in (None, item.get("target_project_id")):
            head_repo = "a fork"
        vars_["base"] = (item.get("base") or {}).get("ref") or item.get("target_branch") or base
        if head_repo.lower() != repo.lower():
            git(repo_dir, "checkout", "-q", "-B", branch or f"pr-{num}", "FETCH_HEAD")
            vars_["fork"] = (f" It comes from {head_repo}, so you cannot push to it: "
                             "describe the changes needed in your answer instead.")
        else:
            checkout_branch(repo_dir, branch, base)
        vars_["branch"] = branch
    else:  # mentions on an issue
        git(repo_dir, "checkout", "-q", "--detach", f"origin/{base}")
    # pr_line carries its own {branch}/{base}/... placeholders; fill them now
    # that the trigger has set branch, then render the playbook itself.
    vars_["pr_line"] = pr_line.format(**{k: v for k, v in vars_.items() if k != "pr_line"})
    parts = [PLAYBOOKS[trigger].format(**vars_),
             f"Workspace: {repo_dir} (default branch `{base}`, currently on "
             f"`{git(repo_dir, 'rev-parse', '--abbrev-ref', 'HEAD', check=False)}`). "
             "Put scratch files (helper scripts, notes) under /tmp, not in the workspace "
             "or the repository: the workspace is kept between tasks."]
    if trigger in ("review_requests", "assigned_prs") or (trigger == "mentions" and kind != "issues"):
        ci = ci_results(agent, provider, repo, item)
        if ci:
            parts.append(ci)
    engine = agent.get("engine") or "doppio"
    if engine in CONTEXT_RULES_ENGINES:
        parts.append(CONTEXT_RULES)
    # What a resumed session gets instead (see run_task): the playbook, the
    # workspace and the CI results, not the guidance it already has.
    t["_session"] = session_name(agent, t, vars_["branch"], fork=bool(vars_["fork"]))
    t["_resume_context"] = "\n\n".join(parts)
    t["_guidance"] = trigger != "mentions"
    t["_guidance_digest"] = guidance_digest(repo_dir)
    t["_repo_dir"] = repo_dir
    if trigger != "mentions":
        parts.append(repo_guidance(repo_dir, CODEX_PRELOADED if engine == "codex" else ()))
    return "\n\n".join(parts)


# ---------- tools ----------

DEFAULT_MAX_TURNS = 25  # used when the agent has no maxTurns set; -1 = unlimited
SHELL_TIMEOUT = 300

# The tools, with the descriptions the model sees. "parameters" is the JSON
# Schema the providers take as tool definitions.
TOOL_DEFS = {
    "shell": {
        "name": "shell",
        "description": "Run a shell command in /agent/workspace (the task says what git "
                       "credentials it comes with; for git tasks the repository is already "
                       "cloned and checked out under repos/<name>, see the task — do NOT clone again).",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The command to run"},
            },
            "required": ["command"],
        },
    },
    "read_file": {
        "name": "read_file",
        "description": "Read a workspace file or an assigned skill file "
                       "(lines optional; long files are shown in parts)",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to /agent/workspace, "
                                                          "or the absolute skill path exactly as supplied"},
                "start_line": {"type": "integer", "description": "First line to read (1-based)"},
                "end_line": {"type": "integer", "description": "Last line to read (inclusive)"},
            },
            "required": ["path"],
        },
    },
    "write_file": {
        "name": "write_file",
        "description": "Write a file under /agent/workspace",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to /agent/workspace"},
                "content": {"type": "string", "description": "The full file content"},
            },
            "required": ["path", "content"],
        },
    },
    "create_pr": {
        "name": "create_pr",
        "description": "Open a pull request (GitHub/Gitea) or merge request (GitLab)",
        "parameters": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "owner/repo"},
                "head": {"type": "string", "description": "The branch with the change"},
                "base": {"type": "string", "description": "The branch to merge into"},
                "title": {"type": "string", "description": "PR title"},
                "body": {"type": "string", "description": "PR description"},
            },
            "required": ["repo", "head", "base", "title", "body"],
        },
    },
}


TOOL_SPEC = """You can act with tools. Each turn, reply with EITHER:
- a final plain-text answer (no JSON block), or
- exactly one tool call in a ```json fenced block:
  {"tool":"shell","command":"..."}                     run a shell command in /agent/workspace (the task says what git credentials it comes with; for git tasks the repository is already cloned and checked out under repos/<name>, see the task — do NOT clone again)
  {"tool":"read_file","path":"...","start_line":1,"end_line":400}   read a file under /agent/workspace or use the absolute skill path exactly as supplied (lines optional; long files are shown in parts)
  {"tool":"write_file","path":"...","content":"..."}   write a file under /agent/workspace
  {"tool":"create_pr","repo":"owner/repo","head":"your-branch","base":"main","title":"...","body":"..."}
Rules: one tool call per turn, wait for its result, keep going until the work is done, then give a short plain-text summary. Work on your own branch; never push to main/master. Repos you watch: {repos}.
"""


TOOL_SPEC_NATIVE = """You can act with tools: call them, one or more per turn, and read their results
in the next message. Keep going until the work is done, then give a short
plain-text final answer. Work on your own branch; never push to main/master.
Repos you watch: {repos}.
"""


def parse_tool_call(text):
    """Return (name, args) of the first valid JSON tool call, or None.
    Returns ('__invalid__', reason) if a json fence is present but holds no
    usable object. The object is decoded from right after the opening
    fence, so a missing closing fence (some models stop right before it)
    or braces inside the command don't matter."""
    decoder = json.JSONDecoder()
    first_error = None
    for m in re.finditer(r"```json[ \t]*\n?", text):
        rest = text[m.end():].lstrip()
        try:
            obj, _ = decoder.raw_decode(rest)
        except json.JSONDecodeError as e:
            first_error = first_error or str(e)
            continue
        if isinstance(obj, dict) and obj.get("tool"):
            return obj["tool"], obj
        first_error = first_error or "the json block has no \"tool\" field"
    # No usable fenced call: accept a bare {"tool": ...} object anywhere
    # (models sometimes lose the opening fence, e.g. "…ranges.json\n{...}").
    for m in re.finditer(r'\{\s*"tool"\s*:', text):
        try:
            obj, _ = decoder.raw_decode(text[m.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("tool"):
            return obj["tool"], obj
    if first_error:
        return "__invalid__", first_error
    return None


def setup_git(agent):
    """Configure git identity + credential store for the WORKER (root), whose
    own fetches need the token (it alone uses root_git; anything in a
    checkout runs as the engine user). The store lives in the worker's home,
    not the workspace: the engine user could read it there. Engines get
    per-task credentials instead (see engine_env)."""
    os.makedirs(WS, exist_ok=True)
    login = normalize_login(agent.get("gitLogin")) or "agent"
    email = (agent.get("emails") or [f"{login}@users.noreply.github.com"])[0]
    cred = os.path.expanduser("~/.git-credentials")
    # Without a token there is nothing to configure for fetches, and
    # credential.helper = store would only gain an empty file on first use.
    pairs = [
        ("init.defaultBranch", "main"), ("push.default", "current"),
    ]
    if agent.get("gitToken"):
        # A store left in the workspace by an older worker: remove it now that
        # the engine could otherwise end up reading it.
        legacy = os.path.join(WS, ".git-credentials")
        if os.path.exists(legacy):
            os.remove(legacy)
        tok = agent["gitToken"]
        entries = []
        if agent.get("gitProvider") == "github":
            entries.append(f"https://x-access-token:{tok}@github.com")
        elif agent.get("gitProvider") == "gitlab":
            # The credential store matches on the scheme, so take it from
            # the base URL (a self-hosted http:// server works too).
            u = urllib.parse.urlparse(agent.get("gitBaseURL") or "https://gitlab.com")
            entries.append(f"{u.scheme or 'https'}://oauth2:{tok}@{u.netloc}")
        elif agent.get("gitProvider") == "gitea":
            # Gitea takes the token as the password; same scheme rule.
            u = urllib.parse.urlparse(agent.get("gitBaseURL") or "")
            entries.append(f"{u.scheme or 'https'}://{login}:{tok}@{u.netloc}")
        if entries:
            with open(cred, "w") as f:
                f.write("\n".join(entries) + "\n")
            os.chmod(cred, 0o600)
        pairs = [("user.name", login), ("user.email", email),
                 ("credential.helper", f"store --file={cred}"), *pairs]
    for k, v in pairs:
        subprocess.run(["git", "config", "--global", k, v], check=False)


def ws_path(p):
    """Resolve p inside the workspace; reject escapes."""
    full = os.path.realpath(os.path.join(WS, p))
    if not (full == WS or full.startswith(WS + os.sep)):
        raise RuntimeError(f"path outside workspace: {p}")
    return full


READ_FILE_CHARS = 8000

# Tool names models invent for the ones we have.
TOOL_ALIASES = {"bash": "shell", "sh": "shell", "run": "shell", "cat": "read_file"}


def read_file_part(path, start=None, end=None):
    """Lines start..end (1-based, inclusive) of the file, cut to
    READ_FILE_CHARS, with a note saying what was left out and how to get it."""
    with open(path, errors="replace") as f:
        return read_text_part(f.read(), start, end)


def read_text_part(content, start=None, end=None):
    lines = content.splitlines(keepends=True)
    total = len(lines)
    try:
        first = max(1, int(start or 1))
        last = min(total, int(end)) if end else total
    except (TypeError, ValueError):
        return "start_line and end_line must be numbers"
    if total == 0:
        return "(empty file)"
    if first > total:
        return f"start_line {first} is past the end of the file ({total} lines)"
    out, size, shown = [], 0, first - 1
    for line in lines[first - 1:last]:
        if out and size + len(line) > READ_FILE_CHARS:
            break
        out.append(line)
        size += len(line)
        shown += 1
    text = "".join(out)
    if first > 1 or shown < total:
        more = f" Read more with start_line={shown + 1}." if shown < total else ""
        text += f"\n[lines {first}-{shown} of {total}.{more}]"
    return text


def execute_tool(run, name, args):
    agent = run.agent
    name = TOOL_ALIASES.get(name, name)
    if run.readonly and name in ("write_file", "create_pr"):
        return (f"{name} is not available for this task: reviews and mentions answer only, "
                "they never change code or open pull requests")
    if name == "shell":
        cmd = args.get("command", "")
        if not cmd.strip():
            return "empty command"
        try:
            r = subprocess.run(engine_argv(["sh", "-c", cmd]), cwd=WS, env=engine_env(run),
                               capture_output=True, text=True, timeout=SHELL_TIMEOUT)
            out = (r.stdout + r.stderr).strip()
            return f"exit={r.returncode}\n{out[:4000]}"
        except subprocess.TimeoutExpired:
            return f"timeout after {SHELL_TIMEOUT}s"
    if name == "read_file":
        path = args.get("path", "")
        start, end = args.get("start_line"), args.get("end_line")
        if path in run.skill_files:
            return read_text_part(run.skill_files[path], start, end)
        return read_file_part(ws_path(path), start, end)
    if name == "write_file":
        p = ws_path(args.get("path", ""))
        d = os.path.dirname(p)
        os.makedirs(d, exist_ok=True)
        with open(p, "w") as f:
            f.write(args.get("content", ""))
        # The engine's shell edits these too: hand the file over wherever it
        # landed, and its new directory too - unless that is the workspace
        # itself, which is never recursively chowned (see chown_to_engine).
        chown_to_engine(p, recursive=False)
        if d != WS:
            chown_to_engine(d)
        return f"wrote {len(args.get('content', ''))} bytes to {args.get('path')}"
    if name == "create_pr":
        repo = normalize_repo(args.get("repo", ""))
        head, base = args.get("head", ""), args.get("base", "main")
        title, body = args.get("title", ""), args.get("body", "")
        if agent.get("gitProvider") == "github":
            out = gh_req(agent, "POST", f"{gh_base(agent)}/repos/{repo}/pulls",
                         {"title": title, "head": head, "base": base, "body": body})
            return f"PR created: {out.get('html_url', out)}"
        if agent.get("gitProvider") == "gitea":
            # Same request and answer shape as GitHub's.
            out = gt_req(agent, "POST", f"/repos/{repo}/pulls",
                         {"title": title, "head": head, "base": base, "body": body})
            return f"PR created: {out.get('html_url', out)}"
        proj = urllib.parse.quote(repo, safe="")
        out = gl_req(agent, "POST", f"/api/v4/projects/{proj}/merge_requests",
                     {"source_branch": head, "target_branch": base, "title": title, "description": body})
        return f"MR created: {out.get('web_url', out)}"
    raise RuntimeError(f"unknown tool: {name}")


# ---------- engines ----------
#
# An engine runs one task: it gets a TaskRun (prompt, repository, limits) and
# returns an EngineResult. The git side stays in run_task for every engine:
# workspace preparation before, posting the answer and the retry policy after.

DEFAULT_TASK_MINUTES = 30

# Task outcomes: "done"; "failed" (it ran but didn't succeed: turn limit,
# unusable replies); "error" (something around it broke: the model API, the
# network, the workspace, the time limit) and "limit" (the account's usage
# limit), both retried at a later git check (see after_git_task).
RETRIED_OUTCOMES = ("error", "limit")


class TaskTimeout(Exception):
    pass


# ---------- the engine user ----------
#
# The worker runs as root: it has to read /agent/state, where the manager
# mounts the agent's config and credentials (mode 0600). Everything the model
# can steer - the Doppio loop's shell tool, the CLI engines - runs as the
# unprivileged user the image ships, which cannot read that directory or any
# other root-owned file. Each engine process gets a fresh per-task HOME
# (built by build_engine_home) holding only what the task needs.

# The user deploy/Dockerfile.agent creates; its uid/gid (1000/1000) is what
# setpriv and chown pass on.
ENGINE_USER = "agent"
# Where the per-task engine HOMEs live: scratch the engine may put anything
# in, removed when the task ends.
ENGINE_HOME_ROOT = "/tmp/doppio-engine"


def engine_uid_gid():
    """(uid, gid) of the engine user, when the worker can drop to it: it runs
    as root, the user exists and setpriv is there for the drop. None leaves
    engine processes at the worker's own user (the tests, a dev checkout, an
    image from before the user was added)."""
    if os.geteuid() != 0 or not shutil.which("setpriv"):
        return None
    try:
        import pwd
        pw = pwd.getpwnam(ENGINE_USER)
    except (ImportError, KeyError):
        return None
    return pw.pw_uid, pw.pw_gid


def engine_argv(argv):
    """argv to run a command as the engine user (plain argv when the worker
    cannot drop)."""
    ids = engine_uid_gid()
    if ids is None:
        return argv
    return ["setpriv", f"--reuid={ids[0]}", f"--regid={ids[1]}", "--init-groups",
            "--", *argv]


def chown_to_engine(path, recursive=True):
    """Give the engine user ownership of path (and below, unless recursive is
    False), so what the worker prepared as root works for it. Never recursive
    over the workspace itself: root-owned files there (the worker's own
    credential store) must stay unreadable to the engine. No-op unless the
    worker drops privileges."""
    ids = engine_uid_gid()
    if ids is None:
        return
    if recursive:
        # -h: a checkout may hold symlinks the engine user planted; following
        # them would hand root files (its .git-credentials...) to the engine.
        subprocess.run(["chown", "-R", "-h", f"{ids[0]}:{ids[1]}", path],
                       capture_output=True, timeout=SHELL_TIMEOUT)
    else:
        os.chown(path, ids[0], ids[1])


def git_env():
    """The environment for engine-user git. With the drop, the worker's own
    HOME is unreadable to it and git would die on /root/.gitconfig; this is
    its global config instead, with the safe.directory exceptions for the
    root-owned mirrors (see trust_mirror). Without the drop (tests, a dev
    checkout) the worker's own environment is kept."""
    if engine_uid_gid() is None:
        return None
    return {"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent",
            "GIT_CONFIG_GLOBAL": engine_gitconfig()}


def can_push(t):
    """Whether the task's engine gets the git token: implementation work the
    owner assigned (issues and PRs) only. The worker posts reviews and
    mention answers itself, so their engine holds no token at all."""
    return t.get("kind") == "assigned" and bool(t.get("source"))


def build_engine_home(run):
    """The per-task HOME the engine runs with: the git identity and build
    caches config, codex's update check off, vibe's persistent home, and -
    only when the task may push - the git credentials. Removed when the task
    ends (cleanup_engine_home), so no credential outlives its task."""
    agent = run.agent
    login = normalize_login(agent.get("gitLogin")) or "agent"
    email = (agent.get("emails") or [f"{login}@users.noreply.github.com"])[0]
    os.makedirs(ENGINE_HOME_ROOT, exist_ok=True)
    home = tempfile.mkdtemp(prefix="task-", dir=ENGINE_HOME_ROOT)
    run._home = home
    cred = ""
    if can_push(run.task) and agent.get("gitToken"):
        tok = agent["gitToken"]
        if agent.get("gitProvider") == "gitlab":
            # The credential store matches on the scheme, so take it from
            # the base URL (a self-hosted http:// server works too).
            u = urllib.parse.urlparse(agent.get("gitBaseURL") or "https://gitlab.com")
            entry = f"{u.scheme or 'https'}://oauth2:{tok}@{u.netloc}"
        elif agent.get("gitProvider") == "gitea":
            # Gitea takes the token as the password; same scheme rule.
            u = urllib.parse.urlparse(agent.get("gitBaseURL") or "")
            entry = f"{u.scheme or 'https'}://{login}:{tok}@{u.netloc}"
        else:
            entry = f"https://x-access-token:{tok}@github.com"
        p = os.path.join(home, ".git-credentials")
        with open(p, "w") as f:
            f.write(entry + "\n")
        os.chmod(p, 0o600)
        cred = f"\n[credential]\n\thelper = store --file={p}\n"
    with open(os.path.join(home, ".gitconfig"), "w") as f:
        f.write(f"[user]\n\tname = {login}\n\temail = {email}\n"
                "[init]\n\tdefaultBranch = main\n[push]\n\tdefault = current" + cred + "\n")
    # codex reads its config from $HOME; the image's copy only covers /root.
    os.makedirs(os.path.join(home, ".codex"), exist_ok=True)
    with open(os.path.join(home, ".codex", "config.toml"), "w") as f:
        f.write(CODEX_CONFIG)
    # Vibe keeps its home in the workspace; link it into this task's HOME.
    link = os.path.join(home, ".vibe")
    if not os.path.lexists(link):
        os.symlink(VIBE_STATE, link)
    prepare_skills(run, home, agent.get("engine") or "doppio")
    chown_to_engine(home)
    return home


def workspace_sticky():
    """Make WS root-owned with mode 1777 (see main). No-op unless the worker
    drops privileges."""
    if engine_uid_gid() is None:
        return
    st = os.lstat(WS)
    if st.st_uid != 0 or st.st_gid != 0:
        os.chown(WS, 0, 0, follow_symlinks=False)
    os.chmod(WS, 0o1777)


def live_pids(uid, proc="/proc"):
    """The processes of uid that may still run: zombies are gone, unless
    only their main thread is (the others still run). One that cannot be
    read counts as live."""
    alive = []
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            with open(os.path.join(proc, pid, "status")) as f:
                fields = dict(l.split(":", 1) for l in f if ":" in l)
        except FileNotFoundError:
            continue  # gone meanwhile
        except (OSError, ValueError):
            alive.append(int(pid))
            continue
        if str(uid) not in fields.get("Uid", "").split():
            continue
        if fields.get("State", "").split()[:1] == ["Z"] and fields.get("Threads", "").strip() in ("", "1"):
            continue
        alive.append(int(pid))
    return alive


def kill_engine_processes():
    """Kill every process of the engine user. An engine could leave one
    running past its task (a background job, a daemon): it would see the
    next task's work and token, and could swap a directory the worker has
    just checked (see engine_path). The worker runs one task at a time, so
    between tasks the engine user has nothing to keep. Returns once none is
    left (zombies, already dead, aside); raises OSError if one survives."""
    import signal
    ids = engine_uid_gid()
    if ids is None:
        return
    # kill(-1) as the engine user signals all its processes at once, under
    # the kernel's task list lock: a fork loop cannot outrun it the way it
    # could a walk over /proc.
    killer = engine_argv([sys.executable, "-c", "import os, signal; os.kill(-1, signal.SIGKILL)"])
    for _ in range(25):
        try:
            subprocess.run(killer, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
        alive = live_pids(ids[0])
        for pid in alive:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        if not alive:
            return
        time.sleep(0.2)
    raise OSError(f"engine processes still running: {alive[:5]}")


def cleanup_engine_home(run):
    """Remove the task's engine home, credentials included: a later task (a
    review, say) must not find an earlier task's token there. The engine
    user's processes go first."""
    try:
        kill_engine_processes()
    except OSError as e:
        run.emit("error", f"could not stop the engine's processes: {e}")
    home = getattr(run, "_home", None)
    if home:
        shutil.rmtree(home, ignore_errors=True)
        run._home = None
    # The key file vibe_env writes into Vibe's shared home goes with the
    # task too: it is handed back through the env var on the next one.
    try:
        os.remove(os.path.join(VIBE_STATE, ".env"))
    except OSError:
        pass


# ---------- engine sessions (codex, vibe) ----------
#
# A piece of work goes on in the session it started in: the issue an agent
# implemented, then each round of feedback on its pull request, resume one
# Codex/Vibe conversation instead of starting from scratch, so the persona,
# the guidance and what the engine already read are not sent again. Each
# session has a name (session_name): the branch for work the agent may push
# (an issue and its pull request share the branch), the item for reviews
# and mentions. Those answer only and hold no git token, so they never
# resume a session that had one, and the other way round.
#
# Between tasks a session's files live in SESSION_DIR, which only the
# worker (root) reads: restored into the task's engine home before the run,
# moved back after it, so a task only ever sees its own session. Sessions
# untouched for SESSION_KEEP_DAYS are deleted (prune_sessions).
SESSION_ENGINES = ("codex", "vibe")
SESSION_DIR = os.path.join(WS, ".engine-sessions")
SESSION_KEEP_DAYS = 14
# The engines summarize the conversation once it holds this many tokens:
# every request resends the whole context, and a resumed session's first
# request comes after the provider's prompt cache has expired.
SESSION_COMPACT_TOKENS = 100000

# The start of a resumed session's prompt: what is new since its last task.
RESUME_NOTE = ("New activity on the work you did earlier in this session. Your instructions and "
               "the repository guidance from before still apply. The workspace was refreshed for "
               "this task (fetched, the branch below checked out): check the current state before "
               "relying on what you saw earlier.")


def session_name(agent, t, branch="", fork=False):
    """The name of the session a git task runs in. Work the agent may push
    is keyed by its branch, so an issue and the pull request opened from it
    share one; a pull request from a fork (no branch of ours) by its number.
    Reviews and mentions are read-only and keyed by the item. The fields are
    joined with ":", which none of them can hold (git refuses it in branch
    names, the providers in repository paths), so two different pieces of
    work never get one name."""
    provider, repo, kind, num = parse_source(t["source"])
    noun = "issue" if kind == "issues" else "pr"
    for field in (provider, repo, branch):
        if ":" in field:
            raise ValueError(f"{field!r} cannot be part of a session name")
    if can_push(t):
        where = f"branch:{branch}" if branch and not fork else f"{noun}{num}"
        return f"write:{provider}:{repo}:{where}"
    return f"read:{provider}:{repo}:{noun}{num}"


def session_slot(name):
    """The directory under SESSION_DIR that holds one session's files."""
    import hashlib
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name)[:100]
    return os.path.join(SESSION_DIR, safe + "-" + hashlib.sha256(name.encode()).hexdigest()[:10])


def session_dir_ok():
    """Make SESSION_DIR a real directory of the worker's own, closed to
    everyone else. The engine user owns the workspace above it and could
    swap it for a link or a directory of its own (holding links to root's
    files): anything else is thrown away, sessions included. Every store
    operation starts here, so no engine process is left to change a path
    between the worker's checks and its use of it (see engine_path)."""
    kill_engine_processes()
    if os.path.islink(SESSION_DIR) or (os.path.lexists(SESSION_DIR) and not os.path.isdir(SESSION_DIR)):
        os.remove(SESSION_DIR)
    elif os.path.isdir(SESSION_DIR) and os.lstat(SESSION_DIR).st_uid != os.geteuid():
        shutil.rmtree(SESSION_DIR)
    os.makedirs(SESSION_DIR, exist_ok=True)
    os.chmod(SESSION_DIR, 0o700)


def inside(path, base):
    """Whether path, its links resolved, is below base."""
    return os.path.realpath(path).startswith(os.path.realpath(base) + os.sep)


def load_sessions():
    """The session index: {name: {"engine", "id", "files", "used"}}."""
    try:
        with open(os.path.join(SESSION_DIR, "index.json")) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_sessions(index):
    session_dir_ok()
    p = os.path.join(SESSION_DIR, "index.json")
    with open(p + ".tmp", "w") as f:
        json.dump(index, f)
    os.replace(p + ".tmp", p)


def safe_rel(rel):
    """Whether a stored relative path stays inside the directory it is
    relative to."""
    return bool(rel) and not os.path.isabs(rel) and ".." not in rel.split("/")


# What one session may hold: the engine writes it, root copies it (twice).
SESSION_MAX_BYTES = 256 << 20
SESSION_MAX_FILES = 10000


def copy_engine_files(src, dst, engine_owned=True):
    """Copy a file or tree the engine user wrote, never following its links
    and refusing hardlinks (they could be another user's file): links are
    copied as links. With engine_owned, everything in it must be the engine
    user's (not a root file it moved in). Refuses more than SESSION_MAX_FILES
    entries or SESSION_MAX_BYTES (sizes as stated: sparse files count in
    full, as they are copied). Raises ValueError on anything else odd."""
    st = os.lstat(src)
    if os.path.islink(src):
        raise ValueError(f"{src} is a link")
    ids = engine_uid_gid() if engine_owned else None
    entries = [src]
    if os.path.isdir(src):
        for d, dirs, names in os.walk(src):
            entries += [os.path.join(d, n) for n in dirs + names]
            if len(entries) > SESSION_MAX_FILES:
                raise ValueError(f"{src} holds more than {SESSION_MAX_FILES} files")
    total = 0
    for e in entries:
        est = os.lstat(e)
        if ids and est.st_uid != ids[0]:
            raise ValueError(f"{e} is not the engine user's")
        if est.st_mode & 0o170000 == 0o100000:
            total += est.st_size
    if total > SESSION_MAX_BYTES:
        raise ValueError(f"{src} is larger than {SESSION_MAX_BYTES >> 20} MiB")

    def copy_file(s, d):
        if os.lstat(s).st_nlink != 1:
            raise ValueError(f"{s} is hardlinked")
        return shutil.copy2(s, d, follow_symlinks=False)

    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.isdir(src):
        shutil.copytree(src, dst, symlinks=True, copy_function=copy_file, dirs_exist_ok=True)
    elif st.st_mode & 0o170000 == 0o100000:
        copy_file(src, dst)
    else:
        raise ValueError(f"{src} is not a file or directory")


def session_setup(engine, system, guidance, digest="", skills="", model=""):
    """What a session was started with: the engine, the agent's persona and
    standing task, whether the repository guidance was sent (mentions go
    without it), what that guidance said (digest, see guidance_digest) and
    the skills it was given. A session resumes only into the same setup: a
    review after a mention on the same PR, a task after the agent's
    settings, the guidance or the skills changed, starts afresh instead of
    following what it was told before. The model and account too: a
    session's encrypted reasoning does not carry over to another."""
    import hashlib
    text = json.dumps([engine, bool(guidance), digest, skills, model, system or ""])
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def skills_digest(mgr, t):
    """The names and versions of the skills a task gets (see
    prepare_skills), for session_setup."""
    try:
        return ",".join(sorted(f"{s['name']}@{s['hash']}" for s in matching_skills(mgr.skills(), t)))
    except Exception:
        return "unknown"


def session_lookup(engine, name, setup=""):
    """The stored session for name, when there is one for this engine and
    setup and all its files are still there; else None."""
    session_dir_ok()
    entry = load_sessions().get(name)
    if not isinstance(entry, dict) or entry.get("engine") != engine or not entry.get("id"):
        return None
    if entry.get("setup", "") != setup:
        return None
    slot = session_slot(name)
    files = entry.get("files") or []
    if not files or not all(safe_rel(f) and os.path.lexists(os.path.join(slot, f)) for f in files):
        return None
    return entry


def engine_path(root, rel, make=False):
    """root/rel, after checking that root and every directory between it and
    rel's last component are real directories, not links: the engine user
    owns them (Vibe's home is kept between tasks) and could have planted a
    link that would send root's reads, writes and deletes elsewhere. make
    creates the missing ones, owned by the engine user. Raises ValueError.
    No engine process outlives its task (kill_engine_processes), so nothing
    can swap a checked directory before the worker is done with it."""
    if not safe_rel(rel):
        raise ValueError(f"bad session path {rel!r}")
    if make and not os.path.lexists(root):
        os.makedirs(root)
        chown_to_engine(root, recursive=False)
    if os.path.islink(root) or not os.path.isdir(root):
        raise ValueError(f"{root} is not a directory")
    parts = [x for x in rel.split("/") if x not in ("", ".")]
    d = root
    for part in parts[:-1]:
        d = os.path.join(d, part)
        if os.path.islink(d):
            raise ValueError(f"{d} is a link")
        if not os.path.lexists(d):
            if not make:
                raise ValueError(f"{d} is missing")
            os.mkdir(d)
            # The engine writes into it as the session goes on.
            chown_to_engine(d, recursive=False)
        elif not os.path.isdir(d):
            raise ValueError(f"{d} is not a directory")
    return os.path.join(d, parts[-1])


def remove_path(p):
    """Remove p without following it (a link goes, not what it points to)."""
    if os.path.isdir(p) and not os.path.islink(p):
        shutil.rmtree(p)
    elif os.path.lexists(p):
        os.remove(p)


def session_restore(run, root):
    """Copy the task's stored session into root (the engine's own session
    location), owned by the engine user. Returns the engine's session id.
    On failure, whatever was copied goes again."""
    entry, slot = run.session, session_slot(run.session_name)
    session_dir_ok()
    done = []
    try:
        for rel in entry["files"]:
            src = os.path.join(slot, rel)
            if not safe_rel(rel) or not inside(src, SESSION_DIR):
                raise ValueError(f"session file {rel!r} is not in the session store")
            dst = engine_path(root, rel, make=True)
            remove_path(dst)  # never copy onto (through) what the engine left there
            done.append(dst)
            copy_engine_files(src, dst, engine_owned=False)  # the store's copy is root's
            chown_to_engine(dst)
    except BaseException:
        for dst in done:
            try:
                remove_path(dst)
            except OSError:
                pass
        raise
    return entry["id"]


def session_store(run, engine, session_id, root, files):
    """Move a run's session files (paths relative to root) into its slot and
    record them under the task's session name. The engine's copies go: a
    later task, which may be some other piece of work, must not find them."""
    name = run.session_name
    slot = session_slot(name)
    tmp = slot + ".new"
    checked = False
    try:
        session_dir_ok()
        checked = True
        shutil.rmtree(tmp, ignore_errors=True)
        for rel in files:
            copy_engine_files(engine_path(root, rel), os.path.join(tmp, rel))
    except (OSError, ValueError) as e:
        run.emit("log", f"could not keep the {engine} session: {e}")
        if checked:  # the store is not touched unless the check passed
            shutil.rmtree(tmp, ignore_errors=True)
            try:
                forget_session(name)
            except OSError:
                pass
        return
    finally:
        # Not while an engine process may still be about (see session_dir_ok).
        for rel in files if checked else ():
            try:
                remove_path(engine_path(root, rel))
            except (OSError, ValueError):
                pass
    try:
        setup = run.session_setup
        if run.session_setup_parts is not None and run.session_repo:
            setup = session_setup(digest=guidance_digest(run.session_repo), **run.session_setup_parts)
        shutil.rmtree(slot, ignore_errors=True)
        os.rename(tmp, slot)
        index = load_sessions()
        index[name] = {"engine": engine, "id": session_id, "files": list(files),
                       "setup": setup, "used": time.time()}
        save_sessions(index)
    except (OSError, ValueError) as e:
        shutil.rmtree(tmp, ignore_errors=True)
        run.emit("log", f"could not keep the {engine} session: {e}")
        try:
            forget_session(name)
        except OSError:
            pass
        return
    run.emit("log", f"kept the {engine} session as {name}")


def forget_session(name):
    """Delete a session and its files."""
    session_dir_ok()
    index = load_sessions()
    if index.pop(name, None) is not None:
        save_sessions(index)
    shutil.rmtree(session_slot(name), ignore_errors=True)


def prune_sessions(now=None):
    """Delete the sessions no task used for SESSION_KEEP_DAYS, and any slot
    the index no longer knows. Returns the names deleted."""
    session_dir_ok()
    now = now or time.time()
    index = load_sessions()
    old = [n for n, e in index.items()
           if not isinstance(e, dict) or now - (e.get("used") or 0) > SESSION_KEEP_DAYS * 86400]
    for n in old:
        index.pop(n, None)
    if old:
        save_sessions(index)
    keep = {os.path.basename(session_slot(n)) for n in index}
    for entry in os.listdir(SESSION_DIR):
        if entry != "index.json" and entry not in keep:
            remove_path(os.path.join(SESSION_DIR, entry))
    return old


def session_after_run(run, outcome):
    """After a resumed run broke ("error": the engine, the API, a bad
    session file), drop the session so the retry starts afresh."""
    if run.session and outcome == "error":
        forget_session(run.session_name)
        run.emit("log", f"dropped the session {run.session_name}: the next attempt starts afresh")


# What the engine inherits from the worker's environment: a whitelist, so a
# secret that happens to sit there (now or by some later change) never
# reaches a steered shell - the token a task needs is added back explicitly
# by engine_env (git) and vibe_env (gh, glab, the account key). The CA
# variables are set by setup_extra_ca; engines need them for git, the API
# host and the Node-based CLIs.
ENGINE_ENV_ALLOW = ("PATH", "HOME", "LANG", "TERM", "TZ", "TMPDIR",
                    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
                    "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS",
                    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
                    "http_proxy", "https_proxy", "no_proxy")


def engine_env(run):
    """The environment for the engine's processes: HOME is the per-task dir,
    nothing outside ENGINE_ENV_ALLOW comes through from the worker's own
    environment, and the git token is added only where the task may push."""
    env = {k: v for k, v in os.environ.items() if k in ENGINE_ENV_ALLOW or k.startswith("LC_")}
    env["HOME"] = run.engine_home()
    cache = os.path.join(WS, ".cache")
    env.setdefault("GOCACHE", os.path.join(cache, "go-build"))
    env.setdefault("GOPATH", os.path.join(cache, "go"))
    env.setdefault("NPM_CONFIG_CACHE", os.path.join(cache, "npm"))
    env.setdefault("UV_CACHE_DIR", os.path.join(cache, "uv"))
    env.setdefault("UV_PYTHON_INSTALL_DIR", os.path.join(cache, "uv-python"))
    if can_push(run.task) and run.agent.get("gitToken"):
        env["GIT_TOKEN"] = run.agent["gitToken"]
    return env


class EngineResult:
    def __init__(self, outcome, answer="", error=""):
        self.outcome = outcome
        self.answer = answer
        self.error = error

    def __repr__(self):
        return f"EngineResult({self.outcome!r}, answer={self.answer[:40]!r}, error={self.error!r})"


class TaskRun:
    """What an engine gets for one task."""

    def __init__(self, mgr, agent, system, task, prompt, workdir, minutes=None):
        self.mgr = mgr
        self.agent = agent
        self.system = system  # persona + standing task (+ tool spec for the Doppio loop)
        self.task = task
        self.prompt = prompt  # playbook, workspace, guidance and item context
        self.workdir = workdir  # the task's repository, or the workspace
        self.minutes = minutes or agent.get("taskMinutes") or DEFAULT_TASK_MINUTES
        self.deadline = time.monotonic() + self.minutes * 60
        max_turns = agent.get("maxTurns") or DEFAULT_MAX_TURNS
        self.max_turns = None if max_turns < 0 else max_turns  # None: until the context limit
        # Reviews and mentions answer only: their engine has no git token and
        # the Doppio loop refuses its write tools (see execute_tool).
        self.readonly = task.get("kind") in ("review", "mention")
        self._home = None  # the per-task engine HOME, built on demand
        # The named session the task runs in (codex, vibe; see
        # session_name), and the stored one it resumes, if any.
        self.session_name = None
        self.session = None
        self.session_setup = ""
        self.session_setup_parts = None
        self.session_repo = None
        self.skill_files = {}
        self.skill_dir = None

    def engine_home(self):
        """The per-task HOME for the engine (identity, credentials only when
        the task may push); see build_engine_home."""
        if self._home is None:
            self._home = build_engine_home(self)
        return self._home

    def emit(self, type_, content):
        self.mgr.emit(type_, content, task_id=self.task["id"])

    def remaining(self):
        return self.deadline - time.monotonic()

    def check_time(self):
        if self.remaining() <= 0:
            raise TaskTimeout(f"time limit ({self.minutes} min) reached")


def run_process(run, argv, stdin_text="", env=None, on_line=None, cwd=None):
    """Run an engine's process in the task's directory, as the engine user,
    feeding stdin_text and handing each stdout line to on_line. The process
    (and its children) is killed at the task's time limit, raising
    TaskTimeout. Returns (exit code, last lines of stderr)."""
    import signal
    import threading
    proc = subprocess.Popen(engine_argv(argv), cwd=cwd or run.workdir, env=env, text=True,
                            start_new_session=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    err_tail = []

    def read_err():
        for line in proc.stderr:
            err_tail.append(line.rstrip("\n"))
            del err_tail[:-20]

    def read_out():
        for line in proc.stdout:
            if on_line:
                on_line(line.rstrip("\n"))

    readers = [threading.Thread(target=f, daemon=True) for f in (read_out, read_err)]
    for r in readers:
        r.start()
    try:
        proc.stdin.write(stdin_text)
        proc.stdin.close()
    except BrokenPipeError:
        pass
    try:
        code = proc.wait(timeout=max(0.1, run.remaining()))
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        raise TaskTimeout(f"time limit ({run.minutes} min) reached; {argv[0]} killed")
    for r in readers:
        r.join(timeout=5)
    return code, "\n".join(err_tail)


def tool_call_mode(agent):
    """The agent's tool-call mode: "native" (the provider's built-in tool
    calling), "text" (JSON tool calls in the reply) or "" = detect."""
    return (agent.get("toolCallMode") or "").strip()


def doppio_engine(run):
    """Doppio's own tool loop over the agent's model API."""
    native = tool_call_mode(run.agent) != "text"
    messages = [UserMessage(run.prompt)]
    turn = 0
    bad = 0  # unusable replies in a row (empty, invalid, cut off)
    textish = 0  # native replies whose text carries a JSON tool call
    while True:
        run.check_time()
        turn += 1
        if run.max_turns is not None and turn > run.max_turns:
            return EngineResult("failed", error=f"max turns ({run.max_turns}) reached")
        try:
            reply = llm_call(run.agent, run.system, messages, tools=native)
        except NoToolSupport as e:
            # Fall back only on the first request of a task: later ones carry
            # native turns in the history, and a request without tools but
            # with tool_calls/tool_use messages fails more confusingly.
            if not native or tool_call_mode(run.agent) == "native" or turn > 1:
                raise  # text mode, native forced, or native already in use
            native = False
            run.emit("log", f"{e}; falling back to tool calls as JSON in the reply")
            continue
        except ReplyTruncated as e:
            # Don't post or resend the cut-off text: it's usually a loop.
            run.emit("log", f"{e}; asking for a shorter reply")
            bad += 1
            if bad >= 3:
                return EngineResult("failed", error=f"3 replies in a row hit the length limit ({reply_token_cap(run.agent)} "
                                                    "tokens); the model may be looping, or needs a higher max reply tokens")
            # Providers reject empty assistant messages: keep a placeholder.
            messages.append(Reply("(reply cut off: too long)"))
            messages.append(UserMessage("Your last reply was cut off because it was too long, and was discarded. "
                             "Reply again, shorter: one tool call, or a concise final answer."))
            continue
        run.emit("assistant", reply.text)
        if native and not reply.calls:
            # The server took the tool definitions but the model writes its
            # tool calls as JSON in the reply text anyway: run them like the
            # text format does, and switch to it if that keeps happening.
            call = parse_tool_call(reply.text)
            if call and call[0] != "__invalid__":
                textish += 1
                name, args = call
                run.emit("action", f"$ {name} {json.dumps(args)[:300]}")
                try:
                    result = execute_tool(run, name, args)
                except Exception as e:
                    result = f"tool error: {type(e).__name__}: {e}"
                run.emit("log", f"→ {result[:1500]}")
                bad = 0
                messages.append(reply)
                messages.append(UserMessage("TOOL RESULT (" + name + "):\n" + result))
                if textish >= 3 and tool_call_mode(run.agent) != "native":
                    # The call above ran and its result is in the history:
                    # switch only now, so the model never believes a call
                    # went through when it did not.
                    native = False
                    run.emit("log", "the model keeps writing tool calls as JSON in its replies; "
                                    "switching to the text format")
                continue
        if native:
            if not reply.calls and not reply.text.strip():
                # An empty reply is not a final answer: ask the model to answer.
                bad += 1
                if bad >= 3:
                    return EngineResult("failed", error="model kept returning empty replies")
                # Providers reject empty assistant messages: keep a placeholder.
                messages.append(Reply("(empty reply)"))
                messages.append(UserMessage("Your last reply was empty. Use the tools, or give your plain-text final answer."))
                continue
            if not reply.calls:
                return EngineResult("done", answer=reply.text)
            bad = 0
            results = []
            for cid, name, args in reply.calls:
                run.emit("action", f"$ {name} {json.dumps(args)[:300]}")
                try:
                    out = execute_tool(run, name, args)
                except Exception as e:
                    out = f"tool error: {type(e).__name__}: {e}"
                run.emit("log", f"→ {out[:1500]}")
                results.append((cid, out))
            messages.append(reply)
            messages.append(ToolResults(results))
            continue
        # Text format: one JSON tool call in the reply, or a final answer.
        if reply.calls and parse_tool_call(reply.text) is None:
            # Some servers return tool_calls even though no tools were
            # declared (seen with Mistral): turn the first one into the text
            # format, so the conversation stays in one format.
            _, name, args = reply.calls[0]
            fenced = "```json\n" + json.dumps({"tool": name, **args}) + "\n```"
            reply.text = (reply.text.strip() + "\n\n" if reply.text.strip() else "") + fenced
        call = parse_tool_call(reply.text)
        if call is None and reply.text.strip():
            return EngineResult("done", answer=reply.text)
        if call is None:
            bad += 1
            if bad >= 3:
                return EngineResult("failed", error="model kept returning empty replies")
            messages.append(Reply("(empty reply)"))
            messages.append(UserMessage("Your last reply was empty. Call a tool, or give your plain-text final answer."))
            continue
        name, args = call
        if name == "__invalid__":
            bad += 1
            if bad >= 3:
                return EngineResult("failed", error=f"3 invalid tool calls in a row: {args}")
            messages.append(Reply(reply.text))
            messages.append(UserMessage(
                f"Your tool call JSON was invalid ({args}). Reply with exactly one valid "
                "```json fenced tool call, or a plain-text final answer if done."))
            continue
        bad = 0
        run.emit("action", f"$ {name} {json.dumps(args)[:300]}")
        try:
            result = execute_tool(run, name, args)
        except Exception as e:
            result = f"tool error: {type(e).__name__}: {e}"
        run.emit("log", f"→ {result[:1500]}")
        messages.append(Reply(reply.text))
        messages.append(UserMessage(f"TOOL RESULT ({name}):\n{result}"))


# ---------- Mistral Vibe engine ----------

# Where the engine writes the prompt file and its --output-dir: in the
# workspace but outside every repository checkout (those live under repos/),
# so nothing of a run (prompt, export, session journal) can end up committed.
VIBE_RUN_DIR = os.path.join(WS, "vibe-runs")
# Vibe's own home, where `vibe --setup` saves a login (.env) and where the
# image's config.toml turns its update checks off. Never inside a checkout:
# the key would be one `git add -A` away from a commit.
VIBE_HOME = os.path.expanduser("~/.vibe")
# Where ~/.vibe really lives: in the persistent workspace (outside every
# checkout), so what Vibe caches there survives container restarts. That
# includes the list of models the account's plan covers, which Vibe only
# fetches during a run: without it a fresh container refuses those models.
VIBE_STATE = os.path.join(WS, ".vibe-home")
# Where Vibe journals its sessions, one directory per session id.
VIBE_SESSION_LOGS = os.path.join("logs", "session")


def vibe_session_files(session_id):
    """The journal directory of a Vibe session, relative to VIBE_STATE; []
    when there is none (or the id is not a plain id)."""
    import glob
    if not re.fullmatch(r"[A-Za-z0-9-]+", session_id or ""):
        return []
    found = [p for p in glob.glob(os.path.join(VIBE_STATE, VIBE_SESSION_LOGS, "*", session_id))
             if os.path.isdir(p) and not os.path.islink(p)]
    return [os.path.relpath(found[0], VIBE_STATE)] if len(found) == 1 else []


def persist_vibe_home():
    """Make ~/.vibe a link to VIBE_STATE. The image's fresh ~/.vibe is merged
    in first: its config.toml (update checks off) replaces the stored one,
    other files only fill gaps."""
    # A key file a crashed task left behind must not reach the engine: this
    # runs even when the link is already in place (then only the chown
    # below would run and hand it over), and the key comes back per task
    # through the env var anyway (see vibe_env).
    try:
        os.remove(os.path.join(VIBE_STATE, ".env"))
    except OSError:
        pass
    if os.path.islink(VIBE_HOME) and os.path.realpath(VIBE_HOME) == os.path.realpath(VIBE_STATE):
        return
    os.makedirs(VIBE_STATE, exist_ok=True)
    os.chmod(VIBE_STATE, 0o700)
    if os.path.isdir(VIBE_HOME) and not os.path.islink(VIBE_HOME):
        for name in os.listdir(VIBE_HOME):
            src, dst = os.path.join(VIBE_HOME, name), os.path.join(VIBE_STATE, name)
            if name == "config.toml" or not os.path.lexists(dst):
                if os.path.isdir(dst) and not os.path.islink(dst):
                    shutil.rmtree(dst)
                shutil.move(src, dst)
        shutil.rmtree(VIBE_HOME)
    elif os.path.lexists(VIBE_HOME):
        os.remove(VIBE_HOME)
    os.symlink(VIBE_STATE, VIBE_HOME)
    # The engine user writes session journals and caches there.
    chown_to_engine(VIBE_STATE)


def vibe_model_alias(agent):
    """The --model value: the agent's configured model, or None for Vibe's
    default. Vibe only knows the aliases in its config (by default just its
    own coding model) and refuses any other as a usage error; vibe_engine then
    runs again with Vibe's default."""
    return (agent.get("model") or "").strip() or None


def vibe_env(run):
    """The environment for the vibe process, on top of engine_env (per-task
    HOME, no agent secrets, git token only when the task may push): the
    account's key where Vibe looks for it in turn, and the git credentials
    for gh/glab/gt on tasks that may push. Vibe keeps its own home (~/.vibe),
    outside the repository."""
    env = engine_env(run)
    if run.skill_dir:
        env["VIBE_SKILL_PATHS"] = json.dumps([run.skill_dir])
    key = run.agent.get("accountToken") or run.agent.get("apiToken") or ""
    if key:
        # The engine gets the key through env["MISTRAL_API_KEY"] (Vibe reads
        # it from the environment first); ~/.vibe/.env is the way
        # `vibe --setup` saves a login. Written only on tasks that may push
        # and removed when the task ends (cleanup_engine_home): the file
        # lives in Vibe's shared home, which the engine user owns, so a
        # steered review shell must never find a key there.
        env["MISTRAL_API_KEY"] = key
        if can_push(run.task):
            env_file = os.path.join(VIBE_STATE, ".env")
            try:
                # Vibe's home is the engine user's: an earlier attempt may
                # have left a process there, or a link in place of the file.
                # Root writes only a file of its own making, never through
                # a link.
                kill_engine_processes()
                env_file = engine_path(VIBE_STATE, ".env", make=True)
                remove_path(env_file)
                fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(f"MISTRAL_API_KEY={key}\n")
                    # Vibe runs as the engine user and reads this file at
                    # start: a root-owned 0600 file makes it die on a
                    # PermissionError. The key is in its env anyway.
                    ids = engine_uid_gid()
                    if ids:
                        os.fchown(f.fileno(), ids[0], ids[1])
            except (OSError, ValueError) as e:
                run.emit("log", f"could not write {env_file}: {e}")
    if can_push(run.task) and run.agent.get("gitToken"):
        env["GH_TOKEN"] = run.agent["gitToken"]
        env["GITLAB_TOKEN"] = run.agent["gitToken"]
        env["GITEA_TOKEN"] = run.agent["gitToken"]
        # gt (Gitea's CLI) takes the instance and the token from the
        # environment, like gh/glab with GH_TOKEN/GITLAB_TOKEN.
        env["GITEA_INSTANCE_URL"] = (run.agent.get("gitBaseURL") or "").rstrip("/")
        env["GITEA_CLI_NO_UPDATE_NOTIFIER"] = "1"
    return env


def vibe_argv(run, prompt_file, out_dir, model, workdir=None, max_secs=None, resume_id=None):
    """The headless vibe invocation for one task: the prompt from a file, the
    streamed output format, auto-approve (the container is the sandbox), the
    model (None: Vibe's default), the turn and time limits, and the export dir
    for the outcome and usage. With resume_id the stored session goes on
    (on the model it started with: --model only applies to new sessions)."""
    argv = [
        "vibe",
        "--prompt-file", prompt_file,
        "--output", "streaming",
        "--agent", "auto-approve",
        "--workdir", workdir or run.workdir,
        "--output-dir", out_dir,
    ]
    if resume_id:
        argv += ["--resume", resume_id]
    elif model:
        argv += ["--model", model]
    if run.max_turns is not None:
        argv += ["--max-turns", str(run.max_turns)]
    secs = int(run.remaining())
    if max_secs is not None:
        secs = min(secs, max_secs)
    if secs > 0:
        argv += ["--time-limit", str(secs)]
    return argv


def vibe_text(entry):
    """The text of a streamed entry's content blocks."""
    content = entry.get("content")
    if not isinstance(content, list):
        return ""
    return "\n\n".join(b.get("text", "") for b in content
                        if isinstance(b, dict) and b.get("type") == "text")


def vibe_stream_event(run, entry, last_answer):
    """Turn one streamed vibe entry into portal events. Returns the latest
    assistant answer (the final message), which the caller keeps as the
    task's answer."""
    kind = entry.get("type")
    if kind == "message":
        role = entry.get("role")
        text = vibe_text(entry)
        if role == "assistant" and text.strip():
            run.emit("assistant", text)
            return text
        if role == "user" and text.strip():
            run.emit("user", text)
        return last_answer
    if kind == "effect":
        detail = entry.get("detail") or {}
        state = entry.get("state") or {}
        title = entry.get("title") or detail.get("tool_name") or "tool"
        call = detail.get("display") or {}
        line = call.get("summary") or title
        if state.get("status") == "running" and call.get("verb"):
            line = call["verb"] + " " + line
        run.emit("action", line)
        if state.get("status") in ("completed", "failed", "cancelled"):
            out = state.get("output_text") or ""
            display = state.get("display") or {}
            if state.get("status") == "failed":
                out = out or (state.get("error") or {}).get("message") or "failed"
            elif not out and display.get("message"):
                out = display["message"]
            if out.strip():
                run.emit("log", "→ " + out.strip()[:1500])
        return last_answer
    if kind == "reasoning":
        text = entry.get("text") or ""
        if text.strip():
            run.emit("log", "thinking: " + text.strip()[:1500])
        return last_answer
    if kind == "notice":
        msg = entry.get("message") or ""
        if msg.strip():
            run.emit("log", f"vibe: {msg.strip()[:500]}")
        return last_answer
    return last_answer


# Vibe's export.json outcomes (vibe.app_server.run_export.RunOutcome) mapped to
# the worker's task outcomes: "done" finishes the task, "failed" is a task
# that ran but produced no usable answer, "error" and "limit" are retried at a
# later git check (see RETRIED_OUTCOMES).
VIBE_OUTCOME_MAP = {
    "finished": "done",
    "turn_limit": "failed",      # ran out of turns: the work did not finish
    "token_limit": "failed",
    "price_limit": "limit",       # the account's usage limit: retried later
    "length": "failed",           # the last answer was cut off
    "refusal": "failed",
    "deadline": "error",          # our own time limit (also raised as TaskTimeout)
    "terminated": "error",
    "infrastructure_failure": "error",  # the model API, the network, the runtime
    "aborted": "error",
    "config_error": "error",      # e.g. a bad or expired key: fix and retry
    "usage_error": "failed",      # our invocation is wrong: retrying won't help
}


def vibe_outcome(export, code, err_tail):
    """Map a finished vibe run to an EngineResult: the export's outcome when
    there is one, else the exit code, else the stderr tail. The export's error
    message is preferred over a bare exit code."""
    outcome = (export or {}).get("outcome")
    mapped = VIBE_OUTCOME_MAP.get(outcome)
    if mapped is None:
        # No export (vibe crashed before writing one) or an unknown outcome:
        # exit 0 with no export is a crash, anything else is infrastructure.
        if code == 0:
            mapped = "failed"
        else:
            mapped = "error"
    error = ((export or {}).get("error") or {}).get("message") or ""
    if not error and err_tail.strip():
        error = err_tail.strip().splitlines()[-1][:300]
    if not error:
        error = f"vibe exited {code}" + (f" ({outcome})" if outcome else "")
    return mapped, error, (export or {})


def vibe_read_export(out_dir):
    """The export.json vibe wrote in out_dir, or {} (never raises)."""
    try:
        with open(os.path.join(out_dir, "export.json")) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def vibe_usage_note(export):
    """One log line with the run's token usage and cost, when it has any."""
    usage = export.get("usage") or {}
    if not usage:
        return ""
    total = usage.get("total_tokens") or 0
    note = f"vibe usage: {total} tokens"
    if usage.get("input_tokens") or usage.get("output_tokens"):
        note += f" ({usage.get('input_tokens', 0)} in / {usage.get('output_tokens', 0)} out)"
    cost = export.get("cost_usd")
    if cost:
        note += f", ${cost:.4f}"
    steps = export.get("steps")
    if steps:
        note += f", {steps} steps"
    return note


def vibe_engine(run):
    """Run one task with Mistral Vibe, headless, in the task's repository.

    Vibe does its own tool loop there (auto-approve: the agent's container is
    the sandbox); the worker only builds the prompt, streams vibe's output to
    the portal and maps its export to a task outcome."""
    run_dir = os.path.join(VIBE_RUN_DIR, str(run.task["id"]))
    os.makedirs(run_dir, exist_ok=True)
    prompt_file = os.path.join(run_dir, "prompt.md")
    try:
        persist_vibe_home()
    except OSError as e:
        run.emit("log", f"could not keep Vibe's home in the workspace: {e}")
    resume_id = None
    try:
        resume_id = session_restore(run, VIBE_STATE) if run.session else None
        with open(prompt_file, "w") as f:
            # The persona and standing task go in the prompt, not in
            # --system-prompt-file: that flag replaces Vibe's own instructions.
            # A resumed session has them already.
            f.write(run.prompt if resume_id else (run.system or "").strip() + "\n\n" + run.prompt)
        # The engine reads the prompt but does not get the run dir itself: only
        # the export dirs are handed over (non-recursively, see the attempts).
        os.chmod(prompt_file, 0o644)
        model = vibe_model_alias(run.agent)
        return vibe_run_attempts(run, run_dir, prompt_file, model, resume_id)
    finally:
        vibe_keep_session(run, resume_id)
        # The export dir has a copy of the session journal: closed to the
        # engine user from now on, so a later task cannot read this one's.
        os.chmod(run_dir, 0o700)


def vibe_keep_session(run, resume_id):
    """After the run: store the session it wrote (the export names it) with
    the one it resumed, which a continued session may still refer to. Not
    when the run broke: run_task drops the session then. Every journal left
    in Vibe's shared home goes either way, chats' included."""
    export = getattr(run, "vibe_export", None) or {}
    sid = str(export.get("session_id") or "")
    if run.session_name and sid and getattr(run, "vibe_outcome", "error") != "error":
        files = vibe_session_files(sid)
        if resume_id and resume_id != sid:
            files = vibe_session_files(resume_id) + files
        if files:
            session_store(run, "vibe", sid, VIBE_STATE, files)
    # Not kept (the run broke) or already moved: nothing of it may stay.
    try:
        kill_engine_processes()  # none may change the paths below meanwhile
    except OSError as e:
        run.emit("log", f"could not clear Vibe's home of the session: {e}")
        return
    # Every journal, not only this session's: a run that broke before its
    # export names none, and chats and warm-ups write theirs too. A later
    # task, which may be some other piece of work, must find none of them.
    try:
        logs = engine_path(VIBE_STATE, os.path.join(VIBE_SESSION_LOGS, "x"))
        kinds = os.listdir(os.path.dirname(logs))
    except (OSError, ValueError):
        kinds = []
    for kind in kinds:
        try:
            d = engine_path(VIBE_STATE, os.path.join(VIBE_SESSION_LOGS, kind, "x"))
            for entry in os.listdir(os.path.dirname(d)):
                remove_path(os.path.join(os.path.dirname(d), entry))
        except (OSError, ValueError):
            pass


def vibe_run_attempts(run, run_dir, prompt_file, model, resume_id):
    """The vibe runs for one task (see vibe_engine): the task itself, and
    the retries an unknown model calls for (new sessions only)."""
    code, err_tail, answer, export = vibe_attempt(run, prompt_file, os.path.join(run_dir, "out"), model,
                                                  resume_id)
    if model and not resume_id and vibe_unknown_model(export):
        # Refused before any model call, so nothing was spent. Vibe may just
        # not have the plan's model list yet (it fetches it during a run): a
        # tiny run fetches it, then the task runs again on the agent's model.
        run.emit("log", f"vibe does not know the model {model!r} yet; "
                        "a short warm-up run fetches the plan's model list")
        vibe_warmup(run, run_dir)
        code, err_tail, answer, export = vibe_attempt(run, prompt_file, os.path.join(run_dir, "out-retry"), model)
    if model and vibe_unknown_model(export):
        # Still unknown: not in the plan, or a typo. Run on Vibe's default
        # model so the task gets done, but flag it on the task.
        run.emit("error", f"vibe does not know the model {model!r} "
                          f"({(export.get('error') or {}).get('message', '')}): fix the agent's model; "
                          "this task runs on Vibe's default model")
        code, err_tail, answer, export = vibe_attempt(run, prompt_file,
                                                      os.path.join(run_dir, "out-default"), None)
    outcome, error, export = vibe_outcome(export, code, err_tail)
    run.vibe_export, run.vibe_outcome = export, outcome
    note = vibe_usage_note(export)
    if note:
        run.emit("log", note)
    if outcome == "done" and not answer.strip():
        # vibe reports "finished" but streamed no final message: no usable answer.
        return EngineResult("failed", error="vibe finished without a final message")
    return EngineResult(outcome, answer=answer, error=error)


WARMUP_PROMPT = "Reply with the single word OK."
# The warm-up should take seconds; a hung one must not eat the task's time.
WARMUP_SECONDS = 120


def vibe_warmup(run, run_dir):
    """A tiny vibe run on the default model, its output not streamed to the
    portal: Vibe fetches the plan's model list during it and caches it. It
    runs in the run's own directory, not the checkout (auto-approve would
    let any tool call act on the repository), with a short time limit."""
    out_dir = os.path.join(run_dir, "out-warmup")
    os.makedirs(out_dir, exist_ok=True)
    chown_to_engine(out_dir, recursive=False)  # the engine user writes the export there
    prompt_file = os.path.join(run_dir, "warmup.md")
    with open(prompt_file, "w") as f:
        f.write(WARMUP_PROMPT + "\n")
    argv = vibe_argv(run, prompt_file, out_dir, None, workdir=run_dir, max_secs=WARMUP_SECONDS)
    run_process(run, argv, env=vibe_env(run), on_line=lambda line: None, cwd=run_dir)
    note = vibe_usage_note(vibe_read_export(out_dir))
    if note:
        run.emit("log", "warm-up " + note)


def vibe_unknown_model(export):
    """Whether Vibe refused the run because it doesn't know the --model."""
    return (export.get("outcome") == "usage_error"
            and "unknown model" in ((export.get("error") or {}).get("message") or "").lower())


def vibe_attempt(run, prompt_file, out_dir, model, resume_id=None):
    """One vibe process: streams its output to the portal and returns (exit
    code, stderr tail, final answer, export)."""
    os.makedirs(out_dir, exist_ok=True)
    chown_to_engine(out_dir, recursive=False)  # the engine user writes the export there
    argv = vibe_argv(run, prompt_file, out_dir, model, resume_id=resume_id)
    run.emit("log", "running: " + " ".join(argv))
    answer = ""

    def on_line(line):
        nonlocal answer
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(entry, dict):
            return
        answer = vibe_stream_event(run, entry, answer) or answer

    try:
        code, err_tail = run_process(run, argv, env=vibe_env(run), on_line=on_line)
    except TaskTimeout:
        # Vibe has --time-limit set to the task's remaining time, so it
        # normally stops and writes its export first; it only gets here when
        # it overran and run_process killed it. Log what usage it recorded.
        note = vibe_usage_note(vibe_read_export(out_dir))
        if note:
            run.emit("log", note)
        raise
    return code, err_tail, answer, vibe_read_export(out_dir)


# ---------- Qwen Code engine ----------
#
# Qwen Code runs headless in the task's repository, logged in with the
# OpenAI-compatible endpoint account (its baseURL/apiToken land on the
# agent as apiBase/apiToken, see apply_account). The worker feeds it the
# prompt on stdin, streams its stream-json output to the portal and maps
# its exit code / result frame to a task outcome.

# qwen's own fatal exit codes: 53 = session turn limit reached, 55 = the
# account's budget/usage limit. 41 is auth; anything else non-zero is a
# crash or an API/network failure - all of those are "error" (retried).
QWEN_EXIT_TURN_LIMIT = 53
QWEN_EXIT_USAGE_LIMIT = 55

# An error text meaning the account's usage limit was reached (mapped to
# "limit", retried at a later git check), whatever the exit code says.
QWEN_LIMIT_RE = re.compile(r"budget|quota|usage limit|rate limit|RESOURCE_EXHAUSTED|\b429\b", re.IGNORECASE)


def qwen_env(run, base, token):
    """The environment for the qwen process, on top of engine_env (per-task
    HOME, the CA bundle for this Node CLI via NODE_EXTRA_CA_CERTS - Node
    ignores SSL_CERT_FILE -, no agent secrets, the git token only when the
    task may push): the git hosts' tokens, for the gh/glab/gt the playbooks
    open pull/merge requests with on tasks that may push, qwen's endpoint
    URL and key where it reads them with --auth-type openai (env, not argv:
    the key must not sit on the command line), and its usage statistics off
    (they default to on)."""
    env = engine_env(run)
    if can_push(run.task) and run.agent.get("gitToken"):
        env["GH_TOKEN"] = run.agent["gitToken"]
        env["GITLAB_TOKEN"] = run.agent["gitToken"]
        env["GITEA_TOKEN"] = run.agent["gitToken"]
        # gt (Gitea's CLI) takes the instance and the token from the
        # environment, like gh/glab with GH_TOKEN/GITLAB_TOKEN.
        env["GITEA_INSTANCE_URL"] = (run.agent.get("gitBaseURL") or "").rstrip("/")
        env["GITEA_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["OPENAI_BASE_URL"] = base
    if token:
        env["OPENAI_API_KEY"] = token
    env["QWEN_USAGE_STATISTICS_ENABLED"] = "false"
    return env


def qwen_argv(run):
    """The headless qwen invocation for one task: --yolo (its sandbox and
    approval prompts stay off: the agent's container is the sandbox, and
    --sandbox is never passed - it would run commands through Docker or
    Podman on the host), stream-json output and the turn limit. The prompt
    goes on stdin (run_process), the workdir is the task's repository
    (run_process's cwd); the endpoint's URL and key go in qwen_env (env, not
    argv: anything in the container can read the command line)."""
    argv = ["qwen", "--yolo", "-o", "stream-json"]
    if run.max_turns is not None:
        argv += ["--max-session-turns", str(run.max_turns)]
    argv += ["--auth-type", "openai"]
    model = (run.agent.get("model") or "").strip()
    if model:
        argv += ["-m", model]
    return argv


def qwen_tool_result_text(block):
    """The text of a tool_result content block (a string; older shapes may
    carry parts)."""
    c = block.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for p in c:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and isinstance(p.get("text"), str):
                parts.append(p["text"])
        return "\n".join(parts)
    if c is None:
        return ""
    return json.dumps(c)[:1500]


def qwen_stream_event(run, entry, answer):
    """Turn one streamed qwen frame into portal events. Returns the latest
    assistant text, which the caller keeps as a fallback for the answer (the
    result frame carries the final one)."""
    kind = entry.get("type")
    if kind == "assistant":
        blocks = (entry.get("message") or {}).get("content")
        if not isinstance(blocks, list):
            return answer
        for b in blocks:
            if not isinstance(b, dict):
                continue
            btype = b.get("type")
            if btype == "text":
                text = b.get("text") or ""
                if text.strip():
                    run.emit("assistant", text)
                    answer = text
            elif btype == "thinking":
                thought = b.get("thinking") or ""
                if thought.strip():
                    run.emit("log", "thinking: " + thought.strip()[:1500])
            elif btype == "tool_use":
                name = b.get("name") or "tool"
                run.emit("action", f"$ {name} {json.dumps(b.get('input') or {})[:300]}")
        return answer
    if kind == "user":
        # Tool results come back as user frames; the prompt echo is skipped
        # (run_task already emitted it).
        blocks = (entry.get("message") or {}).get("content")
        if not isinstance(blocks, list):
            return answer
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                out = qwen_tool_result_text(b)
                if b.get("is_error") and not out.strip():
                    out = "failed"
                if out.strip():
                    run.emit("log", "→ " + out.strip()[:1500])
        return answer
    if kind == "system":
        line = entry.get("subtype") or "system"
        data = entry.get("data")
        if isinstance(data, dict):
            line += ": " + json.dumps(data)[:300]
        elif data:
            line += ": " + str(data)[:300]
        run.emit("log", f"qwen: {line}")
        return answer
    return answer


def qwen_outcome(code, result, err_tail):
    """Map a finished qwen run to (outcome, error): success -> "done" (the
    caller checks the answer is usable), turn limit -> "failed", usage
    limit -> "limit", everything else that broke around the task (crash,
    network, auth) -> "error" (both retried at a later git check)."""
    # Success is decided first: a result frame with is_error false and exit 0
    # is done whatever stderr says - a 429 qwen retried along the way is not
    # a usage limit, and "limit" would drop the answer and re-run the task.
    if result is not None and not result.get("is_error") and code == 0:
        return "done", ""
    msg = ((result or {}).get("error") or {}).get("message") or ""
    if not msg and err_tail.strip():
        msg = err_tail.strip().splitlines()[-1][:300]
    if not msg:
        msg = f"qwen exited {code}"
    low = msg.lower()
    if code == QWEN_EXIT_TURN_LIMIT or "max session turns" in low or "max_session_turns" in low:
        return "failed", msg
    if code == QWEN_EXIT_USAGE_LIMIT or QWEN_LIMIT_RE.search(msg):
        return "limit", msg
    if result is not None:
        if result.get("is_error"):
            return "error", msg
        return "done", ""
    if code == 0:
        return "failed", msg  # no result frame: no usable answer
    return "error", msg


def qwen_usage_note(result):
    """One log line with the run's token usage and turn count, when it has any."""
    usage = (result or {}).get("usage") or {}
    if not usage:
        return ""
    total = usage.get("total_tokens") or 0
    note = f"qwen usage: {total} tokens"
    if usage.get("input_tokens") or usage.get("output_tokens"):
        note += f" ({usage.get('input_tokens', 0)} in / {usage.get('output_tokens', 0)} out)"
    turns = (result or {}).get("num_turns")
    if turns:
        note += f", {turns} turns"
    return note


def qwen_engine(run):
    """Run one task with Qwen Code, headless, in the task's repository.

    Qwen does its own tool loop there (--yolo: the agent's container is the
    sandbox); the worker only builds the prompt, streams qwen's output to
    the portal and maps its result to a task outcome."""
    base = (run.agent.get("apiBase") or "").strip().rstrip("/")
    if not base:
        msg = ("engine 'qwen-code' needs an OpenAI-compatible endpoint: pick an endpoint "
               "account in the agent's settings (Accounts page) or set the agent's API base URL")
        run.emit("error", msg)
        return EngineResult("failed", error=msg)
    token = run.agent.get("apiToken") or run.agent.get("accountToken") or ""
    argv = qwen_argv(run)
    # The endpoint's key is in the env, not on the command line, so this is
    # safe to log (and anything in the container could have read the argv).
    run.emit("log", "running: " + " ".join(argv))
    # The persona and standing task go in the prompt, not in --system-prompt:
    # that flag replaces Qwen's own instructions.
    prompt = (run.system or "").strip() + "\n\n" + run.prompt
    answer, result = "", None

    def on_line(line):
        nonlocal answer, result
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(entry, dict):
            return
        if entry.get("type") == "result":
            result = entry
            text = entry.get("result")
            if isinstance(text, str) and text.strip():
                answer = text
            return
        answer = qwen_stream_event(run, entry, answer) or answer

    code, err_tail = run_process(run, argv, stdin_text=prompt, env=qwen_env(run, base, token), on_line=on_line)
    outcome, error = qwen_outcome(code, result, err_tail)
    note = qwen_usage_note(result)
    if note:
        run.emit("log", note)
    if outcome == "done" and not answer.strip():
        # qwen reported success but streamed no final message: no usable answer.
        return EngineResult("failed", error="qwen finished without a final message")
    return EngineResult(outcome, answer=answer, error=error)


# ---------- Codex CLI engine ----------
#
# Codex runs headless in the task's repository (`codex exec --json`), logged
# in with the Codex account: the auth.json of a ChatGPT login, which the
# manager keeps refreshed and rewrites in /agent/state (apply_account puts
# it on the agent as codexAuth). Without one, the agent's own OpenAI API key
# goes in CODEX_API_KEY. Each task copies the login into its own codex home;
# if codex refreshed it during the task (ChatGPT refresh tokens are single-
# use), the new copy goes back to the manager (codex_report_refresh).

# The most of one command's output that stays in codex's context: a long
# log or a whole file would otherwise be resent with every later request of
# the task.
CODEX_TOOL_OUTPUT_TOKENS = 4000

# Every task's ~/.codex/config.toml: no update check, compaction at
# SESSION_COMPACT_TOKENS, the output cap, no analytics, no unused tools.
CODEX_CONFIG = ("check_for_update_on_startup = false\n"
                f"model_auto_compact_token_limit = {SESSION_COMPACT_TOKENS}\n"
                f"tool_output_token_limit = {CODEX_TOOL_OUTPUT_TOKENS}\n\n"
                "[analytics]\nenabled = false\n\n"
                # Tools a headless task never uses, described on every request.
                "[features]\ngoals = false\nsleep_tool = false\n")

# An error text meaning the plan's usage limit (or the API's rate limit) was
# hit: "limit", retried at a later git check.
CODEX_LIMIT_RE = re.compile(r"usage limit|usage_limit_reached|rate limit|quota|\b429\b|Too Many Requests",
                            re.IGNORECASE)


def codex_env(run):
    """The environment for the codex process, on top of engine_env (per-task
    HOME, no agent secrets, the git token only when the task may push): the
    git hosts' tokens for the gh/glab/gt the playbooks open pull/merge requests
    with (tasks that may push only), and, without a ChatGPT login, the
    agent's own API key in CODEX_API_KEY (env, never argv). Codex reads the
    CA bundle from SSL_CERT_FILE, which engine_env passes on."""
    env = engine_env(run)
    if can_push(run.task) and run.agent.get("gitToken"):
        env["GH_TOKEN"] = run.agent["gitToken"]
        env["GITLAB_TOKEN"] = run.agent["gitToken"]
        env["GITEA_TOKEN"] = run.agent["gitToken"]
        # gt (Gitea's CLI) takes the instance and the token from the
        # environment, like gh/glab with GH_TOKEN/GITLAB_TOKEN.
        env["GITEA_INSTANCE_URL"] = (run.agent.get("gitBaseURL") or "").rstrip("/")
        env["GITEA_CLI_NO_UPDATE_NOTIFIER"] = "1"
    if not run.agent.get("codexAuth"):
        key = run.agent.get("apiToken") or run.agent.get("accountToken") or ""
        if key:
            env["CODEX_API_KEY"] = key
    return env


def codex_write_auth(run):
    """Put the account's auth.json in the task's codex home (the engine user
    owns it: codex rewrites it when it refreshes). It is read again from the
    account file, not taken from the worker's start: the manager rewrites
    that file when it refreshes the login. Returns its path, or None when
    the agent has no ChatGPT login."""
    auth = load_account().get("authJson") or run.agent.get("codexAuth")
    run.codex_auth = auth  # what the task started with (codex_report_refresh)
    if not auth:
        return None
    p = os.path.join(run.engine_home(), ".codex", "auth.json")
    with open(p, "w") as f:
        f.write(auth)
    os.chmod(p, 0o600)
    chown_to_engine(p, recursive=False)
    return p


def codex_report_refresh(run, auth_path):
    """After the run: if codex refreshed the login (the file now differs from
    what the task started with), hand the new one to the manager."""
    if not auth_path:
        return
    try:
        with open(auth_path) as f:
            now = f.read()
    except OSError:
        return
    if now.strip() == (getattr(run, "codex_auth", "") or "").strip():
        return
    try:
        doc = json.loads(now)
    except ValueError:
        return
    if not ((doc.get("tokens") or {}).get("refresh_token")):
        return
    if run.mgr.report_codex_auth(now):
        run.emit("log", "codex refreshed the ChatGPT login; the manager adopted the new tokens")
    else:
        run.emit("log", "codex rewrote its login, but the manager kept the stored one")


def codex_argv(run, last_file, resume_id=None):
    """The headless codex invocation for one task: JSONL events, its sandbox
    and approval prompts off (the agent's container is the sandbox), no git
    repo check (a chat runs in the workspace), the task's directory, the
    model, and the file it writes its final message to. The prompt goes on
    stdin ("-"). There is no turn limit: the task's time limit applies.

    With resume_id, the stored session goes on (`exec resume`, which has no
    -C: the process runs in the task's directory). Session files are kept
    only for tasks with a session name (see session_name): a chat's
    session is --ephemeral."""
    argv = ["codex", "exec"]
    if resume_id:
        argv.append("resume")
    argv += ["--json", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check"]
    if not run.session_name:
        argv.append("--ephemeral")
    if not resume_id:
        argv += ["-C", run.workdir]
    model = (run.agent.get("model") or "").strip()
    if model:
        argv += ["-m", model]
    argv += ["-o", last_file]
    if resume_id:
        argv.append(resume_id)
    return argv + ["-"]


def codex_session_files(codex_home, thread_id):
    """The session (rollout) file codex wrote for thread_id, relative to its
    home; [] when there is none."""
    import glob
    if not re.fullmatch(r"[A-Za-z0-9-]+", thread_id or ""):
        return []
    found = glob.glob(os.path.join(codex_home, "sessions", "**", f"rollout-*-{thread_id}.jsonl"),
                      recursive=True)
    return [os.path.relpath(found[0], codex_home)] if len(found) == 1 else []


def codex_stream_event(run, ev, state):
    """Turn one codex JSONL event into portal events, keeping in state the
    latest agent message, the turn's failure and the usage."""
    kind = ev.get("type")
    if kind == "thread.started":
        state["thread_id"] = str(ev.get("thread_id") or "")
    if kind in ("item.started", "item.completed"):
        item = ev.get("item") or {}
        itype = item.get("type")
        done = kind == "item.completed"
        if itype == "agent_message" and done:
            text = item.get("text") or ""
            if text.strip():
                run.emit("assistant", text)
                state["answer"] = text
        elif itype == "reasoning" and done:
            text = (item.get("text") or "").strip()
            if text:
                run.emit("log", "thinking: " + text[:1500])
        elif itype == "command_execution":
            if not done:
                run.emit("action", "$ " + str(item.get("command") or "")[:300])
            else:
                out = (item.get("aggregated_output") or "").strip()
                code = item.get("exit_code")
                line = f"→ exit {code}" if code not in (None, 0) else "→"
                run.emit("log", (line + " " + out[:1500]).strip() if out else line + " (no output)")
        elif itype == "file_change" and done:
            changes = ", ".join(f"{c.get('kind', 'edit')} {c.get('path', '')}" for c in item.get("changes") or [])
            run.emit("action", "edit: " + (changes or "files")[:300])
        elif itype == "mcp_tool_call" and not done:
            run.emit("action", f"$ {item.get('server', '')}.{item.get('tool', '')}"[:300])
        elif itype == "web_search" and not done:
            run.emit("action", "web search: " + str(item.get("query") or "")[:300])
        elif itype == "todo_list" and done:
            todo = "; ".join(("[x] " if t.get("completed") else "[ ] ") + str(t.get("text") or "")
                             for t in item.get("items") or [])
            if todo:
                run.emit("log", "plan: " + todo[:1500])
        elif itype == "error" and done:
            run.emit("log", "codex: " + str(item.get("message") or "")[:500])
    elif kind == "turn.completed":
        state["completed"] = True
        state["usage"] = ev.get("usage") or {}
    elif kind == "turn.failed":
        state["failed"] = str((ev.get("error") or {}).get("message") or "turn failed")
    elif kind == "error":
        # Reconnect notices and the final error, which turn.failed repeats.
        run.emit("log", "codex: " + str(ev.get("message") or "")[:500])


def codex_outcome(code, state, err_tail):
    """Map codex's exit code and events to (outcome, error): a completed turn
    and exit 0 -> "done" (whatever came before it: a retried request is not
    a failure); the plan's usage limit or the API's rate limit -> "limit";
    anything else (auth, network, a crash) -> "error". Both are retried."""
    if code == 0 and state.get("completed") and not state.get("failed"):
        return "done", ""
    msg = state.get("failed") or ""
    if not msg and err_tail.strip():
        msg = err_tail.strip().splitlines()[-1][:300]
    if not msg:
        msg = f"codex exited with code {code}"
    if CODEX_LIMIT_RE.search(msg):
        return "limit", msg
    return "error", msg


def codex_usage_note(usage):
    """One log line with the run's token usage, when it has any."""
    if not usage:
        return ""
    note = f"codex usage: {usage.get('input_tokens', 0)} in"
    if usage.get("cached_input_tokens"):
        note += f" ({usage['cached_input_tokens']} cached)"
    note += f" / {usage.get('output_tokens', 0)} out"
    if usage.get("reasoning_output_tokens"):
        note += f" ({usage['reasoning_output_tokens']} reasoning)"
    return note


def codex_engine(run):
    """Run one task with Codex CLI, headless, in the task's repository.

    Codex does its own tool loop there (no sandbox or approvals: the agent's
    container is the sandbox); the worker builds the prompt, streams codex's
    events to the portal and maps the turn's end to a task outcome."""
    run.agent = apply_account(run.agent, load_account())
    if not (run.agent.get("codexAuth") or run.agent.get("apiToken") or run.agent.get("accountToken")):
        msg = ("engine 'codex' needs a login: pick a Codex account (ChatGPT login) in the agent's "
               "settings (Accounts page) or set the agent's own OpenAI API key")
        run.emit("error", msg)
        return EngineResult("failed", error=msg)
    auth_path = codex_write_auth(run)
    codex_home = os.path.join(run.engine_home(), ".codex")
    resume_id = session_restore(run, codex_home) if run.session else None
    last_file = os.path.join(run.engine_home(), "last-message.md")
    argv = codex_argv(run, last_file, resume_id)
    run.emit("log", "running: " + " ".join(argv))
    # The persona and standing task go in the prompt: codex keeps its own
    # instructions (there is no flag to add to them without replacing them).
    # A resumed session has them already.
    prompt = run.prompt if resume_id else (run.system or "").strip() + "\n\n" + run.prompt
    state = {"answer": "", "completed": False, "failed": "", "usage": {}, "thread_id": ""}

    def on_line(line):
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            return
        if isinstance(ev, dict):
            codex_stream_event(run, ev, state)

    try:
        code, err_tail = run_process(run, argv, stdin_text=prompt, env=codex_env(run), on_line=on_line)
    finally:
        codex_report_refresh(run, auth_path)
    outcome, error = codex_outcome(code, state, err_tail)
    if run.session_name and state["thread_id"] and outcome != "error":
        files = codex_session_files(codex_home, state["thread_id"])
        if files:
            session_store(run, "codex", state["thread_id"], codex_home, files)
        else:
            run.emit("log", f"could not keep the codex session: no single rollout for {state['thread_id']!r}")
    note = codex_usage_note(state["usage"])
    if note:
        run.emit("log", note)
    answer = state["answer"]
    try:
        with open(last_file) as f:
            answer = f.read() or answer  # -o: codex's final message
    except OSError:
        pass
    if outcome == "done" and not answer.strip():
        return EngineResult("failed", error="codex finished without a final message")
    return EngineResult(outcome, answer=answer, error=error)


ENGINES = {"doppio": doppio_engine, "vibe": vibe_engine, "qwen-code": qwen_engine, "codex": codex_engine}


def task_workdir(t, agent=None):
    """The task's repository directory (see prepare_task), or the workspace."""
    if t.get("source") and task_trigger(t):
        try:
            repo = parse_source(t["source"])[1]
            d = repo_path(agent or {}, repo)
            if os.path.isdir(d):
                return d
        except Exception:
            pass
    return WS


SKILL_DIRS = {
    "codex": ".agents/skills",
    "qwen-code": ".qwen/skills",
    "vibe": "skills",
    "doppio": "skills",
}


def matches_skill_repo(repo, pattern):
    parts = pattern.lower().split("/")
    return (
        len(repo) == len(parts)
        and not any(char in pattern for char in "[]\\")
        and all(fnmatch.fnmatchcase(part.lower(), glob) for part, glob in zip(repo, parts))
    )


def matching_skills(skills, task):
    trigger = task_trigger(task) or "portal"
    source = task.get("source")
    repo = parse_source(source)[1].split("/") if source else []
    for skill in skills:
        triggers, repos = skill.get("triggers"), skill.get("repos")
        if triggers and trigger not in triggers:
            continue
        if repos and not any(matches_skill_repo(repo, pattern) for pattern in repos):
            continue
        yield skill


def prepare_skills(run, home, engine):
    try:
        skills = list(matching_skills(run.mgr.skills(), run.task))
    except Exception:
        run.emit("log", "Warning: could not fetch skills; running without skills")
        return
    if not skills:
        run.emit("log", "Skills: none")
        return

    root = os.path.join(home, SKILL_DIRS[engine])
    files, descriptions = {}, []
    for skill in skills:
        name = skill["name"]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ValueError("invalid skill name")
        for relative, content in skill["files"].items():
            if any(part in ("", ".", "..") for part in relative.split("/")):
                raise ValueError("invalid skill file path")
            path = os.path.join(root, name, relative)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "x", encoding="utf-8") as f:
                f.write(content)
            os.chmod(path, 0o444)
            files[path] = content
        entry = os.path.join(root, name, "SKILL.md")
        descriptions.append(f"- {name}: {skill['description']} ({entry})")
    run.skill_dir = root
    if engine == "doppio":
        run.skill_files = files
        run.prompt += "\n\nAvailable skills (use read_file for the full instructions):\n"
        run.prompt += "\n".join(descriptions)
    run.emit("log", "Skills: " + ", ".join(f"{s['name']} ({s['hash'][:8]})" for s in skills))


def run_task(mgr, agent, system, t):
    """Run one task with the agent's engine, then post its answer on the
    git item it came from. Returns the outcome: "done", "failed", "error",
    "limit" (see RETRIED_OUTCOMES) or "skipped" (the item was merged or
    closed before the agent acted on it)."""
    if agent.get("engine") == "codex":
        agent = apply_account(agent, load_account())
    tid = t["id"]
    mgr.emit("status", f"running task: {t['title']}", task_id=tid)
    engine_name = agent.get("engine") or "doppio"
    engine = ENGINES.get(engine_name)
    if engine is None:
        msg = f"engine {engine_name!r} is not available in this worker"
        mgr.emit("error", msg, task_id=tid)
        mgr.finish(tid, "failed", error=msg)
        return "failed"
    prompt = t["input"]
    session, setup, setup_parts = None, "", None
    if t.get("source") and task_trigger(t):
        why = item_closed(agent, t)
        if why:
            return skip_closed(mgr, t, why)
        try:
            prompt = prepare_task(agent, t) + "\n\n" + prompt
        except Exception as e:
            mgr.emit("error", f"could not prepare the workspace: {type(e).__name__}: {e}", task_id=tid)
            mgr.finish(tid, "failed", error=f"workspace preparation failed: {e}")
            return "error"
        if engine_name in SESSION_ENGINES and t.get("_session"):
            setup_parts = dict(engine=engine_name, system=system, guidance=t.get("_guidance", True),
                               skills=skills_digest(mgr, t),
                               model=f"{agent.get('model', '')}@{agent.get('accountId', '')}")
            setup = session_setup(digest=t.get("_guidance_digest", ""), **setup_parts)
            try:
                prune_sessions()
                session = session_lookup(engine_name, t["_session"], setup)
            except OSError as e:
                mgr.emit("log", f"could not read the stored sessions: {e}", task_id=tid)
            if session:
                # The session already holds the persona, the guidance and
                # the work so far: send only what this task adds.
                prompt = RESUME_NOTE + "\n\n" + t["_resume_context"] + "\n\n" + t["input"]
                mgr.emit("log", f"resuming the {engine_name} session {t['_session']}", task_id=tid)
    elif not t.get("source"):
        prompt = CHAT_PLAYBOOK + "\n\nThe message:\n" + prompt
    mgr.emit("user", prompt, task_id=tid)
    assigned = t.get("kind") == "assigned" and t.get("source")
    if assigned:
        report_status(mgr, agent, t, "in-progress")
    run = TaskRun(mgr, agent, system, t, prompt, task_workdir(t, agent))
    if engine_name in SESSION_ENGINES:
        run.session_name, run.session = t.get("_session"), session
        run.session_setup = setup if t.get("_session") else ""
        # Stored with the guidance as the run left it (session_store): the
        # agent's own edits to it on its branch do not cost the next round
        # its session.
        run.session_setup_parts, run.session_repo = setup_parts, t.get("_repo_dir")
    # A CLI engine logs in with the shared account, not with the agent's own
    # API token: without one it cannot authenticate at all. Engines that are
    # not built in (the tests register their own) are exempt.
    builtin = ENGINES.get(engine_name) in (doppio_engine, vibe_engine, qwen_engine, codex_engine)
    if engine_name != "doppio" and builtin \
            and not (agent.get("accountToken") or agent.get("apiToken") or agent.get("codexAuth")):
        msg = (f"engine {engine_name!r} needs a login: pick an account in the agent's settings "
               "(Accounts page) or set the agent's own API token")
        mgr.emit("error", msg, task_id=tid)
        mgr.finish(tid, "failed", error=msg)
        return "failed"
    try:
        run.engine_home()
        res = engine(run)
    except TaskTimeout as e:
        res = EngineResult("error", error=str(e))
    except Exception as e:
        res = EngineResult("error", error=f"{type(e).__name__}: {e}")
    finally:
        cleanup_engine_home(run)  # credentials included: no token outlives its task
    try:
        session_after_run(run, res.outcome)
    except OSError as e:
        mgr.emit("log", f"could not drop the session: {e}", task_id=tid)
    if res.outcome != "done":
        mgr.emit("error", res.error or f"task {res.outcome}", task_id=tid)
        mgr.finish(tid, "failed", error=res.error or res.outcome)
        if assigned and res.outcome not in RETRIED_OUTCOMES:
            report_status(mgr, agent, t, "blocked")
        return res.outcome
    answer, status = split_status(res.answer) if assigned else (res.answer, "")
    if t.get("source") and task_trigger(t):
        # Closed while the engine worked: keep the answer here, post nothing.
        why = item_closed(agent, t)
        if why:
            return skip_closed(mgr, t, why, output=res.answer)
    if t.get("source"):
        if res.answer.strip():
            try:
                if t.get("kind") == "review":
                    event = post_review(agent, t["source"], res.answer)
                    mgr.emit("action", f"posted review ({event.lower().replace('_', ' ')}) on {t['source']}", task_id=tid)
                else:
                    post_comment(agent, t["source"], answer)
                    mgr.emit("action", f"posted reply on {t['source']}", task_id=tid)
            except Exception as e:
                mgr.emit("error", f"could not post reply on {t['source']}: {e}", task_id=tid)
        else:
            mgr.emit("error", f"empty answer; nothing posted on {t['source']}", task_id=tid)
    if assigned:
        report_status(mgr, agent, t, status)
    mgr.finish(tid, "done", output=res.answer)
    return "done"


MAX_TASK_ATTEMPTS = 3


def after_git_task(mgr, state, state_path, t, outcome, agent=None):
    """Retry policy for tasks created from git activity. A task that broke
    because of the model API, the network, the workspace or a usage limit
    ("error", "limit") is
    forgotten so the next git check creates it again, up to
    MAX_TASK_ATTEMPTS attempts; restarting the agent grants another round
    (see reset_given_up). Tasks that ran and failed are not retried."""
    src = t.get("source")
    if not src:
        return
    retries = state.setdefault("retries", {})
    if outcome not in RETRIED_OUTCOMES:
        if retries.pop(src, None) is not None:
            save_state(state_path, state)
        return
    n = retries.get(src, 0) + 1
    retries[src] = n
    if n < MAX_TASK_ATTEMPTS:
        state["handled"] = [h for h in state.get("handled", []) if h != src]
        mgr.emit("log", f"will retry {src} at the next git check (attempt {n + 1} of {MAX_TASK_ATTEMPTS})",
                 task_id=t["id"])
    else:
        mgr.emit("error", f"giving up on {src} after {n} attempts; restart the agent to try again",
                 task_id=t["id"])
        if agent and t.get("kind") == "assigned":
            report_status(mgr, agent, t, "blocked")
    save_state(state_path, state)


def reset_given_up(state):
    """On startup, give work abandoned after MAX_TASK_ATTEMPTS another round:
    a restart usually follows fixing what broke (a token, the model URL).
    Returns the refs that will be retried."""
    retries = state.get("retries", {})
    again = [ref for ref, n in retries.items() if n >= MAX_TASK_ATTEMPTS]
    for ref in again:
        retries[ref] = 0
    state["handled"] = [h for h in state.get("handled", []) if h not in again]
    return again


def main():
    setup_extra_ca()
    with open(CFG_PATH) as f:
        cfg = json.load(f)
    agent = apply_account(cfg["agent"], load_account())
    mgr = Manager(cfg)
    os.makedirs(WS, exist_ok=True)
    # The engine user works here: it may create scratch and caches, but must
    # not read the root-owned files (strictly not recursive, see
    # chown_to_engine). Older workspaces already have its caches. The
    # workspace itself is root's, sticky and open to all: the engine creates
    # what it needs, but cannot rename or remove what is root's (the session
    # store, the worker's state, vibe-runs), say to swap the store for a
    # directory root later hands over to it.
    workspace_sticky()
    # The engine's build caches live under the workspace. vibe-runs stays
    # root's (its prompts too): only each run's export dir is handed over.
    cache = os.path.join(WS, ".cache")
    if os.path.isdir(cache):
        chown_to_engine(cache)
    # A worker killed mid-task leaves per-task engine homes - credentials
    # included - behind: start from none.
    shutil.rmtree(ENGINE_HOME_ROOT, ignore_errors=True)
    os.makedirs(ENGINE_HOME_ROOT, exist_ok=True)
    state_path = os.path.join(WS, "worker-state.json")
    state = {}
    if os.path.exists(state_path):
        with open(state_path) as f:
            state = json.load(f)
    repos = ", ".join(normalize_repo(r) for r in (agent.get("gitRepos") or [])) or "(none configured)"
    system = agent["persona"] + "\n\nStanding task: " + (agent.get("task") or "")
    setup_git(agent)
    engine = agent.get("engine") or "doppio"
    via = f"{agent['provider']}/{agent['model']}" + ("" if engine == "doppio" else f" via {engine}")
    log("worker starting:", agent["name"], f"({via})")
    mgr.emit("status", f"worker started: {agent['name']} ({via})")
    try:
        gone = prune_sessions()  # kills the engine user's processes first
        if gone:
            mgr.emit("log", f"deleted {len(gone)} session(s) unused for {SESSION_KEEP_DAYS} days")
    except OSError as e:
        mgr.emit("error", f"could not prune the stored sessions: {e}")
    again = reset_given_up(state)
    if again:
        save_state(state_path, state)
        mgr.emit("log", f"retrying work given up before the restart: {', '.join(again)}")
    last_git = 0.0
    poll_every = agent.get("pollSeconds", 1800)
    while True:
        try:
            t = mgr.next_task()
            if t:
                after_git_task(mgr, state, state_path, t, run_task(mgr, agent, system, t), agent)
            if time.time() - last_git >= poll_every:
                last_git = time.time()
                poll_git(mgr, agent, state, state_path)
        except Exception as e:
            mgr.emit("error", f"loop error: {type(e).__name__}: {e}")
            time.sleep(10)
            continue
        # Wake up in time for the next git check, so it starts when the
        # portal's countdown runs out rather than up to TASK_POLL_SECONDS late.
        time.sleep(max(0.2, min(TASK_POLL_SECONDS, last_git + poll_every - time.time())))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("fatal:", e)
        sys.exit(1)
