# 미구현 로드맵(Unimplemented Roadmap) 관리 문서

2026-12-29 기준으로 제안 037의 개발 작업은 종결했으며 활성 대기열에서 제외한다.

## 제안 037의 상태

일반 사용자용 변경 도구는 2026-11-13에 로컬 구현과 격리 검증을 마치고 보관했다. 운영에서는 조회 도구 2개와 사용자가 직접 제출하는 등록 폼을 유지한다. 확장판 배포와 외부 AI 실사용 검증은 진행하지 않았다. [제안 037 범위와 검증 기록](Tasks/2026/12/29/001_WebMCP_Scope_Record.md)

## 별도로 관리하는 제안과 보류 항목

[미구현 제안](UNIMPLEMENTED_PROPOSALS.md)에서 006·009·012의 보류 권장과 048·049의 검토 단계를 관리한다. [제안 048·049 검토 기록](Plans/2026/12/29/001_Service_Proposals_Status.md)

AI-TECHDEBT-001은 [11월 4일 정적검사 D07](Reports/2026/11/04/003_User_AI_Assistant_Static_Inspection_Report.md)에서 지적한 기존 시험·보조 함수의 주석 정비 건이다. 보류 상태를 유지하고 신규 기능 수에서 제외한다.

완료된 기능과 근거는 [개발 로드맵](ROADMAP.md), [제안](PROPOSALS.md), [기능 명세](FEATURES.md)에 보존한다.

## AI-SEARCH-GOOGLE-KEYLESS-20261105 — Google 직접 일반 검색

Google의 서버 보안 확인/사용 가능한 연결 수단 부재로 API 없는 일반 검색 활성은 미완료다. 일반 HTTP·표준 Chromium·Hermes 구현을 확인했으며 기존 Yahoo/GitHub 동작과 구분한다. 정상 연결 경로 확보와 실제 검색·지속성 검증 뒤 완료 처리한다. Google 뉴스나 타 엔진 결과를 Google 일반 검색으로 표기하지 않는다. [검증020](Reports/2026/11/05/020_AI_Automatic_Search_Providers_Report.md).
