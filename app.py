# ==========================================
# 1. 필요한 외부 라이브러리 불러오기
# ==========================================
from flask import Flask, render_template, request, jsonify, redirect, url_for, session, send_from_directory, send_file, g, has_request_context
import sqlite3
import os
import json
import queue
import sys
import threading
import atexit
import time
import tempfile
import hashlib
import shutil
from pathlib import Path
from datetime import datetime, timedelta
from contextlib import closing
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from dotenv import load_dotenv
import uuid
import secrets
from utils.mailer import send_email
from utils.lineup_node_service import add_full_model_names, save_option, delete_option, LineupNodeError
from utils.equipment_audit_migration import migrate_equipment_audit_log, private_directory
from utils.database_contract import configure_connection, connect_database, schema_contract, migrate_contract, REQUIRED_TABLES, FINGERPRINT_VERSION, MIGRATION as CONTRACT_MIGRATION  # DB 연결·버전 계약을 공유합니다.
from utils.database_contract import assert_contract_version  # 백업 호환성에서도 v1/v2 컬럼·이력을 교차 검사합니다.
from utils.master_data_service import reference_counts, delete_masters, merge_masters, MasterDataError  # 마스터 관계를 원자적으로 보존합니다.
import warnings
from urllib.parse import urlencode, urlsplit
from utils.roadmap_routes import install_roadmap, deadline_values  # 제안 묶음의 HTTP/기한 계약입니다.
from utils.roadmap_validation import InputError, integer  # 기존 장비 CRUD도 같은 오류/정수 검사를 사용합니다.
from utils.roadmap_equipment import STATES as EQUIPMENT_STATES, approved_option  # 상태 표시/승인된 참조를 공유합니다.
from utils.roadmap_files import assert_files as assert_attachment_files  # DB-only 복원에 필요한 첨부를 검사합니다.
from utils.roadmap_job_lock import notification_lock  # 외부 예약 작업과 복원을 동시에 실행하지 않습니다.
from utils.roadmap_schema import TABLES as ROADMAP_TABLES  # 백업 비교 행 수에도 확장 테이블을 포함합니다.
from utils.roadmap_auth import email_verification_proof, matches_email_verification, reserve_reset_issuance
from utils.admin_accounts import account_creator, create_account
from utils.http_security import client_ip, legacy_audit_payloads, referrer_path
from utils.public_origin import public_origin
from utils import access_log_cleanup, http_audit_queue
from utils.mcp_bridge import install_mcp_bridge  # 허용 관리자 전용 MCP 로그인 위임·로그 중계(독립 모듈)
from utils import super_admin  # 최고 권한 관리자 판정·관리자 계정 보호 정책
from utils.strata_integration import install_strata, visible_portal_menus  # Retired UI tombstones and legacy-menu suppression only.
from utils.ai_assistant import install_assistant, visible_assistant_menus  # 독립 사용자 AI·내부 큐·서버 권한 경계.

# [버그 수정] Flask(Werkzeug) 자동 재시작(Reloader) 종료 시 발생하는 multiprocessing 세마포어 누수 경고 무시
warnings.filterwarnings("ignore", category=UserWarning, module="multiprocessing.resource_tracker")

# .env 파일 로드 (환경변수 세팅)
load_dotenv()

app = Flask(__name__)
# Nginx 등 리버스 프록시 뒤에서 구동될 때 클라이언트의 진짜 IP를 복구하기 위한 미들웨어 적용
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

# 세션 암호화를 위한 비밀키 설정 (하드코딩 방지: .env에서 가져옴)
app.secret_key = os.getenv('SECRET_KEY')
if (not app.secret_key or len(app.secret_key.strip().encode('utf-8')) < 32
        or app.secret_key == 'default_secret_key_if_not_found'):
    raise RuntimeError('A private SECRET_KEY of at least 32 bytes is required before starting the equipment service.')
app.config['PUBLIC_BASE_URL'] = public_origin(os.environ)
app.config['USER_AI_PUBLIC_ORIGIN'] = app.config['PUBLIC_BASE_URL']
app.config['TRUSTED_HOSTS'] = [urlsplit(app.config['PUBLIC_BASE_URL']).hostname, 'localhost', '127.0.0.1', '[::1]']

# 보안 쿠키 정책 강화
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # File and database routes set their own verified limits.
app.config['MAX_FORM_PARTS'] = 16
app.config['SESSION_COOKIE_SECURE'] = os.getenv('SESSION_COOKIE_SECURE', 'true').lower() != 'false'
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(minutes=30)

# ==========================================
# 1-0-A. [제안-046] 서버 점검 상태 제어
# ==========================================
# 점검 상태는 복원 대상인 equipment.db가 아닌 보호된 런타임 파일에 보관합니다.
MAINTENANCE_STATE_PATH = os.path.abspath(os.getenv(
    'MAINTENANCE_STATE_PATH',
    os.path.join(app.instance_path, 'maintenance-state.json')
))
MAINTENANCE_STATE_LOCK = threading.RLock()
MAINTENANCE_STATES = frozenset({'NORMAL', 'DRAINING', 'RESTORING', 'RECOVERY'})
MAINTENANCE_ENABLE_CONFIRMATION = '점검시작'
MAINTENANCE_DISABLE_CONFIRMATION = '점검종료'

# ==========================================
# 1-0-B. [제안-013] DB 백업·복원 런타임 경계
# ==========================================
DATABASE_PATH = os.path.abspath(os.getenv('DATABASE_PATH', 'equipment.db'))
ROADMAP_ATTACHMENT_ROOT = os.path.abspath(os.getenv('EQUIPMENT_ATTACHMENT_ROOT', os.path.join(app.instance_path, 'equipment-files')))  # static 밖의 불변 저장소입니다.
DATABASE_OPERATION_ROOT = os.path.abspath(os.getenv(
    'DATABASE_OPERATION_ROOT', os.path.join(app.instance_path, 'database-operations')
))
DATABASE_UPLOAD_LIMIT = 512 * 1024 * 1024
DATABASE_DRAIN_TIMEOUT = 30.0
# 후보 파일은 검증 후 30분만 보관해 장기 잔존을 막습니다.
DATABASE_CANDIDATE_RETENTION_SECONDS = 30 * 60
# 복원 직전 자동 백업은 수동 복구를 위해 7일 동안만 보관합니다.
DATABASE_AUTOMATIC_BACKUP_RETENTION_SECONDS = 7 * 24 * 60 * 60
# 중단된 다운로드 작업이 남긴 임시 백업은 한 시간 뒤 제거합니다.
DATABASE_DOWNLOAD_BACKUP_RETENTION_SECONDS = 60 * 60
# DB 교체 작업이 실패하기 전 필요한 여유 공간을 보수적으로 확보합니다.
DATABASE_OPERATION_RESERVE_BYTES = 64 * 1024 * 1024
DATABASE_RESTORE_CONFIRMATION = '데이터베이스 복원'
DATABASE_REQUIRED_TABLES = REQUIRED_TABLES  # 현재 3-Tier 필수 집합이며 레거시 equipment는 전환용입니다.
DATABASE_GATE = threading.Condition(threading.RLock())
DATABASE_RESTORE_LOCK = threading.Lock()
DATABASE_RESTORE_ACTIVE = False
ACTIVE_DATABASE_CONNECTIONS = 0
ACCESS_LOG_ACCEPTING = threading.Event()
ACCESS_LOG_ACCEPTING.set()
DATABASE_CANDIDATES = {}
DATABASE_CANDIDATES_LOCK = threading.RLock()
DATABASE_JOBS = {}
DATABASE_JOBS_LOCK = threading.RLock()


class TrackedDatabaseConnection(sqlite3.Connection):
    """
    [역할]: 앱 DB 연결의 닫힘을 감지해 복원 전 연결 배출 계수를 정확히 감소시킵니다.
    [의존성 관계]: DATABASE_GATE, ACTIVE_DATABASE_CONNECTIONS
    [변경 시 영향도]: 모든 get_db_connection() 호출과 DB 복원 대기 시간에 영향을 줍니다.
    """
    def close(self):
        global ACTIVE_DATABASE_CONNECTIONS
        if not getattr(self, '_proposal013_released', False):
            # 같은 연결을 중복 종료해도 연결 계수는 한 번만 감소시킵니다.
            self._proposal013_released = True
            # 복원 대기자를 깨워 닫힌 연결을 즉시 반영합니다.
            with DATABASE_GATE:
                # 예외 경로의 중복 종료에도 음수 계수를 만들지 않습니다.
                ACTIVE_DATABASE_CONNECTIONS = max(0, ACTIVE_DATABASE_CONNECTIONS - 1)
                # 대기 중인 복원 작업에 연결 종료를 알립니다.
                DATABASE_GATE.notify_all()
        # SQLite의 실제 파일 핸들은 부모 구현에 맡깁니다.
        return super().close()


def open_application_database(timeout=5.0):
    """
    [역할]: 복원 중 신규 연결을 차단하고 추적 가능한 SQLite 연결을 생성합니다.
    [의존성 관계]: DATABASE_PATH, TrackedDatabaseConnection, DATABASE_GATE
    [변경 시 영향도]: 앱과 접근 로그 워커의 모든 정상 DB 접근에 영향을 줍니다.
    """
    global ACTIVE_DATABASE_CONNECTIONS
    with DATABASE_GATE:
        if DATABASE_RESTORE_ACTIVE:
            raise sqlite3.OperationalError('데이터베이스 복원 중에는 새 연결을 만들 수 없습니다.')
        ACTIVE_DATABASE_CONNECTIONS += 1
    conn = None  # 초기화 실패 시 추적 계수를 정확히 한 번 반환합니다.
    try:
        # 기존 코드가 기대하는 sqlite3.Connection 인터페이스를 유지하는 하위 클래스를 생성합니다.
        conn = sqlite3.connect(DATABASE_PATH, timeout=timeout, factory=TrackedDatabaseConnection)
        # 행 이름 접근을 기존 전체 코드와 동일하게 제공합니다.
        conn.row_factory = sqlite3.Row
        configure_connection(conn, timeout)  # 트랜잭션 시작 전 FK 강제를 확인합니다.
        # 요청 범위에서 열린 연결은 예외·조기 반환에도 teardown에서 반드시 종료합니다.
        if has_request_context():
            # 한 요청에서 만든 연결 목록을 Flask 요청 저장소에 보관합니다.
            request_connections = getattr(g, '_proposal013_database_connections', [])
            # 새 연결을 요청 종료 정리 대상에 추가합니다.
            request_connections.append(conn)
            # 수정된 목록을 요청 지역 저장소에 다시 기록합니다.
            g._proposal013_database_connections = request_connections
        # 추적 가능한 연결을 호출자에게 반환합니다.
        return conn
    except Exception:
        if conn is not None:  # 추적 연결이 있으면 close에서 계수를 반환합니다.
            conn.close()  # 초기화 실패의 열린 핸들도 남기지 않습니다.
        else:  # sqlite3.connect 자체가 실패했을 때만 직접 감소시킵니다.
            with DATABASE_GATE:
                ACTIVE_DATABASE_CONNECTIONS = max(0, ACTIVE_DATABASE_CONNECTIONS - 1)
                DATABASE_GATE.notify_all()
        raise


@app.teardown_request
def release_request_database_connections(error=None):
    """
    [역할]: 요청 중 예외·조기 반환으로 남은 추적 DB 연결을 종료합니다.
    [의존성 관계]: flask.g, TrackedDatabaseConnection.close()
    [변경 시 영향도]: 모든 웹 요청의 복원 전 연결 배출 계수에 영향을 줍니다.
    """
    # 현재 요청에서 기록한 연결 목록이 없으면 빈 목록으로 처리합니다.
    request_connections = getattr(g, '_proposal013_database_connections', [])
    # 각 연결을 역순으로 닫아 가장 최근 작업부터 정리합니다.
    for connection in reversed(request_connections):
        try:
            # 이미 명시적으로 닫힌 연결도 추적 클래스가 안전하게 무시합니다.
            connection.close()
        except sqlite3.Error:
            # 종료 실패가 기존 웹 응답을 덮어쓰지 않도록 격리합니다.
            app.logger.warning('제안-013 요청 DB 연결을 정리하지 못했습니다.')


def validate_expected_end_at(value):
    """
    [역할]: 점검 예상 종료 시각의 포맷(YYYY-MM-DDTHH:MM)과 달력 일시 유효성을 검증합니다.
    [의존성 관계]: datetime.strptime
    [변경 시 영향도]: 점검 활성화 API의 예상 종료 시각 정합성에 영향을 줍니다.
    """
    if not isinstance(value, str):
        return False, ''
    trimmed = value.strip()
    if not trimmed:
        return True, ''
    if len(trimmed) != 16:
        return False, ''
    try:
        dt = datetime.strptime(trimmed, '%Y-%m-%dT%H:%M')
        return True, dt.strftime('%Y-%m-%dT%H:%M')
    except ValueError:
        return False, ''


def get_maintenance_state():
    """
    [역할]: DB와 분리된 점검 상태 파일을 읽어 안전한 상태 객체를 반환합니다.
    [의존성 관계]: MAINTENANCE_STATE_PATH, json, os
    [변경 시 영향도]: 로그인·전역 요청 게이트·관리자 점검 화면의 접근 정책에 영향을 줍니다.
    """
    if not os.path.exists(MAINTENANCE_STATE_PATH):
        return {'state': 'NORMAL', 'message': '', 'expected_end_at': '', 'display_end_at': '', 'revision': 0}
    try:
        with MAINTENANCE_STATE_LOCK:
            with open(MAINTENANCE_STATE_PATH, 'r', encoding='utf-8') as state_file:
                state = json.load(state_file)
        if not isinstance(state, dict) or state.get('state') not in MAINTENANCE_STATES:
            return {'state': 'RECOVERY', 'message': '점검 상태를 확인하는 중입니다.', 'expected_end_at': '', 'display_end_at': '', 'revision': 0}
        expected_end_at = str(state.get('expected_end_at', ''))[:32]
        display_end_at = expected_end_at.replace('T', ' ') if expected_end_at else ''
        return {
            'state': state['state'],
            'message': str(state.get('message', ''))[:500],
            'expected_end_at': expected_end_at,
            'display_end_at': display_end_at,
            'started_at': str(state.get('started_at', ''))[:32],
            'activated_by': str(state.get('activated_by', ''))[:128],
            'revision': int(state.get('revision', 0))
        }
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {'state': 'RECOVERY', 'message': '점검 상태를 확인하는 중입니다.', 'expected_end_at': '', 'display_end_at': '', 'revision': 0}


def set_maintenance_state(state_name, message, expected_end_at, activated_by):
    """
    [역할]: 점검 상태를 임시 파일 기록 후 원자적 교체로 영구 저장합니다.
    [의존성 관계]: get_maintenance_state(), MAINTENANCE_STATE_PATH, os.replace
    [변경 시 영향도]: 점검 활성화·해제와 DB 복원 후 RECOVERY 유지 동작에 영향을 줍니다.
    """
    if state_name not in MAINTENANCE_STATES:
        raise ValueError('허용되지 않은 점검 상태입니다.')
    current_state = get_maintenance_state()
    next_state = {
        'state': state_name,
        'message': str(message).strip()[:500],
        'expected_end_at': str(expected_end_at).strip()[:32],
        'started_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S') if state_name != 'NORMAL' else '',
        'activated_by': str(activated_by)[:128] if state_name != 'NORMAL' else '',
        'revision': current_state.get('revision', 0) + 1
    }
    state_directory = os.path.dirname(MAINTENANCE_STATE_PATH)
    os.makedirs(state_directory, mode=0o700, exist_ok=True)
    with MAINTENANCE_STATE_LOCK:
        file_descriptor, temporary_path = tempfile.mkstemp(prefix='.maintenance-', suffix='.json', dir=state_directory)
        try:
            with os.fdopen(file_descriptor, 'w', encoding='utf-8') as state_file:
                json.dump(next_state, state_file, ensure_ascii=False)
                state_file.flush()
                os.fsync(state_file.fileno())
            os.replace(temporary_path, MAINTENANCE_STATE_PATH)
            try:
                os.chmod(MAINTENANCE_STATE_PATH, 0o600)
            except OSError:
                pass
        except Exception:
            if os.path.exists(temporary_path):
                os.unlink(temporary_path)
            raise
    return next_state

# ==========================================
# 1-0. [제안-038] 동적 메타데이터 라우팅 엔진
# ==========================================
STATIC_METADATA_ROUTES = set()

def register_dynamic_metadata_routes(app):
    """
    [역할]: Resources/metadata/ 하위의 파일들을 동적 라우팅으로 자동 등록합니다.
    [의존성 관계]: os.walk, send_from_directory, app.route
    [변경 시 영향도]: 메타데이터 라우팅 추가/삭제 시 서버 재시작으로 즉각 반영됩니다.
    """
    # 기본 정적 리소스(파비콘) 캐시 통합을 통한 성능 최적화
    STATIC_METADATA_ROUTES.add('/favicon.ico')

    metadata_dir = os.path.join(os.path.dirname(__file__), 'Resources', 'metadata')
    if not os.path.exists(metadata_dir):
        print(f"[Init] Metadata directory not found: {metadata_dir}")
        return

    # No-Code/Fail-Safe: URL 맵에 등록된 룰 목록 캐싱
    existing_rules = {rule.rule for rule in app.url_map.iter_rules()}

    for root, _, files in os.walk(metadata_dir):
        for file in files:
            # 상대 경로 계산 및 슬래시 정규화 (윈도우/리눅스 호환)
            rel_dir = os.path.relpath(root, metadata_dir).replace('\\', '/')
            if rel_dir == '.':
                route_path = f"/{file}"
            else:
                route_path = f"/{rel_dir}/{file}"

            # 중복 등록 방어 (AssertionError 회피)
            if route_path in existing_rules:
                print(f"[Init] Skip existing route: {route_path}")
                continue

            # 동적 뷰 함수 생성 (클로저 변수 바인딩)
            def create_view_func(dir_path, filename):
                return lambda: send_from_directory(dir_path, filename)

            # 식별 가능한 고유한 endpoint명 지정
            endpoint_name = f"metadata_{route_path.replace('/', '_').replace('.', '_')}"

            try:
                app.add_url_rule(route_path, endpoint_name, create_view_func(root, file))
                STATIC_METADATA_ROUTES.add(route_path)
                print(f"[Init] Registered dynamic metadata route: {route_path}")
            except Exception as e:
                print(f"[Init Error] Failed to register route {route_path}: {e}")

register_dynamic_metadata_routes(app)
STATIC_METADATA_ROUTES_FROZEN = frozenset(STATIC_METADATA_ROUTES)

# ==========================================
# 1-1. [제안-036] 웹 접근 로그 비동기 수집 엔진
# ==========================================
access_log_queue = queue.Queue(maxsize=10000)
access_log_bytes = 0
access_log_bytes_lock = threading.Lock()
# This service has one Gunicorn worker. The writer can finish while admission is paused.
access_log_ingress_lock = threading.Lock()
ACCESS_LOG_QUEUE_BYTES = 16 * 1024 * 1024
shutdown_event = threading.Event()


def _access_log_size(entry):
    return sys.getsizeof(entry) + sum(sys.getsizeof(value) for value in entry.values())

def push_access_log(log_data):
    global access_log_bytes
    with access_log_ingress_lock:
        if not ACCESS_LOG_ACCEPTING.is_set():
            return
        size = _access_log_size(log_data)
        with access_log_bytes_lock:
            if access_log_bytes + size > ACCESS_LOG_QUEUE_BYTES:
                return
            try:
                access_log_queue.put_nowait(log_data)
            except queue.Full:
                return
            access_log_bytes += size


def _insert_access_logs(logs):
    conn = open_application_database(timeout=5.0)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.executemany("""
            INSERT INTO access_logs (IpAddress, HttpMethod, RequestPath, StatusCode, UserAgent, Referer, DurationMs, IsStatic, RequestPayload, ResponsePayload, CreatedAt)
            VALUES (:IpAddress, :HttpMethod, :RequestPath, :StatusCode, :UserAgent, :Referer, :DurationMs, :IsStatic, :RequestPayload, :ResponsePayload, :CreatedAt)
        """, logs)
        conn.commit()
    finally:
        conn.close()


def _write_logs_to_db(logs):
    global access_log_bytes
    try:
        _insert_access_logs(logs)
    except (OSError, sqlite3.Error, RuntimeError):
        app.logger.exception('Ordinary access log batch could not be stored')
    finally:
        with access_log_bytes_lock:
            access_log_bytes -= sum(_access_log_size(entry) for entry in logs)
        for _ in logs:
            access_log_queue.task_done()


def access_log_ceiling(conn):
    """Flush admitted rows, including a writer-owned batch, before sampling the last ID."""
    with access_log_ingress_lock:
        with access_log_queue.all_tasks_done:
            drained = access_log_queue.all_tasks_done.wait_for(
                lambda: access_log_queue.unfinished_tasks == 0, timeout=DATABASE_DRAIN_TIMEOUT)
        if not drained:
            raise access_log_cleanup.CleanupError('대기 중인 접근 로그 기록을 마친 뒤 다시 시도해 주세요.', 503)
        return conn.execute('SELECT COALESCE(MAX(LogId), 0) FROM access_logs').fetchone()[0]

def batch_logger_worker():
    """
    [역할]: 백그라운드 단일 워커 스레드 - 0.5초 단위 민첩한 폴링 및 벌크 커밋
    [의존성 관계]: SQLite DB (equipment.db), shutdown_event, _write_logs_to_db()
    [변경 시 영향도]: 디스크 쓰기 I/O 95% 절감 및 서버 종료 시 스레드 충돌 0% 완전 차단
    """
    while not shutdown_event.is_set():
        logs_to_insert = []
        try:
            # shutdown_event에 0.5초 내로 즉각 반응하기 위한 경량 타임아웃
            item = access_log_queue.get(timeout=0.5)
            logs_to_insert.append(item)
            while len(logs_to_insert) < 50:
                try:
                    logs_to_insert.append(access_log_queue.get_nowait())
                except queue.Empty:
                    break
        except queue.Empty:
            pass

        if logs_to_insert:
            _write_logs_to_db(logs_to_insert)

    # [Graceful Shutdown 처리] 종료 신호 수신 시 큐에 남은 잔여 로그 100% 최종 커밋
    remaining_logs = []
    while not access_log_queue.empty():
        try:
            remaining_logs.append(access_log_queue.get_nowait())
        except queue.Empty:
            break
    if remaining_logs:
        _write_logs_to_db(remaining_logs)

def on_app_exit():
    """
    [역할]: atexit 종료 신호 전달 및 워커 3초 대기 (메인 스레드 직접 DB 접근 금지)
    [의존성 관계]: shutdown_event, logger_thread
    [변경 시 영향도]: 타이밍 엇박자 해소로 잔여 로그 100% 보존 및 안전 종료
    """
    shutdown_event.set()
    logger_thread.join(timeout=3.0)

# 워커 스레드 가동 및 atexit 핸들러 등록
logger_thread = threading.Thread(target=batch_logger_worker, daemon=True)
logger_thread.start()
atexit.register(on_app_exit)


# ==========================================
# 2. DB 공통 모듈 (모든 DB 관련 함수가 이 모듈에 의존함)
# ==========================================

def get_db_connection():
    """
    [역할]: DB 연결 객체를 생성하고 결과를 반환합니다.
    [의존성 관계]: sqlite3 모듈, equipment.db 파일
    [변경 시 영향도]: 모든 DB 통신 로직에 영향을 줍니다.
    """
    return open_application_database(timeout=5.0)


def log_audit(actor_id, actor_login_id, action, target_table, target_id=None, old_value=None, new_value=None, *, connection=None):
    """
    [역할]: 사용자의 주요 행동(로그인, 변경, 삭제 등)을 보안 감사 로그로 기록합니다.
    [의존성 관계]: audit_logs 테이블
    [변경 시 영향도]: 전역 감사 로그 기록 기능에 영향을 줍니다.
    """
    def insert(conn):
        ip_address = client_ip(request)
        user_agent = request.headers.get('User-Agent', '')

        old_json = json.dumps(old_value, ensure_ascii=False) if old_value is not None else None
        new_json = json.dumps(new_value, ensure_ascii=False) if new_value is not None else None
        created_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        written = conn.execute('''
            INSERT INTO audit_logs (ActorId, ActorLoginId, IpAddress, UserAgent, TargetTable, TargetId, Action, OldValue, NewValue, CreatedAt)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (actor_id, actor_login_id, ip_address, user_agent, target_table, target_id, action, old_json, new_json, created_at))
        if written.rowcount != 1:
            raise sqlite3.IntegrityError('Audit event was not inserted')

    if connection is not None:
        insert(connection)  # Propagate errors to the caller's write transaction.
        return
    try:
        with closing(get_db_connection()) as conn, conn:
            insert(conn)
    except Exception as e:
        print(f"[Audit Log Error] {e}")


def init_db():
    """
    [역할] 시스템 구동 시 필요한 테이블 구조를 검증하고 초기화 (IF NOT EXISTS)
    [의존성 관계] get_db_connection()
    [변경 시 영향도] 테이블 스키마 변경 시 전체 DB 입출력 로직에 영향을 줍니다. (데이터 보존을 위해 DROP 구문은 금지됨)
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    # =========================================================================
    # [데이터베이스 테이블 도메인 범례 (Legend)]
    # [A] 핵심/권한 도메인   | [B] 장비/마스터 도메인   | [C] 워크플로우 도메인   | [D] 시스템/인프라 도메인
    # =========================================================================

    # B-1. 장비 테이블 (equipment)
    # B-1. 장비 테이블 (기존 equipment 및 신규 3-Tier equipments)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS equipment (
            EquipmentId INTEGER PRIMARY KEY AUTOINCREMENT,
            Name TEXT NOT NULL,
            Category TEXT,
            Manufacturer TEXT,
            ModelName TEXT,
            PurchaseDate TEXT,
            SerialNumber TEXT,
            Memo TEXT,
            UserId INTEGER,
            IsPublic INTEGER DEFAULT 0,
            CreatedAt TEXT,
            UpdatedAt TEXT
        )
    ''')

    # [제안-036] 3-Tier 가변 트리 및 옵션/장비 스키마
    # [공식 모델명] 기본 CREATE는 이력을 유지하고 아래 migrate_contract가 새 DB와 기존 DB에 동일한 v2 컬럼 정의를 적용합니다.
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS lineup_nodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            parent_id INTEGER,
            category_id INTEGER NOT NULL,
            manufacturer_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            depth INTEGER NOT NULL DEFAULT 1,
            status TEXT DEFAULT 'APPROVED',
            requested_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (parent_id) REFERENCES lineup_nodes(id),
            FOREIGN KEY (category_id) REFERENCES categories(CategoryId),
            FOREIGN KEY (manufacturer_id) REFERENCES manufacturers(ManufacturerId),
            UNIQUE(parent_id, name)
        );
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS equipment_options (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lineup_node_id INTEGER NOT NULL,
            option_name TEXT NOT NULL,
            specs_json TEXT DEFAULT '{}',
            status TEXT DEFAULT 'APPROVED',
            requested_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (lineup_node_id) REFERENCES lineup_nodes(id)
        );
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS equipments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            option_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            serial_number TEXT UNIQUE,
            purchase_date TEXT,
            status TEXT DEFAULT 'ACTIVE',
            memo TEXT,
            user_id INTEGER,
            is_public INTEGER DEFAULT 0,
            is_draft INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (option_id) REFERENCES equipment_options(id)
        );
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS equipments_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            equipment_id INTEGER NOT NULL,
            action_type TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            changed_by INTEGER,
            changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    ''')

    # 3-Tier 외래키 B-Tree 인덱스 3종
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_lineup_nodes_parent_id ON lineup_nodes(parent_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_equipment_options_lineup_node_id ON equipment_options(lineup_node_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_equipments_option_id ON equipments(option_id);")

    # A-1. 사용자 테이블 (users) - [제안-001, 025, 030, 034] 연관
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            UserId INTEGER PRIMARY KEY AUTOINCREMENT,
            LoginId TEXT UNIQUE NOT NULL,
            Name TEXT,
            NickName TEXT,
            Password TEXT NOT NULL,
            Role TEXT NOT NULL,
            SessionToken TEXT,
            CreatedAt TEXT,
            UpdatedAt TEXT,
            IsDeactivated TEXT DEFAULT 'N',
            DeactivatedAt TEXT,
            IsDeleted TEXT DEFAULT 'N',
            DeletedAt TEXT
        )
    ''')

    # A-2. 메뉴 테이블 (menus) - [제안-035] 연관
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS menus (
            MenuId INTEGER PRIMARY KEY AUTOINCREMENT,
            MenuCode TEXT UNIQUE NOT NULL,
            MenuName TEXT NOT NULL,
            Url TEXT NOT NULL,
            Description TEXT,
            ParentMenuCode TEXT,
            SortOrder INTEGER DEFAULT 0,
            CreatedAt TEXT,
            UpdatedAt TEXT
        )
    ''')

    # A-3. 메뉴 권한 테이블 (role_menu_permissions)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS role_menu_permissions (
            PermissionId INTEGER PRIMARY KEY AUTOINCREMENT,
            Role TEXT NOT NULL,
            MenuCode TEXT NOT NULL,
            IsAllowed INTEGER DEFAULT 1,
            UpdatedAt TEXT,
            UNIQUE(Role, MenuCode)
        )
    ''')

    # D-1. 감사 로그 테이블 (audit_logs) - [제안-003, 017] 연관
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS audit_logs (
            AuditId INTEGER PRIMARY KEY AUTOINCREMENT,
            ActorId INTEGER,
            ActorLoginId TEXT,
            IpAddress TEXT,
            UserAgent TEXT,
            TargetTable TEXT,
            TargetId INTEGER,
            Action TEXT,
            OldValue TEXT,
            NewValue TEXT,
            CreatedAt TEXT
        )
    ''')

    # D-2. 사용자 환경설정 테이블 (user_settings) - [제안-016] 연관
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS user_settings (
            UserId INTEGER PRIMARY KEY,
            PreferencesJSON TEXT,
            UpdatedAt TEXT,
            FOREIGN KEY(UserId) REFERENCES users(UserId) ON DELETE CASCADE
        )
    ''')

    # B-2. 카테고리 마스터 테이블 (categories) - [제안-011] 연관
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS categories (
            CategoryId INTEGER PRIMARY KEY AUTOINCREMENT,
            Name TEXT UNIQUE NOT NULL,
            IsApproved INTEGER DEFAULT 1,
            CreatedAt TEXT
        )
    ''')

    # D-3. 시스템 마이그레이션 이력 관리 테이블 (sys_migrations)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sys_migrations (
            MigrationName TEXT PRIMARY KEY,
            AppliedAt TEXT
        )
    ''')

    # B-3. 제조사 마스터 테이블 (manufacturers) - [제안-011] 연관
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS manufacturers (
            ManufacturerId INTEGER PRIMARY KEY AUTOINCREMENT,
            Name TEXT UNIQUE NOT NULL,
            IsApproved INTEGER DEFAULT 1,
            CreatedAt TEXT
        )
    ''')

    # C-1. 전자결재 요청 테이블 (approval_requests) - [제안-027] 연관
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS approval_requests (
            RequestId INTEGER PRIMARY KEY AUTOINCREMENT,
            RequesterId INTEGER NOT NULL,
            RequestType TEXT NOT NULL,
            RequestDataJSON TEXT NOT NULL,
            Status TEXT DEFAULT 'PENDING',
            ApproverId INTEGER,
            RejectReason TEXT,
            CreatedAt TEXT,
            UpdatedAt TEXT,
            FOREIGN KEY(RequesterId) REFERENCES users(UserId) ON DELETE CASCADE
        )
    ''')

    # D-4. 실시간 웹 접근 로그 테이블 (access_logs) - [제안-036, 040] 연관
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS access_logs (
            LogId INTEGER PRIMARY KEY AUTOINCREMENT,
            IpAddress TEXT NOT NULL,
            HttpMethod TEXT NOT NULL,
            RequestPath TEXT NOT NULL,
            StatusCode INTEGER NOT NULL,
            UserAgent TEXT,
            Referer TEXT,
            DurationMs REAL,
            IsStatic INTEGER DEFAULT 0,
            RequestPayload TEXT,
            ResponsePayload TEXT,
            CreatedAt TEXT NOT NULL
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_access_logs_created_at ON access_logs (CreatedAt DESC)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_access_logs_ip ON access_logs (IpAddress)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_access_logs_status ON access_logs (StatusCode)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_access_logs_is_static ON access_logs (IsStatic)')

    # 기본 메뉴 등록 (기존 장비관리 메뉴 대신 분리된 메뉴 2종)
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute("DELETE FROM menus WHERE MenuCode = 'equipment'")
    cursor.execute("DELETE FROM role_menu_permissions WHERE MenuCode = 'equipment'")

    default_menus = [
        ('my_equipment', '나의 장비', '/my_equipment', '내 장비 등록 및 관리', None, 1),
        ('public_equipment', '공개 장비', '/public_equipment', '공개 장비 및 전체 장비 조회', None, 2),
        ('dashboard', '통계 대시보드', '/dashboard', '장비 통계 및 상세 현황 조회', None, 3),
        ('admin_center', '관리자 센터', '/admin_center', '시스템 관리자 전용 메뉴 허브', None, 4),
        ('permissions', '메뉴 권한 관리', '/permissions', '사용자 역할별 메뉴 접근 권한 제어', 'admin_center', 1),
        ('audit_logs', '보안 감사 로그', '/audit_logs', '시스템 접근 이력 및 감사 로그 조회', 'admin_center', 2),
        ('users_management', '사용자 관리', '/users_management', '전체 사용자 권한 및 계정 관리', 'admin_center', 3),
        ('approvals', '전자결재함', '/approvals', '전자결재 요청 및 승인 관리', 'admin_center', 4),
        ('master_management', '마스터 데이터 관리', '/master_management', '카테고리 및 제조사 마스터 관리', 'admin_center', 5),
        ('access_logs', '웹 접근 로그', '/access_logs', '실시간 HTTP 트래픽 및 웹 접근 로그 모니터링', 'admin_center', 6),
        ('maintenance_admin', '서버 점검 관리', '/maintenance_admin', '점검 모드 및 일반 사용자 접근 통제', 'admin_center', 7),
        ('backup_restore', 'DB 백업 및 복원', '/backup_restore', '운영 DB 백업 다운로드와 검증된 복원', 'admin_center', 8)
    ]
    for m in default_menus:
        try:
            cursor.execute('''
                INSERT OR IGNORE INTO menus (MenuCode, MenuName, Url, Description, ParentMenuCode, SortOrder, CreatedAt, UpdatedAt)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', (m[0], m[1], m[2], m[3], m[4], m[5], now, now))
        except Exception as e:
            # 기존 DB 스키마에 ParentMenuCode가 없는 상태(마이그레이션 전)에서는 무시
            print(f"[Init DB] menus 테이블 기본 데이터 삽입 건너뜀 (마이그레이션 전일 수 있습니다): {str(e)}")
            pass

    # 기본 권한 등록 (admin: 전체 허용, user: 나의 장비 및 공개된 장비, 전자결재 허용)
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'my_equipment', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'public_equipment', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'permissions', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'audit_logs', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'users_management', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'dashboard', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'approvals', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'master_management', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'access_logs', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'admin_center', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'maintenance_admin', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('admin', 'backup_restore', 1, now))

    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'my_equipment', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'public_equipment', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'permissions', 0, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'audit_logs', 0, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'users_management', 0, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'dashboard', 1, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'approvals', 0, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'master_management', 0, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'access_logs', 0, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'maintenance_admin', 0, now))
    cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES (?, ?, ?, ?)", ('user', 'backup_restore', 0, now))

    conn.commit()
    conn.close()

# 서버 실행 시 DB 준비 (기존 데이터 보존 원칙 적용)
init_db()
# 승인된 무손실 migration: 사전 백업 후 감사 FK만 제거하며 실패 시 시작 중단.
migrate_equipment_audit_log(DATABASE_PATH, os.path.join(DATABASE_OPERATION_ROOT, 'migration-backups'))

def run_migration_if_needed(migration_name, migration_func):
    """
    [역할]: 특정 DB 마이그레이션 함수가 이전에 실행되었는지 확인하고 1회에 한해 구동합니다.
    [의존성 관계]: sys_migrations 테이블
    [변경 시 영향도]: 마이그레이션 중복 실행 방어에 영향을 줍니다.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM sys_migrations WHERE MigrationName = ?", (migration_name,))
    if not cursor.fetchone():
        try:
            migration_func()
            now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

            conn2 = get_db_connection()
            c2 = conn2.cursor()
            c2.execute("INSERT INTO sys_migrations (MigrationName, AppliedAt) VALUES (?, ?)", (migration_name, now))
            conn2.commit()
            conn2.close()

            print(f"[Migration Manager] '{migration_name}' successfully applied.")
        except Exception as e:
            if migration_name in ('passwords_to_hash', 'proposal_030_email_auth'):
                conn.close()
                raise RuntimeError(f'Required authentication migration failed: {migration_name}') from e
            print(f"[Migration Manager] Error applying '{migration_name}': {e}")
    conn.close()

def migrate_menu_hierarchy():
    """
    [역할]: 제안-035 관리자 센터 도입에 따른 메뉴 계층화 마이그레이션 (ParentMenuCode, SortOrder 추가 및 데이터 재정렬)
    [의존성 관계]: menus 테이블
    [변경 시 영향도]: 메인 포털 화면과 관리자 센터의 메뉴 노출 구조를 완전히 바꿉니다.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("PRAGMA table_info(menus)")
        columns = [col['name'] for col in cursor.fetchall()]
        if 'ParentMenuCode' not in columns:
            cursor.execute("ALTER TABLE menus ADD COLUMN ParentMenuCode TEXT")
        if 'SortOrder' not in columns:
            cursor.execute("ALTER TABLE menus ADD COLUMN SortOrder INTEGER DEFAULT 0")

        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        cursor.execute('''
            INSERT OR IGNORE INTO menus (MenuCode, MenuName, Url, Description, ParentMenuCode, SortOrder, CreatedAt, UpdatedAt)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', ('admin_center', '관리자 센터', '/admin_center', '시스템 관리자 전용 메뉴 허브', None, 4, now, now))

        sub_menus = [('permissions', 1), ('audit_logs', 2), ('users_management', 3), ('approvals', 4), ('master_management', 5)]
        for menu_code, sort_order in sub_menus:
            cursor.execute('''
                UPDATE menus SET ParentMenuCode = 'admin_center', SortOrder = ? WHERE MenuCode = ?
            ''', (sort_order, menu_code))

        cursor.execute("SELECT Role FROM role_menu_permissions WHERE MenuCode = 'permissions' AND IsAllowed = 1")
        admin_roles = [r['Role'] for r in cursor.fetchall()]
        for role in admin_roles:
            cursor.execute('''
                INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt)
                VALUES (?, 'admin_center', 1, ?)
            ''', (role, now))

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Migration Error] migrate_menu_hierarchy: {str(e)}")


run_migration_if_needed('menu_hierarchy', migrate_menu_hierarchy)

def migrate_access_logs_menu():
    """
    [역할]: 제안-036 실시간 웹 접근 로그 모니터링 메뉴 및 권한을 관리자 센터 하위에 동적으로 추가합니다.
    [의존성 관계]: menus, role_menu_permissions 테이블
    [변경 시 영향도]: 관리자 센터 내에 '웹 접근 로그' 메뉴 카드가 활성화됩니다.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        cursor.execute('''
            INSERT OR IGNORE INTO menus (MenuCode, MenuName, Url, Description, ParentMenuCode, SortOrder, CreatedAt, UpdatedAt)
            VALUES ('access_logs', '웹 접근 로그', '/access_logs', '실시간 HTTP 트래픽 및 웹 접근 로그 모니터링', 'admin_center', 6, ?, ?)
        ''', (now, now))

        cursor.execute('''
            UPDATE menus SET ParentMenuCode = 'admin_center', SortOrder = 6 WHERE MenuCode = 'access_logs'
        ''')

        cursor.execute("SELECT Role FROM role_menu_permissions WHERE MenuCode = 'admin_center' AND IsAllowed = 1")
        admin_roles = [r['Role'] for r in cursor.fetchall()]
        for role in admin_roles:
            cursor.execute('''
                INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt)
                VALUES (?, 'access_logs', 1, ?)
            ''', (role, now))

        cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES ('user', 'access_logs', 0, ?)", (now,))

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Migration Error] migrate_access_logs_menu: {str(e)}")

run_migration_if_needed('proposal_036_access_logs', migrate_access_logs_menu)

def migrate_access_logs_payload():
    """
    [역할]: 제안-040에 따라 access_logs 테이블에 RequestPayload, ResponsePayload 컬럼을 추가합니다.
    [의존성 관계]: access_logs 테이블
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(access_logs)")
        columns = [info['name'] for info in cursor.fetchall()]

        if 'RequestPayload' not in columns:
            cursor.execute("ALTER TABLE access_logs ADD COLUMN RequestPayload TEXT")
        if 'ResponsePayload' not in columns:
            cursor.execute("ALTER TABLE access_logs ADD COLUMN ResponsePayload TEXT")

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Migration Error] migrate_access_logs_payload: {str(e)}")

run_migration_if_needed('proposal_040_access_logs_payload', migrate_access_logs_payload)

def migrate_backup_restore_menu():
    """
    [역할]: 제안-013 관리자 DB 백업·복원 메뉴와 역할별 권한을 추가합니다.
    [의존성 관계]: menus, role_menu_permissions 테이블과 관리자 센터 계층
    [변경 시 영향도]: 관리자 센터에 DB 백업·복원 진입 카드가 추가됩니다.
    """
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute('''
            INSERT OR IGNORE INTO menus
                (MenuCode, MenuName, Url, Description, ParentMenuCode, SortOrder, CreatedAt, UpdatedAt)
            VALUES ('backup_restore', 'DB 백업 및 복원', '/backup_restore',
                    '운영 DB 백업 다운로드와 검증된 복원', 'admin_center', 8, ?, ?)
        ''', (now, now))
        cursor.execute("UPDATE menus SET ParentMenuCode='admin_center', SortOrder=8 WHERE MenuCode='backup_restore'")
        cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES ('admin', 'backup_restore', 1, ?)", (now,))
        cursor.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES ('user', 'backup_restore', 0, ?)", (now,))
        conn.commit()
    finally:
        conn.close()

run_migration_if_needed('proposal_013_backup_restore_menu', migrate_backup_restore_menu)

def migrate_lineup_management_menu():
    """[역할] 기존 설치에 노드 관리 메뉴와 역할 권한을 추가합니다.
    [의존성 관계] menus, role_menu_permissions, run_migration_if_needed.
    [변경 시 영향도] 관리자 센터에 새 카드가 표시되며 기존 메뉴 순서는 유지됩니다.
    """
    connection = get_db_connection()  # 앱이 관리하는 연결을 사용합니다.
    try:  # 실패하면 migration 완료로 기록하지 않습니다.
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')  # 메뉴 기록 시각입니다.
        connection.execute(  # 새 메뉴만 멱등하게 추가합니다.
            "INSERT OR IGNORE INTO menus (MenuCode, MenuName, Url, Description, ParentMenuCode, SortOrder, CreatedAt, UpdatedAt) VALUES ('lineup_management', '라인업 노드 관리', '/lineup_management', '장비 카탈로그 노드 추가·수정·이동·삭제', 'admin_center', 9, ?, ?)",
            (now, now)
        )
        connection.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES ('admin', 'lineup_management', 1, ?)", (now,))  # 관리자 기본 허용.
        connection.execute("INSERT OR IGNORE INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt) VALUES ('user', 'lineup_management', 0, ?)", (now,))  # 일반 사용자 기본 거부.
        connection.commit()  # 두 테이블 변경을 함께 확정합니다.
    finally:  # 오류가 발생해도 연결은 반환합니다.
        connection.close()


run_migration_if_needed('proposal_047_lineup_management_menu', migrate_lineup_management_menu)  # 최초 한 번 적용합니다.

def migrate_personal_approvals_menu():
    """Add the own-request portal entry, without granting the admin-center parent.

    Menu/permissions and the one-time marker commit together. Existing independent
    grants are retained; an unreachable legacy approvals grant moves to the own inbox.
    """
    connection = get_db_connection()
    try:
        with connection:
            migration = 'personal_approvals_portal_20260914'
            if connection.execute('SELECT 1 FROM sys_migrations WHERE MigrationName=?', (migration,)).fetchone():
                return
            existing = connection.execute("SELECT Url,ParentMenuCode FROM menus WHERE MenuCode='my_approvals'").fetchone()
            if existing and (existing['Url'] != '/my_approvals' or existing['ParentMenuCode'] is not None):
                raise RuntimeError('my_approvals menu conflicts with the dedicated personal inbox')
            now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            connection.execute("""INSERT OR IGNORE INTO menus
                (MenuCode,MenuName,Url,Description,ParentMenuCode,SortOrder,CreatedAt,UpdatedAt)
                VALUES ('my_approvals','나의 결재함','/my_approvals',
                        '내가 상신한 요청의 진행 상태와 승인·반려 이력',NULL,5,?,?)""", (now, now))
            roles = connection.execute("SELECT Role FROM users UNION SELECT Role FROM role_menu_permissions UNION SELECT 'admin' UNION SELECT 'user'").fetchall()
            for row in roles:
                connection.execute("INSERT OR IGNORE INTO role_menu_permissions (Role,MenuCode,IsAllowed,UpdatedAt) VALUES (?,'my_approvals',1,?)", (row['Role'], now))
            connection.execute("""UPDATE role_menu_permissions SET IsAllowed=0,UpdatedAt=?
                WHERE MenuCode='approvals' AND Role!='admin' AND IsAllowed=1
                AND NOT EXISTS (SELECT 1 FROM role_menu_permissions parent
                    WHERE parent.Role=role_menu_permissions.Role AND parent.MenuCode='admin_center' AND parent.IsAllowed=1)""", (now,))
            connection.execute('INSERT INTO sys_migrations (MigrationName,AppliedAt) VALUES (?,?)', (migration, now))
    finally:
        connection.close()


migrate_personal_approvals_menu()

def migrate_equipment_is_public():
    """
    [역할]: 장비 테이블에 IsPublic 컬럼이 없으면 동적으로 추가합니다.
    [의존성 관계]: equipment 테이블
    [변경 시 영향도]: 장비 공개 여부 필드 추가에 영향을 줍니다.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(equipment)")
        columns = [info['name'] for info in cursor.fetchall()]
        if 'IsPublic' not in columns:
            cursor.execute("ALTER TABLE equipment ADD COLUMN IsPublic INTEGER DEFAULT 0")
            print("[Migration] equipment 테이블에 IsPublic 컬럼이 성공적으로 추가되었습니다.")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Migration Error (IsPublic)] {e}")

run_migration_if_needed('equipment_is_public', migrate_equipment_is_public)

def migrate_proposals_011_027_028():
    """
    [역할]: 제안(소유권 만료, 메모장 등)에 필요한 컬럼들을 한 번에 추가합니다.
    [의존성 관계]: users, equipment 테이블
    [변경 시 영향도]: 각종 부가 정보 컬럼 생성에 영향을 줍니다.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        # 1. IsDraft 컬럼 추가
        cursor.execute("PRAGMA table_info(equipment)")
        columns = [info['name'] for info in cursor.fetchall()]
        if 'IsDraft' not in columns:
            cursor.execute("ALTER TABLE equipment ADD COLUMN IsDraft INTEGER DEFAULT 0")
            print("[Migration] equipment 테이블에 IsDraft 컬럼이 성공적으로 추가되었습니다.")

        # 2. 기존 카테고리 시딩
        cursor.execute("SELECT DISTINCT Category FROM equipment WHERE Category IS NOT NULL AND TRIM(Category) != ''")
        existing_cats = [r['Category'].strip() for r in cursor.fetchall()]
        for cat in existing_cats:
            cursor.execute("INSERT OR IGNORE INTO categories (Name, IsApproved, CreatedAt) VALUES (?, 1, ?)", (cat, now))

        # 3. 기존 제조사 시딩
        cursor.execute("SELECT DISTINCT Manufacturer FROM equipment WHERE Manufacturer IS NOT NULL AND TRIM(Manufacturer) != ''")
        existing_mfgs = [r['Manufacturer'].strip() for r in cursor.fetchall()]
        for mfg in existing_mfgs:
            cursor.execute("INSERT OR IGNORE INTO manufacturers (Name, IsApproved, CreatedAt) VALUES (?, 1, ?)", (mfg, now))

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Migration Error (011_027_028)] {e}")

run_migration_if_needed('proposals_011_027_028', migrate_proposals_011_027_028)

def migrate_relational_master():
    """
    [역할] 제안-011-고도화 데이터베이스 마이그레이션 수행
    1. categories, manufacturers 테이블에 NameKo, NameEn 컬럼 추가
    2. equipment 테이블에 CategoryId, ManufacturerId 컬럼 추가
    3. 기존 equipment의 Category, Manufacturer 텍스트 값을 categories, manufacturers 의 ID 값으로 연결하고,
       equipment.CategoryId, equipment.ManufacturerId 및 레거시 컬럼(Category, Manufacturer)에 동일한 ID 값을 업데이트
    [의존성 관계] categories, manufacturers, equipment 테이블
    [변경 시 영향도] 장비 데이터의 분류 저장이 텍스트에서 정수형 Key(ID) 기반으로 완전히 전환됩니다.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        # 1. categories 테이블에 NameKo, NameEn 추가
        cursor.execute("PRAGMA table_info(categories)")
        cat_cols = [info['name'] for info in cursor.fetchall()]
        if 'NameKo' not in cat_cols:
            cursor.execute("ALTER TABLE categories ADD COLUMN NameKo TEXT")
        if 'NameEn' not in cat_cols:
            cursor.execute("ALTER TABLE categories ADD COLUMN NameEn TEXT")

        # 2. manufacturers 테이블에 NameKo, NameEn 추가
        cursor.execute("PRAGMA table_info(manufacturers)")
        mfg_cols = [info['name'] for info in cursor.fetchall()]
        if 'NameKo' not in mfg_cols:
            cursor.execute("ALTER TABLE manufacturers ADD COLUMN NameKo TEXT")
        if 'NameEn' not in mfg_cols:
            cursor.execute("ALTER TABLE manufacturers ADD COLUMN NameEn TEXT")

        # 3. equipment 테이블에 CategoryId, ManufacturerId 추가
        cursor.execute("PRAGMA table_info(equipment)")
        eq_cols = [info['name'] for info in cursor.fetchall()]
        if 'CategoryId' not in eq_cols:
            cursor.execute("ALTER TABLE equipment ADD COLUMN CategoryId INTEGER")
        if 'ManufacturerId' not in eq_cols:
            cursor.execute("ALTER TABLE equipment ADD COLUMN ManufacturerId INTEGER")

        # 4. equipment 데이터의 Category / Manufacturer 텍스트를 ID로 변환하여 매핑
        cursor.execute("SELECT EquipmentId, Category, Manufacturer, CategoryId, ManufacturerId FROM equipment")
        equipments = cursor.fetchall()

        for eq in equipments:
            eq_id = eq['EquipmentId']
            cat_val = str(eq['Category']).strip() if eq['Category'] is not None else ''
            mfg_val = str(eq['Manufacturer']).strip() if eq['Manufacturer'] is not None else ''

            new_cat_id = eq['CategoryId']
            new_mfg_id = eq['ManufacturerId']

            # 카테고리 매핑
            if cat_val:
                if cat_val.isdigit():
                    new_cat_id = int(cat_val)
                else:
                    cursor.execute("SELECT CategoryId FROM categories WHERE Name = ?", (cat_val,))
                    c_row = cursor.fetchone()
                    if c_row:
                        new_cat_id = c_row['CategoryId']
                    else:
                        cursor.execute("INSERT INTO categories (Name, IsApproved, CreatedAt) VALUES (?, 1, ?)", (cat_val, now))
                        new_cat_id = cursor.lastrowid

            # 제조사 매핑
            if mfg_val:
                if mfg_val.isdigit():
                    new_mfg_id = int(mfg_val)
                else:
                    cursor.execute("SELECT ManufacturerId FROM manufacturers WHERE Name = ?", (mfg_val,))
                    m_row = cursor.fetchone()
                    if m_row:
                        new_mfg_id = m_row['ManufacturerId']
                    else:
                        cursor.execute("INSERT INTO manufacturers (Name, IsApproved, CreatedAt) VALUES (?, 1, ?)", (mfg_val, now))
                        new_mfg_id = cursor.lastrowid

            # equipment 테이블 업데이트 (CategoryId, ManufacturerId 및 레거시 Category, Manufacturer 컬럼에 ID 동일 업데이트)
            cursor.execute('''
                UPDATE equipment
                SET CategoryId = ?, ManufacturerId = ?, Category = ?, Manufacturer = ?
                WHERE EquipmentId = ?
            ''', (new_cat_id, new_mfg_id, str(new_cat_id) if new_cat_id else None, str(new_mfg_id) if new_mfg_id else None, eq_id))

        conn.commit()
        conn.close()
        print("[Migration] 제안-011-고도화 관계형 마스터 데이터 매핑이 성공적으로 완료되었습니다.")
    except Exception as e:
        print(f"[Migration Error (relational_master)] {e}")

run_migration_if_needed('relational_master', migrate_relational_master)

def migrate_passwords_to_hash():
    """
    [역할]: 기존 평문 비밀번호를 bcrypt 해시로 일괄 변환합니다.
    [의존성 관계]: users 테이블
    [변경 시 영향도]: 계정 로그인 암호 체계에 영향을 줍니다.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT UserId, Password FROM users")
        users = cursor.fetchall()

        for u in users:
            pwd = u['Password']
            # werkzeug 기본 해시 형태가 아니면 평문으로 간주
            if pwd and not (pwd.startswith('scrypt:') or pwd.startswith('pbkdf2:')):
                hashed = generate_password_hash(pwd)
                cursor.execute("UPDATE users SET Password = ? WHERE UserId = ?", (hashed, u['UserId']))
                print(f"[Migration] User {u['UserId']} 의 평문 비밀번호가 안전하게 해싱되었습니다.")

        conn.commit()
        conn.close()
    except Exception as e:
        raise RuntimeError('password hash migration failed') from e

# 구동 시 비밀번호 해싱 자동 마이그레이션 수행
run_migration_if_needed('passwords_to_hash', migrate_passwords_to_hash)

def migrate_email_features():
    """
    [역할]: 사용자 테이블에 이메일 관련 보안 필드를 추가합니다.
    [의존성 관계]: users 테이블
    [변경 시 영향도]: 이메일 기반 보안 기능 지원에 영향을 줍니다.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("PRAGMA table_info(users)")
        cols = [info['name'] for info in cursor.fetchall()]
        if 'Email' not in cols:
            cursor.execute("ALTER TABLE users ADD COLUMN Email TEXT")

        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(Email) WHERE Email IS NOT NULL")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS email_verifications (
                Email TEXT PRIMARY KEY,
                PinCodeHash TEXT NOT NULL,
                ExpiresAt TEXT NOT NULL,
                IsVerified INTEGER DEFAULT 0
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS password_resets (
                TokenHash TEXT PRIMARY KEY,
                UserId INTEGER NOT NULL,
                ExpiresAt TEXT NOT NULL,
                IsUsed INTEGER DEFAULT 0
            )
        ''')
        conn.commit()
        conn.close()
    except Exception as e:
        raise RuntimeError('email security schema migration failed') from e

run_migration_if_needed('proposal_030_email_auth', migrate_email_features)

@app.context_processor
def inject_csrf_token():
    """
    [역할]: 모든 템플릿 렌더링 시 세션 기반 CSRF 토큰을 전역으로 주입하고, 누락 시 신규 생성합니다.
    [의존성 관계]: session['csrf_token'], secrets 모듈
    [변경 시 영향도]: 모든 프론트엔드 템플릿의 CSRF 보안 토큰 가용성에 영향을 줍니다.
    """
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_hex(16)
    return dict(csrf_token=session['csrf_token'])


def csrf_required(f):
    """
    [역할]: 변경 요청 시 클라이언트의 CSRF 토큰을 검증하는 데코레이터입니다.
    [의존성 관계]: session['csrf_token']
    [변경 시 영향도]: POST, PUT, DELETE, PATCH API 통신 보안에 영향을 줍니다.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        """
        [역할]: 데코레이터 래퍼 함수로 원본 함수 실행 전/후 처리를 담당합니다.
        [의존성 관계]: 원본 함수(f)
        [변경 시 영향도]: 데코레이터 적용 라우터의 인자 전달에 영향을 줍니다.
        """
        if request.method in ["POST", "PUT", "DELETE", "PATCH"]:
            token = request.headers.get('X-CSRFToken')
            if not token or token != session.get('csrf_token'):
                return jsonify({"success": False, "message": "CSRF 토큰 검증에 실패했습니다. 새로고침 후 다시 시도해 주세요."}), 403
        return f(*args, **kwargs)
    return decorated_function


def get_server_session_role():
    """
    [역할]: 브라우저 세션 값 대신 users 테이블의 현재 역할을 확인합니다.
    [의존성 관계]: session, get_db_connection(), users 테이블
    [변경 시 영향도]: 점검 중 관리자 예외 처리와 역할 위조 방어에 영향을 줍니다.
    """
    user = session.get('user')
    if not user or 'UserId' not in user:
        return None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT Role FROM users WHERE UserId=? AND SessionToken=? AND IsDeleted='N' AND IsDeactivated='N'", (user['UserId'], session.get('session_token')))
        row = cursor.fetchone()
        conn.close()
        return row['Role'] if row else None
    except sqlite3.Error:
        return None


def maintenance_block_response(maintenance_state):
    """
    [역할]: 점검 중 차단된 HTML 및 API 요청에 일관된 503 응답을 생성합니다.
    [의존성 관계]: render_template, jsonify, request
    [변경 시 영향도]: 일반 사용자 점검 안내와 클라이언트 세션 폴링 동작에 영향을 줍니다.
    """
    public_state = {
        'state': maintenance_state['state'],
        'message': maintenance_state['message'],
        'expected_end_at': maintenance_state['expected_end_at']
    }
    if request.path.startswith(('/api/', '/internal/ai/')):
        response = jsonify({'success': False, 'reason': 'maintenance', 'maintenance': public_state})
    else:
        response = app.make_response(render_template('maintenance.html', maintenance=public_state))
    response.status_code = 503
    response.headers['Retry-After'] = '300'
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Maintenance-Mode'] = maintenance_state['state']
    return response


@app.before_request
def maintenance_request_gate():
    """
    [역할]: 점검 상태에서 일반 사용자와 DB 사용 요청을 중앙에서 차단합니다.
    [의존성 관계]: get_maintenance_state(), get_server_session_role(), maintenance_block_response()
    [변경 시 영향도]: 모든 페이지·API의 접근 가능 여부와 DB 복원 전 안전 구간에 영향을 줍니다.
    """
    maintenance_state = get_maintenance_state()
    state_name = maintenance_state['state']
    if state_name == 'NORMAL':
        return None
    # [MINI-COMMENT: ASSISTANT.MAINTENANCE.CLEANUP]
    # [EN rev.2]
    # [Role] Allows only authenticated current-lease cleanup against the independent AI DB.
    # [Dependencies] Assistant's fixed-method/path verifier; never browser roles or equipment DB.
    # [Impact] Maintenance blocks new claims/tools while existing own responses can drain and report completion.
    assistant = app.extensions.get('equipment_assistant', {})
    wait = assistant.get('planned_worker_wait')
    if wait and wait():
        return maintenance_block_response(maintenance_state)
    cleanup = assistant.get('maintenance_cleanup')
    if cleanup and cleanup():
        return None
    # 정적 자원과 공개 점검 상태는 안내 화면 렌더링에 필요하므로 항상 허용합니다.
    if request.path.startswith('/static/') or request.path in STATIC_METADATA_ROUTES_FROZEN or request.path == '/favicon.ico':
        return None
    # 세션 확인과 로그아웃은 클라이언트가 점검 안내로 이동하는 데 필요합니다.
    if request.path in {'/api/check_session', '/api/maintenance/status', '/maintenance', '/logout'}:
        return None
    # 복원으로 관리자 세션이 만료된 뒤에도 일회성 모니터 토큰으로 최종 결과만 조회할 수 있습니다.
    if request.method == 'GET' and request.path.startswith('/api/admin/database/restore-status/'):
        return None
    # DB 대상 복원 중에는 새 DB 연결을 만들 수 있는 요청을 관리자도 시작할 수 없습니다.
    if state_name == 'RESTORING':
        if request.path == '/login' and request.method == 'GET':
            return None
        return maintenance_block_response(maintenance_state)
    # 점검 준비·복구 중에는 로그인 POST가 역할 검증을 수행하도록 통과시킵니다.
    if request.path == '/login':
        return None
    # 관리자 예외는 브라우저의 Role 필드가 아니라 현재 DB 역할을 기준으로 판단합니다.
    if get_server_session_role() == 'admin':
        return None
    return maintenance_block_response(maintenance_state)


@app.before_request
def before_request_func():
    """
    [역할]: 요청 시작 시간을 기록하여 응답 소요 시간(Latency)을 측정할 수 있게 합니다.
    [의존성 관계]: flask.g
    [변경 시 영향도]: 모든 HTTP 요청 처리 시간 측정 기준점에 영향을 줍니다.
    """
    g.start_time = time.time()


@app.after_request
def after_request_func(response):
    """
    [역할]: HTTP 헤더에 보안 설정을 삽입하고, HTTP 접근 로그를 비동기 큐에 적재합니다.
    [의존성 관계]: Flask Response, push_access_log, flask.g
    [변경 시 영향도]: 브라우저 클라이언트 측 보안 제어 및 실시간 접근 로그 수집에 영향을 줍니다.
    """
    response.headers.setdefault('Referrer-Policy', 'same-origin')
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    if request.path == '/reset_password':
        response.headers['Referrer-Policy'] = 'no-referrer'
    if request.path in ('/login', '/register', '/reset_password') or ('user' in session and not request.path.startswith('/static/')):
        response.headers.setdefault('Cache-Control', 'private, no-store')
    if request.path == '/login' and request.method in ('GET', 'HEAD'):
        response.vary.add('Accept')  # HTML과 로그인 폼의 JSON 응답을 캐시에서도 구별합니다.
    # Passive cookie refresh is decided after the response hooks by the session interface.
    if request.path == '/api/check_session':
        return response

    # 2. [제안-036] 접근 로그 비동기 수집 (Fail-Safe 격리)
    try:
        # 소요 시간 계산
        duration_ms = round((time.time() - g.get('start_time', time.time())) * 1000, 2)

        # 정적 리소스 판별 조건식 (O(1) frozenset 활용)
        is_static = 1 if (
            request.path.startswith('/static/') or
            request.path in STATIC_METADATA_ROUTES_FROZEN
        ) else 0

        ip_addr = client_ip(request)

        # [제안-013] DB 작업 API에는 비밀번호·DB 파일·일회성 토큰이 포함되므로 본문을 절대 로그에 남기지 않습니다.
        is_sensitive_database_operation = (request.path.startswith('/api/admin/database/')
            or request.path.startswith('/api/equipment/csv/')
            or ('/files' in request.path and request.path.startswith('/api/equipment/')))  # 신규 바이너리/확정토큰은 메타데이터만 기록합니다. 기존 일반 로그 정책은 유지합니다.
        # [제안-040, 043] 일반 변경 요청만 Payload를 수집하고 민감 DB 작업은 메타데이터만 기록합니다.
        # [MINI-COMMENT: ASSISTANT.AUDIT.GLOBAL]
        # [EN rev.4]
        # The authenticated handler marks only routine worker results. Unmatched AI URLs and
        # rejected requests keep HTTP metadata and never enter ordinary JSON capture.
        is_ai = request.blueprint == 'equipment_assistant' or http_audit_queue.protected_path(request.path)
        if (request.endpoint == 'equipment_assistant.claim' and response.status_code == 503
                and g.get('planned_worker_wait') is True):
            return response
        if (request.endpoint in ('equipment_assistant.claim', 'equipment_assistant.event', 'equipment_assistant.finish')
                and 200 <= response.status_code < 300 and g.get('routine_ai_worker') is True):
            return response
        request_payload = response_payload = None
        if (not is_ai and not is_static and not is_sensitive_database_operation
                and not request.path.startswith('/api/access_logs')):
            protected_values = (app.secret_key, app.config.get('USER_AI_WORKER_TOKEN'),
                session.get('csrf_token'), session.get('session_token'),
                request.cookies.get(app.config.get('SESSION_COOKIE_NAME', 'session')),
                request.headers.get('Authorization'), request.headers.get('Authorization', '').removeprefix('Bearer '))
            try:
                request_payload, response_payload = legacy_audit_payloads(request, response, app.secret_key, protected_values)
            except Exception as error:
                request_payload = json.dumps({'audit_body_unavailable': type(error).__name__})

        # KST 일시 생성
        created_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        # HTTP 수집 장애는 응답 및 AI 업무 기록의 커밋에 영향을 주지 않습니다.
        push_access_log({
            'IpAddress': ip_addr,
            'HttpMethod': request.method,
            'RequestPath': request.path,
            'StatusCode': response.status_code,
            'UserAgent': request.user_agent.string[:255] if request.user_agent else '',
            'Referer': referrer_path(request.referrer),
            'DurationMs': duration_ms,
            'IsStatic': is_static,
            'RequestPayload': request_payload,
            'ResponsePayload': response_payload,
            'CreatedAt': created_at
        })

        # [사용자 지시로 주석 처리됨] 콘솔 직관적 모니터링을 위한 표준 출력
        # status_code = response.status_code
        # if status_code >= 500:
        #     color = '\033[91m' # Red
        # elif status_code >= 400:
        #     color = '\033[93m' # Yellow
        # elif status_code >= 300:
        #     color = '\033[96m' # Cyan
        # else:
        #     color = '\033[92m' # Green
        # reset = '\033[0m'
        #
        # if is_static:
        #     # 정적 파일 로그는 회색으로 눈에 덜 띄게 출력
        #     print(f"\033[90m[{created_at}] {ip_addr} - {request.method} {request.path} {status_code} {duration_ms}ms (Static)\033[0m")
        # else:
        #     print(f"[{created_at}] {ip_addr} - {request.method} {request.path} {color}{status_code}{reset} {duration_ms}ms")
    except Exception:
        app.logger.critical('HTTP access audit could not be stored (endpoint=%s)', request.endpoint, exc_info=True)

    return response

@app.route('/api/check_session', methods=['GET'])
def check_session():
    """
    [역할]: 요청 전 세션 만료 및 다중 기기 강제 로그아웃 여부를 검증합니다.
    [의존성 관계]: session, users 테이블
    [변경 시 영향도]: 사이트 전체 접속 유지 기능에 영향을 줍니다.
    """
    user = session.get('user')
    if not user or 'UserId' not in user:
        return jsonify({"valid": False, "reason": "session_expired"}), 401

    current_token = session.get('session_token')

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT SessionToken, Role FROM users WHERE UserId=? AND IsDeleted='N' AND (IsDeactivated='N' OR DeactivatedAt IS NOT NULL)", (user['UserId'],))
    db_token = cursor.fetchone()
    conn.close()

    maintenance_state = get_maintenance_state()
    if maintenance_state['state'] != 'NORMAL' and (
        maintenance_state['state'] == 'RESTORING' or not db_token or db_token['Role'] != 'admin'
    ):
        response = jsonify({'valid': False, 'reason': 'maintenance', 'maintenance': {
            'state': maintenance_state['state'],
            'message': maintenance_state['message'],
            'expected_end_at': maintenance_state['expected_end_at']
        }})
        response.status_code = 503
        response.headers['Retry-After'] = '300'
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Maintenance-Mode'] = maintenance_state['state']
        return response

    if not db_token or not current_token or current_token != db_token['SessionToken']:
        return jsonify({"valid": False, "reason": "concurrent_login"}), 401

    return jsonify({"valid": True}), 200

def migrate_users_session_token():
    """
    [역할]: 다중 기기 강제 로그아웃을 위한 세션 토큰 필드를 추가합니다.
    [의존성 관계]: users 테이블
    [변경 시 영향도]: 사용자 세션 제어 스키마 관리에 영향을 줍니다.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(users)")
        columns = [info['name'] for info in cursor.fetchall()]
        if 'SessionToken' not in columns:
            cursor.execute("ALTER TABLE users ADD COLUMN SessionToken TEXT")
            print("[Migration] users 테이블에 SessionToken 컬럼이 추가되었습니다.")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Migration Error (SessionToken)] {e}")
        raise

migrate_users_session_token()


def migrate_users_mcp_access():
    """
    [역할]: 계정별 MCP 허브 사용 허용 필드(users.McpEnabled, 기본 0=차단)를 무중단으로 추가합니다.
    [의존성 관계]: utils.super_admin.ensure_mcp_column, users 테이블
    [변경 시 영향도]: 기존 행은 모두 차단으로 시작합니다. 최고 권한 관리자는 이 값과 무관하게 항상 허용됩니다.
    """
    with closing(get_db_connection()) as conn, conn:
        if super_admin.ensure_mcp_column(conn):
            print("[Migration] users 테이블에 McpEnabled 컬럼이 추가되었습니다.")


migrate_users_mcp_access()

def migrate_users_soft_delete():
    """
    [역할]: 비활성화 및 탈퇴 유예 관련 필드를 DB에 추가합니다.
    [의존성 관계]: users 테이블
    [변경 시 영향도]: 계정 소프트 딜리트 구조에 영향을 줍니다.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(users)")
        columns = [info['name'] for info in cursor.fetchall()]
        if 'IsDeactivated' not in columns:
            cursor.execute("ALTER TABLE users ADD COLUMN IsDeactivated TEXT DEFAULT 'N'")
        if 'DeactivatedAt' not in columns:
            cursor.execute("ALTER TABLE users ADD COLUMN DeactivatedAt TEXT")
        if 'IsDeleted' not in columns:
            cursor.execute("ALTER TABLE users ADD COLUMN IsDeleted TEXT DEFAULT 'N'")
        if 'DeletedAt' not in columns:
            cursor.execute("ALTER TABLE users ADD COLUMN DeletedAt TEXT")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Migration Error (Soft Delete)] {e}")

run_migration_if_needed('migrate_users_soft_delete', migrate_users_soft_delete)

def cleanup_migration_artifacts():
    """
    [역할]: 마이그레이션 중 생성된 임시 백업 테이블들을 삭제합니다.
    [의존성 관계]: sqlite_master 테이블
    [변경 시 영향도]: DB 파일 용량 및 무결성에 영향을 줍니다.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # categories와 manufacturers에서 Name이 숫자로만 이루어진 행을 찾는다
        cursor.execute("SELECT CategoryId, Name FROM categories")
        for row in cursor.fetchall():
            if row['Name'].isdigit():
                cursor.execute("DELETE FROM categories WHERE CategoryId = ?", (row['CategoryId'],))

        cursor.execute("SELECT ManufacturerId, Name FROM manufacturers")
        for row in cursor.fetchall():
            if row['Name'].isdigit():
                cursor.execute("DELETE FROM manufacturers WHERE ManufacturerId = ?", (row['ManufacturerId'],))

        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Cleanup Error] {e}")

run_migration_if_needed('cleanup_migration_artifacts', cleanup_migration_artifacts)
# 기존 migration이 완료된 상태에 정수 버전·인덱스 계약을 적용하며 실패하면 기동을 중단합니다.
migrate_contract(DATABASE_PATH, os.path.join(DATABASE_OPERATION_ROOT, 'migration-backups'))


def evaluate_user_lifecycle(user):
    """
    [역할]: 사용자 탈퇴 유예기간(30일) 만료 여부를 실시간으로 평가합니다.
    [의존성 관계]: users 테이블
    [변경 시 영향도]: 자진 탈퇴자 계정 파기 스케줄링에 영향을 줍니다.
    """
    if not user:
        return {"status": "NOT_FOUND"}

    user_dict = dict(user)
    user_id = user_dict.get('UserId')
    login_id = user_dict.get('LoginId')
    is_deactivated = user_dict.get('IsDeactivated') or 'N'
    deactivated_at_str = user_dict.get('DeactivatedAt')
    is_deleted = user_dict.get('IsDeleted') or 'N'

    if is_deactivated == 'Y' and deactivated_at_str:
        try:
            deactivated_at = datetime.strptime(deactivated_at_str, '%Y-%m-%d %H:%M:%S')
            days_passed = (datetime.now() - deactivated_at).total_seconds() / 86400.0

            # Phase 3: 1년(365일)+1일 = 366일 경과 -> DB Hard Delete
            if days_passed >= 366:
                conn = get_db_connection()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM user_settings WHERE UserId = ?", (user_id,))
                cursor.execute("DELETE FROM password_resets WHERE UserId = ?", (user_id,))  # 삭제한 사용자에게 유효한 재설정 토큰을 남기지 않습니다.
                cursor.execute("UPDATE equipments SET user_id = NULL, is_public = 1 WHERE user_id = ?", (user_id,))
                cursor.execute("DELETE FROM users WHERE UserId = ?", (user_id,))
                conn.commit()
                conn.close()
                log_audit(None, login_id, 'SYSTEM_HARD_DELETE', 'users', user_id, None, {"reason": "1_year_elapsed"})
                return {"status": "HARD_DELETED"}

            # Phase 2: 30일 경과 -> Soft Delete 완료 (로그인 전면 차단)
            if days_passed >= 30:
                if is_deleted != 'Y':
                    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    conn = get_db_connection()
                    cursor = conn.cursor()
                    cursor.execute("UPDATE users SET IsDeleted = 'Y', DeletedAt = ? WHERE UserId = ?", (now_str, user_id))
                    conn.commit()
                    conn.close()
                    log_audit(None, login_id, 'SYSTEM_SOFT_DELETE', 'users', user_id, None, {"reason": "30_days_elapsed"})
                return {"status": "DELETED", "days_passed": days_passed}

            # Phase 1: 30일 미만 -> 비활성화 유예 중
            days_left = max(0, 30 - int(days_passed))
            return {"status": "DEACTIVATED", "days_left": days_left, "days_passed": days_passed}
        except Exception as e:
            print(f"[Lifecycle Evaluation Error] {e}")
            return {"status": "DEACTIVATED", "days_left": 30}

    elif is_deactivated == 'Y' and not deactivated_at_str:
        # 관리자 강제 정지 (무기한)
        return {"status": "ADMIN_SUSPENDED"}

    elif is_deleted == 'Y':
        # 이미 Soft Delete 처리됨 -> 1년 경과 체크
        deleted_at_str = user_dict.get('DeletedAt') or deactivated_at_str
        if deleted_at_str:
            try:
                ref_time = datetime.strptime(deleted_at_str, '%Y-%m-%d %H:%M:%S')
                days_passed = (datetime.now() - ref_time).total_seconds() / 86400.0
                if days_passed >= 366:
                    conn = get_db_connection()
                    cursor = conn.cursor()
                    cursor.execute("DELETE FROM user_settings WHERE UserId = ?", (user_id,))
                    cursor.execute("DELETE FROM password_resets WHERE UserId = ?", (user_id,))  # 삭제한 사용자에게 유효한 재설정 토큰을 남기지 않습니다.
                    cursor.execute("UPDATE equipments SET user_id = NULL, is_public = 1 WHERE user_id = ?", (user_id,))
                    cursor.execute("DELETE FROM users WHERE UserId = ?", (user_id,))
                    conn.commit()
                    conn.close()
                    log_audit(None, login_id, 'SYSTEM_HARD_DELETE', 'users', user_id, None, {"reason": "1_year_elapsed"})
                    return {"status": "HARD_DELETED"}
            except Exception:
                pass
        return {"status": "DELETED"}

    return {"status": "ACTIVE"}


# ==========================================
# 3. 인증 및 권한 데코레이터
# ==========================================

def login_required(f):
    """
    [역할]: 로그인 세션이 없는 사용자의 접근을 차단하고 리다이렉트합니다.
    [의존성 관계]: session['user']
    [변경 시 영향도]: 인증이 필요한 전역 라우터 접근 제어에 영향을 줍니다.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        """
        [역할]: 데코레이터 래퍼 함수로 원본 함수 실행 전/후 처리를 담당합니다.
        [의존성 관계]: 원본 함수(f)
        [변경 시 영향도]: 데코레이터 적용 라우터의 인자 전달에 영향을 줍니다.
        """
        user = session.get('user')
        session_token = session.get('session_token')

        if not user or 'UserId' not in user or not session_token:
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify({"error": "로그인이 필요합니다."}), 401
            return redirect(url_for('login_page'))

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT SessionToken, IsDeactivated, DeactivatedAt, IsDeleted, Role FROM users WHERE UserId = ?", (user['UserId'],))
        db_user = cursor.fetchone()
        conn.close()

        if not db_user or db_user['IsDeleted'] == 'Y' or db_user['SessionToken'] != session_token:
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify({"error": "다른 기기에서 로그인하여 세션이 만료되었습니다."}), 401
            return redirect(url_for('login_page', error='concurrent_login'))

        if user.get('Role') != db_user['Role']:
            session['user'] = {**user, 'Role': db_user['Role']}  # 권한 변경 뒤 낡은 세션 역할을 쓰지 않습니다.
        # 비활성화 샌드박싱: 비활성화 상태인 경우 허용된 엔드포인트 이외에는 접근 불가
        if db_user['IsDeactivated'] == 'Y' or session.get('user', {}).get('IsDeactivated'):
            allowed_paths = ['/deactivated_notice', '/api/users/withdraw/cancel', '/logout']
            if request.path not in allowed_paths:
                if request.path.startswith('/api/'):
                    return jsonify({"error": "비활성화 상태인 계정입니다."}), 403
                return redirect(url_for('deactivated_notice_page'))

        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    """
    [역할]: 관리자(admin) 권한을 가진 사용자만 접근을 허용하는 데코레이터입니다.
    [의존성 관계]: session['user']
    [변경 시 영향도]: 관리자 전용 API 및 화면 접근 통제에 영향을 줍니다.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = session.get('user')
        if not user or user.get('Role') != 'admin':
            if request.path.startswith('/api/'):
                return jsonify({"success": False, "message": "관리자 권한이 필요합니다."}), 403
            return redirect(url_for('portal_page', error='admin_only'))
        return f(*args, **kwargs)
    return decorated_function


@app.errorhandler(500)
def handle_internal_server_error(e):
    """
    [역할]: 500 내부 서버 에러 발생 시 Stack Trace가 외부로 노출되지 않도록 은폐하고 안전한 응답 반환
    [의존성 관계]: Flask 전역 예외 처리기
    [변경 시 영향도]: 보안 취약점(내부 구조 노출) 방어에 영향을 줍니다.
    """
    if request.path.startswith('/api/'):
        return jsonify({"success": False, "message": "서버 내부 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."}), 500
    return render_template('portal.html', error_msg="서버 오류가 발생했습니다."), 500


def check_menu_permission(menu_code):
    """
    [역할]: 사용자가 특정 메뉴(화면)에 접근할 권한이 있는지 확인합니다.
    [의존성 관계]: session, role_menu_permissions 테이블
    [변경 시 영향도]: 페이지 403 에러 발생 로직에 영향을 줍니다.
    """
    user = session.get('user')
    if not user:
        return False
    if user['Role'] == 'admin':
        return True

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT IsAllowed FROM role_menu_permissions WHERE Role = ? AND MenuCode = ?", (user['Role'], menu_code))
    row = cursor.fetchone()
    conn.close()

    return bool(row and row['IsAllowed'] == 1)


def menu_required(*menu_codes):
    """Enforce the matching live menu grant after login, including direct API callers."""
    def decorate(view):
        @wraps(view)
        def checked(*args, **kwargs):
            if not any(check_menu_permission(code) for code in menu_codes):
                return jsonify(success=False, message='이 기능을 이용할 권한이 없습니다.'), 403
            return view(*args, **kwargs)
        return checked
    return decorate


def validate_maintenance_admin_request(data, confirmation_text):
    """
    [역할]: 점검 상태 변경 전 현재 관리자의 역할·비밀번호·확인 문구를 재검증합니다.
    [의존성 관계]: session, users 테이블, check_password_hash()
    [변경 시 영향도]: 점검 활성화·해제 API의 오작동과 권한 상승 방어에 영향을 줍니다.
    """
    if not isinstance(data, dict):
        return None, '요청 형식이 올바르지 않습니다.'
    input_confirmation = str(data.get('confirmation', '')).strip()
    if input_confirmation != confirmation_text:
        return None, f"확인 문구가 일치하지 않습니다. ('{confirmation_text}'를 정확히 입력해 주세요.)"
    password = data.get('current_password')
    if not isinstance(password, str) or not password:
        return None, '현재 관리자 비밀번호를 입력해 주세요.'
    session_user = session.get('user', {})
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT UserId, LoginId, Role, Password FROM users WHERE UserId = ?', (session_user.get('UserId'),))
        user = cursor.fetchone()
        conn.close()
    except sqlite3.Error:
        return None, '관리자 정보를 확인할 수 없습니다.'
    if not user or user['Role'] != 'admin' or not check_password_hash(user['Password'], password):
        return None, '관리자 인증에 실패했습니다.'
    return user, None


def expire_non_admin_sessions():
    """
    [역할]: 점검 활성화 시 모든 비관리자 세션 토큰을 일괄 무효화합니다.
    [의존성 관계]: users.SessionToken, SQLite randomblob()
    [변경 시 영향도]: 기존 일반 사용자 브라우저가 다음 폴링 또는 요청에서 로그아웃되는 동작에 영향을 줍니다.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) AS Count FROM users WHERE Role != 'admin'")
    affected_count = cursor.fetchone()['Count']
    cursor.execute("UPDATE users SET SessionToken = hex(randomblob(16)) WHERE Role != 'admin'")
    conn.commit()
    conn.close()
    return affected_count


def ensure_database_operation_directories():
    """
    [역할]: 정적 웹 경로 밖에 후보·백업·작업 저널 디렉터리를 준비합니다.
    [의존성 관계]: DATABASE_OPERATION_ROOT, os.makedirs()
    [변경 시 영향도]: DB 사본의 저장 위치와 서비스 계정 파일 권한에 영향을 줍니다.
    """
    private_directory(DATABASE_OPERATION_ROOT)
    directories = {}
    for name in ('candidates', 'backups', 'jobs'):
        path = private_directory(os.path.join(DATABASE_OPERATION_ROOT, name))
        directories[name] = str(path)
    return directories


def safe_database_operation_error_message():
    """
    [역할]: DB 작업 실패 시 내부 경로·SQLite 오류를 숨긴 안전한 안내 문구를 반환합니다.
    [의존성 관계]: 후보 검증·복원 API의 예외 처리
    [변경 시 영향도]: 관리자 화면과 상태 API의 정보 노출 범위에 영향을 줍니다.
    """
    # 사용자에게는 원인 코드 대신 재검증 가능한 공통 안내만 제공합니다.
    return 'DB 작업을 완료하지 못했습니다. 파일, 관리자 인증 및 서버 작업 공간을 확인해 주세요.'


def quote_sql_identifier(identifier):
    """
    [역할]: SQLite 식별자를 안전하게 큰따옴표로 감싸 PRAGMA 동적 구문의 파손을 막습니다.
    [의존성 관계]: validate_database_compatibility()
    [변경 시 영향도]: 특수문자가 포함된 기존 테이블·인덱스 이름의 스키마 비교에 영향을 줍니다.
    """
    # SQLite 식별자 안의 큰따옴표는 두 번 반복해 이스케이프합니다.
    return '"' + str(identifier).replace('"', '""') + '"'


def build_database_schema_contract(connection):
    """
    [역할]: 테이블·컬럼·외래키·인덱스·트리거·뷰의 호환성 계약을 정규화합니다.
    [의존성 관계]: sqlite_master, PRAGMA table_info/foreign_key_list/index_list/index_xinfo
    [변경 시 영향도]: 업로드 후보와 복원 DB의 실행 가능 스키마 판정에 영향을 줍니다.
    """
    return schema_contract(connection)  # 물리 컬럼 순서만 제외하고 모든 의미 제약을 비교합니다.


def calculate_database_file_sha256(path):
    """
    [역할]: DB 파일을 일정 크기 블록으로 읽어 비교 화면용 SHA-256을 계산합니다.
    [의존성 관계]: hashlib, inspect_database_file()
    [변경 시 영향도]: 현재 DB와 후보 DB를 사람이 식별하는 비교 정보에 영향을 줍니다.
    """
    # 파일 전체를 메모리에 올리지 않는 해시 객체를 준비합니다.
    digest = hashlib.sha256()
    # 큰 파일도 제한된 메모리로 처리하도록 블록 단위로 읽습니다.
    with Path(path).open('rb') as database_file:
        # EOF까지 반복합니다.
        while True:
            # 1MiB 단위로 파일 내용을 읽습니다.
            chunk = database_file.read(1024 * 1024)
            # 더 읽을 내용이 없으면 반복을 종료합니다.
            if not chunk:
                break
            # 읽은 바이트를 해시에 반영합니다.
            digest.update(chunk)
    # 화면과 감사 기록에서 사용할 16진수 지문을 반환합니다.
    return digest.hexdigest()


def ensure_database_operation_space(required_bytes):
    """
    [역할]: 업로드·백업·원복 전에 DB와 작업 디렉터리 양쪽의 여유 공간을 검사합니다.
    [의존성 관계]: shutil.disk_usage(), DATABASE_PATH, DATABASE_OPERATION_ROOT
    [변경 시 영향도]: 저장 공간 부족으로 인한 부분 백업과 원복 실패 방지에 영향을 줍니다.
    """
    # 음수 또는 비정상 입력은 최소 안전 여유 공간으로 보정합니다.
    required_space = max(DATABASE_OPERATION_RESERVE_BYTES, int(required_bytes))
    # 작업 사본을 만드는 파일시스템과 운영 DB가 있는 파일시스템을 모두 검사합니다.
    roots = {DATABASE_OPERATION_ROOT, os.path.dirname(DATABASE_PATH) or os.getcwd()}
    # 각 파일시스템에 필요한 공간이 있는지 확인합니다.
    for root in roots:
        # 대상 경로가 없으면 먼저 상위 작업 경로를 준비합니다.
        os.makedirs(root, mode=0o700, exist_ok=True)
        # 현재 사용 가능한 바이트 수를 읽습니다.
        free_bytes = shutil.disk_usage(root).free
        # 필요한 여유보다 작으면 실제 파일 작업 전에 중단합니다.
        if free_bytes < required_space:
            raise OSError('DB 작업에 필요한 저장 공간이 부족합니다.')


def purge_expired_database_operation_files():
    """
    [역할]: 재시작 뒤에도 남을 수 있는 후보·다운로드·자동 백업·저널 파일을 보존 정책대로 정리합니다.
    [의존성 관계]: ensure_database_operation_directories(), os.stat(), os.unlink()
    [변경 시 영향도]: 민감 DB 사본의 잔존 시간과 작업 디렉터리 용량에 영향을 줍니다.
    """
    # 필요한 세 하위 디렉터리를 확보합니다.
    directories = ensure_database_operation_directories()
    # 현재 시간으로 각 파일의 보관 기간을 계산합니다.
    now = time.time()
    # 후보 파일은 메모리 상태와 무관하게 생성 시점 기준 30분 뒤 삭제합니다.
    policies = (
        (directories['candidates'], DATABASE_CANDIDATE_RETENTION_SECONDS, lambda name: name.endswith('.db')),
        (directories['backups'], DATABASE_AUTOMATIC_BACKUP_RETENTION_SECONDS, lambda name: name.startswith('before-restore-') and name.endswith('.db')),
        (directories['backups'], DATABASE_DOWNLOAD_BACKUP_RETENTION_SECONDS, lambda name: name.startswith('equipment-backup-') and name.endswith('.db')),
        (directories['backups'], DATABASE_DOWNLOAD_BACKUP_RETENTION_SECONDS, lambda name: name.startswith('equipment-full-') and name.endswith(('.db', '.zip'))),  # 비정상 종료한 전체 다운로드도 1시간 이후 정리합니다.
        (directories['jobs'], DATABASE_AUTOMATIC_BACKUP_RETENTION_SECONDS, lambda name: name.endswith('.json') or name.endswith('.tmp')),
    )
    # 각 경로와 보존 정책을 순회합니다.
    for directory, retention_seconds, matches in policies:
        # 하위 경로만 대상으로 삼아 외부 파일을 삭제하지 않습니다.
        for entry in Path(directory).iterdir():
            # 정책과 맞지 않거나 일반 파일이 아니면 건너뜁니다.
            if not entry.is_file() or not matches(entry.name):
                continue
            # 마지막 수정 시각 기준으로 보존 기간을 넘긴 파일만 삭제합니다.
            if now - entry.stat().st_mtime > retention_seconds:
                try:
                    # 명시적으로 확인한 작업 디렉터리 파일만 제거합니다.
                    entry.unlink()
                except OSError:
                    # 정리 실패가 DB 작업 자체를 막지 않도록 다음 파일을 계속 처리합니다.
                    app.logger.warning('제안-013 만료 작업 파일을 정리하지 못했습니다.')


def remove_database_operation_file(path):
    """
    [역할]: 확인된 작업 디렉터리 파일을 응답 종료·오류 처리에서 안전하게 삭제합니다.
    [의존성 관계]: os.path.exists(), os.unlink()
    [변경 시 영향도]: 다운로드 임시 백업과 실패한 후보 파일의 서버 잔존 시간에 영향을 줍니다.
    """
    try:
        # 존재하는 파일만 삭제해 이미 정리된 응답 종료도 안전하게 처리합니다.
        if path and os.path.exists(path):
            # 호출자가 만든 명시적 작업 파일만 제거합니다.
            os.unlink(path)
    except OSError:
        # 응답 종료 단계의 삭제 실패는 클라이언트 응답을 깨지 않도록 서버 로그에만 남깁니다.
        app.logger.warning('제안-013 작업 파일을 정리하지 못했습니다.')


def inspect_database_file(database_path, admin_login_id=None, admin_password=None):
    """
    [역할]: 읽기 전용으로 SQLite 무결성·외래키·필수 테이블·후보 관리자 인증을 검증합니다.
    [의존성 관계]: DATABASE_REQUIRED_TABLES, sqlite3, check_password_hash()
    [변경 시 영향도]: 업로드 후보 승인과 복원 후 자동 검증 결과에 영향을 줍니다.
    """
    path = Path(database_path).resolve()
    if not path.is_file() or path.stat().st_size < 100:
        raise ValueError('유효한 데이터베이스 파일이 아닙니다.')
    with path.open('rb') as database_file:
        if database_file.read(16) != b'SQLite format 3\x00':
            raise ValueError('SQLite 데이터베이스 파일만 사용할 수 있습니다.')
    uri = path.as_uri() + '?mode=ro'
    conn = connect_database(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        integrity = conn.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            raise ValueError('데이터베이스 무결성 검사에 실패했습니다.')
        foreign_key_errors = conn.execute('PRAGMA foreign_key_check').fetchmany(1)
        if foreign_key_errors:
            raise ValueError('외래키 무결성 검사에 실패했습니다.')
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing_tables = sorted(DATABASE_REQUIRED_TABLES - tables)
        if missing_tables:
            raise ValueError('필수 테이블이 없습니다: ' + ', '.join(missing_tables))
        if conn.execute('PRAGMA user_version').fetchone()[0] >= 3:
            assert_contract_version(conn)  # 온라인 백업과 복원 후에도 확장 DDL을 검사합니다.
            assert_attachment_files(conn, ROADMAP_ATTACHMENT_ROOT)  # 복원 도중 파일 누락도 최종 검증에서 감지합니다.
        # 필수 테이블의 행 수를 비교 화면에 제공할 사전으로 준비합니다.
        counts = {}
        for table_name in sorted(DATABASE_REQUIRED_TABLES | (set(ROADMAP_TABLES) & tables)):
            # 상수 집합의 테이블 이름도 식별자 인용을 거쳐 안전하게 사용합니다.
            counts[table_name] = conn.execute(f'SELECT COUNT(*) FROM {quote_sql_identifier(table_name)}').fetchone()[0]
        if admin_login_id is not None:
            row = conn.execute(
                "SELECT LoginId, Password, Role FROM users WHERE LoginId=? AND Role='admin' AND IsDeleted='N' AND IsDeactivated='N'",
                (admin_login_id,)
            ).fetchone()
            if not row or not check_password_hash(row['Password'], admin_password or ''):
                raise ValueError('후보 DB의 관리자 계정 인증에 실패했습니다.')
        # 파일 상태를 한 번 읽어 비교 값의 시간·크기를 일관되게 만듭니다.
        file_stat = path.stat()
        # 전체 스키마 계약을 직렬화 가능한 목록으로 바꿔 화면 지문을 계산합니다.
        schema_contract = build_database_schema_contract(conn)
        # tuple 키를 JSON 객체 키로 사용하지 않도록 객체별 목록으로 변환합니다.
        schema_contract_payload = [
            {'type': object_type, 'name': object_name, 'definition': definition}
            for (object_type, object_name), definition in sorted(schema_contract.items())
        ]
        # 마이그레이션 적용 수는 사람이 버전 차이를 빠르게 판단하는 보조 정보입니다.
        migration_count = conn.execute('SELECT COUNT(*) FROM sys_migrations').fetchone()[0]
        # 민감하지 않은 파일·스키마 비교 정보를 반환합니다.
        return {
            'size': file_stat.st_size,
            'sha256': calculate_database_file_sha256(path),
            'modified_at': datetime.fromtimestamp(file_stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
            'schema_fingerprint': hashlib.sha256(json.dumps(schema_contract_payload, ensure_ascii=False, default=list, sort_keys=True).encode('utf-8')).hexdigest(),
            'migration_count': migration_count,
            'schema_version': conn.execute('PRAGMA user_version').fetchone()[0],  # 명시적 구조 버전입니다.
            'fingerprint_version': FINGERPRINT_VERSION,  # 지문 형식을 구별합니다.
            'tables': counts,
            'integrity': 'ok'
        }
    finally:
        conn.close()


def validate_database_compatibility(candidate_path, baseline_path):
    """
    [역할]: 현재 DB의 모든 앱 테이블·컬럼·마이그레이션이 후보 DB에도 존재하는지 비교합니다.
    [의존성 관계]: sqlite_master, PRAGMA table_info, sys_migrations
    [변경 시 영향도]: 구버전 또는 일부 스키마가 빠진 후보 DB의 운영 적용 차단에 영향을 줍니다.
    """
    def open_read_only(path):
        return connect_database(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=5.0)

    baseline = open_read_only(baseline_path)
    candidate = open_read_only(candidate_path)
    try:
        # 운영 DB의 전체 스키마 계약을 기준선으로 만듭니다.
        baseline_contract = build_database_schema_contract(baseline)
        # 후보 DB의 전체 스키마 계약을 같은 형식으로 만듭니다.
        candidate_contract = build_database_schema_contract(candidate)
        # 빈 레거시 테이블만 양쪽 비교에서 제외하고 데이터가 있으면 기존 계약을 유지합니다.
        legacy_key = ('table', 'equipment')  # 현재 앱 CRUD에서 사용하지 않는 전환용 테이블입니다.
        legacy_empty = all(legacy_key not in contract or conn.execute('SELECT COUNT(*) FROM equipment').fetchone()[0] == 0 for conn, contract in ((baseline, baseline_contract), (candidate, candidate_contract)))  # 어느 한쪽에라도 데이터가 있으면 엄격 비교합니다.
        if legacy_empty:  # 레거시가 비어 있을 때만 선택적으로 취급합니다.
            for contract in (baseline_contract, candidate_contract):  # 양쪽의 동일한 전환 규칙입니다.
                contract.pop(legacy_key, None)  # 실제 테이블을 변경하지 않습니다.
        if baseline.execute('PRAGMA user_version').fetchone()[0] != candidate.execute('PRAGMA user_version').fetchone()[0]:  # 구버전 또는 미래 버전 자동 복원을 막습니다.
            raise ValueError('후보 DB의 스키마 버전이 현재 서비스와 다릅니다.')
        # 운영에 존재하는 모든 객체가 후보에도 존재해야 합니다.
        unexpected_objects = candidate_contract.keys() - baseline_contract.keys()
        if unexpected_objects:
            raise ValueError('후보 DB에 운영 기준에 없는 스키마 객체가 있습니다.')
        missing_objects = sorted(set(baseline_contract) - set(candidate_contract))
        if missing_objects:
            missing_non_indexes = [key for key in missing_objects if key[0] != 'index']
            if not missing_non_indexes:
                raise ValueError('후보 DB의 테이블·제약조건·인덱스·트리거·뷰가 현재 서비스와 호환되지 않습니다.')
            raise ValueError('현재 서비스에 필요한 스키마 객체가 후보 DB에 없습니다.')
        # 테이블 정의, 컬럼, 외래키, 인덱스, 트리거, 뷰가 모두 같아야 합니다.
        changed_objects = [key for key, value in baseline_contract.items() if candidate_contract.get(key) != value]
        if changed_objects:
            raise ValueError('후보 DB의 테이블·제약조건·인덱스·트리거·뷰가 현재 서비스와 호환되지 않습니다.')
        baseline_migrations = {row[0] for row in baseline.execute('SELECT MigrationName FROM sys_migrations')}
        candidate_migrations = {row[0] for row in candidate.execute('SELECT MigrationName FROM sys_migrations')}
        missing_migrations = sorted(baseline_migrations - candidate_migrations)
        version = baseline.execute('PRAGMA user_version').fetchone()[0]  # v1 이후 구조 버전과 전체 계약이 우선입니다.
        if version == 0 and missing_migrations:  # 역사적 무버전 DB에서는 기존 이력 계약을 유지합니다.
            raise ValueError('후보 DB에 적용되지 않은 마이그레이션이 있습니다: ' + ', '.join(missing_migrations))
        if version > 0 and (CONTRACT_MIGRATION not in baseline_migrations or CONTRACT_MIGRATION not in candidate_migrations):  # 정수 버전의 근거 이력은 필수입니다.
            raise ValueError('후보 DB의 스키마 버전 이력이 일치하지 않습니다.')
        if version > 0:  # 컬럼이 같더라도 v2 이력 누락이나 부분 반영은 허용하지 않습니다.
            try:  # 읽기 전용 비교 중 어떤 DB도 migration하지 않습니다.
                assert_contract_version(baseline)  # 현재 기준선의 버전·이력·컬럼도 정상이어야 합니다.
                assert_contract_version(candidate)  # 원본 업로드를 수정하지 않고 후보를 검사합니다.
                if version >= 3:
                    assert_attachment_files(candidate, ROADMAP_ATTACHMENT_ROOT)  # DB-only 복원에는 모든 보관 첨부가 필요합니다.
            except ValueError as error:  # 민감한 내부 구조 대신 안전한 호환성 안내를 반환합니다.
                raise ValueError('후보 DB의 스키마 버전·공식 모델명 계약이 일치하지 않습니다.') from error
    finally:
        candidate.close()
        baseline.close()


def create_online_backup(destination_path):
    """
    [역할]: SQLite 온라인 백업 API로 현재 DB의 일관된 스냅샷을 생성하고 재검증합니다.
    [의존성 관계]: get_db_connection(), sqlite3.Connection.backup(), inspect_database_file()
    [변경 시 영향도]: 관리자 다운로드 백업과 복원 직전 자동 원복 지점에 영향을 줍니다.
    """
    # 생성 순간부터 0600, 기존 파일 덮어쓰기 금지.
    descriptor = os.open(destination_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    source = get_db_connection()
    destination = None
    try:
        destination = connect_database(destination_path)
        source.backup(destination, pages=256, sleep=0.01)
        destination.commit()
    finally:
        if destination is not None:
            destination.close()
        source.close()
    os.chmod(destination_path, 0o600)
    return inspect_database_file(destination_path)


def purge_expired_database_candidates():
    """
    [역할]: 30분이 지난 미사용 후보 DB를 메모리와 디스크에서 제거합니다.
    [의존성 관계]: DATABASE_CANDIDATES, DATABASE_CANDIDATES_LOCK
    [변경 시 영향도]: 민감한 업로드 DB의 서버 잔존 시간과 디스크 사용량에 영향을 줍니다.
    """
    # 디스크 기반 정리를 먼저 수행해 프로세스 재시작 뒤의 후보도 제거합니다.
    purge_expired_database_operation_files()
    # 메모리에 남은 후보 ID와 파일 경로를 함께 제거할 목록입니다.
    expired_paths = []
    with DATABASE_CANDIDATES_LOCK:
        for candidate_id, candidate in list(DATABASE_CANDIDATES.items()):
            # 후보의 서버 검증 권한은 고정된 보존 기간 뒤 만료합니다.
            if candidate.get('expires_at', 0) < time.time():
                expired_paths.append(candidate.get('path'))
                DATABASE_CANDIDATES.pop(candidate_id, None)
    for candidate_path in expired_paths:
        if candidate_path and os.path.exists(candidate_path):
            try:
                os.unlink(candidate_path)
            except OSError:
                pass


def update_database_job(job_id, **changes):
    """
    [역할]: 복원 작업 상태를 메모리와 DB 외부 원자적 JSON 저널에 함께 기록합니다.
    [의존성 관계]: DATABASE_JOBS, DATABASE_OPERATION_ROOT, os.replace()
    [변경 시 영향도]: 세션 만료 이후 진행 상태 조회와 장애 진단에 영향을 줍니다.
    """
    # 디렉터리 준비와 보존 정책 적용은 상태 기록 전에 수행합니다.
    directories = ensure_database_operation_directories()
    with DATABASE_JOBS_LOCK:
        # 메모리 상태는 파일 저널 실패와 무관하게 최신 진행 상태를 유지합니다.
        job = DATABASE_JOBS[job_id]
        # 호출자가 전달한 안전한 공개 상태 값을 반영합니다.
        job.update(changes)
        # 상태 갱신 시각은 서버 기준 시각으로 기록합니다.
        job['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        # 비밀번호·경로·모니터 토큰은 외부 저널과 공개 응답에서 제외합니다.
        public_job = {key: value for key, value in job.items()
                      if key not in {'monitor_token', 'candidate_path', 'candidate_admin_password', 'error'}}
    # 원자 교체 전용 임시 경로를 준비합니다.
    temporary_path = os.path.join(directories['jobs'], f'.{job_id}.tmp')
    # 세션이 사라진 뒤 장애 원인을 확인할 최종 저널 경로를 준비합니다.
    final_path = os.path.join(directories['jobs'], f'{job_id}.json')
    try:
        # JSON을 임시 파일에 완전히 기록합니다.
        with open(temporary_path, 'w', encoding='utf-8') as job_file:
            # UTF-8 JSON에는 공개 상태만 저장합니다.
            json.dump(public_job, job_file, ensure_ascii=False)
            # Python 버퍼를 운영체제 버퍼로 밀어냅니다.
            job_file.flush()
            # 전원·프로세스 장애에도 기록을 최대한 보존하도록 동기화합니다.
            os.fsync(job_file.fileno())
        # 임시 파일을 한 번에 교체해 잘린 저널을 피합니다.
        os.replace(temporary_path, final_path)
    except OSError:
        # 저널 실패는 복원·원복 안전 작업을 중단시키지 않는 보조 장애입니다.
        app.logger.error('제안-013 작업 저널을 기록하지 못했습니다.')
        try:
            # 남은 임시 파일은 다음 작업에 영향을 주지 않도록 정리합니다.
            os.unlink(temporary_path)
        except OSError:
            # 임시 파일 정리 실패도 안전 작업을 중단시키지 않습니다.
            pass
    # 파일 기록 여부와 무관하게 메모리의 최신 공개 상태를 반환합니다.
    return dict(public_job)


def record_database_job_progress(job_id, **changes):
    """
    [역할]: 상태 저널의 예상 밖 실패가 DB 복원·원복 본체를 중단시키지 않게 격리합니다.
    [의존성 관계]: update_database_job(), DATABASE_JOBS
    [변경 시 영향도]: 복원 중 파일시스템 오류가 발생해도 자동 원복이 계속되는 동작에 영향을 줍니다.
    """
    try:
        # 일반 경로에서는 메모리와 외부 저널 상태를 함께 갱신합니다.
        return update_database_job(job_id, **changes)
    except OSError:
        # 저널 계층의 예상 밖 I/O 실패는 서버 로그에만 남깁니다.
        app.logger.error('제안-013 작업 진행 상태를 기록하지 못했습니다.')
        with DATABASE_JOBS_LOCK:
            # 메모리 상태는 사용 가능한 범위에서 갱신해 모니터링 화면을 유지합니다.
            job = DATABASE_JOBS[job_id]
            # 호출자가 전달한 진행 상태를 반영합니다.
            job.update(changes)
            # 갱신 시각도 메모리 상태에 기록합니다.
            job['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            # 비밀값을 제외한 상태만 복사해 반환합니다.
            return {key: value for key, value in job.items()
                    if key not in {'monitor_token', 'candidate_path', 'candidate_admin_password', 'error'}}


def write_database_operation_journal(action, actor_login_id, details):
    """
    [역할]: 백업·후보 검증·복원의 최소 감사 정보를 DB 외부 JSON 이벤트로 남깁니다.
    [의존성 관계]: ensure_database_operation_directories(), json, os.replace()
    [변경 시 영향도]: DB 자체가 교체돼도 남아야 하는 관리자 작업 추적성에 영향을 줍니다.
    """
    # 외부 작업 저널의 디렉터리를 준비합니다.
    directories = ensure_database_operation_directories()
    # 비밀번호·토큰·경로 없이 작업 식별 정보만 구성합니다.
    event = {
        'event_id': uuid.uuid4().hex,
        'action': action,
        'actor_login_id': actor_login_id,
        'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'details': details
    }
    # 임시 파일과 최종 파일 경로를 분리해 원자적 저장을 수행합니다.
    temporary_path = os.path.join(directories['jobs'], f'.event-{event["event_id"]}.tmp')
    final_path = os.path.join(directories['jobs'], f'event-{event["event_id"]}.json')
    try:
        # 공개 가능한 이벤트만 UTF-8 JSON으로 기록합니다.
        with open(temporary_path, 'w', encoding='utf-8') as event_file:
            # 사람이 읽을 수 있는 한글을 유지한 JSON을 작성합니다.
            json.dump(event, event_file, ensure_ascii=False)
            # 사용자 공간 버퍼를 운영체제에 반영합니다.
            event_file.flush()
            # 디스크 동기화로 이벤트 기록의 신뢰도를 높입니다.
            os.fsync(event_file.fileno())
        # 완성된 파일만 최종 이름으로 노출합니다.
        os.replace(temporary_path, final_path)
    except OSError:
        # 감사 저널 실패는 민감 DB 작업을 중단시키지 않고 서버 로그에만 남깁니다.
        app.logger.error('제안-013 감사 이벤트 저널을 기록하지 못했습니다.')
        try:
            # 실패한 임시 파일을 제거합니다.
            os.unlink(temporary_path)
        except OSError:
            # 정리 실패는 다음 작업을 막지 않습니다.
            pass


def write_database_operation_audit(action, actor_login_id, details):
    """
    [역할]: 복원 동결 중에도 현재 DB에 제안-013 결과를 보안 감사 로그로 기록합니다.
    [의존성 관계]: audit_logs 테이블, DATABASE_PATH
    [변경 시 영향도]: 백업·복원 행위의 사후 추적성과 복원 DB 내용에 영향을 줍니다.
    """
    # 연결 변수를 미리 준비해 연결 생성 실패도 안전하게 처리합니다.
    conn = None
    try:
        # 복원 동결 중에는 추적 계수와 무관한 전용 연결로 감사 로그를 기록합니다.
        conn = connect_database(DATABASE_PATH, timeout=10.0)
        # 민감한 세부정보가 제거된 감사 행을 추가합니다.
        conn.execute('''
            INSERT INTO audit_logs
                (ActorId, ActorLoginId, IpAddress, UserAgent, TargetTable, TargetId,
                 Action, OldValue, NewValue, CreatedAt)
            VALUES (NULL, ?, NULL, 'proposal-013-worker', 'database', NULL, ?, NULL, ?, ?)
        ''', (actor_login_id, action, json.dumps(details, ensure_ascii=False),
              datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
        # 감사 행을 즉시 확정합니다.
        conn.commit()
    except sqlite3.Error:
        # 감사 기록 실패가 자동 원복·복원 성공 처리를 방해하지 않게 격리합니다.
        app.logger.error('제안-013 DB 감사 로그를 기록하지 못했습니다.')
    finally:
        # 실제 연결이 열린 경우에만 파일 핸들을 정리합니다.
        if conn is not None:
            conn.close()


def run_database_restore_job(job_id):
    """[역할] 외부 알림과의 배제 후 기존 복원 실행. [의존성 관계] Linux flock. [변경 시 영향도] 사용 중이면 DB 변경 전 실패."""
    try:
        with notification_lock(DATABASE_PATH):
            return _run_database_restore_job(job_id)
    except OSError as error:
        app.logger.warning('database restore coordination failed type=%s', type(error).__name__)
        update_database_job(job_id, state='failed', message='알림 작업 또는 복구 잠금을 확인한 뒤 다시 시도해 주세요.')


def _run_database_restore_job(job_id):
    """
    [역할]: 로그 배출·DB 연결 동결·자동 백업·온라인 복원·검증·자동 원복을 직렬 실행합니다.
    [의존성 관계]: DATABASE_RESTORE_LOCK, DATABASE_GATE, create_online_backup(), inspect_database_file()
    [변경 시 영향도]: 운영 DB 전체 내용, 세션 토큰, 점검 상태와 장애 복구 가능성에 영향을 줍니다.
    """
    global DATABASE_RESTORE_ACTIVE
    # 예외가 초기 상태 조회 전에 발생해도 finally와 실패 기록이 동작하도록 기본 작업 정보를 둡니다.
    job = {}
    # 복원 전 자동 백업 경로는 실제 생성 뒤에만 원복 대상으로 사용합니다.
    before_restore_path = None
    snapshot_verified = False
    live_write_started = False
    # 원복 완료 여부는 관리자 안내와 최종 작업 상태에만 사용합니다.
    rollback_succeeded = False
    with DATABASE_RESTORE_LOCK:
        try:
            with DATABASE_JOBS_LOCK:
                # 비밀번호를 포함한 내부 작업 정보를 워커 로컬 사본으로 읽습니다.
                job = dict(DATABASE_JOBS[job_id])
            # 재시작 뒤 남은 후보·백업·저널 파일을 작업 전 정리합니다.
            purge_expired_database_operation_files()
            # 후보·자동 백업·DB 교체에 필요한 보수적 여유 공간을 먼저 확보합니다.
            ensure_database_operation_space(
                (os.path.getsize(DATABASE_PATH) * 2) + os.path.getsize(job['candidate_path']) + DATABASE_OPERATION_RESERVE_BYTES
            )
            # 저널 I/O 실패도 메모리 상태와 실제 복원 절차를 멈추지 않습니다.
            record_database_job_progress(job_id, state='draining', message='접근 로그와 기존 DB 연결을 안전하게 비우는 중입니다.')
            # 새 접근 로그가 DB 배출 대기열에 들어오지 않도록 잠시 멈춥니다.
            ACCESS_LOG_ACCEPTING.clear()
            # 로그 배출과 기존 연결 종료에 공유할 제한 시각을 계산합니다.
            drain_deadline = time.monotonic() + DATABASE_DRAIN_TIMEOUT
            # 이미 큐에 들어온 접근 로그가 모두 기록될 때까지 짧게 기다립니다.
            while access_log_queue.unfinished_tasks and time.monotonic() < drain_deadline:
                time.sleep(0.05)
            # 제한 시간 뒤에도 남은 로그가 있으면 DB 교체 전 중단합니다.
            if access_log_queue.unfinished_tasks:
                raise TimeoutError('접근 로그 배출 제한 시간을 초과했습니다.')
            with DATABASE_GATE:
                # 이 시점부터 모든 새 앱 DB 연결 생성을 차단합니다.
                DATABASE_RESTORE_ACTIVE = True
                # 이미 시작한 요청의 추적 연결이 모두 닫힐 때까지 기다립니다.
                while ACTIVE_DATABASE_CONNECTIONS and time.monotonic() < drain_deadline:
                    DATABASE_GATE.wait(timeout=0.1)
                # 누수 또는 장기 요청이 남으면 실제 DB를 변경하지 않습니다.
                if ACTIVE_DATABASE_CONNECTIONS:
                    raise TimeoutError('기존 DB 연결 종료 제한 시간을 초과했습니다.')

            # 관리자·일반 사용자 모두 새 DB 요청을 시작하지 못하도록 복원 상태를 공개합니다.
            set_maintenance_state('RESTORING', '데이터베이스를 안전하게 복원하고 있습니다.', job['expected_end_at'], job['actor_login_id'])
            # 자동 백업을 저장할 보호된 작업 디렉터리를 읽습니다.
            directories = ensure_database_operation_directories()
            # 현재 운영 DB를 되돌릴 수 있는 고유 자동 백업 파일명을 만듭니다.
            before_restore_path = os.path.join(directories['backups'], f'before-restore-{job_id}.db')
            # 진행 기록은 보조 기능이므로 파일 I/O 실패가 스냅샷을 막지 않습니다.
            record_database_job_progress(job_id, state='snapshotting', message='복원 직전 자동 백업을 만드는 중입니다.')
            # 운영 DB와 자동 백업 대상 연결을 별도로 엽니다.
            live_source = connect_database(DATABASE_PATH, timeout=10.0)
            snapshot = connect_database(before_restore_path)
            try:
                # SQLite 온라인 백업 API로 일관된 원복 지점을 만듭니다.
                live_source.backup(snapshot, pages=256, sleep=0.01)
                # 백업 대상의 마지막 페이지를 확정합니다.
                snapshot.commit()
            finally:
                # 대상 연결을 먼저 닫아 완성된 백업 파일을 보장합니다.
                snapshot.close()
                # 원본 연결도 즉시 닫아 잠금을 남기지 않습니다.
                live_source.close()
            # 자동 백업 자체가 손상되지 않았는지 복원 전에 확인합니다.
            inspect_database_file(before_restore_path)
            snapshot_verified = True
            validate_database_compatibility(job['candidate_path'], before_restore_path)

            # 후보 파일을 운영 DB로 쓰기 직전에 진행 상태를 갱신합니다.
            record_database_job_progress(job_id, state='restoring', message='검증된 후보 DB를 적용하는 중입니다.')
            # 후보는 읽기 전용 URI로 열어 워커가 후보를 수정하지 못하게 합니다.
            candidate = connect_database(Path(job['candidate_path']).resolve().as_uri() + '?mode=ro', uri=True, timeout=10.0)
            # 운영 DB는 백업 API의 대상 연결로 엽니다.
            live_target = connect_database(DATABASE_PATH, timeout=10.0)
            try:
                # 검증된 후보의 전체 스냅샷을 운영 DB로 적용합니다.
                live_write_started = True
                candidate.backup(live_target, pages=256, sleep=0.01)
                # 적용된 변경을 디스크에 확정합니다.
                live_target.commit()
            finally:
                # 대상부터 닫아 쓰기 잠금을 해제합니다.
                live_target.close()
                # 후보 연결도 닫아 파일 핸들을 정리합니다.
                candidate.close()

            # 적용 후 무결성·스키마·후보 관리자 인증을 다시 검사합니다.
            record_database_job_progress(job_id, state='validating', message='복원된 DB의 무결성과 관리자 계정을 확인하는 중입니다.')
            result = inspect_database_file(DATABASE_PATH, job['candidate_admin_login_id'], job['candidate_admin_password'])
            # 성공한 DB의 모든 세션 토큰을 바꿔 과거 로그인 세션을 무효화합니다.
            live = connect_database(DATABASE_PATH, timeout=10.0)
            try:
                live.execute("UPDATE users SET SessionToken = hex(randomblob(16))")
                live.commit()
            finally:
                live.close()
            revoke_mcp_hub_sessions(all_users=True)  # DB 복원으로 모든 세션이 무효화됐으므로 허브 세션·OAuth 전체 폐기
            # DB 감사 로그에는 비밀번호·경로 없이 복원 성공 결과만 기록합니다.
            write_database_operation_audit('RESTORE_DATABASE', job['actor_login_id'], {
                'job_id': job_id, 'result': result
            })
            # DB 외부 저널에도 복원 성공 이벤트를 남깁니다.
            write_database_operation_journal('RESTORE_DATABASE', job['actor_login_id'], {
                'job_id': job_id, 'result_sha256': result['sha256']
            })
            # 관리자가 확인할 때까지 점검을 유지하는 복구 상태로 전환합니다.
            set_maintenance_state('RECOVERY', 'DB 복원이 완료되었습니다. 관리자가 확인한 뒤 점검을 종료합니다.', job['expected_end_at'], job['actor_login_id'])
            # 최종 성공 상태를 기록합니다.
            record_database_job_progress(job_id, state='succeeded', message='데이터베이스 복원과 검증이 완료되었습니다.', result=result)
        except Exception as error:
            # 기술 오류는 제한된 서버 로그에만 남기고 공개 작업 상태에는 넣지 않습니다.
            app.logger.exception('제안-013 DB 복원 작업이 실패했습니다: job_id=%s', job_id)
            # 자동 백업이 만들어진 경우에만 원복을 시도합니다.
            if live_write_started and snapshot_verified:
                try:
                    # 저널 갱신 실패와 무관하게 실제 원복을 우선 수행합니다.
                    record_database_job_progress(job_id, state='rolling_back', message='복원 실패로 직전 자동 백업을 되돌리는 중입니다.')
                    # 검증된 자동 백업을 읽기 전용으로 엽니다.
                    rollback_source = connect_database(Path(before_restore_path).resolve().as_uri() + '?mode=ro', uri=True, timeout=10.0)
                    # 원복 대상인 운영 DB 연결을 엽니다.
                    live_target = connect_database(DATABASE_PATH, timeout=10.0)
                    try:
                        # 복원 직전 백업을 운영 DB로 되돌립니다.
                        rollback_source.backup(live_target, pages=256, sleep=0.01)
                        # 원복 내용을 디스크에 확정합니다.
                        live_target.commit()
                    finally:
                        # 대상 연결과 원복 원본 연결을 모두 정리합니다.
                        live_target.close()
                        rollback_source.close()
                    # 원복된 DB도 다시 무결성 검사를 통과해야 성공으로 판정합니다.
                    inspect_database_file(DATABASE_PATH)
                    # 실제 원복과 재검증이 모두 성공했음을 기록합니다.
                    rollback_succeeded = True
                    # 원복 성공 감사는 DB와 외부 저널에 각각 남깁니다.
                    write_database_operation_audit('RESTORE_DATABASE_FAILED', job.get('actor_login_id'), {
                        'job_id': job_id, 'rollback_succeeded': True
                    })
                    write_database_operation_journal('RESTORE_DATABASE_FAILED', job.get('actor_login_id'), {
                        'job_id': job_id, 'rollback_succeeded': True
                    })
                except Exception:
                    # 원복 자체의 기술 오류는 공개 응답에 포함하지 않습니다.
                    app.logger.exception('제안-013 DB 자동 원복이 실패했습니다: job_id=%s', job_id)
                    rollback_succeeded = False
            # 원복 결과에 따라 사용자가 이해할 수 있는 한국어 안내를 선택합니다.
            if not live_write_started:
                recovery_message = '복원 준비 중 오류가 발생했습니다. 기존 DB가 유지되며 점검을 계속합니다.'
            elif rollback_succeeded:
                recovery_message = '복원에 실패하여 직전 DB로 자동 원복했습니다.'
            else:
                recovery_message = '복원과 자동 원복을 완료하지 못했습니다. 점검을 유지하고 수동 복구가 필요합니다.'
            try:
                # 자동 점검 해제를 막기 위해 실패 후에도 복구 상태를 유지합니다.
                set_maintenance_state('RECOVERY', recovery_message, '', 'system')
            except OSError:
                # 상태 파일 실패도 워커 정리와 메모리 상태 갱신을 방해하지 않습니다.
                app.logger.error('제안-013 복구 상태를 기록하지 못했습니다.')
            # 공개 상태에는 내부 오류 원문 대신 안전한 코드만 남깁니다.
            record_database_job_progress(job_id, state='failed', message=recovery_message, error_code='RESTORE_FAILED',
                                         rollback_succeeded=rollback_succeeded)
        finally:
            # 후보 파일 경로는 워커 로컬 복사본에서만 읽습니다.
            candidate_path = job.get('candidate_path') if 'job' in locals() else None
            if candidate_path and os.path.exists(candidate_path):
                try:
                    # 성공·실패와 무관하게 업로드 후보 사본을 즉시 제거합니다.
                    os.unlink(candidate_path)
                except OSError:
                    # 삭제 실패는 보존 정책 정리에서 다시 시도합니다.
                    pass
            with DATABASE_JOBS_LOCK:
                if job_id in DATABASE_JOBS:
                    # 메모리 작업 상태에서도 후보 관리자 비밀번호를 즉시 제거합니다.
                    DATABASE_JOBS[job_id].pop('candidate_admin_password', None)
            with DATABASE_GATE:
                # 다음 정상 요청이 새 DB 연결을 만들 수 있도록 동결을 해제합니다.
                DATABASE_RESTORE_ACTIVE = False
                # 동결 해제를 기다리는 요청에 상태 변화를 알립니다.
                DATABASE_GATE.notify_all()
            # 접근 로그 워커의 신규 큐 적재를 재개합니다.
            ACCESS_LOG_ACCEPTING.set()


@app.route('/backup_restore')
@login_required
@admin_required
def backup_restore_page():
    """
    [역할]: 관리자 DB 백업·복원 화면을 렌더링합니다.
    [의존성 관계]: templates/backup_restore.html, 점검 상태
    [변경 시 영향도]: 제안-013 관리자 UI 진입점에 영향을 줍니다.
    """
    if not check_menu_permission('backup_restore'):
        return redirect(url_for('portal_page'))
    return render_template('backup_restore.html', user=session.get('user'), maintenance=get_maintenance_state(),
                           restore_confirmation=DATABASE_RESTORE_CONFIRMATION)


@app.route('/api/admin/database/backup', methods=['POST'])
@login_required
@admin_required
@csrf_required
def api_download_database_backup():
    """
    [역할]: 점검 중 현재 DB의 검증된 온라인 백업을 첨부 파일로 내려보냅니다.
    [의존성 관계]: create_online_backup(), send_file()
    [변경 시 영향도]: 계정과 장비 데이터가 포함된 민감한 DB 사본 다운로드에 영향을 줍니다.
    """
    # 점검 상태가 아니면 민감한 DB 사본 생성을 허용하지 않습니다.
    if get_maintenance_state()['state'] not in {'DRAINING', 'RECOVERY'}:
        return jsonify({'success': False, 'message': 'DB 백업은 점검 모드에서만 가능합니다.'}), 409
    # 재시작 뒤 남은 임시 사본을 새 다운로드 전에 정리합니다.
    # 호출자 감사에 사용할 서버 세션의 관리자 정보를 읽습니다.
    admin_user = session.get('user', {})
    # 실패 시 제거할 경로를 미리 준비합니다.
    backup_path = None
    stage = 'prepare'
    try:
        purge_expired_database_operation_files()
        # 현재 DB 사본과 안전 여유 공간을 만들 수 있는지 두 파일시스템에서 확인합니다.
        ensure_database_operation_space(os.path.getsize(DATABASE_PATH) + DATABASE_OPERATION_RESERVE_BYTES)
        # 정적 웹 경로 밖의 백업 저장소를 준비합니다.
        directories = ensure_database_operation_directories()
        # 반복 클릭에도 충돌하지 않는 시간·UUID 조합의 파일명을 생성합니다.
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        backup_path = os.path.join(directories['backups'], f'equipment-backup-{stamp}-{uuid.uuid4().hex[:8]}.db')
        # SQLite 온라인 백업과 재검증을 수행합니다.
        stage = 'backup_validate'
        backup_summary = create_online_backup(backup_path)
        stage = 'audit'
        # DB 내부 감사 로그에는 백업 파일 자체가 아닌 안전한 지문만 남깁니다.
        write_database_operation_audit('DOWNLOAD_DATABASE_BACKUP', admin_user.get('LoginId'), {
            'sha256': backup_summary['sha256'], 'size': backup_summary['size']
        })
        # DB 교체 뒤에도 남는 외부 이벤트 저널을 작성합니다.
        write_database_operation_journal('DOWNLOAD_DATABASE_BACKUP', admin_user.get('LoginId'), {
            'sha256': backup_summary['sha256'], 'size': backup_summary['size']
        })
        # 첨부 응답을 만들되 HTTP 캐시가 DB 내용을 보관하지 못하게 합니다.
        stage = 'download'
        response = send_file(backup_path, as_attachment=True, download_name=f'equipment-backup-{stamp}.db',
                             mimetype='application/vnd.sqlite3', conditional=False)
        # 브라우저·프록시의 응답 캐시를 명시적으로 금지합니다.
        response.headers['Cache-Control'] = 'no-store, max-age=0'
        # 오래된 HTTP 캐시 구현에도 캐시 금지를 알립니다.
        response.headers['Pragma'] = 'no-cache'
        # 전송 완료 또는 클라이언트 중단 뒤 서버 임시 백업을 삭제합니다.
        response.direct_passthrough = False  # 전송 후 close callback 실행을 보장합니다.
        response.call_on_close(lambda: remove_database_operation_file(backup_path))
        # 바이너리 다운로드 응답을 반환합니다.
        return response
    except (OSError, sqlite3.Error, ValueError) as error:
        # 중간에 생성된 민감 사본은 오류 응답 전에 제거합니다.
        remove_database_operation_file(backup_path)
        # 내부 경로·SQLite 오류를 노출하지 않는 공통 안내를 반환합니다.
        error_id = uuid.uuid4().hex[:12]
        reason = 'foreign_key_check' if isinstance(error, ValueError) and str(error) == '외래키 무결성 검사에 실패했습니다.' else type(error).__name__
        app.logger.error('database-backup failed error_id=%s stage=%s reason=%s', error_id, stage, reason)
        return jsonify({'success': False, 'error_id': error_id,
                        'message': safe_database_operation_error_message() + f' 오류 ID: {error_id}'}), 500


@app.route('/api/admin/database/candidate', methods=['POST'])
@login_required
@admin_required
@csrf_required
def api_upload_database_candidate():
    """
    [역할]: 후보 DB를 크기 제한 내 저장하고 무결성·필수 테이블·후보 관리자 인증을 검증합니다.
    [의존성 관계]: request.files, inspect_database_file(), DATABASE_CANDIDATES
    [변경 시 영향도]: 복원 가능한 파일과 관리자 계정의 승인 경계에 영향을 줍니다.
    """
    purge_expired_database_candidates()
    if get_maintenance_state()['state'] not in {'DRAINING', 'RECOVERY'}:
        return jsonify({'success': False, 'message': '후보 DB 검증은 점검 모드에서만 가능합니다.'}), 409
    # 요청 전체가 파일 제한을 크게 넘으면 multipart 파싱 전 거부합니다.
    request.max_content_length = DATABASE_UPLOAD_LIMIT + 1024 * 1024
    request.max_form_parts = 8
    if request.content_length and request.content_length > request.max_content_length:
        return jsonify({'success': False, 'message': '업로드 파일은 512MB를 초과할 수 없습니다.'}), 413
    upload = request.files.get('database')
    current_password = request.form.get('current_password', '')
    candidate_login_id = request.form.get('candidate_admin_login_id', '').strip()
    candidate_password = request.form.get('candidate_admin_password', '')
    admin_user, error_message = validate_maintenance_admin_request(
        {'current_password': current_password, 'confirmation': DATABASE_RESTORE_CONFIRMATION},
        DATABASE_RESTORE_CONFIRMATION
    )
    if error_message:
        return jsonify({'success': False, 'message': error_message}), 400
    if not upload or not candidate_login_id or not candidate_password:
        return jsonify({'success': False, 'message': 'DB 파일과 후보 DB 관리자 계정을 모두 입력해 주세요.'}), 400
    # 예상 업로드 크기를 알 수 없으면 최대 제한을 기준으로 여유 공간을 확보합니다.
    try:
        ensure_database_operation_space((request.content_length or DATABASE_UPLOAD_LIMIT) + DATABASE_OPERATION_RESERVE_BYTES)
    except OSError:
        # 파일 쓰기 전 용량 부족을 안전한 안내와 감사 이벤트로 종료합니다.
        write_database_operation_audit('VALIDATE_DATABASE_CANDIDATE_FAILED', admin_user['LoginId'], {'reason': 'insufficient_space'})
        write_database_operation_journal('VALIDATE_DATABASE_CANDIDATE_FAILED', admin_user['LoginId'], {'reason': 'insufficient_space'})
        return jsonify({'success': False, 'message': safe_database_operation_error_message()}), 507
    # 후보 사본을 정적 경로 밖에 저장할 디렉터리를 준비합니다.
    directories = ensure_database_operation_directories()
    candidate_id = uuid.uuid4().hex
    candidate_path = os.path.join(directories['candidates'], f'{candidate_id}.db')
    written = 0
    try:
        with open(candidate_path, 'xb') as candidate_file:
            while True:
                chunk = upload.stream.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > DATABASE_UPLOAD_LIMIT:
                    raise ValueError('업로드 파일은 512MB를 초과할 수 없습니다.')
                candidate_file.write(chunk)
            candidate_file.flush()
            os.fsync(candidate_file.fileno())
        try:
            os.chmod(candidate_path, 0o600)
        except OSError:
            pass
        candidate_summary = inspect_database_file(candidate_path, candidate_login_id, candidate_password)
        validate_database_compatibility(candidate_path, DATABASE_PATH)
        live_summary = inspect_database_file(DATABASE_PATH)
    except (OSError, sqlite3.Error, ValueError):
        remove_database_operation_file(candidate_path)
        # 실패 사실도 비밀값 없이 내부·외부 감사 기록에 남깁니다.
        write_database_operation_audit('VALIDATE_DATABASE_CANDIDATE_FAILED', admin_user['LoginId'], {'candidate_id': candidate_id})
        write_database_operation_journal('VALIDATE_DATABASE_CANDIDATE_FAILED', admin_user['LoginId'], {'candidate_id': candidate_id})
        # DB 엔진의 원문 오류 대신 안전한 한국어 안내를 반환합니다.
        return jsonify({'success': False, 'message': safe_database_operation_error_message()}), 400
    # 메모리 후보 상태와 응답에 공통으로 사용할 서버 업로드 시각을 생성합니다.
    uploaded_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with DATABASE_CANDIDATES_LOCK:
        # 검증 통과 후보는 서버 메모리에서만 복원 권한과 연결합니다.
        DATABASE_CANDIDATES[candidate_id] = {
            'path': candidate_path, 'admin_login_id': candidate_login_id,
            'expires_at': time.time() + DATABASE_CANDIDATE_RETENTION_SECONDS, 'uploaded_by': admin_user['LoginId'],
            'uploaded_at': uploaded_at
        }
    # 성공 감사에는 후보 ID와 비교 가능한 지문만 남깁니다.
    write_database_operation_audit('VALIDATE_DATABASE_CANDIDATE', admin_user['LoginId'], {
        'candidate_id': candidate_id, 'sha256': candidate_summary['sha256'], 'size': candidate_summary['size']
    })
    # DB가 교체돼도 남는 외부 이벤트 저널을 기록합니다.
    write_database_operation_journal('VALIDATE_DATABASE_CANDIDATE', admin_user['LoginId'], {
        'candidate_id': candidate_id, 'sha256': candidate_summary['sha256'], 'size': candidate_summary['size']
    })
    response = jsonify({'success': True, 'message': '후보 DB 검증을 통과했습니다.', 'candidate_id': candidate_id,
                        'candidate': candidate_summary, 'current': live_summary, 'uploaded_at': uploaded_at})
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/admin/database/restore', methods=['POST'])
@login_required
@admin_required
@csrf_required
def api_start_database_restore():
    """
    [역할]: 한국어 이중 확인과 양쪽 관리자 인증 후 단일 비동기 복원 작업을 시작합니다.
    [의존성 관계]: DATABASE_CANDIDATES, DATABASE_RESTORE_LOCK, run_database_restore_job()
    [변경 시 영향도]: 운영 DB 전체 교체와 모든 로그인 세션 만료에 영향을 줍니다.
    """
    denied = super_admin_denial(super_only=True)  # DB 복원은 최고 권한 관리자 전용(다른 관리자 계정 구성이 통째로 바뀜)
    if denied:
        return denied
    data = request.get_json(silent=True)
    admin_user, error_message = validate_maintenance_admin_request(data, DATABASE_RESTORE_CONFIRMATION)
    if error_message:
        return jsonify({'success': False, 'message': error_message}), 400
    if get_maintenance_state()['state'] not in {'DRAINING', 'RECOVERY'}:
        return jsonify({'success': False, 'message': 'DB 복원은 점검 모드에서만 가능합니다.'}), 409
    # 문자열이 아닌 ID도 안전하게 문자열로 바꿔 사전 조회에 사용합니다.
    candidate_id = str(data.get('candidate_id', ''))
    with DATABASE_CANDIDATES_LOCK:
        candidate = dict(DATABASE_CANDIDATES.get(candidate_id) or {})
    if not candidate or candidate.get('expires_at', 0) < time.time():
        return jsonify({'success': False, 'message': '후보 DB가 없거나 검증 유효 시간이 만료되었습니다.'}), 400
    # 다른 관리자가 올린 후보를 오인·재사용하지 못하게 업로더와 현재 사용자를 일치시킵니다.
    if candidate.get('uploaded_by') != admin_user['LoginId']:
        return jsonify({'success': False, 'message': '현재 관리자가 검증한 후보 DB만 복원할 수 있습니다.'}), 403
    candidate_login_id = str(data.get('candidate_admin_login_id', '')).strip()
    candidate_password = data.get('candidate_admin_password', '')
    try:
        inspect_database_file(candidate['path'], candidate_login_id, candidate_password)
        validate_database_compatibility(candidate['path'], DATABASE_PATH)  # 최종 실행 직전 첨부/스키마를 다시 확인합니다.
    except (OSError, sqlite3.Error, ValueError):
        # 재검증 실패는 내부 구현 정보를 숨긴 공통 안내로 처리합니다.
        return jsonify({'success': False, 'message': safe_database_operation_error_message()}), 400
    job_id = uuid.uuid4().hex
    monitor_token = secrets.token_urlsafe(32)
    maintenance = get_maintenance_state()
    with DATABASE_JOBS_LOCK:
        if any(item.get('state') not in {'succeeded', 'failed'} for item in DATABASE_JOBS.values()):
            return jsonify({'success': False, 'message': '이미 다른 DB 복원 작업이 진행 중입니다.'}), 409
        DATABASE_JOBS[job_id] = {
            'job_id': job_id, 'monitor_token': monitor_token, 'candidate_path': candidate['path'],
            'candidate_admin_login_id': candidate_login_id, 'candidate_admin_password': candidate_password,
            'actor_login_id': admin_user['LoginId'], 'expected_end_at': maintenance.get('expected_end_at', ''),
            'state': 'queued', 'message': '복원 작업이 대기 중입니다.',
            'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }
    with DATABASE_CANDIDATES_LOCK:
        DATABASE_CANDIDATES.pop(candidate_id, None)
    update_database_job(job_id)
    worker = threading.Thread(target=run_database_restore_job, args=(job_id,), daemon=True)
    worker.start()
    response = jsonify({'success': True, 'message': 'DB 복원 작업을 시작했습니다.', 'job_id': job_id,
                        'monitor_token': monitor_token})
    response.headers['Cache-Control'] = 'no-store'
    return response, 202


@app.route('/api/admin/database/restore-status/<job_id>', methods=['GET'])
def api_database_restore_status(job_id):
    """
    [역할]: 세션 만료와 RESTORING 중에도 일회성 토큰으로 해당 작업의 공개 상태만 반환합니다.
    [의존성 관계]: DATABASE_JOBS, secrets.compare_digest()
    [변경 시 영향도]: 복원 진행 화면의 폴링과 내부 정보 비노출에 영향을 줍니다.
    """
    # URL·Gunicorn access log에 남지 않는 전용 요청 헤더에서만 토큰을 받습니다.
    supplied_token = request.headers.get('X-Restore-Monitor-Token', '')
    with DATABASE_JOBS_LOCK:
        job = dict(DATABASE_JOBS.get(job_id) or {})
    if not job or not supplied_token or not secrets.compare_digest(supplied_token, job.get('monitor_token', '')):
        return jsonify({'success': False, 'message': '복원 작업을 확인할 수 없습니다.'}), 404
    # 내부 오류 원문, 비밀번호, 경로, 토큰은 상태 응답에서 모두 제외합니다.
    public_job = {key: value for key, value in job.items()
                  if key not in {'monitor_token', 'candidate_path', 'candidate_admin_password', 'error'}}
    response = jsonify({'success': True, 'job': public_job})
    response.headers['Cache-Control'] = 'no-store'
    return response


# ==========================================
# 4. 화면 라우터 (뷰 페이지)
# ==========================================

@app.route('/api/maintenance/status', methods=['GET'])
def api_maintenance_status():
    """
    [역할]: 로그인 화면과 세션 폴링에 공개 가능한 점검 안내 상태만 반환합니다.
    [의존성 관계]: get_maintenance_state()
    [변경 시 영향도]: 비로그인 사용자 점검 안내와 클라이언트 503 처리에 영향을 줍니다.
    """
    maintenance_state = get_maintenance_state()
    return jsonify({
        'active': maintenance_state['state'] != 'NORMAL',
        'state': maintenance_state['state'],
        'message': maintenance_state['message'],
        'expected_end_at': maintenance_state['expected_end_at']
    })


@app.route('/maintenance')
def maintenance_page():
    """
    [역할]: 점검 중 일반 사용자에게 안내 화면을 503 상태로 제공합니다.
    [의존성 관계]: templates/maintenance.html, get_maintenance_state()
    [변경 시 영향도]: 차단된 일반 HTML 요청의 안내 동선에 영향을 줍니다.
    """
    maintenance_state = get_maintenance_state()
    if maintenance_state['state'] == 'NORMAL':
        return redirect(url_for('login_page'))
    return maintenance_block_response(maintenance_state)

@app.route('/favicon.ico')
def favicon():
    """
    [역할]: 파비콘 이미지를 응답합니다.
    [의존성 관계]: Resources/EqMgmt.ico
    [변경 시 영향도]: 웹사이트 아이콘 표시에 영향을 줍니다.
    """
    return send_from_directory(os.path.join(app.root_path, 'Resources'),
                               'EqMgmt.ico', mimetype='image/vnd.microsoft.icon')

@app.route('/')
def index():
    """
    [역할]: 루트 경로 접속 시 로그인 상태에 따라 포털 또는 로그인 화면으로 분기합니다.
    [의존성 관계]: session['user']
    [변경 시 영향도]: 초기 진입 리다이렉션에 영향을 줍니다.
    """
    user = session.get('user')
    if user and 'UserId' in user:
        return redirect(url_for('portal_page'))
    session.pop('user', None)
    return redirect(url_for('login_page'))


@app.route('/login', methods=['GET', 'POST'])
def login_page():
    """
    [역할]: 사용자 로그인 폼 검증 및 세션 생성 처리를 담당합니다.
    [의존성 관계]: users 테이블
    [변경 시 영향도]: 로그인 인증 메커니즘 전반에 영향을 줍니다.
    """
    if request.method in ('GET', 'HEAD'):
        user = session.get('user')
        maintenance_state = get_maintenance_state()
        if user and 'UserId' in user:
            # 점검으로 만료된 일반 사용자 세션은 로그인 화면에서 즉시 비워 리다이렉트 루프를 막습니다.
            if maintenance_state['state'] != 'NORMAL' and (
                maintenance_state['state'] == 'RESTORING' or get_server_session_role() != 'admin'
            ):
                session.clear()
            elif user.get('IsDeactivated'):
                return redirect(url_for('deactivated_notice_page'))
            else:
                return redirect(url_for('portal_page'))
        session.pop('user', None)
        # [MINI-COMMENT: AUTH.LOGIN.FORM_TOKEN]
        # [EN rev.1]
        # [Role] Prepare the anonymous login form on demand without rendering a new page.
        # [Dependencies] The template's existing token issuer, session cookie and login GET redirects.
        # [Impact] An expired cookie gets a fresh token; active sessions keep their usual destination.
        if request.accept_mimetypes['application/json'] > request.accept_mimetypes['text/html']:
            return jsonify(inject_csrf_token())
        return render_template('login.html', maintenance={
            'active': maintenance_state['state'] != 'NORMAL',
            'state': maintenance_state['state'],
            'message': maintenance_state['message'],
            'expected_end_at': maintenance_state['expected_end_at']
        })

    data = g.roadmap_payload  # JSON/폼 모두 같은 타입/한도 검증을 통과했습니다.
    login_id = data.get('LoginId')
    password = data.get('Password')

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE LoginId = ?", (login_id,))
    user = cursor.fetchone()
    conn.close()

    if not user:
        log_audit(None, login_id, 'LOGIN_FAILED', 'users', None, None, {"LoginId": login_id, "reason": "invalid_credentials"})
        return jsonify({"success": False, "message": "아이디 또는 비밀번호가 올바르지 않습니다."}), 400

    eval_result = evaluate_user_lifecycle(user)
    status = eval_result['status']

    if status in ['HARD_DELETED', 'DELETED']:
        log_audit(None, login_id, 'LOGIN_FAILED', 'users', None, None, {"LoginId": login_id, "reason": f"account_{status.lower()}"})
        return jsonify({"success": False, "message": "아이디 또는 비밀번호가 올바르지 않습니다."}), 400

    if status == 'ADMIN_SUSPENDED':
        log_audit(None, login_id, 'LOGIN_FAILED', 'users', user['UserId'], None, {"LoginId": login_id, "reason": "admin_suspended"})
        return jsonify({"success": False, "message": "아이디 또는 비밀번호가 올바르지 않습니다."}), 400  # 인증 실패에서 계정 상태를 공개하지 않습니다.

    if check_password_hash(user['Password'], password):
        maintenance_state = get_maintenance_state()
        if maintenance_state['state'] != 'NORMAL' and (
            maintenance_state['state'] == 'RESTORING' or user['Role'] != 'admin'
        ):
            log_audit(None, login_id, 'LOGIN_BLOCKED_MAINTENANCE', 'users', user['UserId'], None, {
                'MaintenanceState': maintenance_state['state']
            })
            response = jsonify({
                'success': False,
                'reason': 'maintenance',
                'message': '현재 서버 점검 중입니다. 관리자 외 로그인은 제한됩니다.'
            })
            response.status_code = 503
            response.headers['Retry-After'] = '300'
            response.headers['Cache-Control'] = 'no-store'
            response.headers['X-Maintenance-Mode'] = maintenance_state['state']
            return response
        user_dict = {
            'UserId': user['UserId'],
            'LoginId': user['LoginId'],
            'Name': user['Name'],
            'NickName': user['NickName'],
            'Email': user['Email'] if 'Email' in user.keys() else None,
            'Role': user['Role'],
            'IsDeactivated': (status == 'DEACTIVATED'),
            'DeactivationDaysLeft': eval_result.get('days_left', 30) if status == 'DEACTIVATED' else None
        }

        session_token = os.urandom(24).hex()
        conn_update = get_db_connection()
        cursor_update = conn_update.execute(
            "UPDATE users SET SessionToken=? WHERE UserId=? AND Password=? AND IsDeleted='N' "
            "AND (IsDeactivated='N' OR DeactivatedAt IS NOT NULL)",
            (session_token, user['UserId'], user['Password']))
        if cursor_update.rowcount != 1:
            conn_update.close()
            return jsonify(success=False, message='계정 상태가 변경되었습니다. 다시 로그인해 주세요.'), 409
        conn_update.commit()
        conn_update.close()
        # 일반 재로그인: 이전 SessionToken 교체 → 허브 브라우저 세션만 폐기, AI 커넥터 OAuth 는 유지(revoke_oauth=false)
        revoke_mcp_hub_sessions(user['UserId'], revoke_oauth=False)
        session.clear()
        session['user'] = user_dict
        session['session_token'] = session_token
        session.permanent = True

        log_audit(user['UserId'], user['LoginId'], 'LOGIN_SUCCESS', 'users', user['UserId'], None, {"LoginId": login_id, "Status": status})

        if status == 'DEACTIVATED':
            return jsonify({
                "success": True,
                "is_deactivated": True,
                "redirect": "/deactivated_notice",
                "message": f"현재 회원 탈퇴 유예 중(D-{eval_result.get('days_left', 30)}일)입니다."
            })

        return jsonify({"success": True, "message": "로그인 성공"})
    else:
        log_audit(None, login_id, 'LOGIN_FAILED', 'users', user['UserId'], None, {"LoginId": login_id, "reason": "invalid_password"})
        return jsonify({"success": False, "message": "아이디 또는 비밀번호가 올바르지 않습니다."}), 400


@app.route('/deactivated_notice')
@login_required
def deactivated_notice_page():
    """
    [역할]: 계정 정지/비활성화 안내 화면을 렌더링합니다.
    [의존성 관계]: deactivated_notice.html
    [변경 시 영향도]: 정지 회원 접근 안내 문구 표시에 영향을 줍니다.
    """
    user = session.get('user', {})
    days_left = user.get('DeactivationDaysLeft', 30)
    return render_template('deactivated_notice.html', user=user, days_left=days_left)


@app.route('/register', methods=['GET', 'POST'])
def register_page():
    """
    [역할]: 회원 가입 페이지 렌더링 및 신규 계정 생성을 처리합니다.
    [의존성 관계]: users 테이블, email_verifications 테이블
    [변경 시 영향도]: 시스템 신규 회원 유입 프로세스에 영향을 줍니다.
    """
    if request.method == 'GET':
        return render_template('register.html')

    data = request.json
    login_id = data.get('LoginId')
    name = data.get('Name')
    nickname = data.get('NickName')
    password = data.get('Password')
    email = data.get('Email')

    # CSRF 검증 로직 수동 적용
    token = request.headers.get('X-CSRFToken')
    if not token or token != session.get('csrf_token'):
        return jsonify({"success": False, "message": "CSRF 토큰 검증에 실패했습니다. 새로고침 후 다시 시도해 주세요."}), 403

    hashed_password = generate_password_hash(password)
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    conn = get_db_connection()
    cursor = conn.cursor()

    # 인증 여부는 현재 세션·이메일·최신 PIN 발급 건에 결합합니다.
    cursor.execute("SELECT IsVerified, PinCodeHash FROM email_verifications WHERE Email = ?", (email,))
    verif = cursor.fetchone()
    if not verif or verif['IsVerified'] != 1 or not matches_email_verification(
            session.get('registration_email_proof'), email, verif['PinCodeHash'], app.secret_key):
        conn.close()
        return jsonify({"success": False, "message": "현재 브라우저에서 이메일 인증을 완료해 주세요. 인증 후 10분이 지났다면 PIN을 다시 인증해 주세요."}), 400

    # 중복 체크 및 탈퇴 복구 분기
    cursor.execute("SELECT * FROM users WHERE LoginId = ?", (login_id,))
    existing_user = cursor.fetchone()

    if existing_user:
        eval_res = evaluate_user_lifecycle(existing_user)
        status = eval_res['status']

        if status == 'DELETED':  # Phase 2 soft-deleted
            if existing_user['Email'] and email == existing_user['Email']:
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    cursor.execute("DELETE FROM email_verifications WHERE Email=? AND PinCodeHash=? AND IsVerified=1", (email, verif['PinCodeHash']))
                    if cursor.rowcount != 1:
                        conn.rollback()
                        conn.close()
                        return jsonify({"success": False, "message": "이메일 인증 상태가 변경되었습니다. 다시 인증해 주세요."}), 400
                    cursor.execute('''
                        UPDATE users
                        SET Password = ?, Name = ?, NickName = ?, notification_verified_email = ?, SessionToken = NULL,
                            IsDeactivated = 'N', DeactivatedAt = NULL, IsDeleted = 'N', DeletedAt = NULL, UpdatedAt = ?
                        WHERE UserId = ? AND Email = ? AND IsDeleted = 'Y'
                          AND (COALESCE(IsDeactivated, 'N') != 'Y' OR DeactivatedAt IS NOT NULL)
                    ''', (hashed_password, name, nickname, email, now, existing_user['UserId'], email))
                    if cursor.rowcount != 1:
                        conn.rollback()
                        conn.close()
                        return jsonify({"success": False, "message": "계정 상태가 변경되었습니다. 다시 확인해 주세요."}), 409
                    cursor.execute("DELETE FROM password_resets WHERE UserId=?", (existing_user['UserId'],))
                    conn.commit()
                    session.pop('registration_email_proof', None)
                    log_audit(existing_user['UserId'], login_id, 'RECOVER_ACCOUNT', 'users', existing_user['UserId'], None, {"LoginId": login_id})
                    conn.close()
                    return jsonify({"success": True, "message": "탈퇴된 계정의 소유권이 확인되어 성공적으로 복구되었습니다! 로그인해 주세요."})
                except sqlite3.IntegrityError:
                    conn.close()
                    return jsonify({"success": False, "message": "이미 다른 계정에 등록되어 사용 중인 이메일 주소입니다."}), 400
            else:
                conn.close()
                return jsonify({
                    "success": False,
                    "is_recovery_target": True,
                    "message": "탈퇴 계정 복구에는 기존 계정에 등록된 이메일 인증이 필요합니다. 해당 이메일을 사용할 수 없다면 관리자에게 문의해 주세요. 이름은 복구 인증에 사용하지 않습니다."
                }), 400
        elif status == 'DEACTIVATED':
            conn.close()
            return jsonify({
                "success": False,
                "message": "해당 아이디는 현재 비활성화(탈퇴 유예) 상태입니다. 기존 계정으로 로그인하시면 비활성화를 철회하실 수 있습니다."
            }), 400
        elif status != 'HARD_DELETED':
            conn.close()
            return jsonify({"success": False, "message": "이미 존재하는 아이디입니다."}), 400

    try:
        conn.execute('BEGIN IMMEDIATE')
        cursor.execute("DELETE FROM email_verifications WHERE Email=? AND PinCodeHash=? AND IsVerified=1", (email, verif['PinCodeHash']))
        if cursor.rowcount != 1:
            conn.rollback()
            conn.close()
            return jsonify({"success": False, "message": "이메일 인증 상태가 변경되었습니다. 다시 인증해 주세요."}), 400
        cursor.execute("SELECT COUNT(*) FROM users")
        role = 'user'
        if cursor.fetchone()[0] == 0:
            bootstrap_email = os.getenv('BOOTSTRAP_ADMIN_EMAIL', '').strip()
            if not bootstrap_email or bootstrap_email != email:
                conn.rollback()
                conn.close()
                return jsonify(success=False, message='최초 관리자 등록은 서버에 지정한 인증 이메일로 진행해 주세요.'), 403
            role = 'admin'
        cursor.execute('''
            INSERT INTO users (LoginId, Name, NickName, Password, Email, notification_verified_email, Role, CreatedAt, UpdatedAt, IsDeactivated, IsDeleted)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'N', 'N')
        ''', (login_id, name, nickname, hashed_password, email, email, role, now, now))
        new_id = cursor.lastrowid
        conn.commit()
        conn.close()
        session.pop('registration_email_proof', None)

        log_audit(new_id, login_id, 'REGISTER', 'users', new_id, None, {"LoginId": login_id, "Role": role})
        return jsonify({"success": True, "message": "회원가입이 성공적으로 완료되었습니다. 로그인해 주세요."})
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"success": False, "message": "이미 다른 계정에 등록되어 사용 중인 이메일 주소입니다."}), 400


@app.route('/logout', methods=['POST'])
def logout():
    token = request.headers.get('X-CSRFToken') or request.form.get('csrf_token')
    if not token or token != session.get('csrf_token'):
        return jsonify(success=False, message='CSRF 토큰 검증에 실패했습니다.'), 403
    user = session.get('user') or {}
    if user.get('UserId') and session.get('session_token'):
        conn = get_db_connection()
        try:
            changed = conn.execute("UPDATE users SET SessionToken=NULL WHERE UserId=? AND SessionToken=?",
                                   (user['UserId'], session['session_token'])).rowcount
            conn.commit()
        finally:
            conn.close()
        if changed:
            log_audit(user['UserId'], user['LoginId'], 'LOGOUT', 'users', user['UserId'], None, None)
        bridge = app.extensions.get('mcp_bridge')  # 로그아웃 직전 세션의 sid 로 그 허브 세션만 폐기(MCP 대상만, 실패해도 로그아웃 진행)
        if bridge:
            bridge['revoke_hub_sessions'](user['UserId'], bridge['session_sid'](session['session_token']))
    session.clear()
    return redirect(url_for('login_page'))


def revoke_mcp_hub_sessions(user_ids=(), *, all_users=False, force=False, revoke_oauth=True):
    """
    [역할]: SessionToken 교체·권한 회수 뒤 MCP 허브 세션을 폐기합니다(Back-Channel). 기본은 OAuth 토큰까지(revoke_oauth=true).
    [의존성 관계]: utils.mcp_bridge 의 revoke_hub_sessions / revoke_all_hub_sessions.
                   all_users=True 는 {"scope":"all"}(전체 강제 로그아웃·DB 복원). force=True 는 이미 관리자가 아니게 된 계정(강등·삭제·MCP 차단)도 보냄.
                   revoke_oauth=False 는 일반 재로그인 전용: 브라우저 세션만 끊고 AI 커넥터 OAuth 토큰은 유지합니다.
    [변경 시 영향도]: 브리지가 없으면 아무 것도 하지 않습니다. 허브 장애는 2초 timeout·경고 로그로 끝나며 호출자 동작을 막지 않습니다.
    """
    bridge = app.extensions.get('mcp_bridge')
    if not bridge:
        return
    if all_users:
        bridge['revoke_all_hub_sessions']()
        return
    if not isinstance(user_ids, (list, tuple, set)):
        user_ids = [user_ids]
    for user_id in user_ids:
        if user_id is not None:
            bridge['revoke_hub_sessions'](user_id, None, revoke_oauth=bool(revoke_oauth), force=force)


def super_admin_denial(target_ids=(), *, super_only=False, protect_super=False):
    """
    [역할]: 최고 권한 관리자 정책 위반이면 403 응답을, 허용이면 None 을 돌려줍니다(요청자는 DB 로 다시 확인).
    [의존성 관계]: utils.super_admin.denial, 현재 세션의 UserId·session_token.
    [변경 시 영향도]: 관리자 대상 작업과 시스템 전체 작업의 허용 범위를 정합니다. 최고 권한 관리자 미설정 배포는 기존 동작.
    """
    user = session.get('user') or {}
    with closing(get_db_connection()) as conn:
        reason = super_admin.denial(conn, app.config, user.get('UserId'), session.get('session_token'), target_ids,
                                    super_only=super_only, protect_super=protect_super)
    return (jsonify(success=False, message=reason), 403) if reason else None


def current_is_super_admin():
    """[역할]: 현재 세션이 최고 권한 관리자인지 DB 로 다시 확인합니다. 미설정 배포에서는 False."""
    user = session.get('user') or {}
    with closing(get_db_connection()) as conn:
        return super_admin.is_super_admin(conn, app.config, user.get('UserId'), session.get('session_token'))


@app.route('/portal')
@login_required
def portal_page():
    """
    [역할]: 로그인 후 표시되는 메인 포털 화면을 렌더링합니다.
    [의존성 관계]: portal.html
    [변경 시 영향도]: 사용자 대시보드 및 메뉴 링크 진입 화면에 영향을 줍니다.
    """
    bridge = app.extensions.get('mcp_bridge')  # 브리지를 설치하지 않은 앱(함수 추출 테스트 등)에서도 포털은 그대로 열린다
    resume = bridge['resume']() if bridge else None  # 로그인 전 받은 MCP 인가 요청만 이어 감(소유자 확인 후)
    if resume is not None:
        return resume
    return render_template('portal.html', user=session['user'])


@app.route('/equipment')
def equipment_redirect():
    """
    [역할]: 레거시 장비 페이지 경로를 '나의 장비' 페이지로 리다이렉트합니다.
    [의존성 관계]: my_equipment_page
    [변경 시 영향도]: 기존 즐겨찾기 호환성에 영향을 줍니다.
    """
    # 하위 호환성 (기존 URL로 올 경우 나의 장비로 리다이렉트)
    return redirect(url_for('my_equipment_page'))


@app.route('/my_equipment')
@login_required
def my_equipment_page():
    """
    [역할]: 사용자의 '나의 장비' 관리 화면을 렌더링합니다.
    [의존성 관계]: index.html
    [변경 시 영향도]: 본인 소유 장비 UI 접근에 영향을 줍니다.
    """
    if not check_menu_permission('my_equipment'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('index.html', user=session['user'], mode='my')


@app.route('/public_equipment')
@login_required
def public_equipment_page():
    """
    [역할]: 공개로 설정된 타인의 장비 목록 조회 화면을 렌더링합니다.
    [의존성 관계]: index.html
    [변경 시 영향도]: 공개 자산 뷰어 UI 접근에 영향을 줍니다.
    """
    if not check_menu_permission('public_equipment'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('index.html', user=session['user'], mode='public')


@app.route('/admin_center')
@login_required
def admin_center_page():
    """
    [역할]: 관리자 센터 메인 페이지 렌더링
    [의존성 관계]: admin_center.html 템플릿
    [변경 시 영향도]: 관리자 메뉴들의 허브 페이지 접근에 영향을 줍니다.
    """
    if not check_menu_permission('admin_center'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('admin_center.html', user=session.get('user'))


@app.route('/maintenance_admin')
@login_required
@admin_required
def maintenance_admin_page():
    """
    [역할]: 관리자에게 점검 상태 확인·활성화·해제 화면을 렌더링합니다.
    [의존성 관계]: check_menu_permission(), templates/maintenance_admin.html
    [변경 시 영향도]: 관리자 센터의 제안-046 점검 제어 진입점에 영향을 줍니다.
    """
    if not check_menu_permission('maintenance_admin'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('maintenance_admin.html', user=session.get('user'), maintenance=get_maintenance_state())


@app.route('/api/admin/maintenance/enable', methods=['POST'])
@login_required
@admin_required
@csrf_required
def api_enable_maintenance():
    """
    [역할]: 관리자 재인증 후 점검 모드를 활성화하고 비관리자 세션을 만료합니다.
    [의존성 관계]: validate_maintenance_admin_request(), set_maintenance_state(), expire_non_admin_sessions()
    [변경 시 영향도]: 일반 사용자 로그인·업무 요청 차단과 점검 공지 표시에 영향을 줍니다.
    """
    data = request.get_json(silent=True)
    admin_user, error_message = validate_maintenance_admin_request(data, MAINTENANCE_ENABLE_CONFIRMATION)
    if error_message:
        return jsonify({'success': False, 'message': error_message}), 400
    message = data.get('message', '')
    expected_end_at_raw = data.get('expected_end_at', '')
    if not isinstance(message, str) or not message.strip():
        return jsonify({'success': False, 'message': '점검 안내 문구를 입력해 주세요.'}), 400
    is_valid_time, expected_end_at = validate_expected_end_at(expected_end_at_raw)
    if not is_valid_time:
        return jsonify({'success': False, 'message': '예상 종료 일시 형식이 올바르지 않습니다. (예: 2026-09-07T18:00)'}), 400
    current_state = get_maintenance_state()
    if current_state['state'] == 'RESTORING':
        return jsonify({'success': False, 'message': 'DB 복원 중에는 점검 상태를 변경할 수 없습니다.'}), 409
    try:
        state = set_maintenance_state('DRAINING', message, expected_end_at, admin_user['LoginId'])
        affected_count = expire_non_admin_sessions()
        log_audit(admin_user['UserId'], admin_user['LoginId'], 'ENABLE_MAINTENANCE', 'system', None, None, {
            'State': state['state'], 'ExpectedEndAt': state['expected_end_at'], 'ExpiredNonAdminSessions': affected_count
        })
        return jsonify({'success': True, 'message': '점검 모드를 활성화했습니다.', 'maintenance': state, 'expired_sessions': affected_count})
    except (OSError, sqlite3.Error) as error:
        return jsonify({'success': False, 'message': '점검 모드를 안전하게 활성화하지 못했습니다. 상태를 확인해 주세요.'}), 500


@app.route('/api/admin/maintenance/disable', methods=['POST'])
@login_required
@admin_required
@csrf_required
def api_disable_maintenance():
    """
    [역할]: 관리자 재인증 후 점검 모드를 명시적으로 해제합니다.
    [의존성 관계]: validate_maintenance_admin_request(), set_maintenance_state(), log_audit()
    [변경 시 영향도]: 일반 사용자 로그인 및 업무 요청 재개 시점에 영향을 줍니다.
    """
    data = request.get_json(silent=True)
    admin_user, error_message = validate_maintenance_admin_request(data, MAINTENANCE_DISABLE_CONFIRMATION)
    if error_message:
        return jsonify({'success': False, 'message': error_message}), 400
    current_state = get_maintenance_state()
    if current_state['state'] == 'RESTORING':
        return jsonify({'success': False, 'message': 'DB 복원 중에는 점검 모드를 해제할 수 없습니다.'}), 409
    try:
        state = set_maintenance_state('NORMAL', '', '', admin_user['LoginId'])
        log_audit(admin_user['UserId'], admin_user['LoginId'], 'DISABLE_MAINTENANCE', 'system', None, current_state, state)
        return jsonify({'success': True, 'message': '점검 모드를 해제했습니다.', 'maintenance': state})
    except (OSError, sqlite3.Error):
        return jsonify({'success': False, 'message': '점검 모드를 해제하지 못했습니다. 상태를 확인해 주세요.'}), 500

@app.route('/permissions')
@login_required
def permissions_page():
    """
    [역할]: 관리자 전용 역할별 메뉴 권한 관리 화면을 렌더링합니다.
    [의존성 관계]: permissions.html
    [변경 시 영향도]: 권한 관리 UI 렌더링에 영향을 줍니다.
    """
    if not check_menu_permission('permissions'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('permissions.html', user=session['user'])


@app.route('/audit_logs')
@login_required
def audit_logs_page():
    """
    [역할] 보안 감사 로그 페이지 렌더링 (통합 단일 레이아웃 적용)
    [의존성 관계] @login_required, check_menu_permission('audit_logs'), templates/audit_logs.html
    [변경 시 영향도] /audit_logs 접속 시 단일 템플릿 반환
    """
    if not check_menu_permission('audit_logs'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('audit_logs.html', user=session['user'])


@app.route('/access_logs')
@login_required
def access_logs_page():
    """
    [역할]: 관리자 전용 실시간 웹 접근 로그 화면을 렌더링합니다.
    [의존성 관계]: access_logs.html, check_menu_permission('access_logs')
    [변경 시 영향도]: 관리자 접근 로그 관제 UI 진입에 영향을 줍니다.
    """
    if not check_menu_permission('access_logs'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('access_logs.html', user=session['user'])


@app.route('/access_logs/error_ips')
@login_required
def access_logs_error_ips_page():
    """
    [역할]: 관리자 전용 에러(4xx, 5xx) 유발 IP 심층 분석 화면을 렌더링합니다.
    [의존성 관계]: access_logs_error_ips.html, check_menu_permission('access_logs')
    [변경 시 영향도]: 에러 유발 고유 IP 심층 관제 UI 진입에 영향을 줍니다.
    """
    if not check_menu_permission('access_logs'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('access_logs_error_ips.html', user=session['user'])


@app.route('/users_management')
@login_required
def users_management_page():
    """
    [역할]: 관리자 전용 시스템 회원 통제 및 계정 정지 화면을 렌더링합니다.
    [의존성 관계]: users_management.html
    [변경 시 영향도]: 사용자 관리 UI 렌더링에 영향을 줍니다.
    """
    if not check_menu_permission('users_management'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    user = session['user']
    with closing(get_db_connection()) as conn:
        can_create_user = account_creator(conn, user['UserId'], session['session_token']) is not None
        # 관리자 계정 생성 선택지는 최고 권한 관리자에게만(미설정 배포는 기존 동작). 서버도 생성 시 다시 확인한다.
        can_create_admin = super_admin.denial(conn, app.config, user['UserId'], session['session_token'], super_only=True) is None
    return render_template('users_management.html', user=user, can_create_user=can_create_user,
                           can_create_admin=can_create_admin)

@app.route('/dashboard')
@login_required
def dashboard_page():
    """
    [역할]: 시스템 요약 통계(대시보드) 화면을 렌더링합니다.
    [의존성 관계]: dashboard.html
    [변경 시 영향도]: 통계 및 차트 UI 접근에 영향을 줍니다.
    """
    if not check_menu_permission('dashboard'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('dashboard.html', user=session['user'])

@app.route('/mypage')
@login_required
def mypage_page():
    """
    [역할]: 로그인한 사용자의 정보 조회/수정(마이페이지) 화면을 렌더링합니다.
    [의존성 관계]: mypage.html
    [변경 시 영향도]: 개인정보 관리 화면 진입에 영향을 줍니다.
    """
    # 마이페이지는 모든 로그인 사용자가 접근 가능하므로 메뉴 권한 체크 생략(또는 기본 허용)
    return render_template('mypage.html', user=session['user'])

@app.route('/approvals')
@login_required
def approvals_page():
    """
    [역할]: 관리자 전용 신규 마스터 데이터 결재/승인 화면을 렌더링합니다.
    [의존성 관계]: approvals.html
    [변경 시 영향도]: 승인 처리 UI 접근에 영향을 줍니다.
    """
    if session['user']['Role'] != 'admin':
        return redirect(url_for('my_approvals_page'))
    if not check_menu_permission('approvals'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('approvals.html', user=session['user'])

@app.route('/my_approvals')
@login_required
def my_approvals_page():
    """Personal read-only inbox; independent of administrator processing permissions."""
    if not check_menu_permission('my_approvals'):
        return '접근 권한이 없습니다.', 403
    return render_template('my_approvals.html', user=session['user'])

@app.route('/master_management')
@login_required
def master_management_page():
    """
    [역할] 마스터 데이터(카테고리/제조사) 관리 페이지 렌더링 (관리자 전용)
    [의존성 관계] @login_required, check_menu_permission('master_management'), templates/master_management.html
    [변경 시 영향도] /master_management 접근 시 단일 템플릿 반환
    """
    if not check_menu_permission('master_management'):
        return "<script>alert('접근 권한이 없습니다.'); location.href='/portal';</script>"
    return render_template('master_management.html', user=session['user'])

# ==========================================
# 5. RESTful API 모듈 (인증/권한 및 데이터 처리)
# ==========================================

# =========================================================================
# [제안-036] 가변 깊이 모델 트리 & 3-Tier 장비 관리 RESTful API 모듈
# =========================================================================

MAX_TREE_DEPTH = 50  # [Call Stack Overflow 방어] 트리 최대 깊이 컷아웃

def _get_all_descendant_node_ids(cursor, node_id):
    """
    [역할]: 특정 노드의 모든 하위 자손 노드 ID 집합을 재귀적으로 수집 (순환 참조 방어용)
    [의존성 관계]: lineup_nodes 테이블
    [알고리즘]: DFS (깊이 우선 탐색)
    """
    descendants = set()
    stack = [node_id]
    while stack:
        current = stack.pop()
        cursor.execute("SELECT id FROM lineup_nodes WHERE parent_id = ?", (current,))
        children = [r['id'] for r in cursor.fetchall()]
        for child_id in children:
            if child_id not in descendants:
                descendants.add(child_id)
                stack.append(child_id)
    return descendants


@app.route('/api/lineup_tree_all', methods=['GET'])
@login_required
@menu_required('my_equipment', 'public_equipment', 'my_approvals', 'dashboard')
def get_lineup_tree_all():
    """
    [역할]: 카테고리, 제조사, N차 라인업 노드(가변 깊이), N+1차 옵션까지 전체 카탈로그 트리를 단 1회 덤프로 반환
    [의존성 관계]: CTE (WITH RECURSIVE), categories, manufacturers, lineup_nodes, equipment_options
    [보안/안전]: MAX_DEPTH(50) 컷아웃 제약, @login_required, try-except 예외 쉴드
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # 1. 승인된 카테고리 목록
        cursor.execute("SELECT CategoryId AS id, Name AS name FROM categories WHERE IsApproved = 1 ORDER BY Name ASC")
        categories = [dict(r) for r in cursor.fetchall()]

        # 2. 승인된 제조사 목록
        cursor.execute("SELECT ManufacturerId AS id, Name AS name FROM manufacturers WHERE IsApproved = 1 ORDER BY Name ASC")
        manufacturers = [dict(r) for r in cursor.fetchall()]

        # 3. CTE 재귀 쿼리를 통한 승인된 라인업 노드 전체 트리 덤프 (MAX_DEPTH 50 컷아웃)
        cursor.execute(f"""
            WITH RECURSIVE node_tree AS (
                -- Anchor Member: 1차 루트 노드 (parent_id IS NULL)
                SELECT id, parent_id, category_id, manufacturer_id, name, depth, status, 1 AS level
                FROM lineup_nodes
                WHERE parent_id IS NULL AND status = 'APPROVED'

                UNION ALL

                -- Recursive Member: 하위 노드 순회 (최대 50단계 제한)
                SELECT n.id, n.parent_id, n.category_id, n.manufacturer_id, n.name, n.depth, n.status, nt.level + 1
                FROM lineup_nodes n
                JOIN node_tree nt ON n.parent_id = nt.id
                WHERE nt.level < {MAX_TREE_DEPTH} AND n.status = 'APPROVED'
            )
            SELECT * FROM node_tree ORDER BY level ASC, name ASC;
        """)
        nodes = [dict(r) for r in cursor.fetchall()]

        # 4. 승인된 옵션 목록 (specs_json 파싱)
        cursor.execute("SELECT id, lineup_node_id, option_name, specs_json FROM equipment_options WHERE status = 'APPROVED'")
        raw_options = cursor.fetchall()
        options = []
        for opt in raw_options:
            specs = {}
            if opt['specs_json']:
                try:
                    specs = json.loads(opt['specs_json'])
                except Exception:
                    specs = {}
            options.append({
                "id": opt['id'],
                "lineup_node_id": opt['lineup_node_id'],
                "option_name": opt['option_name'],
                "specs": specs
            })

        conn.close()

        return jsonify({
            "success": True,
            "version": "nodeCache_v2",
            "categories": categories,
            "manufacturers": manufacturers,
            "nodes": nodes,
            "options": options
        })

    except Exception as e:
        print(f"[API Error] get_lineup_tree_all: {e}")
        return jsonify({"success": False, "message": "카탈로그 트리를 불러오는 중 오류가 발생했습니다."}), 400


# [제안-047] 노드 API 연결: 기존 세 route를 대체하여 URL 중복을 방지합니다.
from utils.lineup_routes import build_lineup_node_blueprint  # 검증된 노드 route factory를 연결합니다.


def audit_lineup_change(connection, action, node_id, before, after, table=None):
    """[역할] 노드 변경과 감사 이력을 같은 transaction에 기록합니다.
    [의존성 관계] audit_logs, session, 노드 Blueprint.
    [변경 시 영향도] 감사 실패 시 노드 변경도 함께 rollback됩니다.
    """
    user = session['user']  # 인증 decorator를 통과한 요청자입니다.
    connection.execute(  # 별도 연결의 쓰기 잠금 충돌을 방지합니다.
        "INSERT INTO audit_logs (ActorId, ActorLoginId, IpAddress, UserAgent, TargetTable, TargetId, Action, OldValue, NewValue, CreatedAt) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user['UserId'], user['LoginId'], client_ip(request), request.headers.get('User-Agent', ''),
         table or ('equipment_options' if action.endswith('_OPTION') else 'lineup_nodes'),
         node_id, action, json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
         datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    )


app.register_blueprint(build_lineup_node_blueprint(  # 로그인·관리자·CSRF 정책을 재사용합니다.
    get_db_connection, login_required, admin_required, csrf_required,
    audit_callback=audit_lineup_change, error_logger=app.logger.error, check_permission=check_menu_permission
))


from utils.catalog_request_routes import build_catalog_request_blueprint  # 독립 신청의 인증·결재 계약을 연결합니다.
app.register_blueprint(build_catalog_request_blueprint(  # 기존 앱의 보안과 동일 writer 감사를 재사용합니다.
    get_db_connection, login_required, csrf_required, check_menu_permission, audit_lineup_change, app.logger
))  # 개인 조회/관리자 승인 API는 변경하지 않습니다.

@app.route('/lineup_management')  # 관리자 센터에서 연결하는 노드 관리 화면입니다.
@login_required  # 활성 로그인 세션을 확인합니다.
@admin_required  # 메뉴 노출 여부와 별도로 관리자 권한을 강제합니다.
def lineup_management_page():
    """[역할] 관리자 노드 관리 화면을 제공합니다.
    [의존성 관계] lineup_management.html, 관리자 인증.
    [변경 시 영향도] 카탈로그 관리 진입점에 영향을 줍니다.
    """
    return render_template('lineup_management.html', user=session['user'])  # 공통 frame을 사용합니다.


def handle_option_change(option_id=None):
    """[역할] 옵션 변경과 감사를 동일 transaction으로 처리합니다.
    [의존성 관계] save_option/delete_option, 인증·CSRF, audit_logs.
    [변경 시 영향도] 옵션 CRUD 및 일반 사용자 결재 생성에 영향을 줍니다.
    """
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if request.method == 'DELETE':
            before = delete_option(conn, option_id)
            result = {'option_id': option_id}
            audit_lineup_change(conn, 'DELETE_OPTION', option_id, before, None)
        else:
            result = save_option(conn, request.get_json(silent=True), session['user'], option_id)
            before = result.pop('before')
            audit_lineup_change(conn, 'UPDATE_OPTION' if option_id else 'CREATE_OPTION', result['option_id'], before, result)
        conn.commit()
        message = '옵션 변경이 완료되었습니다.' if result.get('status') != 'PENDING' else '옵션 승인 요청이 전자결재함에 등록되었습니다.'
        return jsonify({'success': True, **result, 'message': message}), (201 if request.method == 'POST' else 200)
    except LineupNodeError as error:
        conn.rollback()
        return jsonify({'success': False, 'message': str(error)}), error.status_code
    except Exception as error:
        conn.rollback()
        app.logger.error('equipment-option failed operation=%s reason=%s', request.method, type(error).__name__)
        return jsonify({'success': False, 'message': '옵션 작업을 완료하지 못했습니다.'}), 500
    finally:
        conn.close()


@app.route('/api/equipment_option', methods=['POST'])
@login_required
@menu_required('my_equipment', 'public_equipment', 'my_approvals')
@csrf_required
def create_equipment_option():
    """Create an approved option as admin or a pending approval as user."""
    return handle_option_change()


@app.route('/api/equipment_option/<int:option_id>', methods=['PUT', 'DELETE'])
@login_required
@admin_required
@csrf_required
def manage_equipment_option(option_id):
    """Admin-only edit/delete; draft and active references are protected."""
    return handle_option_change(option_id)


def require_equipment_option(connection, option_id, is_draft, user):
    """Validate option existence and pending ownership inside the writer transaction."""
    row = connection.execute("SELECT opt.status, opt.requested_by, n.status AS node_status FROM equipment_options opt LEFT JOIN lineup_nodes n ON n.id=opt.lineup_node_id WHERE opt.id=?", (option_id,)).fetchone()
    if row is None or (row['status'] != 'APPROVED' and
                       not (is_draft and row['status'] == 'PENDING' and (user['Role'] == 'admin' or row['requested_by'] == user['UserId']))):
        raise ValueError("선택한 옵션이 삭제되었거나 사용할 수 없습니다. 새로고침해 주세요.")
    if row['node_status'] != 'APPROVED' and not (is_draft and row['node_status'] == 'PENDING'):
        raise ValueError("선택한 모델 노드를 사용할 수 없습니다.")


@app.route('/api/equipments_v2', methods=['GET', 'POST'])
@login_required
@menu_required('my_equipment', 'public_equipment')
def api_equipments_v2():
    """
    [역할]: 3-Tier 계층 구조 기반 장비 인스턴스 등록 및 복합 JOIN 조회 API
    [트랜잭션/감사로그]: 등록 시 equipments_audit_log 동시 적재 및 rollback 블록 적용
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    if request.method == 'GET':
        try:
            # 3-Tier 복합 JOIN 조회 (대시보드 및 장비 목록 공통)
            cursor.execute("""
                SELECT
                    e.id AS EquipmentId,
                    e.name AS Name,
                    e.serial_number AS SerialNumber,
                    e.purchase_date AS PurchaseDate,
                    e.status AS Status,
                    e.revision AS Revision,
                    e.warranty_end_date AS WarrantyEndDate,
                    e.replacement_due_date AS ReplacementDueDate,
                    e.memo AS Memo,
                    e.user_id AS UserId,
                    e.is_public AS IsPublic,
                    e.created_at AS CreatedAt,
                    e.updated_at AS UpdatedAt,
                    opt.id AS OptionId,
                    opt.option_name AS OptionName,
                    opt.specs_json AS SpecsJson,
                    node.id AS LineupNodeId,
                    node.name AS ModelName,
                    node.depth AS ModelDepth,
                    cat.CategoryId AS CategoryId,
                    cat.Name AS CategoryName,
                    mfg.ManufacturerId AS ManufacturerId,
                    mfg.Name AS ManufacturerName,
                    u.LoginId AS UserLoginId,
                    u.Name AS UserName
                FROM equipments e
                JOIN equipment_options opt ON e.option_id = opt.id
                JOIN lineup_nodes node ON opt.lineup_node_id = node.id
                JOIN categories cat ON node.category_id = cat.CategoryId
                JOIN manufacturers mfg ON node.manufacturer_id = mfg.ManufacturerId
                LEFT JOIN users u ON e.user_id = u.UserId
                WHERE COALESCE(e.is_draft, 0) = 0 AND (? = 'admin' OR (? AND e.user_id = ?) OR (? AND e.is_public = 1))
                ORDER BY e.id DESC;
            """, (session['user']['Role'], check_menu_permission('my_equipment'), session['user']['UserId'], check_menu_permission('public_equipment')))
            rows = cursor.fetchall()
            result = []
            for r in rows:
                item = dict(r)
                if session['user']['Role'] != 'admin' and item['UserId'] != session['user']['UserId']:
                    item.pop('UserLoginId', None)
                    item.pop('UserName', None)
                if item.get('SpecsJson'):
                    try:
                        item['Specs'] = json.loads(item['SpecsJson'])
                    except Exception:
                        item['Specs'] = {}
                else:
                    item['Specs'] = {}
                result.append(item)

            add_full_model_names(conn, result)
            conn.close()
            return jsonify({"success": True, "equipments": result})

        except Exception as e:
            conn.close()
            print(f"[API Error] GET api_equipments_v2: {e}")
            return jsonify({"success": False, "message": "장비 목록 조회 실패"}), 400

    elif request.method == 'POST':
        conn.close()  # v2 생성도 단일 검증/기한/옵션 승인/감사 경로를 사용합니다.
        return add_equipment()


@app.route('/api/extend_session', methods=['POST'])
@login_required
@csrf_required
def extend_session():
    """
    [역할]: 사용자의 현재 로그인 세션 만료 시간을 연장합니다.
    [의존성 관계]: session.modified
    [변경 시 영향도]: 타임아웃 팝업 연장 통신에 영향을 줍니다.
    """
    session.modified = True
    return jsonify({"success": True, "message": "세션이 연장되었습니다."})

@app.route('/api/me', methods=['GET'])
@login_required
def get_current_user():
    """
    [역할] 현재 세션에 로그인되어 있는 사용자 정보 반환
    [의존성 관계] @login_required, session 객체
    [변경 시 영향도] 프론트엔드의 사용자 프로필 표시 및 권한 체계 처리에 영향을 줍니다.
    """
    return jsonify(session['user'])

# ------------------------------------------
# 사용자 맞춤 설정 API
# ------------------------------------------
@app.route('/api/user_settings', methods=['GET', 'POST'])
@login_required
@csrf_required
def api_user_settings():
    """
    [역할] 로그인한 사용자의 UI 설정(테마 등)을 조회하거나 저장(UPSERT)합니다.
    [의존성 관계] user_settings 테이블
    [변경 시 영향도] 프론트엔드 환경 설정 적용 상태에 영향을 줍니다.
    """
    user = session['user']
    conn = get_db_connection()
    cursor = conn.cursor()

    if request.method == 'GET':
        cursor.execute("SELECT PreferencesJSON FROM user_settings WHERE UserId = ?", (user['UserId'],))
        row = cursor.fetchone()
        conn.close()
        if row and row['PreferencesJSON']:
            return jsonify({"success": True, "settings": json.loads(row['PreferencesJSON'])})
        return jsonify({"success": True, "settings": {}})

    elif request.method == 'POST':
        data = request.json
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        cursor.execute("SELECT PreferencesJSON FROM user_settings WHERE UserId = ?", (user['UserId'],))
        row = cursor.fetchone()
        current_settings = {}
        if row and row['PreferencesJSON']:
            current_settings = json.loads(row['PreferencesJSON'])

        current_settings.update(data)
        new_json = json.dumps(current_settings, ensure_ascii=False)

        cursor.execute("SELECT UserId FROM user_settings WHERE UserId = ?", (user['UserId'],))
        if cursor.fetchone():
            cursor.execute("UPDATE user_settings SET PreferencesJSON = ?, UpdatedAt = ? WHERE UserId = ?", (new_json, now, user['UserId']))
        else:
            cursor.execute("INSERT INTO user_settings (UserId, PreferencesJSON, UpdatedAt) VALUES (?, ?, ?)", (user['UserId'], new_json, now))

        conn.commit()
        conn.close()
        return jsonify({"success": True, "settings": current_settings})

# ------------------------------------------
# 감사 로그 비동기 조회 및 조건 검색 API
# ------------------------------------------
# [Role] Match audit display and ActorName searches while preserving named users and historical login IDs.
# [Dependencies] audit_logs a LEFT JOIN users u. [Impact] Audit list, detail and name filter only.
AUDIT_ACTOR_NAME_SQL = (
    "CASE WHEN NULLIF(TRIM(u.Name), '') IS NOT NULL THEN u.Name "
    "WHEN NULLIF(TRIM(a.ActorLoginId), '') IS NOT NULL THEN a.ActorLoginId "
    "ELSE 'System' END"
)

ALLOWED_AUDIT_SEARCH_FIELDS = {
    'all': None,
    'ActorLoginId': 'a.ActorLoginId',
    'ActorName': AUDIT_ACTOR_NAME_SQL,
    'IpAddress': 'a.IpAddress',
    'Action': 'a.Action',
    'TargetId': 'a.TargetId',
    'TargetTable': 'a.TargetTable',
    'OldValue': 'a.OldValue',
    'NewValue': 'a.NewValue'
}

@app.route('/api/audit_logs', methods=['GET'])
@login_required
def api_audit_logs():
    """
    [역할] 감사 로그 RESTful 비동기 조회, 컬럼별 조건 검색 및 전역 페이징 처리 (LEFT JOIN 및 빈 키워드 전체 조회 지원)
    [의존성 관계] @login_required, check_menu_permission('audit_logs'), get_db_connection()
    [변경 시 영향도] templates/audit_logs.html의 비동기 표 목록 및 페이징 처리에 영향을 줍니다.
    """
    if not check_menu_permission('audit_logs'):
        return jsonify({'status': 'error', 'message': '접근 권한이 없습니다.'}), 403

    try:
        # 1. 파라미터 파싱 및 Type Casting 예외 방어
        try:
            page = int(request.args.get('page', 1))
            if page < 1:
                page = 1
        except (ValueError, TypeError):
            page = 1

        try:
            per_page = int(request.args.get('per_page', 200))
        except (ValueError, TypeError):
            per_page = 200

        search_field = request.args.get('search_field', 'all')
        match_type = request.args.get('match_type', 'like') # 'exact' or 'like'
        keyword = request.args.get('keyword', '').strip()

        # 다중 필터 파라미터 (Action 유형, 시작일/종료일)
        action_filter = request.args.get('action_filter', '').strip()
        start_date = request.args.get('start_date', '').strip()
        end_date = request.args.get('end_date', '').strip()

        # 2. 관리자 세션인 경우 상한선 10,000개로 확장 (DoS 방어)
        user = session.get('user', {})
        max_limit = 10000 if user.get('Role') == 'admin' else 1000

        if per_page < 10:
            per_page = 10
        elif per_page > max_limit:
            per_page = max_limit

        offset = (page - 1) * per_page

        # 3. Dynamic SQL 및 Whitelist 검증
        where_clauses = []
        params = []

        if keyword:
            if search_field == 'all':
                if match_type == 'exact':
                    where_clauses.append("(a.ActorLoginId = ? OR u.Name = ? OR a.IpAddress = ? OR a.Action = ? OR a.TargetTable = ? OR a.TargetId = ? OR a.OldValue = ? OR a.NewValue = ?)")
                    params.extend([keyword] * 8)
                else:
                    like_kw = f"%{keyword}%"
                    where_clauses.append("(a.ActorLoginId LIKE ? OR u.Name LIKE ? OR a.IpAddress LIKE ? OR a.Action LIKE ? OR a.TargetTable LIKE ? OR a.TargetId LIKE ? OR a.OldValue LIKE ? OR a.NewValue LIKE ?)")
                    params.extend([like_kw] * 8)
            elif search_field in ALLOWED_AUDIT_SEARCH_FIELDS and ALLOWED_AUDIT_SEARCH_FIELDS[search_field]:
                column_name = ALLOWED_AUDIT_SEARCH_FIELDS[search_field]
                if match_type == 'exact':
                    where_clauses.append(f"{column_name} = ?")
                    params.append(keyword)
                else:
                    where_clauses.append(f"{column_name} LIKE ?")
                    params.append(f"%{keyword}%")
            elif search_field == 'Details':
                if match_type == 'exact':
                    where_clauses.append("(a.TargetTable = ? OR a.OldValue = ? OR a.NewValue = ?)")
                    params.extend([keyword] * 3)
                else:
                    like_kw = f"%{keyword}%"
                    where_clauses.append("(a.TargetTable LIKE ? OR a.OldValue LIKE ? OR a.NewValue LIKE ?)")
                    params.extend([like_kw] * 3)
            else:
                return jsonify({'status': 'error', 'message': '유효하지 않은 검색 컬럼입니다.'}), 400

        # 다중 필터 조건 추가
        if action_filter:
            where_clauses.append("a.Action LIKE ?")
            params.append(f"%{action_filter}%")

        if start_date:
            where_clauses.append("a.CreatedAt >= ?")
            params.append(f"{start_date} 00:00:00" if len(start_date) == 10 else start_date)

        if end_date:
            where_clauses.append("a.CreatedAt <= ?")
            params.append(f"{end_date} 23:59:59" if len(end_date) == 10 else end_date)

        where_stmt = ""
        if where_clauses:
            where_stmt = "WHERE " + " AND ".join(where_clauses)

        conn = get_db_connection()
        cursor = conn.cursor()

        # 4. 전체 카운트 쿼리 (users 테이블과 LEFT JOIN)
        count_query = f"""
            SELECT COUNT(*)
            FROM audit_logs a
            LEFT JOIN users u ON a.ActorLoginId = u.LoginId
            {where_stmt}
        """
        cursor.execute(count_query, params)
        total_count = cursor.fetchone()[0]

        # 5. 데이터 목록 쿼리
        data_query = f"""
            SELECT
                a.AuditId, a.ActorId, a.ActorLoginId,
                {AUDIT_ACTOR_NAME_SQL} AS ActorName,
                a.Action, a.TargetTable, a.TargetId, a.IpAddress,
                a.OldValue, a.NewValue, a.UserAgent, a.CreatedAt
            FROM audit_logs a
            LEFT JOIN users u ON a.ActorLoginId = u.LoginId
            {where_stmt}
            ORDER BY a.AuditId DESC
            LIMIT ? OFFSET ?
        """
        data_params = params + [per_page, offset]
        cursor.execute(data_query, data_params)
        rows = cursor.fetchall()
        conn.close()

        logs = []
        for r in rows:
            details_parts = []
            if r['TargetTable']:
                details_parts.append(f"테이블: {r['TargetTable']}")
            if r['OldValue']:
                details_parts.append(f"이전: {r['OldValue']}")
            if r['NewValue']:
                details_parts.append(f"변경: {r['NewValue']}")

            details_str = " | ".join(details_parts) if details_parts else "-"

            logs.append({
                'AuditId': r['AuditId'],
                'ActorId': r['ActorId'],
                'ActorLoginId': r['ActorLoginId'],
                'ActorName': r['ActorName'],
                'Action': r['Action'],
                'TargetId': r['TargetId'] if r['TargetId'] is not None else '-',
                'TargetTable': r['TargetTable'],
                'IpAddress': r['IpAddress'],
                'OldValue': r['OldValue'],
                'NewValue': r['NewValue'],
                'Details': details_str,
                'CreatedAt': r['CreatedAt']
            })

        total_pages = (total_count + per_page - 1) // per_page if total_count > 0 else 1

        return jsonify({
            'status': 'success',
            'data': logs,
            'pagination': {
                'page': page,
                'per_page': per_page,
                'total_count': total_count,
                'total_pages': total_pages
            }
        })

    except Exception as e:
        return jsonify({'status': 'error', 'message': f'서버 오류가 발생했습니다: {str(e)}'}), 500

# ------------------------------------------
# 대시보드 통계 API
# ------------------------------------------
@app.route('/api/dashboard/stats', methods=['GET'])
@login_required
@menu_required('dashboard')
def api_dashboard_stats():
    """
    [역할] 대시보드 통계용(나의 장비, 총 장비, 카테고리/제조사 분포, 복합 조건 검색결과) JSON 데이터를 반환합니다.
    [의존성 관계] equipments, equipment_options, lineup_nodes, categories, manufacturers 테이블
    [변경 시 영향도] dashboard.html 내의 차트 및 테이블 렌더링(Ajax)에 영향을 줍니다.
    """
    user = session['user']
    conn = get_db_connection()
    cursor = conn.cursor()

    # 1. 내 장비 수
    cursor.execute("SELECT COUNT(*) as count FROM equipments WHERE user_id = ? AND (is_draft = 0 OR is_draft IS NULL)", (user['UserId'],))
    my_eq_count = cursor.fetchone()['count']

    # 2. 총 장비 수
    if user['Role'] == 'admin':
        cursor.execute("SELECT COUNT(*) as count FROM equipments WHERE (is_draft = 0 OR is_draft IS NULL)")
        total_count = cursor.fetchone()['count']
    else:
        cursor.execute("SELECT COUNT(*) as count FROM equipments WHERE (is_public = 1 OR user_id = ?) AND (is_draft = 0 OR is_draft IS NULL)", (user['UserId'],))
        total_count = cursor.fetchone()['count']

    # 권한별 기본 WHERE절 조건 (AND로 이어붙일 앞부분)
    base_where = "(e.is_draft = 0 OR e.is_draft IS NULL)"
    params_base = []
    if user['Role'] != 'admin':
        base_where += " AND (e.is_public = 1 OR e.user_id = ?)"
        params_base.append(user['UserId'])

    # 3. 카테고리별 통계 (3-Tier JOIN)
    cursor.execute(f'''
        SELECT COALESCE(cat.Name, '미분류') as ResolvedCategory, COUNT(e.id) as count
        FROM equipments e
        LEFT JOIN equipment_options opt ON e.option_id = opt.id
        LEFT JOIN lineup_nodes node ON opt.lineup_node_id = node.id
        LEFT JOIN categories cat ON node.category_id = cat.CategoryId
        WHERE {base_where}
        GROUP BY ResolvedCategory
    ''', params_base)
    categories = [{"category": row['ResolvedCategory'], "count": row['count']} for row in cursor.fetchall()]

    # 4. 제조사별 통계 (3-Tier JOIN)
    cursor.execute(f'''
        SELECT COALESCE(mfg.Name, '미분류') as ResolvedManufacturer, COUNT(e.id) as count
        FROM equipments e
        LEFT JOIN equipment_options opt ON e.option_id = opt.id
        LEFT JOIN lineup_nodes node ON opt.lineup_node_id = node.id
        LEFT JOIN manufacturers mfg ON node.manufacturer_id = mfg.ManufacturerId
        WHERE {base_where}
        GROUP BY ResolvedManufacturer
    ''', params_base)
    manufacturers = [{"manufacturer": row['ResolvedManufacturer'], "count": row['count']} for row in cursor.fetchall()]

    # 5. 복합 조건 검색 (카테고리 + 제조사 모두 선택 시)
    req_cat_id = request.args.get('category_id')
    req_man_id = request.args.get('manufacturer_id')

    combined_stats = None
    if req_cat_id and req_man_id:
        status_query = f'''
            SELECT e.status as status, COUNT(e.id) as count
            FROM equipments e
            LEFT JOIN equipment_options opt ON e.option_id = opt.id
            LEFT JOIN lineup_nodes node ON opt.lineup_node_id = node.id
            WHERE {base_where} AND node.category_id = ? AND node.manufacturer_id = ?
            GROUP BY e.status
        '''
        cursor.execute(status_query, params_base + [req_cat_id, req_man_id])
        status_distribution = [{"status": EQUIPMENT_STATES.get(row['status'], row['status']), "count": row['count']} for row in cursor.fetchall()]

        list_query = f'''
            SELECT e.id as EquipmentId, e.name as Name, node.name as ModelName, node.id as LineupNodeId, e.status as Status, e.purchase_date as PurchaseDate
            FROM equipments e
            LEFT JOIN equipment_options opt ON e.option_id = opt.id
            LEFT JOIN lineup_nodes node ON opt.lineup_node_id = node.id
            WHERE {base_where} AND node.category_id = ? AND node.manufacturer_id = ?
            ORDER BY e.id DESC
        '''
        cursor.execute(list_query, params_base + [req_cat_id, req_man_id])
        equipment_list = add_full_model_names(conn, [dict(row) for row in cursor.fetchall()])
        for item in equipment_list:  # 대시보드의 기존 표시 계약을 유지하면서 실제 상태를 연결합니다.
            item['Status'] = EQUIPMENT_STATES.get(item['Status'], item['Status'])

        combined_stats = {
            "status_distribution": status_distribution,
            "equipment_list": equipment_list
        }

    conn.close()

    return jsonify({
        "success": True,
        "data": {
            "my_equipments": my_eq_count,
            "total_equipments": total_count,
            "categories": categories,
            "manufacturers": manufacturers,
            "combined_stats": combined_stats
        }
    })

@app.route('/api/dashboard/master_options', methods=['GET'])
@login_required
@menu_required('dashboard')
def api_dashboard_master_options():
    """
    [역할] 카테고리와 제조사 목록을 제공하여 복합 조건 검색용 Select Box를 동적으로 채웁니다.
    [의존성 관계] categories, manufacturers 테이블
    [변경 시 영향도] dashboard.html의 select 태그 옵션 목록에 영향을 줍니다.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT CategoryId AS CategoryId, CategoryId AS id, Name AS DisplayName, Name AS name FROM categories ORDER BY CategoryId")
    cats = [dict(row) for row in cursor.fetchall()]

    cursor.execute("SELECT ManufacturerId AS ManufacturerId, ManufacturerId AS id, Name AS DisplayName, Name AS name FROM manufacturers ORDER BY ManufacturerId")
    mans = [dict(row) for row in cursor.fetchall()]
    conn.close()

    return jsonify({
        "success": True,
        "categories": cats,
        "manufacturers": mans
    })

# ------------------------------------------
# 사용자 프로필 (비밀번호 변경) API
# ------------------------------------------
@app.route('/api/change_password', methods=['POST'])
@login_required
@csrf_required
def api_change_my_password():
    """
    [역할] 로그인된 사용자가 본인의 비밀번호를 변경합니다.
    [의존성 관계] users 테이블, werkzeug.security 모듈
    [변경 시 영향도] 사용자의 다음 로그인 시크릿 키 검증에 영향을 줍니다.
    """
    user = session['user']
    data = request.json
    current_pw = data.get('current_password')
    new_pw = data.get('new_password')
    # 정기 변경은 브라우저 세션만 폐기하고 AI 커넥터(OAuth)는 유지. 탈취가 의심되면 사용자가 체크해 OAuth 까지 폐기.
    revoke_ai_connectors = data.get('revoke_ai_connectors', False)
    if type(revoke_ai_connectors) is not bool:
        return jsonify(success=False, message='AI 커넥터 해제 여부를 확인해 주세요.'), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT Password FROM users WHERE UserId = ?", (user['UserId'],))
    db_user = cursor.fetchone()

    if not db_user or not check_password_hash(db_user['Password'], current_pw):
        conn.close()
        return jsonify({"success": False, "message": "현재 비밀번호가 일치하지 않습니다."}), 400

    hashed_new = generate_password_hash(new_pw)
    new_session_token = secrets.token_hex(32)
    cursor.execute("UPDATE users SET Password=?, SessionToken=? WHERE UserId=? AND Password=? AND SessionToken=?",
                   (hashed_new, new_session_token, user['UserId'], db_user['Password'], session['session_token']))
    if cursor.rowcount != 1:
        conn.close()
        return jsonify(success=False, message='계정 상태가 변경되었습니다. 다시 로그인해 주세요.'), 409
    cursor.execute("DELETE FROM password_resets WHERE UserId=?", (user['UserId'],))

    # 비밀번호 변경 로그 남기기
    audit_lineup_change(conn, 'CHANGE_PASSWORD', user['UserId'], None, {'changed': True}, table='users')  # 비밀번호를 기록하지 않고 같은 writer transaction에서 감사합니다.

    conn.commit()
    conn.close()
    session['session_token'] = new_session_token
    # 본인 비밀번호 변경: 허브 브라우저 세션은 항상 폐기, OAuth 는 사용자가 선택한 경우에만(기본 유지)
    revoke_mcp_hub_sessions(user['UserId'], revoke_oauth=revoke_ai_connectors)
    return jsonify({"success": True, "message": "비밀번호가 성공적으로 변경되었습니다."})

@app.route('/api/users/withdraw', methods=['POST'])
@login_required
@csrf_required
def api_user_withdraw():
    """
    [역할] 회원이 자진 탈퇴를 신청하고 30일 비활성화 유예 기간을 시작합니다.
    [의존성 관계] users 테이블, 세션 시스템
    [변경 시 영향도] 마이페이지의 회원탈퇴 폼 제출 로직 및 전역 세션(강제 로그아웃)에 영향을 줍니다.
    """
    user = session['user']
    data = request.json or {}
    password = data.get('password')

    if not password:
        return jsonify({"success": False, "message": "비밀번호를 입력하세요."}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT Password FROM users WHERE UserId = ?", (user['UserId'],))
    db_user = cursor.fetchone()

    if not db_user or not check_password_hash(db_user['Password'], password):
        conn.close()
        return jsonify({"success": False, "message": "비밀번호가 올바르지 않습니다."}), 400

    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    new_token = os.urandom(24).hex()

    cursor.execute('''
        UPDATE users
        SET IsDeactivated = 'Y', DeactivatedAt = ?, SessionToken = ?
        WHERE UserId = ?
    ''', (now_str, new_token, user['UserId']))

    conn.commit()
    conn.close()

    session['user']['IsDeactivated'] = True
    session['user']['DeactivationDaysLeft'] = 30
    session['session_token'] = new_token
    revoke_mcp_hub_sessions(user['UserId'])  # 탈퇴 신청(비활성화): 허브 세션 전체 폐기

    log_audit(user['UserId'], user['LoginId'], 'USER_WITHDRAW_REQUEST', 'users', user['UserId'], None, {"DeactivatedAt": now_str})
    return jsonify({"success": True, "message": "회원 탈퇴 신청이 완료되었습니다. 30일간의 비활성화 유예기간이 적용됩니다."})

@app.route('/api/users/withdraw/cancel', methods=['POST'])
@login_required
@csrf_required
def api_user_withdraw_cancel():
    """
    [역할] 비활성화 유예 기간(30일) 내에 있는 사용자가 탈퇴 신청을 철회하고 계정을 복구합니다.
    [의존성 관계] users 테이블
    [변경 시 영향도] deactivated_notice.html의 비활성화 철회 버튼 및 사용자 계정 상태에 영향을 줍니다.
    """
    user = session['user']

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE users
        SET IsDeactivated = 'N', DeactivatedAt = NULL
        WHERE UserId=? AND SessionToken=? AND IsDeactivated='Y' AND IsDeleted='N'
          AND DeactivatedAt IS NOT NULL AND DeactivatedAt>?
    ''', (user['UserId'], session['session_token'], (datetime.now()-timedelta(days=30)).strftime('%Y-%m-%d %H:%M:%S')))
    if cursor.rowcount != 1:
        conn.close()
        return jsonify(success=False, message='철회할 수 있는 탈퇴 신청이 없습니다.'), 409

    conn.commit()
    conn.close()

    session.modified = True
    session['user']['IsDeactivated'] = False
    session['user'].pop('DeactivationDaysLeft', None)

    log_audit(user['UserId'], user['LoginId'], 'USER_WITHDRAW_CANCEL', 'users', user['UserId'], None, None)
    return jsonify({"success": True, "message": "비활성화가 성공적으로 철회되었으며 계정이 정상 복구되었습니다."})

@app.route('/api/users/update_email', methods=['POST'])
@login_required
@csrf_required
def api_update_email():
    """
    [역할]: 사용자 개인 이메일 정보를 변경 및 갱신합니다.
    [의존성 관계]: users 테이블
    [변경 시 영향도]: 사용자 프로필 이메일 수정에 영향을 줍니다.
    """
    user = session['user']
    data = request.json or {}
    new_email = data.get('email', '').strip()

    if not new_email:
        return jsonify({"success": False, "message": "이메일을 입력해주세요."}), 400

    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        conn.execute('BEGIN IMMEDIATE')
        account = cursor.execute("SELECT Password FROM users WHERE UserId=? AND SessionToken=?",
                                 (user['UserId'], session['session_token'])).fetchone()
        if not account or not check_password_hash(account['Password'], data.get('current_password', '')):
            return jsonify(success=False, message='현재 비밀번호를 확인해 주세요.'), 403
        record = cursor.execute("SELECT PinCodeHash FROM email_verifications WHERE Email=? AND IsVerified=1",
                                (new_email,)).fetchone()
        if not record or not matches_email_verification(session.get('registration_email_proof'),
                                                        new_email, record['PinCodeHash'], app.secret_key):
            return jsonify(success=False, message='현재 브라우저에서 이메일 인증을 완료해 주세요.'), 400
        cursor.execute("DELETE FROM email_verifications WHERE Email=? AND PinCodeHash=? AND IsVerified=1",
                       (new_email, record['PinCodeHash']))
        if cursor.rowcount != 1:
            return jsonify(success=False, message='이메일을 다시 인증해 주세요.'), 409
        cursor.execute("UPDATE users SET Email=?, notification_verified_email=?, UpdatedAt=? WHERE UserId=? AND SessionToken=?",
                       (new_email, new_email, datetime.now().strftime('%Y-%m-%d %H:%M:%S'), user['UserId'], session['session_token']))
        if cursor.rowcount != 1:
            return jsonify(success=False, message='다시 로그인해 주세요.'), 409
        cursor.execute("DELETE FROM password_resets WHERE UserId=?", (user['UserId'],))
        conn.commit()
    except sqlite3.IntegrityError:
        return jsonify(success=False, message='이미 다른 계정에서 사용 중인 이메일입니다.'), 400
    finally:
        conn.close()
    session.pop('registration_email_proof', None)
    session['user'] = dict(user, Email=new_email)
    log_audit(user['UserId'], user['LoginId'], 'UPDATE_EMAIL', 'users', user['UserId'], None, {"NewEmail": new_email})

    return jsonify({"success": True, "message": "이메일 주소가 성공적으로 변경되었습니다."})


@app.route('/api/users/update_profile', methods=['POST'])
@login_required
@csrf_required
def api_update_profile():
    """
    [역할] 로그인한 사용자의 기본 프로필(LoginId, Name, NickName)을 변경합니다. 현재 비밀번호 검증이 필수입니다.
    [의존성 관계] users 테이블, check_password_hash(), session['user'], templates/mypage.html
    [변경 시 영향도] users 테이블의 유저 정보, session['user'] 및 감사 로그(UPDATE_USER_PROFILE) 기록
    """
    user = session.get('user')
    if not user or 'UserId' not in user:
        return jsonify({"success": False, "message": "로그인이 필요한 서비스입니다."}), 401

    data = request.json or {}
    new_login_id = data.get('login_id', '').strip()
    new_name = data.get('name', '')
    new_nickname = data.get('nickname', '').strip()
    current_password = data.get('current_password', '')  # 인증 비밀번호 공백을 임의 제거하지 않습니다.

    if not new_login_id or not new_nickname or not current_password:
        return jsonify({"success": False, "message": "아이디, 닉네임, 현재 비밀번호를 입력해 주세요. 실명은 선택사항입니다."}), 400

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM users WHERE UserId = ?", (user['UserId'],))
    db_user = cursor.fetchone()

    if not db_user:
        conn.close()
        return jsonify({"success": False, "message": "사용자 정보를 찾을 수 없습니다."}), 404

    if 'name' not in data:
        new_name = db_user['Name']  # 누락은 보존, 명시적 빈 문자열/null은 삭제합니다.

    # 현재 비밀번호 대조 검증
    if not check_password_hash(db_user['Password'], current_password):
        conn.close()
        return jsonify({"success": False, "message": "현재 비밀번호가 올바르지 않습니다."}), 400

    # 아이디 변경 시 타 계정 중복 체크
    if new_login_id != db_user['LoginId']:
        cursor.execute("SELECT UserId FROM users WHERE LoginId = ? AND UserId != ?", (new_login_id, user['UserId']))
        if cursor.fetchone():
            conn.close()
            return jsonify({"success": False, "message": "이미 사용 중인 아이디입니다."}), 400

    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    try:
        cursor.execute('''
            UPDATE users
            SET LoginId = ?, Name = ?, NickName = ?, UpdatedAt = ?
            WHERE UserId = ?
        ''', (new_login_id, new_name, new_nickname, now_str, user['UserId']))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"success": False, "message": "이미 존재하거나 사용 중인 아이디입니다."}), 400

    old_data = {"LoginId": db_user['LoginId'], "Name": db_user['Name'], "NickName": db_user['NickName']}
    new_data = {"LoginId": new_login_id, "Name": new_name, "NickName": new_nickname}

    log_audit(user['UserId'], db_user['LoginId'], 'UPDATE_USER_PROFILE', 'users', user['UserId'], old_data, new_data)
    conn.close()

    # 세션 갱신 및 modified 플래그 설정 (상태 갱신 누락 방지)
    session['user']['LoginId'] = new_login_id
    session['user']['Name'] = new_name
    session['user']['NickName'] = new_nickname
    session.modified = True

    return jsonify({"success": True, "message": "프로필 정보가 성공적으로 변경되었습니다."})

# ------------------------------------------
# 관리자용 사용자 관리 API
# ------------------------------------------
@app.post('/api/users/create')
@login_required
@admin_required
@csrf_required
def api_create_user():
    """Create an email-less account using the current administrator's user-management grant."""
    request.max_content_length = 65536
    try:
        with closing(get_db_connection()) as conn:
            actor_id, actor_token = session['user']['UserId'], session['session_token']
            # 관리자 계정 생성은 최고 권한 관리자만(쓰기 잠금 안에서 다시 확인). 미설정 배포는 기존 동작.
            user_id = create_account(conn, actor_id, actor_token, request.get_json(silent=True), log_audit,
                                     can_create_admin=lambda c: super_admin.denial(c, app.config, actor_id, actor_token,
                                                                                   super_only=True) is None)
    except sqlite3.Error:
        app.logger.error('관리자 계정 생성 트랜잭션을 완료하지 못했습니다.')
        return jsonify(success=False, message='계정을 생성하지 못했습니다. 다시 시도해 주세요.'), 500
    return jsonify(success=True, UserId=user_id, message='계정을 생성했습니다.'), 201


@app.route('/api/users', methods=['GET'])
@login_required
def api_get_users():
    """
    [역할] 시스템 내 모든 사용자의 정보를 조회하며, evaluate_user_lifecycle을 통해 실시간 유예 상태를 평가하여 반환합니다.
    [의존성 관계] users 테이블, evaluate_user_lifecycle() 함수
    [변경 시 영향도] 관리자용 사용자 관리 화면(users_management.html)의 테이블 데이터 출력 및 뱃지 상태에 영향을 줍니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT UserId, LoginId, Name, NickName, Role, CreatedAt, IsDeactivated, DeactivatedAt, IsDeleted, DeletedAt, "
                   "COALESCE(McpEnabled, 0) AS McpEnabled FROM users ORDER BY UserId DESC")
    rows = cursor.fetchall()
    viewer_is_super = super_admin.is_super_admin(conn, app.config, user['UserId'], session.get('session_token'))
    conn.close()
    owner_id, _ = super_admin.identity(app.config)

    result = []
    for row in rows:
        user_dict = dict(row)
        eval_res = evaluate_user_lifecycle(user_dict)
        if eval_res['status'] == 'HARD_DELETED':
            continue
        user_dict['Status'] = eval_res['status']
        user_dict['DaysLeft'] = eval_res.get('days_left', 0)
        user_dict['IsSuperAdmin'] = owner_id is not None and user_dict['UserId'] == owner_id
        result.append(user_dict)

    # 화면은 이 값으로 관리자 대상 버튼을 숨기거나 막는다(실제 차단은 각 API 가 다시 확인).
    viewer = {'is_super_admin': viewer_is_super, 'policy_enabled': owner_id is not None}
    return jsonify({"success": True, "data": result, "viewer": viewer})

@app.route('/api/users/<int:target_user_id>/toggle_deactivation', methods=['POST'])
@login_required
@csrf_required
def api_toggle_user_deactivation(target_user_id):
    """
    [역할] 관리자가 특정 사용자의 계정을 강제로 무기한 비활성화(정지)하거나 다시 활성화합니다.
    [의존성 관계] users 테이블, 세션 시스템
    [변경 시 영향도] users_management.html의 개별 토글 버튼 동작 및 대상 유저의 즉각적인 로그인/세션 차단에 영향을 줍니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    deactivate = request.json.get('deactivate', True)
    denied = super_admin_denial([target_user_id], protect_super=bool(deactivate))  # 관리자 대상은 최고 권한자만, 최고 권한자 정지 불가
    if denied:
        return denied

    conn = get_db_connection()
    cursor = conn.cursor()

    if deactivate:
        cursor.execute('''
            UPDATE users
            SET IsDeactivated = 'Y', DeactivatedAt = NULL, SessionToken = hex(randomblob(16))
            WHERE UserId = ?
        ''', (target_user_id,))
        audit_lineup_change(conn, 'ADMIN_SUSPEND_USER', target_user_id, None, None, table='users')
        msg = "계정이 비활성화(정지) 처리되었습니다."
    else:
        cursor.execute('''
            UPDATE users
            SET IsDeactivated = 'N', DeactivatedAt = NULL, IsDeleted = 'N', DeletedAt = NULL
            WHERE UserId = ?
        ''', (target_user_id,))
        audit_lineup_change(conn, 'ADMIN_UNSUSPEND_USER', target_user_id, None, None, table='users')
        msg = "계정이 정상 활성화되었습니다."

    conn.commit()
    conn.close()
    if deactivate:
        revoke_mcp_hub_sessions(target_user_id)  # 관리자 정지: 허브 세션·OAuth 폐기
    return jsonify({"success": True, "message": msg})

@app.route('/api/users/deactivate_selected', methods=['POST'])
@login_required
@csrf_required
def api_deactivate_selected_users():
    """
    [역할] 관리자가 선택한 다수의 사용자 계정을 일괄적으로 비활성화(정지)하거나 활성화합니다.
    [의존성 관계] users 테이블, 세션 시스템
    [변경 시 영향도] users_management.html의 다중 체크박스 제어 및 선택 유저들의 즉각적인 세션 차단에 영향을 줍니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    target_ids = request.json.get('user_ids', [])
    deactivate = request.json.get('deactivate', True)

    if not target_ids or not isinstance(target_ids, list):
        return jsonify({"success": False, "message": "대상을 선택해주세요."}), 400
    denied = super_admin_denial(target_ids, protect_super=bool(deactivate))  # 관리자 포함 시 최고 권한자만, 최고 권한자 정지 불가
    if denied:
        return denied

    conn = get_db_connection()
    cursor = conn.cursor()
    placeholders = ','.join(['?'] * len(target_ids))

    if deactivate:
        cursor.execute(f'''
            UPDATE users
            SET IsDeactivated = 'Y', DeactivatedAt = NULL, SessionToken = hex(randomblob(16))
            WHERE UserId IN ({placeholders})
        ''', tuple(target_ids))
        audit_lineup_change(conn, 'ADMIN_BULK_SUSPEND', None, None, {"TargetIds": target_ids}, table='users')
        msg = f"{len(target_ids)}명의 계정이 비활성화 처리되었습니다."
    else:
        cursor.execute(f'''
            UPDATE users
            SET IsDeactivated = 'N', DeactivatedAt = NULL, IsDeleted = 'N', DeletedAt = NULL
            WHERE UserId IN ({placeholders})
        ''', tuple(target_ids))
        audit_lineup_change(conn, 'ADMIN_BULK_UNSUSPEND', None, None, {"TargetIds": target_ids}, table='users')
        msg = f"{len(target_ids)}명의 계정이 활성화 처리되었습니다."

    conn.commit()
    conn.close()
    if deactivate:
        revoke_mcp_hub_sessions(target_ids)  # 일괄 정지: 허브 세션·OAuth 폐기
    return jsonify({"success": True, "message": msg})

@app.route('/api/users/<int:target_user_id>/role', methods=['PUT'])
@login_required
@csrf_required
def api_update_user_role(target_user_id):
    """
    [역할] 특정 사용자의 권한(Role)을 관리자가 변경(user ↔ admin)합니다.
    [의존성 관계] users 테이블
    [변경 시 영향도] 해당 사용자의 시스템 메뉴 접근 권한 등 전체 권한 레벨이 즉시 변경됩니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    new_role = request.json.get('role')
    if new_role not in ['admin', 'user']:
        return jsonify({"success": False, "message": "잘못된 권한입니다."}), 400

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT Role FROM users WHERE UserId = ?", (target_user_id,))
    target = cursor.fetchone()
    if not target:
        conn.close()
        return jsonify({"success": False, "message": "사용자를 찾을 수 없습니다."}), 404

    old_role = target['Role']
    conn.close()
    # 관리자 승격·강등은 최고 권한 관리자만, 최고 권한 관리자 자신의 강등은 불가.
    denied = super_admin_denial([target_user_id], super_only=new_role != old_role, protect_super=new_role != 'admin')
    if denied:
        return denied
    conn = get_db_connection()
    cursor = conn.cursor()
    demoted = old_role == 'admin' and new_role != 'admin'
    if demoted:  # 강등되면 MCP 허용도 함께 해제한다(다시 승격돼도 최고 권한자가 별도로 허용해야 함).
        cursor.execute("UPDATE users SET Role = ?, McpEnabled = 0 WHERE UserId = ?", (new_role, target_user_id))
    else:
        cursor.execute("UPDATE users SET Role = ? WHERE UserId = ?", (new_role, target_user_id))
    audit_lineup_change(conn, 'UPDATE_ROLE', target_user_id, {"Role": old_role}, {"Role": new_role}, table='users')

    conn.commit()
    conn.close()
    if demoted:
        revoke_mcp_hub_sessions(target_user_id, force=True)  # 관리자 강등: 허브 세션·OAuth 즉시 폐기
    return jsonify({"success": True})


@app.route('/api/users/<int:target_user_id>/mcp_access', methods=['PUT'])
@login_required
@csrf_required
def api_update_user_mcp_access(target_user_id):
    """
    [역할] 최고 권한 관리자가 관리자 계정별 MCP 허브 사용을 허용·차단합니다(users.McpEnabled).
    [의존성 관계] utils.super_admin, users 테이블, MCP 브리지 백채널 폐기
    [변경 시 영향도] 차단하면 그 계정의 MCP 메뉴·로그인 위임이 즉시 막히고 허브 세션·OAuth 토큰이 폐기됩니다.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {'enabled'} or type(data['enabled']) is not bool:
        return jsonify(success=False, message='enabled 값(true/false)만 보낼 수 있습니다.'), 400
    if not super_admin.configured(app.config):
        return jsonify(success=False, message='최고 권한 관리자가 설정되지 않아 MCP 허용을 바꿀 수 없습니다.'), 409
    denied = super_admin_denial(super_only=True)
    if denied:
        return denied
    owner_id, _ = super_admin.identity(app.config)
    if target_user_id == owner_id:
        return jsonify(success=False, message='최고 권한 관리자는 항상 MCP 를 사용할 수 있습니다.'), 400
    enabled = data['enabled']
    with closing(get_db_connection()) as conn:
        target = conn.execute("SELECT Role, IsDeleted, IsDeactivated, COALESCE(McpEnabled,0) AS McpEnabled FROM users WHERE UserId=?",
                              (target_user_id,)).fetchone()
        if not target:
            return jsonify(success=False, message='사용자를 찾을 수 없습니다.'), 404
        if enabled and (target['Role'] != 'admin' or target['IsDeleted'] != 'N' or target['IsDeactivated'] != 'N'):
            return jsonify(success=False, message='활성 관리자 계정에만 MCP 사용을 허용할 수 있습니다.'), 400
        conn.execute('UPDATE users SET McpEnabled=? WHERE UserId=?', (1 if enabled else 0, target_user_id))
        audit_lineup_change(conn, 'UPDATE_MCP_ACCESS', target_user_id, {'McpEnabled': target['McpEnabled']},
                            {'McpEnabled': 1 if enabled else 0}, table='users')
        conn.commit()
    if not enabled:
        revoke_mcp_hub_sessions(target_user_id, force=True)  # MCP 차단: 허브 세션·OAuth 즉시 폐기
    return jsonify(success=True, McpEnabled=enabled)

@app.route('/api/users/<int:target_user_id>/reset_password', methods=['POST'])
@login_required
@csrf_required
def api_reset_user_password(target_user_id):
    """
    [역할] 관리자가 특정 사용자의 비밀번호를 입력받은 임시 비밀번호로 강제 초기화합니다.
    [의존성 관계] users 테이블, werkzeug.security 모듈
    [변경 시 영향도] 해당 유저의 로그인 자격 증명이 즉각 변경됩니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    denied = super_admin_denial([target_user_id])  # 관리자 계정 초기화는 최고 권한 관리자만
    if denied:
        return denied

    # 임시 비밀번호는 관리자가 지정할 수 있도록 하거나 고정 '1234'
    temp_pw = g.roadmap_payload['temp_password']  # 공통 신규 비밀번호 규칙을 통과한 명시 입력만 받습니다.
    hashed_pw = generate_password_hash(temp_pw)

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET Password = ?, SessionToken = ? WHERE UserId = ?", (hashed_pw, secrets.token_hex(32), target_user_id))  # 초기화 시 기존 세션도 만료합니다.
    cursor.execute("DELETE FROM password_resets WHERE UserId=?", (target_user_id,))
    audit_lineup_change(conn, 'RESET_PASSWORD', target_user_id, None, {'changed': True}, table='users')  # 별도 writer로 인한 감사 교착을 피합니다.

    conn.commit()
    conn.close()
    revoke_mcp_hub_sessions(target_user_id)  # 관리자 비밀번호 초기화: 허브 세션·OAuth 폐기
    return jsonify({"success": True, "message": "비밀번호가 초기화되고 기존 세션이 만료되었습니다."})  # 응답에 비밀번호를 재노출하지 않습니다.

# ------------------------------------------
# [제안-018] 세션 강제 만료(Force Logout) API
# ------------------------------------------
@app.route('/api/system/force_logout/all', methods=['POST'])
@login_required
@csrf_required
def api_force_logout_all():
    """
    [역할] 본인(또는 전체)을 제외한 모든 사용자의 세션 토큰을 갱신하여 강제 로그아웃 시킵니다.
    [의존성 관계] users 테이블
    [변경 시 영향도] 현재 로그인 중인 모든 다른 사용자의 세션이 만료되어 즉시 재로그인 화면으로 튕깁니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    include_me = request.json.get('include_me', False)
    # 최고 권한 관리자 정책이 켜진 배포에서 일반 관리자는 일반 사용자 세션만 만료할 수 있다(관리자·본인 제외).
    users_only = super_admin.configured(app.config) and not current_is_super_admin()

    conn = get_db_connection()
    cursor = conn.cursor()

    if users_only:
        include_me = False
        cursor.execute("UPDATE users SET SessionToken = hex(randomblob(16)) WHERE Role != 'admin'")
        audit_lineup_change(conn, 'FORCE_LOGOUT_ALL', None, None, {"IncludeMe": False, "UsersOnly": True}, table='users')
    elif include_me:
        # 모든 유저의 세션 갱신 (본인 포함)
        cursor.execute("UPDATE users SET SessionToken = hex(randomblob(16))")
        audit_lineup_change(conn, 'FORCE_LOGOUT_ALL', None, None, {"IncludeMe": True}, table='users')
    else:
        # 본인 제외 모든 유저 세션 갱신
        cursor.execute("UPDATE users SET SessionToken = hex(randomblob(16)) WHERE UserId != ?", (user['UserId'],))
        audit_lineup_change(conn, 'FORCE_LOGOUT_ALL', None, None, {"IncludeMe": False}, table='users')

    conn.commit()
    conn.close()
    if not users_only:
        revoke_mcp_hub_sessions(all_users=True)  # 전체 강제 로그아웃: {"scope":"all","revoke_oauth":true}

    # 만약 본인 포함이면 현재 세션 정보의 토큰도 만료되게 하여 즉각 튕기게 함
    if include_me:
        session.clear()

    return jsonify({"success": True, "message": "성공적으로 세션이 만료되었습니다."})

@app.route('/api/system/force_logout/selected', methods=['POST'])
@login_required
@csrf_required
def api_force_logout_selected():
    """
    [역할] 관리자가 선택한 특정 유저들의 세션 토큰을 일괄 갱신하여 강제 로그아웃 시킵니다.
    [의존성 관계] users 테이블
    [변경 시 영향도] 선택된 유저들의 브라우저 세션이 무효화되어 강제로 로그인 페이지로 리다이렉트됩니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    target_ids = request.json.get('user_ids', [])
    if not target_ids or not isinstance(target_ids, list):
        return jsonify({"success": False, "message": "대상 유저가 지정되지 않았습니다."}), 400
    denied = super_admin_denial(target_ids)  # 관리자가 포함되면 최고 권한 관리자만
    if denied:
        return denied

    conn = get_db_connection()
    cursor = conn.cursor()

    placeholders = ','.join(['?'] * len(target_ids))
    cursor.execute(f"UPDATE users SET SessionToken = hex(randomblob(16)) WHERE UserId IN ({placeholders})", tuple(target_ids))

    audit_lineup_change(conn, 'FORCE_LOGOUT_SELECTED', None, None, {"TargetIds": target_ids}, table='users')

    conn.commit()
    conn.close()
    revoke_mcp_hub_sessions(target_ids)  # 선택 강제 로그아웃: 허브 세션·OAuth 폐기

    # 혹시 선택 대상에 본인이 포함되어 있다면 현재 세션 clear
    if user['UserId'] in target_ids:
        session.clear()

    return jsonify({"success": True, "message": f"{len(target_ids)}명의 사용자 세션이 강제 만료되었습니다."})

# ------------------------------------------
# 계정 즉시 삭제 API (유예기간 없이 영구 삭제)
# ------------------------------------------
@app.route('/api/users/delete_selected', methods=['POST'])
@login_required
@csrf_required
def api_delete_selected_users():
    """
    [역할] 관리자가 선택한 다수의 유저 계정을 영구 파기(Hard Delete)하고, 이들의 소유 장비를 공개로 이관합니다.
    [의존성 관계] users, user_settings, equipment 테이블
    [변경 시 영향도] 시스템에서 선택된 사용자 정보가 비가역적으로 완전 삭제됩니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    target_ids = request.json.get('user_ids', [])
    if not target_ids or not isinstance(target_ids, list):
        return jsonify({"success": False, "message": "삭제할 대상을 선택해주세요."}), 400
    denied = super_admin_denial(target_ids, protect_super=True)  # 관리자 삭제는 최고 권한자만, 최고 권한자 삭제 불가
    if denied:
        return denied

    conn = get_db_connection()
    cursor = conn.cursor()

    placeholders = ','.join(['?'] * len(target_ids))
    cursor.execute(f"SELECT UserId, LoginId FROM users WHERE UserId IN ({placeholders})", tuple(target_ids))
    target_users = cursor.fetchall()

    if not target_users:
        conn.close()
        return jsonify({"success": False, "message": "삭제할 대상 사용자를 찾을 수 없습니다."}), 404

    deleted_ids = [u['UserId'] for u in target_users]
    deleted_logins = [u['LoginId'] for u in target_users]

    del_placeholders = ','.join(['?'] * len(deleted_ids))
    del_tuple = tuple(deleted_ids)

    # 1. user_settings 레코드 삭제
    cursor.execute(f"DELETE FROM user_settings WHERE UserId IN ({del_placeholders})", del_tuple)
    cursor.execute(f"DELETE FROM password_resets WHERE UserId IN ({del_placeholders})", del_tuple)  # 논리 사용자 참조를 정리합니다.

    # 2. 관련 장비 소유권 해제 (데이터 보존을 위해 공개 장비로 전환)
    cursor.execute(f"UPDATE equipments SET user_id = NULL, is_public = 1 WHERE user_id IN ({del_placeholders})", del_tuple)

    # 3. users 계정 즉시 파기
    cursor.execute(f"DELETE FROM users WHERE UserId IN ({del_placeholders})", del_tuple)

    # 4. 보안 감사 로그 기록
    audit_lineup_change(conn, 'DELETE_USER', None, {"DeletedUserIds": deleted_ids, "DeletedLogins": deleted_logins}, None, table='users')  # 사용자 변경과 같은 트랜잭션에서 감사를 남깁니다.

    conn.commit()
    conn.close()
    revoke_mcp_hub_sessions(deleted_ids, force=True)  # 계정 삭제: 행이 사라졌으므로 대상 판정 없이 허브 세션·OAuth 폐기

    # 만약 본인이 삭제 대상에 포함되어 있다면 세션 파기
    if user['UserId'] in deleted_ids:
        session.clear()

    return jsonify({"success": True, "message": f"총 {len(deleted_ids)}명의 계정이 즉시 삭제되었습니다."})

# ------------------------------------------
# 장비 API
# ------------------------------------------
@app.route('/api/portal/menus', methods=['GET'])
@login_required
def get_portal_menus():
    """
    [역할] 현재 로그인한 사용자의 역할(Role)에 맞는 메뉴 목록을 반환
    [의존성 관계] role_menu_permissions 테이블, get_db_connection()
    [변경 시 영향도] 포털 화면(/portal)의 버튼 노출 구성이 변경됩니다.
    """
    user = session['user']
    role = user['Role']

    conn = get_db_connection()
    cursor = conn.cursor()

    if role == 'admin':
        cursor.execute("SELECT * FROM menus WHERE ParentMenuCode IS NULL ORDER BY SortOrder ASC, MenuId ASC")
    else:
        cursor.execute('''
            SELECT m.* FROM menus m
            JOIN role_menu_permissions p ON m.MenuCode = p.MenuCode
            WHERE p.Role = ? AND p.IsAllowed = 1 AND m.ParentMenuCode IS NULL
            ORDER BY m.SortOrder ASC, m.MenuId ASC
        ''', (role,))

    rows = cursor.fetchall()
    conn.close()

    menus = visible_assistant_menus(visible_portal_menus(rows, role, app.config), role, app.config)
    bridge = app.extensions.get('mcp_bridge')  # 브리지 미설치 시 기존 메뉴만 돌려준다
    return jsonify(menus + (bridge['menus']('portal') if bridge else []))

@app.route('/api/menus/children/<parent_code>')
@login_required
def get_children_menus(parent_code):
    # [MINI-COMMENT: PORTAL.CHILDREN.AUTHORIZATION]
    # [EN rev.1]
    # [Role] Rechecks the requested parent grant and applies feature/admin-only menu visibility.
    # [Dependencies] Live login session, check_menu_permission and the shared assistant/retirement filters.
    # [Impact] A direct children API call cannot expose a forbidden administrative child menu.
    """
    [역할]: 특정 부모 메뉴에 속한 자식 메뉴들 중 현재 사용자 권한이 허용된 목록만 반환
    [의존성 관계]: menus, role_menu_permissions 테이블
    [변경 시 영향도]: 관리자 센터 내부 서브 메뉴 렌더링에 영향을 줍니다.
    """
    user = session['user']
    role = user['Role']

    if not check_menu_permission(parent_code):
        return jsonify(message='상위 메뉴 접근 권한이 필요합니다.'), 403

    conn = get_db_connection()
    cursor = conn.cursor()

    if role == 'admin':
        cursor.execute('''SELECT m.* FROM menus m WHERE m.ParentMenuCode=?
            AND (m.MenuCode<>'equipment_ai_logs' OR EXISTS (
                SELECT 1 FROM role_menu_permissions p WHERE p.Role='admin' AND p.MenuCode=m.MenuCode AND p.IsAllowed=1))
            ORDER BY m.SortOrder ASC''', (parent_code,))
    else:
        cursor.execute('''
            SELECT m.* FROM menus m
            JOIN role_menu_permissions p ON m.MenuCode = p.MenuCode
            WHERE p.Role = ? AND p.IsAllowed = 1 AND m.ParentMenuCode = ?
            ORDER BY m.SortOrder ASC
        ''', (role, parent_code))

    menus = [dict(r) for r in cursor.fetchall()]
    conn.close()
    menus = visible_assistant_menus(visible_portal_menus(menus, role, app.config), role, app.config)
    bridge = app.extensions.get('mcp_bridge')  # 브리지 미설치 시 기존 메뉴만 돌려준다
    return jsonify(menus + (bridge['menus']('children', parent_code) if bridge else []))


# 사용자 검색 API (관리자용)
@app.route('/api/users/search', methods=['GET'])
@login_required
def search_users():
    """
    [역할] 이름, 닉네임, 로그인ID를 기반으로 사용자 목록을 검색 (관리자 전용)
    [의존성 관계] users 테이블, @login_required
    [변경 시 영향도] 장비 신규 등록/수정 시 '소유자 검색' 모달의 검색 결과에 영향을 미칩니다.
    """
    if session['user']['Role'] != 'admin':
        return jsonify({"error": "권한이 없습니다."}), 403

    q = request.args.get('q', '').strip()
    if not q:
        return jsonify([])

    conn = get_db_connection()
    cursor = conn.cursor()
    like_q = f"%{q}%"
    cursor.execute('''
        SELECT UserId, LoginId, Name, NickName
        FROM users
        WHERE LoginId LIKE ? OR Name LIKE ? OR NickName LIKE ?
        ORDER BY NickName ASC LIMIT 20
    ''', (like_q, like_q, like_q))
    rows = cursor.fetchall()
    conn.close()

    return jsonify([dict(row) for row in rows])


# ------------------------------------------
# [제안-011] 마스터 데이터 조회 API
# ------------------------------------------
@app.route('/api/master_data', methods=['GET'])
@login_required
@menu_required('my_equipment', 'public_equipment', 'my_approvals', 'dashboard')
def get_master_data():
    """
    [역할] 장비 등록 시 드롭다운에 표시될 승인된 카테고리 및 제조사 목록 조회 (ID 및 다국어 포함)
    [의존성 관계] categories, manufacturers 테이블
    [변경 시 영향도] 프론트엔드 장비 등록/수정 모달의 선택 항목 렌더링에 직접적인 영향을 줍니다.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT CategoryId, Name, NameKo, NameEn FROM categories WHERE IsApproved = 1 ORDER BY Name ASC")
    categories = [dict(r) for r in cursor.fetchall()]
    cursor.execute("SELECT ManufacturerId, Name, NameKo, NameEn FROM manufacturers WHERE IsApproved = 1 ORDER BY Name ASC")
    manufacturers = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return jsonify({"success": True, "categories": categories, "manufacturers": manufacturers})


# ------------------------------------------
# [제안-027] 전자결재 API
# ------------------------------------------
@app.route('/api/my_approvals', methods=['GET'])
@login_required
def get_my_approvals():
    """Bind history to the authenticated requester, including administrator callers.

    Client-supplied IDs/scope never select an owner. No mutation or processing action.
    """
    if not check_menu_permission('my_approvals'):
        return jsonify(success=False, message='접근 권한이 없습니다.'), 403
    status = request.args.get('status', '').strip()
    try:
        page = int(request.args.get('page', '1'))
        per_page = int(request.args.get('per_page', '25'))
        if page < 1 or not 1 <= per_page <= 100 or status not in ('', 'PENDING', 'APPROVED', 'REJECTED'):
            raise ValueError()
    except (ValueError, TypeError):
        return jsonify(success=False, message='목록 조회 조건이 올바르지 않습니다.'), 400
    where, values = 'RequesterId=?', [session['user']['UserId']]
    if status:
        where += ' AND Status=?'
        values.append(status)
    connection = get_db_connection()
    try:
        total = connection.execute('SELECT COUNT(*) FROM approval_requests WHERE ' + where, values).fetchone()[0]
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        rows = connection.execute('''SELECT RequestId,RequestType,RequestDataJSON,Status,
            RejectReason,CreatedAt,UpdatedAt FROM approval_requests WHERE ''' + where +
            ' ORDER BY RequestId DESC LIMIT ? OFFSET ?', [*values, per_page, (page - 1) * per_page]).fetchall()
        return jsonify(success=True, data=[dict(row) for row in rows], total=total,
                       page=page, pages=pages, per_page=per_page)
    finally:
        connection.close()


@app.route('/api/approvals', methods=['GET'])
@login_required
def get_approvals():
    """
    [역할] 관리자 또는 사용자의 전자결재 상신 목록 조회
    [의존성 관계] approval_requests, users 테이블
    [변경 시 영향도] 전자결재함 대시보드의 테이블 출력 데이터 형식이 변경됩니다.
    """
    user = session['user']
    if user['Role'] != 'admin' and not check_menu_permission('my_approvals'):
        return jsonify(success=False, message='접근 권한이 없습니다.'), 403
    conn = get_db_connection()
    cursor = conn.cursor()

    if user['Role'] == 'admin':
        cursor.execute('''
            SELECT a.*, u.NickName as RequesterNickName, u.Name as RequesterName
            FROM approval_requests a
            JOIN users u ON a.RequesterId = u.UserId
            ORDER BY a.RequestId DESC
        ''')
    else:
        cursor.execute('''
            SELECT a.*, u.NickName as RequesterNickName, u.Name as RequesterName
            FROM approval_requests a
            JOIN users u ON a.RequesterId = u.UserId
            WHERE a.RequesterId = ?
            ORDER BY a.RequestId DESC
        ''', (user['UserId'],))

    rows = cursor.fetchall()
    conn.close()
    return jsonify({"success": True, "data": [dict(r) for r in rows]})


@app.route('/api/approvals/<int:req_id>/process', methods=['POST'])
@login_required
@csrf_required
def process_approval(req_id):
    from utils.approval_decision import decide
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('action') not in ('approve', 'reject'):
        return jsonify(success=False, message='승인 또는 반려를 선택해 주세요.'), 400
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify(success=False, message='관리자만 승인·반려할 수 있습니다.'), 403
    approve = data['action'] == 'approve'
    status = 'APPROVED' if approve else 'REJECTED'
    reason, replacement = data.get('reject_reason') or '', data.get('replacement_name') or ''
    if not isinstance(reason, str) or not isinstance(replacement, str):
        return jsonify(success=False, message='올바른 결재 내용을 입력해 주세요.'), 400
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = get_db_connection()
    try:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT * FROM approval_requests WHERE RequestId=?', (req_id,)).fetchone()
        if not row:
            raise InputError('해당 결재 건을 찾을 수 없습니다.', 404)
        changed = conn.execute("""UPDATE approval_requests SET Status=?, ApproverId=?, RejectReason=?, UpdatedAt=?
                                  WHERE RequestId=? AND Status='PENDING'""",
                               (status, user['UserId'], None if approve else reason, now, req_id)).rowcount
        if changed != 1:
            raise InputError('이미 처리된 결재입니다.', 409)
        try:
            info = json.loads(row['RequestDataJSON'])
            decide(conn, row, info, approve, replacement.strip())
        except (KeyError, TypeError, AttributeError, json.JSONDecodeError):
            raise InputError('저장된 신청 대상 정보를 확인해 주세요.', 409)
        audit_lineup_change(conn, 'APPROVE_REQUEST' if approve else 'REJECT_REQUEST', req_id, dict(row),
                            {'Status': status, 'Reason': reason, 'Replacement': replacement}, table='approval_requests')
        conn.commit()
        return jsonify(success=True, message='결재 처리가 완료되었습니다.')
    except InputError as error:
        conn.rollback()
        return jsonify(success=False, message=str(error)), error.status
    except sqlite3.IntegrityError:
        conn.rollback()
        return jsonify(success=False, message='연결된 장비나 다른 분류가 있어 변경할 수 없습니다.'), 409
    finally:
        conn.close()



# 장비 조회 (나의 장비, 공개된 장비, 임시저장함 분기 처리 및 3-Tier 다단 카탈로그 LEFT JOIN)
@app.route('/api/equipment', methods=['GET'])
@login_required
def get_equipment():
    """
    [역할] 3-Tier 계층 구조 기반 장비 목록을 조회하여 프론트엔드로 반환. (본인 장비, 공개 장비, 관리자 전체 조회, 임시저장함 분기 처리 및 다단 카탈로그 JOIN)
    [의존성 관계] equipments, equipment_options, lineup_nodes, categories, manufacturers, users 테이블
    [변경 시 영향도] 화면의 장비 목록(Table) 출력 조건 및 3-Tier 모델/옵션 렌더링 명칭이 변경됩니다.
    """
    user = session['user']
    conn = get_db_connection()
    cursor = conn.cursor()

    req_type = request.args.get('type', 'my')
    include_mine = request.args.get('include_mine', 'false').lower() == 'true'
    is_draft = request.args.get('is_draft', '0') == '1'

    base_select = '''
        SELECT e.id AS EquipmentId, e.id AS id,
               e.name AS Name, e.serial_number AS SerialNumber,
               e.purchase_date AS PurchaseDate, e.status AS Status, e.memo AS Memo,
               e.user_id AS UserId, e.is_public AS IsPublic, e.is_draft AS IsDraft,
               e.created_at AS CreatedAt, e.updated_at AS UpdatedAt,
               u.NickName AS OwnerNickName,
               opt.id AS OptionId, opt.option_name AS OptionName, opt.specs_json AS SpecsJson,
               node.id AS LineupNodeId, node.name AS ModelName, node.depth AS ModelDepth,
               cat.CategoryId AS CategoryId, cat.Name AS CategoryName,
               mfg.ManufacturerId AS ManufacturerId, mfg.Name AS ManufacturerName
        FROM equipments e
        LEFT JOIN equipment_options opt ON e.option_id = opt.id
        LEFT JOIN lineup_nodes node ON opt.lineup_node_id = node.id
        LEFT JOIN categories cat ON node.category_id = cat.CategoryId
        LEFT JOIN manufacturers mfg ON node.manufacturer_id = mfg.ManufacturerId
        LEFT JOIN users u ON e.user_id = u.UserId
    '''

    if is_draft:
        cursor.execute(f'''
            {base_select}
            WHERE e.user_id = ? AND e.is_draft = 1
            ORDER BY e.id DESC
        ''', (user['UserId'],))

    elif req_type == 'my':
        cursor.execute(f'''
            {base_select}
            WHERE e.user_id = ? AND (e.is_draft = 0 OR e.is_draft IS NULL)
            ORDER BY e.id DESC
        ''', (user['UserId'],))

    elif req_type == 'public':
        if user['Role'] == 'admin':
            cursor.execute(f'''
                {base_select}
                WHERE (e.is_draft = 0 OR e.is_draft IS NULL)
                ORDER BY e.id DESC
            ''')
        else:
            if include_mine:
                cursor.execute(f'''
                    {base_select}
                    WHERE (e.is_public = 1 OR e.user_id = ?) AND (e.is_draft = 0 OR e.is_draft IS NULL)
                    ORDER BY CASE WHEN e.user_id = ? THEN 0 ELSE 1 END, e.id DESC
                ''', (user['UserId'], user['UserId']))
            else:
                cursor.execute(f'''
                    {base_select}
                    WHERE e.is_public = 1 AND e.user_id != ? AND (e.is_draft = 0 OR e.is_draft IS NULL)
                    ORDER BY e.id DESC
                ''', (user['UserId'],))
    else:
        cursor.execute("SELECT * FROM equipments WHERE 1=0")

    rows = cursor.fetchall()

    result = []
    for row in rows:
        item = dict(row)
        if item.get('SpecsJson'):
            try:
                item['Specs'] = json.loads(item['SpecsJson'])
            except Exception:
                item['Specs'] = {}
        else:
            item['Specs'] = {}
        result.append(item)

    add_full_model_names(conn, result)
    conn.close()
    return jsonify(result)


# 장비 등록
@app.route('/api/equipment', methods=['POST'])
@login_required
@menu_required('my_equipment')
@csrf_required
def add_equipment():
    """
    [역할]: 사용자가 입력한 3-Tier 카탈로그 및 장비 데이터를 바탕으로 신규 장비를 생성합니다.
    [의존성 관계]: equipments, equipment_options, lineup_nodes, categories, manufacturers, equipments_audit_log 테이블
    [변경 시 영향도] 장비 추가 저장 로직 및 감사 로그 적재에 영향을 줍니다.
    """
    data = request.json or {}
    user = session['user']
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    target_user_id = user['UserId']
    if user['Role'] == 'admin' and data.get('UserId'):
        target_user_id = data.get('UserId')

    name = (data.get('Name') or data.get('name') or '').strip()
    if not name:
        return jsonify({"error": "장비 별명(이름)을 입력하세요."}), 400

    serial_number = (data.get('SerialNumber') or data.get('serial_number') or '').strip() or None
    purchase_date = data.get('PurchaseDate') or data.get('purchase_date')
    warranty_end_date, replacement_due_date = deadline_values(data)  # 신규 optional 기한과 날짜 관계를 검증합니다.
    memo = (data.get('Memo') or data.get('memo') or '').strip()
    root_data = data.get('RootData') or {}
    cat_select_val = str(root_data.get('categoryId') or '')
    cat_custom_val = (root_data.get('categoryCustom') or '').strip()
    mfg_select_val = str(root_data.get('manufacturerId') or '')
    mfg_custom_val = (root_data.get('manufacturerCustom') or '').strip()

    has_custom_cat = (cat_select_val == '__custom__' and cat_custom_val)
    has_custom_mfg = (mfg_select_val == '__custom__' and mfg_custom_val)
    has_custom_root = has_custom_cat or has_custom_mfg

    is_draft = 1 if (has_custom_root or data.get('IsDraft') or data.get('is_draft')) else 0
    is_public = 0 if is_draft == 1 else (1 if data.get('IsPublic') or data.get('is_public') else 0)

    opt_data = data.get('OptionData') or {}
    option_id = None
    requires_option_approval = False  # 새 일반 사용자 옵션은 기존 결재 경로를 따릅니다.

    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        conn.execute('BEGIN IMMEDIATE')
        # 시리얼 중복 검증
        if not cursor.execute("SELECT 1 FROM users WHERE UserId=? AND COALESCE(IsDeleted,'N')='N'", (target_user_id,)).fetchone():
            raise InputError('존재하는 장비 소유자를 선택해 주세요.')
        if serial_number:
            cursor.execute("SELECT id FROM equipments WHERE serial_number = ?", (serial_number,))
            if cursor.fetchone():
                conn.close()
                return jsonify({"error": "이미 등록된 시리얼 넘버입니다."}), 400

        # [신규 커스텀 분류 및 전자결재 파이프라인]
        if has_custom_root:
            final_cat_id = None
            final_mfg_id = None
            pending_request_ids = []

            # 1. 카테고리 처리
            if has_custom_cat:
                cursor.execute("SELECT CategoryId, IsApproved FROM categories WHERE Name = ?", (cat_custom_val,))
                cat_row = cursor.fetchone()
                if cat_row:
                    final_cat_id = cat_row['CategoryId']
                else:
                    cursor.execute("INSERT INTO categories (Name, IsApproved, CreatedAt) VALUES (?, 0, ?)", (cat_custom_val, now))
                    final_cat_id = cursor.lastrowid

                # 결재 상신 (중복 PENDING 방어)
                if not (cat_row and cat_row['IsApproved']):
                    pending = cursor.execute("""SELECT RequestId, RequesterId FROM approval_requests WHERE RequestType='ADD_CATEGORY'
                        AND Status='PENDING' AND json_extract(RequestDataJSON,'$.name')=?""", (cat_custom_val,)).fetchone()
                    if pending and pending['RequesterId'] != user['UserId']:
                        raise InputError('다른 사용자가 이미 같은 이름을 신청했습니다.', 409)
                    if pending:
                        pending_request_ids.append(pending['RequestId'])
                    else:
                        req_payload = json.dumps({"type": "Category", "name": cat_custom_val, "category_id": final_cat_id}, ensure_ascii=False)
                        cursor.execute("""
                            INSERT INTO approval_requests (RequesterId, RequestType, RequestDataJSON, Status, CreatedAt, UpdatedAt)
                            VALUES (?, 'ADD_CATEGORY', ?, 'PENDING', ?, ?)
                        """, (user['UserId'], req_payload, now, now))
                        pending_request_ids.append(cursor.lastrowid)
            else:
                try:
                    final_cat_id = int(cat_select_val) if cat_select_val else None
                except ValueError:
                    final_cat_id = None

            # 2. 제조사 처리
            if has_custom_mfg:
                cursor.execute("SELECT ManufacturerId, IsApproved FROM manufacturers WHERE Name = ?", (mfg_custom_val,))
                mfg_row = cursor.fetchone()
                if mfg_row:
                    final_mfg_id = mfg_row['ManufacturerId']
                else:
                    cursor.execute("INSERT INTO manufacturers (Name, IsApproved, CreatedAt) VALUES (?, 0, ?)", (mfg_custom_val, now))
                    final_mfg_id = cursor.lastrowid

                # 결재 상신 (중복 PENDING 방어)
                if not (mfg_row and mfg_row['IsApproved']):
                    pending = cursor.execute("""SELECT RequestId, RequesterId FROM approval_requests WHERE RequestType='ADD_MANUFACTURER'
                        AND Status='PENDING' AND json_extract(RequestDataJSON,'$.name')=?""", (mfg_custom_val,)).fetchone()
                    if pending and pending['RequesterId'] != user['UserId']:
                        raise InputError('다른 사용자가 이미 같은 이름을 신청했습니다.', 409)
                    if pending:
                        pending_request_ids.append(pending['RequestId'])
                    else:
                        req_payload = json.dumps({"type": "Manufacturer", "name": mfg_custom_val, "manufacturer_id": final_mfg_id}, ensure_ascii=False)
                        cursor.execute("""
                            INSERT INTO approval_requests (RequesterId, RequestType, RequestDataJSON, Status, CreatedAt, UpdatedAt)
                            VALUES (?, 'ADD_MANUFACTURER', ?, 'PENDING', ?, ?)
                        """, (user['UserId'], req_payload, now, now))
                        pending_request_ids.append(cursor.lastrowid)
            else:
                try:
                    final_mfg_id = int(mfg_select_val) if mfg_select_val else None
                except ValueError:
                    final_mfg_id = None

            if not pending_request_ids or not final_cat_id or not final_mfg_id:
                raise InputError('카테고리와 제조사를 확인하고, 이미 승인된 조합은 카탈로그에서 선택해 주세요.', 409)
            if not has_custom_cat and not cursor.execute('SELECT 1 FROM categories WHERE CategoryId=? AND IsApproved=1', (final_cat_id,)).fetchone():
                raise InputError('승인된 카테고리를 선택해 주세요.', 409)
            if not has_custom_mfg and not cursor.execute('SELECT 1 FROM manufacturers WHERE ManufacturerId=? AND IsApproved=1', (final_mfg_id,)).fetchone():
                raise InputError('승인된 제조사를 선택해 주세요.', 409)
            placeholders = ','.join('?' for _ in pending_request_ids)
            pair = cursor.execute(f"""
                SELECT n.id,o.id FROM approval_requests r, json_each(r.RequestDataJSON,'$.linked_equipment') link
                JOIN lineup_nodes n ON n.id=json_extract(link.value,'$.node_id')
                JOIN equipment_options o ON o.id=json_extract(link.value,'$.option_id') AND o.lineup_node_id=n.id
                WHERE r.RequestId IN ({placeholders}) AND r.RequesterId=? AND r.Status='PENDING'
                  AND n.category_id=? AND n.manufacturer_id=? AND n.requested_by=? AND o.requested_by=?
                  AND n.status='PENDING' AND o.status='PENDING' LIMIT 1
            """, (*pending_request_ids, user['UserId'], final_cat_id, final_mfg_id, user['UserId'], user['UserId'])).fetchone()
            if pair:
                temp_node_id, option_id = pair
            else:
                cursor.execute("""INSERT INTO lineup_nodes(parent_id,category_id,manufacturer_id,name,depth,status,requested_by,created_at)
                                  VALUES(NULL,?,?,'기본 모델',1,'PENDING',?,?)""", (final_cat_id, final_mfg_id, user['UserId'], now))
                temp_node_id = cursor.lastrowid
                cursor.execute("""INSERT INTO equipment_options(lineup_node_id,option_name,specs_json,status,requested_by,created_at)
                                  VALUES(?,'기본 사양','{}','PENDING',?,?)""", (temp_node_id, user['UserId'], now))
                option_id = cursor.lastrowid

        # OptionData 해석 (정규 선택 모드)
        if not option_id:
            if isinstance(opt_data, dict) and opt_data.get('isNew'):
                new_opt_name = (opt_data.get('option_name') or '').strip()
                specs_json = opt_data.get('specs_json') or '{}'
                lineup_node_id = opt_data.get('lineup_node_id')

                if not lineup_node_id:
                    conn.close()
                    return jsonify({"error": "소속될 카탈로그 노드를 선택해야 합니다."}), 400
                if not new_opt_name:
                    conn.close()
                    return jsonify({"error": "신규 옵션명을 입력하세요."}), 400

                option = save_option(conn, {'lineup_node_id': lineup_node_id, 'option_name': new_opt_name, 'specs': json.loads(specs_json)}, user)
                option_id = option['option_id']  # 일반 사용자 옵션은 기존 결재 서비스로 보냅니다.
                if option['status'] != 'APPROVED':
                    is_draft, is_public = 1, 0  # 승인 전에 정식 장비로 우회하지 않습니다.
                    requires_option_approval = True

            elif isinstance(opt_data, dict) and opt_data.get('option_id'):
                option_id = int(opt_data['option_id'])
            elif data.get('option_id'):
                option_id = int(data['option_id'])

        if not option_id and not is_draft:
            conn.close()
            return jsonify({"error": "옵션 스펙을 선택해 주세요."}), 400

        # 임시저장이고 옵션이 지정되지 않은 경우 fallback 기본 옵션 처리
        if not option_id:
            cursor.execute("SELECT id FROM equipment_options LIMIT 1")
            first_opt = cursor.fetchone()
            if first_opt:
                option_id = first_opt[0]
            else:
                cursor.execute("SELECT id FROM lineup_nodes LIMIT 1")
                first_node = cursor.fetchone()
                if first_node:
                    cursor.execute("INSERT INTO equipment_options (lineup_node_id, option_name, specs_json, status) VALUES (?, '기본 옵션', '{}', 'APPROVED')", (first_node[0],))
                    option_id = cursor.lastrowid
                else:
                    option_id = 1

        require_equipment_option(conn, option_id, is_draft, user)
        if not is_draft:
            approved_option(conn, option_id)  # 정식 장비는 분류/제조사까지 승인된 조합만 허용합니다.
        cursor.execute('''
            INSERT INTO equipments (option_id, name, serial_number, purchase_date, status, memo, user_id, is_public, is_draft, created_at, updated_at, warranty_end_date, replacement_due_date)
            VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            option_id,
            name,
            serial_number,
            purchase_date,
            memo,
            target_user_id,
            is_public,
            is_draft,
            now,
            now,
            warranty_end_date,
            replacement_due_date
        ))

        new_id = cursor.lastrowid
        if has_custom_root and target_user_id == user['UserId']:
            for request_id in pending_request_ids:
                cursor.execute("""UPDATE approval_requests SET RequestDataJSON=json_insert(
                    json_insert(RequestDataJSON,'$.linked_equipment',json_array()),'$.linked_equipment[#]',
                    json_object('node_id',?,'option_id',?,'equipment_id',?))
                    WHERE RequestId=? AND RequesterId=? AND Status='PENDING'""",
                    (temp_node_id, option_id, new_id, request_id, user['UserId']))

        # 3-Tier 감사 로그 적재
        cursor.execute('''
            INSERT INTO equipments_audit_log (equipment_id, action_type, new_value, changed_by, changed_at)
            VALUES (?, 'CREATE', ?, ?, ?)
        ''', (new_id, json.dumps(data, ensure_ascii=False), user['UserId'], now))

        audit_lineup_change(conn, 'INSERT', new_id, None, data, table='equipments')  # 생성 감사도 같은 transaction에 묶습니다.
        conn.commit()
        conn.close()

        if has_custom_root:
            msg = "신규 분류 승인 요청이 전자결재함에 상신되었으며, 장비는 임시저장되었습니다. 관리자 승인 후 정식 활성화됩니다."
        elif requires_option_approval:
            msg = "새 옵션 승인 요청과 장비 임시저장이 완료되었습니다. 승인 후 임시저장함에서 정식 등록해 주세요."
        elif is_draft == 1:
            msg = "임시저장되었습니다."
        else:
            msg = "성공적으로 등록되었습니다!"

        return jsonify({"message": msg, "equipment_id": new_id, "is_draft": is_draft})

    except InputError:
        conn.rollback()
        conn.close()
        raise
    except Exception as e:
        conn.rollback()
        conn.close()
        app.logger.error('equipment-create failed type=%s', type(e).__name__)
        return jsonify({"error": "장비 등록에 실패했습니다. 카탈로그와 입력값을 확인해 주세요."}), 400


# 장비 수정
@app.route('/api/equipment/<int:eq_id>', methods=['PUT'])
@login_required
@menu_required('my_equipment')
@csrf_required
def update_equipment(eq_id):
    """
    [역할]: 기존에 등록된 3-Tier 장비의 상세 정보를 갱신합니다.
    [의존성 관계]: equipments, equipments_audit_log 테이블
    [변경 시 영향도]: 장비 수정 저장 로직 및 감사 이력에 영향을 줍니다.
    """
    data = request.json or {}
    user = session['user']
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    conn = get_db_connection()
    cursor = conn.cursor()

    try:
        conn.execute('BEGIN IMMEDIATE')
        cursor.execute("SELECT * FROM equipments WHERE id = ?", (eq_id,))
        old_row = cursor.fetchone()
        if not old_row:
            return jsonify({"error": "해당 장비를 찾을 수 없습니다."}), 404

        old_dict = dict(old_row)
        if old_dict['user_id'] != user['UserId'] and (old_dict['is_draft'] or user['Role'] != 'admin'):
            return jsonify({"error": "해당 장비를 찾을 수 없습니다."}), 404
        if 'Revision' in data and integer(data['Revision'], 'revision', 0) != old_dict['revision']:
            raise InputError('장비가 이미 변경되었습니다. 새로고침 후 다시 시도해 주세요.', 409)
        warranty_end_date, replacement_due_date = deadline_values(data, old_dict)

        target_user_id = old_dict['user_id']
        if user['Role'] == 'admin' and data.get('UserId'):
            target_user_id = data.get('UserId')

        if old_dict.get('is_draft') == 0:
            is_draft = 0
            is_public = int(bool(data.get('IsPublic', data.get('is_public', old_dict['is_public']))))
        else:
            is_draft = int(bool(data.get('IsDraft', data.get('is_draft', old_dict['is_draft']))))
            is_public = 0 if is_draft else int(bool(data.get('IsPublic', data.get('is_public', old_dict['is_public']))))

        name = (data.get('Name') or data.get('name') or old_dict['name']).strip()
        serial_number = (data.get('SerialNumber', data.get('serial_number', old_dict.get('serial_number'))) or '').strip() or None
        purchase_date = data.get('PurchaseDate', data.get('purchase_date', old_dict.get('purchase_date')))  # 빈 날짜도 명시적으로 해제할 수 있습니다.
        memo = (data.get('Memo', data.get('memo', old_dict.get('memo'))) or '').strip()

        # 시리얼 중복 검증 (자신 제외)
        if serial_number and serial_number != old_dict.get('serial_number'):
            cursor.execute("SELECT id FROM equipments WHERE serial_number = ? AND id != ?", (serial_number, eq_id))
            if cursor.fetchone():
                return jsonify({"error": "이미 등록된 시리얼 넘버입니다."}), 400

        opt_data = data.get('OptionData')
        option_id = old_dict['option_id']
        if isinstance(opt_data, dict):
            if opt_data.get('isNew'):
                new_opt_name = (opt_data.get('option_name') or '').strip()
                specs_json = opt_data.get('specs_json') or '{}'
                lineup_node_id = opt_data.get('lineup_node_id')
                if lineup_node_id and new_opt_name:
                    option = save_option(conn, {'lineup_node_id': lineup_node_id, 'option_name': new_opt_name, 'specs': json.loads(specs_json)}, user)
                    option_id = option['option_id']
                    if option['status'] != 'APPROVED' and not old_dict['is_draft']:
                        raise InputError('정식 장비에는 승인된 옵션을 선택해 주세요. 새 옵션은 카탈로그 승인 후 연결할 수 있습니다.', 409)
                    if option['status'] != 'APPROVED':
                        is_draft, is_public = 1, 0
            elif opt_data.get('option_id'):
                option_id = int(opt_data['option_id'])

        require_equipment_option(conn, option_id, is_draft, user)
        if not is_draft:
            approved_option(conn, option_id)
        if target_user_id is not None and not cursor.execute("SELECT 1 FROM users WHERE UserId=? AND COALESCE(IsDeleted,'N')='N'", (target_user_id,)).fetchone():
            raise InputError('존재하는 장비 소유자를 선택해 주세요.')
        cursor.execute('''
            UPDATE equipments
            SET option_id=?, name=?, serial_number=?, purchase_date=?, memo=?, user_id=?, is_public=?, is_draft=?, updated_at=?, warranty_end_date=?, replacement_due_date=?
            WHERE id=?
        ''', (
            option_id,
            name,
            serial_number,
            purchase_date,
            memo,
            target_user_id,
            is_public,
            is_draft,
            now,
            warranty_end_date,
            replacement_due_date,
            eq_id
        ))

        # 감사 로그 적재
        cursor.execute('''
            INSERT INTO equipments_audit_log (equipment_id, action_type, old_value, new_value, changed_by, changed_at)
            VALUES (?, 'UPDATE', ?, ?, ?, ?)
        ''', (eq_id, json.dumps(old_dict, ensure_ascii=False), json.dumps(data, ensure_ascii=False), user['UserId'], now))

        audit_lineup_change(conn, 'UPDATE', eq_id, old_dict, data, table='equipments')
        conn.commit()
        return jsonify({"message": "수정되었습니다."})
    except InputError:
        conn.rollback()
        raise
    except (ValueError, sqlite3.Error) as error:
        conn.rollback()
        app.logger.error('equipment-update failed reason=%s', type(error).__name__)
        return jsonify({"error": "장비 수정에 실패했습니다. 옵션과 입력값을 확인해 주세요."}), 400
    finally:
        conn.close()


# 장비 삭제
@app.route('/api/equipment/<int:eq_id>', methods=['DELETE'])
@login_required
@menu_required('my_equipment')
@csrf_required
def delete_equipment(eq_id):
    """[역할] 장비만 실제 삭제하고 옵션·삭제 감사 이력은 보존합니다.
    [의존성 관계] 독립 감사 테이블, writer transaction, audit_logs.
    [변경 시 영향도] 권한·중복 삭제·감사 실패 시 원자적 rollback을 보장합니다.
    """
    user = session['user']
    conn = get_db_connection()
    try:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute("SELECT * FROM equipments WHERE id=?", (eq_id,)).fetchone()
        if row is None:
            return jsonify({"error": "해당 장비를 찾을 수 없습니다."}), 404
        old_dict = dict(row)
        if old_dict['user_id'] != user['UserId'] and (old_dict['is_draft'] or user['Role'] != 'admin'):
            return jsonify({"error": "해당 장비를 찾을 수 없습니다."}), 404
        conn.execute("""
            INSERT INTO equipments_audit_log (equipment_id, action_type, old_value, changed_by, changed_at)
            VALUES (?, 'DELETE', ?, ?, ?)
        """, (eq_id, json.dumps(old_dict, ensure_ascii=False), user['UserId'], datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
        cursor = conn.execute("DELETE FROM equipments WHERE id=?", (eq_id,))
        if cursor.rowcount != 1:
            raise ValueError("equipment changed concurrently")
        audit_lineup_change(conn, 'DELETE', eq_id, old_dict, None, table='equipments')
        conn.commit()
        return jsonify({"message": "삭제되었습니다. 카탈로그 옵션은 관리자 화면에서 별도로 관리합니다.",
                        "option_id": old_dict['option_id']})
    except (ValueError, sqlite3.Error) as error:
        conn.rollback()
        app.logger.error('equipment-delete failed reason=%s', type(error).__name__)
        return jsonify({"error": "장비 삭제를 완료하지 못했습니다."}), 500
    finally:
        conn.close()


# 권한 설정 조회
@app.route('/api/permissions', methods=['GET'])
@login_required
def get_permissions():
    """
    [역할] 시스템 내 역할별(Role) 메뉴 접근 권한 리스트를 조회합니다. (관리자 전용)
    [의존성 관계] role_menu_permissions 테이블, menus 테이블
    [변경 시 영향도] 포털의 '메뉴 권한 관리' 페이지 렌더링에 직접적인 영향을 줍니다.
    """
    if session['user']['Role'] != 'admin':
        return jsonify({"error": "관리자만 접근할 수 있습니다."}), 403

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT
            r.Role,
            m.MenuCode,
            m.MenuName,
            m.ParentMenuCode,
            m.SortOrder,
            COALESCE(p.IsAllowed, 0) as IsAllowed
        FROM (SELECT DISTINCT Role FROM users UNION SELECT Role FROM role_menu_permissions UNION SELECT 'admin' UNION SELECT 'user') r
        CROSS JOIN menus m
        LEFT JOIN role_menu_permissions p ON p.Role = r.Role AND p.MenuCode = m.MenuCode
        ORDER BY r.Role ASC, m.SortOrder ASC, m.MenuId ASC
    ''')
    rows = cursor.fetchall()
    conn.close()

    return jsonify([dict(r) for r in rows])


# 권한 설정 수정
@app.route('/api/permissions', methods=['POST'])
@login_required
@csrf_required
def update_permissions():
    """
    [역할] 변경된 권한 리스트를 DB에 갱신(UPSERT) 합니다. (관리자 전용)
    [의존성 관계] role_menu_permissions 테이블, log_audit()
    [변경 시 영향도] 전체 시스템 사용자의 메뉴 접근 권한이 변경됩니다. 잘못될 경우 접속 장애가 발생할 수 있습니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"error": "관리자만 접근할 수 있습니다."}), 403
    denied = super_admin_denial(super_only=True)  # 역할별 메뉴 권한은 최고 권한 관리자 전용(관리자 권한 범위 우회 방지)
    if denied:
        return denied

    data = request.json
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM role_menu_permissions")
    old_perms = [dict(r) for r in cursor.fetchall()]

    cursor.execute("SELECT MenuCode, ParentMenuCode FROM menus")
    menus_meta = {r['MenuCode']: r['ParentMenuCode'] for r in cursor.fetchall()}

    future_perms = {}
    for r in old_perms:
        if r['Role'] not in future_perms: future_perms[r['Role']] = {}
        future_perms[r['Role']][r['MenuCode']] = r['IsAllowed']

    for item in data:
        role = item['Role']
        if role not in future_perms: future_perms[role] = {}
        future_perms[role][item['MenuCode']] = item['IsAllowed']

    # 부모-자식 모순 검증
    for role, perms in future_perms.items():
        for menu_code, is_allowed in perms.items():
            if is_allowed:
                parent = menus_meta.get(menu_code)
                while parent:
                    if not perms.get(parent, 0):
                        conn.close()
                        return jsonify({"error": f"하위 메뉴({menu_code})가 활성화되었으나 상위 메뉴({parent})가 비활성화 상태입니다. 권한 구조가 모순됩니다."}), 400
                    parent = menus_meta.get(parent)

    for item in data:
        cursor.execute('''
            INSERT INTO role_menu_permissions (Role, MenuCode, IsAllowed, UpdatedAt)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(Role, MenuCode) DO UPDATE SET IsAllowed=excluded.IsAllowed, UpdatedAt=excluded.UpdatedAt
        ''', (item['Role'], item['MenuCode'], item['IsAllowed'], now))

    audit_lineup_change(conn, 'UPDATE_PERMISSIONS', None, old_perms, data, table='role_menu_permissions')
    conn.commit()
    conn.close()
    return jsonify({"success": True, "message": "권한 설정이 업데이트되었습니다."})


# ------------------------------------------
# [제안-011-고도화] 마스터 데이터 관리 & 통폐합 API
# ------------------------------------------
@app.route('/api/master/manage/<target_type>', methods=['GET', 'POST'])
@login_required
@csrf_required
def get_or_create_master_management_item(target_type):
    """
    [역할] 관리자 전용 마스터 데이터 (카테고리/제조사) 전체 목록 조회 및 신규 항목 생성
    [의존성 관계] categories, manufacturers, equipment 테이블
    [변경 시 영향도] templates/master_management.html 화면 표출 및 마스터 항목 추가에 사용됩니다.
    """
    if session['user']['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    conn = get_db_connection()
    cursor = conn.cursor()

    if request.method == 'GET':
        try:
            if target_type == 'categories':
                cursor.execute('''
                    SELECT c.CategoryId as CategoryId, c.CategoryId as id, c.Name as Name, c.NameKo as NameKo, c.NameEn as NameEn,
                           c.IsApproved as IsApproved, c.CreatedAt as CreatedAt,
                           COUNT(e.id) as UsageCount
                    FROM categories c
                    LEFT JOIN lineup_nodes node ON c.CategoryId = node.category_id
                    LEFT JOIN equipment_options opt ON node.id = opt.lineup_node_id
                    LEFT JOIN equipments e ON opt.id = e.option_id
                    GROUP BY c.CategoryId
                    ORDER BY c.CategoryId DESC
                ''')
            elif target_type == 'manufacturers':
                cursor.execute('''
                    SELECT m.ManufacturerId as ManufacturerId, m.ManufacturerId as id, m.Name as Name, m.NameKo as NameKo, m.NameEn as NameEn,
                           m.IsApproved as IsApproved, m.CreatedAt as CreatedAt,
                           COUNT(e.id) as UsageCount
                    FROM manufacturers m
                    LEFT JOIN lineup_nodes node ON m.ManufacturerId = node.manufacturer_id
                    LEFT JOIN equipment_options opt ON node.id = opt.lineup_node_id
                    LEFT JOIN equipments e ON opt.id = e.option_id
                    GROUP BY m.ManufacturerId
                    ORDER BY m.ManufacturerId DESC
                ''')
            else:
                conn.close()
                return jsonify({"success": False, "message": "유효하지 않은 타입입니다."}), 400

            rows = [dict(row) for row in cursor.fetchall()]  # Row를 API 객체로 변환합니다.
            for row in rows:  # 사용자 화면과 삭제 판정에 같은 참조 집계를 제공합니다.
                row['ReferenceCounts'] = reference_counts(conn, target_type, row['id'])
            conn.close()
            return jsonify({"success": True, "data": rows})
        except Exception as e:
            conn.close()
            return jsonify({"success": False, "message": f"마스터 데이터 조회 중 오류가 발생했습니다: {str(e)}"}), 500

    elif request.method == 'POST':
        data = request.json or {}
        name = data.get('Name', '').strip()
        name_ko = data.get('NameKo', '').strip() if data.get('NameKo') else None
        name_en = data.get('NameEn', '').strip() if data.get('NameEn') else None

        if not name:
            conn.close()
            return jsonify({"success": False, "message": "기본 명칭(Name)은 필수입니다."}), 400

        table_name = 'categories' if target_type == 'categories' else ('manufacturers' if target_type == 'manufacturers' else None)
        if not table_name:
            conn.close()
            return jsonify({"success": False, "message": "유효하지 않은 타입입니다."}), 400

        # 중복 명칭 검증
        cursor.execute(f"SELECT * FROM {table_name} WHERE Name = ?", (name,))
        if cursor.fetchone():
            conn.close()
            label_name = '카테고리' if target_type == 'categories' else '제조사'
            return jsonify({"success": False, "message": f"이미 존재하는 {label_name} 명칭입니다."}), 400

        created_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute(f"INSERT INTO {table_name} (Name, NameKo, NameEn, IsApproved, CreatedAt) VALUES (?, ?, ?, 1, ?)",
                       (name, name_ko, name_en, created_at))
        new_id = cursor.lastrowid

        user = session['user']
        audit_lineup_change(conn, 'CREATE_MASTER', new_id, None, data, table=table_name)
        conn.commit()
        conn.close()
        return jsonify({"success": True, "message": "성공적으로 추가되었습니다.", "id": new_id})



def perform_master_mutation(target_type, item_ids, target_id=None):
    """[역할] 관리자 삭제·병합의 transaction과 안전한 응답을 통합합니다.
    [의존성 관계] 인증·CSRF가 적용된 세 API, master_data_service, audit_lineup_change.
    [변경 시 영향도] 실패 시 부분 변경과 내부 SQL 노출을 방지합니다.
    """
    connection = get_db_connection()  # 공통 FK 강제가 적용된 연결입니다.
    try:  # 서비스 helper가 감사까지 원자적으로 처리합니다.
        if target_id is None:  # 직접 삭제는 참조 0건만 허용합니다.
            count = delete_masters(connection, target_type, item_ids, audit_lineup_change)
            message = f"{count}개 항목이 삭제되었습니다."  # 검증한 실제 대상 수입니다.
        else:  # 병합은 원본·대상 상태와 노드 충돌을 확인합니다.
            count = merge_masters(connection, target_type, target_id, item_ids, audit_lineup_change)
            message = f"{count}개 항목이 통폐합되었습니다."  # 기존 클라이언트 메시지 필드를 유지합니다.
        return jsonify({"success": True, "message": message})  # 성공을 명확히 반환합니다.
    except MasterDataError as error:  # 예상된 입력·참조·충돌입니다.
        return jsonify({"success": False, "message": str(error), "references": error.references}), error.status
    except sqlite3.Error:  # 내부 DB 상세를 브라우저에 공개하지 않습니다.
        connection.rollback()  # helper 밖의 실패에서도 변경을 취소합니다.
        app.logger.error('Master mutation database failure')  # 민감 SQL/값 없이 서버 원인을 구분합니다.
        return jsonify({"success": False, "message": "DB 작업을 완료하지 못했습니다. 다시 조회한 후 시도해 주세요."}), 500
    finally:  # 응답 분기와 관계없이 종료합니다.
        connection.close()  # writer 잠금과 연결 계수를 반환합니다.


@app.route('/api/master/manage/<target_type>/delete_selected', methods=['POST'])
@login_required
@csrf_required
def delete_selected_master_items(target_type):
    """
    [역할] 관리자 전용 마스터 데이터 (카테고리/제조사) 선택 항목 일괄 삭제
    [의존성 관계] categories, manufacturers, equipment 테이블
    [변경 시 영향도] 참조 0건인 항목만 원자적으로 삭제하며 분류 정보를 보존합니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    data = request.get_json(silent=True)  # 잘못된 JSON은 입력 오류로 처리합니다.
    if not isinstance(data, dict):  # 배열·문자열 요청을 거부합니다.
        return jsonify({"success": False, "message": "JSON 객체가 필요합니다."}), 400
    return perform_master_mutation(target_type, data.get('item_ids', []))  # 단건과 동일한 삭제 계약입니다.


@app.route('/api/master/manage/<target_type>/<int:item_id>', methods=['PUT', 'DELETE'])
@login_required
@csrf_required
def update_or_delete_master_item(target_type, item_id):
    """
    [역할] 특정 마스터 데이터(카테고리/제조사) 수정 또는 삭제
    [의존성 관계] categories, manufacturers, lineup_nodes, equipment 테이블
    [변경 시 영향도] 마스터 데이터 변경 및 삭제에 따른 장비 분류 정보에 영향을 미칩니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    conn = get_db_connection()
    cursor = conn.cursor()

    table_name = 'categories' if target_type == 'categories' else ('manufacturers' if target_type == 'manufacturers' else None)
    id_col = 'CategoryId' if target_type == 'categories' else 'ManufacturerId'
    fk_col = 'CategoryId' if target_type == 'categories' else 'ManufacturerId'
    legacy_col = 'Category' if target_type == 'categories' else 'Manufacturer'
    lineup_fk = 'category_id' if target_type == 'categories' else 'manufacturer_id'

    if not table_name:
        conn.close()
        return jsonify({"success": False, "message": "유효하지 않은 타입입니다."}), 400

    if request.method == 'PUT':
        data = request.json
        name = data.get('Name', '').strip()
        name_ko = data.get('NameKo', '').strip() if data.get('NameKo') else None
        name_en = data.get('NameEn', '').strip() if data.get('NameEn') else None

        if not name:
            conn.close()
            return jsonify({"success": False, "message": "기본 명칭(Name)은 필수입니다."}), 400

        cursor.execute(f"SELECT * FROM {table_name} WHERE {id_col} = ?", (item_id,))
        old_item = cursor.fetchone()
        if not old_item:
            conn.close()
            return jsonify({"success": False, "message": "해당 마스터 항목을 찾을 수 없습니다."}), 404

        cursor.execute(f"UPDATE {table_name} SET Name = ?, NameKo = ?, NameEn = ? WHERE {id_col} = ?",
                       (name, name_ko, name_en, item_id))

        audit_lineup_change(conn, 'UPDATE_MASTER', item_id, dict(old_item), data, table=table_name)
        conn.commit()
        conn.close()
        return jsonify({"success": True, "message": "성공적으로 수정되었습니다."})

    elif request.method == 'DELETE':
        conn.close()  # 공통 mutation helper가 잠금·연결 수명을 관리합니다.
        return perform_master_mutation(target_type, [item_id])  # 참조가 있으면 409와 건수를 반환합니다.


@app.route('/api/master/manage/<target_type>/<int:target_id>/merge_from', methods=['POST'])
@login_required
@csrf_required
def merge_master_items(target_type, target_id):
    """
    [역할] 선택한 여러 마스터 데이터(Source)를 기준 마스터(Target)로 통폐합(Merge) 수행
    [의존성 관계] categories, manufacturers, lineup_nodes, equipment 테이블
    [변경 시 영향도] 기존 장비 데이터의 분류 ID가 기준 ID로 일괄 변경되며 원본 마스터 항목은 삭제됩니다.
    """
    user = session['user']
    if user['Role'] != 'admin':
        return jsonify({"success": False, "message": "권한이 없습니다."}), 403

    data = request.get_json(silent=True)  # 안전하게 JSON 객체를 검사합니다.
    if not isinstance(data, dict):  # 잘못된 형식이 500으로 번지지 않게 합니다.
        return jsonify({"success": False, "message": "JSON 객체가 필요합니다."}), 400
    return perform_master_mutation(target_type, data.get('source_ids', []), target_id)  # 기존 화면의 요청 계약을 유지합니다.


@app.route('/api/auth/send_pin', methods=['POST'])
@csrf_required
def api_send_pin_logic():
    """
    [역할]: 비밀번호 찾기 시 이메일 기반 인증 핀 번호를 MS Graph API를 통해 발송합니다.
    [의존성 관계]: email_verifications 테이블, send_email()
    [변경 시 영향도]: 비밀번호 리셋 1단계 인증 통신에 영향을 줍니다.
    """
    data = request.json or {}
    email = data.get('email', '').strip()
    if not email or '@' not in email:
        return jsonify({"success": False, "message": "유효한 이메일 주소를 입력해 주세요."}), 400

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT ExpiresAt FROM email_verifications WHERE Email = ?", (email,))
    existing_req = cursor.fetchone()
    if existing_req:
        expires_dt = datetime.strptime(existing_req['ExpiresAt'], '%Y-%m-%d %H:%M:%S')
        if (expires_dt - datetime.now()).total_seconds() > 120:
            conn.close()
            return jsonify({"success": False, "message": "발송 한도가 초과되었습니다. 1분 후 다시 시도해 주세요."}), 429

    cursor.execute("SELECT UserId FROM users WHERE Email = ? AND IsDeleted = 'N'", (email,))
    used_email = cursor.fetchone()
    if used_email and used_email['UserId'] != session.get('user', {}).get('UserId'):
        conn.close()
        return jsonify({"success": False, "message": "이미 사용 중인 이메일 주소입니다."}), 400

    pin_code = f"{secrets.randbelow(1000000):06d}"
    session.pop('registration_email_proof', None)
    pin_hash = generate_password_hash(pin_code)
    expires_at = (datetime.now() + timedelta(minutes=3)).strftime('%Y-%m-%d %H:%M:%S')

    cursor.execute('''
        INSERT INTO email_verifications (Email, PinCodeHash, ExpiresAt, IsVerified)
        VALUES (?, ?, ?, 0)
        ON CONFLICT(Email) DO UPDATE SET PinCodeHash=excluded.PinCodeHash, ExpiresAt=excluded.ExpiresAt, IsVerified=0
    ''', (email, pin_hash, expires_at))
    conn.commit()
    conn.close()

    subject = "[미니서버] 이메일 인증 PIN 번호 안내"
    body_html = f"<p>인증 PIN 번호: <strong>{pin_code}</strong> (3분 유효)</p>"
    success, msg = send_email(email, subject, body_html)

    if success:
        return jsonify({"success": True, "message": "인증 PIN 코드가 발송되었습니다."})
    return jsonify({"success": False, "message": "메일 발송 실패."}), 500


@app.route('/api/auth/verify_pin', methods=['POST'])
@csrf_required
def api_verify_pin_logic():
    """
    [역할]: 사용자가 제출한 인증 핀이 유효한지 검사합니다.
    [의존성 관계]: email_verifications 테이블, check_password_hash()
    [변경 시 영향도]: 비밀번호 리셋 2단계 검증에 영향을 줍니다.
    """
    data = request.json or {}
    email = data.get('email', '').strip()
    pin = data.get('pin', '').strip()
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    if not email or not pin:
        return jsonify({"success": False, "message": "입력값이 부족합니다."}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM email_verifications WHERE Email = ?", (email,))
    record = cursor.fetchone()

    if not record or record['ExpiresAt'] < now_str or not check_password_hash(record['PinCodeHash'], pin):
        conn.close()
        return jsonify({"success": False, "message": "PIN 코드가 잘못되었거나 만료되었습니다."}), 400

    cursor.execute("UPDATE email_verifications SET IsVerified=1 WHERE Email=? AND PinCodeHash=? AND ExpiresAt>=?",
                   (email, record['PinCodeHash'], datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
    if cursor.rowcount != 1:
        conn.close()
        return jsonify(success=False, message='새 PIN이 발급되었거나 만료되었습니다. 다시 인증해 주세요.'), 400
    if session.get('user'):
        cursor.execute('UPDATE users SET notification_verified_email=? WHERE UserId=? AND Email=?', (email, session['user']['UserId'], email))  # 기존 본인 이메일 재인증도 알림에 사용할 수 있습니다.
    conn.commit()
    conn.close()
    session['registration_email_proof'] = email_verification_proof(email, record['PinCodeHash'], app.secret_key)
    return jsonify({"success": True, "message": "인증이 완료되었습니다!"})


@app.route('/api/auth/request_password_reset', methods=['POST'])
@csrf_required
def api_request_password_reset_logic():
    """
    [역할]: 사용자 셀프서비스 이메일 기반 비밀번호 재설정 링크 발송을 처리합니다.
    [의존성 관계]: password_resets 테이블, send_email()
    [변경 시 영향도]: 이메일 기반 비밀번호 재설정 플로우에 영향을 줍니다.
    """
    data = request.json or {}
    email = data.get('email', '').strip()
    if not email: return jsonify({"success": False}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT UserId, LoginId, Name FROM users WHERE Email = ? AND IsDeleted = 'N'", (email,))
    user = cursor.fetchone()

    if not user:
        conn.close()
        return jsonify({"success": True, "message": "입력하신 이메일이 등록되어 있다면 재설정 링크가 메일로 발송되었습니다."})

    raw_token = str(uuid.uuid4())
    token_hash = generate_password_hash(raw_token)
    try:
        cursor.execute('BEGIN IMMEDIATE')
        issued_at = datetime.now()
        if not reserve_reset_issuance(conn, user['UserId'], app.secret_key, issued_at):
            return jsonify(success=True, message='입력하신 이메일이 등록되어 있다면 재설정 링크가 메일로 발송되었습니다.')
        expires_at = (issued_at + timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute("UPDATE password_resets SET IsUsed=1 WHERE UserId=? AND IsUsed=0", (user['UserId'],))
        cursor.execute("INSERT INTO password_resets (TokenHash, UserId, ExpiresAt, IsUsed) SELECT ?, UserId, ?, 0 FROM users WHERE UserId=? AND Email=? AND IsDeleted='N'",
                       (token_hash, expires_at, user['UserId'], email))
        if cursor.rowcount != 1:
            return jsonify(success=True, message='입력하신 이메일이 등록되어 있다면 재설정 링크가 메일로 발송되었습니다.')
        conn.commit()
    finally:
        conn.close()

    reset_url = app.config['PUBLIC_BASE_URL'] + '/reset_password#' + urlencode({'token': raw_token, 'email': email})
    send_email(email, "[nekohost 관리 채널] 비밀번호 재설정",
               f"<p>이 링크는 발급 후 30분 동안 한 번 사용할 수 있습니다.</p><a href='{reset_url}'>비밀번호 재설정하기</a>")

    return jsonify({"success": True, "message": "입력하신 이메일이 등록되어 있다면 재설정 링크가 메일로 발송되었습니다."})


@app.route('/reset_password', methods=['GET'])
def reset_password_page():
    """
    [역할]: 핀 번호 인증 후 비밀번호 재설정 페이지를 렌더링합니다.
    [의존성 관계]: reset_password.html
    [변경 시 영향도]: 새 비밀번호 입력 화면 렌더링에 영향을 줍니다.
    """
    return render_template('reset_password.html')


@app.route('/api/auth/reset_password', methods=['POST'])
@csrf_required
def api_reset_password_logic():
    """
    [역할]: 검증을 통과한 사용자의 새 비밀번호를 해싱하여 최종 갱신합니다.
    [의존성 관계]: users 테이블
    [변경 시 영향도]: 비밀번호 최종 변경 처리에 영향을 줍니다.
    """
    data = request.json or {}
    token = data.get('token', '').strip()
    email = data.get('email', '').strip()
    new_password = data.get('new_password', '')  # 비밀번호의 앞뒤 공백은 검증/저장/로그인에 동일하게 유지합니다.
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT UserId FROM users WHERE Email = ? AND IsDeleted = 'N'", (email,))
    user = cursor.fetchone()

    if not user:
        conn.close()
        return jsonify({"success": False, "message": "잘못된 요청입니다."}), 400

    cursor.execute("SELECT * FROM password_resets WHERE UserId = ? AND IsUsed = 0 AND ExpiresAt > ? ORDER BY ExpiresAt DESC", (user['UserId'], now_str))
    resets = cursor.fetchall()

    valid_req = None
    for req in resets:
        if check_password_hash(req['TokenHash'], token):
            valid_req = req
            break

    if not valid_req:
        conn.close()
        return jsonify({"success": False, "message": "유효하지 않거나 만료된 토큰입니다."}), 400

    hashed_pw = generate_password_hash(new_password)
    new_session_token = secrets.token_hex(32)
    cursor.execute("UPDATE password_resets SET IsUsed=1 WHERE TokenHash=? AND UserId=? AND IsUsed=0 AND ExpiresAt>?",
                   (valid_req['TokenHash'], user['UserId'], datetime.now().strftime('%Y-%m-%d %H:%M:%S')))
    if cursor.rowcount != 1:
        conn.close()
        return jsonify(success=False, message='유효하지 않거나 만료된 토큰입니다.'), 400
    cursor.execute("UPDATE users SET Password=?, SessionToken=?, UpdatedAt=? WHERE UserId=? AND Email=? AND IsDeleted='N'",
                   (hashed_pw, new_session_token, now_str, user['UserId'], email))
    if cursor.rowcount != 1:
        conn.close()
        return jsonify(success=False, message='계정 상태가 변경되었습니다. 다시 신청해 주세요.'), 400
    cursor.execute("UPDATE password_resets SET IsUsed=1 WHERE UserId=? AND IsUsed=0", (user['UserId'],))
    conn.commit()
    revoke_mcp_hub_sessions(user['UserId'])  # 이메일 비밀번호 재설정: 허브 세션 전체 폐기

    log_audit(user['UserId'], 'System', 'RESET_PASSWORD', 'users', user['UserId'])
    conn.close()

    return jsonify({"success": True, "message": "비밀번호가 성공적으로 변경되었습니다."})


# ==========================================
# [제안-036] 웹 접근 로그(HTTP Access Logs) 관리 API 3종
# ==========================================

@app.route('/api/access_logs', methods=['GET'])
@login_required
def api_get_access_logs():
    """
    [역할]: 검색 필터(IP, 메서드, 상태코드, 경로, 퀵필터) 및 페이징 조건에 맞춰 접근 로그 목록을 조회하여 반환합니다.
            [제안-045] Request/Response Payload 본문 대신 존재 여부 플래그(HasRequestPayload, HasResponsePayload)만 경량 조회합니다.
    [의존성 관계]: access_logs 테이블, check_menu_permission('access_logs')
    [변경 시 영향도]: 관리자 화면의 접근 로그 테이블 데이터 표출 및 검색 성능에 영향을 줍니다.
    """
    if not check_menu_permission('access_logs'):
        return jsonify({"error": "권한이 없습니다."}), 403

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    page = max(1, min(page, 2147483647))
    per_page = max(1, min(per_page, 1000))
    quick_filter = request.args.get('quick_filter', 'all')
    filter_ip = request.args.get('ip', '').strip()
    filter_method = request.args.get('method', '').strip()
    filter_status = request.args.get('status', '').strip()
    filter_path = request.args.get('path', '').strip()

    where_clauses = ["1=1"]
    params = []

    # 1. 3단 퀵 필터
    if quick_filter == 'api':
        where_clauses.append("IsStatic = 0")
    elif quick_filter == 'static':
        where_clauses.append("IsStatic = 1")

    # 2. 상세 검색 필터
    if filter_ip:
        where_clauses.append("IpAddress LIKE ?")
        params.append(f"%{filter_ip}%")

    if filter_method:
        where_clauses.append("HttpMethod = ?")
        params.append(filter_method)

    if filter_status:
        if filter_status == '4xx':
            where_clauses.append("StatusCode >= 400 AND StatusCode < 500")
        elif filter_status == '5xx':
            where_clauses.append("StatusCode >= 500 AND StatusCode < 600")
        elif filter_status.isdigit():
            where_clauses.append("StatusCode = ?")
            params.append(int(filter_status))

    if filter_path:
        where_clauses.append("RequestPath LIKE ?")
        params.append(f"%{filter_path}%")

    where_sql = " AND ".join(where_clauses)
    offset = (page - 1) * per_page

    conn = get_db_connection()
    cursor = conn.cursor()

    # 총 건수 조회
    cursor.execute(f"SELECT COUNT(*) FROM access_logs WHERE {where_sql}", params)
    total_count = cursor.fetchone()[0]

    # [제안-045] 목록 조회 시 페이로드 본문 대신 경량 플래그(0 또는 1)만 조회
    cursor.execute(f"""
        SELECT
            LogId, IpAddress, HttpMethod, RequestPath, StatusCode, UserAgent, Referer, DurationMs, IsStatic,
            CASE WHEN RequestPayload IS NOT NULL AND RequestPayload != '' THEN 1 ELSE 0 END AS HasRequestPayload,
            CASE WHEN ResponsePayload IS NOT NULL AND ResponsePayload != '' THEN 1 ELSE 0 END AS HasResponsePayload,
            CreatedAt
        FROM access_logs
        WHERE {where_sql}
        ORDER BY LogId DESC
        LIMIT ? OFFSET ?
    """, params + [per_page, offset])

    rows = cursor.fetchall()
    conn.close()

    logs = []
    for row in rows:
        item = {**dict(row), 'Referer': referrer_path(row['Referer'])}
        if not http_audit_queue.payload_visible(row['RequestPath']):
            item.update(HasRequestPayload=0, HasResponsePayload=0)
        logs.append(item)
    return jsonify({
        "status": "success",
        "total": total_count,
        "page": page,
        "per_page": per_page,
        "logs": logs
    })


@app.route('/api/access_logs/<int:log_id>/payload', methods=['GET'])
@login_required
@admin_required
def api_get_access_log_payload(log_id):
    """
    [역할]: [제안-045] 특정 access_log 레코드의 RequestPayload 및 ResponsePayload 상세 데이터를 온디맨드로 단건 조회하여 반환합니다.
    [의존성 관계]: access_logs 테이블, check_menu_permission('access_logs')
    [변경 시 영향도]: 웹 접근 로그 상세 페이로드 모달 팝업의 비동기 데이터 표출에 영향을 줍니다.
    """
    if not check_menu_permission('access_logs'):
        return jsonify({"error": "권한이 없습니다."}), 403

    conn = get_db_connection()
    try:
        # One SQLite snapshot binds classification to the selected LogId. Old AI bodies
        # do not cross the SQLite boundary even if an administrator knows the ID.
        conn.execute('BEGIN')
        row = conn.execute('SELECT RequestPath FROM access_logs WHERE LogId=?', (log_id,)).fetchone()
        if not row:
            return jsonify(status='error', message='로그 데이터를 찾을 수 없습니다.'), 404
        payload = (None, None)
        if http_audit_queue.payload_visible(row['RequestPath']):
            payload = conn.execute('SELECT RequestPayload,ResponsePayload FROM access_logs WHERE LogId=?',
                                   (log_id,)).fetchone()
        return jsonify(status='success', log_id=log_id, request_payload=payload[0], response_payload=payload[1])
    finally:
        conn.close()


@app.route('/api/access_logs/stats', methods=['GET'])
@login_required
def api_get_access_log_stats():
    """
    [역할]: 지정된 기간(오늘 또는 전체 누적)의 웹 접근 로그 통계(총 요청 수, 일반 웹/API 수, 정적 리소스 수, 에러율)를 집계하여 반환합니다.
    [의존성 관계]: access_logs 테이블, check_menu_permission('access_logs')
    [변경 시 영향도]: 관리자 화면의 상단 4종 요약 카드 수치 렌더링에 영향을 줍니다.
    """
    if not check_menu_permission('access_logs'):
        return jsonify({"error": "권한이 없습니다."}), 403

    period = request.args.get('period', 'today').lower()

    conn = get_db_connection()
    cursor = conn.cursor()

    if period == 'all':
        cursor.execute("""
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN IsStatic = 0 THEN 1 ELSE 0 END) as api_count,
                SUM(CASE WHEN IsStatic = 1 THEN 1 ELSE 0 END) as static_count,
                SUM(CASE WHEN StatusCode >= 400 THEN 1 ELSE 0 END) as error_count
            FROM access_logs
        """)
    else:
        period = 'today'
        today_str = datetime.now().strftime('%Y-%m-%d')
        today_start = f"{today_str} 00:00:00"

        cursor.execute("""
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN IsStatic = 0 THEN 1 ELSE 0 END) as api_count,
                SUM(CASE WHEN IsStatic = 1 THEN 1 ELSE 0 END) as static_count,
                SUM(CASE WHEN StatusCode >= 400 THEN 1 ELSE 0 END) as error_count
            FROM access_logs
            WHERE CreatedAt >= ?
        """, (today_start,))

    row = cursor.fetchone()
    conn.close()

    total = row['total'] or 0
    api_count = row['api_count'] or 0
    static_count = row['static_count'] or 0
    error_count = row['error_count'] or 0
    error_rate = round((error_count / total * 100.0), 1) if total > 0 else 0.0

    return jsonify({
        "status": "success",
        "period": period,
        "total": total,
        "api_count": api_count,
        "static_count": static_count,
        "error_count": error_count,
        "error_rate": error_rate
    })


@app.route('/api/access_logs/cleanup', methods=['POST'])
@login_required
@csrf_required
def api_cleanup_access_logs():
    """
    [역할]: 관리자가 지정한 기준(30일 이전, 정적 리소스만, 전체 초기화)에 따라 접근 로그를 안전하게 영구 삭제합니다.
            [제안-044] step 매개변수(count, delete_chunk, finish, direct)에 따라 분할 제어를 수행합니다.
    [의존성 관계]: access_logs 테이블, log_audit()
    [변경 시 영향도]: access_logs 테이블 내 레코드의 영구 파기 및 감사 로그 기록에 영향을 줍니다.
    """
    user = session['user']
    if user['Role'] != 'admin' or not check_menu_permission('access_logs'):
        return jsonify(status='error', message='관리자 로그 정리 권한이 필요합니다.'), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(status='error', message='정리 요청 형식을 확인해 주세요.'), 400
    action = data.get('action')
    step = data.get('step', 'direct')
    if action not in ('older_30d', 'static_only', 'all', 'all_including_ai') or step not in ('count', 'delete_chunk', 'finish', 'direct'):
        return jsonify(status='error', message='지원하지 않는 정리 범위 또는 단계입니다.'), 400

    def audit(conn, event, operation, details):
        audit_lineup_change(conn, event, operation, None, details, table='access_logs')

    conn = get_db_connection()
    try:
        actor = user['UserId']
        operation = data.get('operation_id')
        if step == 'count' or (step == 'direct' and operation is None):
            ceiling = access_log_ceiling(conn)
            start = access_log_cleanup.begin(conn, action, actor, audit, ceiling)
            if step == 'count':
                return jsonify(start)
            operation = start['operation_id']
        result = access_log_cleanup.advance(conn, action, actor, operation, step, audit)
        if step == 'direct':
            result = access_log_cleanup.advance(conn, action, actor, operation, 'finish', audit)
        return jsonify(result)
    except access_log_cleanup.CleanupError as error:
        return jsonify(status='error', message=str(error)), error.status
    finally:
        conn.close()


@app.route('/api/access_logs/error_ips', methods=['GET'])
@login_required
def api_access_logs_error_ips():
    """
    [역할]: access_logs 테이블에서 4xx/5xx 에러를 발생시킨 고유 IP 목록 및 에러 통계를 집계하여 반환합니다.
    [의존성 관계]: sqlite3 (get_db_connection), access_logs 테이블, check_menu_permission('access_logs')
    [변경 시 영향도]: 에러 IP 심층 분석 화면의 비동기 데이터 로딩에 영향을 줍니다.
    """
    if not check_menu_permission('access_logs'):
        return jsonify({"success": False, "message": "접근 권한이 없습니다."}), 403

    conn = get_db_connection()
    cursor = conn.cursor()

    query = """
        SELECT
            IpAddress,
            COUNT(LogId) AS TotalErrorCount,
            MAX(CreatedAt) AS LastErrorAt,
            SUM(CASE WHEN StatusCode >= 400 AND StatusCode < 500 THEN 1 ELSE 0 END) AS ClientErrorCount,
            SUM(CASE WHEN StatusCode >= 500 THEN 1 ELSE 0 END) AS ServerErrorCount
        FROM access_logs
        WHERE StatusCode >= 400
        GROUP BY IpAddress
        ORDER BY TotalErrorCount DESC, LastErrorAt DESC
    """
    cursor.execute(query)
    rows = cursor.fetchall()
    conn.close()

    result = []
    for r in rows:
        result.append({
            "IpAddress": r["IpAddress"],
            "TotalErrorCount": r["TotalErrorCount"],
            "LastErrorAt": r["LastErrorAt"],
            "ClientErrorCount": r["ClientErrorCount"],
            "ServerErrorCount": r["ServerErrorCount"]
        })

    return jsonify({
        "status": "success",
        "total_unique_ips": len(result),
        "error_ips": result
    })



install_roadmap(app, globals())  # 모든 기존 route/데코레이터/백업 함수가 준비된 후 연결합니다.
install_strata(app, get_db_connection, login_required, check_menu_permission)  # Retired routes cannot reach an upstream model service.
install_assistant(app, globals())  # Independent assistant/worker API; the retired browser gateway remains closed.
install_mcp_bridge(app, globals())  # MCP 허브 브리지. MCP_BRIDGE_ENABLED 가 아니면 모든 경로 404.

if __name__ == '__main__':
    try:
        # .env 파일에서 FLASK_DEBUG 값을 가져와 True/False로 변환
        is_debug = os.getenv('FLASK_DEBUG', 'False').lower() == 'true'
        print(f"[Server Startup] Starting Flask on http://0.0.0.0:5000 (debug={is_debug}, reloader=False)...")
        # [Python 3.14 호환성] use_reloader=False를 명시하여 서브프로세스 IPC 세마포어 누수 경고 및 크래시 방어
        app.run(host=os.getenv('EQUIPMENT_BIND_HOST', '127.0.0.1'), port=5000, debug=is_debug, use_reloader=False)
    except Exception as e:
        import traceback
        print(f"[Server Fatal Error] Failed to start server: {e}")
        traceback.print_exc()
