"""[MINI-COMMENT: ASSISTANT.PROVIDERS.REDESIGN.TESTS]
[EN rev.1]
[Role] Verifies the AI connection redesign contracts: immediate display saves, pending route changes that keep a
rename through cutover, pending-change cancellation, served-only user choices and the stored-record archive.
[Dependencies] Established source-derived Flask fixture, loopback TLS fake model servers and the real worker path.
[Impact] No real provider, production database or credential is used.
"""
import os
import unittest

from assistant_fixture_tests import AssistantTests
from assistant_provider_fixture_tests import ProviderTests, admin_post, fake_provider, queue_candidate
from utils.ai_assistant.policy import AssistantError, SYSTEM, PLANNING_INSTRUCTIONS, canonical
from utils.ai_assistant.providers import LEGACY_GROUP
from utils.ai_assistant.recovery import correction_context, correction_phase, model_context
from utils.ai_assistant.serving import loaded_models


@unittest.skipUnless(os.name == 'posix', 'Linux-only isolated behavior fixtures')
class ConnectionRedesignTests(unittest.TestCase):
    setUp = AssistantTests.setUp
    connect = AssistantTests.connect
    login = AssistantTests.login
    conversation = AssistantTests.conversation
    submit = AssistantTests.submit
    claim = AssistantTests.claim
    finish = AssistantTests.finish
    registry = ProviderTests.registry
    add_model = ProviderTests.add_model
    choose = ProviderTests.choose
    run_one = ProviderTests.run_one

    def provider_row(self, pid):
        """[Role] Reads the stored active row and pending revision for one synthetic connection."""
        with self.store.db() as db:
            row = dict(db.execute('SELECT name,revision,enabled,retired,sort_order FROM ai_providers WHERE id=?', (pid,)).fetchone())
            pending = db.execute('SELECT revision FROM ai_provider_candidates WHERE provider=?', (pid,)).fetchone()
        row['pending'] = pending[0] if pending else None
        return row

    def admin_view(self, pid):
        """[Role] Returns one connection from the real admin list API."""
        return next(p for p in self.client.get('/api/admin/ai/providers').get_json()['providers'] if p['id'] == pid)

    def test_display_save_applies_immediately_and_reaches_user_choices(self):
        """A rename needs no new revision or probe and is visible in the next user model list."""
        with fake_provider(self) as peer:
            pid, mid, _ = self.add_model(peer, tools=False)
            self.login(1)
            before = self.provider_row(pid)
            value = admin_post(self, '/api/admin/ai/providers/' + pid + '/display',
                               {'name': 'Renamed GPU', 'sort_order': 3, 'manual': False, 'revision': before['revision']})
            self.assertEqual(value['applied'], 'immediate')
            after = self.provider_row(pid)
            self.assertEqual((after['name'], after['revision'], after['pending'], after['sort_order']), ('Renamed GPU', before['revision'], None, 3))
            self.assertEqual(next(m for m in self.registry.choices()['models'] if m['id'] == mid)['provider'], 'Renamed GPU')
            # Optimistic revision and strict field list are kept.
            admin_post(self, '/api/admin/ai/providers/' + pid + '/display', {'name': 'Late', 'sort_order': 0, 'manual': False, 'revision': before['revision'] + 1}, 409)
            admin_post(self, '/api/admin/ai/providers/' + pid + '/display', {'name': 'X', 'sort_order': 0, 'manual': False, 'revision': before['revision'], 'base_url': peer.base_url}, 400)

    def test_route_save_without_route_change_is_immediate(self):
        """The ordinary save endpoint no longer turns a name-only change into a pending revision."""
        with fake_provider(self) as peer:
            pid, _, _ = self.add_model(peer, tools=False)
            self.login(1)
            before = self.provider_row(pid)
            value = admin_post(self, '/api/admin/ai/providers/' + pid, dict(
                name='Same route new name', base_url=peer.base_url, adapter='openai', resource_group=LEGACY_GROUP,
                enabled=True, manual=True, sort_order=0, revision=before['revision']))
            self.assertEqual(value['applied'], 'immediate')
            after = self.provider_row(pid)
            self.assertEqual((after['name'], after['revision'], after['pending']), ('Same route new name', before['revision'], None))

    def test_route_change_is_pending_keeps_rename_through_cutover(self):
        """An address change waits for probes; a rename made meanwhile survives the automatic cutover."""
        with fake_provider(self) as peer:
            pid, mid, _ = self.add_model(peer, tools=False)
            self.login(1)
            with fake_provider(self, models=[{'id': 'fixture-chat'}], address='192.168.0.52') as moved:
                value = admin_post(self, '/api/admin/ai/providers/' + pid, dict(
                    name='Moving GPU', base_url=moved.base_url, adapter='openai', resource_group=LEGACY_GROUP, enabled=True,
                    manual=True, sort_order=0, revision=1, trust_mode='private', ca_pem=moved.ca_pem))
                self.assertEqual(value['applied'], 'pending_change')
                row = self.provider_row(pid)
                self.assertEqual((row['revision'], row['pending'], row['name']), (1, 2, 'Moving GPU'))
                view = self.admin_view(pid)
                self.assertIn('base_url', view['candidate']['changes'])
                self.assertIn('api_key', view['candidate']['changes'])
                self.assertEqual([(m['id'], m['passed']) for m in view['candidate']['required']], [(mid, 0)])
                admin_post(self, '/api/admin/ai/providers/' + pid + '/display', {'name': 'Renamed while pending', 'sort_order': 0, 'manual': True, 'revision': 1})
                admin_post(self, '/api/admin/ai/providers/' + pid + '/discover', {'candidate_revision': 2})
                jid = queue_candidate(self, pid, mid, 2, tools=False)
                job = self.claim()
                self.assertEqual(job['id'], jid)
                self.run_one(job)
                row = self.provider_row(pid)
                self.assertEqual((row['revision'], row['pending'], row['name']), (2, None, 'Renamed while pending'))

    def test_cancel_pending_keeps_active_connection(self):
        """Cancelling discards only the pending revision; a never-activated connection is retired instead."""
        with fake_provider(self) as peer:
            pid, mid, _ = self.add_model(peer, tools=False)
            self.login(1)
            with fake_provider(self, address='192.168.0.53') as moved:
                admin_post(self, '/api/admin/ai/providers/' + pid, dict(
                    name='Fixture', base_url=moved.base_url, adapter='openai', resource_group=LEGACY_GROUP, enabled=True,
                    manual=True, sort_order=0, revision=1, trust_mode='private', ca_pem=moved.ca_pem))
                admin_post(self, '/api/admin/ai/providers/' + pid + '/pending/cancel', {'revision': 3}, 409)
                admin_post(self, '/api/admin/ai/providers/' + pid + '/pending/cancel', {'revision': 2})
                row = self.provider_row(pid)
                self.assertEqual((row['revision'], row['pending'], row['enabled'], row['retired']), (1, None, 1, 0))
                self.assertTrue(next(m for m in self.registry.choices()['models'] if m['id'] == mid)['available'])
                created = admin_post(self, '/api/admin/ai/providers', dict(
                    name='Never applied', base_url=moved.base_url, adapter='openai', resource_group=LEGACY_GROUP, enabled=True,
                    manual=False, revision=0, trust_mode='private', ca_pem=moved.ca_pem), 201)
                self.assertEqual(created['applied'], 'pending_change')
                admin_post(self, '/api/admin/ai/providers/' + created['id'] + '/pending/cancel', {'revision': 1})
                self.assertEqual(self.provider_row(created['id'])['retired'], 1)

    def test_absent_model_leaves_user_choices_and_appears_in_archive(self):
        """A stored model the connection no longer serves is not offered; the archive shows it and it returns when served."""
        with fake_provider(self, models=[{'id': 'fixture-chat'}]) as peer:
            pid, mid, key = self.add_model(peer, tools=False)
            self.login(1)
            peer.models = [{'id': 'other-chat'}]
            self.registry.discover(pid, True)
            self.assertNotIn(mid, [m['id'] for m in self.registry.choices()['models']])
            view = self.admin_view(pid)
            self.assertNotIn(mid, [m['id'] for m in view['models']])
            self.assertEqual(view['archived_count'], 1)
            response = self.client.get('/api/admin/ai/models/archive?provider=' + pid)
            self.assertEqual(response.status_code, 200)
            archive = response.get_json()
            self.assertEqual([(m['id'], m['published']) for m in archive['models']], [(mid, 1)])
            text = canonical(archive)
            for secret in (key, 'fernet:', peer.base_url, 'credential', 'base_url'):
                self.assertNotIn(secret, text)
            self.assertEqual(self.client.get('/admin/ai/models/archive').status_code, 200)
            peer.models = [{'id': 'fixture-chat'}]
            self.registry.discover(pid, True)
            self.assertTrue(next(m for m in self.registry.choices()['models'] if m['id'] == mid)['available'])
            self.assertEqual(self.admin_view(pid)['archived_count'], 1)  # 'other-chat' is now the absent record

    def test_new_connection_keeps_display_fields_and_stale_unpublish_is_rejected(self):
        """Review fixes: a new connection stores manual/order on its own row; an archive unpublish with a stale
        profile revision cannot overwrite newer model settings."""
        with fake_provider(self) as peer:
            pid, mid, _ = self.add_model(peer, tools=False)
            self.login(1)
            with fake_provider(self, address='192.168.0.54') as other:
                created = admin_post(self, '/api/admin/ai/providers', dict(
                    name='Ordered new', base_url=other.base_url, adapter='openai', resource_group=LEGACY_GROUP, enabled=True,
                    manual=True, sort_order=7, revision=0, trust_mode='private', ca_pem=other.ca_pem), 201)
                view = self.admin_view(created['id'])
                self.assertEqual((view['manual'], view['sort_order']), (1, 7))
            with self.store.db() as db:
                current = db.execute('SELECT profile_revision FROM ai_provider_models WHERE id=?', (mid,)).fetchone()[0]
            stale = dict(id=mid, label='Fixture model', published=False, sort_order=0, context_tokens=65536, revision=1, profile_revision=current + 1)
            admin_post(self, '/api/admin/ai/providers/' + pid + '/models', stale, 409)
            admin_post(self, '/api/admin/ai/providers/' + pid + '/models', {**stale, 'profile_revision': current})

    def test_live_rank_defaults_refresh_removal_and_stale_observations(self):
        """같은 모델 이름이어도 연결별로 현재 적재된 모델과 선호도를 구분한다."""
        with fake_provider(self) as left, fake_provider(self, address='192.168.0.52') as right:
            a, x, _ = self.add_model(left, manual=False, tools=False)
            b, y, _ = self.add_model(right, manual=False, tools=False)
            self.login(1)
            url = '/api/admin/ai/providers/default'
            with self.store.db(True) as db:
                db.execute('UPDATE ai_provider_settings SET default_model=?', (x,))
            for peer in (left, right):
                peer.models = [{'id':'fixture-chat','status':{'value':'loaded'}}]
            for pid in (a,b):
                self.registry.discover(pid, force=True)
            self.assertEqual(self.registry.choices()['default_model'], x)
            admin_post(self, url, dict(provider_id=b, previous=None, revision=1))
            self.assertEqual(self.registry.admin_list()['default_provider'], b)
            self.assertEqual(self.registry.admin_list()['default_model'], x)
            self.assertEqual(self.registry.choices()['default_model'], y)
            admin_post(self, url, dict(provider_id=a, previous=None, revision=1), 409)
            admin_post(self, url, dict(provider_id=a, previous=b, revision=2), 409)
            admin_post(self, url, dict(provider_id='bad', previous=b, revision=1), 404)
            right.models = [{'id':'fixture-chat','status':{'value':'unloaded'}},{'id':'new-item','loaded':True}]
            self.registry.discover(b, force=True)
            result = self.client.get('/api/ai/models').get_json()
            self.assertEqual(result['default_model'], x)
            self.assertEqual([m['id'] for m in result['models'] if m['serving']], [x])
            self.assertEqual(result['models'][0]['id'], x)
            self.assertTrue(next(m['online'] for m in result['models'] if m['id']==y))
            self.assertNotIn('base_url',canonical(result))
            self.assertNotIn('192.168.',canonical(result))
            with self.store.db(True) as db:
                db.execute('UPDATE ai_provider_activity SET observed=observed-120 WHERE provider=?',(a,))
            self.assertEqual(self.registry.choices()['default_model'], y)
            right.models = [{'id':'new-item','status':'loaded'}]
            self.registry.discover(b, force=True)
            self.assertNotIn(y,[m['id'] for m in self.registry.choices()['models']])
            self.assertFalse(any(m['serving'] for m in self.registry.choices()['models']))
            admin_post(self, url, dict(provider_id=None, previous=b, revision=None))
            self.assertIsNone(self.registry.admin_list()['default_provider'])
            self.assertEqual(self.registry.choices()['default_model'], x)

    def test_only_authoritative_activity_and_matching_pinned_props(self):
        with fake_provider(self) as peer:
            pid, mid, _ = self.add_model(peer, manual=False, tools=False)
            peer.models = [{'id':'fixture-chat','owned_by':'p36.c'}]
            def model():
                self.registry.discover(pid, force=True)
                return next(m for m in self.registry.choices()['models'] if m['id']==mid)
            for alias, sleeping, expected in [('wrong',False,False),('fixture-chat',True,False),('fixture-chat',False,True)]:
                peer.props = dict(model_alias=alias, total_slots=1, is_sleeping=sleeping, model_path='private')
                choice = model()
                self.assertEqual(choice['serving'],expected)
                self.assertNotIn('private',canonical(choice))
                self.assertEqual([c['path'] for c in peer.calls[-2:]],['/v1/models','/props'])
            peer.models = [{'id':'fixture-chat'}]
            choice = model()
            self.assertTrue(choice['online'])
            self.assertFalse(choice['serving'])
            self.assertEqual(peer.calls[-1]['path'],'/v1/models')
            peer.models[0]['status'] = 'loaded'
            self.assertTrue(model()['serving'])
            with self.store.db(True) as db:
                db.execute('UPDATE ai_provider_activity SET revision=revision+1 WHERE provider=?',(pid,))
            self.assertFalse(next(m['serving'] for m in self.registry.choices()['models'] if m['id']==mid))
            peer.reject=True
            with self.assertRaises(AssistantError):
                self.registry.discover(pid, force=True)
            choice = next(m for m in self.registry.choices()['models'] if m['id']==mid)
            self.assertFalse(choice['online'] or choice['serving'] or choice['available'])

    def test_promoted_revision_reuses_recent_status_without_a_second_request(self):
        with fake_provider(self, models=[{'id':'fixture-chat','status':{'value':'loaded'}}]) as peer:
            pid, mid, _ = self.add_model(peer, manual=False, tools=False)
            self.registry.discover(pid)
            self.assertEqual([call['method'] for call in peer.calls],['GET','POST'])
            result = self.registry.choices()
            self.assertEqual(result['default_model'],mid)
            self.assertTrue(result['models'][0]['serving'])
            with self.store.db(True) as db:
                db.execute('UPDATE ai_provider_activity SET observed=observed-65 WHERE provider=?',(pid,))
                db.execute('UPDATE ai_providers SET last_checked=last_checked-65 WHERE id=?',(pid,))
            peer.models = [{'id':'fixture-chat','status':'unloaded'}]
            self.registry.discover(pid)
            self.assertEqual([call['method'] for call in peer.calls],['GET','POST','GET'])
            self.assertFalse(next(m for m in self.registry.choices()['models'] if m['id']==mid)['serving'])

    def test_general_help_and_execution_boundaries(self):
        for text in ('번역','코딩','SQL 쿼리 작성','임의 SQL·코드·셸 실행','사용자가 화면의 확인 버튼','사용자 ID·역할·권한은 서버가 결정','비신뢰','검색 결과','비밀번호·API 키'):
            self.assertIn(text, SYSTEM)
        for text in ('코드/SQL 작성','needed=false','needed=true'):
            self.assertIn(text,PLANNING_INSTRUCTIONS)
        self.assertNotIn('임의 SQL·코드·셸·외부 URL·파일 접근', SYSTEM)
        self.assertEqual(loaded_models([{'id':'a','status':'loading'},{'id':'b','loaded':True},
                                        {'id':'c','status':{'value':'unloaded'}},{'id':'d','state':'serving'}],
                                       lambda: self.fail('unneeded props')), {'b','d'})

    def test_chat_only_sql_request_and_answer_repair_keep_requested_format(self):
        """워커에 실제로 구성되는 지시와 도구 권한 및 답변 누락 복구를 검증한다."""
        _, mid, _ = self.add_model(verified=True, tools=False)
        cid = self.conversation()
        self.assertEqual(self.choose(cid, mid).status_code, 200)
        prompt = 'SQLite에서 orders 테이블의 행 수를 읽는 SQL만 작성해 주세요.'
        self.submit(cid, content=prompt, level='default')
        job = self.claim()
        self.assertEqual(job['tools'], [])
        self.assertIn('SQL 작성은 직접 답하세요', job['messages'][0]['content'])
        self.assertIn(prompt, job['messages'][-1]['content'])
        self.assertEqual(self.finish(job, content='', reasoning='검토 중')['response_correction'], 'answer')
        repair = self.claim()
        self.assertEqual(repair['tools'], [])
        text = repair['messages'][0]['content']
        self.assertIn('요청한 언어와 형식', text)
        self.assertNotIn('핵심 비교표와 결론', text)
        self.assertEqual(self.finish(repair, content='SELECT COUNT(*) FROM orders;')['state'], 'done')

    def test_old_answer_marker_cannot_repeat_or_leak_into_next_prompt(self):
        prior = ('nekohost 관리 채널 서버의 답변 보정 단계입니다. 앞선 응답이 종료됐지만 내용 누락 또는 출력 길이 제한으로 답변을 완결하지 못했습니다. '
                 '이번 단계에는 새 도구가 없습니다. 이미 제공된 대화와 실제 도구 결과/출처로 사용자에게 답변하세요. '
                 '추가 계획이나 긴 출처 목록을 반복하지 말고 핵심 비교표와 결론을 간결하고 완결된 최종 답변으로 제공하세요. '
                 '추론만 보내고 끝내지 마세요. 자료가 부족하거나 실행하지 못한 작업은 그 한계를 명확히 알리세요. '
                 '이미 처리한 검색이나 장비 작업을 다시 실행하거나 확인 전 변경을 완료했다고 말하지 마세요.')
        rows = [{'role':'user','content':'번역해 주세요.'}, {'role':'system','content':prior}]
        job = {'steps':1, 'context':canonical(rows)}
        self.assertEqual(correction_phase(job),'answer')
        self.assertIsNone(correction_context(job,'answer'))
        self.assertEqual(model_context(rows),rows[:1])

    def test_archive_and_new_mutations_require_admin(self):
        """Ordinary sessions cannot read the archive or use the new mutation routes."""
        self.assertEqual(self.client.get('/api/admin/ai/models/archive').status_code, 403)
        self.assertEqual(self.client.get('/admin/ai/models/archive').status_code, 403)
        admin_post(self, '/api/admin/ai/providers/default', dict(provider_id=None, previous=None, revision=None), 403)
        pid = '0' * 31 + '1'
        for path in ('/display', '/pending/cancel'):
            self.assertEqual(self.client.post('/api/admin/ai/providers/' + pid + path, json={}, headers=self.headers).status_code, 403)
