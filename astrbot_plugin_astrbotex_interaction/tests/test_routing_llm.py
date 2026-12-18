import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest

from astrbot_plugin_astrbotex_interaction.upper_models import ModelError, UpperModels
from astrbot_plugin_astrbotex_interaction.upper_settings import SettingsRepository, UpperSettingsError
from astrbot_plugin_astrbotex_interaction.tests.test_upper_models import FakeHost, emit, snapshot
from astrbot_plugin_astrbotex_interaction.tests.test_upper_settings import FakeConfig


class MockEndpoint:
    def __init__(self):
        self.calls=[]
        self.payload={"speech_only":0.9,"action_only":0.05,"speech_and_action":0.05}
        self.status=200
        self.response=None
    def __enter__(self):
        owner=self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.calls.append((self.path, self.headers.get('Authorization'),
                    json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                body=owner.response if owner.response is not None else {"choices":[{
                    "finish_reason":"stop","message":{"role":"assistant","content":json.dumps(owner.payload)}}]}
                self.send_response(owner.status)
                self.send_header('Content-Type','application/json')
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())
            def log_message(self,*args):pass
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.url=f'http://127.0.0.1:{self.server.server_port}/v1'
        return self
    def __exit__(self,*args):
        self.server.shutdown();self.server.server_close();self.thread.join()


class RoutingSettingsTests(unittest.TestCase):
    def test_key_is_write_only_and_rotation_changes_revision(self):
        config=FakeConfig();repo=SettingsRepository(config)
        first=repo.load()
        saved=repo.save({'routing_backend':'openai','routing_url':'http://localhost:8000/v1',
            'routing_model':'local/model','routing_api_key':'secret-for-tests'},first.revision)
        self.assertNotIn('secret-for-tests',repr(saved))
        self.assertTrue(repo.key_configured())
        self.assertEqual(repo.freeze_routing(saved)['api_key'],'secret-for-tests')
        unchanged=repo.save({'routing_api_key':''},saved.revision)
        self.assertEqual(unchanged.revision,saved.revision)
        rotated=repo.save({'routing_api_key':'rotated-for-tests'},unchanged.revision)
        self.assertGreater(rotated.revision,unchanged.revision)
        with self.assertRaises(UpperSettingsError):repo.freeze_routing(saved)
        cleared=repo.save({'routing_api_key_clear':True},rotated.revision)
        self.assertFalse(repo.key_configured())
        self.assertNotIn('api_key',cleared.settings)

    def test_rejects_credentials_and_invalid_endpoint(self):
        repo=SettingsRepository(FakeConfig())
        for value in ('ftp://example.com','https://user:password@example.com/v1',
                      'https://example.com/v1?key=secret','http://[bad','https://x/#fragment'):
            with self.subTest(value=value),self.assertRaises(UpperSettingsError):
                repo.save({'routing_url':value},repo.revision)

    def test_probe_and_save_reject_the_same_invalid_key_patches(self):
        repo = SettingsRepository(FakeConfig({'routing_api_key': 'saved-key'}))
        before = repo.load()
        for patch in ({'routing_api_key_clear': True, 'routing_api_key': 'new-key'},
                      {'routing_api_key_clear': 1}, {'routing_api_key': None},
                      {'routing_api_key': False}, {'routing_api_key': 'invalid\nkey'}):
            for operation in (lambda: repo.freeze_routing(before, patch=patch),
                              lambda: repo.save(patch, before.revision)):
                with self.subTest(patch=patch), self.assertRaises(UpperSettingsError):
                    operation()
            self.assertEqual(repo.freeze_routing()['api_key'], 'saved-key')
            self.assertEqual(repo.revision, before.revision)

    def test_failed_save_restores_key(self):
        config=FakeConfig({'routing_api_key':'old-secret'})
        repo=SettingsRepository(config);before=repo.load();config.fail_next=True
        with self.assertRaises(UpperSettingsError):repo.save({'routing_api_key':'new-secret'},before.revision)
        self.assertEqual(repo.freeze_routing()['api_key'],'old-secret')


class IndependentRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_three_routes_and_only_brain_generates_reply(self):
        with MockEndpoint() as endpoint:
            for route in ('speech_only','action_only','speech_and_action'):
                endpoint.payload={k:float(k==route) for k in ('speech_only','action_only','speech_and_action')}
                host=FakeHost([emit(public_text='这是大脑按任务写的回复。',segments=[],send_count=0)])
                models=UpperModels(host)
                turn=models.for_turn(origin='room-one',history=(('user','上一步'),),routing_config={
                    'backend':'openai','url':endpoint.url,'model':'router-model','api_key':'test-private-key'})
                result=await turn.classify('下一步',snapshot())
                self.assertEqual(result.route,route)
                self.assertEqual(host.calls,[])
                if route=='speech_only':
                    generated=await turn.generate('下一步',route,snapshot())
                    self.assertEqual(generated.result.public_text,'这是大脑按任务写的回复。')
                    self.assertEqual(host.calls[0]['chat_provider_id'],'prov-1')
                path,key,body=endpoint.calls[-1]
                self.assertEqual(path,'/v1/chat/completions')
                self.assertEqual(key,'Bearer test-private-key')
                self.assertEqual(body['model'],'router-model')
                self.assertFalse(body['stream'])
                self.assertNotIn('tools',body)
                self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
                request = body["messages"][1]["content"]
                self.assertNotIn("submit_route_probabilities", request)
                self.assertEqual(body["response_format"], {"type": "json_object"})
                self.assertEqual(json.loads(request.split("\n", 1)[1]), {
                    "history": [["user", "上一步"]], "current_input": "下一步",
                })

    async def test_invalid_probabilities_never_reach_brain(self):
        with MockEndpoint() as endpoint:
            endpoint.payload={'speech_only':True,'action_only':0,'speech_and_action':0}
            host=FakeHost([]);models=UpperModels(host)
            with self.assertRaises(ModelError):
                await models.classify('x',snapshot(),routing_config={'backend':'openai','url':endpoint.url,'model':'test'})
            self.assertEqual(host.calls,[])

    async def test_http_error_is_redacted_and_not_retried(self):
        with MockEndpoint() as endpoint:
            endpoint.status=401;endpoint.response={'error':'sensitive-private-key'}
            with self.assertRaises(ValueError) as raised:
                await UpperModels(FakeHost([])).classify('x',snapshot(),routing_config={
                    'backend':'openai','url':endpoint.url,'model':'test','api_key':'sensitive-private-key'})
            self.assertNotIn('sensitive-private-key',str(raised.exception))
            self.assertEqual(len(endpoint.calls),1)

    async def test_default_keeps_original_host_interface(self):
        from astrbot_plugin_astrbotex_interaction.tests.test_upper_models import probabilities
        host=FakeHost([probabilities(.9,.05,.05)])
        result=await UpperModels(host).for_turn(routing_config={'backend':'host'}).classify('hi',snapshot())
        self.assertEqual(result.route,'speech_only')
        self.assertEqual(host.calls[0]['chat_provider_id'],'prov-1')

    async def test_speed_probe_uses_draft_without_saving_or_leaking_key(self):
        from astrbot_plugin_astrbotex_interaction.upper_api import UpperApi, UpperApiDependencies
        with MockEndpoint() as endpoint:
            repo=SettingsRepository(FakeConfig({'routing_api_key':'saved-private-key'}))
            before=repo.load()
            payload={'expected_revision':before.revision,'settings':{'routing_backend':'openai',
                'routing_url':endpoint.url,'routing_model':'draft-model'}}
            async def request_json(**kwargs):return payload
            api=UpperApi(UpperApiDependencies(settings=repo),host=FakeHost([]),
                responder=SimpleNamespace(ok=lambda value,**kwargs:value),
                request_proxy=SimpleNamespace(json=request_json))
            result=await api._test_routing()
            self.assertIsInstance(result['elapsed_ms'],int)
            self.assertFalse(result['saved'])
            self.assertEqual(repo.load().settings,before.settings)
            self.assertEqual(endpoint.calls[-1][1],'Bearer saved-private-key')
            settings=await api._get_settings()
            self.assertNotIn('saved-private-key',repr(settings))
            self.assertTrue(settings['routing_key_configured'])
            self.assertNotIn('routing_api_key',settings['settings'])


    async def test_probe_rejects_conflicting_keys_before_calling_a_model(self):
        from astrbot_plugin_astrbotex_interaction.upper_api import UpperApi, UpperApiDependencies, UpperApiError
        repo = SettingsRepository(FakeConfig({'routing_api_key': 'saved-key'}))
        before = repo.load()
        async def request_json(**kwargs):
            return {'expected_revision': before.revision, 'settings': {
                'routing_backend': 'openai', 'routing_api_key_clear': True, 'routing_api_key': 'new-key'}}
        host = FakeHost([])
        api = UpperApi(UpperApiDependencies(settings=repo), host=host,
            request_proxy=SimpleNamespace(json=request_json))
        with self.assertRaises(UpperApiError) as error:
            await api._test_routing()
        self.assertEqual(error.exception.code, 'invalid_request')
        self.assertEqual(host.calls, [])
        self.assertEqual(repo.freeze_routing()['api_key'], 'saved-key')

    async def test_probe_refuses_revision_drift_between_read_and_freeze(self):
        from astrbot_plugin_astrbotex_interaction.upper_api import UpperApi, UpperApiDependencies, UpperApiError
        repo = SettingsRepository(FakeConfig())
        before = repo.load()
        original_freeze = repo.freeze_routing
        def change_then_freeze(snapshot, patch):
            repo.save({'routing_model': 'changed-elsewhere'}, repo.revision)
            return original_freeze(snapshot, patch=patch)
        repo.freeze_routing = change_then_freeze
        async def request_json(**kwargs):
            return {'expected_revision': before.revision, 'settings': {}}
        host = FakeHost([])
        api = UpperApi(UpperApiDependencies(settings=repo), host=host,
            request_proxy=SimpleNamespace(json=request_json))
        with self.assertRaises(UpperApiError) as error:
            await api._test_routing()
        self.assertEqual(error.exception.code, 'revision_conflict')
        self.assertEqual(host.calls, [])


if __name__=='__main__':unittest.main()
