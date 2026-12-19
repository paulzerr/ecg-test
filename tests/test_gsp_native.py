"""Compile shared C++ decoder; compare exact frames/hashes with the Python reference."""
import hashlib
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from ecg_recorder.movesense import GspFrames
from ecg_recorder.model import Batch
from ecg_recorder.brainflow_format import encode_batch, fingerprint

ROOT=Path(__file__).resolve().parents[1]

@unittest.skipUnless(shutil.which('c++'),'C++ compiler required for native protocol tests')
class NativeGspTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder=tempfile.TemporaryDirectory()
        cls.executable=Path(cls.folder.name)/'gsp-runner'
        subprocess.run(['c++','-std=c++11','-Wall','-Wextra','-Werror','-O2',
            '-I',str(ROOT/'brainflow_driver'),str(ROOT/'tests/gsp_cpp_runner.cpp'),
            '-o',str(cls.executable)],check=True,capture_output=True,text=True)
    @classmethod
    def tearDownClass(cls):cls.folder.cleanup()
    def run_cpp(self,commands):
        return subprocess.run([str(self.executable)],input='\n'.join(commands)+'\n',capture_output=True,text=True,check=True).stdout.splitlines()
    def test_fragmented_interleaved_native_words_and_clocks_match_python(self):
        frames=GspFrames();frames.profiles={6:(('ecg',),16),7:(('acc',),8)}
        commands=['profile 6 0 16','profile 7 1 8'];expected=['OK','OK'];indices={'ecg':0,'acc':0};numbers={'ecg':0,'acc':0}
        packets=[]
        for number in range(10):
            ecg=b'\2\6'+struct.pack('<I16i',0xffffff00+number,*[i-8 for i in range(16)])
            acc=b'\2\7'+struct.pack('<I24I',number*80,*([0x80000000,0x7f800000,0x7fc01234]*8))
            packets.extend((ecg[:27],acc[:31],b'\3\6'+ecg[27:],b'\3\7'+acc[31:]))
        for n,packet in enumerate(packets):
            mono,utc=10_000_000_000+n,2**60+n
            commands.append(f'data {mono} {utc} 2 {packet.hex()}')
            with patch('time.monotonic_ns',return_value=mono),patch('time.time_ns',return_value=utc):
                decoded=frames.feed(packet)
            if not decoded:expected.append('PENDING')
            else:
                b=decoded[0];index,number=indices[b.stream],numbers[b.stream]
                expected.append('BATCH '+hashlib.sha256(fingerprint(b,index,number,2)).hexdigest()+' '+encode_batch(b,index,number,2).hex())
                indices[b.stream]+=b.count;numbers[b.stream]+=1
        self.assertEqual(self.run_cpp(commands),expected)
    def test_malformed_fragment_shapes_fail_explicitly(self):
        self.assertEqual(self.run_cpp(['profile 6 0 16','data 1 2 1 030661',
            'data 1 2 1 020661','data 1 2 1 020661',
            'data 1 2 1 0306'+'00'*100]),['OK','ERROR','PENDING','ERROR','ERROR'])
    def test_motion_counts_at_every_supported_setting(self):
        for count in (1,2,4,8):
            data=bytes(range(count*12));packet=b'\2\7'+struct.pack('<I',100)+data
            b=Batch('acc',data,count,100,'movesense_uptime_ms_batch_first_anchor',123,456,b'\7'+struct.pack('<I',100))
            actual=self.run_cpp([f'profile 7 1 {count}',f'data 123 456 1 {packet.hex()}'])
            self.assertEqual(actual[-1],'BATCH '+hashlib.sha256(fingerprint(b,0,0,1)).hexdigest()+' '+encode_batch(b,0,0,1).hex())
