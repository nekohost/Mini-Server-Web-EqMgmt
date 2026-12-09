"""[역할] MCP 로그인 위임 브리지·소유자 메뉴·로그 중계의 계약을 합성 fixture 로 검증한다.
[의존성] AssistantTests.setUp 의 원본 기반 임시 앱(실제 login_required 추출), 원본 csrf_required 추출,
          루프백 합성 허브 서버. 운영 앱·DB·허브·네트워크는 사용하지 않는다.
[영향] 소유자/비소유자 404, PKCE S256, 1회용 코드 만료·재사용 거부, 로그 API timeout "수집 불가", 멱등 정리를 고정한다.
"""
import ast
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import types
import unittest
from contextlib import closing
from functools import wraps
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from flask import jsonify, make_response, redirect, render_template_string, request, session, url_for

from assistant_fixture_tests import AssistantTests, PROJECT
from utils.mcp_bridge import install_mcp_bridge
from utils.super_admin import ensure_mcp_column

REDIRECT = 'https://mcp.nekohost.org/auth/eqmgmt/callback'
SECRET = 'synthetic-bridge-client-secret-0123456789'
AUDIT_TOKEN = 'synthetic-audit-token-0123456789'
REVOKE_TOKEN = 'synthetic-session-revoke-token-0123456789'


def sid_of(token):
    return hmac.new(SECRET.encode(), token.encode(), hashlib.sha256).hexdigest()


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
                if path == '/api/v1/audit/usage':
                    month = parse_qs(urlsplit(self.path).query).get('month', [''])[0]
                    return self.reply(200, {'month': month, 'timezone': 'Asia/Seoul', 'tracking_since': '2026-12-01', 'total_calls': 5,
                                            'accounts': [{'owner_sub': 'eqmgmt-user:1', 'login_id': 'fixture-1', 'tool_calls': 5,
                                                          'succeeded': 4, 'failed': 1, 'unknown': 0,
                                                          'by_tool': [{'tool': 'read_file', 'calls': 3}],
                                                          'by_device': [{'device_uid': '00000000-0000-4000-8000-000000000001',
                                                                         'device': 'PC', 'calls': 5}]}]})
                if path == '/api/v1/session/revoke':
                    return self.reply(200, {'revoked': 1})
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
                               MCP_AUDIT_TOKEN=AUDIT_TOKEN, MCP_SESSION_REVOKE_TOKEN=REVOKE_TOKEN, SESSION_COOKIE_SECURE=False)
        self.bridge_audit = []
        self.bridge = install_mcp_bridge(self.app, {'get_db_connection': self.connect, 'login_required': login_namespace['login_required'],
                                                    'csrf_required': namespace['csrf_required'],
                                                    'log_audit': lambda *args: self.bridge_audit.append(args)})
        bridge = self.bridge

        @self.app.get('/portal-resume-fixture')
        def portal_resume_fixture():
            # 실제 portal.html 대신 같은 context processor 값만 렌더링한다.
            return bridge['resume']() or render_template_string('portal:{{ mcp_resume_expired }}')

        @self.app.get('/resume-marker-fixture')
        def resume_marker_fixture():
            """[역할] 복귀 쿠키(600초)는 만료되고 안내 표시(3600초)만 남은 상태를 만든다."""
            response = make_response('marker')
            response.set_cookie('mcp_authorize_resume_issued', '1', max_age=3600, path='/', httponly=True)
            return response

        # 실제 app.py 의 logout·revoke_mcp_hub_sessions 를 추출해 브리지와 함께 실행한다(기존 /logout fixture 와 충돌하지 않게 별도 경로).
        names = {'logout', 'revoke_mcp_hub_sessions'}
        real = [n for n in source.body if isinstance(n, ast.FunctionDef) and n.name in names]
        self.assertEqual({n.name for n in real}, names)
        fake_app = types.SimpleNamespace(route=lambda *a, **k: (lambda f: f), extensions=self.app.extensions)
        self.real_audit = Mock()
        self.real = dict(app=fake_app, request=request, session=session, jsonify=jsonify, redirect=redirect, url_for=url_for,
                         get_db_connection=self.connect, log_audit=self.real_audit)
        exec(compile(ast.Module(body=real, type_ignores=[]), 'real-logout-fixture', 'exec'), self.real)
        self.app.add_url_rule('/real-logout', 'real_logout', self.real['logout'], methods=['POST'])

        # 계정별 MCP 허용(users.McpEnabled) 컬럼과 일반 관리자 계정 3번(기본 차단)을 준비한다.
        with closing(self.connect()) as db, db:
            ensure_mcp_column(db)
            db.execute("UPDATE users SET Role='admin' WHERE UserId=3")

        self.client = self.app.test_client()
        self.login(2)

    def login_as(self, uid, role='admin'):
        """[역할] 1번 외 관리자 계정의 합성 로그인(AssistantTests.login 은 1번만 admin 으로 만든다)."""
        with self.client.session_transaction() as current:
            current.clear()
            current.permanent = True
            current['user'] = {'UserId': uid, 'LoginId': 'fixture-%d' % uid, 'Role': role, 'NickName': 'Fixture'}
            current['session_token'] = 'token-%d' % uid
            current['csrf_token'] = 'fixture-csrf'

    def set_mcp(self, uid, enabled):
        with closing(self.connect()) as db, db:
            db.execute('UPDATE users SET McpEnabled=? WHERE UserId=?', (1 if enabled else 0, uid))

    def issue_code_as(self, uid):
        self.login(1) if uid == 1 else self.login_as(uid)
        verifier, challenge = pkce()
        response, params = self.authorize(challenge)
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        return parse_qs(urlsplit(response.headers['Location']).query)['code'][0], verifier

    def hub_query(self):
        return parse_qs(urlsplit(self.hub.calls[-1]['path']).query)

    def revoke_calls(self):
        return [c for c in self.hub.calls if urlsplit(c['path']).path == '/api/v1/session/revoke']

    def set_cookies(self, response):
        return [v for k, v in response.headers.items() if k.lower() == 'set-cookie']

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
                self.assertEqual(self.bridge['menus']('children', 'admin_center'), [], column)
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
        self.assertEqual(set(value), {'sub', 'user_id', 'login_id', 'auth_time', 'amr', 'sid', 'role', 'is_super_admin', 'mcp_enabled'})
        self.assertEqual((value['role'], value['is_super_admin'], value['mcp_enabled']), ('admin', True, True))
        self.assertEqual(value['sid'], sid_of('token-1'))  # SessionToken 의 HMAC-SHA256 hex
        self.assertNotIn('token-1', response.get_data(as_text=True))  # 원문 SessionToken 미노출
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
        self.assertEqual(self.client.get('/portal-resume-fixture').get_data(as_text=True), 'portal:False')  # 성공 후 안내 없음

    def test_owner_menu_dashboard_and_log_page(self):
        self.login(1)
        response = self.client.get('/mcp/dashboard')
        self.assertEqual((response.status_code, response.headers['Location']), (302, 'https://mcp.nekohost.org/dashboard'))
        with self.client as client:
            client.get('/mcp/dashboard')
            self.assertEqual(self.bridge['menus']('portal'), [])  # 메인 포털에는 MCP 카드 없음
            cards = self.bridge['menus']('children', 'admin_center')
            self.assertEqual([(m['MenuCode'], m['Url']) for m in cards],
                             [('mcp_hub', '/mcp/dashboard'), ('mcp_logs', '/admin/mcp/logs')])  # 허브 → 로그 순서
            self.assertEqual({m['ParentMenuCode'] for m in cards}, {'admin_center'})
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

    def test_code_is_not_exchanged_after_mgmt_session_changes(self):
        code, verifier = self.issue_code()
        with closing(self.connect()) as db, db:
            db.execute("UPDATE users SET SessionToken='relogged-in' WHERE UserId=1")  # 코드 발급 뒤 재로그인·로그아웃
        self.assertEqual(self.exchange(code, verifier).get_json(), {'error': 'invalid_grant'})
        self.assertEqual(self.bridge_audit[-1][-1], {'reason': 'session_changed'})

    def test_revoke_hub_sessions_contract_and_failure_isolation(self):
        revoke = self.bridge['revoke_hub_sessions']
        self.assertTrue(revoke(1, 'abc'))
        call = self.revoke_calls()[-1]
        self.assertEqual((call['method'], call['auth'], call['body']), ('POST', 'Bearer ' + REVOKE_TOKEN, {'user_id': 1, 'sid': 'abc'}))
        self.assertTrue(revoke('1'))
        self.assertEqual(self.revoke_calls()[-1]['body'], {'user_id': 1, 'sid': None})  # 그 사용자의 모든 허브 세션
        before = len(self.revoke_calls())
        for args in ((2,), (None,), ('x',), (1, 123)):  # 비소유자·잘못된 값은 호출하지 않는다
            self.assertFalse(revoke(*args), args)
        self.app.config['MCP_SESSION_REVOKE_TOKEN'] = ''
        self.assertFalse(revoke(1))  # 전용 토큰이 없으면 감사 토큰으로 대신 보내지 않는다
        self.assertEqual(len(self.revoke_calls()), before)
        self.app.config['MCP_SESSION_REVOKE_TOKEN'] = REVOKE_TOKEN
        with self.assertLogs(self.app.logger, 'WARNING'):
            self.hub.mode = 'error'
            self.assertFalse(revoke(1))
            self.hub.mode = 'slow'
            started = time.monotonic()
            self.assertFalse(revoke(1))
            self.assertLess(time.monotonic() - started, 3)  # 2초 timeout
            self.hub.mode = 'ok'
            self.app.config['MCP_HUB_INTERNAL_URL'] = 'http://127.0.0.1:1'
            self.assertFalse(revoke(1))
        self.app.config['MCP_HUB_INTERNAL_URL'] = self.hub.url

    def test_real_logout_revokes_only_that_hub_session_and_survives_hub_failure(self):
        self.login(1)
        response = self.client.post('/real-logout', headers=self.headers)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.revoke_calls()[-1]['body'], {'user_id': 1, 'sid': sid_of('token-1')})
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute('SELECT SessionToken FROM users WHERE UserId=1').fetchone()[0])
            db.execute("UPDATE users SET SessionToken='token-1' WHERE UserId=1")
            db.commit()
        self.login(1)
        self.hub.mode = 'error'
        with self.assertLogs(self.app.logger, 'WARNING'):
            self.assertEqual(self.client.post('/real-logout', headers=self.headers).status_code, 302)  # 허브 장애에도 로그아웃
        with self.client.session_transaction() as current:
            self.assertNotIn('user', current)
        self.hub.mode = 'ok'
        before = len(self.revoke_calls())
        self.login(2)
        self.assertEqual(self.client.post('/real-logout', headers=self.headers).status_code, 302)
        self.assertEqual(len(self.revoke_calls()), before)  # 비소유자 로그아웃은 허브에 알리지 않는다

    def test_session_invalidation_helper_contract_v2(self):
        helper = self.real['revoke_mcp_hub_sessions']
        full = {'sid': None, 'revoke_oauth': True}
        before = len(self.revoke_calls())
        helper([2, 3])  # 일반 사용자, MCP 차단 관리자: 보내지 않음
        helper(2)
        self.assertEqual(len(self.revoke_calls()), before)
        helper([2, 1])  # 최고 권한자: 브라우저 세션 + OAuth 폐기
        self.set_mcp(3, True)
        helper(3)  # MCP 허용 관리자
        self.set_mcp(3, False)
        helper(3, force=True)  # MCP 차단·강등·삭제 직후: 판정 없이 보냄
        helper(all_users=True)  # 전체 강제 로그아웃·DB 복원
        helper(1, revoke_oauth=False)  # 일반 재로그인: 브라우저 세션만, AI 커넥터 OAuth 유지
        self.assertEqual([c['body'] for c in self.revoke_calls()[before:]],
                         [dict(full, user_id=1), dict(full, user_id=3), dict(full, user_id=3),
                          {'scope': 'all', 'revoke_oauth': True}, {'user_id': 1, 'sid': None, 'revoke_oauth': False}])
        self.assertTrue(all(c['auth'] == 'Bearer ' + REVOKE_TOKEN for c in self.revoke_calls()[before:]))

    def test_only_plain_relogin_keeps_oauth(self):
        """[역할] app.py 원본에서 revoke_oauth=False 는 login_page 한 곳뿐이고, 나머지 폐기 지점은 기본값(true)임을 고정한다."""
        source = ast.parse(globals().get('SOURCE_APP') or (PROJECT / 'app.py').read_text(encoding='utf-8-sig'))
        calls = {}
        for function in (n for n in source.body if isinstance(n, ast.FunctionDef)):
            for call in ast.walk(function):
                if isinstance(call, ast.Call) and getattr(call.func, 'id', '') == 'revoke_mcp_hub_sessions':
                    calls.setdefault(function.name, []).append({k.arg: getattr(k.value, 'value', None) for k in call.keywords})
        keep = {name for name, found in calls.items() if any('revoke_oauth' in kw for kw in found)}
        self.assertEqual(keep, {'login_page', 'api_change_my_password'})
        self.assertEqual(calls['login_page'], [{'revoke_oauth': False}])
        # 본인 비밀번호 변경은 요청 본문의 revoke_ai_connectors(기본 false, 불리언만)를 그대로 넘긴다.
        change = next(n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == 'api_change_my_password')
        call = next(c for c in ast.walk(change) if isinstance(c, ast.Call) and getattr(c.func, 'id', '') == 'revoke_mcp_hub_sessions')
        self.assertEqual([(k.arg, getattr(k.value, 'id', None)) for k in call.keywords], [('revoke_oauth', 'revoke_ai_connectors')])
        body = ast.get_source_segment(globals().get('SOURCE_APP') or (PROJECT / 'app.py').read_text(encoding='utf-8-sig'), change)
        self.assertIn("data.get('revoke_ai_connectors', False)", body)
        self.assertIn('type(revoke_ai_connectors) is not bool', body)
        for name in ('api_change_my_password', 'api_user_withdraw', 'api_toggle_user_deactivation', 'api_deactivate_selected_users',
                     'api_update_user_role', 'api_update_user_mcp_access', 'api_reset_user_password', 'api_force_logout_all',
                     'api_force_logout_selected', 'api_delete_selected_users', 'api_reset_password_logic', '_run_database_restore_job'):
            self.assertIn(name, calls)  # 권한 회수 지점은 모두 기본값(revoke_oauth=true 또는 scope:all)

    def test_usage_relay_scope_month_and_failure(self):
        from datetime import datetime, timedelta, timezone
        self.set_mcp(3, True)
        self.login_as(3)  # 일반 허용 관리자: 본인 owner_sub 강제, 브라우저 값 무시
        value = self.client.get('/api/admin/mcp/audit/usage?month=2026-11&owner_sub=eqmgmt-user:1').get_json()
        self.assertEqual((value['success'], value['data']['total_calls'], value['data']['month']), (True, 5, '2026-11'))
        self.assertEqual(self.hub.calls[-1]['auth'], 'Bearer ' + AUDIT_TOKEN)
        self.assertEqual(self.hub_query(), {'month': ['2026-11'], 'owner_sub': ['eqmgmt-user:3']})
        self.client.get('/api/admin/mcp/audit/usage')  # 생략하면 현재 KST 월
        self.assertEqual(self.hub_query()['month'], [datetime.now(timezone(timedelta(hours=9))).strftime('%Y-%m')])
        before = len(self.hub.calls)
        for bad in ('2026-13', '2026-00', '2026-1', '26-01', '2026-01\n', '2026-01-01', 'x'):
            self.assertEqual(self.client.get('/api/admin/mcp/audit/usage', query_string={'month': bad}).status_code, 400, repr(bad))
        self.assertEqual(len(self.hub.calls), before)  # 잘못된 월은 허브로 보내지 않는다
        self.login(1)  # 최고 권한자: 기본 전체, 선택 계정 필터
        self.client.get('/api/admin/mcp/audit/usage?month=2026-12')
        self.assertEqual(self.hub_query(), {'month': ['2026-12']})
        self.client.get('/api/admin/mcp/audit/usage?month=2026-12&owner_sub=eqmgmt-user:3')
        self.assertEqual(self.hub_query()['owner_sub'], ['eqmgmt-user:3'])
        self.assertEqual(self.client.get('/api/admin/mcp/audit/usage?owner_sub=bad').status_code, 400)
        self.hub.mode = 'error'
        response = self.client.get('/api/admin/mcp/audit/usage')
        self.assertEqual((response.status_code, response.get_json()['message']), (502, '수집 불가'))
        self.hub.mode = 'ok'
        self.login(2)  # MCP 비허용 계정
        self.assertEqual(self.client.get('/api/admin/mcp/audit/usage').status_code, 404)

    def test_logs_page_uses_admin_center_parent_and_shared_theme(self):
        self.login(1)
        page = self.client.get('/admin/mcp/logs').get_data(as_text=True)
        template = (globals().get('CANDIDATE_ASSETS') or {}).get('templates/mcp_logs.html') or \
            (PROJECT / 'templates' / 'mcp_logs.html').read_text(encoding='utf-8-sig')
        self.assertIn('{% block parent_menu_url %}/admin_center{% endblock %}', template)
        self.assertIn('{% block parent_menu_name %}관리자 센터{% endblock %}', template)
        self.assertNotIn('← 관리자 센터', template)
        if 'parent-menu-link' in page:  # 실제 프레임으로 렌더링된 경우 상위 메뉴가 관리자센터를 가리킨다
            self.assertRegex(page, r'id="parent-menu-link" href="/admin_center"')
        for control in ('mcp-account', 'mcp-month', 'mcp-kind'):
            tag = re.search(r'<select id="%s" class="([^"]+)"' % control, page)
            self.assertIsNotNone(tag, control)
            for token in ('app-toolbar-control', 'dark:bg-slate-700/50', 'dark:text-white', 'dark:border-slate-600'):
                self.assertIn(token, tag.group(1), (control, token))
        self.assertIn('class="app-toolbar"', page)
        self.assertRegex(page, r'<dialog id="mcp-dialog"[^>]*dark:bg-slate-800')
        self.assertIn('id="mcp-usage-section"', page)  # 최고 권한자 전용 계정별 사용량 표
        css = (globals().get('CANDIDATE_ASSETS') or {}).get('static/css/components.css') or \
            (PROJECT / 'static' / 'css' / 'components.css').read_text(encoding='utf-8-sig')
        self.assertIn('.dark select { color-scheme: dark; }', css)
        self.set_mcp(3, True)
        self.login_as(3)
        self.assertNotIn('id="mcp-usage-section"', self.client.get('/admin/mcp/logs').get_data(as_text=True))

    def test_mcp_enabled_admin_has_isolated_access_and_toggle_off_blocks(self):
        self.login_as(3)
        _, challenge = pkce()
        self.assertEqual(self.client.get('/mcp/dashboard').status_code, 404)  # 관리자여도 McpEnabled=0 이면 차단
        self.assertEqual(self.authorize(challenge)[0].status_code, 404)
        self.assertEqual(self.client.get('/admin/mcp/logs').status_code, 404)
        with self.client as client:
            client.get('/mcp/dashboard')
            self.assertEqual(self.bridge['menus']('children', 'admin_center'), [])
        self.set_mcp(3, True)
        self.assertEqual(self.client.get('/mcp/dashboard').status_code, 302)
        with self.client as client:
            client.get('/mcp/dashboard')
            self.assertEqual([m['MenuCode'] for m in self.bridge['menus']('children', 'admin_center')], ['mcp_hub', 'mcp_logs'])
        code, verifier = self.issue_code_as(3)
        value = self.exchange(code, verifier).get_json()
        self.assertEqual((value['sub'], value['user_id'], value['login_id'], value['role'], value['is_super_admin'],
                          value['mcp_enabled'], value['sid']),
                         ('eqmgmt-user:3', 3, 'fixture-3', 'admin', False, True, sid_of('token-3')))
        # 일반 허용 관리자: 화면에 계정 필터 없음, 브라우저가 보낸 owner_sub 는 무시하고 본인 범위로 강제
        page = self.client.get('/admin/mcp/logs').get_data(as_text=True)
        self.assertNotIn('id="mcp-account"', page)
        self.assertIn('내 계정의 로그만 표시됩니다.', page)
        self.client.get('/api/admin/mcp/audit/events?owner_sub=eqmgmt-user:1')
        self.assertEqual(self.hub_query()['owner_sub'], ['eqmgmt-user:3'])
        for path in ('/api/admin/mcp/audit/summary?owner_sub=eqmgmt-user:1', '/api/admin/mcp/audit/ips?owner_sub=bogus'):
            self.client.get(path)  # 잘못된 값도 일반 관리자에게는 400 이 아니라 무시(본인 범위)
            self.assertEqual(self.hub_query()['owner_sub'], ['eqmgmt-user:3'], path)
        body = {'request_id': '1f8fad5b-d9cb-469f-a165-70867728950e', 'before': None, 'all': True, 'owner_sub': 'eqmgmt-user:1'}
        self.assertEqual(self.client.post('/api/admin/mcp/audit/purge', json=body, headers=self.headers).status_code, 200)
        self.assertEqual(self.hub.calls[-1]['body']['owner_sub'], 'eqmgmt-user:3')
        # 코드 발급 뒤 MCP 차단 → 교환 거부
        code, verifier = self.issue_code_as(3)
        self.set_mcp(3, False)
        self.assertEqual(self.exchange(code, verifier).get_json(), {'error': 'invalid_grant'})
        self.assertEqual(self.bridge_audit[-1][-1], {'reason': 'principal_inactive'})
        self.assertEqual(self.client.get('/mcp/dashboard').status_code, 404)

    def test_super_admin_reads_all_logs_and_filters_by_account(self):
        self.set_mcp(3, True)
        self.login(1)
        page = self.client.get('/admin/mcp/logs').get_data(as_text=True)
        self.assertIn('id="mcp-account"', page)
        self.assertIn('<option value="eqmgmt-user:1">fixture-1</option>', page)
        self.assertIn('<option value="eqmgmt-user:3">fixture-3</option>', page)
        self.assertNotIn('eqmgmt-user:2', page)  # MCP 비허용 계정은 목록에 없음
        self.client.get('/api/admin/mcp/audit/events')
        self.assertNotIn('owner_sub', self.hub_query())  # 기본은 전체
        self.client.get('/api/admin/mcp/audit/events?owner_sub=eqmgmt-user:3')
        self.assertEqual(self.hub_query()['owner_sub'], ['eqmgmt-user:3'])
        self.client.get('/api/admin/mcp/audit/summary?owner_sub=eqmgmt-user:3')
        self.assertEqual(self.hub_query()['owner_sub'], ['eqmgmt-user:3'])
        for bad in ('eqmgmt-user:0', 'eqmgmt-user:x', 'other:1', 'eqmgmt-user:1&kind=oauth'):
            self.assertEqual(self.client.get('/api/admin/mcp/audit/events', query_string={'owner_sub': bad}).status_code, 400, bad)
        body = {'request_id': '2f8fad5b-d9cb-469f-a165-70867728950e', 'before': None, 'all': True}
        self.client.post('/api/admin/mcp/audit/purge', json=dict(body, owner_sub='eqmgmt-user:3'), headers=self.headers)
        self.assertEqual(self.hub.calls[-1]['body']['owner_sub'], 'eqmgmt-user:3')
        self.client.post('/api/admin/mcp/audit/purge', json=dict(body, request_id='3f8fad5b-d9cb-469f-a165-70867728950e'),
                         headers=self.headers)
        self.assertNotIn('owner_sub', self.hub.calls[-1]['body'])  # 전체 정리
        self.assertEqual(self.client.post('/api/admin/mcp/audit/purge', json=dict(body, owner_sub=5), headers=self.headers).status_code, 400)

    def test_resume_cookie_lifetime_non_owner_cleanup_and_expired_notice(self):
        with self.client.session_transaction() as current:
            current.clear()
        _, challenge = pkce()
        response, _ = self.authorize(challenge)
        cookies = self.set_cookies(response)
        self.assertTrue(any(c.startswith('mcp_authorize_resume=') and 'Max-Age=600' in c for c in cookies), cookies)
        self.assertTrue(any(c.startswith('mcp_authorize_resume_issued=1') for c in cookies), cookies)
        self.login(2)  # 비소유자 로그인
        portal = self.client.get('/portal-resume-fixture')
        self.assertEqual(portal.get_data(as_text=True), 'portal:False')  # 비소유자에게는 허브 안내 없음
        cleared = self.set_cookies(portal)
        for name in ('mcp_authorize_resume=', 'mcp_authorize_resume_issued='):
            self.assertTrue(any(c.startswith(name) and 'Expires=Thu, 01 Jan 1970' in c for c in cleared), (name, cleared))
        self.assertEqual(self.client.get('/portal-resume-fixture').get_data(as_text=True), 'portal:False')
        # 복귀 쿠키가 만료되고 표시만 남은 소유자: 한 번만 안내
        self.client.get('/resume-marker-fixture')
        self.login(1)
        self.assertEqual(self.client.get('/portal-resume-fixture').get_data(as_text=True), 'portal:True')
        self.assertEqual(self.client.get('/portal-resume-fixture').get_data(as_text=True), 'portal:False')
        # 복귀 요청 값이 더는 유효하지 않은 경우(설정 변경 등)도 안내
        with self.client.session_transaction() as current:
            current.clear()
        self.authorize(challenge)
        self.app.config['MCP_BRIDGE_REDIRECT_URI'] = 'https://mcp.nekohost.org/changed'
        self.login(1)
        self.assertEqual(self.client.get('/portal-resume-fixture').get_data(as_text=True), 'portal:True')
        self.app.config['MCP_BRIDGE_REDIRECT_URI'] = REDIRECT

    def test_portal_template_renders_notice_only_when_flagged(self):
        # 격리 실행기는 후보 템플릿을 CANDIDATE_ASSETS 로 넘긴다(서버 checkout 의 구버전을 읽지 않음).
        template = (globals().get('CANDIDATE_ASSETS') or {}).get('templates/portal.html') or \
            (PROJECT / 'templates' / 'portal.html').read_text(encoding='utf-8-sig')
        start = template.index('{% if mcp_resume_expired %}')
        block = template[start:template.index('{% endif %}', start) + len('{% endif %}')]
        with self.app.test_request_context():
            self.assertEqual(render_template_string(block, mcp_resume_expired=False).strip(), '')
            html = render_template_string(block, mcp_resume_expired=True)
        self.assertIn('MCP 허브 로그인 요청이 만료되었습니다.', html)
        self.assertIn('href="/mcp/dashboard"', html)
        self.assertIn('허브로 다시 이동', html)

    def test_prompt_select_account_and_direct_login_isolate_mgmt_session(self):
        from werkzeug.security import generate_password_hash
        self.set_mcp(3, True)
        with closing(self.connect()) as db, db:
            db.execute("UPDATE users SET Password=? WHERE UserId=1", (generate_password_hash('pw-owner-1'),))
            db.execute("UPDATE users SET Password=?, SessionToken=NULL WHERE UserId=3", (generate_password_hash('pw-admin-3'),))
            db.execute("UPDATE users SET Password=? WHERE UserId=2", (generate_password_hash('pw-user-2'),))

        # 1. 잘못된 prompt 값은 400 거부
        verifier, challenge = pkce()
        self.assertEqual(self.authorize(challenge, prompt='none')[0].status_code, 400)

        # 2. mgmt 미로그인 상태에서 prompt=select_account → B1(MCP 전용 로그인) 화면을 직접 표시
        with self.client.session_transaction() as current:
            current.clear()
        page_resp, params = self.authorize(challenge, prompt='select_account')
        self.assertEqual(page_resp.status_code, 200)
        html = page_resp.get_data(as_text=True)
        self.assertIn('name="action" value="login"', html)
        self.assertEqual(page_resp.headers.get('Cache-Control'), 'no-store')
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

        # CSRF 불일치 거부
        bad_csrf = self.client.post('/auth/mcp/authorize', data=dict(params, csrf_token='wrong', action='login',
                                                                     login_id='fixture-3', password='pw-admin-3'))
        self.assertEqual(bad_csrf.status_code, 403)

        # 비허용 계정(user 2) 및 잘못된 비밀번호 거부 (동일한 일반 오류 메시지)
        for lid, pw in (('fixture-2', 'pw-user-2'), ('fixture-3', 'wrong-pw'), ('nobody', 'pw')):
            fail = self.client.post('/auth/mcp/authorize', data=dict(params, csrf_token=csrf, action='login',
                                                                     login_id=lid, password=pw))
            self.assertEqual(fail.status_code, 401, lid)
            self.assertIn('아이디 또는 비밀번호가 올바르지 않거나 MCP 접근 권한이 없습니다.', fail.get_data(as_text=True))

        # B1 직접 로그인 성공 (SessionToken=NULL 인 계정 3도 가능, mgmt 세션 생성/변경 없음)
        ok_direct = self.client.post('/auth/mcp/authorize', data=dict(params, csrf_token=csrf, action='login',
                                                                      login_id='fixture-3', password='pw-admin-3'))
        self.assertEqual(ok_direct.status_code, 302)
        code = parse_qs(urlsplit(ok_direct.headers['Location']).query)['code'][0]
        token_resp = self.exchange(code, verifier)
        self.assertEqual(token_resp.status_code, 200)
        body = token_resp.get_json()
        self.assertEqual(body['sub'], 'eqmgmt-user:3')
        self.assertEqual(body['login_id'], 'fixture-3')
        self.assertIsNone(body['sid'])
        self.assertFalse(body['is_super_admin'])
        with self.client.session_transaction() as current:
            self.assertNotIn('user', current)  # mgmt 브라우저 세션이 생기지 않음

        # 3. mgmt 로그인 상태(계정 1)에서 prompt=select_account → B2(계정 확인 화면) 표시
        self.login(1)
        with closing(self.connect()) as db:
            orig_token_1 = db.execute("SELECT SessionToken FROM users WHERE UserId=1").fetchone()['SessionToken']
        verifier2, challenge2 = pkce()
        b2_resp, params2 = self.authorize(challenge2, prompt='select_account')
        self.assertEqual(b2_resp.status_code, 200)
        b2_html = b2_resp.get_data(as_text=True)
        self.assertIn('name="action" value="continue"', b2_html)
        self.assertIn('fixture-1 계정으로 MCP Hub 계속하기', b2_html)
        self.assertIn('prompt=login', b2_html)
        csrf2 = re.search(r'name="csrf_token" value="([^"]+)"', b2_html).group(1)

        # B2 계속하기 제출 → 기존 mgmt 세션(sid 포함)으로 코드 발급·교환
        cont_resp = self.client.post('/auth/mcp/authorize', data=dict(params2, csrf_token=csrf2, action='continue'))
        self.assertEqual(cont_resp.status_code, 302)
        code2 = parse_qs(urlsplit(cont_resp.headers['Location']).query)['code'][0]
        token2 = self.exchange(code2, verifier2).get_json()
        self.assertEqual(token2['sub'], 'eqmgmt-user:1')
        self.assertTrue(token2['is_super_admin'])
        self.assertIsInstance(token2['sid'], str)

        # 4. B2 → "다른 계정으로 로그인"(prompt=login)으로 계정 3 로그인 시 기존 mgmt 세션(계정 1)은 그대로 유지
        verifier3, challenge3 = pkce()
        b1_switch, params3 = self.authorize(challenge3, prompt='login')
        self.assertEqual(b1_switch.status_code, 200)
        b1_html = b1_switch.get_data(as_text=True)
        self.assertIn('name="action" value="login"', b1_html)
        self.assertIn('fixture-1 계정으로 계속하기로 돌아가기', b1_html)
        csrf3 = re.search(r'name="csrf_token" value="([^"]+)"', b1_html).group(1)
        sw_resp = self.client.post('/auth/mcp/authorize', data=dict(params3, csrf_token=csrf3, action='login',
                                                                    login_id='fixture-3', password='pw-admin-3'))
        self.assertEqual(sw_resp.status_code, 302)
        code3 = parse_qs(urlsplit(sw_resp.headers['Location']).query)['code'][0]
        token3 = self.exchange(code3, verifier3).get_json()
        self.assertEqual(token3['sub'], 'eqmgmt-user:3')
        self.assertIsNone(token3['sid'])
        # 기존 mgmt 세션(계정 1) 및 DB SessionToken 모두 변경 없음
        with self.client.session_transaction() as current:
            self.assertEqual(current['user']['UserId'], 1)
        with closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT SessionToken FROM users WHERE UserId=1").fetchone()['SessionToken'], orig_token_1)
            self.assertIsNone(db.execute("SELECT SessionToken FROM users WHERE UserId=3").fetchone()['SessionToken'])

        # 5. B1 코드 발급 후 비밀번호가 변경되면 코드 교환 거부
        verifier4, challenge4 = pkce()
        _, params4 = self.authorize(challenge4, prompt='login')
        sw_resp4 = self.client.post('/auth/mcp/authorize', data=dict(params4, csrf_token=csrf3, action='login',
                                                                     login_id='fixture-3', password='pw-admin-3'))
        code4 = parse_qs(urlsplit(sw_resp4.headers['Location']).query)['code'][0]
        with closing(self.connect()) as db, db:
            db.execute("UPDATE users SET Password=? WHERE UserId=3", (generate_password_hash('pw-admin-3-changed'),))
        self.assertEqual(self.exchange(code4, verifier4).status_code, 400)
