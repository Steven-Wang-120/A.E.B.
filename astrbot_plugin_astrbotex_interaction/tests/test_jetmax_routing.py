import asyncio
import json
import socket
import pytest
import zmq
import zmq.asyncio
from astrbot_plugin_astrbotex_interaction.zmq_transport import ZmqRouterChannel,_new_envelope
from astrbot_plugin_astrbotex_interaction.control_channel import ControlChannel
from astrbot_plugin_astrbotex_interaction.tests.test_jetmax_client import FakeControl,client
from astrbot_plugin_astrbotex_interaction.jetmax_client import JetMaxError

@pytest.mark.asyncio
async def test_real_zmq_control_business_rejection_and_peer_response_fencing():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    router=ZmqRouterChannel('control',f'tcp://127.0.0.1:{port}')
    await router.start()
    context=zmq.asyncio.Context.instance();dealer=context.socket(zmq.DEALER);dealer.setsockopt(zmq.IDENTITY,b'ex-control');dealer.setsockopt(zmq.LINGER,0)
    dealer.connect(router.bind_endpoint)
    try:
        hello=_new_envelope(channel='control',kind='request',method='system.hello')
        await dealer.send_json(hello);await asyncio.wait_for(dealer.recv_multipart(),2)
        assert router.online_peers()==(b'ex-control',)
        task=asyncio.create_task(router.request('jetmax.execution.submit',{'request_id':'r'},peer=b'ex-control',business_rejection_validator=lambda p:None))
        request=json.loads((await dealer.recv_multipart())[0])
        rejection={'schema_version':2,'request_id':'r','ok':False,'data':None,'error':{'code':'unsupported_method','message':'not wired','fields':[]}}
        await dealer.send_json(_new_envelope(channel='control',kind='response',method=request['method'],reply_to=request['id'],payload=rejection))
        assert (await task).payload==rejection
    finally: dealer.close();await router.close()

@pytest.mark.asyncio
async def test_reload_releases_same_control_listener():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    for _ in range(100):
        router=ZmqRouterChannel('control',f'tcp://127.0.0.1:{port}')
        await router.start();await router.close()
        with socket.socket() as probe:
            probe.bind(('127.0.0.1',port))

@pytest.mark.asyncio
async def test_reload_does_not_replace_an_occupied_listener():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    owner=ZmqRouterChannel('control',f'tcp://127.0.0.1:{port}')
    contender=ZmqRouterChannel('control',owner.bind_endpoint)
    await owner.start()
    try:
        with pytest.raises(zmq.ZMQError) as error:
            await contender.start()
        assert error.value.errno==zmq.EADDRINUSE
        assert owner.is_running and not contender.is_running
        assert contender.socket is None
    finally:
        await contender.close();await owner.close()

@pytest.mark.asyncio
async def test_seven_methods_real_control_roundtrip_and_no_legacy_fallback():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    control=ControlChannel(peer_id='ex-control',robot_id='robot-1',port=port)
    await control.start()
    dealer=zmq.asyncio.Context.instance().socket(zmq.DEALER)
    dealer.setsockopt(zmq.IDENTITY,b'ex-control');dealer.setsockopt(zmq.LINGER,0);dealer.connect(control.endpoint)
    fixture=FakeControl();fixture.group='C'
    worker=None
    try:
        await dealer.send_json(_new_envelope(channel='control',kind='request',method='system.hello'))
        await asyncio.wait_for(dealer.recv_multipart(),2)
        async def serve():
            while True:
                request=json.loads((await dealer.recv_multipart())[0])
                reply=await fixture.request(request['method'],request['payload'],peer=b'ex-control')
                await dealer.send_json(_new_envelope(channel='control',kind='response',method=request['method'],
                    reply_to=request['id'],payload=reply.payload))
        worker=asyncio.create_task(serve());c=client(control)
        assert (await c.catalog_get(caller_ref='chat-1'))['group']=='C'
        assert (await c.skill_get('search','cat-1',caller_ref='chat-1'))['version']=='skill-1'
        assert (await c.submit([{'text':'寻找红色杯子'}],'cat-1','prompt-1',caller_ref='chat-1',request_id='request-1'))['execution_ref']=='execution-1'
        await c.get('execution-1',caller_ref='chat-1')
        await c.assess({'execution_ref':'execution-1','step_ref':'step-1','terminal_event_id':'ev-1',
            'verdict':'unknown','reason':'需要新观测','evidence_refs':[]},caller_ref='chat-1')
        await c.help_reply('execution-1','help-1','目标是左侧杯子',caller_ref='chat-1')
        assert (await c.cancel('execution-1','cancel',caller_ref='chat-1'))['stop_proven'] is False
        assert {m for m,_ in fixture.calls if m.startswith('jetmax.')}=={
            'jetmax.catalog.get','jetmax.skill.get','jetmax.execution.submit','jetmax.execution.get',
            'jetmax.execution.assess','jetmax.execution.cancel','jetmax.execution.help_reply'}
        assert not any(m in ('upper.steps.inject','bridge.proposal.submit') for m,_ in fixture.calls)
        with pytest.raises(JetMaxError,match='unsupported_method'):
            await c.call('jetmax.hardware.raw',{},caller_ref='chat-1')
    finally:
        if worker:worker.cancel();await asyncio.gather(worker,return_exceptions=True)
        dealer.close();await control.close()
