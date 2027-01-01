import os
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import pytest
from astrbot_plugin_astrbotex_interaction.ros_lifecycle import Ros2StatusServer,Ros2StatusError

def test_frames_match_facade_protocol_and_new_instance_epochs():
    a=Ros2StatusServer('/tmp/unused','instance-1',lambda:{})
    b=Ros2StatusServer('/tmp/unused','instance-2',lambda:{})
    first=a._frame('status',{'phase':'ready'})
    assert first['schema_version']==1 and first['plugin_instance_id']=='instance-1' and first['seq']==1
    assert a._frame('stopping')['alive'] is False and b.epoch>=a.epoch

@pytest.mark.asyncio
async def test_non_unix_failure_is_explicit_and_no_file_created(tmp_path):
    if os.name=='posix': pytest.skip('Windows-only capability guard; Unix socket exercised separately')
    s=Ros2StatusServer(tmp_path/'status.sock','i',lambda:{})
    with pytest.raises(Ros2StatusError,match='Unix'): await s.start()
    assert not list(tmp_path.iterdir())

@pytest.mark.asyncio
async def test_stop_timeouts_still_release_client_and_server(tmp_path):
    server = Ros2StatusServer(tmp_path / "status.sock", "instance", lambda: {})
    listener = server._server = Mock(wait_closed=AsyncMock())
    writer = server._client_writer = Mock(wait_closed=AsyncMock(side_effect=asyncio.TimeoutError))
    server._write_frame_unlocked = AsyncMock(side_effect=asyncio.TimeoutError)
    await server.close()
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()
    listener.wait_closed.assert_awaited_once()
    assert server._client_writer is None


def test_late_close_preserves_replacement_file(tmp_path):
    p=tmp_path/'status.sock';p.write_text('new instance')
    s=Ros2StatusServer(p,'old',lambda:{})
    s._socket_identity=(-1,-1);s._remove_socket_if_owned()
    assert p.read_text()=='new instance'

@pytest.mark.skipif(os.name!='posix',reason='Native Unix lifecycle socket requires Linux')
@pytest.mark.asyncio
async def test_real_socket_hello_heartbeat_stop_and_ownership(tmp_path):
    path=tmp_path/'bridge.sock'
    s=Ros2StatusServer(path,'current-instance',lambda:{'phase':'ready','channels':{'text':'running'}},interval_sec=.05)
    await s.start()
    other=Ros2StatusServer(path,'other-instance',lambda:{})
    with pytest.raises(Ros2StatusError,match='another'): await other.start()
    assert path.exists()
    reader,writer=await asyncio.open_unix_connection(str(path))
    writer.write(json.dumps({'schema_version':1,'kind':'hello','client':'astrbot_ros2_facade'}).encode()+b'\n')
    await writer.drain()
    first=json.loads(await asyncio.wait_for(reader.readline(),2))
    second=json.loads(await asyncio.wait_for(reader.readline(),2))
    assert first['phase']=='ready' and second['seq']>first['seq'] and first['alive']
    await s.close()
    stopping=json.loads(await asyncio.wait_for(reader.readline(),2))
    assert stopping['kind']=='stopping' and not stopping['alive'] and not path.exists()
    writer.close();await writer.wait_closed()

@pytest.mark.skipif(os.name!='posix',reason='Native Unix lifecycle socket requires Linux')
@pytest.mark.asyncio
async def test_refuse_symlink_and_keep_foreign_file(tmp_path):
    original=tmp_path/'foreign';original.write_text('keep')
    path=tmp_path/'bridge.sock';path.symlink_to(original)
    s=Ros2StatusServer(path,'i',lambda:{})
    with pytest.raises(Ros2StatusError,match='non-socket'):await s.start()
    assert path.is_symlink() and original.read_text()=='keep'
