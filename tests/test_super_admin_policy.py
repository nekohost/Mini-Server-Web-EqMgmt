"""[역할] 최고 권한 관리자(MCP_OWNER_*) 정책과 계정별 MCP 허용 토글을 검증한다.
[구성]
- SuperAdminUnitTests: utils.super_admin 판정 로직(합성 SQLite, 어느 OS 에서나 실행).
- SuperAdminHttpTests: 실제 app.py 를 격리 DB 로 띄운 Linux fixture(test_access_log_separation.fixture_app)로
  사용자 관리 라우트의 일반 관리자 차단·최고 권한자 자기 보호·MCP 토글·백채널 폐기 호출을 확인한다.
[영향] 운영 DB·허브·네트워크를 쓰지 않는다. 허브 폐기 함수는 Mock 으로 바꿔 호출 인자만 본다.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils import super_admin

CONFIG = {'MCP_OWNER_USER_ID': '41201', 'MCP_OWNER_LOGIN_ID': 'access-user-41201'}


class SuperAdminUnitTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE users(UserId INTEGER PRIMARY KEY, LoginId, Role, IsDeleted, IsDeactivated, SessionToken)")
        self.db.executemany('INSERT INTO users VALUES (?,?,?,?,?,?)', [
            (41201, 'access-user-41201', 'admin', 'N', 'N', 'session-41201'),
            (41203, 'access-user-41203', 'admin', 'N', 'N', 'session-41203'),
            (41204, 'access-user-41204', 'user', 'N', 'N', 'session-41204')])

    def test_identity_requires_both_keys(self):
        self.assertEqual(super_admin.identity(CONFIG), (41201, 'access-user-41201'))
        for broken in ({}, {'MCP_OWNER_USER_ID': '41201'}, {'MCP_OWNER_USER_ID': 'x', 'MCP_OWNER_LOGIN_ID': 'a'},
                       {'MCP_OWNER_USER_ID': '0', 'MCP_OWNER_LOGIN_ID': 'a'}):
            with patch.dict('os.environ', {}, clear=True):
                self.assertEqual(super_admin.identity(broken), (None, ''), broken)

    def test_is_super_admin_rechecks_database(self):
        self.assertTrue(super_admin.is_super_admin(self.db, CONFIG, 41201, 'session-41201'))
        self.assertFalse(super_admin.is_super_admin(self.db, CONFIG, 41201, 'stale'))
        self.assertFalse(super_admin.is_super_admin(self.db, CONFIG, 41203, 'session-41203'))
        for change in ("Role='user'", "IsDeactivated='Y'", "IsDeleted='Y'", "LoginId='renamed'"):
            self.db.execute('SAVEPOINT s')
            self.db.execute('UPDATE users SET %s WHERE UserId=41201' % change)
            self.assertFalse(super_admin.is_super_admin(self.db, CONFIG, 41201, 'session-41201'), change)
            self.db.execute('ROLLBACK TO s')

    def test_denial_matrix(self):
        deny = lambda actor, token, targets=(), **kw: super_admin.denial(self.db, CONFIG, actor, token, targets, **kw)
        self.assertIsNone(deny(41203, 'session-41203', [41204]))            # 일반 관리자 → 일반 사용자
        self.assertIsNotNone(deny(41203, 'session-41203', [41204, 41201]))  # 관리자 포함
        self.assertIsNotNone(deny(41203, 'session-41203', super_only=True))
        self.assertIsNone(deny(41201, 'session-41201', [41203], super_only=True))
        self.assertIsNotNone(deny(41201, 'session-41201', [41201], protect_super=True))  # 자기 보호
        self.assertIsNone(deny(41201, 'session-41201', ['41203', 'x', None, -1]))
        self.assertIsNone(super_admin.denial(self.db, {}, 41203, 'session-41203', [41201], super_only=True))  # 미설정: 기존 동작

    def test_mcp_column_migration_is_idempotent(self):
        self.assertTrue(super_admin.ensure_mcp_column(self.db))
        self.assertFalse(super_admin.ensure_mcp_column(self.db))
        self.assertEqual({r[0] for r in self.db.execute('SELECT McpEnabled FROM users')}, {0})


@unittest.skipUnless(sys.platform == 'linux', 'The full Flask application runs only in an isolated Linux fixture')
class SuperAdminHttpTests(unittest.TestCase):
    def setUp(self):
        if __package__:
            from .test_access_log_separation import HEADERS, fixture_app
        else:
            from test_access_log_separation import HEADERS, fixture_app
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.module = fixture_app(Path(temp.name))
        self.addCleanup(self.module.on_app_exit)
        self.headers = HEADERS
        # 접근 로그 배경 기록기와 요청 처리가 동시에 쓰므로 test_admin_accounts 와 같이 WAL 을 먼저 켠다.
        with closing(self.db()) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        with closing(self.db()) as db, db:
            for uid, role in ((41203, 'admin'), (41204, 'user')):
                db.execute("""INSERT OR IGNORE INTO users(UserId,LoginId,Password,Role,SessionToken,IsDeleted,IsDeactivated,CreatedAt)
                              VALUES(?,?,?,?,?,'N','N','2026-01-01')""", (uid, f'access-user-{uid}', 'fixture', role, f'session-{uid}'))
        self.module.app.config.update(CONFIG)
        bridge = self.module.app.extensions['mcp_bridge']
        self.revoke, self.revoke_all = Mock(return_value=True), Mock(return_value=True)
        patcher = patch.dict(bridge, {'revoke_hub_sessions': self.revoke, 'revoke_all_hub_sessions': self.revoke_all})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.super = self.client(41201, 'admin')
        self.admin = self.client(41203, 'admin')

    def db(self):
        db = sqlite3.connect(self.module.DATABASE_PATH)
        db.row_factory = sqlite3.Row
        return db

    def client(self, uid, role):
        client = self.module.app.test_client()
        with client.session_transaction() as session:
            session['user'] = {'UserId': uid, 'Role': role, 'LoginId': f'access-user-{uid}', 'NickName': 'fixture'}
            session['session_token'] = f'session-{uid}'
            session['csrf_token'] = self.headers['X-CSRFToken']
        return client

    def user(self, uid):
        with closing(self.db()) as db:
            return db.execute('SELECT Role, IsDeactivated, SessionToken, McpEnabled FROM users WHERE UserId=?', (uid,)).fetchone()

    def test_migration_adds_disabled_mcp_column(self):
        self.assertEqual([self.user(uid)['McpEnabled'] for uid in (41201, 41202, 41203, 41204)], [0, 0, 0, 0])

    def test_regular_admin_cannot_touch_admins_or_system_wide_settings(self):
        a, h = self.admin, self.headers
        denied = [
            a.put('/api/users/41204/role', json={'role': 'admin'}, headers=h),           # 승격
            a.put('/api/users/41201/role', json={'role': 'user'}, headers=h),            # 강등
            a.post('/api/users/41201/toggle_deactivation', json={'deactivate': True}, headers=h),
            a.post('/api/users/deactivate_selected', json={'user_ids': [41204, 41201], 'deactivate': True}, headers=h),
            a.post('/api/users/41201/reset_password', json={'temp_password': 'Fixture9!temporary'}, headers=h),
            a.post('/api/users/delete_selected', json={'user_ids': [41201]}, headers=h),
            a.post('/api/system/force_logout/selected', json={'user_ids': [41201]}, headers=h),
            a.post('/api/permissions', json=[], headers=h),
            a.post('/api/admin/database/restore', json={}, headers=h),
            a.put('/api/users/41203/mcp_access', json={'enabled': True}, headers=h),
            a.post('/api/users/create', json={'LoginId': 'new-admin', 'NickName': '새 관리자', 'Password': 'Fixture9!account',
                                              'Role': 'admin'}, headers=h),
        ]
        for response in denied:
            self.assertEqual(response.status_code, 403, (response.request.path, response.get_json()))
        self.assertEqual((self.user(41201)['Role'], self.user(41201)['IsDeactivated'], self.user(41204)['Role']),
                         ('admin', 'N', 'user'))
        with closing(self.db()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM users WHERE LoginId='new-admin'").fetchone())
        # 일반 사용자 대상 작업과 일반 사용자 생성은 그대로 허용
        self.assertEqual(a.post('/api/users/41204/toggle_deactivation', json={'deactivate': True}, headers=h).status_code, 200)
        self.assertEqual(a.post('/api/users/create', json={'LoginId': 'new-user', 'NickName': '새 사용자',
                                                           'Password': 'Fixture9!account'}, headers=h).status_code, 201)
        # 전체 강제 로그아웃: 일반 관리자는 일반 사용자 세션만 만료, 허브 전체 폐기 없음
        before = {uid: self.user(uid)['SessionToken'] for uid in (41201, 41202, 41203)}
        self.assertEqual(a.post('/api/system/force_logout/all', json={'include_me': True}, headers=h).status_code, 200)
        self.assertEqual([self.user(uid)['SessionToken'] == before[uid] for uid in (41201, 41202, 41203)], [True, False, True])
        self.revoke_all.assert_not_called()
        users = a.get('/api/users').get_json()
        self.assertEqual(users['viewer'], {'is_super_admin': False, 'policy_enabled': True})
        page = a.get('/users_management').get_data(as_text=True)
        self.assertNotIn('<option value="admin">관리자</option>', page)  # 관리자 생성 선택지 숨김

    def test_super_admin_controls_roles_with_self_protection(self):
        s, h = self.super, self.headers
        self.assertEqual(s.put('/api/users/41204/role', json={'role': 'admin'}, headers=h).status_code, 200)
        self.assertEqual(self.user(41204)['Role'], 'admin')
        for response in (s.put('/api/users/41201/role', json={'role': 'user'}, headers=h),
                         s.post('/api/users/41201/toggle_deactivation', json={'deactivate': True}, headers=h),
                         s.post('/api/users/delete_selected', json={'user_ids': [41201]}, headers=h)):
            self.assertEqual(response.status_code, 403, response.request.path)
        self.assertEqual((self.user(41201)['Role'], self.user(41201)['IsDeactivated']), ('admin', 'N'))
        self.assertNotEqual(s.post('/api/admin/database/restore', json={}, headers=h).status_code, 403)
        users = s.get('/api/users').get_json()
        self.assertEqual(users['viewer'], {'is_super_admin': True, 'policy_enabled': True})
        self.assertEqual({u['UserId'] for u in users['data'] if u['IsSuperAdmin']}, {41201})
        self.assertIn('<option value="admin">관리자</option>', s.get('/users_management').get_data(as_text=True))
        self.assertEqual(s.post('/api/users/create', json={'LoginId': 'new-admin', 'NickName': '새 관리자',
                                                           'Password': 'Fixture9!account', 'Role': 'admin'},
                                headers=h).status_code, 201)
        self.assertEqual(s.post('/api/system/force_logout/all', json={'include_me': False}, headers=h).status_code, 200)
        self.revoke_all.assert_called_once_with()

    def test_own_password_change_keeps_ai_connectors_unless_requested(self):
        from werkzeug.security import generate_password_hash
        password = 'Fixture9!current'
        with closing(self.db()) as db, db:
            db.execute('UPDATE users SET Password=? WHERE UserId=41203', (generate_password_hash(password),))

        def change(new, **extra):
            response = self.admin.post('/api/change_password', headers=self.headers,
                                       json=dict({'current_password': password, 'new_password': new}, **extra))
            return response

        self.assertEqual(change('Fixture9!rotated1', revoke_ai_connectors='yes').status_code, 400)  # 불리언만 허용
        self.revoke.assert_not_called()
        response = change('Fixture9!rotated1')  # 기본: 정기 변경 → 브라우저 세션만, AI 커넥터 유지
        self.assertEqual(response.status_code, 200, response.get_json())
        self.revoke.assert_called_once_with(41203, None, revoke_oauth=False, force=False)
        password = 'Fixture9!rotated1'
        self.revoke.reset_mock()
        response = change('Fixture9!rotated2', revoke_ai_connectors=True)  # 탈취 의심: OAuth 까지 폐기
        self.assertEqual(response.status_code, 200, response.get_json())
        self.revoke.assert_called_once_with(41203, None, revoke_oauth=True, force=False)
        # 관리자 초기화는 여전히 OAuth 까지 폐기
        self.revoke.reset_mock()
        self.assertEqual(self.super.post('/api/users/41204/reset_password', json={'temp_password': 'Fixture9!temporary'},
                                         headers=self.headers).status_code, 200)
        self.revoke.assert_called_once_with(41204, None, revoke_oauth=True, force=False)
        page = self.admin.get('/mypage').get_data(as_text=True)
        self.assertIn('id="revoke_ai_connectors"', page)
        self.assertIn('연결된 AI 커넥터도 모두 해제 (탈취가 의심될 때)', page)

    def test_mcp_toggle_and_demotion_revoke_oauth(self):
        s, h = self.super, self.headers
        for uid, status in ((41201, 400), (41204, 400), (999999, 404)):
            self.assertEqual(s.put(f'/api/users/{uid}/mcp_access', json={'enabled': True}, headers=h).status_code, status, uid)
        for bad in ({}, {'enabled': 'true'}, {'enabled': True, 'x': 1}):
            self.assertEqual(s.put('/api/users/41203/mcp_access', json=bad, headers=h).status_code, 400, bad)
        self.assertEqual(s.put('/api/users/41203/mcp_access', json={'enabled': True}, headers=h).get_json(),
                         {'success': True, 'McpEnabled': True})
        self.assertEqual(self.user(41203)['McpEnabled'], 1)
        self.revoke.assert_not_called()
        self.assertEqual(s.put('/api/users/41203/mcp_access', json={'enabled': False}, headers=h).status_code, 200)
        self.assertEqual(self.user(41203)['McpEnabled'], 0)
        self.revoke.assert_called_with(41203, None, revoke_oauth=True, force=True)  # 차단 즉시 OAuth 까지 폐기
        s.put('/api/users/41203/mcp_access', json={'enabled': True}, headers=h)
        self.revoke.reset_mock()
        self.assertEqual(s.put('/api/users/41203/role', json={'role': 'user'}, headers=h).status_code, 200)
        self.assertEqual((self.user(41203)['Role'], self.user(41203)['McpEnabled']), ('user', 0))  # 강등 시 허용도 해제
        self.revoke.assert_called_once_with(41203, None, revoke_oauth=True, force=True)
        with closing(self.db()) as db:
            actions = [r[0] for r in db.execute("SELECT Action FROM audit_logs WHERE Action IN ('UPDATE_MCP_ACCESS','UPDATE_ROLE')")]
        self.assertEqual(actions.count('UPDATE_MCP_ACCESS'), 3)

    def test_unconfigured_deployment_keeps_legacy_admin_behavior(self):
        for key in CONFIG:
            self.module.app.config.pop(key, None)
        with patch.dict('os.environ', {}, clear=False):
            for key in CONFIG:
                __import__('os').environ.pop(key, None)
            self.assertEqual(self.admin.put('/api/users/41204/role', json={'role': 'admin'}, headers=self.headers).status_code, 200)
            self.assertEqual(self.admin.put('/api/users/41204/mcp_access', json={'enabled': True}, headers=self.headers).status_code, 409)
            self.assertEqual(self.admin.get('/api/users').get_json()['viewer'], {'is_super_admin': False, 'policy_enabled': False})


if __name__ == '__main__':
    unittest.main()
