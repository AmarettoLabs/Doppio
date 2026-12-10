"""Tests for the agent worker. Run: python -m unittest discover -s deploy/agent"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import urllib.parse

WS_DIR = tempfile.mkdtemp(prefix="doppio-ws-")
# git stash/commit need an identity (the worker sets one up in the container).
for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@t"),
             ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@t")):
    os.environ.setdefault(k, v)
os.environ["AGENT_WORKSPACE"] = WS_DIR
os.environ["AGENT_MIRRORS"] = os.path.join(WS_DIR, "mirrors")
sys.path.insert(0, os.path.dirname(__file__))
import agent_worker as w  # noqa: E402

# Engine HOMEs stay in the throwaway workspace, like everything else.
w.ENGINE_HOME_ROOT = os.path.join(WS_DIR, "engine-home")
# run_task looks up whether a task's item is still open: tests that don't care
# see every item open (and make no request). ClosedItemTest uses the real one.
REAL_ITEM_CLOSED = w.item_closed
w.item_closed = lambda agent, t: ""

API = "https://api.github.com"
REPO = "o/r"


def agent(**kw):
    a = {"gitProvider": "github", "gitLogin": "bot", "ownerLogin": "boss", "gitToken": "t",
         "gitRepos": [REPO], "pollSeconds": 60}
    a.update(kw)
    return a


class FakeGitHub:
    """Answers gh_req from a {url-regex: response} table; records calls."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, agent, method, url, body=None):
        self.calls.append((method, url, body))
        path = url.replace(API, "")
        for pat, resp in self.routes.items():
            if re.fullmatch(pat, path):
                return resp(path) if callable(resp) else resp
        if "page=" in path:
            return []
        raise AssertionError(f"unexpected request {method} {url}")


def search_route(results):
    """Route /search/issues to results[(qualifier, kind_q)]."""
    def resp(path):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)["q"][0]
        m = re.match(r"repo:\S+ (\w+):\S+ (is:\S+)", q)
        return {"items": [dict(i) for i in results.get((m.group(1), m.group(2)), [])]}
    return resp


class Patched(unittest.TestCase):
    def use(self, routes):
        fake = FakeGitHub(routes)
        orig = w.gh_req
        w.gh_req = fake
        self.addCleanup(setattr, w, "gh_req", orig)
        return fake


class MgrStub:
    def __init__(self):
        self.events, self.tasks = [], []

    def emit(self, type_, content, task_id=None):
        self.events.append((type_, content))

    def create_task(self, kind, title, inp, source=""):
        self.tasks.append({"kind": kind, "title": title, "input": inp, "source": source})


ISSUE = {"number": 7, "state": "open", "title": "Add CI", "body": "please", "html_url": "u7",
         "updated_at": "2026-11-05T10:00:00Z", "created_at": "2026-11-05T09:00:00Z", "user": {"login": "boss"}}
PR = {"number": 8, "state": "open", "title": "Fix", "body": "", "html_url": "u8", "pull_request": {},
      "updated_at": "2026-11-05T10:00:00Z", "created_at": "2026-11-05T09:00:00Z", "user": {"login": "boss"},
      "head": {"sha": "abcdef1234567890", "ref": "fix"}}


class FindItemsTest(Patched):
    def test_only_enabled_triggers_are_searched(self):
        fake = self.use({
            r"/search/issues\?.*": search_route({("assignee", "is:issue"): [ISSUE]}),
            r"/repos/o/r/pulls\?.*": [],
        })
        items = w.find_git_items(agent(triggers=["assigned_issues"]))
        self.assertEqual([(i["number"], i["_trigger"]) for i in items], [(7, "assigned_issues")])
        queries = [urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get("q", [""])[0] for _, u, _ in fake.calls]
        self.assertEqual(queries, ["repo:o/r assignee:bot is:issue"])  # no other searches, no PR listing

    def test_pr_listing_splits_review_and_assignment(self):
        pr = dict(PR, requested_reviewers=[{"login": "bot"}], assignees=[{"login": "bot"}])
        self.use({r"/search/issues\?.*": search_route({}), r"/repos/o/r/pulls\?.*": [pr]})
        items = w.find_git_items(agent(triggers=["review_requests", "assigned_prs"]))
        self.assertEqual(sorted(i["_trigger"] for i in items), ["assigned_prs", "review_requests"])

    def test_review_request_keeps_the_head_sha_from_the_pr_listing(self):
        found = dict(PR)
        del found["head"]  # search results have no head
        listed = dict(PR, requested_reviewers=[{"login": "bot"}], assignees=[])
        self.use({r"/search/issues\?.*": search_route({("reviewer", "is:pull-request"): [found]}),
                  r"/repos/o/r/pulls\?.*": [listed]})
        items = w.find_git_items(agent(triggers=["review_requests"]))
        self.assertEqual(len(items), 1)
        self.assertEqual(w.work_ref(agent(), items[0]), "github:o/r#pull_requests:8@abcdef123456")

    def test_unset_triggers_mean_all(self):
        self.assertEqual(w.agent_triggers(agent()), set(w.TRIGGERS))


def events(*evs):
    return lambda path: list(evs) if "page=1" in path else []


class OwnerGateTest(Patched):
    def it(self, base, trigger):
        return dict(base, _repo=REPO, _kind="pull_requests" if "pull_request" in base else "issues", _trigger=trigger)

    def test_assignment_by_owner_only(self):
        # Real GitHub shape: actor is the assignee, assigner is who assigned.
        assigned = lambda who: {"event": "assigned", "assignee": {"login": "bot"},
                                "actor": {"login": "bot"}, "assigner": {"login": who}}
        self.use({r"/repos/o/r/issues/7/events.*": events(assigned("peer"), assigned("Boss"))})
        self.assertEqual(w.owner_requested(agent(), self.it(ISSUE, "assigned_issues")), (True, ""))
        self.use({r"/repos/o/r/issues/7/events.*": events(assigned("boss"), assigned("peer"))})
        ok, why = w.owner_requested(agent(), self.it(ISSUE, "assigned_issues"))
        self.assertFalse(ok)
        self.assertIn("assigned by peer", why)

    def test_review_request_by_owner(self):
        req = lambda who: {"event": "review_requested", "requested_reviewer": {"login": "bot"},
                           "actor": {"login": who}, "review_requester": {"login": who}}
        self.use({r"/repos/o/r/issues/8/events.*": events(req("peer"))})
        ok, why = w.owner_requested(agent(), self.it(PR, "review_requests"))
        self.assertFalse(ok)
        self.assertIn("review requested by peer", why)
        self.use({r"/repos/o/r/issues/8/events.*": events(req("boss"))})
        self.assertTrue(w.owner_requested(agent(), self.it(PR, "review_requests"))[0])

    def test_mentions_must_be_written_by_owner(self):
        comment = lambda who, body, ts="2026-11-05T09:30:00Z": {"user": {"login": who}, "body": body, "created_at": ts}
        issue = dict(ISSUE, body="no mention here")
        self.use({r"/repos/o/r/issues/7/comments.*": events(comment("peer", "@bot do it"))})
        self.assertFalse(w.owner_requested(agent(), self.it(issue, "mentions"), since="2026-11-01")[0])
        self.use({r"/repos/o/r/issues/7/comments.*": events(comment("boss", "hey @bot?"))})
        self.assertTrue(w.owner_requested(agent(), self.it(issue, "mentions"), since="2026-11-01")[0])
        # older than the baseline: not a new request
        self.assertFalse(w.owner_requested(agent(), self.it(issue, "mentions"), since="2026-11-06")[0])
        # "@botany" is not a mention of @bot
        self.use({r"/repos/o/r/issues/7/comments.*": events(comment("boss", "see @botany"))})
        self.assertFalse(w.owner_requested(agent(), self.it(issue, "mentions"), since="2026-11-01")[0])

    def test_no_owner_accepts_nothing(self):
        self.assertEqual(w.owner_requested(agent(ownerLogin=""), self.it(ISSUE, "assigned_issues")),
                         (False, "the agent has no owner set"))


class CheckItemsTest(Patched):
    def test_owner_work_becomes_task_and_others_are_logged_once(self):
        mine = dict(ISSUE)
        theirs = dict(ISSUE, number=9, title="Other")
        assigned = lambda who: {"event": "assigned", "assignee": {"login": "bot"},
                                "actor": {"login": "bot"}, "assigner": {"login": who}}
        self.use({
            r"/search/issues\?.*": search_route({("assignee", "is:issue"): [mine, theirs]}),
            r"/repos/o/r/issues/7/events.*": events(assigned("boss")),
            r"/repos/o/r/issues/9/events.*": events(assigned("peer")),
            r"/repos/o/r/issues/\d+/comments.*": [],
        })
        mgr, state = MgrStub(), {"baseline": "2026-11-01T00:00:00Z"}
        path = os.path.join(WS_DIR, "state.json")
        a = agent(triggers=["assigned_issues"])
        w.check_git_items(mgr, a, state, path, "now")
        w.check_git_items(mgr, a, state, path, "now")  # second pass: nothing new
        self.assertEqual([(t["kind"], t["source"]) for t in mgr.tasks],
                         [("assigned", "github:o/r#issues:7@assigned")])
        self.assertIn("2026-11-01", state["baseline"])
        ignored = [c for t, c in mgr.events if t == "log" and c.startswith("ignoring")]
        self.assertEqual(len(ignored), 1)
        self.assertIn("#issues:9", ignored[0])

    def mention_pass(self, state, comments):
        self.use({
            r"/search/issues\?.*": search_route({("mentions", "is:issue"): [dict(ISSUE, body="")]}),
            r"/repos/o/r/issues/7/comments.*": events(*comments),
        })
        mgr = MgrStub()
        w.check_git_items(mgr, agent(triggers=["mentions"]), state, os.path.join(WS_DIR, "m.json"), "now")
        return [t["source"] for t in mgr.tasks]

    def test_each_new_owner_mention_is_new_work(self):
        c = lambda ts, body="@bot look": {"user": {"login": "boss"}, "body": body, "created_at": ts}
        state = {"baseline": "2026-11-01T00:00:00Z", "mentions_keyed_by_time": True}
        first = [c("2026-11-05T09:30:00Z")]
        self.assertEqual(self.mention_pass(state, first), ["github:o/r#issues:7@2026-11-05T09:30:00Z"])
        self.assertEqual(self.mention_pass(state, first), [])  # same mention: nothing new
        # A comment without a mention isn't a new request; a new mention is.
        self.assertEqual(self.mention_pass(state, first + [c("2026-11-05T10:00:00Z", "thanks")]), [])
        self.assertEqual(self.mention_pass(state, first + [c("2026-11-05T11:00:00Z")]),
                         ["github:o/r#issues:7@2026-11-05T11:00:00Z"])

    def test_mentions_handled_before_the_upgrade_are_not_redone(self):
        c = lambda ts: {"user": {"login": "boss"}, "body": "@bot look", "created_at": ts}
        state = {"baseline": "2026-11-01T00:00:00Z", "handled": ["github:o/r#issues:7"]}
        self.assertEqual(self.mention_pass(state, [c("2026-11-05T09:30:00Z")]), [])
        self.assertTrue(state["mentions_keyed_by_time"])
        self.assertEqual(self.mention_pass(state, [c("2026-11-05T09:30:00Z"), c("2026-11-05T12:00:00Z")]),
                         ["github:o/r#issues:7@2026-11-05T12:00:00Z"])

    def mention_on_assigned_pr_pass(self, state, assigner, comments):
        pr = dict(PR, body="", assignees=[{"login": "bot"}], requested_reviewers=[])
        self.use({
            r"/search/issues\?.*": search_route({("mentions", "is:pull-request"): [pr]}),
            r"/repos/o/r/pulls\?.*": [pr],
            r"/repos/o/r/issues/8/events.*": events({"event": "assigned", "assignee": {"login": "bot"},
                                                     "actor": {"login": "bot"}, "assigner": {"login": assigner}}),
            r"/repos/o/r/issues/8/comments.*": events(*comments),
            r"/repos/o/r/pulls/8/(reviews|comments).*": [],
        })
        mgr = MgrStub()
        w.check_git_items(mgr, agent(), state, os.path.join(WS_DIR, "a.json"), "now")
        return [(t["kind"], t["source"]) for t in mgr.tasks]

    def test_owner_mention_on_assigned_pr_is_assigned_work(self):
        # The mention and the assignment share the owner's comment as key:
        # the assigned task (which may change code) must win.
        c = lambda ts: {"user": {"login": "boss"}, "body": "@bot please fix the review", "created_at": ts}
        state = {"baseline": "2026-11-01T00:00:00Z", "mentions_keyed_by_time": True}
        first = [c("2026-11-05T11:00:00Z")]
        self.assertEqual(self.mention_on_assigned_pr_pass(state, "boss", first),
                         [("assigned", "github:o/r#pull_requests:8@2026-11-05T11:00:00Z")])
        self.assertEqual(self.mention_on_assigned_pr_pass(state, "boss", first), [])
        # A later mention is new feedback: assigned work again, never a mention task.
        self.assertEqual(self.mention_on_assigned_pr_pass(state, "boss", first + [c("2026-11-05T12:00:00Z")]),
                         [("assigned", "github:o/r#pull_requests:8@2026-11-05T12:00:00Z")])

    def test_owner_mention_on_pr_assigned_by_someone_else_is_answered(self):
        c = {"user": {"login": "boss"}, "body": "@bot what do you think?", "created_at": "2026-11-05T11:00:00Z"}
        state = {"baseline": "2026-11-01T00:00:00Z", "mentions_keyed_by_time": True}
        self.assertEqual(self.mention_on_assigned_pr_pass(state, "peer", [c]),
                         [("mention", "github:o/r#pull_requests:8@2026-11-05T11:00:00Z")])

    def test_new_owner_feedback_on_assigned_work_is_new_work(self):
        it = dict(ISSUE, _repo=REPO, _kind="issues", _trigger="assigned_issues")
        self.use({r"/repos/o/r/issues/7/comments.*": events(
            {"user": {"login": "boss"}, "body": "answer", "created_at": "2026-11-05T11:00:00Z"},
            {"user": {"login": "bot"}, "body": "question", "created_at": "2026-11-05T12:00:00Z"})})
        self.assertEqual(w.work_ref(agent(), it), "github:o/r#issues:7@2026-11-05T11:00:00Z")

    def test_review_refs_are_keyed_by_head_sha(self):
        it = dict(PR, _repo=REPO, _kind="pull_requests", _trigger="review_requests")
        self.assertEqual(w.work_ref(agent(), it), "github:o/r#pull_requests:8@abcdef123456")


class ParseToolCallTest(unittest.TestCase):
    def test_closed_and_unclosed_fences(self):
        call = ("shell", {"tool": "shell", "command": "ls"})
        self.assertEqual(w.parse_tool_call('```json\n{"tool":"shell","command":"ls"}\n```'), call)
        # Some models stop right before the closing fence.
        self.assertEqual(w.parse_tool_call('```json\n{"tool":"shell","command":"ls"}'), call)

    def test_braces_in_the_command_and_several_calls(self):
        name, args = w.parse_tool_call('```json\n{"tool":"shell","command":"awk \'{print $1}\' f"}\n```')
        self.assertEqual(args["command"], "awk '{print $1}' f")
        # Several calls glued together: the first one wins.
        self.assertEqual(w.parse_tool_call('```json\n{"tool":"a"}\n``````json\n{"tool":"b"}\n```')[0], "a")

    def test_bare_call_without_fence(self):
        text = 'let me use shell to view specific ranges.json\n{"tool":"shell","command":"sed -n \'1,5p\' a.go"}\n```'
        self.assertEqual(w.parse_tool_call(text), ("shell", {"tool": "shell", "command": "sed -n '1,5p' a.go"}))

    def test_invalid_and_plain_answers(self):
        self.assertEqual(w.parse_tool_call('```json\n{broken\n```')[0], "__invalid__")
        self.assertEqual(w.parse_tool_call('```json\n{"no":"tool"}\n```')[0], "__invalid__")
        self.assertIsNone(w.parse_tool_call("The PR looks good."))


class LlmCallTest(unittest.TestCase):
    """llm_call against recorded provider responses, both formats."""

    def setUp(self):
        self.orig = w.http_json
        self.addCleanup(setattr, w, "http_json", self.orig)
        self.bodies = []

    def fake(self, replies, provider="mistral", **cfg):
        a = agent(provider=provider, model="m", apiToken="k", **cfg)

        def http(method, url, headers, body=None, timeout=30):
            self.bodies.append((url, body))
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        w.http_json = http
        return a

    def run_loop(self, a, system="sys", prompt="hi"):
        return w.doppio_engine(w.TaskRun(RunTaskMgr(), a, system, {"id": "t"}, prompt, WS_DIR))

    # ---- native: OpenAI-compatible ----

    def msg(self, content=None, tool_calls=None, finish=None):
        m = {"content": content}
        if tool_calls is not None:
            m["tool_calls"] = tool_calls
        return {"choices": [{"message": m, "finish_reason": finish}]}

    def call(self, cid, name, args):
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    def test_native_single_call_then_answer(self):
        a = self.fake([self.msg(tool_calls=[self.call("c1", "shell", {"command": "echo hi"})]),
                       self.msg(content="all done")])
        res = self.run_loop(a)
        self.assertEqual((res.outcome, res.answer), ("done", "all done"))
        # tools were declared, the call round-trips, the result comes back as a tool message
        first, second = self.bodies
        self.assertEqual(first[1]["tools"][0]["function"]["name"], "shell")
        self.assertEqual(first[1]["messages"][0]["role"], "system")
        assistant = second[1]["messages"][-2]
        tool = second[1]["messages"][-1]
        self.assertEqual((assistant["role"], assistant["tool_calls"][0]["id"]), ("assistant", "c1"))
        self.assertEqual((tool["role"], tool["tool_call_id"], tool["content"]), ("tool", "c1", "exit=0\nhi"))

    def test_native_several_calls_in_one_reply(self):
        a = self.fake([self.msg(tool_calls=[self.call("c1", "shell", {"command": "echo one"}),
                                            self.call("c2", "shell", {"command": "echo two"})]),
                       self.msg(content="done")])
        res = self.run_loop(a)
        self.assertEqual(res.outcome, "done")
        tool_msgs = [m for m in self.bodies[1][1]["messages"] if m["role"] == "tool"]
        self.assertEqual([(m["tool_call_id"], m["content"]) for m in tool_msgs],
                         [("c1", "exit=0\none"), ("c2", "exit=0\ntwo")])

    def test_native_empty_reply_is_not_the_answer(self):
        a = self.fake([self.msg(content=""), self.msg(content="here it is")])
        res = self.run_loop(a)
        self.assertEqual((res.outcome, res.answer), ("done", "here it is"))
        # the empty assistant reply is kept as a placeholder, never sent empty
        self.assertEqual(self.bodies[1][1]["messages"][-2]["content"], "(empty reply)")

    def test_native_server_without_tool_support_falls_back_to_text(self):
        for err in (
            "HTTP 400 from https://x/v1/chat/completions: 'tools' is not supported",
            "HTTP 422 from https://x/v1/chat/completions: Unrecognized request argument: tools",
            "HTTP 400 from https://x/v1/messages: extra_forbidden: tools",
            "HTTP 400: 'tool_choice' is not supported by this model",
        ):
            with self.subTest(err=err):
                self.bodies = []
                a = self.fake([RuntimeError(err),
                               self.msg(content='```json\n{"tool":"shell","command":"echo hi"}\n```'),
                               self.msg(content="done")])
                res = self.run_loop(a)
                self.assertEqual((res.outcome, res.answer), ("done", "done"))
                self.assertNotIn("tools", self.bodies[1][1])  # fell back to the text format
                self.assertIn("```json", self.bodies[1][1]["messages"][0]["content"])  # text spec

    def test_conversation_bugs_do_not_switch_to_text(self):
        # A 400 about the messages, not the tools parameter: switching cannot
        # fix it, and the next request would fail more confusingly.
        for err in (
            "HTTP 400 from https://x/v1/chat/completions: Assistant message must have either content or tool_calls",
            "HTTP 400 from https://x/v1/messages: tool_result block(s) provided when previous message has no tool_use",
            "HTTP 400: Unexpected role 'user' after role 'tool'",
            "HTTP 500 from https://x/v1/chat/completions: tools is not supported",
        ):
            with self.subTest(err=err):
                self.bodies = []
                a = self.fake([RuntimeError(err)])
                with self.assertRaises(RuntimeError):
                    self.run_loop(a)
                self.assertIn("tools", self.bodies[0][1])  # still declared, no fallback

    def test_no_fallback_after_the_first_request(self):
        # Once native turns are in the history, a tools error is a server
        # hiccup, not a missing feature: retry later, do not switch format.
        a = self.fake([self.msg(tool_calls=[self.call("c1", "shell", {"command": "echo hi"})]),
                       RuntimeError("HTTP 400 from https://x/v1/chat/completions: 'tools' is not supported")])
        with self.assertRaises(w.NoToolSupport):
            self.run_loop(a)  # run_task turns this into an "error" to retry later
        self.assertIn("tools", self.bodies[1][1])  # no switch: tools still declared

    # ---- native: Anthropic ----

    def anthropic(self, blocks, stop=None):
        return {"content": blocks, "stop_reason": stop}

    def test_native_anthropic_tool_use_and_result(self):
        a = self.fake([self.anthropic([{"type": "text", "text": "checking"},
                                      {"type": "tool_use", "id": "tu1", "name": "shell", "input": {"command": "echo hi"}}]),
                       self.anthropic([{"type": "text", "text": "all good"}])], provider="anthropic")
        res = self.run_loop(a)
        self.assertEqual((res.outcome, res.answer), ("done", "all good"))
        url, body = self.bodies[0]
        self.assertTrue(url.endswith("/v1/messages"))
        self.assertEqual(body["tools"][0]["name"], "shell")
        self.assertEqual([t["name"] for t in body["tools"]], list(w.TOOL_DEFS))
        # the second request carries the assistant blocks and one tool_result user message
        second = self.bodies[1][1]["messages"]
        self.assertEqual(second[0]["role"], "user")  # the task prompt
        self.assertEqual(second[1]["role"], "assistant")
        self.assertEqual(second[1]["content"][1]["id"], "tu1")
        self.assertEqual(second[2]["role"], "user")
        self.assertEqual(second[2]["content"][0]["tool_use_id"], "tu1")
        self.assertEqual(second[2]["content"][0]["content"], "exit=0\nhi")

    def test_native_anthropic_no_tools_in_request_when_text_mode(self):
        a = self.fake([self.anthropic([{"type": "text", "text": "plain answer"}])], provider="anthropic")
        a = dict(a, toolCallMode="text")
        res = self.run_loop(a)
        self.assertEqual((res.outcome, res.answer), ("done", "plain answer"))
        self.assertNotIn("tools", self.bodies[0][1])

    # ---- forced modes ----

    def test_forced_text_mode_never_declares_tools(self):
        a = self.fake([self.msg(content='```json\n{"tool":"shell","command":"echo hi"}\n```'),
                       self.msg(content="done")])
        a = dict(a, toolCallMode="text")
        res = self.run_loop(a)
        self.assertEqual(res.answer, "done")
        self.assertNotIn("tools", self.bodies[0][1])

    def test_forced_native_mode_does_not_fall_back(self):
        a = self.fake([RuntimeError("HTTP 400: 'tools' is not supported")], toolCallMode="native")
        with self.assertRaises(w.NoToolSupport):
            self.run_loop(a)  # forced native: no fallback to the text format

    def test_native_model_writing_json_calls_is_run_and_switches_to_text(self):
        # The server accepts the tools but the model answers in the text format.
        call = '```json\n{"tool":"shell","command":"echo hi"}\n```'
        replies = [self.msg(content=call) for _ in range(3)] + [self.msg(content="done")]
        a = self.fake(replies)
        res = self.run_loop(a)
        self.assertEqual((res.outcome, res.answer), ("done", "done"))
        # every call ran and its result came back, including the third one
        for i in range(3):
            self.assertIn("TOOL RESULT (shell):\nexit=0\nhi", self.bodies[i + 1][1]["messages"][-1]["content"])
        # the 4th request is in the text format
        self.assertNotIn("tools", self.bodies[3][1])
        self.assertIn("```json", self.bodies[3][1]["messages"][0]["content"])

    def test_native_text_call_result_comes_back_as_a_user_message(self):
        call = '```json\n{"tool":"shell","command":"echo hi"}\n```'
        a = self.fake([self.msg(content=call), self.msg(content="done")])
        res = self.run_loop(a)
        self.assertEqual(res.outcome, "done")
        last = self.bodies[1][1]["messages"][-1]
        self.assertEqual(last["role"], "user")
        self.assertTrue(last["content"].startswith("TOOL RESULT (shell):"))

    def test_text_mode_runs_a_native_call_the_server_returns_anyway(self):
        # Mistral sometimes returns tool_calls even though no tools were
        # declared: the call must run, not be dropped as an empty reply.
        a = self.fake([self.msg(content="", tool_calls=[self.call("c1", "shell", {"command": "echo hi"})]),
                       self.msg(content="done")], toolCallMode="text")
        res = self.run_loop(a)
        self.assertEqual((res.outcome, res.answer), ("done", "done"))
        msgs = self.bodies[1][1]["messages"]
        self.assertEqual(msgs[-2]["role"], "assistant")
        self.assertIn('"tool": "shell"', msgs[-2]["content"])  # turned into the text format
        self.assertTrue(msgs[-1]["content"].startswith("TOOL RESULT (shell):\nexit=0\nhi"))

    def test_text_mode_prefers_the_json_call_in_the_text(self):
        # A fenced call in the text wins over a stray native one.
        a = self.fake([self.msg(content='```json\n{"tool":"shell","command":"echo one"}\n```',
                                tool_calls=[self.call("c1", "shell", {"command": "echo two"})]),
                       self.msg(content="done")], toolCallMode="text")
        res = self.run_loop(a)
        self.assertEqual(res.outcome, "done")
        self.assertTrue(self.bodies[1][1]["messages"][-1]["content"].startswith("TOOL RESULT (shell):\nexit=0\none"))

    # ---- reply cap ----

    def test_truncated_replies_are_retried_then_fail(self):
        a = self.fake([self.msg(content="same", finish="length"),
                       self.msg(content="same", finish="length"),
                       self.msg(content="same", finish="length")], maxTurns=10)
        res = self.run_loop(a)
        self.assertEqual(res.outcome, "failed")
        self.assertIn("length limit", res.error)

    def test_truncated_reply_is_followed_by_a_placeholder(self):
        a = self.fake([self.msg(content="same", finish="length"), self.msg(content="done")])
        res = self.run_loop(a)
        self.assertEqual((res.outcome, res.answer), ("done", "done"))
        # Mistral rejects a user message right after a tool message, and a
        # request ending with two user messages: keep an assistant one between.
        msgs = self.bodies[1][1]["messages"]
        self.assertEqual(msgs[-2]["role"], "assistant")
        self.assertEqual(msgs[-2]["content"], "(reply cut off: too long)")
        self.assertEqual(msgs[-1]["role"], "user")

    def test_reply_length_is_capped(self):
        cases = [
            # provider, apiBase, maxReplyTokens, field, cap
            ("openai", "", 0, "max_completion_tokens", 32768),
            ("mistral", "https://api.mistral.ai/v1/", 0, "max_tokens", 32768),
            ("openai", "https://llm-server:8443/v1", 0, "max_completion_tokens", 8192),
            ("custom", "http://x/v1", 0, "max_tokens", 8192),
            ("custom", "http://x/v1", 20000, "max_tokens", 20000),
        ]
        for provider, base, cap, field, want in cases:
            a = self.fake([self.msg(content="same", finish="length") for _ in range(3)],
                          provider=provider, apiBase=base, maxReplyTokens=cap)
            res = self.run_loop(a)
            self.assertEqual(res.outcome, "failed")
            self.assertEqual(self.bodies[-1][1][field], want, (provider, base, cap))


class ToolModeTest(unittest.TestCase):
    def test_tool_spec_by_mode(self):
        a = agent(gitRepos=["o/r"])
        for native in (False, True):
            spec = w.tool_spec(a, native)
            self.assertIn("Repos you watch: o/r.", spec)
            self.assertNotIn("{repos}", spec)
            self.assertTrue(spec.startswith("\n\n"), "the spec needs a separator")
        self.assertIn("```json", w.tool_spec(a, False))
        self.assertNotIn("```json", w.tool_spec(a, True))
        self.assertIn("tools", w.tool_spec(a, True))


class RunTaskMgr(MgrStub):
    def skills(self):
        return []

    def __init__(self):
        super().__init__()
        self.finished = []

    def finish(self, task_id, status, output="", error=""):
        self.finished.append((task_id, status, error))


class FakeVibe:
    """A fake `vibe` binary: records its argv and env, prints a scripted
    stream of JSON entries on stdout, and writes an export.json like the real
    one. `script` is a list of (lines, exit_code, export) steps."""

    def __init__(self, tmp, steps):
        self.dir = os.path.join(tmp, "bin")
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "vibe")
        self.steps = steps
        self.calls = []
        with open(self.path, "w") as f:
            f.write("#!/bin/sh\n")
            f.write("python3 \"$FAKE_VIBE_SCRIPT\" \"$@\"\n")
        os.chmod(self.path, 0o755)
        self.script = os.path.join(tmp, "fake_vibe.py")
        with open(self.script, "w") as f:
            f.write("import json, os, sys\n")
            f.write("calls = os.environ['FAKE_VIBE_CALLS']\n")
            f.write("with open(calls, 'a') as fh:\n")
            f.write("    fh.write(json.dumps({'argv': ['vibe'] + sys.argv[1:], 'cwd': os.getcwd(),\n")
            f.write("                         'key': os.environ.get('MISTRAL_API_KEY'),\n")
            f.write("                         'vibe_home': os.environ.get('VIBE_HOME'),\n")
            f.write("                         'gh_token': os.environ.get('GH_TOKEN')}) + '\\n')\n")
            for lines, code, export in steps:
                f.write("for line in %r:\n    print(line, flush=True)\n" % (lines,))
                if export is not None:
                    f.write("import pathlib\n")
                    f.write("out = [a for a in sys.argv[1:] if a.startswith('--output-dir')]\n")
                    f.write("d = pathlib.Path(out[0][len('--output-dir='):] if '=' in out[0] else sys.argv[sys.argv.index('--output-dir') + 1])\n")
                    f.write("d.mkdir(parents=True, exist_ok=True)\n")
                    f.write("(d / 'export.json').write_text(json.dumps(%r))\n" % (export,))
                f.write("sys.exit(%d)\n" % (code,))
        os.environ["FAKE_VIBE_SCRIPT"] = self.script
        os.environ["FAKE_VIBE_CALLS"] = os.path.join(tmp, "calls.jsonl")
        self.calls_path = os.environ["FAKE_VIBE_CALLS"]

    def use(self):
        orig = os.environ["PATH"]
        os.environ["PATH"] = self.dir + os.pathsep + orig
        return lambda: os.environ.update(PATH=orig)

    def recorded(self):
        if not os.path.exists(self.calls_path):
            return []
        with open(self.calls_path) as f:
            return [json.loads(l) for l in f if l.strip()]


def vibe_run(mgr, tmp, agent_cfg=None, task=None, system="sys persona"):
    """Run the vibe engine on one task with a fake binary; returns (result,
    events, recorded call)."""
    if os.environ.get("FAKE_VIBE_CALLS") and os.path.exists(os.environ["FAKE_VIBE_CALLS"]):
        os.unlink(os.environ["FAKE_VIBE_CALLS"])
    a = agent(engine="vibe", **(agent_cfg or {}))
    t = task or {"id": "t9", "kind": "assigned", "title": "x", "input": "do it",
                 "source": "github:o/r#issues:7@assigned"}
    run = w.TaskRun(mgr, a, system, t, t["input"], WS_DIR, minutes=5)
    res = w.vibe_engine(run)
    calls = []
    p = os.environ.get("FAKE_VIBE_CALLS")
    if p and os.path.exists(p):
        with open(p) as f:
            calls = [json.loads(l) for l in f if l.strip()]
    return res, mgr.events, (calls[-1] if calls else None)


class VibeEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="doppio-vibe-")
        self.mgr = RunTaskMgr()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        # No leftover fake from another test: the real `vibe` must not run here.
        for k in ("FAKE_VIBE_SCRIPT", "FAKE_VIBE_CALLS"):
            os.environ.pop(k, None)
        # The engine environment is a whitelist now; the fake vibe harness
        # is shell on the other side of it.
        p = unittest.mock.patch.object(w, "ENGINE_ENV_ALLOW",
                                       w.ENGINE_ENV_ALLOW + ("FAKE_VIBE_CALLS", "FAKE_VIBE_SCRIPT"))
        p.start()
        self.addCleanup(p.stop)
        # Vibe's home and the run files go to temp dirs, never the real ones.
        for name, sub in (("VIBE_HOME", "vibe-home"), ("VIBE_RUN_DIR", "vibe-runs"),
                          ("VIBE_STATE", "ws-vibe-home")):
            p = unittest.mock.patch.object(w, name, os.path.join(self.tmp, sub))
            p.start()
            self.addCleanup(p.stop)

    def fake(self, steps):
        fv = FakeVibe(self.tmp, steps)
        self.addCleanup(fv.use())
        return fv

    def test_argv_prompt_and_env(self):
        fv = self.fake([([
            '{"type":"message","role":"assistant","content":[{"type":"text","text":"all good"}]}',
        ], 0, {"outcome": "finished", "usage": {"input_tokens": 10, "output_tokens": 5,
                                                 "total_tokens": 15}, "cost_usd": 0.01, "steps": 2})])
        res, events, call = vibe_run(self.mgr, self.tmp,
                                     agent_cfg={"accountToken": "vibe-key", "model": "mistral-large-4",
                                                "maxTurns": 7, "taskMinutes": 5, "gitToken": "gt"})
        argv = call["argv"]
        self.assertEqual(argv[0], "vibe")
        self.assertIn("--prompt-file", argv)
        self.assertEqual(argv[argv.index("--output") + 1], "streaming")
        self.assertEqual(argv[argv.index("--agent") + 1], "auto-approve")
        self.assertEqual(argv[argv.index("--workdir") + 1], WS_DIR)
        self.assertEqual(argv[argv.index("--model") + 1], "mistral-large-4")
        self.assertIn("--output-dir", argv)
        self.assertEqual(argv[argv.index("--max-turns") + 1], "7")
        self.assertIn("--time-limit", argv)
        # The prompt file holds persona + standing task + the worker's prompt.
        prompt_file = argv[argv.index("--prompt-file") + 1]
        with open(prompt_file) as f:
            text = f.read()
        self.assertTrue(text.startswith("sys persona\n\n"))
        self.assertIn("do it", text)
        self.assertNotIn("--system-prompt-file", " ".join(argv))
        # Auth: the account's key, in the env and in Vibe's own ~/.vibe/.env.
        self.assertEqual(call["key"], "vibe-key")
        env_file = os.path.join(w.VIBE_HOME, ".env")
        with open(env_file) as f:
            self.assertEqual(f.read().strip(), "MISTRAL_API_KEY=vibe-key")
        self.assertEqual(os.stat(env_file).st_mode & 0o777, 0o600)
        # Vibe keeps its home, so the image's config.toml (no update checks)
        # still applies.
        self.assertIsNone(call["vibe_home"])
        self.assertEqual(call["gh_token"], "gt")
        # Outcome, answer and usage.
        self.assertEqual((res.outcome, res.answer), ("done", "all good"))
        self.assertIn(("assistant", "all good"), events)
        self.assertTrue(any("vibe usage: 15 tokens (10 in / 5 out), $0.0100, 2 steps" in c
                            for _, c in events), events)

    def test_streamed_tool_calls_and_results(self):
        self.fake([([
            '{"type":"effect","title":"shell","detail":{"tool_name":"shell","display":{"summary":"ls -la","verb":"Running"}},"state":{"status":"running"}}',
            '{"type":"effect","title":"shell","detail":{"tool_name":"shell","display":{"summary":"ls -la"}},"state":{"status":"completed","output_text":"a.txt\\nb.txt","display":{"message":"2 files"}}}',
            '{"type":"effect","title":"shell","detail":{"tool_name":"shell","display":{"summary":"rm -rf /"}},"state":{"status":"failed","error":{"message":"denied"},"output_text":""}}',
            '{"type":"reasoning","text":"thinking hard"}',
            '{"type":"notice","level":"warning","message":"a config file failed to load"}',
            '{"type":"message","role":"assistant","content":[{"type":"text","text":"done: two files"}]}',
        ], 0, {"outcome": "finished"})])
        res, events, _ = vibe_run(self.mgr, self.tmp)
        kinds = [(t, c) for t, c in events if t in ("action", "log", "assistant")]
        self.assertIn(("action", "Running ls -la"), kinds)
        self.assertIn(("log", "→ a.txt\nb.txt"), kinds)  # output_text, kept as printed
        self.assertIn(("log", "→ denied"), kinds)  # a failed call logs its error
        self.assertIn(("log", "thinking: thinking hard"), kinds)
        self.assertIn(("log", "vibe: a config file failed to load"), kinds)
        self.assertEqual((res.outcome, res.answer), ("done", "done: two files"))

    def test_outcomes(self):
        cases = [
            ({"outcome": "finished"}, 0, "failed"),  # no final message streamed
            ({"outcome": "turn_limit", "error": None}, 3, "failed"),
            ({"outcome": "token_limit"}, 3, "failed"),
            ({"outcome": "length"}, 3, "failed"),
            ({"outcome": "refusal"}, 3, "failed"),
            ({"outcome": "price_limit"}, 3, "limit"),
            ({"outcome": "infrastructure_failure", "error": {"message": "HTTP 500 from the API"}}, 2, "error"),
            ({"outcome": "config_error", "error": {"message": "Invalid API key", "code": "invalid_api_key"}}, 1, "error"),
            ({"outcome": "deadline"}, 3, "error"),
            ({"outcome": "terminated"}, 3, "error"),
            ({"outcome": "usage_error", "error": {"message": "Unknown model"}}, 1, "failed"),
            ({}, 2, "error"),       # crashed before writing an export
            ({}, 0, "failed"),     # exit 0 without an export: no usable answer
        ]
        for export, code, want in cases:
            with self.subTest(export=export, code=code):
                self.fake([([], code, export)])
                res, events, _ = vibe_run(self.mgr, self.tmp)
                self.assertEqual(res.outcome, want)
                if want != "done":
                    self.assertTrue(res.error, (export, code))

    def test_error_message_from_export_then_stderr(self):
        self.fake([([], 2, {"outcome": "infrastructure_failure",
                            "error": {"message": "connection refused"}})])
        res, _, _ = vibe_run(self.mgr, self.tmp)
        self.assertEqual(res.error, "connection refused")
        # No export (and a fresh out dir): fall back to the last stderr line.
        self.fake([([], 2, None)])
        res, _, _ = vibe_run(self.mgr, self.tmp, task={"id": "t10", "title": "x", "input": "hi"})
        self.assertIn("vibe exited 2", res.error)

    def test_finished_without_an_answer_fails(self):
        self.fake([([], 0, {"outcome": "finished"})])
        res, _, _ = vibe_run(self.mgr, self.tmp)
        self.assertEqual(res.outcome, "failed")
        self.assertIn("without a final message", res.error)

    def test_time_limit_kills_vibe(self):
        # A fake vibe that never exits: run_process kills it at the deadline.
        self.fake([(["import time\nwhile True: time.sleep(1)\n".replace("import", "#")], 0, None)])
        script = os.path.join(self.tmp, "slow.py")
        with open(script, "w") as f:
            f.write("import sys, time\nprint('starting', flush=True)\ntime.sleep(60)\nsys.exit(0)\n")
        os.environ["FAKE_VIBE_SCRIPT"] = script
        a = agent(engine="vibe")
        run = w.TaskRun(self.mgr, a, "sys", {"id": "t9", "title": "x", "input": "slow"}, "slow",
                       WS_DIR, minutes=5)
        run.deadline = time.monotonic() - 1  # as if the limit had passed
        with self.assertRaises(w.TaskTimeout):
            w.vibe_engine(run)

    def test_playbook_uses_gh_for_cli_engines(self):
        self.use = lambda routes: None
        # The assigned-issues playbook for a vibe agent names gh/glab.
        text = w.PLAYBOOKS["assigned_issues"].format(
            repo="o/r", repo_dir="/ws/r", base="main", num=7, branch="bot/7-x",
            existing="", fork="",
            pr_line=w.CLI_PR_LINE.format(repo="o/r", branch="bot/7-x", base="main", num=7))
        self.assertIn("gh pr create", text)
        self.assertIn("glab mr create", text)
        self.assertIn("Closes #7", text)
        self.assertNotIn("with create_pr", text)
        # The Doppio loop keeps its create_pr tool.
        text = w.PLAYBOOKS["assigned_issues"].format(
            repo="o/r", repo_dir="/ws/r", base="main", num=7, branch="bot/7-x",
            existing="", fork="",
            pr_line="open one with create_pr (repo {repo}, head `{branch}`, base `{base}`) whose body "
                    "explains the change and ends with `Closes #{num}`".format(
                        repo="o/r", branch="bot/7-x", base="main", num=7))
        self.assertIn("create_pr", text)

    def test_vibe_engine_needs_a_login(self):
        out = w.run_task(self.mgr, agent(engine="vibe"), "sys",
                         {"id": "t1", "title": "x", "input": "hi"})
        self.assertEqual(out, "failed")
        self.assertIn("needs a login", self.mgr.finished[-1][2])

    def test_vibe_is_a_registered_engine(self):
        self.assertIs(w.ENGINES["vibe"], w.vibe_engine)

    def test_model_alias_defaults_and_passes_through(self):
        self.assertEqual(w.vibe_model_alias({"model": "codestral-2"}), "codestral-2")
        self.assertEqual(w.vibe_model_alias({"model": "custom/thing"}), "custom/thing")
        self.assertIsNone(w.vibe_model_alias({}))

    def test_no_model_leaves_vibe_its_default(self):
        self.fake([(['{"type":"message","role":"assistant","content":[{"type":"text","text":"ok"}]}'],
                    0, {"outcome": "finished"})])
        _, _, call = vibe_run(self.mgr, self.tmp, agent_cfg={"model": ""})
        self.assertNotIn("--model", call["argv"])

    def picky_vibe(self, learns):
        """A fake vibe that refuses --model like the real one does for a model
        missing from its config. learns=True: a run without --model "fetches
        the plan's list" (a marker file), after which --model is accepted."""
        script = os.path.join(self.tmp, "picky.py")
        marker = os.path.join(self.tmp, "plan-models-cached")
        with open(script, "w") as f:
            f.write(
                "import json, os, pathlib, sys\n"
                "a = sys.argv[1:]\n"
                "with open(os.environ['FAKE_VIBE_CALLS'], 'a') as fh:\n"
                "    fh.write(json.dumps({'argv': ['vibe'] + a}) + '\\n')\n"
                "d = pathlib.Path(a[a.index('--output-dir') + 1]); d.mkdir(parents=True, exist_ok=True)\n"
                f"marker = {marker!r}\n"
                "if '--model' in a and not os.path.exists(marker):\n"
                "    (d / 'export.json').write_text(json.dumps({'outcome': 'usage_error', 'error': {'message':\n"
                "        'Unknown model: mistral-large-4. Available: mistral-medium-3.5'}}))\n"
                "    sys.exit(1)\n"
                f"if {learns!r} and '--model' not in a:\n"
                "    open(marker, 'w').close()\n"
                "prompt = open(a[a.index('--prompt-file') + 1]).read()\n"
                "text = 'OK' if 'single word OK' in prompt else ('large' if '--model' in a else 'medium')\n"
                "print(json.dumps({'type': 'message', 'role': 'assistant', 'content': [{'type': 'text', 'text': text}]}))\n"
                "(d / 'export.json').write_text(json.dumps({'outcome': 'finished'}))\n")
        self.fake([([], 0, None)])
        os.environ["FAKE_VIBE_SCRIPT"] = script

    def calls(self):
        with open(os.environ["FAKE_VIBE_CALLS"]) as f:
            return [json.loads(l)["argv"] for l in f if l.strip()]

    def test_unknown_model_is_learned_by_a_warmup_run(self):
        self.picky_vibe(learns=True)
        res, events, _ = vibe_run(self.mgr, self.tmp, agent_cfg={"model": "mistral-large-4"})
        argvs = self.calls()
        # Refused, warm-up without --model, then the task on the agent's model.
        self.assertEqual(["--model" in a for a in argvs], [True, False, True])
        self.assertEqual((res.outcome, res.answer), ("done", "large"))
        self.assertTrue(any("warm-up" in c for _, c in events), events)
        # The warm-up runs outside the checkout, with a short time limit.
        warm = argvs[1]
        self.assertNotEqual(warm[warm.index("--workdir") + 1], WS_DIR)
        self.assertLessEqual(int(warm[warm.index("--time-limit") + 1]), w.WARMUP_SECONDS)
        self.assertFalse(any(k == "error" for k, _ in events), events)
        # The warm-up's own reply never reaches the portal.
        self.assertFalse(any(c == "OK" for _, c in events), events)

    def test_model_still_unknown_runs_on_vibes_default_and_flags_it(self):
        self.picky_vibe(learns=False)
        res, events, _ = vibe_run(self.mgr, self.tmp, agent_cfg={"model": "mistral-large-4"})
        argvs = self.calls()
        # Refused, warm-up, refused again, then Vibe's default model.
        self.assertEqual(["--model" in a for a in argvs], [True, False, True, False])
        self.assertEqual((res.outcome, res.answer), ("done", "medium"))
        self.assertTrue(any(k == "error" and "does not know the model 'mistral-large-4'" in c
                            for k, c in events), events)

    def test_vibe_home_is_kept_in_the_workspace(self):
        home, state = w.VIBE_HOME, w.VIBE_STATE
        # A previous container left a cached model list, an old config and a
        # key file from a task that was killed.
        os.makedirs(state)
        for name, text in (("experiment_eval_cache.json", "plan"), ("config.toml", "old"),
                            (".env", "MISTRAL_API_KEY=stale\n")):
            with open(os.path.join(state, name), "w") as f:
                f.write(text)
        # The new container's image ships ~/.vibe with its config.
        os.makedirs(os.path.join(home, "logs"))
        for name, text in (("config.toml", "image"), ("experiment_eval_cache.json", "empty")):
            with open(os.path.join(home, name), "w") as f:
                f.write(text)
        w.persist_vibe_home()
        self.assertTrue(os.path.islink(home))
        read = lambda n: open(os.path.join(home, n)).read()
        self.assertEqual(read("config.toml"), "image")               # the image's config wins
        self.assertEqual(read("experiment_eval_cache.json"), "plan")  # the cache survives
        self.assertTrue(os.path.isdir(os.path.join(home, "logs")))
        self.assertFalse(os.path.exists(os.path.join(home, ".env")))  # a stale key never reaches the engine
        w.persist_vibe_home()  # idempotent
        self.assertTrue(os.path.islink(home))
        self.assertFalse(os.path.exists(os.path.join(state, ".env")))

    def test_nothing_is_written_into_the_repository(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        self.fake([(['{"type":"message","role":"assistant","content":[{"type":"text","text":"ok"}]}'],
                    0, {"outcome": "finished"})])
        a = agent(engine="vibe", accountToken="vibe-key")
        t = {"id": "t11", "title": "x", "input": "do it"}
        run = w.TaskRun(self.mgr, a, "sys", t, t["input"], repo, minutes=5)
        self.assertEqual(w.vibe_engine(run).outcome, "done")
        self.assertEqual(os.listdir(repo), [])

    def test_vibe_env_without_a_key_writes_no_env_file(self):
        run = w.TaskRun(self.mgr, agent(engine="vibe"), "sys",
                        {"id": "t1", "title": "x", "input": "hi"}, "hi", WS_DIR)
        env = w.vibe_env(run)
        self.assertNotIn("MISTRAL_API_KEY", env)
        self.assertNotIn("VIBE_HOME", env)
        self.assertFalse(os.path.exists(os.path.join(w.VIBE_HOME, ".env")))

    def test_key_file_is_written_for_push_tasks_only_and_goes_with_the_task(self):
        os.makedirs(w.VIBE_STATE)
        w.persist_vibe_home()  # ~/.vibe → Vibe's shared home, as in the container
        key = "vibe-key"
        # A task that may push: the key file exists, the way `vibe --setup`
        # saves a login, and the env var carries the same key.
        a = agent(engine="vibe", accountToken=key, gitToken="gt")
        t = {"id": "t-p", "kind": "assigned", "title": "x", "input": "i",
             "source": "github:o/r#issues:7@assigned"}
        run = w.TaskRun(self.mgr, a, "sys", t, t["input"], WS_DIR)
        # A link the engine planted in its home is replaced, not written
        # through.
        victim = os.path.join(self.tmp, "victim")
        with open(victim, "w") as f:
            f.write("root's")
        os.symlink(victim, os.path.join(w.VIBE_STATE, ".env"))
        handed = []
        ids = (os.getuid(), os.getgid())
        with unittest.mock.patch.object(w, "engine_uid_gid", lambda: ids), \
                unittest.mock.patch.object(w, "kill_engine_processes", lambda: None), \
                unittest.mock.patch.object(w.os, "fchown", lambda fd, u, g: handed.append((u, g))):
            env = w.vibe_env(run)
        self.assertEqual(env["MISTRAL_API_KEY"], key)
        self.assertEqual(open(os.path.join(w.VIBE_HOME, ".env")).read(), f"MISTRAL_API_KEY={key}\n")
        self.assertFalse(os.path.islink(os.path.join(w.VIBE_STATE, ".env")))
        self.assertEqual(open(victim).read(), "root's")
        # Vibe runs as the engine user and reads the file at start: a
        # root-owned 0600 file makes it die (seen in a live container).
        self.assertEqual(handed, [ids])
        w.cleanup_engine_home(run)
        self.assertFalse(os.path.exists(os.path.join(w.VIBE_STATE, ".env")))
        # Reviews and mentions: the env var still logs the engine in, but no
        # key file anywhere the engine user could keep reading.
        t = {"id": "t-r", "kind": "review", "title": "x", "input": "i",
             "source": "github:o/r#pull_requests:8@abc"}
        run = w.TaskRun(self.mgr, a, "sys", t, t["input"], WS_DIR)
        env = w.vibe_env(run)
        self.assertEqual(env["MISTRAL_API_KEY"], key)
        self.assertFalse(os.path.exists(os.path.join(w.VIBE_HOME, ".env")))

    def test_review_task_gets_no_git_credentials(self):
        self.fake([(['{"type":"message","role":"assistant","content":[{"type":"text","text":"ok"}]}'],
                    0, {"outcome": "finished"})])
        task = {"id": "t-rev", "kind": "review", "title": "x", "input": "do it",
                "source": "github:o/r#pull_requests:8@abc"}
        res, _, call = vibe_run(self.mgr, self.tmp,
                                agent_cfg={"gitToken": "gt", "accountToken": "k"}, task=task)
        self.assertEqual((res.outcome, res.answer), ("done", "ok"))
        self.assertIsNone(call["gh_token"])  # only the engine's own login is passed
        self.assertEqual(call["key"], "k")
        # No account key file either: the env var alone authenticates it.
        self.assertFalse(os.path.exists(os.path.join(w.VIBE_HOME, ".env")))


class FakeQwen:
    """A fake `qwen` binary: records its argv, cwd, stdin and env, prints a
    scripted stream-json stdout and exits with a scripted code. `lines` are
    printed one per line, `code` is the exit code."""

    def __init__(self, tmp, lines, code):
        self.dir = os.path.join(tmp, "bin-qwen")
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "qwen")
        with open(self.path, "w") as f:
            f.write("#!/bin/sh\n")
            f.write("python3 \"$FAKE_QWEN_SCRIPT\" \"$@\"\n")
        os.chmod(self.path, 0o755)
        self.script = os.path.join(tmp, "fake_qwen.py")
        with open(self.script, "w") as f:
            f.write("import json, os, sys\n")
            f.write("calls = os.environ['FAKE_QWEN_CALLS']\n")
            f.write("with open(calls, 'a') as fh:\n")
            f.write("    fh.write(json.dumps({'argv': ['qwen'] + sys.argv[1:], 'cwd': os.getcwd(),\n")
            f.write("                         'stdin': sys.stdin.read(),\n")
            f.write("                         'gh_token': os.environ.get('GH_TOKEN'),\n")
            f.write("                         'openai_base': os.environ.get('OPENAI_BASE_URL'),\n")
            f.write("                         'openai_key': os.environ.get('OPENAI_API_KEY'),\n")
            f.write("                         'usage_stats': os.environ.get('QWEN_USAGE_STATISTICS_ENABLED'),\n")
            f.write("                         'node_ca': os.environ.get('NODE_EXTRA_CA_CERTS')}) + '\\n')\n")
            f.write("for line in %r:\n    print(line, flush=True)\n" % (lines,))
            f.write("sys.exit(%d)\n" % (code,))
        os.environ["FAKE_QWEN_SCRIPT"] = self.script
        os.environ["FAKE_QWEN_CALLS"] = os.path.join(tmp, "qwen-calls.jsonl")
        self.calls_path = os.environ["FAKE_QWEN_CALLS"]

    def use(self):
        orig = os.environ["PATH"]
        os.environ["PATH"] = self.dir + os.pathsep + orig
        return lambda: os.environ.update(PATH=orig)

    def recorded(self):
        if not os.path.exists(self.calls_path):
            return []
        with open(self.calls_path) as f:
            return [json.loads(l) for l in f if l.strip()]


def qwen_run(mgr, tmp, agent_cfg=None, task=None, system="sys persona"):
    """Run the qwen engine on one task with a fake binary; returns (result,
    events, recorded call)."""
    if os.environ.get("FAKE_QWEN_CALLS") and os.path.exists(os.environ["FAKE_QWEN_CALLS"]):
        os.unlink(os.environ["FAKE_QWEN_CALLS"])
    cfg = {"engine": "qwen-code", "apiBase": "http://llm.local/v1", "apiToken": "llm-key"}
    cfg.update(agent_cfg or {})
    a = agent(**cfg)
    t = task or {"id": "t9", "kind": "assigned", "title": "x", "input": "do it",
                 "source": "github:o/r#issues:7@assigned"}
    run = w.TaskRun(mgr, a, system, t, t["input"], WS_DIR, minutes=5)
    res = w.qwen_engine(run)
    calls = []
    p = os.environ.get("FAKE_QWEN_CALLS")
    if p and os.path.exists(p):
        with open(p) as f:
            calls = [json.loads(l) for l in f if l.strip()]
    return res, mgr.events, (calls[-1] if calls else None)


def qwen_frames(*frames):
    """Stream-json frames as JSON lines."""
    return [json.dumps(f) for f in frames]


def qwen_assistant(text=None, thinking=None, tool=None):
    blocks = []
    if thinking is not None:
        blocks.append({"type": "thinking", "thinking": thinking, "signature": "s"})
    if text is not None:
        blocks.append({"type": "text", "text": text})
    if tool is not None:
        name, args = tool
        blocks.append({"type": "tool_use", "id": "c1", "name": name, "input": args})
    return {"type": "assistant", "message": {"role": "assistant", "content": blocks}}


def qwen_tool_result(content, is_error=False):
    return {"type": "user", "message": {"role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "c1", "is_error": is_error,
                         "content": content}]}}


def qwen_result(result=None, error=None, usage=None, turns=2):
    frame = {"type": "result", "subtype": "error_during_execution" if error else "success",
             "is_error": bool(error), "num_turns": turns}
    if result is not None:
        frame["result"] = result
    if error is not None:
        frame["error"] = {"message": error}
    if usage is not None:
        frame["usage"] = usage
    return frame


class QwenEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="doppio-qwen-")
        self.mgr = RunTaskMgr()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        # No leftover fake from another test: the real `qwen` must not run here.
        for k in ("FAKE_QWEN_SCRIPT", "FAKE_QWEN_CALLS"):
            os.environ.pop(k, None)
        # The engine environment is a whitelist now; the fake qwen harness
        # is shell on the other side of it.
        p = unittest.mock.patch.object(w, "ENGINE_ENV_ALLOW",
                                       w.ENGINE_ENV_ALLOW + ("FAKE_QWEN_CALLS", "FAKE_QWEN_SCRIPT"))
        p.start()
        self.addCleanup(p.stop)

    def fake(self, lines, code):
        fq = FakeQwen(self.tmp, lines, code)
        self.addCleanup(fq.use())
        return fq

    def test_argv_stdin_and_env(self):
        self.fake(qwen_frames(
            qwen_assistant(text="all good"),
            qwen_result(result="FINAL: all good",
                        usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})),
            0)
        res, events, call = qwen_run(self.mgr, self.tmp,
                                     agent_cfg={"model": "my-model", "maxTurns": 7, "gitToken": "gt"})
        self.assertEqual(call["argv"],
                         ["qwen", "--yolo", "-o", "stream-json", "--max-session-turns", "7",
                          "--auth-type", "openai", "-m", "my-model"])
        self.assertNotIn("--sandbox", call["argv"])  # never: it needs the host's Docker socket
        self.assertEqual(call["cwd"], WS_DIR)         # the task's repository
        # The endpoint's URL and key go in the env, not on the command line.
        self.assertEqual(call["openai_base"], "http://llm.local/v1")
        self.assertEqual(call["openai_key"], "llm-key")
        # qwen's usage statistics are off: the engine talks to a local LLM.
        self.assertEqual(call["usage_stats"], "false")
        # The prompt (persona + standing task + the worker's prompt) goes on stdin.
        self.assertEqual(call["stdin"], "sys persona\n\ndo it")
        # The git hosts' tokens reach gh/glab on a task that may push.
        self.assertEqual(call["gh_token"], "gt")
        self.assertEqual((res.outcome, res.answer), ("done", "FINAL: all good"))
        self.assertIn(("assistant", "all good"), events)
        self.assertTrue(any("qwen usage: 15 tokens (10 in / 5 out), 2 turns" in c
                            for _, c in events), events)

    def test_key_never_reaches_the_command_line(self):
        self.fake(qwen_frames(qwen_result(result="ok")), 0)
        _, events, call = qwen_run(self.mgr, self.tmp)
        running = [c for t, c in events if t == "log" and c.startswith("running:")]
        self.assertEqual(len(running), 1)
        # The key travels in the env only: not in argv, not in the logged command.
        self.assertNotIn("llm-key", running[0])
        self.assertNotIn("llm-key", call["argv"])
        self.assertEqual(call["openai_key"], "llm-key")

    def test_ca_bundle_reaches_the_node_cli(self):
        os.environ["NODE_EXTRA_CA_CERTS"] = "/tmp/bundle.pem"
        self.addCleanup(lambda: os.environ.pop("NODE_EXTRA_CA_CERTS", None))
        self.fake(qwen_frames(qwen_result(result="ok")), 0)
        _, _, call = qwen_run(self.mgr, self.tmp)
        # Node reads NODE_EXTRA_CA_CERTS, not SSL_CERT_FILE.
        self.assertEqual(call["node_ca"], "/tmp/bundle.pem")

    def test_streamed_tool_calls_and_results(self):
        self.fake(qwen_frames(
            qwen_assistant(text="let me look", thinking="hmm",
                           tool=("shell", {"command": "ls"})),
            qwen_tool_result("a.txt\nb.txt"),
            qwen_tool_result("", is_error=True),
            {"type": "system", "subtype": "model_fallback",
             "data": {"fromModel": "a", "toModel": "b"}},
            qwen_assistant(text="done: two files"),
            qwen_result(result="done: two files")),
            0)
        res, events, _ = qwen_run(self.mgr, self.tmp)
        kinds = [(t, c) for t, c in events if t in ("action", "log", "assistant")]
        self.assertIn(("assistant", "let me look"), kinds)
        self.assertIn(("log", "thinking: hmm"), kinds)
        self.assertIn(("action", '$ shell {"command": "ls"}'), kinds)
        self.assertIn(("log", "→ a.txt\nb.txt"), kinds)
        self.assertIn(("log", "→ failed"), kinds)  # an errored call with no output
        self.assertIn(("log", 'qwen: model_fallback: {"fromModel": "a", "toModel": "b"}'), kinds)
        self.assertEqual((res.outcome, res.answer), ("done", "done: two files"))

    def test_answer_falls_back_to_the_last_assistant_message(self):
        self.fake(qwen_frames(qwen_assistant(text="first"),
                              qwen_assistant(text="the final answer"),
                              qwen_result()),  # no "result" field
            0)
        res, _, _ = qwen_run(self.mgr, self.tmp)
        self.assertEqual((res.outcome, res.answer), ("done", "the final answer"))

    def test_outcomes(self):
        cases = [
            ([qwen_result(result="ok")], 0, "done"),
            ([qwen_result()], 0, "failed"),                     # success, no final message
            ([], 53, "failed"),                                 # turn limit exit code
            ([qwen_result(error="Reached max session turns for this session.")], 1, "failed"),
            ([], 55, "limit"),                                  # budget/usage exit code
            ([qwen_result(error="429 Too Many Requests: quota exceeded")], 1, "limit"),
            ([], 41, "error"),                                  # auth exit code
            ([qwen_result(error="fetch failed: ECONNREFUSED 127.0.0.1:8000")], 1, "error"),
            ([qwen_result(error="Unauthorized: invalid API key")], 1, "error"),
            ([], 2, "error"),                                   # crash, no result frame
            ([], 0, "failed"),                                  # exit 0 without a result frame
        ]
        for frames, code, want in cases:
            with self.subTest(frames=frames, code=code):
                self.fake(qwen_frames(*frames), code)
                res, events, _ = qwen_run(self.mgr, self.tmp,
                                          task={"id": "t-%d-%d" % (code, len(frames)), "kind": "assigned",
                                                "title": "x", "input": "do it",
                                                "source": "github:o/r#issues:7@assigned"})
                self.assertEqual(res.outcome, want)
                if want != "done":
                    self.assertTrue(res.error, (frames, code))

    def test_a_finished_run_is_done_whatever_stderr_says(self):
        # qwen retried a 429 on the way but finished fine: "limit" would
        # drop the answer and re-run the whole task.
        ok = {"type": "result", "subtype": "success", "is_error": False,
              "result": "Done.", "num_turns": 2}
        self.assertEqual(w.qwen_outcome(0, ok, "[API Error: 429 Too Many Requests] retrying in 2s"),
                         ("done", ""))
        self.assertEqual(w.qwen_outcome(0, ok, "quota exceeded for this account"), ("done", ""))

    def test_error_message_from_result_then_stderr(self):
        self.fake(qwen_frames(qwen_result(error="connection refused")), 2)
        res, _, _ = qwen_run(self.mgr, self.tmp)
        self.assertEqual(res.error, "connection refused")
        # No result frame: fall back to the last stderr line... the fake
        # prints none, so the exit code is the message.
        self.fake([], 2)
        res, _, _ = qwen_run(self.mgr, self.tmp,
                             task={"id": "t10", "title": "x", "input": "hi"})
        self.assertIn("qwen exited 2", res.error)

    def test_no_endpoint_is_a_config_error(self):
        fq = self.fake(qwen_frames(qwen_result(result="ok")), 0)
        res, events, call = qwen_run(self.mgr, self.tmp, agent_cfg={"apiBase": ""})
        self.assertEqual(res.outcome, "failed")
        self.assertIn("endpoint", res.error)
        self.assertIsNone(call)  # no process was run
        self.assertTrue(any(t == "error" and "endpoint" in c for t, c in events))

    def test_no_turn_limit_or_model_omits_the_flags(self):
        self.fake(qwen_frames(qwen_result(result="ok")), 0)
        _, _, call = qwen_run(self.mgr, self.tmp, agent_cfg={"model": "", "maxTurns": -1})
        self.assertNotIn("--max-session-turns", call["argv"])
        self.assertNotIn("-m", call["argv"])

    def test_review_task_gets_no_git_token(self):
        self.fake(qwen_frames(qwen_result(result="ok")), 0)
        task = {"id": "t-rev", "kind": "review", "title": "x", "input": "do it",
                "source": "github:o/r#pull_requests:8@abc"}
        res, _, call = qwen_run(self.mgr, self.tmp, agent_cfg={"gitToken": "gt"}, task=task)
        self.assertEqual((res.outcome, res.answer), ("done", "ok"))
        self.assertIsNone(call["gh_token"])  # the engine may not push on a review
        # The endpoint login still goes along, in the env.
        self.assertEqual(call["openai_base"], "http://llm.local/v1")
        self.assertEqual(call["openai_key"], "llm-key")

    def test_nothing_is_written_into_the_repository(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        self.fake(qwen_frames(qwen_result(result="ok")), 0)
        a = agent(engine="qwen-code", apiBase="http://llm.local/v1", apiToken="llm-key")
        t = {"id": "t11", "title": "x", "input": "do it"}
        run = w.TaskRun(self.mgr, a, "sys", t, t["input"], repo, minutes=5)
        self.assertEqual(w.qwen_engine(run).outcome, "done")
        self.assertEqual(os.listdir(repo), [])

    def test_qwen_engine_needs_a_login(self):
        out = w.run_task(self.mgr, agent(engine="qwen-code"), "sys",
                         {"id": "t1", "title": "x", "input": "hi"})
        self.assertEqual(out, "failed")
        self.assertIn("needs a login", self.mgr.finished[-1][2])

    def test_qwen_is_a_registered_engine(self):
        self.assertIs(w.ENGINES["qwen-code"], w.qwen_engine)


class EngineTest(unittest.TestCase):
    def setUp(self):
        orig = dict(w.ENGINES)
        self.addCleanup(lambda: (w.ENGINES.clear(), w.ENGINES.update(orig)))
        self.mgr = RunTaskMgr()

    def run_task(self, engine, **cfg):
        w.ENGINES["fake"] = engine
        return w.run_task(self.mgr, agent(engine="fake", **cfg), "sys", {"id": "t1", "title": "x", "input": "do it"})

    def test_engine_gets_the_prompt_and_limits(self):
        seen = {}

        def fake(run):
            seen.update(prompt=run.prompt, system=run.system, workdir=run.workdir,
                        minutes=run.minutes, turns=run.max_turns)
            return w.EngineResult("done", answer="all good")
        self.assertEqual(self.run_task(fake, maxTurns=-1, taskMinutes=5), "done")
        self.assertEqual(seen, {"prompt": w.CHAT_PLAYBOOK + "\n\nThe message:\ndo it", "system": "sys",
                                "workdir": WS_DIR, "minutes": 5, "turns": None})
        self.assertEqual(self.mgr.finished[-1][1], "done")

    def test_outcomes(self):
        for outcome in ("failed", "error", "limit"):
            self.assertEqual(self.run_task(lambda run, o=outcome: w.EngineResult(o, error="nope")), outcome)
            self.assertEqual(self.mgr.finished[-1][1:], ("failed", "nope"))

        def crash(run):
            raise OSError("boom")
        self.assertEqual(self.run_task(crash), "error")

    def test_time_limit(self):
        def slow(run):
            run.deadline = time.monotonic() - 1  # as if the limit had passed
            run.check_time()
        self.assertEqual(self.run_task(slow, taskMinutes=7), "error")
        self.assertIn("time limit (7 min)", self.mgr.finished[-1][2])

    def test_review_task_answer_is_submitted_as_a_review(self):
        calls = []
        for name, fn in (("post_review", lambda a, src, ans: calls.append(("review", src, ans)) or "APPROVE"),
                         ("post_comment", lambda a, src, ans: calls.append(("comment", src, ans))),
                         ("prepare_task", lambda a, t: "context")):
            orig = getattr(w, name)
            setattr(w, name, fn)
            self.addCleanup(setattr, w, name, orig)
        w.ENGINES["fake"] = lambda run: w.EngineResult("done", answer="ok\nVERDICT: approve")
        for kind in ("review", "mention"):
            src = "github:o/r#pull_requests:5@x"
            w.run_task(self.mgr, agent(engine="fake"), "sys",
                       {"id": "t-" + kind, "kind": kind, "title": "x", "input": "go", "source": src})
        self.assertEqual([c[0] for c in calls], ["review", "comment"])

    def test_portal_messages_get_the_chat_playbook_and_git_tasks_do_not(self):
        prompts = []
        orig = w.prepare_task
        w.prepare_task = lambda a, t: "GIT CONTEXT"
        self.addCleanup(setattr, w, "prepare_task", orig)
        for name in ("post_comment", "post_review"):
            orig_fn = getattr(w, name)
            setattr(w, name, lambda *a: "COMMENT")
            self.addCleanup(setattr, w, name, orig_fn)
        w.ENGINES["fake"] = lambda run: prompts.append(run.prompt) or w.EngineResult("done", answer="hi")
        w.run_task(self.mgr, agent(engine="fake"), "sys", {"id": "c", "kind": "manual", "title": "Hello", "input": "Hello"})
        w.run_task(self.mgr, agent(engine="fake"), "sys", {"id": "m", "kind": "mention", "title": "x", "input": "ctx",
                                                           "source": "github:o/r#issues:3@t"})
        self.assertTrue(prompts[0].startswith(w.CHAT_PLAYBOOK) and prompts[0].endswith("The message:\nHello"))
        self.assertIn("Do not go looking for assigned issues", prompts[0])
        self.assertIn("Do not read credentials", prompts[0])
        self.assertEqual(prompts[1], "GIT CONTEXT\n\nctx")

    def test_unknown_engine_fails(self):
        out = w.run_task(self.mgr, agent(engine="nope"), "sys", {"id": "t1", "title": "x", "input": "hi"})
        self.assertEqual((out, self.mgr.finished[-1][1]), ("failed", "failed"))

    def test_usage_limits_are_retried(self):
        src = "github:o/r#issues:3@assigned"
        state = {"handled": [src]}
        w.after_git_task(MgrStub(), state, os.path.join(WS_DIR, "limit-state.json"), {"id": "t", "source": src}, "limit")
        self.assertNotIn(src, state["handled"])
        self.assertEqual(state["retries"][src], 1)


class RunProcessTest(unittest.TestCase):
    def run_obj(self, minutes=1):
        return w.TaskRun(MgrStub(), agent(), "sys", {"id": "t"}, "p", WS_DIR, minutes=minutes)

    def test_streams_stdout_and_keeps_stderr(self):
        lines = []
        code, err = w.run_process(self.run_obj(), ["sh", "-c", "cat; echo second; echo oops >&2; exit 3"],
                                  stdin_text="first\n", on_line=lines.append)
        self.assertEqual((code, lines, err), (3, ["first", "second"], "oops"))

    def test_killed_at_the_time_limit(self):
        run = self.run_obj()
        run.deadline = time.monotonic() + 0.5
        started = time.monotonic()
        with self.assertRaises(w.TaskTimeout):
            w.run_process(run, ["sh", "-c", "sleep 30 & sleep 30"])
        self.assertLess(time.monotonic() - started, 10)


class ExtraCaTest(unittest.TestCase):
    """setup_extra_ca: the extra bundle is trusted by everything the worker and
    its shell tool run, including the Node-based CLIs."""

    def test_sets_the_ca_env_for_python_git_curl_and_node(self):
        live = w.CA_BUNDLE
        live_before = open(live, "rb").read() if os.path.exists(live) else None
        with tempfile.TemporaryDirectory() as tmp:
            extra = os.path.join(tmp, "extra-ca.pem")
            bundle = os.path.join(tmp, "bundle.pem")
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                            "-keyout", os.devnull, "-out", extra, "-days", "1",
                            "-subj", "/CN=doppio-test"],
                           check=True, capture_output=True)
            old_ctx = w._ssl_ctx
            self.addCleanup(setattr, w, "_ssl_ctx", old_ctx)
            # patch.dict restores the environment on exit.
            with unittest.mock.patch.dict(os.environ, {"DOPPIO_EXTRA_CA": extra}):
                w.setup_extra_ca(bundle)
                for k in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
                          "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS"):
                    self.assertEqual(os.environ[k], bundle, k)
                self.assertIsNotNone(w._ssl_ctx)
                with open(bundle) as f, open(extra) as e:
                    self.assertTrue(f.read().endswith(e.read()))
        # The live bundle of a running worker is never touched.
        self.assertEqual(open(live, "rb").read() if os.path.exists(live) else None, live_before)


class ToolsTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(WS_DIR, "long.txt")
        with open(self.path, "w") as f:
            f.write("".join(f"line {i:04d} " + "x" * 40 + "\n" for i in range(1, 501)))

    def run_obj(self, kind="assigned"):
        t = {"id": "t-" + (kind or "plain"), "kind": kind, "title": "x", "input": "i",
             "source": "github:o/r#issues:7@assigned"}
        return w.TaskRun(MgrStub(), agent(), "sys", t, "p", WS_DIR)

    def test_read_file_in_parts(self):
        run = self.run_obj()
        out = w.execute_tool(run, "read_file", {"path": "long.txt"})
        self.assertIn("line 0001", out)
        self.assertRegex(out, r"\[lines 1-(\d+) of 500\. Read more with start_line=\d+\.\]$")
        nxt = int(re.search(r"start_line=(\d+)", out).group(1))
        out2 = w.execute_tool(run, "read_file", {"path": "long.txt", "start_line": nxt})
        self.assertTrue(out2.startswith(f"line {nxt:04d}"))
        tail = w.execute_tool(run, "read_file", {"path": "long.txt", "start_line": 495, "end_line": 600})
        self.assertIn("line 0500", tail)
        self.assertTrue(tail.endswith("[lines 495-500 of 500.]"))

    def test_short_file_is_returned_as_is(self):
        p = os.path.join(WS_DIR, "short.txt")
        with open(p, "w") as f:
            f.write("a\nb\n")
        self.assertEqual(w.execute_tool(self.run_obj(), "read_file", {"path": "short.txt"}), "a\nb\n")

    def test_bash_is_an_alias_of_shell(self):
        self.assertIn("hi", w.execute_tool(self.run_obj(), "bash", {"command": "echo hi"}))

    def test_shell_runs_through_the_user_drop(self):
        seen = []
        orig = w.engine_argv
        w.engine_argv = lambda argv: seen.append(argv) or argv
        self.addCleanup(setattr, w, "engine_argv", orig)
        w.execute_tool(self.run_obj(), "shell", {"command": "echo hi"})
        self.assertIn(["sh", "-c", "echo hi"], seen)

    def test_write_tools_are_refused_on_reviews_and_mentions(self):
        for kind in ("review", "mention"):
            for tool in ("write_file", "create_pr"):
                out = w.execute_tool(self.run_obj(kind), tool,
                                     {"path": "a.txt", "content": "x"}) if tool == "write_file" else \
                                     w.execute_tool(self.run_obj(kind), tool,
                                                    {"repo": "o/r", "head": "b", "base": "main",
                                                     "title": "t", "body": "b"})
                self.assertIn(tool, out)
                self.assertIn("not available for this task", out)

    def test_write_file_still_works_on_assigned_tasks(self):
        run = w.TaskRun(MgrStub(), agent(), "sys", {"id": "t-w"}, "p", WS_DIR)
        for path in ("tools-written.txt", os.path.join("nested", "tools-written.txt")):
            out = w.execute_tool(run, "write_file", {"path": path, "content": "ok"})
            self.assertIn("wrote 2 bytes", out)
            p = os.path.join(WS_DIR, path)
            with open(p) as f:
                self.assertEqual(f.read(), "ok")
            # At the workspace root too: the file must be the engine user's,
            # or its own shell cannot edit it.
            ids = w.engine_uid_gid()
            if ids:
                self.assertEqual(os.stat(p).st_uid, ids[0], path)


class EngineUserTest(unittest.TestCase):
    """The worker hands the engine per-task secrets: nothing on reviews and
    mentions, the git token on assigned issues and PRs."""

    def task_run(self, kind, **cfg):
        t = {"id": "t-" + (kind or "plain").lower(), "kind": kind, "title": "x", "input": "i",
             "source": "github:o/r#issues:7@assigned"}
        return w.TaskRun(MgrStub(), agent(**cfg), "sys", t, "p", WS_DIR)

    def test_engine_argv_drops_to_the_unprivileged_user(self):
        orig = w.engine_uid_gid
        w.engine_uid_gid = lambda: (1000, 1000)
        self.addCleanup(setattr, w, "engine_uid_gid", orig)
        self.assertEqual(w.engine_argv(["sh", "-c", "ls"]),
                         ["setpriv", "--reuid=1000", "--regid=1000", "--init-groups",
                          "--", "sh", "-c", "ls"])

    def test_engine_argv_is_plain_without_a_drop(self):
        orig = w.engine_uid_gid
        w.engine_uid_gid = lambda: None
        self.addCleanup(setattr, w, "engine_uid_gid", orig)
        self.assertEqual(w.engine_argv(["sh", "-c", "ls"]), ["sh", "-c", "ls"])

    def test_review_and_mention_tasks_are_readonly(self):
        for kind in ("review", "mention"):
            self.assertTrue(self.task_run(kind).readonly)
        for kind in ("assigned", "manual", None):
            self.assertFalse(self.task_run(kind).readonly)

    def test_engine_env_has_the_git_token_only_on_assigned_tasks(self):
        for kind, want in (("assigned", "t"), ("review", None), ("mention", None)):
            env = w.engine_env(self.task_run(kind))
            self.assertEqual(env.get("GIT_TOKEN"), want, kind)

    def test_engine_env_leaves_the_agent_secrets_paths_out(self):
        with unittest.mock.patch.dict(os.environ, {"AGENT_CONFIG": "/agent/state/config.json",
                                                   "AGENT_ACCOUNT": "/agent/state/account.json",
                                                   "A_SECRET_HANDED_TO_THE_WORKER": "hush",
                                                   "LC_ALL": "C.UTF-8"}):
            env = w.engine_env(self.task_run("assigned"))
        self.assertNotIn("AGENT_CONFIG", env)
        self.assertNotIn("AGENT_ACCOUNT", env)
        self.assertNotIn("A_SECRET_HANDED_TO_THE_WORKER", env)  # a whitelist, not a deny list
        self.assertTrue(env["HOME"].startswith(w.ENGINE_HOME_ROOT))
        for k in ("PATH", "LC_ALL"):
            self.assertIn(k, env)  # what the engines run on comes through

    def test_chown_to_engine_never_follows_the_engines_symlinks(self):
        calls = []
        orig_ids, orig_run = w.engine_uid_gid, w.subprocess.run
        w.engine_uid_gid = lambda: (1000, 1000)
        w.subprocess.run = lambda argv, **kw: calls.append(argv) or None
        self.addCleanup(setattr, w, "engine_uid_gid", orig_ids)
        self.addCleanup(setattr, w.subprocess, "run", orig_run)
        w.chown_to_engine(os.path.join(WS_DIR, "repos", "r"))
        self.assertEqual(calls, [["chown", "-R", "-h", "1000:1000", os.path.join(WS_DIR, "repos", "r")]])

    def test_engine_home_holds_credentials_only_when_the_task_may_push(self):
        home = self.task_run("assigned").engine_home()
        gitconfig = open(os.path.join(home, ".gitconfig")).read()
        self.assertIn("helper = store", gitconfig)
        with open(os.path.join(home, ".git-credentials")) as f:
            self.assertIn("x-access-token:t@github.com", f.read())
        self.assertEqual(os.stat(os.path.join(home, ".git-credentials")).st_mode & 0o777, 0o600)
        # Reviews and mentions: no credentials anywhere in the home.
        home = self.task_run("review").engine_home()
        self.assertFalse(os.path.exists(os.path.join(home, ".git-credentials")))
        self.assertNotIn("helper = store", open(os.path.join(home, ".gitconfig")).read())

    def test_cleanup_removes_the_home_and_its_credentials(self):
        run = self.task_run("assigned")
        home = run.engine_home()
        self.assertTrue(os.path.exists(os.path.join(home, ".git-credentials")))
        w.cleanup_engine_home(run)
        self.assertFalse(os.path.exists(home))
        w.cleanup_engine_home(run)  # twice: no error

    def test_can_push_needs_a_source(self):
        self.assertFalse(w.can_push({"kind": "assigned"}))
        self.assertTrue(w.can_push({"kind": "assigned", "source": "github:o/r#issues:7@x"}))
        self.assertFalse(w.can_push({"kind": "assigned", "source": ""}))


class SetupGitTest(unittest.TestCase):
    def config(self, home):
        out = subprocess.run(["git", "config", "--global", "--list"], check=True,
                             capture_output=True, text=True, env=dict(os.environ, HOME=home))
        return out.stdout

    def test_a_token_configures_identity_and_credentials(self):
        with tempfile.TemporaryDirectory() as home:
            with unittest.mock.patch.dict(os.environ, {"HOME": home}):
                w.setup_git(agent())
            cfg = self.config(home)
            self.assertIn("user.name=bot", cfg)
            self.assertIn("credential.helper=store --file=", cfg)
            cred = os.path.join(home, ".git-credentials")
            self.assertIn("x-access-token:t@github.com", open(cred).read())

    def test_without_a_token_no_credential_store_is_configured(self):
        with tempfile.TemporaryDirectory() as home:
            with unittest.mock.patch.dict(os.environ, {"HOME": home}):
                w.setup_git(agent(gitToken=""))
            cfg = self.config(home)
            self.assertNotIn("credential.helper", cfg)
            self.assertNotIn("user.name=", cfg)
            self.assertFalse(os.path.exists(os.path.join(home, ".git-credentials")))
            self.assertIn("init.defaultbranch=main", cfg)  # the one unconditional setting



class SourceTest(unittest.TestCase):
    def test_parse_source_keeps_colons_in_suffix(self):
        self.assertEqual(w.parse_source("github:o/r#issues:12@2026-11-05T11:00:00Z"),
                         ("github", "o/r", "issues", "12"))

    def test_task_trigger(self):
        self.assertEqual(w.task_trigger({"kind": "assigned", "source": "github:o/r#issues:1"}), "assigned_issues")
        self.assertEqual(w.task_trigger({"kind": "assigned", "source": "github:o/r#pull_requests:1"}), "assigned_prs")
        self.assertEqual(w.task_trigger({"kind": "review", "source": "github:o/r#pull_requests:1"}), "review_requests")
        self.assertIsNone(w.task_trigger({"kind": "manual"}))

    def test_issue_branch(self):
        self.assertEqual(w.issue_branch(agent(gitLogin="@Bot"), 10, "CI checks for migrations!"),
                         "bot/10-ci-checks-for-migrations")


class ReviewVerdictTest(Patched):
    SRC = "github:o/r#pull_requests:31@abc"

    def test_split_verdict(self):
        self.assertEqual(w.split_verdict("Looks good.\n\nVERDICT: approve"), ("Looks good.", "APPROVE"))
        self.assertEqual(w.split_verdict("Fix x.\n**Verdict:** request changes — see above"), ("Fix x.", "REQUEST_CHANGES"))
        self.assertEqual(w.split_verdict("A question.\nverdict: comment"), ("A question.", "COMMENT"))
        # No verdict: a plain comment review, body untouched.
        self.assertEqual(w.split_verdict("Just notes.\n"), ("Just notes.", "COMMENT"))
        # The last verdict line wins; earlier ones are kept in the body.
        body, event = w.split_verdict("VERDICT: request changes was my first take.\nNow fine.\nVERDICT: approve")
        self.assertEqual(event, "APPROVE")
        self.assertIn("first take", body)

    def test_only_the_text_after_the_review_line_is_posted(self):
        answer = ("Spot check passed. Review done.\n\nREVIEW:\nLooks good: the fix is tested.\n\n"
                  "- `a.py:3` (nit): a typo.\n\nVERDICT: approve")
        self.assertEqual(w.split_verdict(answer),
                         ("Looks good: the fix is tested.\n\n- `a.py:3` (nit): a typo.", "APPROVE"))
        # Text on the marker line itself is kept; markdown around the marker is fine.
        self.assertEqual(w.split_verdict("notes\n**REVIEW:** Fine.\nVERDICT: approve"), ("Fine.", "APPROVE"))
        # The last marker wins.
        self.assertEqual(w.split_verdict("REVIEW: draft\nREVIEW:\nFinal.\nVERDICT: comment"),
                         ("Final.", "COMMENT"))
        # Only an upper-case marker line counts; prose mentioning a review doesn't.
        self.assertEqual(w.split_verdict("Review: the code is fine.\nVERDICT: approve"),
                         ("Review: the code is fine.", "APPROVE"))
        # A marker with nothing after it doesn't throw the review away.
        self.assertEqual(w.split_verdict("All good.\nREVIEW:\nVERDICT: approve"),
                         ("All good.", "APPROVE"))

    def test_review_is_submitted_with_the_verdict(self):
        gh = self.use({r"/repos/o/r/pulls/31/reviews": {"id": 1}})
        self.assertEqual(w.post_review(agent(), self.SRC, "All good.\nVERDICT: approve"), "APPROVE")
        self.assertEqual(gh.calls, [("POST", API + "/repos/o/r/pulls/31/reviews",
                                     {"body": "All good.", "event": "APPROVE"})])

    def test_refused_approval_falls_back_to_a_comment_review(self):
        def reviews(path, calls=[]):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("HTTP 422: Can not approve your own pull request")
            return {"id": 2}
        gh = self.use({r"/repos/o/r/pulls/31/reviews": reviews})
        self.assertEqual(w.post_review(agent(), self.SRC, "Fine.\nVERDICT: approve"), "COMMENT")
        self.assertEqual([c[2]["event"] for c in gh.calls], ["APPROVE", "COMMENT"])

    def test_review_playbook_asks_for_a_verdict(self):
        self.assertIn("VERDICT: approve", w.PLAYBOOKS["review_requests"])
        self.assertIn("VERDICT: request changes", w.PLAYBOOKS["review_requests"])
        self.assertIn("`REVIEW:`", w.PLAYBOOKS["review_requests"])


class StatusLabelTest(Patched):
    SRC = "github:o/r#issues:84@2026-11-17T03:26:49Z"
    PALAZZO = ["bug", "question", "ready", "in-progress", "needs-review", "blocked", "on-hold"]
    LAGUNA = ["status:ready", "status:triage", "status:in-progress", "status:blocked"]

    def repo(self, labels, on_item):
        return self.use({
            r"/repos/o/r/labels\?.*": lambda p: [{"name": n} for n in labels] if p.endswith("page=1") else [],
            r"/repos/o/r/issues/84": {"labels": [{"name": n} for n in on_item]},
            r"/repos/o/r/issues/84/labels(/.*)?": [],
        })

    def changes(self, gh):
        return [(m, u.replace(API + "/repos/o/r/issues/84/labels", ""), b) for m, u, b in gh.calls
                if m in ("POST", "DELETE")]

    def test_label_status_reads_both_namings(self):
        self.assertEqual([w.label_status(n) for n in ("ready", "status:ready", "Status: In-Progress", "status:triage", "bug")],
                         ["ready", "ready", "in-progress", None, None])

    def test_plain_labels_are_written_and_other_status_labels_removed(self):
        gh = self.repo(self.PALAZZO, ["milestone", "ready", "status:ready"])
        self.assertEqual(w.set_status(agent(), self.SRC, "in-progress"), "in-progress")
        self.assertEqual(self.changes(gh), [("POST", "", {"labels": ["in-progress"]}),
                                            ("DELETE", "/ready", None), ("DELETE", "/status%3Aready", None)])

    def test_prefixed_labels_are_written_when_that_is_what_the_repo_has(self):
        gh = self.repo(self.LAGUNA, ["status:in-progress"])
        self.assertEqual(w.set_status(agent(), self.SRC, "blocked"), "status:blocked")
        self.assertEqual(self.changes(gh), [("POST", "", {"labels": ["status:blocked"]}),
                                            ("DELETE", "/status%3Ain-progress", None)])

    def test_plain_names_win_when_a_repo_has_both(self):
        self.repo(["status:ready", "ready", "blocked", "status:blocked"], [])
        self.assertEqual(w.repo_status_labels(agent(), "o/r"), {"ready": "ready", "blocked": "blocked"})

    def test_repos_without_status_labels_are_left_alone(self):
        # GitHub's default labels include "question": without a ready label it is not a status label.
        gh = self.repo(["bug", "question", "enhancement"], [])
        self.assertEqual(w.set_status(agent(), self.SRC, "question"), "")
        # A status the repo has no label for changes nothing either.
        gh2 = self.repo(self.LAGUNA, ["status:in-progress"])
        self.assertEqual(w.set_status(agent(), self.SRC, "needs-review"), "")
        self.assertEqual(self.changes(gh) + self.changes(gh2), [])

    def test_split_status(self):
        self.assertEqual(w.split_status("Done: https://github.com/o/r/pull/9\n\nSTATUS: needs-review"),
                         ("Done: https://github.com/o/r/pull/9", "needs-review"))
        self.assertEqual(w.split_status("Which one?\n**Status:** on hold"), ("Which one?", "on-hold"))
        self.assertEqual(w.split_status("STATUS: question at first\nNo, stuck.\nSTATUS: blocked")[1], "blocked")
        # No status line: a pull request link means it is ready for review, otherwise it waits on the owner.
        self.assertEqual(w.split_status("Opened https://github.com/o/r/pull/9"),
                         ("Opened https://github.com/o/r/pull/9", "needs-review"))
        self.assertEqual(w.split_status("Should this go in contract/?"), ("Should this go in contract/?", "question"))

    def test_assigned_task_labels_in_progress_then_its_status(self):
        calls = []
        for name, fn in (("set_status", lambda a, src, st: calls.append(st) or st),
                         ("post_comment", lambda a, src, ans: calls.append(("comment", ans))),
                         ("prepare_task", lambda a, t: "context")):
            orig = getattr(w, name)
            setattr(w, name, fn)
            self.addCleanup(setattr, w, name, orig)
        orig = dict(w.ENGINES)
        self.addCleanup(lambda: (w.ENGINES.clear(), w.ENGINES.update(orig)))
        mgr = RunTaskMgr()
        task = {"id": "t", "kind": "assigned", "title": "x", "input": "go", "source": self.SRC}
        w.ENGINES["fake"] = lambda run: w.EngineResult("done", answer="Which file?\nSTATUS: question")
        self.assertEqual(w.run_task(mgr, agent(engine="fake"), "sys", task), "done")
        self.assertEqual(calls, ["in-progress", ("comment", "Which file?"), "question"])
        # A task that ran and failed is blocked; one that will be retried stays in progress.
        for outcome, want in (("failed", ["in-progress", "blocked"]), ("error", ["in-progress"])):
            calls.clear()
            w.ENGINES["fake"] = lambda run, o=outcome: w.EngineResult(o, error="nope")
            w.run_task(mgr, agent(engine="fake"), "sys", task)
            self.assertEqual(calls, want)
        # Giving up after the last retry blocks it too.
        calls.clear()
        state = {"retries": {self.SRC: w.MAX_TASK_ATTEMPTS - 1}}
        w.after_git_task(MgrStub(), state, os.path.join(WS_DIR, "label-state.json"), task, "error", agent())
        self.assertEqual(calls, ["blocked"])
        # Reviews and mentions don't touch labels.
        calls.clear()
        w.ENGINES["fake"] = lambda run: w.EngineResult("done", answer="Sure.")
        w.run_task(mgr, agent(engine="fake"), "sys", dict(task, kind="mention"))
        self.assertEqual(calls, [("comment", "Sure.")])

    def test_assigned_playbooks_ask_for_a_status(self):
        for trigger in ("assigned_issues", "assigned_prs"):
            self.assertIn("STATUS: needs-review", w.PLAYBOOKS[trigger])
            self.assertIn("STATUS: blocked", w.PLAYBOOKS[trigger])


class ClosedItemTest(Patched):
    SRC = "github:o/r#pull_requests:8@abc"

    def setUp(self):
        w.item_closed = REAL_ITEM_CLOSED
        self.addCleanup(setattr, w, "item_closed", lambda agent, t: "")
        self.posted = []
        for name, fn in (("post_comment", lambda a, src, ans: self.posted.append(ans)),
                         ("post_review", lambda a, src, ans: self.posted.append(ans) or "COMMENT"),
                         ("set_status", lambda a, src, st: ""),
                         ("prepare_task", lambda a, t: "context")):
            orig = getattr(w, name)
            setattr(w, name, fn)
            self.addCleanup(setattr, w, name, orig)
        orig = dict(w.ENGINES)
        self.addCleanup(lambda: (w.ENGINES.clear(), w.ENGINES.update(orig)))
        self.ran = []
        w.ENGINES["fake"] = lambda run: self.ran.append(1) or w.EngineResult("done", answer="LGTM")

    def item(self, **pr):
        self.use({r"/repos/o/r/pulls/8": dict(PR, **pr), r"/repos/o/r/issues/7": dict(ISSUE, **pr)})

    def test_item_state(self):
        t = {"source": self.SRC}
        for fields, want in (({}, ""), ({"state": "closed", "merged": True}, "merged"),
                             ({"state": "closed", "merged": False}, "closed")):
            self.item(**fields)
            self.assertEqual(w.item_closed(agent(), t), want, fields)
        self.item(state="closed")
        self.assertEqual(w.item_closed(agent(), {"source": "github:o/r#issues:7@assigned"}), "closed")
        # GitLab states.
        orig = w.gl_req
        self.addCleanup(setattr, w, "gl_req", orig)
        for st, want in (("opened", ""), ("merged", "merged"), ("closed", "closed")):
            w.gl_req = lambda a, m, p, b=None, st=st: {"state": st}
            self.assertEqual(w.item_closed(agent(gitProvider="gitlab"), {"source": "gitlab:g/p#merge_requests:3"}), want)
        # A failed lookup lets the task go ahead.
        self.use({})
        self.assertEqual(w.item_closed(agent(), t), "")

    def test_closed_items_are_skipped_before_the_engine_runs(self):
        self.item(state="closed", merged=True)
        mgr = RunTaskMgr()
        task = {"id": "t", "kind": "review", "title": "x", "input": "go", "source": self.SRC}
        self.assertEqual(w.run_task(mgr, agent(engine="fake"), "sys", task), "skipped")
        self.assertEqual((self.ran, self.posted), ([], []))
        self.assertEqual(mgr.finished, [("t", "skipped", "")])
        self.assertIn("was merged", mgr.events[-1][1])
        # Not retried, unlike a failed attempt.
        state = {"handled": [self.SRC]}
        w.after_git_task(MgrStub(), state, os.path.join(WS_DIR, "closed-state.json"), task, "skipped")
        self.assertIn(self.SRC, state["handled"])

    def test_items_closed_while_the_engine_works_get_no_answer(self):
        states = iter([{}, {"state": "closed"}])
        self.use({r"/repos/o/r/pulls/8": lambda p: dict(PR, **next(states))})
        mgr = RunTaskMgr()
        task = {"id": "t", "kind": "mention", "title": "x", "input": "go", "source": self.SRC}
        self.assertEqual(w.run_task(mgr, agent(engine="fake"), "sys", task), "skipped")
        self.assertEqual((self.ran, self.posted), ([1], []))
        self.assertEqual(mgr.finished[-1][1], "skipped")

    def test_open_items_are_answered(self):
        self.item()
        mgr = RunTaskMgr()
        task = {"id": "t", "kind": "mention", "title": "x", "input": "go", "source": self.SRC}
        self.assertEqual(w.run_task(mgr, agent(engine="fake"), "sys", task), "done")
        self.assertEqual(self.posted, ["LGTM"])


class RetryTest(unittest.TestCase):
    def setUp(self):
        orig = w.llm_call
        self.addCleanup(setattr, w, "llm_call", orig)
        self.path = os.path.join(WS_DIR, "retry-state.json")

    def run_with(self, reply):
        w.llm_call = reply
        mgr = RunTaskMgr()
        out = w.run_task(mgr, agent(maxTurns=1, toolCallMode="text"), "sys",
                         {"id": "t1", "title": "x", "input": "hi"})
        return out, mgr

    @staticmethod
    def text_reply(text):
        return lambda *a, **k: w.Reply(text)

    def test_run_task_outcomes(self):
        def broken(*a):
            raise RuntimeError("HTTP 401 from https://llm/v1/chat/completions")
        self.assertEqual(self.run_with(broken)[0], "error")
        self.assertEqual(self.run_with(self.text_reply('```json\n{"tool":"read_file","path":"x"}\n```'))[0], "failed")
        out, mgr = self.run_with(self.text_reply("all good"))
        self.assertEqual((out, mgr.finished[-1][1]), ("done", "done"))

    def test_errors_are_retried_then_given_up_until_restart(self):
        src = "github:o/r#pull_requests:20@abc"
        state = {"handled": [src, "other"]}
        mgr = MgrStub()
        t = {"id": "t1", "source": src}
        for attempt in range(1, w.MAX_TASK_ATTEMPTS):
            state["handled"].append(src)  # the next check re-created it
            w.after_git_task(mgr, state, self.path, t, "error")
            self.assertNotIn(src, state["handled"], f"attempt {attempt} should be retried")
        state["handled"].append(src)
        w.after_git_task(mgr, state, self.path, t, "error")
        self.assertIn(src, state["handled"])  # given up
        self.assertIn("giving up", mgr.events[-1][1])
        # A restart grants another round.
        self.assertEqual(w.reset_given_up(state), [src])
        self.assertNotIn(src, state["handled"])
        self.assertIn("other", state["handled"])
        # Success clears the count.
        w.after_git_task(mgr, state, self.path, t, "done")
        self.assertNotIn(src, state["retries"])

    def test_tasks_that_ran_and_failed_or_manual_tasks_are_not_retried(self):
        src = "github:o/r#issues:7@assigned"
        state = {"handled": [src]}
        w.after_git_task(MgrStub(), state, self.path, {"id": "t1", "source": src}, "failed")
        self.assertIn(src, state["handled"])
        w.after_git_task(MgrStub(), state, self.path, {"id": "t2"}, "error")  # manual: no source
        self.assertEqual(state.get("retries", {}), {})


def sh(*args, cwd=None):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)


class PrepareTaskTest(Patched):
    """prepare_task against a real (local, bare) origin."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="doppio-origin-")
        self.origin = os.path.join(self.tmp, "r.git")
        seed = os.path.join(self.tmp, "seed")
        sh("git", "init", "-q", "-b", "main", seed)
        for name, text in {"README.md": "# r\n", "AGENTS.md": "Run make test.\n",
                           "docs/design.md": "design\n", "pkg/CONTRIBUTING.md": "pkg rules\n"}.items():
            os.makedirs(os.path.dirname(os.path.join(seed, name)), exist_ok=True)
            with open(os.path.join(seed, name), "w") as f:
                f.write(text)
        sh("git", "add", "-A", cwd=seed)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init", cwd=seed)
        sh("git", "clone", "-q", "--bare", seed, self.origin)
        # A PR head, the way GitHub exposes it.
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "pr", cwd=seed)
        sh("git", "push", "-q", self.origin, "HEAD:refs/pull/8/head", cwd=seed)
        orig = w.clone_url
        w.clone_url = lambda agent, repo: self.origin
        self.addCleanup(setattr, w, "clone_url", orig)
        # Each test names its own checkouts: start from none.
        shutil.rmtree(os.path.join(WS_DIR, "repos"), ignore_errors=True)

    def test_assigned_issue_gets_branch_playbook_and_guidance(self):
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        text = w.prepare_task(agent(), {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7@assigned"})
        repo_dir = os.path.join(WS_DIR, "repos", "r")
        self.assertEqual(w.git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD"), "bot/7-add-ci")
        self.assertIn("Your job: implement this issue", text)
        self.assertIn("Closes #7", text)
        self.assertIn("base `main`", text)
        self.assertIn("--- AGENTS.md ---\nRun make test.", text)
        self.assertIn("--- README.md ---", text)
        self.assertIn("--- pkg/CONTRIBUTING.md ---", text)
        self.assertIn("docs/design.md", text)  # listed, not inlined
        self.assertNotIn("--- docs/design.md", text)

    def test_records_the_session_and_the_resume_context(self):
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        t = {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7@assigned"}
        text = w.prepare_task(agent(), t)
        self.assertEqual(t["_session"], "write:github:o/r:branch:bot/7-add-ci")
        # A resumed session gets the playbook and the workspace, not the guidance again.
        self.assertTrue(text.startswith(t["_resume_context"]))
        self.assertIn("Your job: implement this issue", t["_resume_context"])
        self.assertNotIn("AGENTS.md", t["_resume_context"])
        self.use({r"/repos/o/r/pulls/8": {"base": {"ref": "main"}, "head": {"ref": "fix"}}})
        t = {"id": "t2", "kind": "review", "source": "github:o/r#pull_requests:8@abc"}
        w.prepare_task(agent(), t)
        self.assertEqual(t["_session"], "read:github:o/r:pr8")

    def test_codex_is_not_sent_the_agents_md_it_loads_itself(self):
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        t = {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7@assigned"}
        text = w.prepare_task(agent(engine="codex"), t)
        self.assertIn("--- AGENTS.md (already in your instructions: do not read it again) ---", text)
        self.assertNotIn("Run make test.", text)
        self.assertIn("--- pkg/CONTRIBUTING.md ---", text)  # not loaded by codex: still sent
        self.assertIn("--- README.md ---", text)
        # Vibe ignores AGENTS.md in an untrusted folder: it gets it inline.
        text = w.prepare_task(agent(engine="vibe"), dict(t, id="t2"))
        self.assertIn("--- AGENTS.md ---\nRun make test.", text)

    def test_context_rules_for_codex_and_vibe_only(self):
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        for engine, want in (("codex", True), ("vibe", True), ("doppio", False), ("qwen-code", False)):
            with self.subTest(engine=engine):
                t = {"id": "t-" + engine, "kind": "assigned", "source": "github:o/r#issues:7@assigned"}
                text = w.prepare_task(agent(engine=engine), t)
                self.assertEqual(w.CONTEXT_RULES in text, want)
                self.assertEqual(w.CONTEXT_RULES in t["_resume_context"], want)  # resumes keep them

    def test_clone_is_reused_and_local_default_branch_fast_forwarded(self):
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        w.prepare_task(agent(), {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7"})
        repo_dir = os.path.join(WS_DIR, "repos", "r")
        marker = os.path.join(repo_dir, ".git", "kept")
        open(marker, "w").close()
        # main moves on upstream while the agent sits on its issue branch.
        sh("git", "push", "-q", self.origin, "HEAD:main", cwd=os.path.join(self.tmp, "seed"))
        self.use({r"/repos/o/r/pulls/8": {"base": {"ref": "main"}, "head": {"ref": "fix"}}})
        w.prepare_task(agent(), {"id": "t2", "kind": "review", "source": "github:o/r#pull_requests:8@abc"})
        self.assertTrue(os.path.exists(marker))  # same clone, not a new one
        self.assertEqual(w.git(repo_dir, "rev-parse", "main"), w.git(repo_dir, "rev-parse", "origin/main"))

    def test_local_default_branch_fast_forwarded_when_checked_out(self):
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        w.prepare_task(agent(), {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7"})
        repo_dir = os.path.join(WS_DIR, "repos", "r")
        w.git(repo_dir, "checkout", "-q", "main")  # the agent left it on main
        sh("git", "push", "-q", self.origin, "HEAD:main", cwd=os.path.join(self.tmp, "seed"))
        w.prepare_task(agent(), {"id": "t2", "kind": "assigned", "source": "github:o/r#issues:7"})
        self.assertEqual(w.git(repo_dir, "rev-parse", "main"), w.git(repo_dir, "rev-parse", "origin/main"))

    def test_diverged_local_default_branch_is_left_alone(self):
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        w.prepare_task(agent(), {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7"})
        repo_dir = os.path.join(WS_DIR, "repos", "r")
        branch = w.git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD")
        # A local-only commit on main, then origin moves on: the two diverge.
        w.git(repo_dir, "checkout", "-q", "main")
        w.git(repo_dir, "commit", "-q", "--allow-empty", "-m", "local only")
        local = w.git(repo_dir, "rev-parse", "main")
        sh("git", "push", "-q", self.origin, "HEAD:main", cwd=os.path.join(self.tmp, "seed"))
        w.git(repo_dir, "fetch", "-q", "origin")
        for on in ("main", branch):  # checked out (merge --ff-only) and not (update-ref)
            w.git(repo_dir, "checkout", "-q", on)
            w.fast_forward_default(repo_dir, "main")
            self.assertEqual(w.git(repo_dir, "rev-parse", "main"), local, f"HEAD on {on}")

    def test_same_name_other_owner_gets_its_own_clone(self):
        other = os.path.join(WS_DIR, "repos", "r")
        sh("git", "init", "-q", other)
        sh("git", "-C", other, "remote", "add", "origin", "https://github.com/someone/r.git")
        w.clone_url = lambda agent, repo: f"https://github.com/{repo}.git"  # setUp's points at the local origin
        self.assertEqual(w.repo_path(agent(), "o/r"), os.path.join(WS_DIR, "repos", "o-r"))
        # Its own clone stays where it is.
        self.assertEqual(w.repo_path(agent(), "someone/r"), other)
        # The fallback is checked too: repos/o-r holding x/o-r moves on to o-r-2.
        taken = os.path.join(WS_DIR, "repos", "o-r")
        sh("git", "init", "-q", taken)
        self.addCleanup(shutil.rmtree, taken, True)
        sh("git", "-C", taken, "remote", "add", "origin", "https://github.com/x/o-r.git")
        self.assertEqual(w.repo_path(agent(), "o/r"), os.path.join(WS_DIR, "repos", "o-r-2"))
        self.assertEqual(w.repo_path(agent(), "x/o-r"), taken)

    def test_prepare_keeps_root_git_out_of_the_engine_s_checkout(self):
        """A checkout's .git was written by the engine user during its task;
        its config can make git run commands (url.*.insteadOf with ext::,
        credential.helper = !…). The worker's git, the only git that knows
        the token, must never run in the checkout: the checkout is updated
        from the root-owned mirror, as the engine user."""
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        w.prepare_task(agent(), {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7"})
        repo_dir = os.path.join(WS_DIR, "repos", "r")
        mirror = w.mirror_path("o/r")
        # Plant what a steered engine can: config that runs a command for
        # any git trusting this .git while talking to upstream.
        pwned = os.path.join(self.tmp, "PWNED")
        sh("git", "-C", repo_dir, "config", "protocol.ext.allow", "always")
        sh("git", "-C", repo_dir, "config",
           f"url.ext::sh -c touch% {pwned}% >&2% ;% false.insteadOf", self.origin)
        sh("git", "-C", repo_dir, "config", "credential.helper", f"!touch {pwned}2")
        # Upstream moves on, so the next prepare has to fetch.
        sh("git", "push", "-q", self.origin, "HEAD:main", cwd=os.path.join(self.tmp, "seed"))
        # Everything the next prepare runs, split in two: through the engine
        # drop (engine_argv) and straight from the worker (root with a drop).
        all_argv, via_engine = [], []
        orig_run, orig_engine = w.subprocess.run, w.engine_argv
        def run_spy(argv, **kw):
            all_argv.append(tuple(argv))
            return orig_run(argv, **kw)
        def engine_spy(argv):
            out = orig_engine(argv)
            via_engine.append(tuple(out))
            return out
        w.subprocess.run, w.engine_argv = run_spy, engine_spy
        try:
            w.prepare_task(agent(), {"id": "t2", "kind": "assigned", "source": "github:o/r#issues:7"})
        finally:
            w.subprocess.run, w.engine_argv = orig_run, orig_engine
        # Neither payload ran: no root git met the poisoned config.
        self.assertFalse(os.path.exists(pwned))
        self.assertFalse(os.path.exists(pwned + "2"))
        # The worker's own git ran, and only in the mirror.
        root_argv = set(all_argv) - set(via_engine)
        self.assertTrue(root_argv)  # the mirror fetches happened
        for argv in root_argv:
            self.assertNotIn(repo_dir, argv)
            self.assertIn(mirror, argv)
        # The checkout did move: its engine fetched the mirror.
        self.assertEqual(w.git(repo_dir, "rev-parse", "origin/main"),
                         w.root_git(mirror, "rev-parse", "main"))

    def test_checkout_is_cloned_from_the_mirror_without_hardlinks(self):
        """A hardlinked object would be the mirror's own inode: the next
        task's chown of the checkout would hand it to the engine user."""
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        cmds = []
        orig_run = w.subprocess.run
        def run_spy(argv, **kw):
            cmds.append(list(argv))
            return orig_run(argv, **kw)
        w.subprocess.run = run_spy
        try:
            w.prepare_task(agent(), {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7"})
        finally:
            w.subprocess.run = orig_run
        clones = [c for c in cmds if "clone" in c]
        self.assertEqual(len(clones), 1)
        self.assertIn("--no-hardlinks", clones[0])
        self.assertIn(w.mirror_path("o/r"), clones[0])

    def test_mirror_is_redone_when_the_clone_url_changes(self):
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        w.prepare_task(agent(), {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7"})
        mirror = w.mirror_path("o/r")
        # The same repo later answers at another base URL (a moved GitLab).
        moved = os.path.join(self.tmp, "moved.git")
        sh("git", "clone", "-q", "--bare", self.origin, moved)
        w.clone_url = lambda agent, repo: moved
        w.prepare_task(agent(), {"id": "t2", "kind": "assigned", "source": "github:o/r#issues:7"})
        self.assertEqual(w.root_git(mirror, "config", "--get", "remote.doppio.url"), moved)

    def test_git_in_a_checkout_runs_through_the_engine_drop(self):
        seen = []
        orig = w.engine_argv
        w.engine_argv = lambda argv: seen.append(argv) or argv
        self.addCleanup(setattr, w, "engine_argv", orig)
        w.git(WS_DIR, "status", "--porcelain", check=False)  # not even a repo: must not raise
        self.assertEqual(seen, [["git", "-C", WS_DIR, "status", "--porcelain"]])

    def test_review_checks_out_pr_head_and_stashes_leftovers(self):
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        w.prepare_task(agent(), {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7"})
        repo_dir = os.path.join(WS_DIR, "repos", "r")
        with open(os.path.join(repo_dir, "scratch.txt"), "w") as f:
            f.write("leftover")
        self.use({r"/repos/o/r/pulls/8": {"base": {"ref": "main"}, "head": {"ref": "fix"}}})
        text = w.prepare_task(agent(), {"id": "t2", "kind": "review", "source": "github:o/r#pull_requests:8@abc"})
        self.assertEqual(w.git(repo_dir, "log", "-1", "--format=%s"), "pr")
        self.assertIn("leftovers before task t2", w.git(repo_dir, "stash", "list"))
        self.assertIn("Your job: review this pull request", text)
        self.assertIn("Do not commit, push", text)
        self.assertIn("scratch files (helper scripts, notes) under /tmp", text)

    def test_review_prompt_carries_ci_results(self):
        sha = "5bac782215053f034fa4252bef0bdcc041c6bebd"
        fake = self.use({
            r"/repos/o/r/pulls/8": {"base": {"ref": "main"}, "head": {"ref": "fix", "sha": sha}},
            rf"/repos/o/r/commits/{sha}/check-runs\?per_page=100&page=1": {"check_runs": [
                {"name": "Python", "status": "completed", "conclusion": "success"},
                {"name": "Go", "status": "completed", "conclusion": "failure",
                 "output": {"title": "go vet: 2 problems"}},
                {"name": "Frontend", "status": "in_progress", "conclusion": None},
            ]},
            rf"/repos/o/r/commits/{sha}/status\?per_page=100&page=1": {"statuses": [
                {"context": "ci/legacy", "state": "success", "description": "ok"}]},
        })
        text = w.prepare_task(agent(), {"id": "t2", "kind": "review", "source": "github:o/r#pull_requests:8@abc"})
        self.assertIn("CI on the head commit `5bac782`", text)
        self.assertIn("4 checks, 1 failed, 1 pending, 2 passed", text)
        # Failures lead, then pending, then the rest.
        ci = text[text.index("CI on the head commit"):]
        self.assertLess(ci.index("- Go: failure (go vet: 2 problems)"), ci.index("- Frontend: in_progress"))
        self.assertLess(ci.index("- Frontend: in_progress"), ci.index("- Python: success"))
        self.assertIn("- ci/legacy: success (ok)", ci)
        self.assertIn("rely on these results", ci)
        self.assertTrue(any("/check-runs" in url for _, url, _ in fake.calls))

    def test_ci_fetch_failure_does_not_block_the_task(self):
        sha = "a" * 40
        def denied(path):
            raise RuntimeError("HTTP 403 from https://api.github.com/...: Resource not accessible")
        self.use({r"/repos/o/r/pulls/8": {"base": {"ref": "main"}, "head": {"ref": "fix", "sha": sha}},
                  r"/repos/o/r/commits/a+/check-runs.*": denied})
        text = w.prepare_task(agent(), {"id": "t2", "kind": "review", "source": "github:o/r#pull_requests:8@abc"})
        self.assertIn("Your job: review this pull request", text)
        self.assertIn("`aaaaaaa`: could not be fetched (HTTP 403", text)

    def test_assigned_issue_gets_no_ci_section(self):
        fake = self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?.*": []})
        text = w.prepare_task(agent(), {"id": "t1", "kind": "assigned", "source": "github:o/r#issues:7"})
        self.assertNotIn("CI on the head commit", text)
        self.assertFalse(any("/commits/" in url for _, url, _ in fake.calls))


class CIResultsTest(unittest.TestCase):
    def test_gitlab_pipeline_jobs(self):
        calls = []
        def gl(agent, method, path, body=None):
            calls.append(path)
            if "/bridges" in path:
                return []
            return [{"stage": "test", "name": "pytest", "status": "failed"},
                    {"stage": "lint", "name": "ruff", "status": "success"}]
        orig = w.gl_req
        w.gl_req = gl
        self.addCleanup(setattr, w, "gl_req", orig)
        text = w.ci_results(agent(gitProvider="gitlab"), "gitlab", "g/p",
                            {"sha": "b" * 40, "head_pipeline": {"id": 99, "status": "failed"}})
        self.assertEqual(calls, ["/api/v4/projects/g%2Fp/pipelines/99/jobs?per_page=100&page=1",
                                 "/api/v4/projects/g%2Fp/pipelines/99/bridges?per_page=100&page=1"])
        self.assertIn("3 checks, 2 failed, 1 passed", text)
        self.assertIn("- pipeline: failed", text)
        self.assertLess(text.index("test: pytest: failed"), text.index("lint: ruff: success"))

    def _gh(self, routes):
        fake = FakeGitHub(routes)
        orig = w.gh_req
        w.gh_req = fake
        self.addCleanup(setattr, w, "gh_req", orig)
        return fake

    def test_failure_on_a_later_page_counts(self):
        ok = {"status": "completed", "conclusion": "success"}
        page1 = [dict(ok, name=f"ok{i:03d}") for i in range(100)]
        page2 = [dict(ok, name="ok100"), {"name": "late", "status": "completed", "conclusion": "failure"}]
        statuses1 = [{"context": f"s{i:03d}", "state": "success"} for i in range(100)]
        statuses2 = [{"context": "s-late", "state": "failure"}]
        fake = self._gh({
            r"/repos/o/r/commits/d+/check-runs\?per_page=100&page=1": {"total_count": 102, "check_runs": page1},
            r"/repos/o/r/commits/d+/check-runs\?per_page=100&page=2": {"total_count": 102, "check_runs": page2},
            r"/repos/o/r/commits/d+/status\?per_page=100&page=1": {"total_count": 101, "statuses": statuses1},
            r"/repos/o/r/commits/d+/status\?per_page=100&page=2": {"total_count": 101, "statuses": statuses2},
        })
        text = w.ci_results(agent(), "github", "o/r", {"head": {"sha": "d" * 40}})
        self.assertIn("203 checks, 2 failed, 201 passed", text)
        lines = text.splitlines()
        self.assertTrue(lines[1].startswith("- late: failure") or lines[1].startswith("- s-late: failure"), lines[1])
        self.assertIn("- s-late: failure", text)
        self.assertNotIn("incomplete", text)
        self.assertEqual(len(fake.calls), 4)  # stops once total_count is reached

    def test_gitlab_jobs_are_paged_until_a_short_page(self):
        pages = {1: [{"stage": "t", "name": f"j{i}", "status": "success"} for i in range(100)],
                 2: [{"stage": "t", "name": "late", "status": "failed"}]}
        calls = []
        def gl(agent, method, path, body=None):
            calls.append(path)
            if "/bridges" in path:
                return []
            return pages.get(int(path.rsplit("page=", 1)[1]), [])
        orig = w.gl_req
        w.gl_req = gl
        self.addCleanup(setattr, w, "gl_req", orig)
        text = w.ci_results(agent(gitProvider="gitlab"), "gitlab", "g/p",
                            {"sha": "e" * 40, "head_pipeline": {"id": 7, "status": "failed"}})
        self.assertEqual(sum("/jobs" in c for c in calls), 2)
        self.assertIn("102 checks, 2 failed, 100 passed", text)

    def test_failed_downstream_trigger_is_not_reported_as_passed(self):
        def gl(agent, method, path, body=None):
            if "/bridges" in path:
                return [{"stage": "deploy", "name": "downstream", "status": "failed"}]
            return [{"stage": "build", "name": "build", "status": "success"}]
        orig = w.gl_req
        w.gl_req = gl
        self.addCleanup(setattr, w, "gl_req", orig)
        text = w.ci_results(agent(gitProvider="gitlab"), "gitlab", "g/p",
                            {"sha": "9" * 40, "head_pipeline": {"id": 5, "status": "failed"}})
        self.assertIn("3 checks, 2 failed, 1 passed", text)
        lines = text.splitlines()
        self.assertIn("- deploy: downstream (trigger): failed", lines[1:3])
        self.assertIn("- pipeline: failed", lines[1:3])

    def test_too_many_pages_is_flagged_incomplete(self):
        ok = {"status": "completed", "conclusion": "success"}
        full = lambda path: {"check_runs": [dict(ok, name="x")] * 100}
        fake = self._gh({r"/repos/o/r/commits/f+/check-runs.*": full,
                         r"/repos/o/r/commits/f+/status.*": {"statuses": []}})
        text = w.ci_results(agent(), "github", "o/r", {"head": {"sha": "f" * 40}})
        self.assertIn("totals are incomplete and a failure may be missing", text)
        self.assertEqual(sum("/check-runs" in u for _, u, _ in fake.calls), w.CI_MAX_PAGES)

    def test_no_head_commit_no_section(self):
        self.assertEqual(w.ci_results(agent(), "github", "o/r", {"head": {"ref": "x"}}), "")

    def test_long_lists_are_capped(self):
        runs = [{"name": f"job{i:02d}", "status": "completed", "conclusion": "success"} for i in range(40)]
        fake = FakeGitHub({r"/repos/o/r/commits/c+/check-runs.*": {"check_runs": runs},
                           r"/repos/o/r/commits/c+/status.*": {"statuses": []}})
        orig = w.gh_req
        w.gh_req = fake
        self.addCleanup(setattr, w, "gh_req", orig)
        text = w.ci_results(agent(), "github", "o/r", {"head": {"sha": "c" * 40}})
        self.assertIn("40 checks, 40 passed", text)
        self.assertIn("- ... and 10 more", text)
        self.assertNotIn("job35", text)


if __name__ == "__main__":
    unittest.main()


class AccountTest(unittest.TestCase):
    def test_load_account_missing_file(self):
        with unittest.mock.patch.object(w, "ACCOUNT_PATH", "/nonexistent/account.json"):
            self.assertEqual(w.load_account(), {})

    def test_load_account_reads_fields(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"apiToken": "sk-shared"}, f)
            path = f.name
        try:
            with unittest.mock.patch.object(w, "ACCOUNT_PATH", path):
                self.assertEqual(w.load_account(), {"apiToken": "sk-shared"})
        finally:
            os.unlink(path)

    def test_apply_account_overlays_token_and_base(self):
        agent = w.apply_account({"apiToken": "own", "apiBase": "", "provider": "openai"},
                                {"apiToken": "sk-shared", "baseURL": "https://llm:8443/v1"})
        self.assertEqual(agent["apiToken"], "sk-shared")
        self.assertEqual(agent["apiBase"], "https://llm:8443/v1")

    def test_apply_account_cli_token(self):
        agent = w.apply_account({"apiToken": ""}, {"token": "claude-tok"})
        self.assertEqual(agent["accountToken"], "claude-tok")
        self.assertEqual(agent["apiToken"], "")
        agent = w.apply_account({}, {"apiKey": "vibe-key"})
        self.assertEqual(agent["accountToken"], "vibe-key")

    def test_apply_account_without_account_keeps_agent(self):
        a = {"apiToken": "own"}
        self.assertEqual(w.apply_account(a, {}), a)

    def test_apply_account_codex_login(self):
        agent = w.apply_account({"apiToken": "own"}, {"authJson": '{"tokens":{}}'})
        self.assertEqual(agent["codexAuth"], '{"tokens":{}}')


class FakeCodex:
    """A fake `codex` binary: records its argv, cwd, stdin, env and the codex
    home it found, prints scripted JSONL events, writes the -o file and exits
    with a scripted code. `refresh` makes it rewrite auth.json like codex
    does after refreshing the login."""

    def __init__(self, tmp, lines, code, last=None, refresh=None):
        self.dir = os.path.join(tmp, "bin-codex")
        os.makedirs(self.dir, exist_ok=True)
        with open(os.path.join(self.dir, "codex"), "w") as f:
            f.write("#!/bin/sh\npython3 \"$FAKE_CODEX_SCRIPT\" \"$@\"\n")
        os.chmod(os.path.join(self.dir, "codex"), 0o755)
        script = os.path.join(tmp, "fake_codex.py")
        with open(script, "w") as f:
            f.write(f"""import json, os, sys
home = os.path.join(os.environ['HOME'], '.codex')
def read(p):
    try:
        return open(os.path.join(home, p)).read()
    except OSError:
        return None
argv = sys.argv[1:]
def sessions():
    out = {{}}
    for d, _, fs in os.walk(os.path.join(home, 'sessions')):
        for n in fs:
            out[os.path.relpath(os.path.join(d, n), home)] = open(os.path.join(d, n)).read()
    return out
stdin = sys.stdin.read()
with open(os.environ['FAKE_CODEX_CALLS'], 'a') as fh:
    fh.write(json.dumps({{'argv': ['codex'] + argv, 'cwd': os.getcwd(), 'stdin': stdin,
                         'gh_token': os.environ.get('GH_TOKEN'), 'api_key': os.environ.get('CODEX_API_KEY'),
                         'auth': read('auth.json'), 'config': read('config.toml'),
                         'sessions': sessions()}}) + '\\n')
# Like codex: the session's rollout file, appended to on resume.
tid = next((json.loads(l)['thread_id'] for l in {lines!r} if '"thread.started"' in l), None)
if tid and '--ephemeral' not in argv:
    d = os.path.join(home, 'sessions', '2026', '12', '09')
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, 'rollout-2026-12-09T00-00-00-' + tid + '.jsonl'), 'a') as fh:
        fh.write(json.dumps({{'prompt': stdin}}) + '\\n')
if {refresh!r} is not None:
    open(os.path.join(home, 'auth.json'), 'w').write({refresh!r})
for line in {lines!r}:
    print(line, flush=True)
if {last!r} is not None and '-o' in argv:
    open(argv[argv.index('-o') + 1], 'w').write({last!r})
sys.exit({code!r})
""")
        os.environ["FAKE_CODEX_SCRIPT"] = script
        os.environ["FAKE_CODEX_CALLS"] = os.path.join(tmp, "codex-calls.jsonl")

    def use(self):
        orig = os.environ["PATH"]
        os.environ["PATH"] = self.dir + os.pathsep + orig
        return lambda: os.environ.update(PATH=orig)


def codex_events(*evs):
    return [json.dumps(e) for e in evs]


CODEX_OK = codex_events(
    {"type": "thread.started", "thread_id": "th1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "i0", "type": "reasoning", "text": "look at the repo"}},
    {"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "/bin/bash -lc 'ls'",
                                      "aggregated_output": "", "exit_code": None, "status": "in_progress"}},
    {"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "/bin/bash -lc 'ls'",
                                        "aggregated_output": "README.md\n", "exit_code": 0, "status": "completed"}},
    {"type": "item.completed", "item": {"id": "i2", "type": "file_change", "status": "completed",
                                        "changes": [{"path": "x.py", "kind": "update"}]}},
    {"type": "item.completed", "item": {"id": "i3", "type": "agent_message", "text": "All done."}},
    {"type": "turn.completed", "usage": {"input_tokens": 200, "cached_input_tokens": 20, "output_tokens": 40,
                                         "reasoning_output_tokens": 10}},
)


def codex_failed(message, retries=0):
    return codex_events(
        {"type": "thread.started", "thread_id": "th1"}, {"type": "turn.started"},
        *[{"type": "error", "message": f"Reconnecting... {i + 1}/5 (stream disconnected)"} for i in range(retries)],
        {"type": "error", "message": message},
        {"type": "turn.failed", "error": {"message": message}})


class CodexMgr(RunTaskMgr):
    def __init__(self, adopt=True):
        super().__init__()
        self.reported = []
        self.adopt = adopt

    def report_codex_auth(self, auth_json):
        self.reported.append(auth_json)
        return self.adopt


class CodexEngineTest(unittest.TestCase):
    AUTH = json.dumps({"tokens": {"access_token": "a0", "refresh_token": "rt-0", "account_id": "acct"},
                       "last_refresh": "2026-11-18T00:00:00Z"})

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="doppio-codex-")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        for k in ("FAKE_CODEX_SCRIPT", "FAKE_CODEX_CALLS"):
            os.environ.pop(k, None)
        p = unittest.mock.patch.object(w, "ENGINE_ENV_ALLOW",
                                       w.ENGINE_ENV_ALLOW + ("FAKE_CODEX_CALLS", "FAKE_CODEX_SCRIPT"))
        p.start()
        self.addCleanup(p.stop)
        # The account file the manager writes (and rewrites on refresh).
        self.account_path = os.path.join(self.tmp, "account.json")
        p = unittest.mock.patch.object(w, "ACCOUNT_PATH", self.account_path)
        p.start()
        self.addCleanup(p.stop)

    def account(self, auth):
        with open(self.account_path, "w") as f:
            json.dump({"authJson": auth}, f)

    def run_codex(self, lines, code=0, last=None, refresh=None, agent_cfg=None, task=None, mgr=None):
        self.addCleanup(FakeCodex(self.tmp, lines, code, last=last, refresh=refresh).use())
        mgr = mgr or CodexMgr()
        cfg = {"engine": "codex", "codexAuth": self.AUTH}
        cfg.update(agent_cfg or {})
        t = task or {"id": "t9", "kind": "assigned", "title": "x", "input": "do it",
                     "source": "github:o/r#issues:7@assigned"}
        run = w.TaskRun(mgr, agent(**cfg), "sys persona", t, t["input"], WS_DIR, minutes=5)
        try:
            res = w.codex_engine(run)
        finally:
            w.cleanup_engine_home(run)
        calls = []
        if os.path.exists(os.environ["FAKE_CODEX_CALLS"]):
            with open(os.environ["FAKE_CODEX_CALLS"]) as f:
                calls = [json.loads(l) for l in f if l.strip()]
        return res, mgr, (calls[-1] if calls else None)

    def test_argv_prompt_and_login(self):
        res, mgr, call = self.run_codex(CODEX_OK, last="Final answer.", agent_cfg={"model": "gpt-5-codex",
                                                                                   "gitToken": "gt"})
        self.assertEqual(call["argv"], ["codex", "exec", "--json", "--dangerously-bypass-approvals-and-sandbox",
                                        "--skip-git-repo-check", "--ephemeral", "-C", WS_DIR, "-m", "gpt-5-codex",
                                        "-o", call["argv"][-2], "-"])
        self.assertEqual(call["cwd"], WS_DIR)
        self.assertEqual(call["stdin"], "sys persona\n\ndo it")
        # The ChatGPT login is in the task's codex home; no API key on top.
        self.assertEqual(call["auth"], self.AUTH)
        self.assertIsNone(call["api_key"])
        self.assertIn("check_for_update_on_startup = false", call["config"])
        self.assertIn("[analytics]\nenabled = false", call["config"])
        self.assertEqual(call["gh_token"], "gt")  # gh/glab open the PR on an assigned task
        # The -o file is the answer.
        self.assertEqual((res.outcome, res.answer), ("done", "Final answer."))
        self.assertEqual(mgr.reported, [])  # codex didn't refresh: nothing to report
        # Streamed to the portal: thinking, the command, its output, the edit, the message, usage.
        events = [(t, c) for t, c in mgr.events]
        self.assertIn(("log", "thinking: look at the repo"), events)
        self.assertIn(("action", "$ /bin/bash -lc 'ls'"), events)
        self.assertIn(("log", "→ README.md"), events)
        self.assertIn(("action", "edit: update x.py"), events)
        self.assertIn(("assistant", "All done."), events)
        self.assertIn(("log", "codex usage: 200 in (20 cached) / 40 out (10 reasoning)"), events)

    def test_answer_falls_back_to_the_last_message(self):
        res, _, _ = self.run_codex(CODEX_OK)
        self.assertEqual((res.outcome, res.answer), ("done", "All done."))

    def test_login_is_read_again_for_each_task(self):
        # The manager refreshed the login after the worker started: the
        # account file wins over the copy loaded at start.
        newer = self.AUTH.replace("rt-0", "rt-1")
        self.account(newer)
        _, mgr, call = self.run_codex(CODEX_OK)
        self.assertEqual(call["auth"], newer)
        self.assertEqual(mgr.reported, [])

    def test_a_refresh_by_codex_goes_back_to_the_manager(self):
        refreshed = self.AUTH.replace("rt-0", "rt-1")
        res, mgr, _ = self.run_codex(CODEX_OK, refresh=refreshed)
        self.assertEqual(res.outcome, "done")
        self.assertEqual(mgr.reported, [refreshed])
        self.assertTrue(any("manager adopted" in c for _, c in mgr.events))
        # Nothing reported when codex leaves a file without tokens.
        _, mgr, _ = self.run_codex(CODEX_OK, refresh="{}")
        self.assertEqual(mgr.reported, [])

    def test_api_key_without_a_login(self):
        _, _, call = self.run_codex(CODEX_OK, agent_cfg={"codexAuth": "", "apiToken": "sk-own"})
        self.assertEqual(call["api_key"], "sk-own")
        self.assertIsNone(call["auth"])

    def test_no_login_at_all_fails_without_running(self):
        res, _, call = self.run_codex(CODEX_OK, agent_cfg={"codexAuth": "", "apiToken": ""})
        self.assertEqual(res.outcome, "failed")
        self.assertIn("needs a login", res.error)
        self.assertIsNone(call)

    def test_review_gets_no_git_token(self):
        task = {"id": "t8", "kind": "review", "title": "r", "input": "review",
                "source": "github:o/r#pull_requests:1@abc"}
        _, _, call = self.run_codex(CODEX_OK, agent_cfg={"gitToken": "gt"}, task=task)
        self.assertIsNone(call["gh_token"])

    def test_outcomes(self):
        cases = [
            (codex_failed("You’ve hit your usage limit. Upgrade to Pro or try again later."), 1, "limit"),
            (codex_failed("exceeded retry limit, last status: 429 Too Many Requests", retries=5), 1, "limit"),
            (codex_failed("unexpected status 401 Unauthorized: Invalid token"), 1, "error"),
            (codex_failed("stream disconnected before completion: error sending request", retries=5), 1, "error"),
            ([], 101, "error"),  # crashed before any event
        ]
        for lines, code, want in cases:
            with self.subTest(want=want, lines=lines[-1:] if lines else code):
                res, _, _ = self.run_codex(lines, code)
                self.assertEqual(res.outcome, want)
                self.assertTrue(res.error)

    def test_reconnects_before_a_completed_turn_are_done(self):
        lines = CODEX_OK[:2] + codex_events({"type": "error", "message": "Reconnecting... 1/5 (429 Too Many Requests)"}) \
            + CODEX_OK[2:]
        res, _, _ = self.run_codex(lines)
        self.assertEqual(res.outcome, "done")

    def test_done_without_a_message_fails(self):
        lines = codex_events({"type": "turn.started"}, {"type": "turn.completed", "usage": {}})
        res, _, _ = self.run_codex(lines)
        self.assertEqual(res.outcome, "failed")
        self.assertIn("without a final message", res.error)

    def test_codex_engine_picks_up_login_after_start(self):
        self.account("")
        cfg = w.apply_account(agent(engine="codex", apiToken=""), w.load_account())
        self.account(self.AUTH)
        res, _, call = self.run_codex(CODEX_OK, agent_cfg={**cfg, "codexAuth": ""})
        self.assertEqual(res.outcome, "done")
        self.assertEqual(call["auth"], self.AUTH)

    def test_run_task_picks_up_login_after_start(self):
        self.account("")
        a = w.apply_account(agent(engine="codex", apiToken=""), w.load_account())
        self.account(self.AUTH)
        self.addCleanup(FakeCodex(self.tmp, CODEX_OK, 0).use())
        mgr = CodexMgr()
        t = {"id": "t7", "kind": "chat", "title": "hi", "input": "hello", "source": ""}
        self.assertEqual(w.run_task(mgr, a, "sys", t), "done")
        with open(os.environ["FAKE_CODEX_CALLS"]) as f:
            call = json.loads(f.readline())
        self.assertEqual(call["auth"], self.AUTH)

    def test_run_task_accepts_a_codex_login_alone(self):
        self.addCleanup(FakeCodex(self.tmp, CODEX_OK, 0).use())
        mgr = CodexMgr()
        a = agent(engine="codex", codexAuth=self.AUTH, apiToken="")
        t = {"id": "t7", "kind": "chat", "title": "hi", "input": "hello", "source": ""}
        self.assertEqual(w.run_task(mgr, a, "sys", t), "done")
        self.assertEqual(mgr.finished[-1][:2], ("t7", "done"))


class SkillDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.engine_root = os.path.join(self.tmp, "homes")
        self.vibe_state = os.path.join(self.tmp, "persistent-vibe")
        os.mkdir(self.vibe_state)
        self.enterContext(unittest.mock.patch.object(w, "ENGINE_HOME_ROOT", self.engine_root))
        self.enterContext(unittest.mock.patch.object(w, "VIBE_STATE", self.vibe_state))
        self.mgr = RunTaskMgr()
        self.skill = {
            "name": "code-review", "description": "Review a pull request.", "hash": "abcd1234more",
            "files": {"SKILL.md": "Private instructions", "references/checklist.md": "Checklist"},
        }
        self.mgr.skills = unittest.mock.Mock(return_value=[self.skill])
        self.task = {"id": "skill-task", "kind": "chat", "title": "skills", "input": "hello"}

    def test_matching_trigger_and_repo(self):
        skill = dict(self.skill, triggers=["review_requests"], repos=["org/widget-*"])
        review = {"kind": "review", "source": "github:org/widget-web#pull_requests:3@sha"}
        self.assertEqual(list(w.matching_skills([skill], review)), [skill])
        for task in (
            dict(review, kind="mention"),
            dict(review, source="github:other/widget-web#pull_requests:3"),
            dict(review, source="github:org/service#pull_requests:3"),
            self.task,
        ):
            self.assertEqual(list(w.matching_skills([skill], task)), [])
        portal = dict(self.skill, triggers=["portal"])
        self.assertEqual(list(w.matching_skills([portal], self.task)), [portal])
        self.assertEqual(list(w.matching_skills([portal], review)), [])
        self.assertEqual(list(w.matching_skills([dict(portal, repos=["org/*"])], self.task)), [])

    def test_matching_mixed_case_repo(self):
        review = {"kind": "review", "source": "github:AmarettoLabs/Doppio#pull_requests:3"}
        for pattern in ("amarettolabs/*", "aMARETTOlabs/dOP?IO"):
            with self.subTest(pattern=pattern):
                skill = dict(self.skill, repos=[pattern])
                self.assertEqual(list(w.matching_skills([skill], review)), [skill])

    def test_matching_nested_gitlab_repo(self):
        task = {"kind": "review", "source": "gitlab:group/subgroup/project#merge_requests:3"}
        for pattern, matches in (
            ("group/subgroup/project", True),
            ("group/sub*/projec?", True),
            ("group/*", False),
            ("group/*/*/*", False),
            ("group/other/project", False),
            ("group/subgroup/projec[t]", False),
        ):
            with self.subTest(pattern=pattern):
                skill = dict(self.skill, repos=[pattern])
                self.assertEqual(list(w.matching_skills([skill], task)), [skill] if matches else [])

    def test_engine_locations_and_cleanup(self):
        for engine, location in (
            ("codex", ".agents/skills"), ("qwen-code", ".qwen/skills"),
            ("vibe", "skills"), ("doppio", "skills"),
        ):
            with self.subTest(engine=engine):
                run = w.TaskRun(self.mgr, {"engine": engine}, "", self.task, "Prompt", self.tmp)
                try:
                    def hand_over(home):
                        root = os.path.join(home, location, self.skill["name"])
                        for filename in self.skill["files"]:
                            self.assertEqual(os.stat(os.path.join(root, filename)).st_mode & 0o777, 0o444)

                    with unittest.mock.patch.object(w, "chown_to_engine", side_effect=hand_over) as chown:
                        home = run.engine_home()
                    chown.assert_called_once_with(home)
                    root = os.path.join(home, location)
                    self.assertEqual(run.skill_dir, root)
                    for filename, expected in self.skill["files"].items():
                        path = os.path.join(root, self.skill["name"], filename)
                        with open(path) as f:
                            self.assertEqual(f.read(), expected)
                        self.assertEqual(os.stat(path).st_mode & 0o777, 0o444)
                    if engine == "vibe":
                        self.assertEqual(json.loads(w.vibe_env(run)["VIBE_SKILL_PATHS"]), [root])
                        self.assertEqual(os.listdir(self.vibe_state), [])
                    if engine == "doppio":
                        path = os.path.join(root, self.skill["name"], "SKILL.md")
                        self.assertIn(f"code-review: Review a pull request. ({path})", run.prompt)
                        self.assertNotIn("Private instructions", run.prompt)
                        self.assertEqual(w.execute_tool(run, "read_file", {"path": path}), "Private instructions")
                finally:
                    w.cleanup_engine_home(run)
                self.assertFalse(os.path.exists(home))
                self.assertIn(("log", "Skills: code-review (abcd1234)"), self.mgr.events)

    def test_fetch_failure_still_runs_task_and_next_task_fetches_again(self):
        self.mgr.skills.side_effect = [OSError("unavailable"), [self.skill]]
        prompts = []

        def engine(run):
            prompts.append(run.prompt)
            return w.EngineResult("done", "answer")

        with unittest.mock.patch.dict(w.ENGINES, {"doppio": engine}):
            self.assertEqual(w.run_task(self.mgr, {}, "", self.task), "done")
            self.assertEqual(w.run_task(self.mgr, {}, "", self.task), "done")
        self.assertNotIn("Available skills", prompts[0])
        self.assertIn("Available skills", prompts[1])
        self.assertIn(("log", "Warning: could not fetch skills; running without skills"), self.mgr.events)
        self.assertEqual(self.mgr.skills.call_count, 2)
        self.assertEqual(os.listdir(self.engine_root), [])


# ---------- Gitea ----------

GITEA = "https://gitea.example.com"
GITEA_API = GITEA + "/api/v1"


def gitea_agent(**kw):
    a = {"gitProvider": "gitea", "gitBaseURL": GITEA, "gitLogin": "bot", "ownerLogin": "boss",
         "gitToken": "t", "gitRepos": [REPO], "pollSeconds": 60}
    a.update(kw)
    return a


class FakeGitea:
    """Answers gt_req from a {path-regex: response} table; records calls."""

    def __init__(self, routes):
        # The server's page cap is read once per server; tests that don't
        # route /settings/api get Gitea's default (50), unrecorded.
        self.routes = {r"/settings/api": {"max_response_items": 50}, **routes}
        self.calls = []

    def __call__(self, agent, method, path, body=None):
        if path != "/settings/api" or r"/settings/api" in self.explicit:
            self.calls.append((method, path, body))
        for pat, resp in self.routes.items():
            if re.fullmatch(pat, path):
                return resp(path) if callable(resp) else resp
        if "page=" in path:
            return []
        raise AssertionError(f"unexpected request {method} {GITEA_API + path}")


class GiteaPatched(unittest.TestCase):
    def use(self, routes):
        w._gt_page_sizes.clear()
        fake = FakeGitea(routes)
        fake.explicit = set(routes)
        orig = w.gt_req
        w.gt_req = fake
        self.addCleanup(setattr, w, "gt_req", orig)
        return fake


def gt_pages(*items):
    return lambda path: list(items) if "page=1" in path else []


G_ISSUE = {"number": 7, "state": "open", "title": "Add CI", "body": "please",
           "html_url": GITEA + "/o/r/issues/7", "updated_at": "2026-11-05T10:00:00Z",
           "created_at": "2026-11-05T09:00:00Z", "user": {"login": "boss"}}
G_PR = {"number": 8, "state": "open", "title": "Fix", "body": "", "html_url": GITEA + "/o/r/pulls/8",
        "updated_at": "2026-11-05T10:00:00Z", "created_at": "2026-11-05T09:00:00Z", "user": {"login": "boss"},
        "head": {"sha": "abcdef1234567890", "ref": "fix", "repo": {"full_name": "o/r"}}, "base": {"ref": "main"}}


class GiteaFindItemsTest(GiteaPatched):
    def test_assigned_issues_come_from_assigned_by(self):
        fake = self.use({
            r"/repos/o/r/issues\?state=open&type=issues&assigned_by=bot.*": gt_pages(dict(G_ISSUE)),
        })
        items = w.find_git_items(gitea_agent(triggers=["assigned_issues"]))
        self.assertEqual([(i["number"], i["_kind"], i["_trigger"]) for i in items],
                         [(7, "issues", "assigned_issues")])
        self.assertEqual([c[1] for c in fake.calls],
                         ["/repos/o/r/issues?state=open&type=issues&assigned_by=bot&limit=50&page=1"])

    def test_mentions_listing_marks_prs_by_the_pull_request_key(self):
        pr_as_issue = dict(G_PR, pull_request={"url": GITEA_API + "/repos/o/r/pulls/8"})
        self.use({r"/repos/o/r/issues\?state=open&mentioned_by=bot.*": gt_pages(dict(G_ISSUE), pr_as_issue)})
        items = w.find_git_items(gitea_agent(triggers=["mentions"]))
        self.assertEqual(sorted((i["number"], i["_kind"], i["_trigger"]) for i in items),
                         [(7, "issues", "mentions"), (8, "pull_requests", "mentions")])

    def test_a_plain_issue_with_a_null_pull_request_key_stays_an_issue(self):
        # Gitea includes "pull_request": null on plain issues, so the key's
        # presence says nothing: its value does.
        issue = dict(G_ISSUE, pull_request=None)
        self.use({
            r"/repos/o/r/issues\?state=open&type=issues&assigned_by=bot.*": gt_pages(dict(issue)),
            r"/repos/o/r/issues\?state=open&mentioned_by=bot.*": gt_pages(dict(issue)),
        })
        items = w.find_git_items(gitea_agent(triggers=["assigned_issues", "mentions"]))
        self.assertEqual(sorted((i["number"], i["_kind"], i["_trigger"]) for i in items),
                         [(7, "issues", "assigned_issues"), (7, "issues", "mentions")])

    def test_null_reviewer_and_assignee_lists_do_not_break_the_scan(self):
        # Gitea sends null (not []) when a PR has no reviewers or assignees.
        pr = dict(G_PR, requested_reviewers=None, assignees=None)
        self.use({r"/repos/o/r/pulls\?state=open.*": gt_pages(pr)})
        items = w.find_git_items(gitea_agent(triggers=["review_requests", "assigned_prs"]))
        self.assertEqual(items, [])

    def test_reviewer_and_assignee_logins_match_case_insensitively(self):
        pr = dict(G_PR, requested_reviewers=[{"login": "Bot"}], assignees=[{"login": "BOT"}])
        self.use({r"/repos/o/r/pulls\?state=open.*": gt_pages(pr)})
        items = w.find_git_items(gitea_agent(triggers=["review_requests", "assigned_prs"]))
        self.assertEqual(sorted(i["_trigger"] for i in items), ["assigned_prs", "review_requests"])

    def test_review_requests_and_assigned_prs_are_matched_client_side(self):
        pr = dict(G_PR, requested_reviewers=[{"login": "bot"}], assignees=[{"login": "bot"}])
        other = dict(G_PR, number=9, requested_reviewers=[{"login": "peer"}], assignees=[])
        self.use({r"/repos/o/r/pulls\?state=open.*": gt_pages(pr, other)})
        items = w.find_git_items(gitea_agent(triggers=["review_requests", "assigned_prs"]))
        self.assertEqual(sorted(i["_trigger"] for i in items), ["assigned_prs", "review_requests"])
        # The listing's head SHA keys review requests (a new push is new work).
        review = [i for i in items if i["_trigger"] == "review_requests"][0]
        self.assertEqual(w.work_ref(gitea_agent(), review), "gitea:o/r#pull_requests:8@abcdef123456")


class GiteaOwnerGateTest(GiteaPatched):
    def it(self, base, trigger):
        return dict(base, _repo=REPO, _kind="pull_requests" if "pull_request" in base else "issues",
                    _trigger=trigger)

    def test_assignment_by_owner_only(self):
        assigned = lambda who, removed=False: {"type": "assignees", "assignee": {"login": "bot"},
                                                "user": {"login": who}, "removed_assignee": removed}
        self.use({r"/repos/o/r/issues/7/timeline.*": gt_pages(assigned("peer"), assigned("Boss"))})
        self.assertEqual(w.owner_requested(gitea_agent(), self.it(G_ISSUE, "assigned_issues")), (True, ""))
        self.use({r"/repos/o/r/issues/7/timeline.*": gt_pages(assigned("boss"), assigned("peer"))})
        ok, why = w.owner_requested(gitea_agent(), self.it(G_ISSUE, "assigned_issues"))
        self.assertFalse(ok)
        self.assertIn("assigned by peer", why)

    def test_a_removal_does_not_count_as_the_request(self):
        removed = {"type": "assignees", "assignee": {"login": "bot"}, "user": {"login": "boss"},
                   "removed_assignee": True}
        self.use({r"/repos/o/r/issues/7/timeline.*": gt_pages(removed)})
        ok, why = w.owner_requested(gitea_agent(), self.it(G_ISSUE, "assigned_issues"))
        self.assertFalse(ok)
        self.assertIn("someone else", why)

    def test_review_request_by_owner(self):
        req = lambda who, removed=False: {"type": "review_request", "assignee": {"login": "bot"},
                                          "user": {"login": who}, "removed_assignee": removed}
        pr = dict(G_PR, pull_request={})
        self.use({r"/repos/o/r/issues/8/timeline.*": gt_pages(req("peer"))})
        ok, why = w.owner_requested(gitea_agent(), self.it(pr, "review_requests"))
        self.assertFalse(ok)
        self.assertIn("review requested by peer", why)
        # A withdrawn request (removed) does not count; the earlier one does.
        self.use({r"/repos/o/r/issues/8/timeline.*": gt_pages(req("boss"), req("peer", removed=True))})
        self.assertTrue(w.owner_requested(gitea_agent(), self.it(pr, "review_requests"))[0])


class GiteaCheckItemsTest(GiteaPatched):
    def test_owner_assignment_becomes_a_task_once(self):
        assigned = {"type": "assignees", "assignee": {"login": "bot"}, "user": {"login": "boss"}}
        self.use({
            r"/repos/o/r/issues\?state=open&type=issues&assigned_by=bot.*": gt_pages(dict(G_ISSUE)),
            r"/repos/o/r/issues/7/timeline.*": gt_pages(assigned),
            r"/repos/o/r/issues/7/comments.*": gt_pages(),
        })
        mgr, state = MgrStub(), {"baseline": "2026-11-01T00:00:00Z"}
        a = gitea_agent(triggers=["assigned_issues"])
        path = os.path.join(WS_DIR, "gitea-state.json")
        w.check_git_items(mgr, a, state, path, "now")
        w.check_git_items(mgr, a, state, path, "now")  # second pass: nothing new
        self.assertEqual([(t["kind"], t["source"]) for t in mgr.tasks],
                         [("assigned", "gitea:o/r#issues:7@assigned")])

    def test_a_review_request_record_is_not_the_agents_review(self):
        # Gitea lists the request itself in /reviews (state REQUEST_REVIEW,
        # user = the requested reviewer): that is not a review.
        req = {"type": "review_request", "assignee": {"login": "bot"}, "user": {"login": "boss"},
               "created_at": "2026-11-05T09:00:00Z"}
        record = {"id": 3, "user": {"login": "bot"}, "state": "REQUEST_REVIEW", "body": "",
                  "submitted_at": "2026-11-05T10:00:00Z"}
        self.use({
            r"/repos/o/r/pulls/8/reviews\?.*": gt_pages(record),
            r"/repos/o/r/issues/8/timeline.*": gt_pages(req),
        })
        self.assertFalse(w.gitea_reviewed_after_request(gitea_agent(), dict(G_PR, _repo=REPO)))

    def test_a_review_newer_than_the_latest_request_is_not_repeated(self):
        # Gitea keeps the agent in requested_reviewers after it reviewed, so a
        # new head SHA must not become a new review task on its own.
        req = {"type": "review_request", "assignee": {"login": "bot"}, "user": {"login": "boss"},
               "created_at": "2026-11-05T09:00:00Z"}
        pr = dict(G_PR, requested_reviewers=[{"login": "bot"}])
        review = {"id": 3, "user": {"login": "bot"}, "state": "COMMENT", "body": "",
                  "submitted_at": "2026-11-05T10:00:00Z"}
        routes = {
            r"/repos/o/r/pulls\?state=open.*": gt_pages(pr),
            r"/repos/o/r/issues/8/timeline.*": gt_pages(req),
            r"/repos/o/r/pulls/8/reviews\?.*": gt_pages(review),
            r"/repos/o/r/issues/8/comments.*": gt_pages(),
        }
        self.use(routes)
        mgr, state = MgrStub(), {"baseline": "2026-11-01T00:00:00Z"}
        a = gitea_agent(triggers=["review_requests"])
        path = os.path.join(WS_DIR, "gitea-state.json")
        w.check_git_items(mgr, a, state, path, "now")
        self.assertEqual(mgr.tasks, [])  # reviewed after the request: no task
        # A request newer than the agent's review (here on a new head SHA) is work again.
        self.use({**routes,
                  r"/repos/o/r/pulls\?state=open.*": gt_pages(dict(pr, head=dict(pr["head"], sha="newsha1234567890"))),
                  r"/repos/o/r/issues/8/timeline.*": gt_pages(req, dict(req, created_at="2026-11-05T11:00:00Z"))})
        w.check_git_items(mgr, a, state, path, "now")
        self.assertEqual([(t["kind"], t["source"]) for t in mgr.tasks],
                         [("review", "gitea:o/r#pull_requests:8@newsha123456")])


class GiteaCommentsTest(GiteaPatched):
    def pr(self):
        return dict(G_PR, pull_request={}, _repo=REPO, _kind="pull_requests")

    def routes(self):
        return {
            r"/repos/o/r/issues/8/comments.*": gt_pages(
                {"user": {"login": "boss"}, "body": "hi", "created_at": "2026-11-05T09:00:00Z"},
                {"user": {"login": "peer"}, "body": "not the owner", "created_at": "2026-11-05T09:30:00Z"}),
            r"/repos/o/r/pulls/8/reviews\?.*": gt_pages(
                {"id": 5, "user": {"login": "boss"}, "state": "REQUEST_CHANGES", "body": "fix x",
                 "submitted_at": "2026-11-05T10:00:00Z"},
                {"id": 6, "user": {"login": "peer"}, "state": "COMMENT", "body": "", "submitted_at": ""},
                # Review requests and drafts are in the list too: not reviews.
                {"id": 7, "user": {"login": "boss"}, "state": "REQUEST_REVIEW", "body": "",
                 "submitted_at": "2026-11-05T11:00:00Z"},
                {"id": 8, "user": {"login": "boss"}, "state": "PENDING", "body": "draft",
                 "submitted_at": "2026-11-05T11:30:00Z"}),
            r"/repos/o/r/pulls/8/reviews/5/comments.*": gt_pages(
                {"user": {"login": "peer"}, "body": "on this line", "created_at": "2026-11-05T10:01:00Z",
                 "path": "a.py", "position": 3}),
            r"/repos/o/r/pulls/8/reviews/6/comments.*": gt_pages(),
        }

    def test_recent_comments_include_reviews_and_their_line_comments(self):
        self.use(self.routes())
        self.assertEqual(w.recent_comments(gitea_agent(), self.pr()), [
            ("boss", "hi"),
            ("peer", "not the owner"),  # recent comments are context, not owner-only
            ("boss", "[review: request_changes] fix x"),
            ("peer", "[on a.py:3] on this line"),
        ])

    def test_owner_activity_reads_comments_reviews_and_review_comments(self):
        self.use(self.routes())
        self.assertEqual(w.owner_activity(gitea_agent(), self.pr()), [
            ("2026-11-05T09:00:00Z", "hi"),
            ("2026-11-05T10:00:00Z", "fix x"),
        ])


class GiteaPagingTest(GiteaPatched):
    def test_lists_page_at_the_servers_cap(self):
        # A server with MAX_RESPONSE_ITEMS=30: a full page of 30 is not the end.
        pages = {"1": [{"n": i} for i in range(30)], "2": [{"n": i} for i in range(30, 40)]}
        gt = self.use({
            r"/settings/api": {"max_response_items": 30},
            r"/repos/o/r/pulls\?state=open.*": lambda p: pages.get(p.rsplit("page=", 1)[1], []),
        })
        self.assertEqual(len(w.gt_list(gitea_agent(), "/repos/o/r/pulls?state=open")), 40)
        self.assertEqual([c[1] for c in gt.calls], [
            "/settings/api",
            "/repos/o/r/pulls?state=open&limit=30&page=1",
            "/repos/o/r/pulls?state=open&limit=30&page=2",
        ])
        w.gt_list(gitea_agent(), "/repos/o/r/pulls?state=open")
        self.assertEqual([c[1] for c in gt.calls].count("/settings/api"), 1)  # read once per server

    def test_unknown_cap_pages_until_an_empty_page(self):
        def settings(path):
            raise RuntimeError("HTTP 404")
        pages = {"1": [{"n": 1}, {"n": 2}], "2": [{"n": 3}]}
        gt = self.use({
            r"/settings/api": settings,
            r"/repos/o/r/pulls\?state=open.*": lambda p: pages.get(p.rsplit("page=", 1)[1], []),
        })
        self.assertEqual(len(w.gt_list(gitea_agent(), "/repos/o/r/pulls?state=open")), 3)
        self.assertEqual([c[1] for c in gt.calls if "pulls" in c[1]], [
            "/repos/o/r/pulls?state=open&page=1",
            "/repos/o/r/pulls?state=open&page=2",
            "/repos/o/r/pulls?state=open&page=3",
        ])


class GiteaPostTest(GiteaPatched):
    def test_post_comment(self):
        gt = self.use({r"/repos/o/r/issues/7/comments": {}})
        w.post_comment(gitea_agent(), "gitea:o/r#issues:7@x", "hello")
        self.assertEqual(gt.calls, [("POST", "/repos/o/r/issues/7/comments", {"body": "hello"})])

    def test_post_review_maps_the_event_to_giteas_names(self):
        gt = self.use({r"/repos/o/r/pulls/8/reviews": {"id": 1}})
        src = "gitea:o/r#pull_requests:8@abc"
        self.assertEqual(w.post_review(gitea_agent(), src, "All good.\nVERDICT: approve"), "APPROVED")
        self.assertEqual(gt.calls, [("POST", "/repos/o/r/pulls/8/reviews",
                                     {"body": "All good.", "event": "APPROVED"})])
        gt.calls.clear()
        w.post_review(gitea_agent(), src, "Fix.\nVERDICT: request changes")
        self.assertEqual(gt.calls[-1][2], {"body": "Fix.", "event": "REQUEST_CHANGES"})

    def test_refused_approval_falls_back_to_a_comment_review(self):
        calls = []

        def reviews(path):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("HTTP 422: can not approve your own pull request")
            return {"id": 2}
        gt = self.use({r"/repos/o/r/pulls/8/reviews": reviews})
        self.assertEqual(w.post_review(gitea_agent(), "gitea:o/r#pull_requests:8@abc", "Fine.\nVERDICT: approve"),
                         "COMMENT")
        self.assertEqual([c[2]["event"] for c in gt.calls], ["APPROVED", "COMMENT"])


class GiteaLabelTest(GiteaPatched):
    SRC = "gitea:o/r#issues:84@2026-11-17T03:26:49Z"

    def test_labels_add_by_name_and_remove_by_id(self):
        gt = self.use({
            r"/repos/o/r/labels.*": gt_pages({"id": 1, "name": "ready"}, {"id": 2, "name": "in-progress"},
                                             {"id": 3, "name": "blocked"}, {"id": 9, "name": "bug"}),
            r"/repos/o/r/issues/84": {"labels": [{"id": 1, "name": "ready"}, {"id": 9, "name": "bug"}]},
            r"/repos/o/r/issues/84/labels.*": [],
        })
        self.assertEqual(w.repo_status_labels(gitea_agent(), "o/r"),
                         {"ready": "ready", "in-progress": "in-progress", "blocked": "blocked"})
        self.assertEqual(w.set_status(gitea_agent(), self.SRC, "in-progress"), "in-progress")
        changes = [(m, p, b) for m, p, b in gt.calls if m in ("POST", "DELETE")]
        self.assertEqual(changes, [("POST", "/repos/o/r/issues/84/labels", {"labels": ["in-progress"]}),
                                   ("DELETE", "/repos/o/r/issues/84/labels/1", None)])


class GiteaCiTest(GiteaPatched):
    def test_combined_statuses_with_warning_counted_as_failed(self):
        def status(path):
            if "page=1" not in path:
                return {"total_count": 2, "statuses": []}
            return {"total_count": 2, "statuses": [
                {"context": "ci/build", "status": "success", "description": "ok"},
                {"context": "ci/lint", "status": "warning", "description": "2 warnings"},
            ]}
        gt = self.use({r"/repos/o/r/commits/d+/status.*": status})
        text = w.ci_results(gitea_agent(), "gitea", "o/r", {"head": {"sha": "d" * 40}})
        self.assertIn("2 checks, 1 failed, 1 passed", text)
        self.assertIn("- ci/lint: warning (2 warnings)", text)
        self.assertEqual(gt.calls, [("GET", "/repos/o/r/commits/" + "d" * 40 + "/status?limit=50&page=1", None)])

    def test_statuses_page_at_the_servers_cap(self):
        pages = {
            "1": {"total_count": 31, "statuses": [{"context": f"s{i:02d}", "status": "success"} for i in range(30)]},
            "2": {"total_count": 31, "statuses": [{"context": "s-late", "status": "failure"}]},
        }
        gt = self.use({r"/settings/api": {"max_response_items": 30},
                       r"/repos/o/r/commits/d+/status.*": lambda p: pages.get(p.rsplit("page=", 1)[1],
                                                                               {"total_count": 31, "statuses": []})})
        text = w.ci_results(gitea_agent(), "gitea", "o/r", {"head": {"sha": "d" * 40}})
        self.assertIn("31 checks, 1 failed, 30 passed", text)
        self.assertIn("limit=30&page=2", gt.calls[-1][1])

    def test_statuses_are_paged_by_total_count_at_50(self):
        pages = {
            "1": {"total_count": 51, "statuses": [{"context": f"s{i:02d}", "status": "success"} for i in range(50)]},
            "2": {"total_count": 51, "statuses": [{"context": "s-late", "status": "failure"}]},
        }
        gt = self.use({r"/repos/o/r/commits/d+/status.*": lambda p: pages.get(p.rsplit("page=", 1)[1],
                                                                                {"total_count": 51, "statuses": []})})
        text = w.ci_results(gitea_agent(), "gitea", "o/r", {"head": {"sha": "d" * 40}})
        self.assertIn("51 checks, 1 failed, 50 passed", text)
        self.assertIn("- s-late: failure", text)
        self.assertNotIn("incomplete", text)
        self.assertEqual(len(gt.calls), 2)  # stops once total_count is reached
        self.assertIn("limit=50&page=2", gt.calls[1][1])


class GiteaMiscTest(GiteaPatched):
    def test_open_pr_for_branch_matches_head_ref_and_repo(self):
        pr = dict(G_PR, head={"ref": "bot/7-add-ci", "sha": "x", "repo": {"full_name": "o/r"}})
        fork = dict(G_PR, number=9, html_url=GITEA + "/o/r/pulls/9",
                    head={"ref": "bot/7-add-ci", "sha": "y", "repo": {"full_name": "someone/r"}})
        self.use({r"/repos/o/r/pulls\?state=open.*": gt_pages(fork, pr)})
        self.assertEqual(w.open_pr_for_branch(gitea_agent(), "o/r", "bot/7-add-ci"), GITEA + "/o/r/pulls/8")

    def test_create_pr_posts_to_pulls_like_github(self):
        gt = self.use({r"/repos/o/r/pulls": {"html_url": GITEA + "/o/r/pulls/8"}})
        t = {"id": "t", "kind": "assigned", "source": "gitea:o/r#issues:7@x"}
        run = w.TaskRun(MgrStub(), gitea_agent(), "sys", t, "p", WS_DIR)
        out = w.execute_tool(run, "create_pr", {"repo": "o/r", "head": "bot/7-x", "base": "main",
                                                "title": "T", "body": "B"})
        self.assertEqual(out, "PR created: " + GITEA + "/o/r/pulls/8")
        self.assertEqual(gt.calls, [("POST", "/repos/o/r/pulls",
                                     {"title": "T", "head": "bot/7-x", "base": "main", "body": "B"})])

    def test_clone_url_keeps_the_whole_base_url(self):
        self.assertEqual(w.clone_url(gitea_agent(), "o/r"), GITEA + "/o/r.git")
        self.assertEqual(w.clone_url(gitea_agent(gitBaseURL="https://example.com/gitea/"), "o/r"),
                         "https://example.com/gitea/o/r.git")

    def test_item_closed_for_merged_and_closed_items(self):
        for fields, want in (({}, ""), ({"state": "closed", "merged": True}, "merged"),
                             ({"state": "closed"}, "closed")):
            self.use({r"/repos/o/r/pulls/8": dict(G_PR, **fields)})
            self.assertEqual(REAL_ITEM_CLOSED(gitea_agent(), {"source": "gitea:o/r#pull_requests:8@abc"}),
                             want, fields)

    def test_pr_link_re_matches_gitea_pull_urls(self):
        self.assertEqual(w.split_status("Opened " + GITEA + "/o/r/pulls/9")[1], "needs-review")
        self.assertEqual(w.split_status("Nothing to link.")[1], "question")
        # API URLs are not links to a pull request.
        for url in ("https://api.github.com/repos/o/r/pulls/3", GITEA + "/api/v1/repos/o/r/pulls/3",
                    "https://gitlab.com/api/v4/projects/1/merge_requests/3"):
            self.assertEqual(w.split_status("See " + url + ". Which one?")[1], "question", url)

    def test_root_credential_store_uses_login_and_token_as_password(self):
        with tempfile.TemporaryDirectory() as home:
            with unittest.mock.patch.dict(os.environ, {"HOME": home}):
                w.setup_git(gitea_agent())
            with open(os.path.join(home, ".git-credentials")) as f:
                self.assertIn("https://bot:t@gitea.example.com", f.read())

    def test_root_credential_scheme_follows_the_base_url(self):
        # Git's credential store matches on the scheme, so an http:// base
        # URL (port included) must get an http:// entry.
        with tempfile.TemporaryDirectory() as home:
            with unittest.mock.patch.dict(os.environ, {"HOME": home}):
                w.setup_git(gitea_agent(gitBaseURL="http://gitea.local:3000"))
            with open(os.path.join(home, ".git-credentials")) as f:
                self.assertIn("http://bot:t@gitea.local:3000", f.read())

    def test_engine_home_credential_for_gitea(self):
        t = {"id": "t", "kind": "assigned", "source": "gitea:o/r#issues:7@x"}
        run = w.TaskRun(MgrStub(), gitea_agent(), "sys", t, "p", WS_DIR)
        try:
            with open(os.path.join(run.engine_home(), ".git-credentials")) as f:
                self.assertIn("https://bot:t@gitea.example.com", f.read())
        finally:
            w.cleanup_engine_home(run)

    def test_engine_home_credential_scheme_follows_the_base_url(self):
        t = {"id": "t", "kind": "assigned", "source": "gitea:o/r#issues:7@x"}
        run = w.TaskRun(MgrStub(), gitea_agent(gitBaseURL="http://gitea.local:3000"), "sys", t, "p", WS_DIR)
        try:
            with open(os.path.join(run.engine_home(), ".git-credentials")) as f:
                self.assertIn("http://bot:t@gitea.local:3000", f.read())
        finally:
            w.cleanup_engine_home(run)

    def test_engine_envs_set_gitea_token_on_push_tasks_only(self):
        t = {"id": "t", "kind": "assigned", "source": "gitea:o/r#issues:7@x"}
        run = w.TaskRun(MgrStub(), gitea_agent(), "sys", t, "p", WS_DIR)
        t2 = {"id": "t2", "kind": "review", "source": "gitea:o/r#pull_requests:8@abc"}
        run2 = w.TaskRun(MgrStub(), gitea_agent(), "sys", t2, "p", WS_DIR)
        try:
            self.assertEqual(w.vibe_env(run).get("GITEA_TOKEN"), "t")
            self.assertEqual(w.qwen_env(run, "https://llm", "k").get("GITEA_TOKEN"), "t")
            self.assertEqual(w.codex_env(run).get("GITEA_TOKEN"), "t")
            self.assertIsNone(w.codex_env(run2).get("GITEA_TOKEN"))
            # gt takes the instance from GITEA_INSTANCE_URL, like gh/glab with GH_TOKEN.
            self.assertEqual(w.vibe_env(run).get("GITEA_INSTANCE_URL"), GITEA)
            self.assertEqual(w.qwen_env(run, "https://llm", "k").get("GITEA_INSTANCE_URL"), GITEA)
            self.assertEqual(w.codex_env(run).get("GITEA_INSTANCE_URL"), GITEA)
            self.assertEqual(w.vibe_env(run).get("GITEA_CLI_NO_UPDATE_NOTIFIER"), "1")
            self.assertIsNone(w.codex_env(run2).get("GITEA_INSTANCE_URL"))
            self.assertIsNone(w.codex_env(run2).get("GITEA_CLI_NO_UPDATE_NOTIFIER"))
        finally:
            w.cleanup_engine_home(run)
            w.cleanup_engine_home(run2)

    def test_cli_playbook_opens_the_pr_with_gt(self):
        # A CLI engine on Gitea gets the gt line (there is no curl in the image).
        # prepare_task runs against a real (local, bare) origin, like
        # PrepareTaskTest.
        tmp = tempfile.mkdtemp(prefix="doppio-gitea-origin-")
        self.addCleanup(shutil.rmtree, tmp, True)
        seed = os.path.join(tmp, "seed")
        sh("git", "init", "-q", "-b", "main", seed)
        with open(os.path.join(seed, "README.md"), "w") as f:
            f.write("# r\n")
        sh("git", "add", "-A", cwd=seed)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init", cwd=seed)
        origin = os.path.join(tmp, "r.git")
        sh("git", "clone", "-q", "--bare", seed, origin)
        orig = w.clone_url
        w.clone_url = lambda agent, repo: origin
        self.addCleanup(setattr, w, "clone_url", orig)
        shutil.rmtree(os.path.join(WS_DIR, "repos"), ignore_errors=True)
        self.use({r"/repos/o/r/issues/7": {"title": "Add CI"}, r"/repos/o/r/pulls\?state=open.*": gt_pages()})
        text = w.prepare_task(gitea_agent(engine="vibe"),
                              {"id": "t1", "kind": "assigned", "source": "gitea:o/r#issues:7@assigned"})
        self.assertIn("gt pr create --no-input --head bot/7-add-ci --base main", text)
        self.assertIn("Closes #7", text)
        self.assertNotIn("curl", text)


class SessionTest(unittest.TestCase):
    """Named engine sessions: kept after a task, resumed by the next task on
    the same work, root-only in between, dropped after a broken resume and
    after SESSION_KEEP_DAYS."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="doppio-sessions-")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        for k in ("FAKE_CODEX_SCRIPT", "FAKE_CODEX_CALLS", "FAKE_VIBE_SCRIPT", "FAKE_VIBE_CALLS"):
            os.environ.pop(k, None)
        patches = {
            "ENGINE_ENV_ALLOW": w.ENGINE_ENV_ALLOW + ("FAKE_CODEX_CALLS", "FAKE_CODEX_SCRIPT",
                                                      "FAKE_VIBE_CALLS", "FAKE_VIBE_SCRIPT"),
            "ACCOUNT_PATH": os.path.join(self.tmp, "account.json"),
            "SESSION_DIR": os.path.join(self.tmp, "sessions"),
            "VIBE_HOME": os.path.join(self.tmp, "vibe-home"),
            "VIBE_RUN_DIR": os.path.join(self.tmp, "vibe-runs"),
            "VIBE_STATE": os.path.join(self.tmp, "ws-vibe-home"),
            "report_status": lambda *a, **k: None,
            "post_comment": lambda *a, **k: None,
            "post_review": lambda *a, **k: "APPROVE",
        }
        for name, value in patches.items():
            p = unittest.mock.patch.object(w, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.prepared = []
        self.guidance = "g1"

        def prepare(agent_, t):
            # What prepare_task records for the session (see its own tests).
            t["_session"] = w.session_name(agent_, t, "bot/7-add-ci")
            t["_resume_context"] = "PLAYBOOK"
            t["_guidance_digest"] = self.guidance
            t["_repo_dir"] = self.tmp
            self.prepared.append(t["id"])
            return "PLAYBOOK\n\nGUIDANCE"
        p = unittest.mock.patch.object(w, "prepare_task", prepare)
        p.start()
        self.addCleanup(p.stop)
        # The guidance as a run leaves it (see session_store): unchanged.
        p = unittest.mock.patch.object(w, "guidance_digest", lambda repo: self.guidance)
        p.start()
        self.addCleanup(p.stop)
        self.real_guidance_digest = p.temp_original

    def codex(self, lines=CODEX_OK, code=0):
        self.addCleanup(FakeCodex(self.tmp, lines, code).use())

    def codex_calls(self):
        with open(os.environ["FAKE_CODEX_CALLS"]) as f:
            return [json.loads(l) for l in f if l.strip()]

    def task(self, tid, source="github:o/r#issues:7@assigned", kind="assigned"):
        return {"id": tid, "kind": kind, "title": "x", "input": "INPUT " + tid, "source": source}

    def test_names(self):
        a = agent()
        issue = w.session_name(a, self.task("a"), "bot/7-add-ci")
        pr = w.session_name(a, self.task("b", "github:o/r#pull_requests:9@t"), "bot/7-add-ci")
        self.assertEqual(issue, "write:github:o/r:branch:bot/7-add-ci")
        self.assertEqual(pr, issue)  # the issue and the PR opened from its branch share one
        fork = w.session_name(a, self.task("c", "github:o/r#pull_requests:9@t"), "main", fork=True)
        self.assertEqual(fork, "write:github:o/r:pr9")
        # Read-only tasks never share a session with work that had a token.
        review = w.session_name(a, self.task("d", "github:o/r#pull_requests:9@abc", "review"))
        mention = w.session_name(a, self.task("e", "github:o/r#pull_requests:9@t", "mention"))
        self.assertEqual(review, "read:github:o/r:pr9")
        self.assertEqual(mention, review)
        self.assertNotEqual(w.session_slot(issue), w.session_slot(review))

    def test_codex_resumes_the_session_of_the_same_work(self):
        self.codex()
        a = agent(engine="codex", codexAuth="{}", model="gpt-x")
        self.assertEqual(w.run_task(RunTaskMgr(), a, "sys persona", self.task("t1")), "done")
        self.assertEqual(w.run_task(RunTaskMgr(), a, "sys persona", self.task("t2", "github:o/r#pull_requests:9@t")),
                         "done")
        first, second = self.codex_calls()
        # First task: a new, persisted session with the whole prompt.
        self.assertNotIn("--ephemeral", first["argv"])
        self.assertNotIn("resume", first["argv"])
        self.assertEqual(first["stdin"], "sys persona\n\nPLAYBOOK\n\nGUIDANCE\n\nINPUT t1")
        self.assertEqual(first["sessions"], {})
        self.assertIn(f"model_auto_compact_token_limit = {w.SESSION_COMPACT_TOKENS}", first["config"])
        self.assertIn(f"tool_output_token_limit = {w.CODEX_TOOL_OUTPUT_TOKENS}", first["config"])
        self.assertIn("[features]\ngoals = false\nsleep_tool = false", first["config"])
        # Second task (the PR from the issue's branch): the same session goes
        # on, restored into its fresh home, with only what is new.
        self.assertEqual(second["argv"][:3], ["codex", "exec", "resume"])
        self.assertEqual(second["argv"][-2:], ["th1", "-"])
        self.assertNotIn("-C", second["argv"])
        self.assertEqual(second["cwd"], WS_DIR)
        self.assertEqual(second["stdin"], w.RESUME_NOTE + "\n\nPLAYBOOK\n\nINPUT t2")
        self.assertEqual(list(second["sessions"].values()), ['{"prompt": "sys persona\\n\\nPLAYBOOK\\n\\nGUIDANCE\\n\\nINPUT t1"}\n'])
        # Stored outside the engine's reach, with both turns in it.
        entry = w.load_sessions()["write:github:o/r:branch:bot/7-add-ci"]
        self.assertEqual((entry["engine"], entry["id"]), ("codex", "th1"))
        with open(os.path.join(w.session_slot("write:github:o/r:branch:bot/7-add-ci"), entry["files"][0])) as f:
            self.assertEqual(len(f.readlines()), 2)
        self.assertEqual(os.stat(w.SESSION_DIR).st_mode & 0o777, 0o700)

    def test_reviews_and_chats_do_not_resume_write_sessions(self):
        self.codex()
        a = agent(engine="codex", codexAuth="{}")
        w.run_task(RunTaskMgr(), a, "sys", self.task("t1", "github:o/r#pull_requests:9@t"))
        w.run_task(RunTaskMgr(), a, "sys", self.task("t2", "github:o/r#pull_requests:9@abc", "review"))
        w.run_task(RunTaskMgr(), a, "sys", {"id": "t3", "kind": "manual", "title": "hi", "input": "hi"})
        _, review, chat = self.codex_calls()
        self.assertNotIn("resume", review["argv"])
        self.assertEqual(review["sessions"], {})
        self.assertTrue(review["stdin"].startswith("sys\n\n"))
        self.assertIn("--ephemeral", chat["argv"])  # a chat keeps no session
        self.assertEqual(sorted(w.load_sessions()), ["read:github:o/r:pr9", "write:github:o/r:branch:bot/7-add-ci"])

    def test_a_broken_resume_drops_the_session(self):
        self.codex()
        a = agent(engine="codex", codexAuth="{}")
        w.run_task(RunTaskMgr(), a, "sys", self.task("t1"))
        self.codex(codex_failed("stream disconnected before completion"), 1)
        mgr = RunTaskMgr()
        self.assertEqual(w.run_task(mgr, a, "sys", self.task("t2")), "error")
        self.assertEqual(w.load_sessions(), {})
        self.assertTrue(any("next attempt starts afresh" in c for _, c in mgr.events))
        self.codex()
        w.run_task(RunTaskMgr(), a, "sys", self.task("t3"))
        self.assertNotIn("resume", self.codex_calls()[-1]["argv"])

    def test_a_usage_limit_keeps_the_session(self):
        self.codex()
        a = agent(engine="codex", codexAuth="{}")
        w.run_task(RunTaskMgr(), a, "sys", self.task("t1"))
        self.codex(codex_failed("You’ve hit your usage limit."), 1)
        self.assertEqual(w.run_task(RunTaskMgr(), a, "sys", self.task("t2")), "limit")
        self.assertIn("write:github:o/r:branch:bot/7-add-ci", w.load_sessions())

    def test_another_engine_starts_afresh(self):
        self.codex()
        w.run_task(RunTaskMgr(), agent(engine="codex", codexAuth="{}"), "sys", self.task("t1"))
        self.assertIsNone(w.session_lookup("vibe", "write:github:o/r:branch:bot/7-add-ci"))
        self.assertEqual(w.load_sessions()["write:github:o/r:branch:bot/7-add-ci"]["engine"], "codex")

    def test_prune(self):
        self.codex()
        a = agent(engine="codex", codexAuth="{}")
        w.run_task(RunTaskMgr(), a, "sys", self.task("t1"))
        w.run_task(RunTaskMgr(), a, "sys", self.task("t2", "github:o/r#pull_requests:9@abc", "review"))
        os.makedirs(os.path.join(w.SESSION_DIR, "stray"))
        index = w.load_sessions()
        index["read:github:o/r:pr9"]["used"] = time.time() - (w.SESSION_KEEP_DAYS + 1) * 86400
        w.save_sessions(index)
        self.assertEqual(w.prune_sessions(), ["read:github:o/r:pr9"])
        self.assertEqual(sorted(os.listdir(w.SESSION_DIR)),
                         sorted(["index.json", os.path.basename(w.session_slot("write:github:o/r:branch:bot/7-add-ci"))]))

    def test_engine_files_are_copied_without_following_links(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(src, "d"))
        secret = os.path.join(self.tmp, "secret")
        with open(secret, "w") as f:
            f.write("root only")
        os.symlink(secret, os.path.join(src, "d", "link"))
        w.copy_engine_files(src, os.path.join(self.tmp, "dst"))
        self.assertTrue(os.path.islink(os.path.join(self.tmp, "dst", "d", "link")))
        with self.assertRaises(ValueError):
            w.copy_engine_files(os.path.join(src, "d", "link"), os.path.join(self.tmp, "dst2"))
        os.link(secret, os.path.join(src, "hard"))
        with self.assertRaises(ValueError):
            w.copy_engine_files(src, os.path.join(self.tmp, "dst3"))
        self.assertFalse(w.safe_rel("../x"))
        self.assertFalse(w.safe_rel("/etc/passwd"))

    def test_a_store_swapped_by_the_engine_is_not_used(self):
        self.codex()
        a = agent(engine="codex", codexAuth="{}")
        w.run_task(RunTaskMgr(), a, "sys", self.task("t1"))
        name = "write:github:o/r:branch:bot/7-add-ci"
        # The engine's own store: an index naming a slot that links elsewhere.
        secret = os.path.join(self.tmp, "secret")
        os.makedirs(secret)
        fake = os.path.join(self.tmp, "fake-store")
        os.makedirs(fake)
        with open(os.path.join(fake, "index.json"), "w") as f:
            json.dump({name: {"engine": "codex", "id": "th1", "files": ["x"], "used": time.time()}}, f)
        os.symlink(secret, os.path.join(fake, os.path.basename(w.session_slot(name))))
        with open(os.path.join(secret, "x"), "w") as f:
            f.write("root only")
        shutil.rmtree(w.SESSION_DIR)
        os.symlink(fake, w.SESSION_DIR)
        self.assertIsNone(w.session_lookup("codex", name))
        self.assertFalse(os.path.islink(w.SESSION_DIR))
        # A slot that resolves outside the store is refused at restore.
        os.symlink(secret, w.session_slot(name))
        run = w.TaskRun(RunTaskMgr(), a, "sys", self.task("t2"), "p", WS_DIR)
        run.session_name, run.session = name, {"id": "th1", "files": ["x"]}
        with self.assertRaises(ValueError):
            w.session_restore(run, os.path.join(self.tmp, "home"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "home", "x")))

    def test_prune_and_forget_never_go_through_a_swapped_store(self):
        victim = os.path.join(self.tmp, "victim")
        os.makedirs(os.path.join(victim, "keep-dir"))
        with open(os.path.join(victim, "keep"), "w") as f:
            f.write("root's")
        name = "read:github:o/r:pr9"
        os.makedirs(os.path.join(victim, os.path.basename(w.session_slot(name))))
        for call in (w.prune_sessions, lambda: w.forget_session(name)):
            if os.path.lexists(w.SESSION_DIR):
                w.remove_path(w.SESSION_DIR)
            os.symlink(victim, w.SESSION_DIR)
            call()
            self.assertFalse(os.path.islink(w.SESSION_DIR))
            self.assertEqual(sorted(os.listdir(victim)),
                             sorted(["keep", "keep-dir", os.path.basename(w.session_slot(name))]))

    def test_restore_refuses_links_the_engine_planted_in_its_home(self):
        a = agent(engine="vibe", accountToken="k", model="mistral-large")
        self.vibe("s1")
        self.assertEqual(w.run_task(RunTaskMgr(), a, "sys", self.task("t1")), "done")
        name = "write:github:o/r:branch:bot/7-add-ci"
        victim = os.path.join(self.tmp, "victim")
        os.makedirs(victim)
        shutil.rmtree(os.path.join(w.VIBE_STATE, "logs"))
        os.symlink(victim, os.path.join(w.VIBE_STATE, "logs"))
        fv = self.vibe("s1")
        before = len(fv.recorded())
        self.assertEqual(w.run_task(RunTaskMgr(), a, "sys", self.task("t2")), "error")
        self.assertEqual(os.listdir(victim), [])  # nothing written through the link
        self.assertEqual(len(fv.recorded()), before)  # vibe never ran
        self.assertNotIn(name, w.load_sessions())  # the next attempt starts afresh

    def test_a_failed_restore_leaves_nothing_behind(self):
        a = agent(engine="vibe", accountToken="k", model="mistral-large")
        name = "write:github:o/r:branch:bot/7-add-ci"
        slot = w.session_slot(name)
        os.makedirs(os.path.join(slot, "logs", "a"))
        with open(os.path.join(slot, "logs", "a", "j"), "w") as f:
            f.write("turn")
        os.makedirs(os.path.join(slot, "b"))
        os.makedirs(w.VIBE_STATE)
        os.symlink(self.tmp, os.path.join(w.VIBE_STATE, "b"))  # the second file's parent
        run = w.TaskRun(RunTaskMgr(), a, "sys", self.task("t1"), "p", WS_DIR)
        run.session_name, run.session = name, {"id": "s1", "files": ["logs/a", "b/c"]}
        with self.assertRaises(ValueError):
            w.session_restore(run, w.VIBE_STATE)
        self.assertFalse(os.path.lexists(os.path.join(w.VIBE_STATE, "logs", "a")))

    def test_a_session_resumes_only_into_the_same_setup(self):
        self.codex()
        a = agent(engine="codex", codexAuth="{}")
        w.run_task(RunTaskMgr(), a, "sys", self.task("t1"))
        # New persona or standing task: a fresh session.
        w.run_task(RunTaskMgr(), a, "sys v2", self.task("t2"))
        self.assertNotIn("resume", self.codex_calls()[-1]["argv"])
        w.run_task(RunTaskMgr(), a, "sys v2", self.task("t3"))
        self.assertIn("resume", self.codex_calls()[-1]["argv"])
        # A mention went without the guidance: a review does not resume it.
        self.assertNotEqual(w.session_setup("codex", "s", False), w.session_setup("codex", "s", True))

    def test_live_pids_count_threads_of_a_zombie_leader(self):
        proc = os.path.join(self.tmp, "proc")
        def status(pid, uid, state, threads):
            os.makedirs(os.path.join(proc, str(pid)))
            with open(os.path.join(proc, str(pid), "status"), "w") as f:
                f.write(f"Name:\tx\nState:\t{state}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nThreads:\t{threads}\n")
        status(10, 1000, "S (sleeping)", 1)
        status(11, 1000, "Z (zombie)", 1)   # gone
        status(12, 1000, "Z (zombie)", 3)   # its other threads still run
        status(13, 0, "S (sleeping)", 1)    # root's
        os.makedirs(os.path.join(proc, "self"))
        self.assertEqual(sorted(w.live_pids(1000, proc)), [10, 12])

    def test_session_copies_are_bounded_and_the_engine_users(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        with open(os.path.join(src, "sparse"), "wb") as f:
            f.truncate(w.SESSION_MAX_BYTES + 1)
        with self.assertRaises(ValueError):
            w.copy_engine_files(src, os.path.join(self.tmp, "dst"))
        os.remove(os.path.join(src, "sparse"))
        with unittest.mock.patch.object(w, "SESSION_MAX_FILES", 3):
            for i in range(4):
                open(os.path.join(src, str(i)), "w").close()
            with self.assertRaises(ValueError):
                w.copy_engine_files(src, os.path.join(self.tmp, "dst"))
        # A file the engine moved in from root (another owner) is refused.
        with unittest.mock.patch.object(w, "engine_uid_gid", lambda: (os.getuid() + 1, 0)):
            with self.assertRaises(ValueError):
                w.copy_engine_files(os.path.join(src, "0"), os.path.join(self.tmp, "dst2"))
            w.copy_engine_files(os.path.join(src, "0"), os.path.join(self.tmp, "dst3"), engine_owned=False)

    def test_guidance_is_never_read_through_a_link(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        secret = os.path.join(self.tmp, "secret")
        with open(secret, "w") as f:
            f.write("TOKEN=root-only")
        os.symlink(secret, os.path.join(repo, "AGENTS.md"))
        os.mkfifo(os.path.join(repo, "CONTRIBUTING.md"))
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        self.assertNotIn("root-only", w.repo_guidance(repo))
        before = self.real_guidance_digest(repo)  # neither hangs on the FIFO
        with open(secret, "w") as f:
            f.write("TOKEN=changed")
        self.assertEqual(self.real_guidance_digest(repo), before)

    def test_vibe_leaves_no_journal_behind(self):
        a = agent(engine="vibe", accountToken="k", model="mistral-large")
        self.vibe("c1")
        chat = {"id": "c", "kind": "chat", "title": "x", "input": "hi"}
        w.run_task(RunTaskMgr(), a, "sys", chat)
        unified = os.path.join(w.VIBE_STATE, "logs", "session", "unified")
        self.assertEqual(os.listdir(unified), [])

    def test_own_guidance_edits_keep_the_session(self):
        self.codex()
        a = agent(engine="codex", codexAuth="{}")
        # The run edits AGENTS.md on its branch: the prompt had g1, the
        # checkout it leaves has g2, and the next round starts from g2.
        with unittest.mock.patch.object(w, "guidance_digest", lambda repo: "g2"):
            w.run_task(RunTaskMgr(), a, "sys", self.task("t1"))
            self.guidance = "g2"
            w.run_task(RunTaskMgr(), a, "sys", self.task("t2"))
        self.assertIn("resume", self.codex_calls()[-1]["argv"])

    def test_names_keep_the_repository_path(self):
        a = agent()
        one = w.session_name(a, self.task("a", "github:a-b/c#pull_requests:1@t", "review"))
        two = w.session_name(a, self.task("b", "github:a/b-c#pull_requests:1@t", "review"))
        self.assertNotEqual(one, two)
        self.assertNotEqual(w.session_slot(one), w.session_slot(two))
        # Repo and branch stay apart: no repo/branch pair names another's work.
        one = w.session_name(a, self.task("c", "github:a/b#issues:1@assigned"), "x-branch-y")
        two = w.session_name(a, self.task("d", "github:a/b-branch-x#issues:1@assigned"), "y")
        self.assertNotEqual(one, two)
        with self.assertRaises(ValueError):
            w.session_name(a, self.task("e", "github:a/b#issues:1@assigned"), "x:y")

    def test_changed_guidance_starts_afresh(self):
        self.codex()
        a = agent(engine="codex", codexAuth="{}")
        w.run_task(RunTaskMgr(), a, "sys", self.task("t1"))
        self.guidance = "g2"  # CONTRIBUTING.md changed on the new head
        w.run_task(RunTaskMgr(), a, "sys", self.task("t2"))
        self.assertNotIn("resume", self.codex_calls()[-1]["argv"])
        w.run_task(RunTaskMgr(), a, "sys", self.task("t3"))
        self.assertIn("resume", self.codex_calls()[-1]["argv"])
        self.assertNotEqual(w.session_setup("codex", "s", True, "g", "skill@1"),
                            w.session_setup("codex", "s", True, "g", "skill@2"))

    def test_guidance_digest_follows_the_guidance_files(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        with open(os.path.join(repo, "CONTRIBUTING.md"), "w") as f:
            f.write("run make check")
        with open(os.path.join(repo, "notes.md"), "w") as f:
            f.write("not guidance")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        first = self.real_guidance_digest(repo)
        with open(os.path.join(repo, "notes.md"), "w") as f:
            f.write("still not guidance")
        self.assertEqual(self.real_guidance_digest(repo), first)
        with open(os.path.join(repo, "CONTRIBUTING.md"), "w") as f:
            f.write("run make check-all")
        self.assertNotEqual(self.real_guidance_digest(repo), first)

    def test_every_store_operation_stops_the_engine_first(self):
        calls = []
        with unittest.mock.patch.object(w, "kill_engine_processes", lambda: calls.append(1)):
            w.prune_sessions()
            w.forget_session("x")
            w.session_lookup("codex", "x")
        self.assertEqual(len(calls), 3)  # each checks the store once

    def test_store_leaves_engine_files_alone_while_the_engine_may_run(self):
        root = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(root, "s"))
        with open(os.path.join(root, "s", "j"), "w") as f:
            f.write("turn")
        run = w.TaskRun(RunTaskMgr(), agent(), "sys", self.task("t1"), "p", WS_DIR)
        run.session_name = "write:github:o/r:branch:b"

        def survivor():
            raise OSError("engine processes still running: [42]")
        tmp = w.session_slot(run.session_name) + ".new"
        os.makedirs(tmp)
        with unittest.mock.patch.object(w, "kill_engine_processes", survivor), \
                unittest.mock.patch.object(w.shutil, "rmtree", side_effect=AssertionError("store touched")):
            w.session_store(run, "vibe", "s", root, ["s"])
        self.assertTrue(os.path.isdir(tmp))  # nothing in the store is touched either
        self.assertTrue(os.path.exists(os.path.join(root, "s", "j")))
        self.assertNotIn("write:github:o/r:branch:b", w.load_sessions())

    def vibe(self, sid):
        """A fake vibe that journals session sid (in Vibe's home, like the
        real one) and names it in its export."""
        export = {"outcome": "finished", "session_id": sid, "usage": {}}
        fv = FakeVibe(self.tmp, [(['{"type":"message","role":"assistant","content":[{"type":"text","text":"ok"}]}'],
                                  0, export)])
        with open(fv.script) as f:
            body = f.read()
        journal = os.path.join(w.VIBE_STATE, "logs", "session", "unified", sid)
        body = body.replace("import json, os, sys\n", "import json, os, sys\n"
                            f"seen = sorted(os.listdir({os.path.dirname(journal)!r})) "
                            f"if os.path.isdir({os.path.dirname(journal)!r}) else []\n"
                            f"os.makedirs({journal!r}, exist_ok=True)\n"
                            f"open(os.path.join({journal!r}, 'journal.jsonl'), 'a').write('turn\\n')\n"
                            f"open({os.path.join(self.tmp, 'vibe-seen.jsonl')!r}, 'a').write(json.dumps(seen) + '\\n')\n", 1)
        with open(fv.script, "w") as f:
            f.write(body)
        self.addCleanup(fv.use())
        return fv

    def test_vibe_resumes_the_session_of_the_same_work(self):
        a = agent(engine="vibe", accountToken="k", model="mistral-large")
        fv = self.vibe("s1")
        self.assertEqual(w.run_task(RunTaskMgr(), a, "sys persona", self.task("t1")), "done")
        first = fv.recorded()[-1]
        self.assertNotIn("--resume", first["argv"])
        self.assertIn("--model", first["argv"])
        # Moved out of Vibe's shared home into the store.
        self.assertFalse(os.path.exists(os.path.join(w.VIBE_STATE, "logs", "session", "unified", "s1")))
        fv = self.vibe("s1")
        self.assertEqual(w.run_task(RunTaskMgr(), a, "sys persona", self.task("t2")), "done")
        second = fv.recorded()[-1]
        self.assertEqual(second["argv"][second["argv"].index("--resume") + 1], "s1")
        self.assertNotIn("--model", second["argv"])
        with open(second["argv"][second["argv"].index("--prompt-file") + 1]) as f:
            self.assertEqual(f.read(), w.RESUME_NOTE + "\n\nPLAYBOOK\n\nINPUT t2")
        with open(os.path.join(self.tmp, "vibe-seen.jsonl")) as f:
            seen = [json.loads(l) for l in f]
        self.assertEqual(seen, [[], ["s1"]])  # restored for the resume only
        entry = w.load_sessions()["write:github:o/r:branch:bot/7-add-ci"]
        with open(os.path.join(w.session_slot("write:github:o/r:branch:bot/7-add-ci"), entry["files"][0],
                               "journal.jsonl")) as f:
            self.assertEqual(f.read(), "turn\nturn\n")
        self.assertFalse(os.path.exists(os.path.join(w.VIBE_STATE, "logs", "session", "unified", "s1")))
