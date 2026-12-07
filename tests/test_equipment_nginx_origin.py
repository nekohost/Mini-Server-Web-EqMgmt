"""운영 템플릿을 비특권 루프백 Nginx와 합성 upstream으로 검증한다."""
import base64
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from tools.equipment_domain_nginx import legacy_vhost


class Upstream(BaseHTTPRequestHandler):
    def do_GET(self):
        remaining = size = int(self.headers.get('Content-Length', 0))
        while remaining:
            block = self.rfile.read(min(remaining, 1 << 20))
            if not block:
                return
            remaining -= len(block)
        body = json.dumps({'size': size, 'path': self.path, 'host': self.headers['Host'],
                           'proto': self.headers['X-Forwarded-Proto'], 'forwarded_host': self.headers['X-Forwarded-Host'],
                           'prefix': self.headers['X-Forwarded-Prefix'], 'peer': self.headers['X-Forwarded-For']}).encode()
        is_page = self.path == '/assistant'
        if is_page:
            body = b'<body><script>document.body.textContent=location.hash?"unexpected-fragment":"clean-bookmark"</script></body>'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html' if is_page else 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which('nginx') and shutil.which('openssl'), 'requires a local Linux Nginx')
class EquipmentNginxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix='eq-origin-nginx-')
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        cls.access = root / 'access.log'
        cls.legacy_access = root / 'legacy.log'
        upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        cls.addClassCleanup(upstream.server_close)
        cls.addClassCleanup(upstream.shutdown)
        def port():
            with socket.socket() as s:
                s.bind(('127.0.0.1', 0))
                return s.getsockname()[1]
        cls.http, cls.https = port(), port()
        cert, key = root/'cert.pem', root/'key.pem'
        subprocess.run(['openssl','req','-newkey','rsa:2048','-x509','-nodes','-days','1',
                        '-subj','/CN=mgmt.nekohost.org','-addext','subjectAltName=IP:127.0.0.1,DNS:mgmt.nekohost.org',
                        '-keyout',key,'-out',cert], check=True, capture_output=True)
        cls.context = ssl.create_default_context(cafile=str(cert))
        public_key = subprocess.check_output(['openssl','x509','-in',cert,'-noout','-pubkey'])
        der = subprocess.check_output(['openssl','pkey','-pubin','-outform','DER'], input=public_key)
        cls.spki = base64.b64encode(hashlib.sha256(der).digest()).decode()
        templates = Path(__file__).resolve().parents[1]/'systemd'
        config = (templates/'nginx-equipment-mgmt.conf').read_text()
        config = config.replace('listen 80;', f'listen 127.0.0.1:{cls.http};').replace(
            'listen 443 ssl;', f'listen 127.0.0.1:{cls.https} ssl;').replace(
            '/etc/letsencrypt/live/mgmt.nekohost.org/fullchain.pem', str(cert)).replace(
            '/etc/letsencrypt/live/mgmt.nekohost.org/privkey.pem', str(key)).replace(
            '127.0.0.1:5000', f'127.0.0.1:{upstream.server_port}')
        original = f"""server {{
    listen 127.0.0.1:{cls.https} ssl;
    server_name nekohost.org;
    ssl_certificate {cert};
    ssl_certificate_key {key};
    location ^~ /.well-known/acme-challenge/ {{ root {root}; }}
    location / {{
        proxy_pass http://127.0.0.1:5000;
    }}
    location = /api/strata {{ return 410; }}
}}
server {{
    if ($host = nekohost.org) {{
        return 301 https://$host$request_uri;
    }} # managed by Certbot
    listen 127.0.0.1:{cls.http} default_server;
    server_name nekohost.org;
    return 404; # managed by Certbot
}}"""
        locations = (templates/'nginx-equipment-legacy-locations.conf').read_text()
        legacy = legacy_vhost(original, locations).replace('/var/log/nginx/eqmgmt-legacy.access.log',str(cls.legacy_access))
        # 격리 브라우저가 운영 DNS 또는 실제 포트 443으로 접속하지 않도록 목적지도 한정한다.
        legacy = legacy.replace('https://mgmt.nekohost.org',f'https://mgmt.nekohost.org:{cls.https}')
        config_path = root/'nginx.conf'
        config_path.write_text(f'pid {root}/pid; error_log {root}/error.log; events {{}} http {{\n'
                               f'access_log {cls.access}; client_body_temp_path {root}/body; '
                               f'proxy_temp_path {root}/proxy; fastcgi_temp_path {root}/fastcgi; '
                               f'uwsgi_temp_path {root}/uwsgi; scgi_temp_path {root}/scgi;\n'+config+'\n'+legacy+'\n}')
        command = [shutil.which('nginx'), '-e', str(root/'error.log'), '-p', str(root), '-c', str(config_path)]
        subprocess.run([*command,'-t'], check=True, capture_output=True)
        process = subprocess.Popen([*command, '-g', 'daemon off;'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def stop():
            process.terminate()
            process.wait(timeout=5)
        cls.addClassCleanup(stop)
        for _ in range(100):
            try:
                with socket.create_connection(('127.0.0.1',cls.https), timeout=.2):
                    return
            except OSError:
                if process.poll() is not None:
                    break
                time.sleep(.04)
        raise RuntimeError('Isolated Nginx did not start')

    def request(self, path, *, size=None, send_body=True, secure=True, host='mgmt.nekohost.org'):
        conn = (http.client.HTTPSConnection('127.0.0.1', self.https, context=self.context, timeout=30)
                if secure else http.client.HTTPConnection('127.0.0.1', self.http, timeout=5))
        try:
            conn.putrequest('GET' if size is None else 'POST', path, skip_host=True)
            conn.putheader('Host', host)
            if size is not None:
                conn.putheader('Content-Length', str(size))
            conn.endheaders()
            if size and send_body:
                block = bytes(1 << 20)
                for _ in range(size // len(block)):
                    conn.send(block)
                conn.send(block[:size % len(block)])
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def test_public_host_and_reset_privacy(self):
        status, headers, body = self.request('/reset_password?fixture_query_marker=example')
        self.assertEqual(status, 200)
        upstream = json.loads(body)
        self.assertEqual(upstream['path'].rstrip('?'), '/reset_password')
        self.assertEqual((upstream['host'], upstream['proto'], upstream['peer']),
                         ('mgmt.nekohost.org', 'https', '127.0.0.1'))
        self.assertIsNone(upstream['forwarded_host'])
        self.assertIsNone(upstream['prefix'])
        self.assertEqual((headers['Cache-Control'],headers['Referrer-Policy']), ('no-store','no-referrer'))
        self.assertEqual(self.request('/reset_password?fixture_query_marker=http',secure=False)[0],410)
        self.assertNotIn('fixture_query_marker', self.access.read_text())
        self.assertEqual(self.request('/login',host='other.example.test')[0],421)

    def test_upload_limit_only_on_exact_candidate_endpoint(self):
        path = '/api/admin/database/candidate'
        for size in (26 << 20, 513 << 20):
            status, _, body = self.request(path,size=size)
            self.assertEqual(status,200)
            self.assertEqual(json.loads(body)['size'],size)
        self.assertEqual(self.request(path,size=(513 << 20)+1,send_body=False)[0],413)
        self.assertEqual(self.request(path+'-other',size=(25 << 20)+1,send_body=False)[0],413)

    def test_previous_origin_never_forwards_authentication_or_writes(self):
        for secure in (False,True):
            for path in ('/login','/reset_password?fixture_query_marker=old','/auth/mcp/authorize',
                         '/assistant?fixture_query_marker=old'):
                status, headers, _ = self.request(path,host='nekohost.org',secure=secure)
                self.assertEqual(status,410)
                self.assertNotIn('Location',headers)
                self.assertEqual(headers['Referrer-Policy'],'no-referrer')
            self.assertEqual(self.request('/admin/ai/providers',host='nekohost.org',size=0,secure=secure)[0],410)
            status, headers, _ = self.request('/assistant',host='nekohost.org',secure=secure)
            self.assertEqual((status,headers['Location']),(302,f'https://mgmt.nekohost.org:{self.https}/assistant#'))
        self.assertIn('GET reset 410', self.legacy_access.read_text())
        self.assertNotIn('fixture_query_marker', self.legacy_access.read_text())

    @unittest.skipUnless(shutil.which('chromium'), 'requires isolated Chromium')
    def test_browser_discards_fragment_on_bookmark_redirect(self):
        with tempfile.TemporaryDirectory(prefix='eq-origin-browser-') as profile:
            result = subprocess.run([shutil.which('chromium'), '--headless', '--no-sandbox', '--disable-gpu',
                '--disable-dev-shm-usage','--disable-background-networking','--no-proxy-server',
                '--host-resolver-rules=MAP nekohost.org 127.0.0.1, MAP mgmt.nekohost.org 127.0.0.1, MAP * ~NOTFOUND',
                '--ignore-certificate-errors-spki-list='+self.spki,'--user-data-dir='+profile,'--dump-dom',
                f'https://nekohost.org:{self.https}/assistant#synthetic-fragment'],capture_output=True,timeout=30,check=True)
            self.assertIn(b'<body>clean-bookmark</body>',result.stdout)
