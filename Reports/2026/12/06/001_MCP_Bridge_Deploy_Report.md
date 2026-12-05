---
artifact_id: REPORT-20261206-001
work_id: FEAT-20261206-MCP-BRIDGE
owner: Claude
status: deployed-and-verified (bridge disabled until .env set)
approval: user-explicit-deployment-2026-12-06
---

# MCP 허브 브리지(소유자 전용 로그인 위임·로그 중계) 배포 보고서

## 1. 범위

`scratch/mcp-bridge-staging/`의 초안을 격리 worktree(`staging/mcp-bridge`, 기준 `249c1bb`)에 적용하고 검증한 뒤 배포했다.
코드는 배포했지만 운영 `.env`에 `MCP_*` 키가 없으므로 브리지는 **꺼진 상태**다.

| 구분 | 내용 |
| --- | --- |
| 새 모듈 | `utils/mcp_bridge.py`: `GET /auth/mcp/authorize`, `POST /auth/mcp/token`(PKCE S256, 60초 1회용 메모리 코드, Basic 인증, IP당 60초 30회) |
| 소유자 전용 화면 | 포털 메뉴 `/mcp/dashboard`(허브 대시보드로 이동), `/admin/mcp/logs` + `/api/admin/mcp/audit/{events,summary,ips,purge}` |
| 화면 파일 | `templates/mcp_logs.html`, `static/js/mcp_logs.js`(텍스트 노드만 사용, 정리 요청은 `request_id`로 멱등) |
| `app.py` 연결 | import 1줄, `install_mcp_bridge(app, globals())`, 포털 복귀 1곳, 메뉴 2곳. 브리지가 없는 앱에서도 기존 동작(빈 메뉴, 포털 그대로)을 유지하도록 `app.extensions.get('mcp_bridge')`로 연결 |
| 시험 | `tests/test_mcp_bridge.py` 7개, 격리 실행기에 템플릿·시험 등록 |
| DB | 스키마 변경 없음. 업무 DB에 쓰지 않음(감사 행은 기존 `log_audit`만 사용) |

## 2. 초안 대비 수정

초안을 그대로 적용했을 때 격리 시험 373개 중 5개가 오류였고, 다음 두 가지를 고쳤다.

1. **`KeyError: 'mcp_bridge'` 4건** (`test_ai_admin_logs` 1, `test_strata_integration` 3): 메뉴 함수만 추출해 브리지 없이 실행하는 기존 시험과 충돌했다. `app.py` 연결 3곳을 `app.extensions.get()` + 빈 값 대체로 바꿨다. 운영에서 브리지 설치가 빠져도 포털이 500 오류 대신 평소대로 열린다.
2. **`test_mcp_bridge.py` 177행 요청 문맥 밖 호출 1건**: 원래 검사는 소유자 계정을 복구한 뒤 빈 메뉴를 기대해 의도와도 맞지 않았다. 소유자 계정 상태 변경 4종(비활성·권한·아이디·세션 불일치)마다 메뉴가 비는지 확인하고, 비소유자에게 포털·관리 메뉴가 없는지 확인하도록 바꿨다.

## 3. 격리 검증

모든 격리 검증은 `eqmgmt-backup` Linux `tmpfs`에서 수행했다. 운영 앱·운영 DB는 열지 않았다(`production_app_imported: false`, `production_database_opened: false`).

| 검증 항목 | 결과 |
| --- | --- |
| 정적 보안·구문 검사(`tests.test_security_static_review`) | 14/14 통과 |
| `node --check static/js/mcp_logs.js`, Python AST | 통과 |
| 백엔드 전체 | 373/373 통과(신규 `test_mcp_bridge` 7개 포함, 92초) |

## 4. 배포 결과

- **코드 릴리스:** `bc648cf4a95bc7202337ff48e1902b44a7f27f75`. 본 작업 6개 파일만 Scoped Commit했다.
- **main 반영:** 같은 커밋으로 `origin/main`을 fast-forward(`249c1bb..bc648cf`)했다. 로컬 `main` 작업 트리의 `app.py`에 다른 세션의 미커밋 변경이 있어, 그 작업 트리는 건드리지 않았다. 그래서 로컬 `main` 브랜치는 `origin/main`보다 뒤처져 있다. 미커밋 변경 위치(33·2045·6088행 부근)는 이번 수정 위치와 겹치지 않는다.
- **반영 서버:** `eqmgmt-backup`
- **배포 절차:** `tools/deploy_ai_ux_release.py`로 `pause → git pull --ff-only → JS SHA-256 대조 → check-copy → activate`를 수행했다. 릴리스 폴더는 `instance/releases/20261105-ai-ux-mcp-bridge-20261206`이고, 사전 활성 작업은 0건이었다.
- **사본 기동 시험:** 통과. 업무 테이블 18개와 AI 테이블 21개의 기존 행, 감사 행, lifecycle 행 11개를 보존했다. 실제 모델 호출과 운영 DB 변경은 없었다.
- **활성화:** `2026-12-06 00:53:11 KST`, 웹 `PID 118370`, 워커 `active`, 보존 타이머 사용

## 5. 라이브 비파괴 검증 (`2026-12-06 00:53 KST`)

| 항목 | 결과 |
| --- | --- |
| 서버 `HEAD`와 추적 파일 | `bc648cf`, 변경 없음 |
| 유지보수 상태 | `NORMAL` |
| 웹 프로세스 | 1개(`118370`) |
| 워커·보존 타이머 | `equipment-ai-worker.service`, `equipment-ai-retention.timer` 모두 `active` |
| 시작 로그 | 47줄, Traceback 0건, error 0건 |
| `MCP_*` 설정 | `.env`와 웹 프로세스 환경 모두 0개(브리지 꺼짐) |
| HTTP(비로그인) 기존 경로 | `/login` 200, `/portal` 302(→`/login`), `/api/portal/menus` 401, `/api/menus/children/admin_center` 401 |
| HTTP(비로그인) 브리지 경로 | `GET /auth/mcp/authorize` 404, `POST /auth/mcp/token` 404, `/mcp/dashboard` 302(→`/login`), `/admin/mcp/logs` 302(→`/login`), `/api/admin/mcp/audit/events` 401, `/api/admin/mcp/audit/summary` 401 |
| 제공 중인 JS | `mcp_logs.js` 200, 커밋 SHA-256과 일치, `Cache-Control: no-cache` |
| SQLite `integrity_check` | `equipment.db`, `assistant.sqlite3` 모두 `ok` |

**해석:**
- `/mcp/dashboard`가 404가 아니라 로그인으로 이동한다. 브리지 경로가 등록됐고, 로그인 확인이 소유자 확인보다 먼저 동작한다는 뜻이다.
- 인가·코드 교환 경로가 404인 것은 브리지가 꺼져 있기 때문이다.

**확인 한계:**
- 실제 소유자 계정으로 로그인해 운영 화면을 조작하지는 않았다.
- 브리지가 켜진 상태의 동작(코드 발급·교환, 로그 중계, 메뉴 표시)은 격리 시험으로만 검증했다.

## 6. 운영 `.env` 키 (값은 이 문서에 기록하지 않음)

| 키 | 필요 | 미설정 시 |
| --- | --- | --- |
| `MCP_BRIDGE_ENABLED` | 필수(`true`) | 브리지 전체 404 |
| `MCP_OWNER_USER_ID` | 필수(소유자 `users.UserId`, 양의 정수) | 브리지 전체 404 |
| `MCP_OWNER_LOGIN_ID` | 필수(소유자 `LoginId`) | 브리지 전체 404 |
| `MCP_BRIDGE_CLIENT_SECRET` | 필수(허브와 공유, 32바이트 이상 무작위) | 모든 코드 교환이 `invalid_client` |
| `MCP_HUB_INTERNAL_URL` | 로그 화면에 필수(`http(s)://호스트:포트`, 계정정보 포함 금지) | 로그 화면 "수집 불가(config)" |
| `MCP_AUDIT_TOKEN` | 로그 화면에 필수(브리지 비밀과 다른 값) | 로그 화면 "수집 불가(config)" |
| `MCP_BRIDGE_CLIENT_ID` | 선택 | 기본값 `mcp-hub` |
| `MCP_BRIDGE_REDIRECT_URI` | 선택 | 기본값 `https://mcp.nekohost.org/auth/eqmgmt/callback` |
| `MCP_HUB_URL` | 선택 | 기본값 `https://mcp.nekohost.org/dashboard` |

설정은 앱 시작 시 `load_dotenv()`로 읽는다. 키를 넣은 뒤 웹 앱을 재시작해야 적용된다.
비상 차단은 `MCP_BRIDGE_ENABLED=false`로 바꾼 뒤 재시작한다.

## 7. 롤백과 남은 일

- **롤백:** 스키마 변경이 없다. 우선 `MCP_BRIDGE_ENABLED`를 끄는 것으로 충분하다. 코드 제거가 필요하면 `bc648cf`를 `git revert`한 뒤 같은 배포 절차로 복구한다.
- **문서:** `docs/service-operations-handoff.md`에 넣을 MCP 경계 절(`scratch/mcp-bridge-staging/docs/service-operations-handoff.MCP-SECTION.md`)은 적용하지 않았다. 대상 파일이 git에 없고 다른 세션의 미커밋 파일이기 때문이다.
- **로컬 main:** 다른 세션의 `app.py` 변경이 정리된 뒤 `git pull --ff-only`로 맞춘다.
- **알려진 한계:**
  - 코드 교환 횟수 제한의 IP 표는 1,024개를 넘으면 비워진다. IP를 바꿔 가며 보내면 제한을 우회할 수 있다(코드는 60초 1회용 + PKCE + Basic 인증이므로 위험은 낮음).
  - 소유자 메뉴 확인은 메뉴 요청마다 DB를 한 번 조회한다.
- **운영 활성화 후 확인:** 허브 측 콜백·내부 로그 API가 준비되면 소유자 계정으로 대시보드 이동과 로그 화면을 직접 확인한다.
