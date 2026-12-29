"""서버가 명시한 적재 상태만 신뢰한다. 목록에 있다는 사실과 적재 여부를 분리한다."""
import json


FRESH_SECONDS = 60


def loaded_models(items, get_properties):
    """공급자별 모델명에 의존하지 않고 같은 조회에서 확인된 ID만 반환한다."""
    loaded = set()
    for item in items:
        state = item.get('status', item.get('state'))
        if isinstance(state, dict):
            state = state.get('value')
        if isinstance(state, str):
            state = state.lower()
        flag = item.get('loaded')
        if (state in ('loaded', 'serving', 'running') and flag is not False) or (state is None and flag is True):
            loaded.add(item['id'])
    # 일부 단일 모델 엔진은 목록과 별도로 현재 모델의 별칭을 제공한다.
    # 일반 OpenAI 호환 서비스에는 이 부가 요청을 보내지 않는다.
    if len(items) == 1:
        item = items[0]
        if (item.get('owned_by') in ('p36.c', 'llamacpp', 'llama.cpp')
                and not any(k in item for k in ('status', 'state', 'loaded'))):
            try:
                props = get_properties()
                if (isinstance(props, dict) and props.get('model_alias') == item['id']
                        and not props.get('is_sleeping') and props.get('total_slots', 0) > 0):
                    loaded.add(item['id'])
            except Exception:
                # 상태 확인 실패는 정상적으로 받은 제공 목록을 무효화하지 않는다.
                pass
    return loaded


def record(db, pid, revision, observed, loaded):
    """활성 연결과 시험 중인 후보의 캐시를 분리하고 끝난 버전의 상태만 정리한다."""
    db.execute('''INSERT INTO ai_provider_activity(provider,revision,observed,loaded) VALUES(?,?,?,?)
        ON CONFLICT(provider,revision) DO UPDATE SET observed=excluded.observed,loaded=excluded.loaded''',
        (pid, revision, observed, json.dumps(sorted(loaded), ensure_ascii=False)))
    db.execute('''DELETE FROM ai_provider_activity WHERE provider=? AND revision NOT IN (
        SELECT revision FROM ai_providers WHERE id=? UNION SELECT revision FROM ai_provider_candidates WHERE provider=?)''',
        (pid, pid, pid))


def observations(db, now):
    """주소 변경, 신뢰 철회, 최신 목록 오류 또는 유효시간 만료 시 이전 초록불을 버린다."""
    rows = db.execute('''SELECT a.* FROM ai_provider_activity a
        JOIN ai_providers p ON p.id=a.provider AND p.revision=a.revision
        JOIN ai_provider_trust t ON t.provider=a.provider AND t.revision=a.revision
        WHERE p.enabled=1 AND p.retired=0 AND p.last_error IS NULL AND t.revoked IS NULL
        AND a.observed>? AND a.observed<=?''', (now - FRESH_SECONDS, now))
    return {r['provider']: (set(json.loads(r['loaded'])), r['observed'] + FRESH_SECONDS - now)
            for r in rows}


def rank(available, serving, online, preferred_provider, preferred_model):
    # 동률이면 SQL에서 정한 프로바이더 및 모델의 공개 순서를 유지한다.
    return (not available, not serving, not online, not preferred_provider, not preferred_model)
