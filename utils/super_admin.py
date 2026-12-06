"""최고 권한 관리자(Super Admin) 판정과 관리자 계정 보호 정책.

[역할]
- MCP_OWNER_USER_ID / MCP_OWNER_LOGIN_ID 로 지정된 1개 계정을 최고 권한 관리자로 본다.
- 판정은 세션 값이 아니라 DB 를 다시 읽어 한다(UserId·LoginId 일치, Role='admin', 활성, SessionToken 일치).
- 관리자 계정을 대상으로 하는 작업(승격·강등, 정지, 초기화, 삭제, 강제 로그아웃)과
  시스템 전체 작업(메뉴 권한, DB 복원)을 최고 권한 관리자에게만 허용하고, 최고 권한 관리자 계정 자체는
  강등·정지·삭제하지 못하게 한다.
[호환]
- 최고 권한 관리자가 설정되지 않은 배포(.env 에 두 키가 없음)는 기존 동작(모든 관리자 허용)을 유지한다.
"""
import hmac
import os

USERS_COLUMN = 'McpEnabled'


def identity(config):
    """[반환] (최고 권한 관리자 UserId, LoginId). 설정이 없거나 잘못되면 (None, '')."""
    def get(key):
        return str(config.get(key, os.environ.get(key, '')) or '').strip()
    try:
        user_id = int(get('MCP_OWNER_USER_ID'))
    except ValueError:
        return None, ''
    login = get('MCP_OWNER_LOGIN_ID')
    return (user_id, login) if user_id > 0 and login else (None, '')


def configured(config):
    return identity(config)[0] is not None


def _active(row):
    return (row is not None and row['Role'] == 'admin' and (row['IsDeleted'] or 'N') == 'N'
            and (row['IsDeactivated'] or 'N') == 'N')


def is_super_admin(connection, config, user_id, session_token):
    """[역할] 현재 요청자가 최고 권한 관리자인지 DB 로 다시 확인한다."""
    owner_id, owner_login = identity(config)
    if owner_id is None or not session_token or str(user_id) != str(owner_id):
        return False
    row = connection.execute('SELECT LoginId, Role, IsDeleted, IsDeactivated, SessionToken FROM users WHERE UserId=?',
                             (owner_id,)).fetchone()
    return bool(_active(row) and row['LoginId'] == owner_login
                and hmac.compare_digest(str(row['SessionToken'] or ''), str(session_token)))


def normalized_ids(values):
    """[역할] 요청 본문의 사용자 ID 목록을 양의 정수 집합으로 정리한다(잘못된 값은 버림)."""
    result = set()
    for value in values or ():
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            result.add(number)
    return result


def admin_ids(connection, ids):
    """[반환] 주어진 ID 중 Role='admin' 인 계정 ID 집합."""
    ids = sorted(normalized_ids(ids))
    if not ids:
        return set()
    marks = ','.join('?' * len(ids))
    return {r[0] for r in connection.execute(f"SELECT UserId FROM users WHERE Role='admin' AND UserId IN ({marks})", ids)}


def denial(connection, config, actor_id, actor_token, target_ids=(), *, super_only=False, protect_super=False):
    """[역할] 정책 위반이면 거부 사유 문자열, 허용이면 None 을 돌려준다.
    [인자] super_only: 시스템 전체 작업. protect_super: 대상이 최고 권한 관리자면 누구도 실행할 수 없는 작업(강등·정지·삭제).
    """
    owner_id, _ = identity(config)
    if owner_id is None:
        return None  # 최고 권한 관리자가 설정되지 않은 배포는 기존 동작 유지
    targets = normalized_ids(target_ids)
    if protect_super and owner_id in targets:
        return '최고 권한 관리자 계정은 강등·정지·삭제할 수 없습니다.'
    if is_super_admin(connection, config, actor_id, actor_token):
        return None
    if super_only:
        return '최고 권한 관리자만 할 수 있는 작업입니다.'
    if admin_ids(connection, targets):
        return '관리자 계정은 최고 권한 관리자만 변경할 수 있습니다.'
    return None


def ensure_mcp_column(connection):
    """[역할] users.McpEnabled(계정별 MCP 사용 허용, 기본 0) 컬럼을 무중단으로 추가한다. 이미 있으면 아무것도 하지 않는다."""
    columns = {r[1] for r in connection.execute('PRAGMA table_info(users)')}
    if columns and USERS_COLUMN not in columns:
        connection.execute(f'ALTER TABLE users ADD COLUMN {USERS_COLUMN} INTEGER NOT NULL DEFAULT 0')
        return True
    return False
