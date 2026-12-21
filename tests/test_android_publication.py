"""Prevent a changed or unqualified APK from replacing the phone download."""
import copy
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'brainflow_driver'))
from qualify_android import publish,sha


class AndroidPublicationTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name)
        self.apk=self.root/'candidate.apk';self.apk.write_bytes(b'qualified APK bytes')
        self.destination=self.root/'download'/'movesense.apk'
        self.destination.parent.mkdir();self.destination.write_bytes(b'last tested version')
        self.report={'passed':True,'apk_sha256':sha(self.apk),
            'native_package':{'abis':['arm64-v8a','x86_64']},'results':{}}
        for abi in self.report['native_package']['abis']:
            folder=self.root/abi;folder.mkdir()
            log=folder/'instrumentation.txt';log.write_text('OK (10 tests)\n')
            self.report['results'][abi]={'passed':True,'instrumentation_sha256':sha(log)}

    def test_exact_qualified_bytes_published_without_backup(self):
        publish(self.apk,self.report,self.destination,False)
        self.assertEqual(self.apk.read_bytes(),self.destination.read_bytes())
        self.assertEqual(str(self.destination),self.report['published'])
        self.assertFalse((self.root/'previous-download.apk').exists())
        self.assertFalse(self.destination.with_suffix('.apk.partial').exists())

    def test_failed_or_incomplete_qualification_keeps_previous_download(self):
        failed=copy.deepcopy(self.report);failed['passed']=False
        missing=copy.deepcopy(self.report);missing['results'].pop('arm64-v8a')
        failed_abi=copy.deepcopy(self.report);failed_abi['results']['arm64-v8a']['passed']=False
        for report in (failed,missing,failed_abi):
            with self.assertRaises(RuntimeError):publish(self.apk,report,self.destination,False)
            self.assertEqual(b'last tested version',self.destination.read_bytes())

    def test_changed_apk_or_evidence_keeps_previous_download(self):
        self.apk.write_bytes(b'untested rebuild')
        with self.assertRaises(RuntimeError):publish(self.apk,self.report,self.destination,False)
        self.apk.write_bytes(b'qualified APK bytes')
        (self.root/'arm64-v8a'/'instrumentation.txt').write_text('FAILURES!!!')
        with self.assertRaises(RuntimeError):publish(self.apk,self.report,self.destination,False)
        self.assertEqual(b'last tested version',self.destination.read_bytes())

    def test_symlink_cannot_replace_the_qualified_download(self):
        link=self.root/'linked.apk';link.symlink_to(self.destination)
        with self.assertRaises(RuntimeError):publish(self.apk,self.report,link,False)
        self.assertEqual(b'last tested version',self.destination.read_bytes())
