"""[MINI-COMMENT: ASSISTANT.RESPONSE.CORRECTION]
[EN rev.4]
[Role] Defines bounded correction steps for completed responses missing a decision, answer, or misusing decided search tools.
[Dependencies] Server-owned per-job context and fixed system messages; no database, transport or model output parsing.
[Impact] Each phase is offered once across known message versions; only its pending instruction reaches the model, while durable controls and ordinary dialogue remain separate.
"""
import json


CORRECTIONS = {
    'search_plan': (
        'nekohost 관리 채널 서버의 응답 보정 단계입니다. 앞선 응답은 종료됐지만 필수 검색 판단 도구 호출이 없었습니다. '
        '이번 단계에는 plan_web_search만 정확히 한 번 호출하세요. 검색이 필요하면 needed=true와 공개 검색어/제공자를, '
        '필요하지 않거나 사용자가 검색을 금지했다면 needed=false를 사용하세요. '
        '추론이나 일반 답변만 보내고 끝내지 마세요. 앞선 단계에서는 검색이나 장비 작업이 실행되지 않았습니다. '
        '기존 질문과 지침, 비공개 정보 보호를 그대로 따르세요.'
    ),
    # 이미 검색 판단이나 횟수·가용성이 확정된 단계에서 재검색·재판단 도구를 부른 경우 일반/장비 도구를 유지한 채 1회만 바로잡는다.
    'search_decided': (
        'nekohost 관리 채널 서버의 단계 보정 안내입니다. 초기 검색 필요 여부 판단이나 허용된 웹 검색 횟수가 이미 확정되었습니다. '
        '제공되지 않은 도구나 허용 한도를 넘긴 검색을 다시 요청하지 마세요. '
        '현재 도구 목록에 허용된 작업 도구가 있고 꼭 필요한 경우에만 그 도구를 사용하고, '
        '그렇지 않으면 이미 확보한 대화·검색 출처와 확인 한계를 바탕으로 사용자에게 바로 최종 답변을 작성하세요.'
    ),
    'answer': (
        'nekohost 관리 채널 서버의 답변 보정 단계입니다. 앞선 응답이 종료됐지만 내용 누락 또는 출력 길이 제한으로 답변을 완결하지 못했습니다. '
        '이번 단계에는 새 도구가 없습니다. 이미 제공된 대화와 실제 도구 결과/출처로 사용자에게 답변하세요. '
        '사용자가 요청한 언어와 형식을 지키고 번역문·코드·SQL 등 요청한 결과물을 빠짐없이 제공하세요. 비교표는 필요한 경우에만 사용하세요. '
        '추론만 보내고 끝내지 마세요. 자료가 부족하거나 실행하지 못한 작업은 그 한계를 명확히 알리세요. '
        '이미 처리한 검색이나 장비 작업을 다시 실행하거나 확인 전 변경을 완료했다고 말하지 마세요.'
    ),
}

# 진행 중인 작업도 보정을 한 번만 받도록 기존 두 버전의 저장 문구를 계속 식별한다.
_ANSWER_V2 = (
    'nekohost 관리 채널 서버의 답변 보정 단계입니다. 앞선 응답이 종료됐지만 내용 누락 또는 출력 길이 제한으로 답변을 완결하지 못했습니다. '
    '이번 단계에는 새 도구가 없습니다. 이미 제공된 대화와 실제 도구 결과/출처로 사용자에게 답변하세요. '
    '추가 계획이나 긴 출처 목록을 반복하지 말고 핵심 비교표와 결론을 간결하고 완결된 최종 답변으로 제공하세요. '
    '추론만 보내고 끝내지 마세요. 자료가 부족하거나 실행하지 못한 작업은 그 한계를 명확히 알리세요. '
    '이미 처리한 검색이나 장비 작업을 다시 실행하거나 확인 전 변경을 완료했다고 말하지 마세요.'
)

_ANSWER_V1 = (
    'nekohost 관리 채널 서버의 답변 보정 단계입니다. 앞선 응답은 종료됐지만 사용자에게 보여 줄 답변 내용이 비어 있었습니다. '
    '이번 단계에는 새 도구가 없습니다. 이미 제공된 대화와 실제 도구 결과/출처로 사용자에게 답변하세요. '
    '추론만 보내고 끝내지 말고 최종 답변 내용을 제공하세요. 자료가 부족하거나 실행하지 못한 작업은 그 한계를 명확히 알리세요. '
    '이미 처리한 검색이나 장비 작업을 다시 실행하거나 확인 전 변경을 완료했다고 말하지 마세요.'
)


def _message_phase(message):
    """[Role] Recognizes exact current/previous server messages. [Dependencies] Fixed literals. [Impact] Text edits cannot reset a durable one-correction limit."""
    for phase, content in CORRECTIONS.items():
        if message == {'role': 'system', 'content': content}:
            return phase
    return 'answer' if any(message == {'role': 'system', 'content': text} for text in (_ANSWER_V1, _ANSWER_V2)) else None


def _context(job):
    """[Role] Reads only the durable server context. [Dependencies] A job mapping. [Impact] Malformed state fails closed instead of inventing a phase."""
    value = json.loads(job.get('context') or '[]')
    if not isinstance(value, list):
        raise ValueError('invalid correction context')
    return value


def model_context(context):
    """[MINI-COMMENT: ASSISTANT.RESPONSE.CORRECTION.PROJECTION]
    [EN rev.1]
    [Role] Projects dialogue without durable correction controls for the upstream model.
    [Dependencies] Exact current/previous server-message recognition; callers pin the pending instruction in their primary system message.
    [Impact] Completed phases cannot keep commanding later steps, multiple system roles are avoided, and stored one-correction limits remain intact.
    """
    if not isinstance(context, list):
        raise ValueError('invalid correction context')
    return [message for message in context if _message_phase(message) is None]


def correction_phase(job):
    """[MINI-COMMENT: ASSISTANT.RESPONSE.CORRECTION.PHASE]
    [EN rev.2]
    [Role] Recognizes a pending correction only at the exact server system message ending this job's context.
    [Dependencies] Chat purpose, a completed prior step and exact known-version message equality.
    [Impact] Copied user text, reasoning, completed corrections and probe jobs cannot change tool admission.
    """
    if job.get('purpose', 'chat') != 'chat' or type(job.get('steps')) is not int or job['steps'] < 1:
        return None
    context = _context(job)
    return _message_phase(context[-1]) if context else None


def correction_context(job, phase):
    """[MINI-COMMENT: ASSISTANT.RESPONSE.CORRECTION.CONTEXT]
    [EN rev.2]
    [Role] Offers one fixed corrective instruction per phase without copying failed model prose into instructions.
    [Dependencies] The current job's existing context, rebuilt from user/assistant rows for every new turn.
    [Impact] The durable marker caps repeats across worker restarts/message upgrades; Store retains total step, lease, reservation, cancellation and lifecycle limits.
    """
    if phase not in CORRECTIONS:
        raise ValueError('invalid correction phase')
    if job.get('purpose', 'chat') != 'chat':
        return None
    context = _context(job)
    message = {'role': 'system', 'content': CORRECTIONS[phase]}
    return None if any(_message_phase(m) == phase for m in context) else [*context, message]
