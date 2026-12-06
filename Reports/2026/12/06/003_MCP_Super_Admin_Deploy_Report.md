---
artifact_id: REPORT-20261206-003
work_id: FEAT-20261206-MCP-SUPER-ADMIN
owner: Claude
status: deployed-and-verified
approval: user-explicit-deployment-2026-12-06
---

# 최고 권한 관리자 정책·계정별 MCP 허용·관리자센터 MCP 메뉴 배포 보고서

## 1. 변경 내용

| 구분 | 내용 |
| --- | --- |
| 메뉴 | MCP 허브·MCP 로그 카드를 메인 포털에서 관리자센터로 이동(허브 → 로그, AI 연결 관리·AI 도우미 기록 뒤) |
| 최고 권한 관리자 | `utils/super_admin.py`가 `MCP_OWNER_USER_ID`·`MCP_OWNER_LOGIN_ID` 계정을 DB에서 다시 확인(`Role='admin'`, 활성, `SessionToken` 일치). 미설정 배포는 기존 동작 유지 |
| 일반 관리자 차단 | 관리자 승격·강등·생성, 관리자 대상 정지·일괄 정지·비밀번호 초기화·삭제·선택 강제 로그아웃, 메뉴 권한 변경, DB 복원. 전체 강제 로그아웃은 일반 사용자 세션만 만료 |
| 자기 보호 | 최고 권한 관리자 계정은 누구도 강등·정지·삭제할 수 없음 |
| 계정별 MCP 허용 | `users.McpEnabled INTEGER NOT NULL DEFAULT 0` 무중단 추가. 최고 권한자 전용 `PUT /api/users/<id>/mcp_access`와 사용자 관리 화면 토글. 강등되면 허용도 해제 |
| MCP 접근 판정 | 최고 권한자, 또는 `Role='admin'`이면서 `McpEnabled=1`인 활성 계정만 메뉴·대시보드·인가·코드 교환·로그 사용 |
| 토큰 응답 | `role`, `is_super_admin`, `mcp_enabled` 추가(기존 `sub`, `user_id`, `login_id`, `auth_time`, `amr`, `sid` 유지) |
| 백채널 폐기 (Contract v2) | 로그아웃 `{"user_id","sid"}`. 일반 재로그인 `revoke_oauth:false`(AI 커넥터 유지). 강등·MCP 차단·정지·삭제·비밀번호 변경/재설정/초기화·탈퇴·선택 강제 로그아웃 `revoke_oauth:true`. 전체 강제 로그아웃·DB 복원 `{"scope":"all","revoke_oauth":true}` |
| 감사 로그 | 일반 허용 관리자는 서버가 본인 `owner_sub`를 강제(브라우저 값 무시). 최고 권한자는 전체 조회가 기본이고, 계정별 필터로 조회·정리 |

## 2. 검증

| 항목 | 결과 |
| --- | --- |
| 정적 보안·구문 검사 | 통과 |
| `eqmgmt-backup` tmpfs 백엔드 전체 | 382/382 통과(운영 앱·DB 미사용) |
| 전체 앱 HTTP 테스트(서버 `/dev/shm` 임시 복사본, 별도 실행) | `test_super_admin_policy` 9, `test_admin_accounts` 8, `test_access_log_separation` 4 → 25/25 통과 |

## 3. 배포 결과

- **코드 릴리스:** `0b255a6a940cea04e1b12ba8565ba6b0b752bd2c`. 9개 파일만 Scoped Commit했고 `origin/main`을 fast-forward(`3b7584a..0b255a6`)했다.
- **로컬 `main`:** 작업 트리에 다른 세션의 미커밋 변경(`app.py`, `utils/webmcp_routes.py`)이 있어 건드리지 않았다.
- **배포 절차:** `tools/deploy_ai_ux_release.py`로 `pause → git pull --ff-only → JS SHA-256 대조 → check-copy → activate`. 서버 이전 HEAD는 `5f5163b`, 사전 활성 작업은 0건이었다.
- **사본 기동 시험:** 통과. `McpEnabled` 마이그레이션을 사본에서 먼저 확인했다. 업무 테이블 18개, AI 테이블 21개, 감사·lifecycle 행을 보존했다.
- **활성화:** `2026-12-06 12:54:03 KST`, 웹 `PID 172799`, 워커 `active`

## 4. 라이브 비파괴 검증 (`2026-12-06 12:54 KST`)

| 항목 | 결과 |
| --- | --- |
| 서버 상태 | HEAD `0b255a6`, 추적 파일 변경 없음, 유지보수 `NORMAL`, 워커·보존 타이머 `active`, 시작 로그 Traceback 0건 |
| `users.McpEnabled` | `INTEGER NOT NULL DEFAULT 0`, 전체 9개 계정 모두 0(차단으로 시작) |
| 최고 권한 관리자 행 | `.env` 지정 계정과 LoginId 일치, `admin`, 활성 |
| 관리자 수 | 2명(최고 권한자 포함). 다른 관리자는 MCP 차단 상태이며 관리자 대상 작업이 막힘 |
| HTTP(비로그인) | `/login` 200. `/portal`, `/admin_center`, `/users_management`, `/admin/mcp/logs`, `/mcp/dashboard` → `/login` 302. 메뉴·사용자·감사 API 401. `/auth/mcp/authorize` 400, `GET /auth/mcp/token` 405 |
| `mcp_logs.js` | 200, 커밋 SHA-256 일치, 계정 필터 코드 포함 |
| 허브 감사 API 호환 | 내부 `GET /api/v1/audit/summary` 전체·`owner_sub` 조회 모두 200 |
| SQLite `integrity_check` | `equipment.db`, `assistant.sqlite3` 모두 `ok` |

**확인 한계:**
- 실제 관리자 계정으로 로그인해 관리자센터 카드·로그 화면·사용자 관리 버튼을 조작하지 않았다. 이 동작은 같은 코드로 격리 테스트에서 검증했다.
- 백채널 폐기·MCP 토글은 실제 계정 상태와 OAuth 토큰을 바꾸므로 운영에서 호출하지 않았다.

## 5. 운영 메모와 롤백

- 다른 관리자에게 MCP를 열려면 최고 권한자가 사용자 관리 화면에서 `MCP 허용`을 누른다.
- 이번 배포 이전에 만든 DB 백업에는 `McpEnabled` 컬럼이 없어, 복원 시 스키마 호환 검사에서 거부될 수 있다(미시험).
- **롤백:** `0b255a6`을 `git revert`한 뒤 같은 배포 절차로 복구한다. 추가된 컬럼은 남아도 이전 코드가 사용하지 않는다.
