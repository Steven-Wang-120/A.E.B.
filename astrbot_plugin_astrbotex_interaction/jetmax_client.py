"""C01 v2 client. Trusted binding, durable submission fence, no legacy fallback."""
from __future__ import annotations
import asyncio
import base64
import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from .control_channel import ControlError
from .zmq_transport import ZmqTransportError, ZmqRemoteError

METHODS = frozenset(('jetmax.catalog.get','jetmax.skill.get','jetmax.execution.submit',
    'jetmax.execution.get','jetmax.execution.assess','jetmax.execution.cancel','jetmax.execution.help_reply'))
FIELDS = {
    'jetmax.catalog.get': (set(),set()),
    'jetmax.skill.get': ({'skill_ref','catalog_version'},set()),
    'jetmax.execution.submit': ({'steps','catalog_version','prompt_version'},set()),
    'jetmax.execution.get': ({'execution_ref'},{'refresh_observation','asset_request','search_step_ref','feedback_step_ref'}),
    'jetmax.execution.assess': ({'execution_ref','step_ref','terminal_event_id','verdict','reason','evidence_refs'},set()),
    'jetmax.execution.cancel': ({'execution_ref','reason'},set()),
    'jetmax.execution.help_reply': ({'execution_ref','help_ref','reply_text'},set()),
}

class JetMaxError(ValueError):
    def __init__(self,code,fields=()):
        super().__init__(code);self.code=code;self.fields=list(fields)

def canonical(value):
    try: return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
    except (TypeError,ValueError) as e: raise JetMaxError('invalid_json') from e

def wire_id(value):
    return (isinstance(value,str) and 0<len(value)<=128 and value==value.strip()
            and not any(c<' ' or c=='\x7f' for c in value) and '/' not in value and '\\' not in value)

def validate_request(method,body):
    if method not in METHODS: raise JetMaxError('unsupported_method')
    required,optional=FIELDS[method]
    if not isinstance(body,dict) or not required<=body.keys() or body.keys()-required-optional:
        raise JetMaxError('invalid_fields')
    if len(canonical(body))>128*1024: raise JetMaxError('payload_too_large')
    for k,v in body.items():
        if k.endswith('_ref') or k in ('catalog_version','prompt_version','terminal_event_id'):
            if not wire_id(v): raise JetMaxError('invalid_reference',[k])
        if k in ('reason','reply_text') and (not isinstance(v,str) or not 0<len(v)<=2048):
            raise JetMaxError('invalid_text',[k])
    if 'steps' in body:
        steps=body['steps']
        if not isinstance(steps,list) or not 1<=len(steps)<=32: raise JetMaxError('invalid_steps')
        for s in steps:
            if (not isinstance(s,dict) or set(s)!={'text'} or not isinstance(s['text'],str)
                    or not s['text'].strip() or len(s['text'])>2048): raise JetMaxError('invalid_steps')
    if 'verdict' in body and body['verdict'] not in ('success','failure','unknown'): raise JetMaxError('invalid_verdict')
    if 'evidence_refs' in body:
        refs=body['evidence_refs']
        if not isinstance(refs,list) or len(refs)>32 or not all(wire_id(r) for r in refs): raise JetMaxError('invalid_evidence')
    if len(body.keys() & {'refresh_observation','asset_request','search_step_ref','feedback_step_ref'}) > 1:
        raise JetMaxError('conflicting_observation_request')
    if 'refresh_observation' in body and type(body['refresh_observation']) is not bool: raise JetMaxError('invalid_refresh')
    if 'asset_request' in body:
        if 'refresh_observation' in body: raise JetMaxError('conflicting_observation_request')
        a=body['asset_request']
        if not isinstance(a,dict) or set(a)!={'step_ref','viewpoint_id','asset_sha256','offset','max_bytes'}: raise JetMaxError('invalid_asset_request')
        if not wire_id(a['step_ref']) or not wire_id(a['viewpoint_id']) or not isinstance(a['asset_sha256'],str) or not re.fullmatch('[0-9a-f]{64}',a['asset_sha256']): raise JetMaxError('invalid_asset_reference')
        if type(a['offset']) is not int or a['offset']<0 or type(a['max_bytes']) is not int or not 1<=a['max_bytes']<=49152: raise JetMaxError('invalid_asset_range')

def validate_response(value,request_id=None):
    if (not isinstance(value,dict) or set(value)!={'schema_version','request_id','ok','data','error'}
            or type(value['schema_version']) is not int or value['schema_version']!=2
            or not wire_id(value['request_id']) or type(value['ok']) is not bool
            or (request_id is not None and value['request_id']!=request_id)):
        raise JetMaxError('invalid_response')
    if len(canonical(value))>128*1024: raise JetMaxError('response_too_large')
    if value['ok']:
        if value['error'] is not None or not isinstance(value['data'],dict): raise JetMaxError('invalid_response')
    else:
        e=value['error']
        if (value['data'] is not None or not isinstance(e,dict) or set(e)!={'code','message','fields'}
                or not isinstance(e['code'],str) or not isinstance(e['message'],str)
                or not isinstance(e['fields'],list) or not all(isinstance(f,str) for f in e['fields'])):
            raise JetMaxError('invalid_response')
    return value

class RequestJournal:
    """Input fence, not an execution ledger. Write must succeed before any mutation."""
    def __init__(self,path):
        if str(path)!=':memory:': Path(path).parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(str(path))
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS requests(scope TEXT,id TEXT,digest TEXT,response TEXT,PRIMARY KEY(scope,id))')
        self.db.commit()
    def reserve(self,scope,rid,digest):
        row=self.db.execute('SELECT digest,response FROM requests WHERE scope=? AND id=?',(scope,rid)).fetchone()
        if row:
            if row[0]!=digest: raise JetMaxError('id_conflict')
            return False,json.loads(row[1]) if row[1] else None
        with self.db: self.db.execute('INSERT INTO requests VALUES(?,?,?,NULL)',(scope,rid,digest))
        return True,None
    def finish(self,scope,rid,response,*,remember=None):
        with self.db:
            self.db.execute('UPDATE requests SET response=? WHERE scope=? AND id=?',(canonical(response).decode(),scope,rid))
            if remember is not None:
                remember()
    def close(self): self.db.close()

class JetMaxClient:
    def __init__(self,control,*,peer_id,robot_id,route_ref,journal,enabled=False,
                 heartbeat_sec=5,stale_sec=15,clock=time.monotonic):
        if not all(wire_id(x) for x in (peer_id,robot_id,route_ref)): raise JetMaxError('invalid_binding')
        if not 0<heartbeat_sec<stale_sec<=30: raise JetMaxError('invalid_heartbeat_window')
        self.control,self.peer_id,self.robot_id,self.route_ref=control,peer_id,robot_id,route_ref
        self.journal,self.enabled=journal,enabled;self.clock=clock
        self.heartbeat_sec,self.stale_sec=heartbeat_sec,stale_sec
        self.session=None;self.catalog=None;self.checked_at=None;self.error='not_probed'
        self.search_feedback=None
        self._heartbeat=None;self._probe_lock=asyncio.Lock();self._assets={};self.closed=False

    def invalidate(self,reason):
        self.checked_at=None;self.catalog=None;self.error=reason

    def accept_catalog(self,data):
        if (data.get('capability')!='jetmax.control.v2' or type(data.get('schema_version')) is not int
                or data['schema_version']!=2): raise JetMaxError('unsupported_capability')
        if data.get('binding')!={'robot_id':self.robot_id,'route_ref':self.route_ref,'ex_session':self.session}:
            raise JetMaxError('binding_mismatch')
        if (not wire_id(data.get('catalog_version')) or not wire_id(data.get('prompt_version'))
                or data.get('group') not in ('A','C')): raise JetMaxError('invalid_catalog')
        for key in ('execution_gate','profile_ready'):
            if type(data.get(key)) is not bool: raise JetMaxError('invalid_catalog')
        self.catalog=data;self.checked_at=self.clock();self.error=None

    def status(self):
        online=self.control.is_running and self.peer_id.encode() in self.control.online_peers()
        fresh=self.checked_at is not None and self.clock()-self.checked_at<self.stale_sec
        data=self.catalog or {}
        return {'enabled':self.enabled,'aeb':True,'control':online,'identity_bound':bool(fresh and self.session),
                'ex_capability':fresh,'catalog':bool(fresh and self.catalog),
                'gate':data.get('execution_gate'),'profile':data.get('profile_ready'),
                'ready':bool(self.enabled and online and fresh and self.catalog),
                'reason':self.error if not fresh else None,'ex_session':self.session,
                'robot_id':self.robot_id,'route_ref':self.route_ref}

    async def refresh(self):
        async with self._probe_lock:
            try:
                target=self.control.resolve_peer(self.peer_id.encode())
                reply=await self.control.channel.request('upper.capabilities.get',{'schema':'aeb.upper_steps.v1'},peer=target,timeout_sec=3)
                caps=reply.payload
                if reply.binary is not None or not isinstance(caps,dict) or caps.get('ok') is False: raise JetMaxError('capabilities_unavailable')
                session=caps.get('ex_session')
                if not wire_id(session): raise JetMaxError('invalid_session')
                if self.session is not None and session!=self.session: raise JetMaxError('session_changed_reload_required')
                self.session=session
                data=await self._wire('jetmax.catalog.get',{},caller_ref='aeb-capability-probe',request_id=uuid.uuid4().hex)
                # Existing upper capabilities contain session only. Do not change
                # that receipt contract: identity is confirmed by the new catalog.
                self.accept_catalog(data)
                return data
            except (JetMaxError,ControlError,ZmqTransportError,OSError) as e:
                self.invalidate(getattr(e,'code','control_unavailable'));raise

    async def start(self):
        self.closed=False
        async def heartbeat():
            while not self.closed:
                try: await self.refresh()
                except (JetMaxError,ControlError,ZmqTransportError,OSError): pass
                await asyncio.sleep(self.heartbeat_sec)
        if self._heartbeat is None:
            if self.search_feedback is not None:
                self.search_feedback.start()
            self._heartbeat=asyncio.create_task(heartbeat(),name='aeb-jetmax-heartbeat')

    async def close(self):
        if self.search_feedback is not None: await self.search_feedback.close()
        self.closed=True;self.enabled=False;self.invalidate('closed')
        if self._heartbeat:
            self._heartbeat.cancel();await asyncio.gather(self._heartbeat,return_exceptions=True);self._heartbeat=None
        for task in list(self._assets): task.cancel()
        if self._assets: await asyncio.gather(*list(self._assets),return_exceptions=True)

    async def _wire(self,method,body,*,caller_ref,request_id):
        validate_request(method,body)
        if not wire_id(caller_ref) or not wire_id(request_id) or not self.session: raise JetMaxError('invalid_identity')
        payload={'schema_version':2,'request_id':request_id,'ex_session':self.session,'caller_ref':caller_ref,**body}
        if len(canonical(payload))>128*1024: raise JetMaxError('payload_too_large')
        target=self.control.resolve_peer(self.peer_id.encode())
        try:
            reply=await self.control.channel.request(method,payload,peer=target,timeout_sec=3,
                business_rejection_validator=lambda p: validate_response(p,request_id))
        except ZmqRemoteError as exc:
            if 'unknown method' in str(exc) or 'unsupported_method' in str(exc):
                raise JetMaxError('unsupported_method') from exc
            raise
        if reply.binary is not None: raise JetMaxError('unexpected_binary')
        response=validate_response(reply.payload,request_id)
        if not response['ok']: raise JetMaxError(response['error']['code'],response['error']['fields'])
        data=response['data']
        if method=='jetmax.catalog.get':
            try: self.accept_catalog(data)
            except JetMaxError as exc:
                self.invalidate(exc.code)
                raise
        if method=='jetmax.execution.submit' and (
                not wire_id(data.get('execution_ref')) or data.get('group') not in ('A','C') or
                not isinstance(data.get('state'),str) or type(data.get('idempotent_replay')) is not bool):
            raise JetMaxError('invalid_submit_response')
        return response['data']

    async def call(self,method,body,*,caller_ref,request_id=None,model_ready=True):
        validate_request(method,body)
        request_id=request_id or uuid.uuid4().hex
        if not wire_id(request_id) or not wire_id(caller_ref): raise JetMaxError('invalid_identity')
        if self.closed: raise JetMaxError('client_closed')
        if method.endswith('.cancel'):
            for task,execution in list(self._assets.items()):
                if execution==body['execution_ref']: task.cancel()
        if not self.status()['ready']: await self.refresh()
        if method.endswith('.submit'):
            if not self.enabled or not model_ready: raise JetMaxError('execution_unavailable')
            if self.catalog['group']=='C' and len(body['steps'])!=1: raise JetMaxError('c_group_single_step')
            if self.catalog.get('execution_gate') is not True or self.catalog.get('profile_ready') is not True: raise JetMaxError('gate_or_profile_blocked')
            if (body['catalog_version']!=self.catalog['catalog_version'] or body['prompt_version']!=self.catalog['prompt_version']): raise JetMaxError('version_mismatch')
        if method.endswith('.assess') and self.catalog['group']!='C': raise JetMaxError('a_group_assessment_forbidden')
        mutation=method.rsplit('.',1)[-1] in ('submit','assess','cancel','help_reply')
        scope=hashlib.sha256(canonical([self.peer_id,self.robot_id,self.route_ref,caller_ref])).hexdigest()
        if mutation:
            digest=hashlib.sha256(canonical([method,body])).hexdigest()
            fresh,saved=self.journal.reserve(scope,request_id,digest)
            if not fresh:
                return saved if saved is not None else {'state':'delivery_unknown','request_id':request_id,
                    'execution_ref':body.get('execution_ref'),'query_only':True,
                    'request_reconciliation_required':body.get('execution_ref') is None}
        try:
            result=await self._wire(method,body,caller_ref=caller_ref,request_id=request_id)
        except (ZmqTransportError,OSError,ControlError) as e:
            self.invalidate('control_unavailable')
            if mutation: return {'state':'delivery_unknown','request_id':request_id,'execution_ref':body.get('execution_ref'),
                                 'query_only':True,'request_reconciliation_required':body.get('execution_ref') is None}
            raise JetMaxError('control_unavailable') from e
        if mutation:
            remember = None
            if self.search_feedback is not None and method == 'jetmax.execution.submit':
                def remember():
                    self.search_feedback.remember_submission(result, caller_ref, body['steps'])
            self.journal.finish(scope, request_id, result, remember=remember)
            if remember is not None:
                self.search_feedback.follow_submission(result['execution_ref'], caller_ref)
        elif self.search_feedback is not None and method == 'jetmax.execution.get' and not ({'asset_request','feedback_step_ref'} & body.keys()):
            if result.get('execution_ref') != body['execution_ref']:
                raise JetMaxError('execution_identity_mismatch')
            result = await self.search_feedback.on_result(result, caller_ref)
        return result

    async def read_asset(self,execution_ref,step_ref,viewpoint_id,asset_sha256,*,caller_ref,max_total=8*1024*1024):
        task=asyncio.current_task();self._assets[task]=execution_ref
        content=bytearray();total=None;mime=None
        try:
            while total is None or len(content)<total:
                result=await self.call('jetmax.execution.get',{'execution_ref':execution_ref,'asset_request':{
                    'step_ref':step_ref,'viewpoint_id':viewpoint_id,'asset_sha256':asset_sha256,'offset':len(content),'max_bytes':49152}},caller_ref=caller_ref)
                a=result.get('asset_chunk',{})
                if (a.get('step_ref')!=step_ref or a.get('viewpoint_id')!=viewpoint_id or a.get('asset_sha256')!=asset_sha256 or
                    type(a.get('offset')) is not int or a['offset']!=len(content) or type(a.get('total_bytes')) is not int or
                    not 0<a['total_bytes']<=max_total or a.get('mime_type') not in ('image/jpeg','image/png') or type(a.get('eof')) is not bool):
                    raise JetMaxError('asset_metadata_conflict')
                if total is not None and (total!=a['total_bytes'] or mime!=a['mime_type']): raise JetMaxError('asset_content_conflict')
                total,mime=a['total_bytes'],a['mime_type']
                try: chunk=base64.b64decode(a['bytes_base64'],validate=True)
                except (ValueError,KeyError,TypeError) as e: raise JetMaxError('invalid_asset_chunk') from e
                if not 0<len(chunk)<=49152 or len(content)+len(chunk)>total: raise JetMaxError('invalid_asset_chunk')
                content.extend(chunk)
                if a['eof']!=(len(content)==total): raise JetMaxError('asset_eof_conflict')
                await asyncio.sleep(0)
            if hashlib.sha256(content).hexdigest()!=asset_sha256: raise JetMaxError('asset_hash_mismatch')
            return 'data:'+mime+';base64,'+base64.b64encode(content).decode()
        finally: self._assets.pop(task,None)

    async def catalog_get(self,**identity): return await self.call('jetmax.catalog.get',{},**identity)
    async def skill_get(self,skill_ref,catalog_version,**identity): return await self.call('jetmax.skill.get',{'skill_ref':skill_ref,'catalog_version':catalog_version},**identity)
    async def submit(self,steps,catalog_version,prompt_version,**identity): return await self.call('jetmax.execution.submit',{'steps':steps,'catalog_version':catalog_version,'prompt_version':prompt_version},**identity)
    async def get(self,execution_ref,**identity): return await self.call('jetmax.execution.get',{'execution_ref':execution_ref},**identity)
    async def assess(self,body,**identity): return await self.call('jetmax.execution.assess',body,**identity)
    async def cancel(self,execution_ref,reason,**identity): return await self.call('jetmax.execution.cancel',{'execution_ref':execution_ref,'reason':reason},**identity)
    async def help_reply(self,execution_ref,help_ref,reply_text,**identity): return await self.call('jetmax.execution.help_reply',{'execution_ref':execution_ref,'help_ref':help_ref,'reply_text':reply_text},**identity)
