from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from gerrit import Client, GerritError, atomic_json, private_dir
import review_session as session
from test_gerrit import CONFIG


def until(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(.025)
    raise AssertionError("Timed out waiting for test session")


class FakeEngine:
    def __init__(self, notify, call_tool):
        self.notify, self.call_tool, self.calls, self.writes = notify, call_tool, [], []

    def write(self, item):
        self.writes.append(item)

    def rpc(self, method, params):
        self.calls.append((method, params))
        if method == "config/read":
            return {"config": {"mcp_servers": {"external": {"enabled": True}}}}
        if method == "model/list":
            if params["cursor"]:
                return {"data": [{"model": "second", "hidden": True}]}
            return {"data": [{"model": "fixture-model"}], "nextCursor": "page2"}
        if method == "thread/start":
            return {"thread": {"id": "fixture-thread", "ephemeral": True}, "model": "fixture-model"}
        if method == "turn/start":
            return {"turn": {"id": "fixture-turn", "status": "inProgress"}}
        return {}


class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.client = Client(config=CONFIG, state=self.temp.name)
        self.conversation = session.Conversation(private_dir(Path(self.temp.name) / "session"), self.client, FakeEngine)
        until(lambda: self.conversation.status == "idle")

    def tearDown(self):
        self.temp.cleanup()

    def test_ephemeral_thread_and_tools_are_scoped(self):
        start = next(params for method, params in self.conversation.engine.calls if method == "thread/start")
        self.assertTrue(start["ephemeral"])
        self.assertEqual(start["environments"], [])
        self.assertEqual(start["sandbox"], "read-only")
        self.assertFalse(start["config"]["mcp_servers"]["external"]["enabled"])
        names = {tool["name"] for tool in start["dynamicTools"]}
        self.assertEqual(names, session.READ_TOOLS)
        self.assertNotIn("gerrit_publish_review", names)
        self.assertNotIn("gerrit_send_review", names)

    def test_desktop_proxy_used_only_when_no_explicit_proxy(self):
        def value(args, **kwargs):
            return {"mode": b"'manual'", "host": b"'127.0.0.1'", "port": b"16666"}[args[-1]]
        with patch.object(session.subprocess, "check_output", side_effect=value):
            result = session.desktop_proxy_environment({})
            self.assertEqual(result["https_proxy"], "http://127.0.0.1:16666")
            self.assertIn("127.0.0.1", result["no_proxy"])
            self.assertEqual(session.desktop_proxy_environment({"HTTPS_PROXY": "http://explicit:1234"}), {"HTTPS_PROXY": "http://explicit:1234"})

    def test_public_deltas_before_completion_and_no_raw_reasoning(self):
        c = self.conversation
        c.send("Review fixture", "a" * 32)
        until(lambda: c.status == "inProgress")
        c.notification("item/reasoning/textDelta", {"delta": "raw-hidden-content"})
        c.notification("item/agentMessage/delta", {"threadId": c.thread_id, "itemId": "message", "delta": "Checking callers"})
        data = c.snapshot()
        self.assertEqual(data["status"], "inProgress")
        self.assertEqual(data["messages"][-1]["text"], "Checking callers")
        self.assertNotIn("raw-hidden-content", json.dumps(data))
        self.assertFalse(c.snapshot(data["cursor"])["changed"])
        c.notification("turn/completed", {"turn": {"id": "fixture-turn", "status": "failed", "error": {"message": "fixture failure"}}})
        self.assertEqual(c.snapshot()["status"], "failed")
        self.assertEqual(c.snapshot()["messages"][-1]["text"], "fixture failure")

    def test_reconnect_refreshes_live_catalog_without_replacing_thread(self):
        c = self.conversation
        c.engine.process = type("Live", (), {"poll": lambda self: None})()
        with patch.object(c.engine, "rpc", return_value={"data": [{"model": "new"}]}):
            c.reconnect()
        self.assertEqual(set(c.snapshot()["models"]), {"fixture-model", "new"})
        self.assertEqual(c.thread_id, "fixture-thread")
        with patch.object(c.engine, "rpc", return_value={"data": []}), self.assertRaises(GerritError):
            c.reconnect()
        self.assertIn("new", c.snapshot()["models"])

    def test_chatgpt_uses_compatible_config_and_isolated_home(self):
        home = Path(self.temp.name)
        with patch.object(session, "codex_binary", return_value="codex"), \
                patch.object(session, "desktop_proxy_environment", return_value={"OPENAI_API_KEY": "ignored"}), \
                patch.object(session.subprocess, "Popen") as spawn, patch.object(session.threading, "Thread"):
            session.AppServer(None, None, (home, "openai", None))
        args, kwargs = spawn.call_args
        command = args[0]
        self.assertNotIn("--forced-login-method", command)
        for setting in ('forced_login_method="chatgpt"', 'model_provider="openai"'):
            self.assertEqual(command[command.index(setting) - 1], "-c")
        self.assertEqual(kwargs["env"]["CODEX_HOME"], str(home))
        self.assertNotIn("OPENAI_API_KEY", kwargs["env"])

    def test_process_exit_reports_code_and_reaps_child(self):
        binary = Path(self.temp.name) / "exit-two"
        binary.write_text("#!/bin/sh\nexit 2\n")
        binary.chmod(0o700)
        with patch.object(session, "codex_binary", return_value=str(binary)):
            engine = session.AppServer(lambda *args: None, None)
        try:
            until(lambda: engine.exit_message)
            self.assertEqual(engine.process.returncode, 2)
            with self.assertRaisesRegex(GerritError, "退出码 2"):
                engine.rpc("initialize", {})
        finally:
            engine.close()

    def test_account_isolation_and_relay_model(self):
        root = Path(self.temp.name)
        for name in (".codex", ".codex-account2"):
            home = private_dir(root / name)
            atomic_json(home / "auth.json", {"auth_mode": "chatgpt"})
        atomic_json(root / ".codex/channel-switch.json", {"gateway": "gateway-model"})
        with patch.dict(os.environ, {"HOME": str(root)}):
            self.assertEqual(list(session.channels()), ["codex", "codex2", "relay:gateway"])
            self.assertEqual(len({session.paths(self.client, key) for key in session.channels()}), 3)
            with self.assertRaises(GerritError):
                session.request(self.client, channel="codex3")
            self.assertEqual(session.channel_info("codex2")[1], (home, "openai", None))
            self.assertEqual(session.channel_info("relay:gateway")[1][1:], ("gateway", "gateway-model"))
        self.conversation.engine.relay_model = "gateway-model"
        self.assertEqual(session.model_catalog(self.conversation.engine), {"gateway-model": "gateway-model"})

    def test_mismatched_provider_blocks_review(self):
        directory = private_dir(Path(self.temp.name) / "mismatch")
        other = session.Conversation(directory, self.client, lambda a, b, profile: FakeEngine(a, b),
                                     profile=(directory, "openai", None))
        until(lambda: other.snapshot()["status"] == "failed")
        with self.assertRaises(GerritError):
            other.send("review", "c" * 32)
        self.assertFalse(any(method == "thread/start" for method, _ in other.engine.calls))

    def test_switch_model_in_same_review_thread(self):
        c = self.conversation
        self.assertEqual(set(c.snapshot()["models"]), {"fixture-model", "second"})
        with self.assertRaises(GerritError):
            c.send("bad", "a" * 32, model="unknown")
        for key, model in [("a", "second"), ("b", "fixture-model")]:
            c.send("review", key * 32, model=model)
            until(lambda: c.status == "inProgress")
            self.assertEqual(c.snapshot()["model"], model)
            turn = [p for name, p in c.engine.calls if name == "turn/start"][-1]
            self.assertEqual((turn["threadId"], turn["model"]), ("fixture-thread", model))
            c.notification("turn/completed", {"turn": {"id": "fixture-turn", "status": "completed"}})

    def test_retry_is_deduplicated_and_active_turn_is_not_duplicated(self):
        c = self.conversation
        c.send("first", "a" * 32)
        self.assertTrue(c.send("first", "a" * 32)["reused"])
        with self.assertRaises(GerritError) as raised:
            c.send("another", "b" * 32)
        self.assertEqual(raised.exception.code, "SESSION_BUSY")
        until(lambda: c.status == "inProgress")
        c.interrupt()
        self.assertEqual(c.status, "interrupting")
        c.notification("turn/completed", {"turn": {"id": "fixture-turn", "status": "interrupted"}})
        c.send("follow up", "c" * 32)
        until(lambda: c.snapshot()["status"] == "inProgress")
        self.assertEqual(len([x for x in c.engine.calls if x[0] == "thread/start"]), 1)

    def test_dynamic_reads_cannot_escape_target_or_publish(self):
        c = self.conversation
        c.target = {"change": "123", "revision": "a" * 40}
        with patch("server.call") as call:
            for tool, arguments in [
                ("gerrit_publish_review", {}),
                ("gerrit_get_diff", {"change": "124", "revision": "a" * 40}),
                ("gerrit_get_diff", {"change": "123", "revision": "b" * 40}),
                ("gerrit_get_diff", {"change": "123", "revision": "a" * 40, "server": "other"})]:
                result = c.tool_call({"threadId": c.thread_id, "callId": tool + json.dumps(arguments), "tool": tool, "arguments": arguments})
                self.assertFalse(result["success"])
            call.assert_not_called()
            call.return_value = {"isError": False, "structuredContent": {"diff": "fixture"}}
            self.assertTrue(c.tool_call({"threadId": c.thread_id, "callId": "ok", "tool": "gerrit_get_diff",
                                        "arguments": {"change": "123", "revision": "a" * 40}})["success"])
            self.assertEqual(call.call_args[0][1]["server"], "test")

    def test_failed_connection_does_not_spawn_a_second_worker(self):
        directory, endpoint = session.paths(self.client)
        atomic_json(directory / "worker.json", {"token": "fixture-token"})
        with patch.object(session, "exchange", side_effect=TimeoutError()), patch.object(session.subprocess, "Popen") as spawn:
            with self.assertRaises(GerritError):
                session.request(self.client)
            spawn.assert_not_called()

    def test_uncertain_start_cannot_be_resent_as_a_new_turn(self):
        c = self.conversation
        with patch.object(c.engine, "rpc", side_effect=GerritError("CODEX_TIMEOUT", "fixture timeout")):
            c.send("first", "d" * 32)
            until(lambda: c.status == "uncertain")
        with self.assertRaises(GerritError) as raised:
            c.send("retry", "e" * 32)
        self.assertEqual(raised.exception.code, "SESSION_BUSY")


FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, sys, threading, time
lock=threading.Lock()
def emit(data):
 with lock:
  print(json.dumps(data),flush=True)
def complete(turn):
 emit({'method':'item/agentMessage/delta','params':{'threadId':'fixture-thread','turnId':turn,'itemId':'m'+turn,'delta':'Checking fixture'}})
 deadline=time.monotonic()+8
 while time.monotonic()<deadline and not os.path.exists(os.environ['GERRIT_REVIEW_TEST_LOG']+'.continue'):time.sleep(.01)
 emit({'method':'item/agentMessage/delta','params':{'threadId':'fixture-thread','turnId':turn,'itemId':'m'+turn,'delta':' complete'}})
 emit({'method':'turn/completed','params':{'threadId':'fixture-thread','turn':{'id':turn,'status':'completed'}}})
counter=0
for line in sys.stdin:
 row=json.loads(line); method=row.get('method')
 if not method:continue
 with open(os.environ['GERRIT_REVIEW_TEST_LOG'],'a') as log:log.write(json.dumps(row)+'\n')
 if 'id' not in row:continue
 result={}
 if method=='config/read':result={'config':{}}
 if method=='thread/start':result={'thread':{'id':'fixture-thread','ephemeral':True},'model':'fixture-model'}
 if method=='turn/start':
  counter+=1; turn=str(counter); result={'turn':{'id':turn,'status':'inProgress'}}
 emit({'id':row['id'],'result':result})
 if method=='turn/start':
  emit({'method':'turn/started','params':{'threadId':'fixture-thread','turn':{'id':turn}}})
  threading.Thread(target=complete,args=(turn,),daemon=True).start()
'''


class SharedWorkerTests(unittest.TestCase):
    def test_reopen_across_processes_reuses_one_conversation_and_streams(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            binary, log = root / "codex", root / "rpc.log"
            binary.write_text(FAKE_CODEX); binary.chmod(0o700)
            config = root / "config.json"; atomic_json(config, CONFIG)
            environment = {"HOME": str(root), "GERRIT_REVIEW_CONFIG": str(config), "GERRIT_REVIEW_STATE": str(root / "data"),
                           "GERRIT_REVIEW_CODEX": str(binary), "GERRIT_REVIEW_TEST_LOG": str(log)}
            with patch.dict(os.environ, environment):
                client = Client()
                try:
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        opened = list(pool.map(lambda _: session.request(client), range(4)))
                    self.assertEqual(len({x["sessionId"] for x in opened}), 1)
                    data = until(lambda: (lambda x: x if x["status"] == "idle" else None)(session.request(client)))
                    self.assertEqual(data["threadId"], "fixture-thread")
                    directory, endpoint = session.paths(client)
                    self.assertEqual(endpoint.stat().st_mode & 0o777, 0o600)
                    self.assertEqual((directory / "transcript.json").stat().st_mode & 0o777, 0o600)
                    process = subprocess.run([sys.executable, str(Path(__file__).with_name("server.py")), "call", "gerrit_review_session"],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, env=dict(os.environ), timeout=10)
                    self.assertEqual(process.returncode, 0, process.stderr)
                    reopened = json.loads(process.stdout)["structuredContent"]
                    self.assertEqual(reopened["sessionId"], data["sessionId"])
                    session.request(client, "send", message="Review fixture", request_id="a" * 32)
                    session.request(client, "send", message="Review fixture", request_id="a" * 32)
                    partial = until(lambda: (lambda x: x if x["status"] == "inProgress" and any(m["role"] == "assistant" for m in x["messages"]) else None)(session.request(client)))
                    self.assertEqual(partial["messages"][-1]["text"], "Checking fixture")
                    Path(str(log) + ".continue").touch()
                    until(lambda: session.request(client)["status"] == "completed")
                    session.request(client, "send", message="Follow up", request_id="b" * 32)
                    until(lambda: session.request(client)["status"] == "completed")
                    rows = [json.loads(x) for x in log.read_text().splitlines()]
                    self.assertEqual(sum(x["method"] == "thread/start" for x in rows), 1)
                    self.assertEqual(sum(x["method"] == "turn/start" for x in rows), 2)
                    self.assertTrue(next(x["params"] for x in rows if x["method"] == "thread/start")["ephemeral"])
                finally:
                    session.request(client, "shutdown")
                    _, endpoint = session.paths(client)
                    until(lambda: not endpoint.exists())


if __name__ == "__main__":
    unittest.main()
