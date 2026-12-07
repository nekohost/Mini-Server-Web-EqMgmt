"""기존 루트 장비 proxy만 교체한다. 원본 TLS·ACME·공유 include는 그대로 사용한다."""
from pathlib import Path
import re


def replace_once(pattern, replacement, source):
    result, count = re.subn(pattern, lambda _: replacement, source, flags=re.MULTILINE)
    if count != 1:
        raise ValueError('The existing equipment vhost differs from the reviewed layout')
    return result


def legacy_vhost(source, locations):
    if len(re.findall(r'^\s*server_name\s+nekohost\.org\s*;', source, re.M)) != 2:
        raise ValueError('Expected exactly the equipment HTTPS and HTTP vhosts')
    if len(re.findall(r'^\s*proxy_pass\s+', source, re.M)) != 1:
        raise ValueError('Unexpected additional upstream on the parent domain')
    block = r'^[ \t]*location\s+/\s*\{([^{}]*)\}'
    matches = re.findall(block, source, re.M)
    if len(matches) != 1 or not re.search(r'^\s*proxy_pass\s+http://127\.0\.0\.1:5000/?;', matches[0], re.M):
        raise ValueError('The equipment upstream could not be identified')
    common = '\n'.join('    '+line if line else '' for line in locations.strip().splitlines())
    source = replace_once(block, '    if ($host != nekohost.org) { return 421; }\n' + common, source)
    source = replace_once(r'^[ \t]*if\s*\(\s*\$host\s*=\s*nekohost\.org\s*\)\s*\{\s*return\s+301\s+https://\$host\$request_uri;\s*\}[^\n]*',
                          '    if ($host != nekohost.org) { return 404; }', source)
    # Certbot의 HTTP 기본 404만 교체한다. ACME 파일은 종전과 같은 웹루트에서 제공한다.
    http = source.rfind('server {')
    if http == -1 or 'default_server' not in source[http:]:
        raise ValueError('Expected the current HTTP default vhost')
    acme = '    location ^~ /.well-known/acme-challenge/ { root /var/www/html; try_files $uri =404; }'
    tail = replace_once(r'^[ \t]*return 404;[^\n]*', acme + '\n' + common, source[http:])
    # 쿼리·원문 경로·쿠키·Referer 없이 잔여 이용을 집계한다.
    log = """map $uri $eqmgmt_legacy_route {
    default other;
    /reset_password reset;
    /login login;
    / home;
    /assistant assistant;
    /my_equipment equipment;
    /admin/ai/providers providers;
}
log_format eqmgmt_legacy '$time_iso8601 $request_method $eqmgmt_legacy_route $status';
"""
    return log + source[:http] + tail


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('original', type=Path)
    parser.add_argument('destination', type=Path)
    options = parser.parse_args()
    snippet = Path(__file__).resolve().parents[1] / 'systemd/nginx-equipment-legacy-locations.conf'
    new = legacy_vhost(options.original.read_text(), snippet.read_text())
    with options.destination.open('x') as output:
        output.write(new)
