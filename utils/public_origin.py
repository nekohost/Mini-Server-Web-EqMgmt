"""장비관리에서 발행하는 링크와 브라우저 쓰기 요청에 쓰는 단일 공개 주소."""
from urllib.parse import urlsplit


CANONICAL_ORIGIN = 'https://mgmt.nekohost.org'


def public_origin(settings, *, production=False):
    def normalize(value):
        parsed = urlsplit(value or '')
        if (not value or not value.isascii() or not parsed.hostname or parsed.scheme != 'https'
                or parsed.path not in ('', '/') or any(c in value for c in "@?#\\<>'\"%*")
                or any(ord(c) <= 32 or ord(c) == 127 for c in value) or parsed.netloc.endswith(':')
                or parsed.port == 0):
            raise ValueError('PUBLIC_BASE_URL must be an explicit HTTPS origin')
        if parsed.hostname.rstrip('.') == 'nekohost.org':
            raise ValueError('The parent domain is not an equipment origin')
        host = '[' + parsed.hostname + ']' if ':' in parsed.hostname else parsed.hostname
        return 'https://' + host + (':' + str(parsed.port) if parsed.port not in (None, 443) else '')

    origin = normalize(settings.get('PUBLIC_BASE_URL'))
    if 'USER_AI_PUBLIC_ORIGIN' in settings and normalize(settings['USER_AI_PUBLIC_ORIGIN']) != origin:
        raise ValueError('Equipment public origin settings disagree')
    if production and origin != CANONICAL_ORIGIN:
        raise ValueError('Invalid equipment production origin')
    return origin
