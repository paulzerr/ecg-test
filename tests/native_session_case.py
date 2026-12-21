"""Subprocess driver exercise with a private test-only SimpleBLE library."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import brainflow.board_shim as shim
library_root,folder,mode=sys.argv[1:]
shim.files=lambda _:Path(library_root)
shim.BoardShim.disable_board_logger()
from ecg_recorder.native_session import NativeMovesenseSession
from ecg_recorder.brainflow_format import file_batches

def managed_connection_case():
    """Software contract test only; no radio or virtual peripheral is involved."""
    import hashlib
    from ecg_recorder.brainflow_format import fingerprint
    params=shim.BrainFlowInputParams();params.serial_number='fixture'
    params.other_info=json.dumps({'evidence_folder':folder,'scan_seconds':.01})
    board=shim.BoardShim(1003,params);board.prepare_session()
    def status():return json.loads(board.config_board('status'))
    def wait(predicate,seconds=4):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            current=status()
            assert current['error'] is None,current
            if predicate(current):return current
            time.sleep(.005)
        raise AssertionError(status())
    reports=[]
    try:
        board.config_board('{"ecg_rate":512,"acc_rate":104}')
        board.config_board('connect')
        if mode.startswith('cancel_'):
            if mode=='cancel_capability':
                wait(lambda x:Path(folder,'commands.log').exists() and any(
                    bytes.fromhex(line)[0]==4 for line in Path(folder,'commands.log').read_text().splitlines()))
            else:wait(lambda x:x['state']=='connecting')
            board.release_session()
            commands=Path(folder,'commands.log')
            if commands.exists():assert not any(bytes.fromhex(x)[0]==1 for x in commands.read_text().splitlines())
            Path(folder,'result.json').write_text(json.dumps({'state':'cancelled'}))
            return
        ready=wait(lambda x:x['state']=='connected');generation=ready['generation']
        time.sleep(.05)
        assert status()['samples']==[0,0]
        commands=Path(folder,'commands.log').read_text().splitlines()
        assert not any(bytes.fromhex(line)[0]==1 for line in commands),commands
        for cycle in range(2):
            writers={key:f"file://{Path(folder,f'{cycle}-{key}.tsv')}:w" for key in ('ecg','acc')}
            board.config_board('recording_context:'+json.dumps({'evidence_folder':folder}))
            for preset,key in enumerate(writers):board.add_streamer(writers[key],preset)
            board.start_stream(4096)
            if mode=='managedcancel' and cycle==0:time.sleep(.02)
            elif mode=='managedfirststream':
                partial=wait(lambda x:x['samples'][0]>0)
                assert partial['state']=='starting' and partial['samples'][1]==0,partial
            else:wait(lambda x:x['state']=='recording' and min(x['samples'])>0)
            before=time.monotonic();board.stop_stream();elapsed=time.monotonic()-before
            stopped=status()
            assert elapsed<2,(elapsed,stopped)
            assert stopped['state']=='connected' and stopped['generation']==generation,stopped
            assert stopped['queued_batches']==0,stopped
            time.sleep(.08);assert status()['samples']==stopped['samples']
            for preset,key in enumerate(writers):
                board.delete_streamer(writers[key],preset)
                digest=hashlib.sha256();samples=batches=0
                for batch,index,number,gen in file_batches(Path(folder,f'{cycle}-{key}.tsv'),key):
                    digest.update(fingerprint(batch,index,number,gen));samples+=batch.count;batches+=1
                expected=stopped['source']['accepted'][key]
                assert expected=={'samples':samples,'batches':batches,'sha256':digest.hexdigest()},(key,expected)
                assert stopped['samples'][preset]==samples
            reports.append(stopped)
        commands=[bytes.fromhex(x) for x in Path(folder,'commands.log').read_text().splitlines()]
        subscriptions=[x[1] for x in commands if x[0]==1]
        unsubscriptions=[x[1] for x in commands if x[0]==2]
        assert subscriptions==unsubscriptions,(subscriptions,unsubscriptions)
        assert len(subscriptions)==len(set(subscriptions)),subscriptions
    finally:
        if board.is_prepared():board.release_session()
    Path(folder,'result.json').write_text(json.dumps({'state':'stopped','cycles':reports}))

if mode in ('managed','managedcancel','managedfirststream','cancel_connect','cancel_capability'):
    managed_connection_case()
    sys.exit(0)

async def main():
    class PipeSession(NativeMovesenseSession):
        def _board_params(self,params):
            super()._board_params(params)
            os.mkfifo(self.path/'ecg.tsv')
            self.pipe_reader=os.open(self.path/'ecg.tsv',os.O_RDONLY|os.O_NONBLOCK)
        def _boundaries(self):
            # This fault test tests Stop during a blocked native writer; it does
            # not claim readable FIFO output or recording readiness.
            return {key:None for key in self.streams}
    constructor=PipeSession if mode=='blockedwriter' else NativeMovesenseSession
    s=constructor('fixture',output=Path(folder),logs=mode in ('good','fragmented'),
        acc_rate=None if mode=='ecgonly' else 104,stall_seconds=.25 if mode=='silentacc' else 10,
        queue_batches=1 if mode=='flood' else 8192,stop_seconds=.05 if mode=='blockedwriter' else 30,
        scan_seconds=20 if mode=='absent' else .01)
    s.source.provenance='SIMULATED'
    await s.start()
    caught=None;started=time.monotonic()
    try:
        if mode in ('good','fragmented','ecgonly','disconnect_fail'):
            await s.wait_ready(4);await asyncio.sleep(.2)
        elif mode=='disconnect':
            async with asyncio.timeout(7):
                while len(s.segments)<2 or not s._ever_recorded:
                    if s.task.done():raise RuntimeError(s.error)
                    await asyncio.sleep(.02)
            await asyncio.sleep(.2)
        elif mode=='silentacc':
            await asyncio.sleep(2.9)
            assert not s._ever_recorded
        elif mode in ('absent','serial_prefix','connect_fail','write_fail','powered_off'):
            await asyncio.sleep(.25)
        elif mode=='blockedwriter':
            await asyncio.sleep(.7)
            status=s._native_status
            assert status['source']['received']['ecg']>status['samples'][0],status
            # A status response was available despite a full pipe/file writer.
            assert status['queued_batches']>0,status
        else:
            async with asyncio.timeout(4):await s.wait()
    except Exception as error:caught=f'{type(error).__name__}: {error}'
    finally:
        stop_started=time.monotonic()
        await asyncio.gather(s.stop(),s.stop())
        stop_seconds=time.monotonic()-stop_started
    if mode in ('absent','serial_prefix'):
        assert stop_seconds<1,stop_seconds
        assert not Path(folder,'commands.log').exists()
    if mode=='connect_fail':
        assert any('org.bluez.Error.Failed: fixture connection rejected' in a.get('reason','') for a in s.attempts),s.attempts
    if mode=='powered_off':
        assert any('Bluetooth is off' in a.get('reason','') for a in s.attempts),s.attempts
        assert not Path(folder,'commands.log').exists()
    if mode=='already_connected':
        assert not Path(folder,'commands.log').exists()
        assert s.attempts[-1]['cleanup']['disconnected'] is None,s.attempts
        assert s.attempts[-1]['cleanup']['connection_attempted'] is False,s.attempts
    if mode=='disconnect_fail':
        assert 'disconnect could not be confirmed' in s.error,s.error
        assert s.attempts[-1]['cleanup']['disconnected'] is False,s.attempts
        assert s.attempts[-1]['cleanup']['errors'],s.attempts
    if mode=='blockedwriter':
        assert s.writer.is_alive()
        assert 'Stop deadline' in s.error,s.error
        before=time.monotonic()
        try:
            await s.check()
            raise AssertionError('Live native writer was declared safe to check')
        except RuntimeError as error:
            checked={'not_run':str(error),'writer_was_live':True}
        # Unblock the actual stock writer so the test leaves no running thread.
        async with asyncio.timeout(4):
            while s.writer.is_alive():
                try:os.read(s.pipe_reader,65536)
                except BlockingIOError:pass
                await asyncio.sleep(.001)
        os.close(s.pipe_reader)
    else:checked=await s.check()
    account=s.accounting()
    normal=mode in ('good','fragmented','ecgonly','disconnect')
    if normal:
        assert caught is None,caught
        assert checked['driver_to_file']=='PASS',checked
        assert s.state=='stopped',account
        assert not any(account['rejected'].values()),account
        assert account['queued_batches']==0,account
        if mode=='disconnect':assert len(s.segments)>=2,s.segments
        if mode in ('good','fragmented'):
            assert account['diagnostics']['complete'],account
            records=[json.loads(line) for line in (s.path/'debug.jsonl').read_text().splitlines()]
            assert any(r['kind']=='command' for r in records)
            assert any(r['kind']=='notification' for r in records)
            wire={'ecg':[],'acc':[]};pending={}
            for record in records:
                if record['kind']!='notification':continue
                raw=bytes.fromhex(record['raw'])
                if raw[0] not in (2,3):continue
                key='ecg' if len(raw)==70 or raw[1]==6 else 'acc'
                if raw[0]==2:
                    body=raw[2:];mono=record['monotonic_ns'];utc=record['utc_ns']
                else:
                    previous,mono,utc=pending.pop(raw[1]);body=previous+raw[2:]
                expected=68 if key=='ecg' else 100
                if len(body)<expected:
                    pending[raw[1]]=(body,mono,utc);continue
                wire[key].append((raw[1:2]+body[:4],body[4:],mono,utc))
        for key in s.streams:
            actual=list(file_batches(s.path/f'{key}.tsv',key))
            assert len(actual)==account['accepted'][key]['batches']
            for index,(batch,*_) in enumerate(actual):
                if key=='ecg':
                    n=((batch.device_timestamp-1000)*4+124)//125
                    values=[int.from_bytes(batch.data[i:i+4],'little',signed=True) for i in range(0,64,4)]
                    assert values==list(range(n*16-1024,n*16-1008)),values
                else:assert batch.data==bytes.fromhex('000000803412c07f5634123f')*8
                if mode in ('good','fragmented'):
                    assert (batch.protocol,batch.data,batch.monotonic_ns,batch.utc_ns)==wire[key][index]
    else:
        assert s.state=='failed',account
        if mode!='blockedwriter':assert checked['completion']=='failed',checked
        if mode=='silentacc':assert not s._ever_recorded
        if mode=='flood':assert 'exhausted' in s.error,account
    result={'case':mode,'session':str(s.path),'state':s.state,'error':s.error,'caught':caught,
            'assessment':checked,'accounting':account,'segments':s.segments,'attempts':s.attempts,
            'wall_s':time.monotonic()-started,'stop_seconds':stop_seconds}
    Path(folder,'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({'case':mode,'state':s.state,'result':'PASS'}))

asyncio.run(main())
