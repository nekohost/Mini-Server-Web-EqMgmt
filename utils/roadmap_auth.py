"""007: 다중 worker/재시작에 일관된 SQLite 인증 시도 한도."""
import hashlib
import hmac
import ipaddress
import time
from datetime import timedelta
from utils.roadmap_validation import InputError

POLICIES = {  # (계정+IP 한도, IP 한도, 초); 모든 시도를 소비하여 경합/실패회수 유실을 막습니다.
    'login_page': (10, 60, 900), 'register_page': (5, 30, 900),
    'api_send_pin_logic': (3, 20, 900), 'api_verify_pin_logic': (5, 40, 900),
    'api_request_password_reset_logic': (3, 20, 900), 'api_reset_password_logic': (5, 30, 900),
    'api_change_my_password': (5, 30, 900), 'api_update_profile': (10, 60, 900), 'api_update_email': (5, 30, 900),
}

EMAIL_PROOF_TTL = 600


def email_verification_proof(email, challenge_hash, secret, now=None):
    """현재 세션에 저장할 10분짜리 인증 증거. PIN 해시 자체는 쿠키에 노출하지 않습니다."""
    now = time.time() if now is None else now
    challenge = hmac.new(str(secret).encode(), ('email-proof\0' + email + '\0' + challenge_hash).encode(), hashlib.sha256).hexdigest()
    return {'email': email, 'challenge': challenge, 'expires_at': now + EMAIL_PROOF_TTL}


def matches_email_verification(proof, email, challenge_hash, secret, now=None):
    """이메일·최신 PIN 발급 건·만료를 함께 확인하며 DB의 전역 IsVerified만 신뢰하지 않습니다."""
    now = time.time() if now is None else now
    if not isinstance(proof, dict) or proof.get('email') != email:
        return False
    expires = proof.get('expires_at')
    challenge = proof.get('challenge')
    if type(expires) not in (int, float) or not now < expires <= now + EMAIL_PROOF_TTL:
        return False
    expected = email_verification_proof(email, challenge_hash, secret, now)['challenge']
    return isinstance(challenge, str) and challenge.isascii() and hmac.compare_digest(challenge, expected)


def peer_address(request, trusted_networks):
    """[역할] 실제 peer가 신뢰될 때만 ProxyFix IP 사용. [의존성 관계] 환경 allowlist. [변경 시 영향도] 전달 헤더 위조 제한."""
    original = request.environ.get('werkzeug.proxy_fix.orig', {})
    peer = original.get('REMOTE_ADDR', request.environ.get('REMOTE_ADDR', ''))
    try:
        address = ipaddress.ip_address(peer)
        trusted = any(address in ipaddress.ip_network(network.strip()) for network in trusted_networks.split(',') if network.strip())
        return str(ipaddress.ip_address(request.remote_addr if trusted else peer))
    except ValueError:
        return str(peer)[:64] or 'unknown'  # 파싱 실패가 전달 IP 신뢰로 이어지지 않습니다.


def reserve_reset_issuance(connection, user_id, secret, issued_at):
    """토큰 교체와 같은 트랜잭션에서 계정별 60초 재발급 간격을 확보한다."""
    # 이전 릴리스의 1시간 토큰에는 발급 시각이 없다. 전환 직전의 요청도 기존 간격을 보장한다.
    legacy_cutoff = (issued_at + timedelta(minutes=59)).strftime('%Y-%m-%d %H:%M:%S')
    if connection.execute('SELECT 1 FROM password_resets WHERE UserId=? AND ExpiresAt>? LIMIT 1',
                          (user_id, legacy_cutoff)).fetchone():
        return False
    now = int(issued_at.timestamp())
    bucket = hmac.new(str(secret).encode(), f'reset-issue:{user_id}'.encode(), hashlib.sha256).hexdigest()
    claimed = connection.execute('''INSERT INTO auth_rate_buckets(bucket_key,attempts,expires_at) VALUES(?,1,?)
        ON CONFLICT(bucket_key) DO UPDATE SET attempts=1,expires_at=excluded.expires_at
        WHERE auth_rate_buckets.expires_at<=?''', (bucket, now + 60, now))
    return claimed.rowcount == 1


def consume(connection, endpoint, account, peer, secret, now=None):
    """[역할] 한 transaction에서 두 버킷 검사/소비. [의존성 관계] guard BEGIN IMMEDIATE. [변경 시 영향도] 유한 잠금/행수 제한."""
    now = int(time.time() if now is None else now)
    account_limit, peer_limit, period = POLICIES[endpoint]
    def key(kind, identity):
        """[역할] 개인정보 없는 키. [의존성 관계] 앱 시크릿. [변경 시 영향도] 한도 원장 원문 노출 방지."""
        return hmac.new(str(secret).encode(), f'{endpoint}:{kind}:{identity}'.encode(), hashlib.sha256).hexdigest()
    limits = [(key('peer', peer), peer_limit), (key('account-peer', account.casefold() + '\0' + peer), account_limit)]
    connection.execute('DELETE FROM auth_rate_buckets WHERE bucket_key IN (SELECT bucket_key FROM auth_rate_buckets WHERE expires_at<=? LIMIT 200)', (now,))
    retry = 0
    for bucket, maximum in limits:
        row = connection.execute('SELECT attempts,expires_at FROM auth_rate_buckets WHERE bucket_key=?', (bucket,)).fetchone()
        if row and row[1] > now and row[0] >= maximum:
            retry = max(retry, row[1] - now)
    if retry:
        return retry  # 초과 시 기존 만료를 연장하지 않으므로 영구 잠금이 아닙니다.
    if connection.execute('SELECT COUNT(*) FROM auth_rate_buckets').fetchone()[0] >= 20000:
        return 60  # 알려지지 않은 peer로 테이블을 무한 확장하지 않습니다.
    for bucket, maximum in limits:
        connection.execute('''INSERT INTO auth_rate_buckets(bucket_key,attempts,expires_at) VALUES(?,1,?)
            ON CONFLICT(bucket_key) DO UPDATE SET attempts=CASE WHEN expires_at<=? THEN 1 ELSE attempts+1 END,
            expires_at=CASE WHEN expires_at<=? THEN excluded.expires_at ELSE expires_at END''', (bucket, now + period, now, now))
    return 0
