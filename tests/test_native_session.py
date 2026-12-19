"""Full C++ acquisition with a test-only BLE transport, real BrainFlow/files/checker."""
import json
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.util import find_spec

ROOT=Path(__file__).resolve().parents[1]
SPEC=find_spec('brainflow')
BUILD=Path(SPEC.origin).parent/'lib/movesense-build.json' if SPEC else Path('/nonexistent')
HAS_NATIVE=BUILD.exists() and json.loads(BUILD.read_text()).get('board_ids',{}).get('movesense_native')==1003

@unittest.skipUnless(HAS_NATIVE and shutil.which('c++'),'Build the native driver and install a C++ compiler')
class NativeSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder=tempfile.TemporaryDirectory();cls.root=Path(cls.folder.name)
        (cls.root/'lib').mkdir()
        shutil.copy2(BUILD.parent/'libBoardController.so',cls.root/'lib/libBoardController.so')
        subprocess.run(['c++','-std=c++11','-shared','-fPIC','-pthread','-O1','-Wall','-Wextra','-Werror',
            '-I',str(ROOT/'.brainflow-build/source/third_party/SimpleBLE/simplecble/include'),
            str(ROOT/'tests/fake_simpleble.cpp'),'-o',str(cls.root/'lib/libsimpleble-c.so')],check=True,capture_output=True,text=True)
    @classmethod
    def tearDownClass(cls):cls.folder.cleanup()
    def run_case(self,mode):
        output=self.root/mode;output.mkdir()
        env=dict(os.environ,GSP_TEST_MODE=mode,GSP_TEST_COMMAND_LOG=str(output/'commands.log'))
        result=subprocess.run([sys.executable,str(ROOT/'tests/native_session_case.py'),str(self.root),str(output),mode],
            capture_output=True,text=True,env=env,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+'\n'+result.stderr)
        return json.loads((output/'result.json').read_text()),(output/'commands.log')
    def test_native_discovery_commands_readiness_stop_and_exact_files(self):self.run_case('good')
    def test_fragmented_native_radio_data_uses_original_first_receipt(self):self.run_case('fragmented')
    def test_native_ecg_only(self):self.run_case('ecgonly')
    def test_native_disconnect_reconnect_keeps_segments(self):self.run_case('disconnect')
    def test_missing_acc_never_reports_recording(self):self.run_case('silentacc')
    def test_stop_during_discovery_retry(self):self.run_case('absent')
    def test_control_write_failure_stops_cleanly(self):self.run_case('write_fail')
    def test_native_status_and_stop_deadline_survive_blocked_stock_writer(self):self.run_case('blockedwriter')
    def test_malformed_native_packet_fails_and_preserves_prefix(self):self.run_case('malformed')
    def test_queue_exhaustion_fails_explicitly(self):self.run_case('flood')
    def test_original_state_read_failure_never_enables_notifications(self):
        report,commands=self.run_case('cccd_fail');self.assertFalse(commands.exists())
        self.assertIn('Original notification state',report['error'])
    def test_wrong_sensor_identity_never_subscribes(self):
        report,commands=self.run_case('wrong_identity')
        self.assertFalse(any(bytes.fromhex(line)[0]==1 for line in commands.read_text().splitlines()))
    def test_rejected_resource_does_not_reset_or_subscribe(self):
        report,commands=self.run_case('status429')
        self.assertIn('non-200',report['error'])
        self.assertFalse(any(bytes.fromhex(line)[0] in (1,7) for line in commands.read_text().splitlines()))
    def test_partial_subscription_is_closed_and_never_reported_complete(self):self.run_case('acc_start_fail')

    def test_native_local_options_and_rate_validation_do_not_start_bluetooth(self):
        from brainflow.board_shim import BoardShim, BrainFlowInputParams
        params=BrainFlowInputParams()
        params.other_info=json.dumps({'evidence_folder':str(self.root)})
        board=BoardShim(1003,params)
        board.prepare_session()
        try:
            for rates in ({'ecg_rate':512.5,'acc_rate':104},{'ecg_rate':512,'acc_rate':0.5},
                          {'ecg_rate':0,'acc_rate':104},{'ecg_rate':512,'acc_rate':-1}):
                with self.subTest(rates=rates),self.assertRaises(Exception):
                    board.config_board(json.dumps(rates))
            board.config_board('{"ecg_rate":512,"acc_rate":0}')
            status=json.loads(board.config_board('status'))
            self.assertEqual(status['attempt_count'],0)
            self.assertEqual(status['samples'],[0,0])
        finally:board.release_session()
