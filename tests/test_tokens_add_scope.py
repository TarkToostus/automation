"""Attended PAT rotation, fake HTTP only. Never read a real config or use a server."""
import argparse
import contextlib
import io
import json
import os
import shlex
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path
from unittest import mock

import tark_cli

_REAL_CREDENTIAL_URLOPEN = tark_cli._credential_urlopen


class TokensAddScopeTests(unittest.TestCase):
    OLD = 'tark_pat_abc_OLD_SECRET'
    NEW = 'tark_pat_xyz_NEW_SECRET'
    OTHER = 'tark_pat_abc_OTHER_SECRET'
    PASSWORD = 'hidden-password-secret'
    ENV_PASSWORD = 'environment-password-secret'
    ACCESS = 'login-access-secret'
    REFRESH = 'login-refresh-secret'

    def setUp(self):
        self.stack = self.enterContext(contextlib.ExitStack())
        self.tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.config = Path(self.tmp) / 'config.json'
        self.stack.enter_context(mock.patch.object(tark_cli, 'CONFIG_FILE', self.config))
        self.stack.enter_context(mock.patch.dict(os.environ, {}, clear=True))
        for name in ('_PROFILE', '_PAT_OVERRIDE', '_URL_OVERRIDE', '_PASSWORD_ENV_OVERRIDE'):
            self.stack.enter_context(mock.patch.object(tark_cli, name, ''))
        self.out = self.stack.enter_context(mock.patch.object(sys, 'stdout', io.StringIO()))
        self.err = self.stack.enter_context(mock.patch.object(sys, 'stderr', io.StringIO()))
        stdin = io.StringIO()
        stdin.isatty = lambda: True
        self.stdin = self.stack.enter_context(mock.patch.object(sys, 'stdin', stdin))
        self.prompt = self.stack.enter_context(mock.patch.object(
            tark_cli.getpass, 'getpass', return_value=self.PASSWORD))
        self.transport_patch = mock.patch.object(
            tark_cli, '_credential_urlopen', side_effect=self.server)
        self.http = self.transport_patch.start()
        self.addCleanup(self.transport_patch.stop)
        self.cfg = {'url': 'https://fake.invalid', 'user': 'martin', 'pat': self.OLD,
                    'unrelated': {'keep': True}}
        self.write_config(self.cfg)
        self.rows = [self.token_row()]
        self.created = {'id': 42, 'token': self.NEW, 'scopes': ['pm:read', 'pm:delete']}
        self.calls = []
        self.bad_login = False
        self.bad_read = False
        self.read_status = 200
        self.read_connection_error = False
        self.login_user = 'martin'
        self.bad_revoke = False
        self.pages = None
        self.before_read = None

    def tearDown(self):
        # Every test, including negative paths, checks both public streams.
        for stream in (self.out, self.err):
            for secret in (self.OLD, self.NEW, self.OTHER, self.PASSWORD,
                           self.ENV_PASSWORD, self.ACCESS, self.REFRESH):
                self.assertNotIn(secret, stream.getvalue())

    def write_config(self, cfg):
        self.config.write_text(json.dumps(cfg))

    def read_config(self):
        return json.loads(self.config.read_text())

    def token_row(self, **kw):
        row = {'id': 7, 'prefix': self.OLD[:12], 'name': 'Mac CLI',
               'scopes': ['pm:read'], 'expires_at': None, 'is_active': True}
        row.update(kw)
        return row

    def server(self, req, timeout):
        from urllib.parse import urlsplit
        self.assertEqual(timeout, 15)
        self.assertEqual(urlsplit(req.full_url).netloc, 'fake.invalid')
        path = urlsplit(req.full_url).path
        body = json.loads(req.data) if req.data else None
        self.calls.append((req.method, req.full_url, req.get_header('Authorization'), body))
        if path == '/api/v1/auth/':
            self.assertEqual(body, {'username': self.login_user, 'password': self.PASSWORD})
            if self.bad_login:
                self.http_error(req, 401)
            result = {'access': self.ACCESS}
        elif path == '/api/v1/pat/tokens/':
            self.assertEqual(req.get_header('Authorization'), f'Bearer {self.ACCESS}')
            if req.method == 'GET':
                result = self.pages.pop(0) if self.pages is not None else self.rows
            else:
                self.assertEqual(req.method, 'POST')
                result = self.created
        elif path == '/api/v1/pat/pm/projects/':
            self.assertEqual(req.method, 'GET')
            self.assertEqual(req.get_header('Authorization'), f'Bearer {self.NEW}')
            if self.before_read:
                self.before_read()
            if self.bad_read:
                self.http_error(req, 500)
            if self.read_connection_error:
                raise urllib.error.URLError(self.PASSWORD)
            if self.read_status >= 400:
                self.http_error(req, self.read_status)
            result = []
        elif path == '/api/v1/pat/tokens/42/':
            self.assertEqual(req.method, 'DELETE')
            self.assertEqual(req.get_header('Authorization'), f'Bearer {self.ACCESS}')
            if self.bad_revoke:
                self.http_error(req, 500)
            result = {}
        else:
            raise AssertionError(f'Unexpected fake request: {req.method} {path}')
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(result).encode()
        response.__enter__.return_value.status = (self.read_status if path == '/api/v1/pat/pm/projects/'
                                                  else 200)
        return response

    def http_error(self, req, code):
        # Malicious error bodies must never escape, even through _err/SystemExit.
        text = f'{self.OLD} {self.NEW} {self.PASSWORD} {self.ACCESS}'
        raise urllib.error.HTTPError(req.full_url, code, 'fake failure', {}, io.BytesIO(text.encode()))

    def run_command(self, *extra, global_args=()):
        with mock.patch.object(sys, 'argv', ['tark_cli', *global_args, 'tokens',
                                            'add-scope', 'pm:delete', *extra]):
            tark_cli.main()

    def fails(self, *extra, **kw):
        with self.assertRaises(SystemExit) as exc:
            self.run_command(*extra, **kw)
        self.assertNotEqual(exc.exception.code, 0)

    def posts(self):
        return [c for c in self.calls if c[0] == 'POST' and '/pat/tokens/' in c[1]]

    def revoked(self):
        return [c for c in self.calls if c[0] == 'DELETE']

    def assert_old_config(self):
        self.assertEqual(self.read_config(), self.cfg)

    def test_success_and_private_atomic_save(self):
        with mock.patch.object(tark_cli.os, 'replace', wraps=os.replace) as replace:
            self.run_command()
        expected = dict(self.cfg, pat=self.NEW)
        self.assertEqual(self.read_config(), expected)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        replace.assert_called_once()
        self.assertEqual(self.posts()[0][3], {'name': 'Mac CLI',
                         'scopes': ['pm:read', 'pm:delete'], 'expires_at': None})
        self.assertFalse(self.revoked())
        self.prompt.assert_called_once_with('Password for martin@fake.invalid: ')
        self.assertIn('#42', self.out.getvalue())
        self.assertIn('pm:delete', self.out.getvalue())
        self.assertIn(str(self.config), self.out.getvalue())
        self.assertIn('tark_cli tokens revoke 7', self.out.getvalue())

    def test_wrong_password(self):
        self.bad_login = True
        self.fails()
        self.assertIn('Login failed', self.err.getvalue())
        self.assertFalse(self.posts())
        self.assert_old_config()

    def test_no_matching_active_token(self):
        self.rows = [self.token_row(is_active=False), self.token_row(prefix='tark_pat_noo')]
        self.fails()
        self.assertIn('does not own', self.err.getvalue())
        self.assertFalse(self.posts())

    def test_prefix_collision_requires_id(self):
        self.rows.append(self.token_row(id=8, name='Other Mac'))
        self.fails()
        self.assertIn('7: Mac CLI', self.err.getvalue())
        self.assertIn('8: Other Mac', self.err.getvalue())
        self.assertIn('--token-id', self.err.getvalue())
        self.assertFalse(self.posts())

    def test_prefix_collision_explicit_id(self):
        self.rows.append(self.token_row(id=8, name='Other Mac', scopes=['pm:read', 'pm:read']))
        self.run_command('--token-id', '8')
        self.assertEqual(self.posts()[0][3]['name'], 'Other Mac')
        self.assertEqual(self.posts()[0][3]['scopes'], ['pm:read', 'pm:delete'])
        self.assertIn('tokens revoke 8', self.out.getvalue())

    def test_explicit_id_must_match_and_be_active(self):
        for row in (self.token_row(id=8, is_active=False),
                    self.token_row(id=8, prefix='tark_pat_noo')):
            with self.subTest(row=row):
                self.rows = [self.token_row(), row]
                self.fails('--token-id', '8')
                self.assertFalse(self.posts())

    def test_scope_already_there(self):
        self.rows[0]['scopes'].append('pm:delete')
        self.run_command()
        self.assertIn('already has pm:delete', self.out.getvalue())
        self.assertFalse(self.posts())
        self.assert_old_config()

    def test_exact_expiry_kept(self):
        expiry = '2027-01-02T03:04:05.123456+02:00'
        self.rows[0]['expires_at'] = expiry
        self.run_command()
        self.assertEqual(self.posts()[0][3]['expires_at'], expiry)

    def test_missing_expiry_refused(self):
        del self.rows[0]['expires_at']
        self.fails()
        self.assertIn('expires_at', self.err.getvalue())
        self.assertFalse(self.posts())

    def test_read_fails_and_revokes_new(self):
        self.bad_read = True
        self.fails()
        self.assertEqual(len(self.revoked()), 1)
        self.assert_old_config()

    def test_save_fails_and_revokes_new(self):
        with mock.patch.object(tark_cli.os, 'replace', side_effect=OSError(self.PASSWORD)):
            self.fails()
        self.assertEqual(len(self.revoked()), 1)
        self.assert_old_config()
        self.assertEqual(list(Path(self.tmp).iterdir()), [self.config])

    def test_ctrl_c_after_replace_restores_old_and_revokes_new(self):
        real_replace = os.replace
        for profile in ('', 'mac'):
            with self.subTest(profile=profile):
                self.calls.clear()
                self.cfg['profiles'] = {'mac': {'pat': self.OTHER,
                                               'url': 'https://fake.invalid', 'user': 'martin'}}
                self.write_config(self.cfg)

                def interrupt_after_replace(src, dst):
                    real_replace(src, dst)
                    if replace.call_count == 1:
                        self.write_config(dict(self.read_config(), extra='concurrent'))
                        raise KeyboardInterrupt(self.PASSWORD)

                with mock.patch.object(tark_cli.os, 'replace', side_effect=interrupt_after_replace) as replace:
                    self.fails(global_args=['--profile', profile] if profile else [])
                self.assertEqual(replace.call_count, 2)
                self.assertEqual(self.read_config(), dict(self.cfg, extra='concurrent'))
                self.assertEqual(len(self.revoked()), 1)
                self.assertTrue(self.revoked()[0][1].endswith('/pat/tokens/42/'))

    def test_ctrl_c_after_replace_restore_fails_keeps_new_active(self):
        real_replace = os.replace
        for error in (OSError, KeyboardInterrupt, SystemExit):
            with self.subTest(error=error.__name__):
                self.calls.clear()
                self.err.truncate(0)
                self.err.seek(0)
                self.write_config(self.cfg)

                def interrupt_and_fail_restore(src, dst, error=error):
                    if replace.call_count == 1:
                        real_replace(src, dst)
                        raise KeyboardInterrupt(self.PASSWORD)
                    raise error(self.PASSWORD)

                with mock.patch.object(tark_cli.os, 'replace', side_effect=interrupt_and_fail_restore) as replace:
                    self.fails()
                self.assertEqual(replace.call_count, 2)
                self.assertEqual(self.read_config(), dict(self.cfg, pat=self.NEW))
                self.assertFalse(self.revoked())
                self.assertIn('new token #42', self.err.getvalue().lower())
                self.assertIn('config may already hold the new token', self.err.getvalue())
                self.assertIn('tark_cli tokens revoke 7', self.err.getvalue())
                self.assertIn('tark_cli tokens revoke 42', self.err.getvalue())

    def test_cleanup_revoke_fails_prints_id_and_command(self):
        self.bad_read = self.bad_revoke = True
        self.fails(global_args=['--json'])
        self.assertIn('new token #42', self.err.getvalue())
        self.assertIn('tark_cli tokens revoke 42', self.err.getvalue())
        self.assert_old_config()

    def test_environment_tokens_refused_before_login_even_empty(self):
        for name in ('TARK_PAT', 'C2_PAT'):
            for value in (self.OTHER, ''):
                with self.subTest(name=name, value=bool(value)), mock.patch.dict(os.environ, {name: value}):
                    self.fails()
                    self.assertIn('$' + name, self.err.getvalue())
                    self.http.assert_not_called()
                    self.prompt.assert_not_called()

    def test_overrides_refused_before_login(self):
        for flag, value in (('--pat', self.OTHER), ('--pat-env', 'FAKE_PAT'),
                            ('--url', 'https://other.invalid')):
            with self.subTest(flag=flag):
                self.fails(global_args=[flag, value])
                self.assertIn(flag, self.err.getvalue())
                self.http.assert_not_called()
                self.prompt.assert_not_called()

    def test_invalid_argument_errors_do_not_repeat_credentials(self):
        self.fails('--pat', self.OTHER)
        self.http.assert_not_called()
        self.prompt.assert_not_called()

    def test_stdin_must_be_terminal(self):
        self.stdin.isatty = lambda: False
        self.fails()
        self.assertIn('requires a terminal', self.err.getvalue())
        self.http.assert_not_called()
        self.prompt.assert_not_called()

    def test_all_environment_password_sources_ignored(self):
        self.cfg['password_env'] = 'CUSTOM_PASSWORD'
        self.write_config(self.cfg)
        with mock.patch.dict(os.environ, {n: self.ENV_PASSWORD for n in
                             ('TARK_PASSWORD', 'TARK_AEG_PASSWORD', 'CUSTOM_PASSWORD')}):
            self.run_command(global_args=['--password-env', 'UNSET_PASSWORD'])
        self.prompt.assert_called_once()

    def test_profile_update_leaves_default_and_other_fields(self):
        self.cfg['profiles'] = {'mac': {'url': 'https://fake.invalid', 'user': 'martin',
                                      'pat': self.OTHER, 'password_env': 'CUSTOM_PASSWORD'}}
        self.write_config(self.cfg)
        self.run_command(global_args=['--profile', 'mac'])
        expected = json.loads(json.dumps(self.cfg))
        expected['profiles']['mac']['pat'] = self.NEW
        self.assertEqual(self.read_config(), expected)
        self.assertIn('tark_cli --profile mac tokens revoke 7', self.out.getvalue())

    def test_profile_pat_env_or_missing_stored_pat_refused(self):
        for profile in ({'pat': self.OTHER, 'pat_env': 'PROFILE_PAT'}, {'pat_env': 'EMPTY_PAT'}):
            self.cfg['profiles'] = {'mac': dict(profile, url='https://fake.invalid')}
            self.write_config(self.cfg)
            with mock.patch.dict(os.environ, {'PROFILE_PAT': self.OTHER}):
                self.fails(global_args=['--profile', 'mac'])
            self.http.assert_not_called()
            self.prompt.assert_not_called()

    def test_unknown_scope_and_extra_positional_refused_before_login(self):
        for argv in (['tokens', 'add-scope', 'unknown:scope'],
                     ['tokens', 'add-scope', 'pm:delete', 'pm:write']):
            with mock.patch.object(sys, 'argv', ['tark_cli', *argv]), self.assertRaises(SystemExit):
                tark_cli.main()
            self.http.assert_not_called()
            self.prompt.assert_not_called()

    def test_paginated_collision_not_missed(self):
        self.pages = [{'results': self.rows, 'next': 'https://fake.invalid/api/v1/pat/tokens/?page=2'},
                      {'results': [self.token_row(id=8, name='Second page')], 'next': None}]
        self.fails()
        self.assertIn('8: Second page', self.err.getvalue())
        self.assertFalse(self.posts())

    def test_pagination_rejects_foreign_host(self):
        self.pages = [{'results': self.rows, 'next': 'https://other.invalid/api/v1/pat/tokens/'}]
        self.fails()
        self.assertFalse(self.posts())
        self.assertEqual(len(self.calls), 2)

    def test_changed_config_is_preserved_and_new_revoked(self):
        changed = dict(self.cfg, pat=self.OTHER, unrelated={'concurrent': True})
        self.before_read = lambda: self.write_config(changed)
        self.fails()
        self.assertEqual(self.read_config(), changed)
        self.assertEqual(len(self.revoked()), 1)
        self.assertIn('another process', self.err.getvalue())

    def test_unrelated_concurrent_changes_preserved_on_success(self):
        self.before_read = lambda: self.write_config(dict(self.cfg, extra='concurrent'))
        self.run_command()
        self.assertEqual(self.read_config(), dict(self.cfg, extra='concurrent', pat=self.NEW))

    def test_bad_create_response_revoked(self):
        for created in ({'id': 42, 'scopes': ['pm:read', 'pm:delete']},
                        {'id': 42, 'token': self.NEW, 'scopes': ['pm:read', 'sales:write']}):
            self.created = created
            self.fails()
            self.assert_old_config()
        self.assertEqual(len(self.revoked()), 2)

    def test_ctrl_c_and_system_exit_after_create_revoke(self):
        for error in (KeyboardInterrupt(), SystemExit(1)):
            with mock.patch.object(tark_cli, '_request', side_effect=error):
                self.fails()
            self.assert_old_config()
        self.assertEqual(len(self.revoked()), 2)

    def test_ambiguity_names_redacted(self):
        self.rows.append(self.token_row(id=8, name=f'{self.OLD} {self.PASSWORD} {self.ACCESS}'))
        self.fails()
        self.assertIn('[redacted]', self.err.getvalue())

    def test_json_success_does_not_expose_create_response(self):
        self.run_command(global_args=['--json'])
        self.assertEqual(self.read_config()['pat'], self.NEW)

    def test_redirect_policy_real_urllib_handlers_for_all_credentials(self):
        # Stop the ordinary transport fake: exercise the real opener, redirect
        # handler and HTTPErrorProcessor, with only the HTTP wire stubbed.
        self.transport_patch.stop()
        self.assertIs(tark_cli._credential_urlopen, _REAL_CREDENTIAL_URLOPEN)
        original_build = urllib.request.build_opener
        outer = self
        requests = []
        location = ''

        class Wire(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
            def http_open(self, req):
                requests.append(req)
                outer.assertEqual(req.timeout, 15)
                headers = Message()
                if len(requests) == 1:
                    headers['Location'] = location
                    status, payload = redirect_status, b''
                else:
                    status = 200
                    payload = json.dumps({'access': outer.ACCESS, 'refresh': outer.REFRESH}).encode()
                response = urllib.response.addinfourl(io.BytesIO(payload), headers, req.full_url, status)
                response.msg = 'stub response'
                return response

            https_open = http_open

        def build(*handlers):
            return original_build(*handlers, Wire())

        helpers = (
            lambda base: tark_cli._request('GET', '/start', bearer=self.NEW, base_url=base),
            lambda base: tark_cli._jwt_request('GET', '/start', self.ACCESS, base_url=base),
            lambda base: tark_cli._jwt_login_payload('martin', self.PASSWORD, base_url=base),
            lambda base: tark_cli._jwt_login('martin', self.PASSWORD, base_url=base),
            lambda base: tark_cli._aeg_renew({'user': 'martin', 'refresh': self.REFRESH}),
        )
        destinations = (
            ('https://fake.invalid', 'https://other.invalid/end', False, 302),
            ('https://fake.invalid', 'https://other.invalid/end', False, 301),
            ('https://fake.invalid', 'https://other.invalid/end', False, 303),
            ('https://fake.invalid', 'https://other.invalid/end', False, 307),
            ('https://fake.invalid', 'https://other.invalid/end', False, 308),
            ('https://fake.invalid', 'file:///unused?' + self.PASSWORD, False, 302),
            ('https://fake.invalid', 'https://[' + self.PASSWORD, False, 302),
            ('https://fake.invalid', 'https://fake.invalid:' + self.PASSWORD, False, 302),
            ('https://fake.invalid', 'https://' + self.PASSWORD + '@fake.invalid/end', False, 302),
            ('https://fake.invalid', 'https://fake.invalid:444/end', False, 302),
            ('https://fake.invalid', 'http://fake.invalid/end', False, 302),
            ('https://fake.invalid', 'https://fake.invalid/end', True, 302),
            ('http://fake.invalid', 'http://fake.invalid:81/end', False, 302),
            ('http://fake.invalid', 'https://fake.invalid/end', True, 302),
        )
        with mock.patch.object(urllib.request, 'build_opener', side_effect=build), \
                mock.patch.object(tark_cli, '_aeg_store_session'):
            for helper_index, helper in enumerate(helpers):
                for base, location, allowed, redirect_status in destinations:
                    with self.subTest(helper=helper_index, base=base, target=location):
                        requests.clear()
                        with mock.patch.object(tark_cli, '_get_url', return_value=base):
                            if allowed:
                                helper(base)
                                self.assertEqual(len(requests), 2)
                                self.assertEqual(requests[1].full_url, location)
                                self.assertEqual(requests[1].get_header('Authorization'),
                                                 requests[0].get_header('Authorization'))
                            else:
                                with self.assertRaises(SystemExit):
                                    helper(base)
                                self.assertEqual(len(requests), 1)
                                self.assertIn('Unsafe credential redirect blocked', self.err.getvalue())
                        self.assertIs(tark_cli._credential_urlopen, _REAL_CREDENTIAL_URLOPEN)
                        self.tearDown()  # Check each case's public streams too.

    def test_parser_redacts_pat_values_for_every_order_and_parser(self):
        opaque = 'opaque-explicit-pat-secret'
        cases = (
            ['tokens', '--user', 'martin', 'add-scope', 'pm:delete', '--pat', opaque],
            ['tokens', 'add-scope', 'pm:delete', '--pat=' + opaque],
            ['tokens', '--pat=' + opaque, 'add-scope', 'pm:delete'],
            ['--pat', opaque, 'tokens', '--invalid', opaque],
            ['--pat=' + opaque, '--invalid', opaque],
            ['--pat', opaque, 'tokens', '--', opaque],
            ['tokens', '--', '--pat', opaque],
            ['--pat=' + opaque, 'tokens', '--', opaque],
            ['tokens', '--', '--pat=' + opaque],
            ['--pat', opaque, 'tokens', 'add-scope', 'pm:delete', '--token-id', opaque],
            ['comment', '123', 'tokens', 'add-scope', '--bad-flag', self.OTHER],
            ['--invalid', self.OTHER],
        )
        for argv in cases:
            with self.subTest(argv=argv):
                self.err.seek(0)
                self.err.truncate(0)
                with mock.patch.object(sys, 'argv', ['tark_cli', *argv]), self.assertRaises(SystemExit):
                    tark_cli.main()
                self.assertIn('error:', self.err.getvalue())
                if argv == ['tokens', '--', '--pat', opaque]:
                    self.assertIn("invalid choice: '--pat'", self.err.getvalue())
                else:
                    self.assertIn('[redacted]', self.err.getvalue())
                for stream in (self.out, self.err):
                    self.assertNotIn(opaque, stream.getvalue())
                self.tearDown()
        # A parser where argparse accepts an abbreviation, at top and child levels.
        parser = tark_cli._CredentialArgumentParser(prog='stub')
        parser.add_argument('--pat')
        sub = parser.add_subparsers(dest='command')
        child = sub.add_parser('child')
        child.add_argument('--pat')
        for argv, diagnostic in (
                (['--pa=' + opaque, '--invalid', opaque],
                 "argument command: invalid choice: '[redacted]'"),
                (['child', '--pa', opaque, '--invalid', opaque],
                 'unrecognized arguments: --invalid [redacted]')):
            self.err.seek(0)
            self.err.truncate(0)
            with self.assertRaises(SystemExit):
                parser.parse_args(argv)
            self.assertIn(diagnostic, self.err.getvalue())
            self.assertNotIn(opaque, self.err.getvalue())
        escaped = 'opaque\nvalue-with-quote\''
        parser.add_argument('--number', type=int)
        for value in (escaped, self.PASSWORD):
            self.err.seek(0)
            self.err.truncate(0)
            with self.assertRaises(SystemExit):
                parser.parse_args(['--pat', value, '--number', value])
            for stream in (self.out, self.err):
                self.assertNotIn(value, stream.getvalue())
                self.assertNotIn(repr(value)[1:-1], stream.getvalue())
            self.assertIn('[redacted]', self.err.getvalue())
        self.http.assert_not_called()
        self.prompt.assert_not_called()

    def test_parser_preserves_unrelated_diagnostic_text(self):
        cases = (['comment', '123', 'tokens', 'add-scope', '--bad-flag'],
                 ['tokens', '--', 'not-an-action'],
                 ['--pat', '--url', 'https://fake.invalid'])
        plain = argparse.ArgumentParser
        with mock.patch.object(tark_cli, '_CredentialArgumentParser', plain):
            ordinary = tark_cli.build_parser()
        redacting = tark_cli.build_parser()
        for argv in cases:
            outputs = []
            for parser in (ordinary, redacting):
                output = io.StringIO()
                with contextlib.redirect_stderr(output), self.assertRaises(SystemExit):
                    parser.parse_args(argv)
                outputs.append(output.getvalue())
            self.assertEqual(outputs[0], outputs[1])

    def test_server_frozen_before_prompt_and_changed_address_revokes(self):
        for profile in ('', 'mac'):
            with self.subTest(profile=profile):
                self.calls.clear()
                self.pages = [{'results': self.rows,
                               'next': 'https://fake.invalid/api/v1/pat/tokens/?page=2'},
                              {'results': [], 'next': None}]
                self.cfg['profiles'] = {'mac': {k: v for k, v in self.cfg.items() if k != 'profiles'}}
                self.write_config(self.cfg)
                changed = json.loads(json.dumps(self.cfg))
                destination = changed['profiles']['mac'] if profile else changed
                destination['url'] = 'https://changed.invalid'

                def change_while_prompting(prompt, changed=changed):
                    self.assertIn('@fake.invalid:', prompt)
                    self.write_config(changed)
                    return self.PASSWORD

                self.prompt.side_effect = change_while_prompting
                self.fails(global_args=['--profile', profile] if profile else [])
                self.assertEqual(self.read_config(), changed)
                self.assertEqual(len(self.posts()), 1)
                self.assertEqual(len(self.revoked()), 1)
                self.assertIn('stored address changed', self.err.getvalue())
                self.assertTrue(all(urllib.parse.urlsplit(c[1]).netloc == 'fake.invalid'
                                    for c in self.calls))

    def test_resolve_ip_uses_frozen_host_without_resolving_config_again(self):
        import socket
        with mock.patch.object(socket, 'getaddrinfo', return_value=[]) as resolver, \
                mock.patch.object(tark_cli, '_get_url', side_effect=AssertionError('address re-read')):
            tark_cli._pin_host_ip('127.0.0.1', base_url='https://fake.invalid')
            socket.getaddrinfo('fake.invalid', 443)
            socket.getaddrinfo('other.invalid', 443)
            self.assertEqual(resolver.call_args_list,
                             [mock.call('127.0.0.1', 443), mock.call('other.invalid', 443)])

    def test_environment_address_foreign_host_stops_before_prompt(self):
        for name in ('TARK_URL', 'C2_URL'):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: 'https://other.invalid'}):
                self.fails()
                self.assertIn('$' + name, self.err.getvalue())
                self.prompt.assert_not_called()
                self.http.assert_not_called()
        with mock.patch.dict(os.environ, {'TARK_URL': 'https://fake.invalid',
                                         'C2_URL': 'https://other.invalid'}):
            self.fails()
            self.assertIn('$C2_URL', self.err.getvalue())
            self.prompt.assert_not_called()

    def test_environment_address_same_host_or_no_stored_url_continues(self):
        for name in ('TARK_URL', 'C2_URL'):
            for stored in (True, False):
                with self.subTest(name=name, stored=stored):
                    self.write_config(self.cfg if stored else {k: v for k, v in self.cfg.items() if k != 'url'})
                    with mock.patch.dict(os.environ, {name: 'https://fake.invalid'}):
                        self.run_command()
                    self.assertEqual(self.read_config()['pat'], self.NEW)
        # The environment check compares hosts, so a scheme change on the same
        # host is also permitted; redirect handling has its separate TLS policy.
        self.write_config(self.cfg)
        with mock.patch.dict(os.environ, {'TARK_URL': 'http://fake.invalid'}):
            self.run_command()
        self.assertEqual(self.prompt.call_count, 5)

    def test_read_without_pm_scope_accepts_only_200_or_403(self):
        self.rows[0]['scopes'] = ['sales:read']
        self.created['scopes'] = ['sales:read', 'pm:delete']
        for status in (200, 403, 401, 201, 204, 302, 404, 429, 500, None):
            with self.subTest(status=status):
                self.calls.clear()
                self.write_config(self.cfg)
                self.read_status = status if status is not None else 200
                self.read_connection_error = status is None
                if status in (200, 403):
                    self.run_command()
                    self.assertEqual(self.read_config()['pat'], self.NEW)
                    self.assertFalse(self.revoked())
                else:
                    self.fails()
                    self.assert_old_config()
                    self.assertEqual(len(self.revoked()), 1)
                self.assertEqual(self.posts()[0][3]['scopes'], ['sales:read', 'pm:delete'])
                self.tearDown()

    def test_revoke_commands_keep_login_user_and_explicit_ip_shell_quoted(self):
        self.login_user = "martin's login"
        ip = '127.0.0.1'
        self.cfg['user'] = 'alice'
        self.cfg['profiles'] = {"mac's profile": {'url': self.cfg['url'], 'pat': self.OLD}}
        for profile in ('', "mac's profile"):
            for cleanup in (False, True):
                with self.subTest(profile=profile, cleanup=cleanup):
                    self.write_config(self.cfg)
                    self.out.seek(0)
                    self.out.truncate(0)
                    self.err.seek(0)
                    self.err.truncate(0)
                    self.bad_read = self.bad_revoke = cleanup
                    flags = ['--resolve-ip', ip] + (['--profile', profile] if profile else [])
                    with mock.patch.object(tark_cli, '_pin_host_ip') as pin:
                        if cleanup:
                            self.fails('--user', self.login_user, global_args=flags)
                        else:
                            self.run_command('--user', self.login_user, global_args=flags)
                        pin.assert_called_once_with(ip, base_url='https://fake.invalid')
                    output = self.err.getvalue() if cleanup else self.out.getvalue()
                    command = output.split('Run: ' if cleanup else 'Revoke it with: ')[1].splitlines()[0]
                    words = shlex.split(command)
                    self.assertIn(shlex.quote(self.login_user), command)
                    if profile:
                        self.assertIn(shlex.quote(profile), command)
                    args = tark_cli.build_parser().parse_args(words[1:])
                    self.assertEqual((args.command, args.action, args.token_id),
                                     ('tokens', 'revoke', '42' if cleanup else '7'))
                    self.assertEqual(args.user, self.login_user)
                    self.assertEqual(args.resolve_ip, ip)
                    self.assertEqual(args.profile or '', profile)
                    self.tearDown()

    def test_403_missing_scope_text(self):
        body = io.BytesIO(b'{"detail":"Token lacks required scope: pm:delete"}')
        error = urllib.error.HTTPError('https://fake.invalid', 403, 'Forbidden', {}, body)
        with mock.patch.object(tark_cli, '_credential_urlopen', side_effect=error), \
                self.assertRaises(SystemExit):
            tark_cli._request('DELETE', '/api/v1/pat/pm/tasks/1/')
        self.assertIn('tokens add-scope pm:delete', self.err.getvalue())
        self.assertNotIn('tokens create --scope', self.err.getvalue())
        self.assertIn('The user may hold the permission; this PAT does not carry the scope.',
                      self.err.getvalue())


if __name__ == '__main__':
    unittest.main()
