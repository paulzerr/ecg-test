import json
from pathlib import Path
import struct
import tempfile
import unittest
import zipfile

from brainflow_driver.check_android_package import check_package, MACHINES, REQUIRED


class AndroidPackageTests(unittest.TestCase):
    def package(self, *, omit=None, machine=None, actual=("arm64-v8a", "x86_64")):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        path=Path(folder.name)/'app.apk'
        with zipfile.ZipFile(path,'w') as archive:
            archive.writestr('assets/driver-build.json',json.dumps({'abis':['arm64-v8a','x86_64']}))
            for abi in actual:
                for library in REQUIRED:
                    if (abi,library)==omit:continue
                    header=bytearray(20);header[:6]=b'\x7fELF\x02\x01'
                    struct.pack_into('<H',header,18,machine or MACHINES[abi])
                    archive.writestr(f'lib/{abi}/{library}',header)
        return path

    def test_complete_native_dependencies(self):
        self.assertEqual(check_package(self.package())['abis'],['arm64-v8a','x86_64'])

    def test_missing_jna_on_either_architecture_blocks_the_apk(self):
        for abi in ('arm64-v8a','x86_64'):
            with self.subTest(abi=abi),self.assertRaisesRegex(ValueError,'libjnidispatch'):
                check_package(self.package(omit=(abi,'libjnidispatch.so')))

    def test_library_for_wrong_cpu_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'Incorrect native architecture'):
            check_package(self.package(machine=3))

    def test_missing_architecture_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'Native architectures'):
            check_package(self.package(actual=('x86_64',)))
