"""Tests for `tark_cli tasks` filtering, search, pagination, and transport errors."""
import http.client
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

_AUTOMATION_DIR = Path(__file__).resolve().parent.parent
if str(_AUTOMATION_DIR) not in sys.path:
    sys.path.insert(0, str(_AUTOMATION_DIR))

import tark_cli


def _ns(**kw):
    defaults = {'json': True, 'project': None, 'board': None, 'status': None, 'all': True, 'search': None}
    defaults.update(kw)
    return Namespace(**defaults)


def _task(i, column='WORK'):
    return {'id': i, 'name': f'task {i}', 'column_name': column, 'project_name': 'Autopilot',
            'priority': 'medium', 'total_hours': None}


class _IsolatedTasksTestCase(unittest.TestCase):
    """Ensure standalone runs never read real ~/.config/tark or TARK_*/C2_* env."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        cfg_dir = Path(self._tmp.name) / '.config' / 'tark'
        for patch in (
            mock.patch.dict(os.environ),
            mock.patch.object(tark_cli, 'CONFIG_DIR', cfg_dir),
            mock.patch.object(tark_cli, 'CONFIG_FILE', cfg_dir / 'config.json'),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        for key in list(os.environ):
            if key.startswith(('TARK_', 'C2_')):
                os.environ.pop(key, None)
        os.environ['HOME'] = self._tmp.name

    def _run(self, pages=None, **kw):
        """Run cmd_tasks against a canned page sequence; return (calls, rows)."""
        pages = pages if pages is not None else [{'results': [_task(1)], 'next': None}]
        calls = []
        timeouts = []

        def fake_get(path, **params):
            calls.append(params)
            timeouts.append(tark_cli.DEFAULT_REQUEST_TIMEOUT)
            return pages[len(calls) - 1]

        def fake_request(method, path, body=None, params=None,
                         timeout=tark_cli.DEFAULT_REQUEST_TIMEOUT, **rest):
            calls.append(dict(params or {}))
            timeouts.append(timeout)
            return pages[len(calls) - 1]

        printed = []
        with mock.patch.object(tark_cli, '_get', fake_get), \
                mock.patch.object(tark_cli, '_request', fake_request), \
                mock.patch.object(tark_cli, '_json_out', printed.append):
            tark_cli.cmd_tasks(_ns(**kw))
        self._last_timeouts = timeouts
        return calls, (printed[0] if printed else [])

    def _expect_exit(self, fn):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            fn()
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertEqual(out.getvalue(), '')
        return err.getvalue()


class TasksFilterTests(_IsolatedTasksTestCase):
    """The params `tasks` sends must match TaskViewSet.filterset_fields verbatim."""

    def test_board_filter_uses_board_card_lookup(self):
        calls, _ = self._run(board=48)
        self.assertEqual(calls[0]['board_card__board'], '48')
        # The old pre-`board_card` name must be gone — the server ignores it, returning everything.
        self.assertNotIn('board', calls[0])

    def test_scoped_call_shape_survives_a_page_walk(self):
        """The filters must be re-sent on EVERY page, not just the first — dropping
        them on page 2 would silently splice unfiltered rows onto a filtered list."""
        pages = [
            {'results': [_task(1)], 'next': 'http://x/?page=2'},
            {'results': [_task(2)], 'next': None},
        ]
        calls, _ = self._run(pages=pages, board=48, status='WORK')
        for call in calls:
            self.assertEqual(call['board_card__board'], '48')
            self.assertEqual(call['board_card__column__name'], 'WORK')

    def test_status_filter_uses_board_card_column_lookup(self):
        calls, _ = self._run(status='WORK')
        self.assertEqual(calls[0]['board_card__column__name'], 'WORK')
        self.assertNotIn('column__name', calls[0])

    def test_numeric_project_filter_uses_board_card_lookup(self):
        calls, _ = self._run(project='28')
        self.assertEqual(calls[0]['board_card__board__project'], '28')
        self.assertNotIn('board__project', calls[0])

    def test_board_and_status_combine(self):
        """A board-scoped AND column-scoped call in one request."""
        calls, _ = self._run(board=48, status='WORK')
        self.assertEqual(calls[0]['board_card__board'], '48')
        self.assertEqual(calls[0]['board_card__column__name'], 'WORK')

    def test_no_filters_sends_no_scope_params(self):
        """Negative control: without flags, none of the scope lookups are sent —
        so a passing filter test above cannot be an artefact of a static default."""
        calls, _ = self._run()
        for key in ('board_card__board', 'board_card__column__name', 'board_card__board__project', 'search'):
            self.assertNotIn(key, calls[0])

    def test_search_sends_param_with_scope_filters_across_pages(self):
        pages = [
            {'results': [], 'next': None},
            {'count': 2, 'results': [_task(1)], 'next': 'http://x/?page=2'},
            {'count': 2, 'results': [_task(2)], 'next': None},
        ]
        calls, rows = self._run(pages=pages, project='10', board=12, status='WORK', search='alpha beta')
        self.assertEqual(len(rows), 2)
        self.assertEqual(self._last_timeouts, [tark_cli.TASKS_SEARCH_TIMEOUT] * 3)
        self.assertNotEqual(calls[0]['search'], 'alpha beta')
        for call in calls:
            self.assertEqual(call['board_card__board__project'], '10')
            self.assertEqual(call['board_card__board'], '12')
            self.assertEqual(call['board_card__column__name'], 'WORK')
        self.assertEqual([c['search'] for c in calls[1:]], ['alpha beta', 'alpha beta'])

    def test_search_covers_all_assignees_without_all_flag(self):
        with mock.patch.object(tark_cli, '_get_user_id', return_value=7):
            without_search, _ = self._run(all=False)
        with mock.patch.object(tark_cli, '_get_user_id', side_effect=AssertionError('must not call')):
            with_search, _ = self._run(
                pages=[{'results': [], 'next': None}, {'results': [_task(1)], 'next': None}],
                all=False, search='alpha beta',
            )
        self.assertEqual(without_search[0]['assignee'], '7')
        self.assertNotIn('assignee', with_search[0])
        self.assertNotIn('assignee', with_search[1])

    def test_blank_search_errors_before_any_request(self):
        boom = mock.Mock(side_effect=AssertionError('must not be called'))
        for blank in ('', '   '):
            with self.subTest(blank=blank), mock.patch.multiple(
                tark_cli, _get=boom, _request=boom, _get_user_id=boom, _resolve_project=boom,
            ):
                lines = self._expect_exit(
                    lambda b=blank: tark_cli.cmd_tasks(_ns(all=False, project='Autopilot', search=b)),
                ).strip().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn('--search', lines[0])

    def test_search_errors_when_server_ignores_search_param(self):
        with mock.patch.object(tark_cli, '_request', return_value={'results': [_task(1)], 'next': None}) as req:
            err = self._expect_exit(lambda: tark_cli.cmd_tasks(_ns(all=False, search='unique-needle')))
        self.assertEqual(req.call_count, 1)
        self.assertIn('--search', err)

    def test_search_probe_validates_malformed_response(self):
        with mock.patch.object(tark_cli, '_request', return_value={}) as req:
            err = self._expect_exit(lambda: tark_cli.cmd_tasks(_ns(search='alpha')))
        self.assertEqual(req.call_count, 1)
        self.assertIn('Error:', err)

    def test_parser_accepts_search_flag(self):
        args = tark_cli.build_parser().parse_args(['tasks', '--board', '12', '--search', 'alpha beta'])
        self.assertEqual((args.command, args.search, args.all), ('tasks', 'alpha beta', False))


class TasksPaginationTests(_IsolatedTasksTestCase):
    """The server caps a page at 50 rows whatever `limit` says, so `tasks` must
    follow `next` — a single call truncates any column past 50, and it truncates
    the OLDEST rows (server order is -updated_at) that a client-side FIFO pick
    order exists to reach."""

    def test_follows_next_and_concatenates(self):
        pages = [
            {'results': [_task(i) for i in range(50)], 'next': 'http://x/?page=2'},
            {'results': [_task(i) for i in range(50, 52)], 'next': None},
        ]
        calls, rows = self._run(pages, board=48, status='WORK')
        self.assertEqual(len(calls), 2)
        self.assertEqual([c['page'] for c in calls], ['1', '2'])
        self.assertEqual(len(rows), 52)
        self.assertEqual(len({r['id'] for r in rows}), 52)

    def test_stops_on_last_page(self):
        pages = [{'results': [_task(1)], 'next': None}]
        calls, rows = self._run(pages, board=48)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(rows), 1)

    def test_page_cap_is_bounded_and_warns(self):
        """A `next` that never clears must stop at the cap, not loop forever."""
        pages = [{'results': [_task(i)], 'next': 'http://x/?page=next'} for i in range(tark_cli.TASKS_MAX_PAGES)]
        err = io.StringIO()
        with redirect_stderr(err):
            calls, _ = self._run(pages, board=48)
        self.assertEqual(len(calls), tark_cli.TASKS_MAX_PAGES)
        self.assertIn('truncated', err.getvalue())
        self.assertIn('--search "<words>"', err.getvalue())

    def test_search_over_cap_prints_capped_cards_and_warns(self):
        cap = tark_cli.TASKS_SEARCH_MAX_PAGES
        pages = [{'count': 0, 'results': [], 'next': None}] + [
            {'count': 1533, 'results': [_task(p * 50 + i) for i in range(50)], 'next': f'http://x/?page={p + 2}'}
            for p in range(cap)
        ]
        for as_json in (False, True):
            with self.subTest(json=as_json):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(tark_cli, '_request', side_effect=list(pages)) as req, \
                        redirect_stdout(out), redirect_stderr(err):
                    tark_cli.cmd_tasks(_ns(json=as_json, search='whole board'))
                self.assertEqual(req.call_count, cap + 1)
                if as_json:
                    self.assertEqual(len(json.loads(out.getvalue())), cap * 50)
                else:
                    self.assertIn(f'TASKS ({cap * 50} of 1533)', out.getvalue())
                    self.assertNotIn(f'TASKS ({cap * 50})', out.getvalue())
                lines = err.getvalue().strip().splitlines()
                self.assertEqual(len(lines), 1)
                for token in ('1533', str(cap * 50), '--search \'"exact phrase"\''):
                    self.assertIn(token, lines[0])

    def test_search_over_cap_without_count_prints_cards_and_warns_more_than(self):
        cap = tark_cli.TASKS_SEARCH_MAX_PAGES
        pages = [{'results': [], 'next': None}] + [
            {'results': [_task(p * 2 + i) for i in range(2)], 'next': f'http://x/?page={p + 2}'}
            for p in range(cap)
        ]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(tark_cli, '_request', side_effect=pages) as req, \
                redirect_stdout(out), redirect_stderr(err):
            tark_cli.cmd_tasks(_ns(json=False, search='common'))
        shown = cap * 2
        self.assertEqual(req.call_count, cap + 1)
        self.assertIn(f'TASKS ({shown} of more than {shown})', out.getvalue())
        self.assertNotIn(f'TASKS ({shown})', out.getvalue())
        lines = err.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn(f'more than {shown} matched', lines[0])
        self.assertIn('--search \'"exact phrase"\'', lines[0])

    def test_search_incomplete_missing_next_or_changing_count_warns(self):
        cases = (
            ('short_distinct_ids', [
                {'count': 0, 'results': [], 'next': None},
                {'count': 2, 'results': [_task(1)], 'next': 'http://x/?page=2'},
                {'count': 2, 'results': [_task(1)], 'next': None},
            ]),
            ('count_changed', [
                {'count': 0, 'results': [], 'next': None},
                {'count': 3, 'results': [_task(1)], 'next': 'http://x/?page=2'},
                {'count': 2, 'results': [_task(2)], 'next': None},
            ]),
        )
        for label, pages in cases:
            with self.subTest(case=label):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(tark_cli, '_request', side_effect=pages), \
                        redirect_stdout(out), redirect_stderr(err):
                    tark_cli.cmd_tasks(_ns(json=False, search='drift'))
                self.assertIn('task 1', out.getvalue())
                self.assertIn('incomplete', out.getvalue())
                lines = err.getvalue().strip().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn('incomplete', lines[0])

    def test_non_dict_payload_is_passed_through(self):
        """An unpaginated (bare list) response on page 1 must not be dropped."""
        calls, rows = self._run([[_task(1), _task(2)]], board=48)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(rows), 2)

    def test_missing_or_invalid_results_exits_nonzero(self):
        for payload in ({}, {'results': None}, 'bare string'):
            with self.subTest(payload=payload), mock.patch.object(tark_cli, '_get', return_value=payload):
                self.assertIn('Error:', self._expect_exit(lambda: tark_cli.cmd_tasks(_ns(board=48))))

    def test_bare_list_on_page_2_errors_instead_of_dropping_page_1(self):
        pages = [{'results': [_task(1)], 'next': 'http://x/?page=2'}, [_task(2)]]
        with mock.patch.object(tark_cli, '_get', side_effect=pages) as get_mock:
            err = self._expect_exit(lambda: tark_cli.cmd_tasks(_ns(board=48)))
        self.assertEqual(get_mock.call_count, 2)
        self.assertIn('page 2', err)


class _FakeHTTPResponse:
    def __init__(self, body: bytes = b'{}', status: int = 200, read_exc: Exception | None = None):
        self._body, self.status, self._read_exc = body, status, read_exc

    def __enter__(self): return self
    def __exit__(self, *_): return False

    def read(self):
        if self._read_exc is not None:
            raise self._read_exc
        return self._body


class TasksTransportTests(_IsolatedTasksTestCase):
    def _patch_transport(self, urlopen_fn):
        return mock.patch.multiple(
            tark_cli, _credential_urlopen=urlopen_fn,
            _get_url=lambda: 'https://c2.example', _get_pat=lambda: 'tark_pat_test',
        )

    def test_search_uses_search_timeout_while_list_keeps_default_timeout(self):
        payloads = iter([
            {'results': [_task(1)], 'next': None},
            {'count': 0, 'results': [], 'next': None},
            {'count': 1, 'results': [_task(42)], 'next': None},
        ])
        seen = []

        def fake_open(req, timeout=15):
            seen.append((req.full_url, timeout))
            return _FakeHTTPResponse(json.dumps(next(payloads)).encode())

        with self._patch_transport(fake_open), redirect_stdout(io.StringIO()):
            tark_cli.cmd_tasks(_ns(board=48))
            tark_cli.cmd_tasks(_ns(search='"whole board"'))
        self.assertEqual([t for _, t in seen], [tark_cli.DEFAULT_REQUEST_TIMEOUT, tark_cli.TASKS_SEARCH_TIMEOUT, tark_cli.TASKS_SEARCH_TIMEOUT])
        self.assertIn('search=%22whole%20board%22', seen[2][0])

    def test_search_timeout_gives_one_error_line(self):
        openers = (
            ('open', lambda req, timeout=15: (_ for _ in ()).throw(TimeoutError('timed out'))),
            ('urlerror', lambda req, timeout=15: (_ for _ in ()).throw(urllib.error.URLError(TimeoutError('timed out')))),
            ('read', lambda req, timeout=15: _FakeHTTPResponse(read_exc=TimeoutError('read timed out'))),
        )
        for mode, opener in openers:
            with self.subTest(mode=mode), self._patch_transport(opener):
                lines = self._expect_exit(lambda: tark_cli.cmd_tasks(_ns(search='whole board'))).strip().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn('timed out', lines[0])
                self.assertIn(f'{tark_cli.TASKS_SEARCH_TIMEOUT}s', lines[0])

    def test_search_malformed_json_gives_one_error_line(self):
        with self._patch_transport(lambda req, timeout=15: _FakeHTTPResponse(b'<html>502</html>')):
            lines = self._expect_exit(lambda: tark_cli.cmd_tasks(_ns(search='whole board'))).strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn('Invalid JSON', lines[0])

    def test_interrupted_read_gives_one_error_line(self):
        for exc in (http.client.IncompleteRead(b'{"results":', 50), ConnectionResetError('peer reset')):
            with self.subTest(exc=type(exc).__name__), \
                    self._patch_transport(lambda req, timeout=15, _e=exc: _FakeHTTPResponse(read_exc=_e)):
                lines = self._expect_exit(lambda: tark_cli._request('GET', '/api/v1/pat/pm/tasks/')).strip().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn('Error:', lines[0])

    def test_multiline_http_error_body_reduced_to_one_line(self):
        body = b'<html>\r\n<head><title>502 Bad Gateway</title></head>\r\n<body>nginx</body>\r\n</html>\n'

        def fake_open(req, timeout=15):
            # Close each HTTPError on teardown to prevent GC ResourceWarning on Python 3.14.
            err = urllib.error.HTTPError(req.full_url, 502, 'Bad Gateway', {}, io.BytesIO(body))
            self.addCleanup(err.close)
            raise err

        with self._patch_transport(fake_open):
            raw_err = self._expect_exit(lambda: tark_cli._request('GET', '/api/v1/pat/pm/tasks/'))
        self.assertNotIn('\r', raw_err)
        lines = raw_err.strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn('HTTP 502', lines[0])
        self.assertIn('Bad Gateway', lines[0])


if __name__ == '__main__':
    unittest.main()
