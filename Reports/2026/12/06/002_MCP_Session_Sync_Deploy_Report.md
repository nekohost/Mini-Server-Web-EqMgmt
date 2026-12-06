---
artifact_id: REPORT-20261206-002
work_id: FEAT-20261206-MCP-SESSION-SYNC
owner: Claude
status: deployed-and-verified
approval: user-explicit-deployment-2026-12-06
---

# MCP 허브 세션 동기화·로그인 복귀 UX 배포 보고서

## 1. 변경 내용

| 구분 | 내용 |
| --- | --- |
| `sid` 발급 | `/auth/mcp/token` 응답에 `sid` 추가(소유자 `SessionToken`을 `MCP_BRIDGE_CLIENT_SECRET`으로 HMAC-SHA256 한 hex). 기존 필드 5개 유지, 원문 토큰 미노출 |
| 교환 시 세션 재확인 | 코드 발급 뒤 60초 안에 mgmt 세션이 바뀌면 `invalid_grant`(감사 사유 `session_changed`) |
| 백채널 폐기 | `revoke_hub_sessions(user_id, sid=None)` → `POST {MCP_HUB_INTERNAL_URL}/api/v1/session/revoke`. 헤더 `Bearer {MCP_SESSION_REVOKE_TOKEN}`. 소유자만 대상이고 2초 timeout이며, 실패해도 경고 로그만 남김 |
| 호출 지점 (`app.py`) | 로그아웃(해당 `sid`). 나머지는 전체 폐기(`sid=None`): 로그인(이전 토큰 교체), 본인 비밀번호 변경, 이메일 재설정, 관리자 비밀번호 초기화, 탈퇴 신청, 관리자 정지(개별·일괄), 권한 변경, 강제 로그아웃(전체·선택), DB 복원 |
| 로그인 복귀 | 복귀 쿠키 300초 → 600초. 비소유자가 포털에 들어오면 즉시 삭제. 복귀 요청이 만료·무효가 된 소유자에게 포털 상단 안내를 한 번 표시("MCP 허브 로그인 요청이 만료되었습니다. [허브로 다시 이동]") |
| DB | 스키마 변경 없음 |

## 2. 격리 검증

검증은 `eqmgmt-backup` Linux `tmpfs`에서 했고, 운영 앱·운영 DB는 사용하지 않았다.

| 항목 | 결과 |
| --- | --- |
| 정적 보안·구문 검사 | 14/14 통과 |
| `test_mcp_bridge` | 13/13 통과(신규 6개) |
| 백엔드 전체 | 379/379 통과 |
| `test_access_log_session`(실제 `logout` 추출) | 4/4 통과 |

## 3. 배포 결과

- **코드 릴리스:** `5f5163ba55e682aecc5b8df114c4746b1015523f`. 4개 파일만 Scoped Commit했고 `origin/main`을 fast-forward(`76ad978..5f5163b`)했다.
- **로컬 `main`:** 작업 트리에 다른 세션의 미커밋 `app.py` 변경이 있어 건드리지 않았다. `origin/main`보다 뒤처진 상태로 남아 있다.
- **배포 절차:** `tools/deploy_ai_ux_release.py`로 `pause → git pull --ff-only → JS SHA-256 대조 → check-copy → activate`. 서버 이전 HEAD는 `bc648cf`, 사전 활성 작업은 0건이었다.
- **사본 기동 시험:** 통과. 업무 테이블 18개, AI 테이블 21개, 감사·lifecycle 행을 보존했다. 실제 모델 호출과 운영 DB 변경은 없었다.
- **활성화:** `2026-12-06 11:50:46 KST`, 웹 `PID 165929`, 워커 `active`

## 4. 라이브 비파괴 검증 (`2026-12-06 11:51 KST`)

| 항목 | 결과 |
| --- | --- |
| 서버 `HEAD`, 추적 파일 | `5f5163b`, 변경 없음 |
| 유지보수 상태 | `NORMAL` |
| 워커·보존 타이머 | 모두 `active` |
| 시작 로그 | Traceback 0건 |
| `.env` `MCP_*` 키 이름 | `MCP_AUDIT_TOKEN`, `MCP_BRIDGE_CLIENT_SECRET`, `MCP_BRIDGE_ENABLED`, `MCP_HUB_INTERNAL_URL`, `MCP_HUB_URL`, `MCP_OWNER_LOGIN_ID`, `MCP_OWNER_USER_ID`, `MCP_SESSION_REVOKE_TOKEN` (값은 읽거나 기록하지 않음) |
| 기존 경로 | `/login` 200, `/portal` 302(→`/login`), `/api/portal/menus` 401 |
| `/auth/mcp/*` | `authorize` 파라미터 없음 400(브리지 켜짐). 유효 형식 파라미터 + 비로그인이면 302(→`/login`)이고 `mcp_authorize_resume` Max-Age=600, `mcp_authorize_resume_issued` Max-Age=3600 쿠키를 설정. `GET /auth/mcp/token` 405 |
| 소유자 화면 | `/mcp/dashboard`, `/admin/mcp/logs` 302(→`/login`), 감사 API 401 |
| 허브 폐기 엔드포인트 | 토큰 없이 POST하면 401(경로 존재, 인증 강제) |
| 포털 템플릿 | 만료 안내 배너 포함 |
| SQLite `integrity_check` | `equipment.db`, `assistant.sqlite3` 모두 `ok` |

**확인 한계:**
- 실제 소유자 계정으로 로그인·로그아웃하지 않았다. 실제 허브 세션을 폐기하지 않으려는 것이다.
- 코드 교환(`POST /auth/mcp/token`)은 감사 행이 생기므로 호출하지 않았다.
- 백채널 폐기의 실제 연동은 다음 소유자 로그아웃 때 허브 로그에서 확인한다.

## 5. 롤백

- 스키마 변경이 없다. `5f5163b`를 `git revert`한 뒤 같은 배포 절차로 복구한다.
- 긴급하게 허브 연동만 끊으려면 `MCP_BRIDGE_ENABLED=false`로 바꾸고 재시작한다.
