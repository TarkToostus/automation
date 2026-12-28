"""Offline command-hook tests. All identifiers and content are synthetic."""

import ast
import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import unittest
import urllib.error
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import tark_cli


class SecondReadingTests(unittest.TestCase):
    def setUp(self):
        self.tark = tark_cli
        self.setting = {
            "command": [sys.executable, "reader-stub"],
            "boards": [{"board_id": 901, "project_id": 902}],
            "mode": "on",
            "since": "2026-01-02T03:04:05+00:00",
        }
        self.config = {"url": "https://default.example", "second_reader": self.setting}
        self.card = {
            "id": 903,
            "board": 901,
            "board_id": 901,
            "project_id": 902,
            "name": "Sample title",
            "description": "Sample description",
            "wiki": "Sample embedded wiki",
            "project_name": "Sample project",
            "column_name": "Sample column",
            "priority": "medium",
            "assignee_name": None,
            "stage": "work",
            "claim_token": "abcdefgh1234",
            "claim_holder": "sample-holder",
            "total_hours": 2,
        }
        self.wiki = "## Sample\n\nSample body ü.\n\n## Other\n\nOther body.\n"
        self.verdict = "UNSAFE: sample reason"
        self.answers = {"lookup": "unknown", "judge": "clean"}
        self.requests = []
        self.events = []
        self.reader_error = None
        self.raw_answer = None
        self.debug = False
        self.first_error = None
        self.provider = mock.Mock(side_effect=self._provider)
        self.cache_write = mock.Mock()
        for patch in (
            mock.patch.dict(os.environ, {"TARK_SAFETY_CHECK": "1"}, clear=True),
            mock.patch.object(self.tark, "_PROFILE", ""),
            mock.patch.object(self.tark, "_URL_OVERRIDE", ""),
            mock.patch.object(
                self.tark, "_load_config", side_effect=lambda: self.config
            ),
            mock.patch.object(
                self.tark, "_SAFETY_PROVIDERS", [("stub", self.provider)]
            ),
            mock.patch.object(self.tark._sc, "lookup", return_value=False),
            mock.patch.object(self.tark._sc, "record_safe", self.cache_write),
            mock.patch.object(self.tark, "_get", side_effect=self._get),
            mock.patch.object(self.tark.subprocess, "run", side_effect=self._reader),
            mock.patch.object(
                self.tark.urllib.request,
                "urlopen",
                side_effect=AssertionError("network forbidden"),
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _provider(self, prompt, payload, timeout):
        self.events.append("first")
        if self.debug:
            print("sample debug " + payload)
            print("sample debug " + payload, file=sys.stderr)
        if self.first_error:
            raise self.first_error
        return self.verdict, "stub-ok" if self.verdict else "stub-down"

    def _get(self, path, **params):
        self.events.append(path)
        if path.endswith("/wiki/"):
            return {"wiki": self.wiki, "name": "Sample wiki name"}
        if "task-comments/" in path:
            return {"results": [{"id": 904, "task": 903, "text": "Sample comment"}]}
        return copy.deepcopy(self.card)

    def _reader(self, command, **kwargs):
        self.assertEqual(command, self.setting["command"])
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["timeout"], 120)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertIsInstance(kwargs["input"], bytes)
        request = json.loads(kwargs["input"])
        self.requests.append(request)
        self.events.append(request["op"])
        self.assertEqual(
            set(request),
            {
                "v",
                "op",
                "output",
                "sha256",
                "kind",
                "section",
                "wiki_read",
                "card",
                "mode",
                "since",
            },
        )
        self.assertEqual(
            request["sha256"],
            hashlib.sha256(request["output"].encode("utf-8")).hexdigest(),
        )
        self.assertEqual(request["card"], self.card)
        if request["op"] == "judge" and self.reader_error:
            raise self.reader_error
        if request["op"] == "judge" and self.raw_answer is not None:
            return self.raw_answer
        answer = {
            "v": 1,
            "verdict": self.answers[request["op"]],
            "sha256": request["sha256"],
        }
        if (request["op"] == "judge" and getattr(self, "wrong_hash", False)) or (
            request["op"] == "lookup" and getattr(self, "wrong_lookup_hash", False)
        ):
            answer["sha256"] = "0" * 64
        return subprocess.CompletedProcess(command, 0, json.dumps(answer).encode(), b"")

    def _run(self, kind="wiki", json_output=False, **overrides):
        values = {
            "id": 903,
            "task_id": 903,
            "task": 903,
            "action": "get",
            "json": json_output,
            "section": "## Sample" if kind == "section" else None,
            "headings": kind == "headings",
            "no_safety": False,
        }
        values.update(overrides)
        args = Namespace(**values)
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with (
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(sys, "stderr", err),
        ):
            try:
                if kind == "task":
                    self.tark.cmd_task(args)
                elif kind == "comments":
                    self.tark.cmd_comments(args)
                elif kind == "team":
                    verdict, tried = self.tark._safety_screen(
                        "wiki", "Sample", self.wiki
                    )
                    print(json.dumps([verdict, tried]))
                elif kind in ("email", "whatsapp"):
                    self.tark._safety_check_or_die(kind, "Sample", self.wiki, False)
                    print("Sample consumer output")
                else:
                    self.tark.cmd_wiki(args)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue().encode("utf-8"), err.getvalue().encode("utf-8")

    def _reset_calls(self):
        self.requests.clear()
        self.events.clear()
        self.provider.reset_mock()
        self.cache_write.reset_mock()

    def _off(self, kind="wiki", json_output=False, **overrides):
        setting = self.config.pop("second_reader", None)
        try:
            return self._run(kind, json_output, **overrides)
        finally:
            if setting is not None:
                self.config["second_reader"] = setting

    def _assert_control(self, kind, **overrides):
        for verdict in ("SAFE", "UNSAFE: sample reason", None):
            self.verdict = verdict
            self._reset_calls()
            expected, stored = self._legacy_expected(kind, **overrides)
            self.assertEqual(self._off(kind, **overrides), expected)
            self.assertEqual(self.cache_write.call_args_list, stored)
            calls = self.provider.call_count
            self._reset_calls()
            self.assertEqual(self._run(kind, **overrides), expected)
            self.assertEqual(self.provider.call_count, calls)
            self.assertEqual(self.requests, [])
            self.assertEqual(self.cache_write.call_args_list, stored)

    def _legacy_expected(self, kind, **overrides):
        # Fixed plain-output oracle derived from HEAD before the hook existed.
        wiki = "## Sample\n\nSample body ü.\n\n## Other\n\nOther body.\n"
        records = {
            "task": ("task", "Sample title", "Sample description", "86ff1bba"),
            "wiki": ("wiki", "task #903", wiki, "8a3a0ac2"),
            "section": ("wiki", "task #903", "Sample body ü.", "30c8c30a"),
            "headings": ("wiki", "task #903 headings", "Sample\nOther", "801cbfaf"),
            "comments": ("comment", "1 task comments", "Sample comment", "a56957ce"),
            "email": ("email", "Sample", wiki, "bfb3853c"),
            "whatsapp": ("whatsapp", "Sample", wiki, "52cbd109"),
            "team": ("wiki", "Sample", wiki, "1bf834bf"),
        }
        outputs = {
            "task": (
                b"\n  #903 Sample title\n"
                b"  Project: Sample project  Column: Sample column\n"
                b"  Priority: medium  Assignee: -\n"
                b"  Stage: work\n"
                b"  Claim: sample-holder (token abcdefgh)\n"
                b"  Hours: 2\n\n  Sample description\n\n"
            ),
            "wiki": (wiki + "\n").encode(),
            "section": "Sample body ü.\n".encode(),
            "headings": b"    1  ## Sample\n    1  ## Other\ntotal: 7 lines, 49 chars, 2 sections\n",
            "comments": (
                b"\n  TASK COMMENTS (1)\n\n"
                b"ID   Task  Author  Created  Text          \n"
                b"---  ----  ------  -------  --------------\n"
                b"904  903                    Sample comment\n\n"
            ),
            "email": b"Sample consumer output\n",
            "whatsapp": b"Sample consumer output\n",
        }
        mode, title, body, fingerprint = records[kind]
        bypass = (
            overrides.get("no_safety") or os.environ.get("TARK_SAFETY_CHECK") == "0"
        )
        if bypass:
            return (0, outputs[kind], b""), []
        progress = (
            f"[safety] try provider=stub mode={mode} hash={fingerprint}\n".encode()
        )
        stored = [mock.call(mode, title, body)] if self.verdict == "SAFE" else []
        if kind == "team":
            output = {
                "SAFE": b'["SAFE", ["stub-ok"]]\n',
                "UNSAFE: sample reason": b'["UNSAFE: sample reason", ["stub-ok"]]\n',
                None: b'[null, ["stub-down"]]\n',
            }[self.verdict]
            return (0, output, progress), stored
        if self.verdict == "SAFE":
            return (0, outputs[kind], progress), stored
        if self.verdict is None:
            message = (
                b"Error: safety check UNAVAILABLE: all providers failed (tried: ) - "
                b"no verdict was given, the content was NOT judged. "
                b"Re-run with --no-safety to bypass.\n"
            )
            return (75, b"", progress + message), []
        where = {
            "task": "task #903",
            "wiki": "wiki task #903",
            "section": 'wiki task #903 section "Sample"',
            "headings": "wiki task #903 headings",
            "comments": "comments task #903",
            "email": "email",
            "whatsapp": "whatsapp",
        }[kind]
        message = (
            f"Error: safety check FLAGGED untrusted content: {where}: sample reason "
            "Re-run with --no-safety to bypass.\n"
        ).encode()
        return (65, b"", progress + message), []

    def test_refused_then_clean_prints(self):
        for kind in ("task", "wiki", "section", "headings"):
            for json_output in (False, True):
                with self.subTest(kind=kind, json=json_output):
                    self.verdict = "SAFE"
                    expected = self._off(kind, json_output)[1]
                    self.verdict = "UNSAFE: sample reason"
                    self._reset_calls()
                    code, output, _ = self._run(kind, json_output)
                    self.assertEqual((code, output), (0, expected))
                    self.assertEqual(
                        [r["op"] for r in self.requests], ["lookup", "judge"]
                    )
                    self.assertLess(
                        self.events.index("lookup"), self.events.index("first")
                    )
                    self.assertLess(
                        self.events.index("first"), self.events.index("judge")
                    )
                    request = self.requests[-1]
                    self.assertEqual(output, request["output"].encode("utf-8"))
                    self.assertEqual(request["kind"], kind)
                    self.assertEqual(
                        request["section"], "Sample" if kind == "section" else None
                    )
                    self.assertEqual(
                        request["wiki_read"], None if kind == "task" else self.wiki
                    )
                    self.cache_write.assert_not_called()

    def test_hash_mismatch_prints_nothing(self):
        self.wrong_hash = True
        code, output, error = self._run()
        self.assertEqual((code, output), (75, b""))
        self.assertIn(b"try later", error)
        self.assertNotIn(b"sample reason", error)

    def test_lookup_hash_mismatch_prints_nothing(self):
        self.answers["lookup"] = "clean"
        self.answers["judge"] = "no_answer"
        self.wrong_lookup_hash = True
        for kind in ("task", "wiki", "section", "headings"):
            with self.subTest(kind=kind):
                self._reset_calls()
                self.assertEqual(
                    self._run(kind),
                    (75, b"", b"Error: Second reading has no answer; try later.\n"),
                )
                self.assertEqual([r["op"] for r in self.requests], ["lookup", "judge"])
                self.provider.assert_called_once()
                self.cache_write.assert_not_called()

    def test_json_output_is_judged_whole(self):
        for kind in ("task", "wiki", "section", "headings"):
            with self.subTest(kind=kind):
                self._reset_calls()
                code, output, _ = self._run(kind, True)
                self.assertEqual(code, 0)
                self.assertEqual(output, self.requests[-1]["output"].encode("utf-8"))
                document = json.loads(output)
                if kind == "task":
                    self.assertEqual(document["name"], self.card["name"])
                    self.assertEqual(document["wiki"], self.card["wiki"])
                    self.assertIn("url", document)
                    self.assertNotIn("url", self.requests[-1]["card"])
                elif kind == "wiki":
                    self.assertEqual(
                        document, {"wiki": self.wiki, "name": "Sample wiki name"}
                    )

    def test_refusal_text_is_fixed(self):
        self.answers["judge"] = "refused"
        self.debug = True
        os.environ["SAFETY_CHECK_DEBUG"] = "1"
        self.wiki += "\n## Sample\nDuplicate body.\n"
        for kind in ("task", "wiki", "section", "headings"):
            with self.subTest(kind=kind):
                code, output, error = self._run(kind)
                self.assertEqual((code, output), (65, b""))
                self.assertEqual(
                    error,
                    (
                        b"Refused by both readers. The writing chat or a card owner "
                        b"rewrites this section. Carry on with other work. "
                        b"Do not ask a person to unlock it.\n"
                    ),
                )

    def test_refused_for_good_is_not_retried(self):
        self.answers["lookup"] = "refused"
        for _ in range(2):
            code, output, _ = self._run()
            self.assertEqual((code, output), (65, b""))
        self.assertEqual([r["op"] for r in self.requests], ["lookup", "lookup"])
        self.provider.assert_not_called()

    def test_lookup_clean_prints_without_first_check_or_cache_write(self):
        self.answers["lookup"] = "clean"
        code, output, _ = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(output, self.requests[0]["output"].encode("utf-8"))
        self.provider.assert_not_called()
        self.cache_write.assert_not_called()

    def test_clean_prints_exact_utf8_despite_stdout_encoding(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii", newline="\r\n")
        self.addCleanup(stream.close)
        error = io.StringIO()
        args = Namespace(task_id=903, action="get", json=False, no_safety=False)
        with (
            mock.patch.object(sys, "stdout", stream),
            mock.patch.object(sys, "stderr", error),
        ):
            self.tark.cmd_wiki(args)
        stream.flush()
        output = raw.getvalue()
        self.assertEqual(output, self.requests[-1]["output"].encode("utf-8"))
        self.assertEqual(
            hashlib.sha256(output).hexdigest(), self.requests[-1]["sha256"]
        )

    def test_trial_reader_failure_does_not_change_output(self):
        self.setting["mode"] = "trial"
        self.reader_error = subprocess.TimeoutExpired(self.setting["command"], 120)
        for kind in ("task", "wiki", "section", "headings"):
            self._reset_calls()
            self.assertEqual(self._run(kind), self._off(kind))
            self.assertEqual([r["op"] for r in self.requests], ["judge"])
            self.assertEqual(self.requests[0]["mode"], "trial")
            self.assertEqual(self.requests[0]["kind"], kind)
            self.cache_write.assert_not_called()

    def test_control_paths_unchanged(self):
        for kind in ("task", "wiki", "section", "headings", "comments"):
            with self.subTest(kind=kind, control="board"):
                self.card["board_id"] = 905
                self._assert_control(kind)
                self.card["board_id"] = 901
            with self.subTest(kind=kind, control="project"):
                self.card["project_id"] = 906
                self._assert_control(kind)
                self.card["project_id"] = 902
            for override in ("_PROFILE", "_URL_OVERRIDE"):
                with (
                    self.subTest(kind=kind, control=override),
                    mock.patch.object(self.tark, override, "other"),
                    mock.patch.object(
                        self.tark, "_get_url", return_value="https://other.example"
                    ),
                ):
                    self._assert_control(kind)
            with (
                self.subTest(kind=kind, control="server"),
                mock.patch.dict(os.environ, {"TARK_URL": "https://other.example"}),
            ):
                self._assert_control(kind)
        self._assert_control("comments")

    def test_explicit_target_flags_are_off_even_when_empty_or_default(self):
        for name in ("profile", "url"):
            for value in ("", "https://default.example"):
                for kind in ("task", "wiki", "section", "headings"):
                    with self.subTest(flag=name, value=value, kind=kind):
                        self._assert_control(kind, **{name: value})

    def test_missing_origin_fails_closed(self):
        for key in ("board_id", "project_id"):
            original = self.card[key]
            for value in (None, "901", True, {}, [], float(original)):
                with self.subTest(key=key, value=value):
                    self.card[key] = value
                    for kind in ("task", "wiki", "section", "headings"):
                        self._assert_control(kind)
            self.card.pop(key)
            self._assert_control("wiki")
            self.card[key] = original

    def test_mail_and_team_paths_unchanged(self):
        for kind in ("email", "whatsapp", "team"):
            with self.subTest(kind=kind):
                self._assert_control(kind)

    def test_inert_without_setting(self):
        self.config.pop("second_reader")
        self.assertIsNone(self.tark._second_reader_setting(Namespace()))
        for kind in ("task", "wiki", "section", "headings"):
            self._assert_control(kind)
            if kind != "task":
                self.assertNotIn("/api/v1/pat/pm/tasks/903/", self.events)

    def test_inactive_task_renders_after_first_check(self):
        self.card["updated_at"] = "2026-01-02T03:04:00+00:00"
        self.card["claim_expires_at"] = "2026-01-02T03:04:02+00:00"
        expected = (
            b"\n  #903 Sample title\n"
            b"  Project: Sample project  Column: Sample column\n"
            b"  Priority: medium  Assignee: -\n"
            b"  Stage: work  Updated: 15s ago\n"
            b"  Claim: sample-holder (token abcdefgh, expires 13s ago)\n"
            b"  Hours: 2\n\n  Sample description\n\n"
        )
        for control in ("absent", "invalid", "board", "project"):
            for mode in ("on", "trial"):
                with self.subTest(control=control, mode=mode):
                    self.setting["mode"] = mode
                    self.config["second_reader"] = self.setting
                    self.card["board_id"], self.card["project_id"] = 901, 902
                    if control == "absent":
                        self.config.pop("second_reader")
                    elif control == "invalid":
                        self.config["second_reader"] = {"mode": "invalid"}
                    else:
                        self.card[
                            "board_id" if control == "board" else "project_id"
                        ] = 909
                    clock_state = [datetime(2026, 1, 2, 3, 4, 10, tzinfo=timezone.utc)]

                    def check(*args, state=clock_state, **kwargs):
                        state[0] += timedelta(seconds=5)

                    clock = mock.Mock(wraps=datetime)
                    clock.now.side_effect = lambda tz, state=clock_state: state[
                        0
                    ].astimezone(tz)
                    self._reset_calls()
                    with (
                        mock.patch.object(self.tark, "datetime", clock),
                        mock.patch.object(
                            self.tark, "_safety_check_or_die", side_effect=check
                        ),
                    ):
                        self.assertEqual(self._run("task"), (0, expected, b""))
                    self.assertEqual(self.requests, [])

    def test_eligible_task_renders_after_passed_first_check(self):
        self.card["updated_at"] = "2026-01-02T03:04:00+00:00"
        self.card["claim_expires_at"] = "2026-01-02T03:04:02+00:00"
        self.verdict = "SAFE"
        expected, stored = self._legacy_expected("task")
        expected = (
            expected[0],
            expected[1]
            .replace(b"Stage: work\n", b"Stage: work  Updated: 15s ago\n")
            .replace(b"token abcdefgh)", b"token abcdefgh, expires 13s ago)"),
            expected[2],
        )
        for mode in ("trial", "on"):
            with self.subTest(mode=mode):
                self.setting["mode"] = mode
                clock_state = [datetime(2026, 1, 2, 3, 4, 10, tzinfo=timezone.utc)]

                def provider(*args, state=clock_state):
                    state[0] += timedelta(seconds=5)
                    return self._provider(*args)

                clock = mock.Mock(wraps=datetime)
                clock.now.side_effect = lambda tz, state=clock_state: state[
                    0
                ].astimezone(tz)
                self._reset_calls()
                self.provider.side_effect = provider
                with mock.patch.object(self.tark, "datetime", clock):
                    self.assertEqual(self._run("task"), expected)
                self.provider.assert_called_once()
                self.assertEqual(self.cache_write.call_args_list, stored)
                self.assertEqual(
                    [r["op"] for r in self.requests],
                    ["lookup"] if mode == "on" else [],
                )
                if mode == "on":
                    self.assertIn("Updated: 10s ago", self.requests[0]["output"])

    def test_extra_card_fetch_failure_is_silent_and_uses_legacy_wiki_path(self):
        http_error = urllib.error.HTTPError(
            "https://default.example", 503, "sample", {}, io.BytesIO()
        )
        self.addCleanup(http_error.close)
        failures = (
            SystemExit(1),
            http_error,
            TimeoutError("sample timeout"),
            json.JSONDecodeError("sample JSON failure", "", 0),
            ValueError("sample failure"),
            None,
            [],
            "sample wrong shape",
            7,
        )
        for mode in ("on", "trial"):
            self.setting["mode"] = mode
            for failure in failures:

                def fetch(path, failure=failure, **params):
                    if path == "/api/v1/pat/pm/tasks/903/":
                        self.events.append(path)
                        print("sample fetch diagnostic")
                        print("sample fetch diagnostic", file=sys.stderr)
                        if isinstance(failure, BaseException):
                            raise failure
                        return failure
                    return self._get(path, **params)

                with mock.patch.object(self.tark, "_get", side_effect=fetch):
                    for kind in ("wiki", "section", "headings"):
                        with self.subTest(mode=mode, failure=repr(failure), kind=kind):
                            self._assert_control(kind)
                            self.assertEqual(
                                self.events.count("/api/v1/pat/pm/tasks/903/"), 1
                            )

    def test_missing_section_refusal_is_contained_without_second_reading(self):
        os.environ["SAFETY_CHECK_DEBUG"] = "1"

        def failed_provider(prompt, payload, timeout):
            print("sample failed provider " + payload)
            print("sample failed provider " + payload, file=sys.stderr)
            return None, "echo-timeout"

        for json_output in (False, True):
            self._reset_calls()
            with mock.patch.object(
                self.tark,
                "_SAFETY_PROVIDERS",
                [("echo", failed_provider), ("stub", self.provider)],
            ):
                code, output, error = self._run("section", json_output, section="Sam")
            self.assertEqual((code, output), (65, b""))
            self.assertEqual(
                error,
                b"Refused by both readers. The writing chat or a card owner "
                b"rewrites this section. Carry on with other work. "
                b"Do not ask a person to unlock it.\n",
            )
            self.provider.assert_called_once()
            self.assertEqual(self.requests, [])
            self.cache_write.assert_not_called()

    def test_eligibility_uses_board_id_independently_of_board(self):
        self.card["board"] = 907
        self.assertTrue(self.tark._second_reader_eligible(self.setting, self.card))
        self.assertEqual(self._run()[0], 0)
        self.assertEqual([r["op"] for r in self.requests], ["lookup", "judge"])
        self.card["board"], self.card["board_id"] = 901, 907
        self._assert_control("wiki")

    def test_missing_section_other_cases_keep_legacy_result(self):
        for control in ("absent", "trial", "board", "on"):
            self.setting["mode"] = "trial" if control == "trial" else "on"
            self.config["second_reader"] = self.setting
            self.card["board_id"] = 907 if control == "board" else 901
            if control == "absent":
                self.config.pop("second_reader")
            for verdict in ("SAFE", None, "UNSAFE: sample reason", "crash"):
                if control == "on" and verdict == "UNSAFE: sample reason":
                    continue

                def screen(*args, verdict=verdict):
                    print("sample diagnostic", file=sys.stderr)
                    if verdict == "crash":
                        raise RuntimeError("sample failure")
                    return verdict, []

                hint = (
                    b" Closest headers: Sample.\n"
                    if verdict == "SAFE"
                    else b" 1 near-miss header(s) withheld: the safety screen did not judge them SAFE.\n"
                )
                self._reset_calls()
                with (
                    self.subTest(control=control, verdict=verdict),
                    mock.patch.object(self.tark, "_safety_screen", side_effect=screen),
                ):
                    self.assertEqual(
                        self._run("section", section="Sam"),
                        (
                            1,
                            b"",
                            b"sample diagnostic\n"
                            b'Error: No section titled exactly "## Sam" on task #903.'
                            + hint,
                        ),
                    )
                self.assertEqual(self.requests, [])
                self.cache_write.assert_not_called()

    def test_unencodable_output_returns_no_answer(self):
        output = "sample unencodable \ud800"
        for mode in ("on", "trial"):
            self.setting["mode"] = mode
            for op in ("lookup", "judge"):
                with self.subTest(mode=mode, op=op):
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.object(sys, "stdout", out),
                        mock.patch.object(sys, "stderr", err),
                    ):
                        verdict = self.tark._second_reader_call(
                            self.setting, self.card, output, "wiki", None, output, op
                        )
                    self.assertEqual(verdict, "no_answer")
                    self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.assertEqual(self.requests, [])

    def test_unencodable_refused_output_never_reaches_streams(self):
        self.wiki = "sample unencodable \ud800"
        for mode, expected in (
            ("on", (75, b"", b"Error: Second reading has no answer; try later.\n")),
            ("trial", (65, b"", b"")),
        ):
            self.setting["mode"] = mode
            with (
                self.subTest(mode=mode),
                mock.patch.object(
                    self.tark, "_safety_check_or_die", side_effect=SystemExit(65)
                ),
            ):
                self.assertEqual(self._run(), expected)
        self.assertEqual(self.requests, [])

    def test_unencodable_passed_output_is_no_answer_before_any_write(self):
        self.verdict = "SAFE"
        self.debug = True
        render_task = self.tark._print_task
        args = Namespace(id=903, json=False, no_safety=False)
        for late in (False, True):
            for fail_open in (False, True):
                with self.subTest(late=late, fail_open=fail_open):
                    self._reset_calls()
                    self.card["project_name"] = (
                        "Sample project" if late else "sample unencodable \ud800"
                    )
                    self.verdict = None if fail_open else "SAFE"
                    renders = []

                    def render(*args, renders=renders, late=late):
                        render_task(*args)
                        renders.append(True)
                        if late and len(renders) == 2:
                            print("sample unencodable \ud800")

                    raw_out, raw_err = io.BytesIO(), io.BytesIO()
                    out = io.TextIOWrapper(raw_out, encoding="utf-8", errors="strict")
                    self.addCleanup(out.close)
                    err = io.TextIOWrapper(raw_err, encoding="utf-8", errors="strict")
                    self.addCleanup(err.close)
                    with (
                        mock.patch.dict(
                            os.environ,
                            {"SAFETY_CHECK_FAIL_OPEN": "1" if fail_open else "0"},
                        ),
                        mock.patch.object(self.tark, "_print_task", side_effect=render),
                        mock.patch.object(sys, "stdout", out),
                        mock.patch.object(sys, "stderr", err),
                        self.assertRaises(SystemExit) as caught,
                    ):
                        self.tark.cmd_task(args)
                    out.flush()
                    err.flush()
                    self.assertEqual(caught.exception.code, 75)
                    self.assertEqual(raw_out.getvalue(), b"")
                    self.assertEqual(
                        raw_err.getvalue(),
                        b"Error: Second reading has no answer; try later.\n",
                    )
                    self.provider.assert_called_once()
                    self.assertEqual(
                        [r["op"] for r in self.requests], ["lookup"] if late else []
                    )

    def _assert_target_guard(self, name, value, *, global_form=False):
        self.config["profiles"] = {"sample": {"url": "https://default.example"}}
        args = Namespace() if global_form else Namespace(**{name: value})
        patch = (
            mock.patch.object(self.tark, name, value)
            if global_form
            else mock.patch.object(self.tark, "_PROFILE", "")
        )
        with patch:
            self.assertEqual(self.tark._get_url(), "https://default.example")
            self.assertIsNone(self.tark._second_reader_setting(args))
            for kind in ("task", "wiki", "section", "headings"):
                overrides = {} if global_form else {name: value}
                self._assert_control(kind, **overrides)

    def test_profile_flag_guard_with_default_server(self):
        self._assert_target_guard("profile", "sample")

    def test_url_flag_guard_with_default_server(self):
        self._assert_target_guard("url", "https://default.example")

    def test_global_profile_guard_with_default_server(self):
        self._assert_target_guard("_PROFILE", "sample", global_form=True)

    def test_global_url_guard_with_default_server(self):
        self._assert_target_guard(
            "_URL_OVERRIDE", "https://default.example", global_form=True
        )

    def test_env_cannot_enable(self):
        self.config.pop("second_reader")
        with mock.patch.dict(
            os.environ,
            {
                "TARK_SECOND_READER": json.dumps(self.setting),
                "SECOND_READER": json.dumps(self.setting),
                "TARK_SECOND_READER_MODE": "on",
            },
        ):
            self._assert_control("wiki")

    def test_trial_never_prints(self):
        self.setting["mode"] = "trial"
        code, output, _ = self._run()
        self.assertEqual((code, output), (65, b""))
        self.assertEqual([r["op"] for r in self.requests], ["judge"])
        self.assertEqual(self.requests[0]["mode"], "trial")
        self.cache_write.assert_not_called()

    def test_trial_output_identical_byte_for_byte(self):
        self.setting["mode"] = "trial"
        self.debug = True
        self.wiki += "\n## Sample\nDuplicate body.\n"
        for verdict in ("SAFE", "UNSAFE: sample reason", None):
            self.verdict = verdict
            for answer in (
                "clean",
                "refused",
                "no_answer",
                "too_large",
                "not_eligible",
            ):
                self.answers["judge"] = answer
                for kind in ("task", "wiki", "section", "headings"):
                    for json_output in (False, True):
                        with self.subTest(
                            verdict=verdict, answer=answer, kind=kind, json=json_output
                        ):
                            self._reset_calls()
                            expected = self._off(kind, json_output)
                            stored = self.cache_write.call_args_list[:]
                            self._reset_calls()
                            self.assertEqual(self._run(kind, json_output), expected)
                            self.assertEqual(self.cache_write.call_args_list, stored)
                            self.assertEqual(
                                [r["op"] for r in self.requests],
                                ["judge"] if verdict and verdict != "SAFE" else [],
                            )

    def test_first_check_outage_keeps_exit_and_never_judges(self):
        for mode in ("on", "trial"):
            self.setting["mode"] = mode
            for crash in (False, True):
                self.verdict = None
                self.first_error = RuntimeError("sample failure") if crash else None
                for kind in ("task", "wiki", "section", "headings"):
                    with self.subTest(mode=mode, crash=crash, kind=kind):
                        expected = self._off(kind)
                        self._reset_calls()
                        self.assertEqual(self._run(kind), expected)
                        self.assertEqual(expected[0], 70 if crash else 75)
                        self.assertEqual(
                            [r["op"] for r in self.requests],
                            ["lookup"] if mode == "on" else [],
                        )

    def test_first_check_pass_never_judges(self):
        self.verdict = "SAFE"
        for kind in ("task", "wiki", "section", "headings"):
            expected = self._off(kind)
            self._reset_calls()
            self.assertEqual(self._run(kind), expected)
            self.assertEqual([r["op"] for r in self.requests], ["lookup"])

    def test_fail_open_with_valid_setting_keeps_first_check_rules(self):
        with mock.patch.dict(os.environ, {"SAFETY_CHECK_FAIL_OPEN": "1"}):
            for mode in ("on", "trial"):
                self.setting["mode"] = mode
                for kind in ("task", "wiki", "section", "headings"):
                    self.verdict = "SAFE"
                    legacy_output = self._legacy_expected(kind)[0][1]
                    for verdict in (None, "SAFE", "UNSAFE: sample reason", "crash"):
                        with self.subTest(mode=mode, kind=kind, verdict=verdict):
                            self.verdict = None if verdict == "crash" else verdict
                            self.first_error = (
                                RuntimeError("sample failure")
                                if verdict == "crash"
                                else None
                            )
                            self.answers["judge"] = "refused"
                            self._reset_calls()
                            expected = self._off(kind)
                            stored = self.cache_write.call_args_list[:]
                            self._reset_calls()
                            actual = self._run(kind)
                            if mode == "on" and verdict == "UNSAFE: sample reason":
                                self.assertEqual(
                                    actual,
                                    (
                                        65,
                                        b"",
                                        (
                                            b"Refused by both readers. The writing chat or a card owner "
                                            b"rewrites this section. Carry on with other work. "
                                            b"Do not ask a person to unlock it.\n"
                                        ),
                                    ),
                                )
                            else:
                                self.assertEqual(actual, expected)
                            self.assertEqual(
                                actual[0],
                                70
                                if verdict == "crash"
                                else (65 if verdict == "UNSAFE: sample reason" else 0),
                            )
                            if verdict is None:
                                self.assertIn(b"FAIL-OPEN", actual[2])
                                self.assertEqual(actual[1], legacy_output)
                            self.provider.assert_called_once()
                            self.assertEqual(self.cache_write.call_args_list, stored)
                            self.assertEqual(
                                [r["op"] for r in self.requests],
                                (["lookup"] if mode == "on" else [])
                                + (
                                    ["judge"]
                                    if verdict == "UNSAFE: sample reason"
                                    else []
                                ),
                            )

    def test_invalid_setting_forms_are_off(self):
        invalid = [None, False, [], "", {}, {"mode": "on"}]
        for key, values in {
            "command": [
                None,
                [],
                "reader",
                ["relative"],
                [1],
                [True],
                [""],
                [sys.executable, 1],
                [sys.executable + "\0"],
            ],
            "boards": [
                None,
                {},
                [None],
                [{"board_id": True, "project_id": 902}],
                [{"board_id": 901, "project_id": "902"}],
                [{"board_id": 901}],
            ],
            "mode": [None, "enabled", True, 1, [], {}],
            "since": [
                None,
                1,
                [],
                {},
                "",
                "invalid",
                "2026-01-02",
                "2026-01-02T03:04:05",
            ],
        }.items():
            for value in values:
                invalid.append({**self.setting, key: value})
        for key in self.setting:
            invalid.append({k: v for k, v in self.setting.items() if k != key})
        for setting in invalid:
            with self.subTest(setting=setting):
                self.config["second_reader"] = setting
                self._assert_control("wiki")
                self.assertNotIn("/api/v1/pat/pm/tasks/903/", self.events)

    def test_command_timeout_is_no_answer(self):
        self.reader_error = subprocess.TimeoutExpired(self.setting["command"], 120)
        self.assertEqual(self._run()[:2], (75, b""))

    def test_bad_reader_answers_are_no_answer(self):
        for stdout, returncode in (
            (b"", 0),
            (b"not-json", 0),
            (b"{}", 0),
            (b"[]", 0),
            (b'{"v":true,"verdict":"clean","sha256":"x"}', 0),
            (b'{"v":1,"verdict":"other","sha256":"x"}', 0),
            (b'{"v":1,"verdict":"unknown","sha256":"x"}', 0),
            (b'{"v":1,"verdict":"clean"}', 0),
            (b"\xff", 0),
            (b"{}\n{}", 0),
            (b"{}", 1),
        ):
            with self.subTest(stdout=stdout, returncode=returncode):
                self.raw_answer = subprocess.CompletedProcess(
                    self.setting["command"], returncode, stdout, b"sample reader error"
                )
                code, output, error = self._run()
                self.assertEqual((code, output), (75, b""))
                self.assertNotIn(b"sample reader error", error)
        self.raw_answer = None
        self.reader_error = FileNotFoundError("sample missing executable")
        self.assertEqual(self._run()[:2], (75, b""))

    def test_lookup_other_answers_continue_to_first_check(self):
        self.verdict = "SAFE"
        for verdict in ("unknown", "not_eligible", "too_large", "no_answer"):
            self.answers["lookup"] = verdict
            self._reset_calls()
            self.assertEqual(self._run()[0], 0)
            self.provider.assert_called_once()
            self.assertEqual([r["op"] for r in self.requests], ["lookup"])

    def test_too_large_says_read_by_section(self):
        self.answers["judge"] = "too_large"
        code, output, error = self._run()
        self.assertEqual((code, output), (65, b""))
        self.assertIn(b"read by section", error)
        self.assertNotIn(b"sample reason", error)

    def test_not_eligible_restores_today(self):
        self.answers["judge"] = "not_eligible"
        self.debug = True
        self.wiki += "\n## Sample\nDuplicate body.\n"
        for kind in ("task", "wiki", "section", "headings"):
            self.assertEqual(self._run(kind), self._off(kind))

    def test_no_safety_unchanged(self):
        for kind in ("task", "wiki", "section", "headings"):
            with self.subTest(kind=kind):
                self._assert_control(kind, no_safety=True)
                self.provider.assert_not_called()
                with mock.patch.dict(os.environ, {"TARK_SAFETY_CHECK": "0"}):
                    self._assert_control(kind)
                    self.provider.assert_not_called()

    def test_no_private_values_in_repo(self):
        # Inspect the hook's literal values without embedding private deny-lists.
        source = (_ROOT / "tark_cli.py").read_text()
        tree = ast.parse(source)
        hooks = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name.startswith("_second_reader_")
        ]
        for hook in hooks:
            for node in ast.walk(hook):
                if isinstance(node, ast.Constant):
                    if type(node.value) is int:
                        self.assertIn(node.value, (0, 1, 120))
                    if isinstance(node.value, str) and len(node.value) > 1:
                        self.assertFalse(os.path.isabs(node.value))
        private_home = str(Path.home())
        for name in ("tark_cli.py", "README.md", "tests/test_second_reading.py"):
            text = (_ROOT / name).read_text()
            self.assertNotIn(private_home + "/", text)


if __name__ == "__main__":
    unittest.main()
