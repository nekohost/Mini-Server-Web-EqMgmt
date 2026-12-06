---
artifact_id: REPORT-20261206-004
work_id: FEAT-20261206-MCP-POLISH
owner: Claude
status: deployed-and-verified (hub usage API pending)
approval: user-explicit-deployment-2026-12-06
---

# 비밀번호 변경 OAuth 선택 폐기·MCP 로그 화면 통일·월간 사용량 배포 보고서

## 1. 변경 내용

| 구분 | 내용 |
| --- | --- |
| 본인 비밀번호 변경 | 기본은 허브 브라우저 세션만 폐기(`revoke_oauth:false`). 마이페이지 체크박스 "연결된 AI 커넥터도 모두 해제 (탈취가 의심될 때)"를 선택하면 OAuth까지 폐기. 불리언이 아니면 400 |
| 그 밖의 폐기 지점 | 이메일 재설정, 관리자 초기화, 강등, 정지, MCP 차단, 삭제, 탈퇴는 `revoke_oauth:true` 유지 |
| MCP 로그 상위 메뉴 | 고정바 상위 메뉴를 `/admin_center`(관리자 센터)로 지정하고, 본문 중복 링크 제거 |
| MCP 로그 UI | 접근 로그·보안 감사 로그와 같은 `app-toolbar`/`app-toolbar-field`/`app-toolbar-control`, 다크 카드·표·dialog. `components.css`에 `.dark select { color-scheme: dark; }` 추가 |
| 월간 사용량 | `GET /api/admin/mcp/audit/usage` 중계(범위는 `audit_scope()`, `month`는 `YYYY-MM` fullmatch, 기본 KST 월). 사용량 월 선택(12개월), "이번 달 도구 호출" 카드, 최고 권한자 '전체' 선택 시 계정별 표. 허브 장애 시 "수집 불가" |

## 2. 검증

| 항목 | 결과 |
| --- | --- |
| 정적 보안·구문 검사 | 통과 |
| `eqmgmt-backup` tmpfs 백엔드 전체 | 384/384 통과(운영 앱·DB 미사용) |
| 전체 앱 HTTP 테스트(서버 `/dev/shm` 임시 복사본) | 26/26 통과(`database is locked` 로그 0건) |

## 3. 배포 결과

- **코드 릴리스:** `d80620cfba617deba3e5b495b72b4f668048a961`. 8개 파일만 Scoped Commit했고 `origin/main`을 fast-forward(`c9ff9bd..d80620c`)했다.
- **로컬 `main`:** 다른 세션의 미커밋 변경이 있어 건드리지 않았다.
- **배포 절차:** `tools/deploy_ai_ux_release.py`로 `pause → git pull --ff-only → JS SHA-256 대조 → check-copy → activate`. 서버 이전 HEAD는 `0b255a6`, 사전 활성 작업은 0건이었다.
- **사본 기동 시험:** 통과. 업무 테이블 18개, AI 테이블 21개, 감사·lifecycle 행을 보존했다. 실제 모델 호출과 운영 DB 변경은 없었다.
- **활성화:** `2026-12-06 13:27:39 KST`, 웹 `PID 176551`, 워커 `active`

## 4. 라이브 비파괴 검증 (`2026-12-06 13:28 KST`)

| 항목 | 결과 |
| --- | --- |
| 서버 상태 | HEAD `d80620c`, 추적 파일 변경 없음, 유지보수 `NORMAL`, 워커·보존 타이머 `active`, 시작 로그 Traceback 0건 |
| HTTP(비로그인) | `/login` 200. `/portal`, `/admin_center`, `/mypage`, `/admin/mcp/logs` → `/login` 302. 사용량·요약 API 401. `/auth/mcp/authorize` 400 |
| 제공 자산 | `mcp_logs.js` 커밋 SHA-256 일치(사용량 호출 포함), `components.css`에 다크 select 규칙 포함 |
| 템플릿 | `mcp_logs.html` 상위 메뉴 `/admin_center`, `mypage.html` AI 커넥터 체크박스 포함 |
| `users.McpEnabled` | 유지 |
| SQLite `integrity_check` | `equipment.db`, `assistant.sqlite3` 모두 `ok` |
| 허브 내부 API | `/api/v1/audit/summary` 200. **`/api/v1/audit/usage` 404 `{"error":"not_found"}`**: 운영 허브에 사용량 경로가 아직 없다 |

**확인 한계:**
- 실제 계정으로 로그인해 화면을 조작하지 않았다. 비밀번호 변경과 허브 폐기는 실제 자격과 세션을 바꾸므로 운영에서 호출하지 않았다.
- 허브에 사용량 API가 배포되기 전까지 MCP 로그 화면의 "이번 달 도구 호출" 카드는 "수집 불가 · 허브 오류 응답"으로 표시되고, 계정별 표는 숨겨진다. 다른 기능에는 영향이 없다.

## 5. 롤백

스키마 변경이 없다. `d80620c`를 `git revert`한 뒤 같은 배포 절차로 복구한다.
