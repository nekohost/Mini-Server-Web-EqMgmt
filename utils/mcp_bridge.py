"""MCP 허브 연동 브리지 (장비관리 측).

[역할]
- 장비관리 계정(소유자 1명)으로 MCP 허브 로그인을 위임하는 최소 OAuth 형태의 브리지
  (GET /auth/mcp/authorize, POST /auth/mcp/token).
- 소유자 전용 포털 메뉴(/mcp/dashboard → 허브 대시보드)와 MCP 로그 조회·정리 화면
  (/admin/mcp/logs, /api/admin/mcp/audit/*).
[의존성]
- app.py 의 get_db_connection, login_required, csrf_required, log_audit (install 시 전달).
- 설정(.env 또는 app.config): MCP_BRIDGE_ENABLED, MCP_OWNER_USER_ID, MCP_OWNER_LOGIN_ID,
  MCP_BRIDGE_CLIENT_ID, MCP_BRIDGE_CLIENT_SECRET, MCP_BRIDGE_REDIRECT_URI, MCP_HUB_URL,
  MCP_HUB_INTERNAL_URL, MCP_AUDIT_TOKEN, MCP_SESSION_REVOKE_TOKEN(세션 폐기 전용).
- 세션 동기화: 코드 교환 응답의 sid(SessionToken 의 HMAC) 와 revoke_hub_sessions() 의 Back-Channel 로그아웃.
[경계·영향]
- 장비관리 SECRET_KEY·DB·세션 쿠키를 허브와 공유하지 않는다. 허브에는 1회용 코드 교환 결과
  (소유자 식별값)만 준다. 업무 DB에는 쓰지 않는다(코드는 프로세스 메모리에만 보관).
- 브리지가 꺼져 있거나 소유자가 아니면 모든 경로가 일반 404로 응답한다.
- 허브 로그 API 장애는 이 화면의 "수집 불가" 표시로만 끝나며 장비관리의 다른 기능에 전파되지 않는다.
"""
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import threading
import time
import uuid
from urllib.parse import urlencode, urlsplit, parse_qsl, unquote

from flask import abort, after_this_request, g, jsonify, make_response, redirect, render_template, request, session

CODE_TTL = 60                 # 1회용 코드 유효 시간(초)
RESUME_TTL = 600              # 로그인 전 인가 요청 보관 시간(초). 새 PC 로그인·비밀번호 확인 시간을 고려
RESUME_EXPIRED_COOKIE = 'mcp_authorize_resume_issued'  # 복귀 요청이 있었다는 표시만(값 없음). 만료 안내용
RESUME_NOTICE_TTL = 3600      # 만료 안내 표시 보관 시간(초)
REVOKE_TIMEOUT = 2           # 허브 세션 폐기 호출 연결·읽기 timeout(초)
RESUME_COOKIE = 'mcp_authorize_resume'
TOKEN_RATE = (30, 60)         # 코드 교환: IP당 60초에 30회
HUB_CONNECT_TIMEOUT, HUB_READ_TIMEOUT = 2, 5
_STATE = re.compile(r'^[A-Za-z0-9._~-]{43,256}$')        # 32바이트 이상 무작위값의 base64url 표현
_CHALLENGE = re.compile(r'^[A-Za-z0-9_-]{43}$')          # S256 결과(32바이트)의 base64url, 패딩 없음
_VERIFIER = re.compile(r'^[A-Za-z0-9._~-]{43,128}$')     # RFC 7636 code_verifier
_KINDS = {'tool_call', 'oauth', 'device'}


def _truthy(value):
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on')


class BridgeConfig:
    """[역할] 요청마다 app.config → 환경변수 순서로 설정을 읽는다. 값이 없으면 기능을 끈다."""

    def __init__(self, app):
        get = lambda key, default='': app.config.get(key, os.environ.get(key, default))
        try:
            owner_id = int(str(get('MCP_OWNER_USER_ID')).strip())
        except ValueError:
            owner_id = None
        self.owner_id = owner_id if owner_id and owner_id > 0 else None
        self.owner_login = str(get('MCP_OWNER_LOGIN_ID')).strip()
        self.enabled = _truthy(get('MCP_BRIDGE_ENABLED')) and self.owner_id is not None and bool(self.owner_login)
        self.client_id = str(get('MCP_BRIDGE_CLIENT_ID', 'mcp-hub')).strip()
        self.client_secret = str(get('MCP_BRIDGE_CLIENT_SECRET')).strip()
        self.redirect_uri = str(get('MCP_BRIDGE_REDIRECT_URI', 'https://mcp.nekohost.org/auth/eqmgmt/callback')).strip()
        self.hub_url = str(get('MCP_HUB_URL', 'https://mcp.nekohost.org/dashboard')).strip()
        self.hub_internal_url = str(get('MCP_HUB_INTERNAL_URL')).strip().rstrip('/')
        self.audit_token = str(get('MCP_AUDIT_TOKEN')).strip()
        self.revoke_token = str(get('MCP_SESSION_REVOKE_TOKEN')).strip()  # 세션 폐기 전용(감사 토큰과 분리)


def _b64url_sha256(text):
    return base64.urlsafe_b64encode(hashlib.sha256(text.encode('ascii')).digest()).rstrip(b'=').decode('ascii')


def install_mcp_bridge(app, deps):
    """[역할] 브리지·메뉴·로그 화면 경로를 등록하고 app.extensions['mcp_bridge'] 에 연결 함수를 둔다.
    [의존성] deps: app.py globals() — get_db_connection, login_required, csrf_required, log_audit.
    [영향] 기존 경로·세션·DB 스키마를 바꾸지 않는다. 메뉴 추가와 포털 복귀는 app.py 의 연결 지점에서만 호출된다.
    """
    get_db_connection = deps['get_db_connection']
    login_required = deps['login_required']
    csrf_required = deps['csrf_required']
    log_audit = deps['log_audit']
    codes, rate = {}, {}
    lock = threading.Lock()

    def config():
        return BridgeConfig(app)

    def owner_row(cfg):
        """[역할] 현재 세션이 활성 소유자 세션인지 DB에서 다시 확인한다(이름 문자열이 아닌 UserId 고정)."""
        user, token = session.get('user') or {}, session.get('session_token')
        if not cfg.enabled or not token or str(user.get('UserId')) != str(cfg.owner_id):
            return None
        conn = get_db_connection()
        try:
            row = conn.execute("SELECT UserId, LoginId, Role, IsDeleted, IsDeactivated, SessionToken FROM users WHERE UserId=?",
                               (cfg.owner_id,)).fetchone()
        finally:
            conn.close()
        if (not row or not hmac.compare_digest(str(row['SessionToken'] or ''), str(token)) or row['LoginId'] != cfg.owner_login
                or row['Role'] != 'admin' or row['IsDeleted'] != 'N' or row['IsDeactivated'] != 'N'):
            return None
        return row

    def owner_active(cfg):
        """[역할] 코드 교환 시점에 세션 없이 소유자 계정 상태를 다시 확인한다."""
        conn = get_db_connection()
        try:
            row = conn.execute("SELECT UserId, LoginId, Role, IsDeleted, IsDeactivated, SessionToken FROM users WHERE UserId=?",
                               (cfg.owner_id,)).fetchone()
        finally:
            conn.close()
        ok = row and row['LoginId'] == cfg.owner_login and row['Role'] == 'admin' and row['IsDeleted'] == 'N' and row['IsDeactivated'] == 'N'
        return row if ok else None

    def session_sid(session_token, cfg=None):
        """[역할] mgmt 세션 식별값(sid)을 만든다. SessionToken 원문 대신 브리지 비밀 키의 HMAC-SHA256 hex 만 허브에 준다.
        [반환] 토큰이나 키가 없으면 None.
        """
        cfg = cfg or config()
        if not session_token or not cfg.client_secret:
            return None
        return hmac.new(cfg.client_secret.encode('utf-8'), str(session_token).encode('utf-8'), hashlib.sha256).hexdigest()

    def revoke_hub_sessions(user_id, sid=None):
        """[역할] 소유자 mgmt 세션이 끝나거나 바뀌면 허브 로컬 API 로 허브 세션 폐기를 요청한다(Back-Channel 로그아웃).
        [의존성] MCP_HUB_INTERNAL_URL, MCP_SESSION_REVOKE_TOKEN, MCP_OWNER_USER_ID. sid=None 이면 그 사용자의 모든 허브 세션.
        [영향] 2초 timeout. 실패해도 예외를 던지지 않고 경고만 남겨 로그아웃 등 mgmt 본래 동작을 막지 않는다.
        [반환] 허브가 2xx 로 응답하면 True, 대상이 아니거나 실패하면 False.
        """
        try:
            cfg = config()
            uid = int(user_id)
            if (cfg.owner_id is None or uid != cfg.owner_id or not cfg.hub_internal_url or not cfg.revoke_token
                    or (sid is not None and not isinstance(sid, str))):
                return False
            result = hub_call(cfg, 'POST', '/api/v1/session/revoke', body={'user_id': uid, 'sid': sid},
                              token=cfg.revoke_token, timeout=REVOKE_TIMEOUT, expect_json=False)
            if not result[0]:
                app.logger.warning('MCP hub session revoke failed: reason=%s status=%s', result[1], result[2])
                return False
            return True
        except Exception as error:  # 장애 비전파: 어떤 오류도 호출자에게 올리지 않는다.
            app.logger.warning('MCP hub session revoke skipped: %s', type(error).__name__)
            return False

    def clear_resume(response):
        """[역할] 로그인 복귀 쿠키와 만료 안내 표시를 함께 지운다."""
        response.delete_cookie(RESUME_COOKIE, path='/')
        response.delete_cookie(RESUME_EXPIRED_COOKIE, path='/')
        return response

    def authorize_params(cfg, args):
        """[역할] 인가 요청 파라미터를 고정 설정과 대조한다. 실패 시 None (리디렉션하지 않음)."""
        keys = ('client_id', 'redirect_uri', 'state', 'code_challenge', 'code_challenge_method')
        values = {key: args.get(key, '') for key in keys}
        if (not hmac.compare_digest(values['client_id'], cfg.client_id) or values['redirect_uri'] != cfg.redirect_uri
                or not _STATE.match(values['state']) or not _CHALLENGE.match(values['code_challenge'])
                or values['code_challenge_method'] != 'S256'):
            return None
        return values

    def purge_codes(now):
        for key in [key for key, item in codes.items() if item['exp'] <= now]:
            codes.pop(key, None)

    @app.get('/auth/mcp/authorize')
    def mcp_authorize():
        """[역할] 소유자 로그인을 확인하고 60초 1회용 코드를 붙여 허브 콜백으로 보낸다.
        [영향] 비활성·비소유자는 404. 미로그인은 요청을 짧은 쿠키에 보관하고 로그인으로 보낸다(로그인 시 세션이 비워지므로).
        """
        cfg = config()
        if not cfg.enabled:
            abort(404)
        params = authorize_params(cfg, request.args)
        if params is None:
            return make_response('잘못된 인가 요청입니다.', 400)
        if not (session.get('user') or {}).get('UserId') or not session.get('session_token'):
            response = redirect('/login')
            secure = app.config.get('SESSION_COOKIE_SECURE', True)
            response.set_cookie(RESUME_COOKIE, urlencode(params), max_age=RESUME_TTL, path='/', httponly=True,
                                secure=secure, samesite='Lax')
            # 복귀 요청이 만료돼 포털에 남았을 때 안내하기 위한 표시(인가 값은 담지 않는다).
            response.set_cookie(RESUME_EXPIRED_COOKIE, '1', max_age=RESUME_NOTICE_TTL, path='/', httponly=True,
                                secure=secure, samesite='Lax')
            return response
        row = owner_row(cfg)
        if row is None:
            abort(404)
        now = time.time()
        code = secrets.token_urlsafe(32)
        with lock:
            purge_codes(now)
            if len(codes) >= 64:  # 단일 소유자에게 동시 대기 코드가 많을 이유가 없다.
                return make_response('잠시 후 다시 시도해 주세요.', 429)
            codes[code] = {'exp': now + CODE_TTL, 'client_id': cfg.client_id, 'redirect_uri': cfg.redirect_uri,
                           'challenge': params['code_challenge'], 'user_id': row['UserId'], 'login_id': row['LoginId'],
                           'auth_time': int(now), 'sid': session_sid(row['SessionToken'], cfg)}
        log_audit(row['UserId'], row['LoginId'], 'MCP_AUTHORIZE_CODE_ISSUED', 'users', row['UserId'], None, {'ClientId': cfg.client_id})
        response = redirect(cfg.redirect_uri + '?' + urlencode({'code': code, 'state': params['state']}))
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        clear_resume(response)
        return response

    def token_error(error, status=400):
        response = jsonify(error=error)
        response.status_code = status
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Pragma'] = 'no-cache'
        if status == 401:
            response.headers['WWW-Authenticate'] = 'Basic realm="mcp-bridge"'
        return response

    def basic_client():
        header = request.headers.get('Authorization', '')
        if not header.startswith('Basic '):
            return None, None
        try:
            raw = base64.b64decode(header[6:].strip(), validate=True).decode('utf-8')
        except (ValueError, UnicodeDecodeError):
            return None, None
        client_id, sep, secret = raw.partition(':')
        return (unquote(client_id), unquote(secret)) if sep else (None, None)

    @app.post('/auth/mcp/token')
    def mcp_token():
        """[역할] 허브 서버가 1회용 코드를 소유자 식별값으로 교환한다(쿠키 미사용 → CSRF 대상 아님).
        [영향] 코드는 성공·실패와 무관하게 한 번 조회되면 폐기된다. 응답에 비밀·주소는 없다.
        """
        cfg = config()
        if not cfg.enabled:
            abort(404)
        now, ip = time.time(), request.remote_addr or ''
        with lock:
            window = [t for t in rate.get(ip, []) if t > now - TOKEN_RATE[1]]
            window.append(now)
            rate[ip] = window
            if len(rate) > 1024:
                rate.clear()
        if len(window) > TOKEN_RATE[0]:
            return token_error('slow_down', 429)
        client_id, secret = basic_client()
        if (not cfg.client_secret or client_id is None or not hmac.compare_digest(client_id, cfg.client_id)
                or not hmac.compare_digest(secret, cfg.client_secret)):
            log_audit(None, None, 'MCP_TOKEN_FAILED', 'users', None, None, {'reason': 'invalid_client'})
            return token_error('invalid_client', 401)
        form = request.form
        if form.get('grant_type') != 'authorization_code':
            return token_error('unsupported_grant_type')
        code, verifier = form.get('code', ''), form.get('code_verifier', '')
        with lock:
            purge_codes(now)
            item = codes.pop(code, None)
        if (item is None or item['client_id'] != client_id or form.get('redirect_uri') != item['redirect_uri']
                or not _VERIFIER.match(verifier) or not hmac.compare_digest(_b64url_sha256(verifier), item['challenge'])):
            log_audit(None, None, 'MCP_TOKEN_FAILED', 'users', None, None, {'reason': 'invalid_grant'})
            return token_error('invalid_grant')
        row = owner_active(cfg)
        if row is None or row['UserId'] != item['user_id']:
            log_audit(None, None, 'MCP_TOKEN_FAILED', 'users', item['user_id'], None, {'reason': 'owner_inactive'})
            return token_error('invalid_grant')
        sid = session_sid(row['SessionToken'], cfg)
        if not sid or not item.get('sid') or not hmac.compare_digest(sid, item['sid']):
            # 코드 발급 뒤 60초 안에 로그아웃·재로그인 등으로 mgmt 세션이 바뀌면 교환하지 않는다.
            log_audit(None, None, 'MCP_TOKEN_FAILED', 'users', item['user_id'], None, {'reason': 'session_changed'})
            return token_error('invalid_grant')
        log_audit(row['UserId'], row['LoginId'], 'MCP_TOKEN_EXCHANGED', 'users', row['UserId'], None, {'ClientId': client_id})
        response = jsonify(sub='eqmgmt-user:%d' % row['UserId'], user_id=row['UserId'], login_id=row['LoginId'],
                           auth_time=item['auth_time'], amr=['pwd'], sid=sid)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Pragma'] = 'no-cache'
        return response

    def resume_authorize():
        """[역할] 로그인 직후 /portal 에서 보관한 인가 요청을 이어 간다. app.py portal_page 에서 호출한다.
        [반환] 이어 갈 응답 또는 None. 쿠키는 어느 경우든 지운다.
        """
        raw, issued = request.cookies.get(RESUME_COOKIE), request.cookies.get(RESUME_EXPIRED_COOKIE)
        if not raw and not issued:
            return None
        cfg = config()
        owner = owner_row(cfg) is not None
        params = authorize_params(cfg, dict(parse_qsl(raw))) if raw and cfg.enabled else None
        if owner and params:
            return clear_resume(redirect('/auth/mcp/authorize?' + urlencode(params)))
        if owner:
            g.mcp_resume_expired = True  # 소유자가 복귀 요청을 놓친 경우에만 포털 상단 안내(비소유자에게는 허브를 노출하지 않음)
        after_this_request(clear_resume)  # 비소유자·만료·무효 요청은 이 포털 응답에서 즉시 지운다.
        return None

    def owner_menus(kind, parent=None):
        """[역할] 소유자 세션일 때만 메뉴 카드 1개를 추가로 돌려준다(menus 테이블은 건드리지 않음)."""
        cfg = config()
        if owner_row(cfg) is None:
            return []
        if kind == 'portal':
            return [{'MenuCode': 'mcp_hub', 'MenuName': 'MCP 허브', 'Url': '/mcp/dashboard', 'ParentMenuCode': None,
                     'Description': '원격 MCP 허브 대시보드로 이동합니다.'}]
        if kind == 'children' and parent == 'admin_center':
            return [{'MenuCode': 'mcp_logs', 'MenuName': 'MCP 로그', 'Url': '/admin/mcp/logs', 'ParentMenuCode': 'admin_center',
                     'Description': 'MCP 허브 호출 기록을 조회하고 정리합니다.'}]
        return []

    @app.get('/mcp/dashboard')
    @login_required
    def mcp_dashboard():
        """[역할] 소유자만 허브 대시보드로 보낸다. 허브 주소는 서버 설정에만 있다."""
        cfg = config()
        if owner_row(cfg) is None or not cfg.hub_url.startswith('https://'):
            abort(404)
        return redirect(cfg.hub_url)

    @app.get('/admin/mcp/logs')
    @login_required
    def mcp_logs_page():
        """[역할] 소유자 전용 MCP 로그 조회·정리 화면."""
        if owner_row(config()) is None:
            abort(404)
        # csrf_token 은 app.py 의 기존 context processor 가 세션 토큰으로 주입한다.
        return render_template('mcp_logs.html', user=session['user'])

    def hub_call(cfg, method, path, query=None, body=None, token=None, timeout=None, expect_json=True):
        """[역할] 허브 내부 API 를 짧은 timeout 으로 호출한다. 기본은 로그 API(감사 토큰), 세션 폐기는 전용 토큰을 넘긴다.
        [반환] (True, dict) 또는 (False, reason, status). expect_json=False 이면 2xx 만으로 (True, {}).
               예외를 밖으로 던지지 않는다(장애 비전파).
        """
        token = cfg.audit_token if token is None else token
        if not cfg.hub_internal_url or not token:
            return False, 'config', None
        parts = urlsplit(cfg.hub_internal_url)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
            return False, 'config', None
        conn_class = http.client.HTTPSConnection if parts.scheme == 'https' else http.client.HTTPConnection
        target = (parts.path or '') + path + ('?' + urlencode(query) if query else '')
        payload = json.dumps(body).encode('utf-8') if body is not None else None
        conn = conn_class(parts.hostname, parts.port, timeout=timeout or HUB_CONNECT_TIMEOUT)
        try:
            try:
                conn.connect()
            except (OSError, http.client.HTTPException):
                return False, 'connect', None
            conn.sock.settimeout(timeout or HUB_READ_TIMEOUT)
            headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}
            if payload is not None:
                headers['Content-Type'] = 'application/json'
            conn.request(method, target, body=payload, headers=headers)
            response = conn.getresponse()
            data = response.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024:
                return False, 'format', response.status
            if not 200 <= response.status < 300:
                return False, 'status', response.status
            if not expect_json:
                return True, {}
            value = json.loads(data.decode('utf-8'))
            return (True, value) if isinstance(value, dict) else (False, 'format', response.status)
        except (TimeoutError, OSError):
            return False, 'timeout', None
        except (http.client.HTTPException, ValueError, UnicodeDecodeError):
            return False, 'format', None
        finally:
            conn.close()

    def hub_response(result):
        if result[0]:
            return jsonify(success=True, available=True, data=result[1])
        reason, status = result[1], result[2]
        return jsonify(success=False, available=False, reason=reason, hub_status=status, message='수집 불가'), 502

    def owner_or_404():
        cfg = config()
        if owner_row(cfg) is None:
            abort(404)
        return cfg

    def bounded_int(name, low, high):
        value = request.args.get(name)
        if value is None or value == '':
            return None
        if not re.fullmatch(r'\d{1,12}', value) or not low <= int(value) <= high:
            abort(400)
        return int(value)

    @app.get('/api/admin/mcp/audit/events')
    @login_required
    def mcp_audit_events():
        """[역할] 허브 로그 목록(커서 페이징)을 그대로 중계한다. 허용한 파라미터만 전달한다."""
        cfg = owner_or_404()
        query = {'limit': bounded_int('limit', 1, 200) or 50}
        for key in ('from', 'to'):
            value = bounded_int(key, 0, 10 ** 11)
            if value is not None:
                query[key] = value
        cursor, device, kind = request.args.get('cursor', ''), request.args.get('device', ''), request.args.get('kind', '')
        if len(cursor) > 512 or len(device) > 128 or (kind and kind not in _KINDS):
            abort(400)
        query.update({k: v for k, v in (('cursor', cursor), ('device', device), ('kind', kind)) if v})
        return hub_response(hub_call(cfg, 'GET', '/api/v1/audit/events', query))

    @app.get('/api/admin/mcp/audit/summary')
    @login_required
    def mcp_audit_summary():
        cfg = owner_or_404()
        return hub_response(hub_call(cfg, 'GET', '/api/v1/audit/summary'))

    @app.get('/api/admin/mcp/audit/ips')
    @login_required
    def mcp_audit_ips():
        cfg = owner_or_404()
        since = bounded_int('since', 0, 10 ** 11)
        return hub_response(hub_call(cfg, 'GET', '/api/v1/audit/ips', {'since': since} if since is not None else None))

    @app.post('/api/admin/mcp/audit/purge')
    @login_required
    @csrf_required
    def mcp_audit_purge():
        """[역할] 확인을 거친 정리 요청을 허브에 한 번 전달한다. request_id 로 멱등성을 보장한다(자동 재전송 없음)."""
        cfg = owner_or_404()
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data) - {'request_id', 'before', 'all'}:
            return jsonify(success=False, message='정리 요청 형식을 확인해 주세요.'), 400
        try:
            request_id = str(uuid.UUID(str(data.get('request_id'))))
        except ValueError:
            return jsonify(success=False, message='정리 요청 형식을 확인해 주세요.'), 400
        everything, before = data.get('all'), data.get('before')
        if type(everything) is not bool or not ((everything and before is None) or
                                                 (not everything and type(before) is int and 0 < before < 10 ** 11)):
            return jsonify(success=False, message='정리 범위를 확인해 주세요.'), 400
        row = owner_row(cfg)
        log_audit(row['UserId'], row['LoginId'], 'MCP_AUDIT_PURGE_REQUESTED', 'mcp_audit', None, None,
                  {'RequestId': request_id, 'All': everything, 'Before': before})
        return hub_response(hub_call(cfg, 'POST', '/api/v1/audit/purge', body={'request_id': request_id, 'before': before, 'all': everything}))

    @app.context_processor
    def mcp_resume_notice():
        """[역할] 포털 템플릿에 '허브 로그인 요청 만료' 안내 여부만 넘긴다(resume_authorize 가 소유자일 때만 설정)."""
        return {'mcp_resume_expired': bool(g.get('mcp_resume_expired'))}

    app.extensions['mcp_bridge'] = {'menus': owner_menus, 'resume': resume_authorize, 'config': config,
                                    'session_sid': session_sid, 'revoke_hub_sessions': revoke_hub_sessions,
                                    'owner_id': lambda: config().owner_id}
    return app.extensions['mcp_bridge']
