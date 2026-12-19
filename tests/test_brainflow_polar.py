"""Polar PMD batches through the checked native BrainFlow board and stock writer."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import struct
import tempfile
import unittest
from ecg_recorder import PolarSession, Stream
from ecg_recorder.brainflow_format import file_batches, encode_batch
from ecg_recorder.polar import decode, PmdLink
from test_brainflow import HAS_DRIVER

class PolarFixture:
    provenance='SIMULATED'
    label='Polar H10 fixture'
    identity={'family':'polar','serial':'fixture','model':'Polar H10','firmware':'fixture'}
    def __init__(self, *, reconnect=False):
        self.streams={'ecg':Stream(130,'int24le','uV'),'acc':Stream(25,'int16le','millig',3)}
        self.finished=asyncio.Event();self.originals={'ecg':[],'acc':[]};self.connections=0;self.reconnect=reconnect
    async def run(self,emit,ready):
        self.connections+=1
        await ready()
        for number in range(32):
            for key,kind,width,count,rate in [('ecg',0,3,13,130),('acc',2,2,5,25)]:
                values=([-8388608,-1,0,1,8388607] if key=='ecg' else [-32768,-1,0,1,32767])
                count=count if number%2==0 else count+1
                body=b''.join(values[i%5].to_bytes(width,'little',signed=True) for i in range(count*(1 if key=='ecg' else 3)))
                anchor=0x12345678abcdef00+number*100_000_000+self.connections*10_000_000_000
                packet=bytes([kind])+struct.pack('<Q',anchor)+bytes([0 if key=='ecg' else 1])+body
                b=decode(packet,self.streams);self.originals[key].append(b);emit(b)
            if number%8==0:await asyncio.sleep(.005)
        if self.reconnect and self.connections==1:raise ConnectionError('Fixture reconnect')
        self.finished.set();await asyncio.Event().wait()

@unittest.skipUnless(HAS_DRIVER,'Build custom BrainFlow drivers')
class PolarBrainFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_values_64bit_device_time_and_pmd_headers_are_exact(self):
        source=PolarFixture()
        with tempfile.TemporaryDirectory() as output:
            session=await PolarSession(output=Path(output),source=source).start()
            try:
                await session.wait_ready(4);await source.finished.wait()
            finally:await session.stop()
            checked=await session.check()
            self.assertEqual(checked['driver_to_file'],'PASS',checked)
            for key in source.streams:
                actual=[b for b,*_ in file_batches(session.path/f'{key}.tsv',key,'polar')]
                self.assertEqual(actual,source.originals[key])
            self.assertEqual(session.metadata['device_timestamp_anchor'],'last sample')
            self.assertEqual(session.metadata['ecg_units'],'uV')
            self.assertEqual(session.board_id,1002)
    async def test_polar_reconnect_keeps_independent_totals_and_clock_reset_visible(self):
        source=PolarFixture(reconnect=True)
        with tempfile.TemporaryDirectory() as output:
            session=await PolarSession(output=Path(output),source=source,retry_seconds=0).start()
            try:
                await source.finished.wait();await session.wait_ready(4)
            finally:await session.stop()
            result=await session.check()
            self.assertEqual(result['driver_to_file'],'PASS',result)
            self.assertEqual(len(session.segments),2)
            self.assertEqual(result['streams']['ecg']['timing']['segments'],2)
    async def test_native_rejects_mismatched_pmd_header_before_any_rows(self):
        import numpy as np
        from brainflow.board_shim import BoardShim,BrainFlowInputParams
        source=PolarFixture();batch=decode(bytes([0])+struct.pack('<Q',2**63+123)+b'\0\xff\xff\xff',source.streams)
        board=BoardShim(1002,BrainFlowInputParams());board.prepare_session();board.start_stream(1024)
        try:
            packet=bytearray(encode_batch(batch,0,0,1));struct.pack_into('<d',packet,8+20*8,0)
            with self.assertRaises(Exception):board.config_board_with_bytes(np.frombuffer(packet,dtype=np.uint8))
            self.assertEqual(json.loads(board.config_board('status'))['samples'],[0,0])
        finally:board.release_session()
    async def test_last_sample_anchor_uses_current_variable_batch_count(self):
        source=PolarFixture()
        async def run(emit,ready):
            await ready()
            end=1_000_000_000_000
            for count in (13,26,13):
                end+=count*1_000_000_000//130
                emit(decode(b'\0'+struct.pack('<Q',end)+b'\0'+b'\1\0\0'*count,source.streams))
            # Keep ACC enabled with one real-shaped frame so readiness is meaningful.
            emit(decode(b'\2'+struct.pack('<Q',end)+b'\1'+b'\0'*192,source.streams))
            source.finished.set();await asyncio.Event().wait()
        source.run=run
        with tempfile.TemporaryDirectory() as output:
            session=await PolarSession(output=Path(output),source=source).start()
            try:await source.finished.wait();await session.wait_ready(4)
            finally:await session.stop()
            result=await session.check()
            timing=result['streams']['ecg']['timing']
            self.assertEqual(timing['device_anchor_irregularities'],0,timing)
            self.assertEqual(timing['max_nominal_cumulative_phase_error_ms'],0,timing)

class PolarControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_fragmented_control_response_and_global_status(self):
        class Client:
            async def write_gatt_char(self,uuid,packet,response):
                kind=packet[1] if len(packet)>1 else 255
                link.control(None,bytearray([240,packet[0],kind,0,1,1,2]))
                link.control(None,bytearray([240,packet[0],kind,0,0,3]))
        link=PmdLink(Client(),lambda _:None)
        self.assertEqual(await link.command(5,None),b'\1\2\3')
    async def test_device_measurement_stop_is_visible(self):
        link=PmdLink(None,lambda _:None)
        link.streams={'ecg':Stream(130,'int24le','uV')}
        link.control(None,bytearray([1,2]))
        self.assertFalse(link.failure.done())
        link.control(None,bytearray([1,0]))
        self.assertIsInstance(link.failure.result(),ConnectionError)
