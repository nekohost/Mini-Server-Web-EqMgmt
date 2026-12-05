"""[역할] MCP 로그인 위임 브리지·소유자 메뉴·로그 중계의 계약을 합성 fixture 로 검증한다.
[의존성] AssistantTests.setUp 의 원본 기반 임시 앱(실제 login_required 추출), 원본 csrf_required 추출,
          루프백 합성 허브 서버. 운영 앱·DB·허브·네트워크는 사용하지 않는다.
[영향] 소유자/비소유자 404, PKCE S256, 1회용 코드 만료·재사용 거부, 로그 API timeout "수집 불가", 멱등 정리를 고정한다.
"""
import ast
import base64
import hashlib
import json
import os
import secrets
import threading
import time
import unittest
from contextlib import closing
from functools import wraps
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from flask import jsonify, request, session

from assistant_fixture_tests import AssistantTests, PROJECT
from utils.mcp_bridge import install_mcp_bridge

REDIRECT = 'https://mcp.nekohost.org/auth/eqmgmt/callback'
SECRET = 'synthetic-bridge-client-secret-0123456789'
AUDIT_TOKEN = 'synthetic-audit-token-0123456789'


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    return verifier, challenge


class FakeHub:
    """[역할] 허브 내부 로그 API 의 루프백 합성 구현. 지연·오류 응답과 request_id 멱등성을 흉내 낸다."""

    def __init__(self):
        self.calls, self.purged, self.mode = [], {}, 'ok'
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, status, value):
                body = json.dumps(value).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_any(self, method):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                hub.calls.append({'method': method, 'path': self.path, 'auth': self.headers.get('Authorization'), 'body': body})
                if hub.mode == 'slow':
                    time.sleep(6)
                if hub.mode == 'error':
                    return self.reply(500, {'error': 'synthetic'})
                path = urlsplit(self.path).path
                if path == '/api/v1/audit/summary':
                    return self.reply(200, {'count': 2, 'oldest': 1700000000, 'newest': 1700000100})
                if path == '/api/v1/audit/events':
                    return self.reply(200, {'events': [{'id': 'e1', 'ts': 1700000100, 'kind': 'tool_call', 'client': 'claude',
                                                        'device_id': 'd1', 'device_name': 'PC', 'tool': 'read_file',
                                                        'summary': 'read C:/x', 'exit_code': 0, 'source_ip': '203.0.113.5', 'bytes_out': 10}],
                                            'next_cursor': None})
                if path == '/api/v1/audit/purge':
                    rid = body['request_id']
                    hub.purged.setdefault(rid, 2 if not hub.purged else 0)
                    return self.reply(200, {'deleted': hub.purged[rid]})
                return self.reply(404, {})

            def do_GET(self):
                self.handle_any('GET')

            def do_POST(self):
                self.handle_any('POST')

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = 'http://127.0.0.1:%d' % self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()


@unittest.skipUnless(os.name == 'posix', 'Linux-only isolated behavior fixtures')
class McpBridgeTests(unittest.TestCase):
    connect = AssistantTests.connect
    login = AssistantTests.login

    def setUp(self):
        AssistantTests.setUp(self)
        source = ast.parse(globals().get('SOURCE_APP') or (PROJECT / 'app.py').read_text(encoding='utf-8-sig'))
        csrf = [n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == 'csrf_required']
        namespace = dict(wraps=wraps, request=request, session=session, jsonify=jsonify)
        exec(compile(ast.Module(body=csrf, type_ignores=[]), 'real-csrf-fixture', 'exec'), namespace)
        login_ast = [n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == 'login_required']
        from flask import redirect, url_for
        login_namespace = dict(wraps=wraps, session=session, request=request, jsonify=jsonify, redirect=redirect, url_for=url_for,
                               get_db_connection=self.connect)
        exec(compile(ast.Module(body=login_ast, type_ignores=[]), 'real-login-fixture-bridge', 'exec'), login_namespace)
        self.hub = FakeHub()
        self.addCleanup(self.hub.close)
        self.app.config.update(MCP_BRIDGE_ENABLED='true', MCP_OWNER_USER_ID='1', MCP_OWNER_LOGIN_ID='fixture-1',
                               MCP_BRIDGE_CLIENT_ID='mcp-hub', MCP_BRIDGE_CLIENT_SECRET=SECRET, MCP_BRIDGE_REDIRECT_URI=REDIRECT,
                               MCP_HUB_URL='https://mcp.nekohost.org/dashboard', MCP_HUB_INTERNAL_URL=self.hub.url,
                               MCP_AUDIT_TOKEN=AUDIT_TOKEN, SESSION_COOKIE_SECURE=False)
        self.bridge_audit = []
        self.bridge = install_mcp_bridge(self.app, {'get_db_connection': self.connect, 'login_required': login_namespace['login_required'],
                                                    'csrf_required': namespace['csrf_required'],
                                                    'log_audit': lambda *args: self.bridge_audit.append(args)})
        bridge = self.bridge

        @self.app.get('/portal-resume-fixture')
        def portal_resume_fixture():
            return bridge['resume']() or 'portal'

        self.client = self.app.test_client()
        self.login(2)

    def authorize(self, challenge, **overrides):
        params = {'client_id': 'mcp-hub', 'redirect_uri': REDIRECT, 'state': secrets.token_urlsafe(32),
                  'code_challenge': challenge, 'code_challenge_method': 'S256', **overrides}
        return self.client.get('/auth/mcp/authorize', query_string=params), params

    def issue_code(self):
        self.login(1)
        verifier, challenge = pkce()
        response, params = self.authorize(challenge)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        target = urlsplit(response.headers['Location'])
        self.assertEqual(target.scheme + '://' + target.netloc + target.path, REDIRECT)
        query = parse_qs(target.query)
        self.assertEqual(query['state'], [params['state']])
        return query['code'][0], verifier

    def exchange(self, code, verifier, secret=SECRET, redirect_uri=REDIRECT):
        auth = base64.b64encode(('mcp-hub:' + secret).encode()).decode()
        return self.client.post('/auth/mcp/token', data={'grant_type': 'authorization_code', 'code': code,
                                                         'redirect_uri': redirect_uri, 'code_verifier': verifier},
                                headers={'Authorization': 'Basic ' + auth})

    def test_disabled_bridge_hides_every_route(self):
        self.app.config['MCP_BRIDGE_ENABLED'] = 'false'
        self.login(1)
        _, challenge = pkce()
        self.assertEqual(self.authorize(challenge)[0].status_code, 404)
        self.assertEqual(self.client.post('/auth/mcp/token').status_code, 404)
        for path in ('/mcp/dashboard', '/admin/mcp/logs', '/api/admin/mcp/audit/summary'):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_non_owner_and_inactive_owner_get_404(self):
        _, challenge = pkce()
        self.assertEqual(self.authorize(challenge)[0].status_code, 404)  # user 2 (not owner)
        self.assertEqual(self.client.get('/mcp/dashboard').status_code, 404)
        self.assertEqual(self.client.get('/admin/mcp/logs').status_code, 404)
        self.assertEqual(self.client.get('/api/admin/mcp/audit/events').status_code, 404)
        self.login(1)
        for column, value in (('IsDeactivated', 'Y'), ('Role', 'user'), ('LoginId', 'renamed-owner'), ('SessionToken', 'other-login')):
            with closing(self.connect()) as db, db:
                db.execute('UPDATE users SET %s=? WHERE UserId=1' % column, (value,))
            response = self.authorize(challenge)[0]
            self.assertEqual(response.status_code, 404, column)
            self.assertNotIn(REDIRECT, response.headers.get('Location', ''))
            with self.client as client:  # 메뉴 함수는 세션을 읽으므로 요청 문맥 안에서 확인한다
                client.get('/mcp/dashboard')
                self.assertEqual(self.bridge['menus']('portal'), [], column)
            with closing(self.connect()) as db, db:
                db.execute("UPDATE users SET SessionToken='token-1' WHERE UserId=1")
                db.execute("UPDATE users SET IsDeactivated='N',Role='admin',LoginId='fixture-1' WHERE UserId=1")
        self.login(2)
        with self.client as client:  # 소유자가 아닌 세션에는 MCP 메뉴가 없다
            client.get('/mcp/dashboard')
            self.assertEqual(self.bridge['menus']('portal'), [])
            self.assertEqual(self.bridge['menus']('children', 'admin_center'), [])

    def test_invalid_authorize_parameters_never_redirect(self):
        self.login(1)
        _, challenge = pkce()
        for override in ({'redirect_uri': 'https://evil.example/cb'}, {'client_id': 'other'}, {'code_challenge_method': 'plain'},
                         {'state': 'short'}, {'code_challenge': 'x' * 10}):
            response = self.authorize(challenge, **override)[0]
            self.assertEqual(response.status_code, 400, override)
            self.assertNotIn('Location', response.headers)

    def test_pkce_single_use_expiry_and_response_contract(self):
        code, verifier = self.issue_code()
        self.assertEqual(self.exchange(code, 'wrong-' + verifier).get_json(), {'error': 'invalid_grant'})
        self.assertEqual(self.exchange(code, verifier).get_json(), {'error': 'invalid_grant'})  # consumed by the failed attempt
        code, verifier = self.issue_code()
        response = self.exchange(code, verifier)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        value = response.get_json()
        self.assertEqual((value['sub'], value['user_id'], value['login_id'], value['amr']), ('eqmgmt-user:1', 1, 'fixture-1', ['pwd']))
        self.assertIsInstance(value['auth_time'], int)
        self.assertEqual(self.exchange(code, verifier).status_code, 400)  # reuse
        code, verifier = self.issue_code()
        with patch('utils.mcp_bridge.time.time', return_value=time.time() + 61):
            self.assertEqual(self.exchange(code, verifier).get_json(), {'error': 'invalid_grant'})
        code, verifier = self.issue_code()
        self.assertEqual(self.exchange(code, verifier, redirect_uri='https://mcp.nekohost.org/other').status_code, 400)
        code, verifier = self.issue_code()
        self.assertEqual(self.exchange(code, verifier, secret='wrong').status_code, 401)
        code, verifier = self.issue_code()
        with closing(self.connect()) as db, db:
            db.execute("UPDATE users SET IsDeactivated='Y' WHERE UserId=1")
        self.assertEqual(self.exchange(code, verifier).get_json(), {'error': 'invalid_grant'})

    def test_unauthenticated_request_resumes_after_owner_login(self):
        with self.client.session_transaction() as current:
            current.clear()
        _, challenge = pkce()
        response, params = self.authorize(challenge)
        self.assertEqual((response.status_code, response.headers['Location'].rsplit('/', 1)[-1]), (302, 'login'))
        self.login(1)
        resumed = self.client.get('/portal-resume-fixture')
        self.assertEqual(resumed.status_code, 302)
        self.assertTrue(resumed.headers['Location'].startswith('/auth/mcp/authorize?'))
        final = self.client.get(resumed.headers['Location'])
        self.assertEqual(final.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(final.headers['Location']).query)['state'], [params['state']])
        self.assertEqual(self.client.get('/portal-resume-fixture').get_data(as_text=True), 'portal')

    def test_owner_menu_dashboard_and_log_page(self):
        self.login(1)
        response = self.client.get('/mcp/dashboard')
        self.assertEqual((response.status_code, response.headers['Location']), (302, 'https://mcp.nekohost.org/dashboard'))
        with self.client as client:
            client.get('/mcp/dashboard')
            self.assertEqual([m['Url'] for m in self.bridge['menus']('portal')], ['/mcp/dashboard'])
            self.assertEqual([m['Url'] for m in self.bridge['menus']('children', 'admin_center')], ['/admin/mcp/logs'])
            self.assertEqual(self.bridge['menus']('children', 'other'), [])
        self.assertEqual(self.client.get('/admin/mcp/logs').status_code, 200)

    def test_log_relay_unavailable_states_and_idempotent_purge(self):
        self.login(1)
        value = self.client.get('/api/admin/mcp/audit/events?limit=20&kind=tool_call&cursor=abc').get_json()
        self.assertTrue(value['available'])
        self.assertEqual(value['data']['events'][0]['tool'], 'read_file')
        call = self.hub.calls[-1]
        self.assertEqual(call['auth'], 'Bearer ' + AUDIT_TOKEN)
        self.assertEqual(parse_qs(urlsplit(call['path']).query), {'limit': ['20'], 'kind': ['tool_call'], 'cursor': ['abc']})
        self.assertEqual(self.client.get('/api/admin/mcp/audit/events?kind=bogus').status_code, 400)
        self.assertEqual(self.client.get('/api/admin/mcp/audit/events?limit=500').status_code, 400)
        self.hub.mode = 'error'
        response = self.client.get('/api/admin/mcp/audit/summary')
        self.assertEqual((response.status_code, response.get_json()['reason'], response.get_json()['message']), (502, 'status', '수집 불가'))
        self.hub.mode = 'slow'
        started = time.monotonic()
        response = self.client.get('/api/admin/mcp/audit/summary')
        self.assertEqual((response.status_code, response.get_json()['reason']), (502, 'timeout'))
        self.assertLess(time.monotonic() - started, 5.9)
        self.hub.mode = 'ok'
        self.app.config['MCP_HUB_INTERNAL_URL'] = 'http://127.0.0.1:1'
        self.assertEqual(self.client.get('/api/admin/mcp/audit/summary').get_json()['reason'], 'connect')
        self.app.config['MCP_HUB_INTERNAL_URL'] = self.hub.url
        body = {'request_id': '0f8fad5b-d9cb-469f-a165-70867728950e', 'before': None, 'all': True}
        self.assertEqual(self.client.post('/api/admin/mcp/audit/purge', json=body).status_code, 403)  # CSRF
        first = self.client.post('/api/admin/mcp/audit/purge', json=body, headers=self.headers).get_json()
        second = self.client.post('/api/admin/mcp/audit/purge', json=body, headers=self.headers).get_json()
        self.assertEqual((first['data']['deleted'], second['data']['deleted']), (2, 2))
        self.assertEqual([c['body']['request_id'] for c in self.hub.calls if c['body']], [body['request_id']] * 2)
        for bad in ({**body, 'all': False}, {**body, 'before': 5}, {**body, 'request_id': 'x'}, {**body, 'extra': 1}):
            self.assertEqual(self.client.post('/api/admin/mcp/audit/purge', json=bad, headers=self.headers).status_code, 400, bad)
