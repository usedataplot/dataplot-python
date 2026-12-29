from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import usedataplot
from usedataplot import Client

HERE = Path(__file__).parent


class FakeServer:
    """A stand-in for the ingestion service: remembers every batch, and answers in turn."""

    def __init__(self, *answers: Any) -> None:
        self.batches: list[list[dict[str, Any]]] = []
        self.keys: list[str] = []
        left = list(answers)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert self.path == "/v1/events"
                outer.keys.append(self.headers["Authorization"])
                outer.batches.append(body["events"])
                answer = left.pop(0) if left else 202
                status, headers = answer if isinstance(answer, tuple) else (answer, {})
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(b'{"accepted":1,"rejected":[]}')

            def log_message(self, *_: Any) -> None:
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"http://127.0.0.1:{self._http.server_port}"
        threading.Thread(target=self._http.serve_forever, args=(0.01,), daemon=True).start()

    @property
    def events(self) -> list[dict[str, Any]]:
        return [event for batch in self.batches for event in batch]

    @property
    def names(self) -> list[str]:
        return [event["event"] for event in self.events]

    def close(self) -> None:
        self._http.shutdown()
        self._http.server_close()


class TestCase(unittest.TestCase):
    def setup(self, *answers: Any, **options: Any) -> tuple[FakeServer, Client]:
        server = FakeServer(*answers)
        self.addCleanup(server.close)
        client = Client("dp_test", server.host, **options)
        self.addCleanup(client.shutdown)
        return server, client


class Conformance(TestCase):
    """What every SDK sends. See the `$comment` in the fixture."""

    def test_scenarios(self) -> None:
        fixture = json.loads((HERE / "protocol/fixtures/sdk.json").read_text("utf-8"))
        for scenario in fixture["scenarios"]:
            # Whether to record somebody is for your own code to know: a server has no device to ask.
            if any(call["method"] == "optOut" for call in scenario["calls"]):
                continue
            with self.subTest(scenario["name"]):
                server, client = self.setup()
                person = client.person()
                for call in scenario["calls"]:
                    getattr(person, call["method"])(*call["args"])
                    if "mutate" in call:
                        call["args"][1].update(call["mutate"])
                client.flush()
                self.assertEqual(server.names, [event["event"] for event in scenario["expect"]])
                ids: dict[str, Any] = {}
                for event, expected in zip(server.events, scenario["expect"]):
                    self.check(event, expected, ids)
                    uuid.UUID(event["event_id"])
                    for field in ("timestamp", "sent_at"):
                        self.assertRegex(event[field], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
                    self.assertEqual(event["context"]["library"], "dataplot-python")
                    self.assertEqual(event["context"]["library_version"], usedataplot.__version__)
                self.assertEqual(
                    len({event["event_id"] for event in server.events}), len(server.events)
                )

    def check(self, actual: Any, expected: Any, ids: dict[str, Any]) -> None:
        if expected == "$absent":
            self.assertIsNone(actual)
        elif isinstance(expected, str) and expected.startswith("$anonymous_id"):
            self.assertIsInstance(actual, str)
            if expected not in ids:
                self.assertNotIn(actual, ids.values())
            self.assertEqual(ids.setdefault(expected, actual), actual)
        elif isinstance(expected, dict):
            for name, value in expected.items():
                self.check((actual or {}).get(name), value, ids)
        else:
            self.assertEqual(actual, expected)


class Events(TestCase):
    def test_keeps_people_apart(self) -> None:
        server, client = self.setup(context={"app_version": "1.2.0"})
        ada = client.person("ada", ip="203.0.113.7", user_agent="Firefox")
        bob = client.person("bob")
        ada.group("acme")
        bob.track("b")
        ada.track(name="Invoice paid", properties={"amount": 49})
        client.flush()
        _, second, third = server.events
        self.assertEqual(second["user_id"], "bob")
        self.assertNotIn("anonymous_id", second)
        self.assertNotIn("group_id", second["context"])
        self.assertEqual(third["event"], "invoice_paid")
        self.assertEqual(third["properties"], {"amount": 49})
        expected = {
            "group_id": "acme",
            "event_name": "Invoice paid",
            "ip": "203.0.113.7",
            "user_agent": "Firefox",
            "app_version": "1.2.0",
            "platform": "server",
        }
        self.assertLessEqual(expected.items(), third["context"].items())

    def test_blocked_properties_do_not_leave(self) -> None:
        server, client = self.setup(blocked=["email"])
        client.person("ada").identify(
            "ada", {"Email": "a@example.com", "contacts": [{"email": 1, "role": "owner"}]}
        )
        client.flush()
        self.assertEqual(server.events[0]["properties"], {"contacts": [{"role": "owner"}]})

    def test_what_is_not_json(self) -> None:
        server, client = self.setup()
        when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        loop: dict[str, Any] = {}
        loop["loop"] = loop
        person = client.person("ada")
        person.track("odd", {"when": when, "nan": float("nan"), "thing": object(), "æ": "ø"})
        person.track("loop", loop)
        person.track("large", {"text": "x" * 40_000})
        person.track("list", ["a"])  # type: ignore[arg-type]
        person.track(None)
        person.track(7)  # type: ignore[arg-type]
        person.identify(None)  # type: ignore[arg-type]
        client.flush()
        self.assertEqual(server.names, ["odd"])
        self.assertEqual(
            server.events[0]["properties"],
            {"when": "2026-01-02T03:04:05Z", "nan": None, "æ": "ø"},
        )


class Sending(TestCase):
    def wait_for(self, server: FakeServer, count: int) -> None:
        until = time.monotonic() + 5
        while len(server.events) < count and time.monotonic() < until:
            time.sleep(0.005)
        self.assertEqual(len(server.events), count)

    def test_by_itself(self) -> None:
        server, client = self.setup(flush_at=2, flush_interval=0.05)
        client.person("ada").track("alone")
        self.wait_for(server, 1)
        client.configure(flush_interval=60)
        client.person("ada").track("first")
        client.person("ada").track("second")
        self.wait_for(server, 3)

    def test_retries_with_the_same_id(self) -> None:
        for answer in (500, 408, (429, {"Retry-After": "0"})):
            with self.subTest(answer):
                server, client = self.setup(answer)
                client.person("ada").track("a")
                client.flush()
                self.wait_for(server, 2)
                self.assertEqual(server.events[0]["event_id"], server.events[1]["event_id"])

    def test_survives_a_lost_connection(self) -> None:
        server, client = self.setup()
        client.configure(host="http://127.0.0.1:1")
        client.person("ada").track("a")
        client.flush()
        client.configure(host=server.host)
        client.flush()
        self.assertEqual(server.names, ["a"])

    def test_splits_what_is_too_large(self) -> None:
        server, client = self.setup(413)
        for name in "abc":
            client.person("ada").track(name)
        client.flush()
        self.assertEqual([len(batch) for batch in server.batches], [3, 2, 1])

    def test_stops_when_the_key_is_refused(self) -> None:
        server, client = self.setup(401)
        with self.assertLogs("usedataplot", "WARNING"):
            client.person("ada").track("a")
            client.flush()
        client.flush()
        self.assertEqual(len(server.batches), 1)
        client.configure(api_key="dp_new")
        client.flush()
        self.assertEqual(server.keys, ["Bearer dp_test", "Bearer dp_new"])

    def test_pauses_when_the_allowance_is_used_up(self) -> None:
        server, client = self.setup(402)
        client.person("ada").track("dropped")
        client.flush()
        client.person("ada").track("waits")
        client.flush()
        self.assertEqual(server.names, ["dropped"])

    def test_drops_what_cannot_help(self) -> None:
        server, client = self.setup(400)
        client.person("ada").track("bad")
        client.flush()
        client.flush()
        self.assertEqual(len(server.batches), 1)

    def test_keeps_the_newest(self) -> None:
        server, client = self.setup(max_queue_size=2)
        for name in "abc":
            client.person("ada").track(name)
        client.flush()
        self.assertEqual(server.names, ["b", "c"])

    def test_large_queues_go_in_batches(self) -> None:
        server, client = self.setup(503, max_queue_size=2000)
        with client._sender._sending:  # Nothing leaves while these are added.
            for _ in range(501):
                client.person("ada").track("a")
        client.flush()
        client.flush()
        self.assertEqual(len({event["event_id"] for event in server.events}), 501)
        self.assertLessEqual(max(map(len, server.batches)), 500)

    def test_nothing_after_shutdown(self) -> None:
        server, client = self.setup()
        client.person("ada").track("a")
        client.shutdown()
        client.person("ada").track("late")
        client.flush()
        self.assertEqual(server.names, ["a"])

    def test_before_initialize(self) -> None:
        with self.assertLogs("usedataplot", "WARNING"):
            usedataplot.person("ada").track("a")

    def run_script(self, script: str, host: str) -> None:
        env = {**os.environ, "HOST": host, "PYTHONPATH": str(HERE.parent / "src")}
        subprocess.run([sys.executable, "-c", script], env=env, check=True, timeout=20)

    def test_sends_what_is_left_when_python_exits(self) -> None:
        server, _ = self.setup()
        self.run_script(
            "import os, usedataplot as d; d.initialize('dp_x', os.environ['HOST']);"
            "d.person('ada').track('last')",
            server.host,
        )
        self.assertEqual(server.names, ["last"])

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_works_after_a_fork(self) -> None:
        server, _ = self.setup()
        self.run_script(
            "import os, usedataplot as d; d.initialize('dp_x', os.environ['HOST'])\n"
            "d.person('ada').track('parent')\n"
            "if os.fork() == 0:\n"
            "    d.person('ada').track('child'); d.flush(); os._exit(0)\n"
            "os.wait()",
            server.host,
        )
        self.assertEqual(sorted(server.names), ["child", "parent"])


if __name__ == "__main__":
    unittest.main()
