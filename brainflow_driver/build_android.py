"""Build the shared Movesense driver and BrainFlow Android package locally."""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

from check_android_package import check_package

JNA_SHA256='cf0b23a8c705e91ac43b1570c70c93068d0270844b48261428607a6352a82b25'


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--sdk-root',type=Path,required=True)
    p.add_argument('--ndk-root',type=Path)
    p.add_argument('--source',type=Path)
    p.add_argument('--abis',nargs='+',choices=('arm64-v8a','armeabi-v7a','x86','x86_64'),default=['arm64-v8a','x86_64'])
    p.add_argument('--jobs',type=int,default=2)
    args=p.parse_args()
    ndk=(args.ndk_root or args.sdk_root/'ndk/25.1.8937393').resolve()
    environment=dict(os.environ)
    if environment.get('JAVA_HOME'):
        environment['PATH']=str(Path(environment['JAVA_HOME'])/'bin')+os.pathsep+environment.get('PATH','')
    root=Path(__file__).resolve().parents[1]
    work=root/'.android-build/brainflow'
    command=[sys.executable,str(root/'brainflow_driver/build.py'),'--stage-only','--work-dir',str(work)]
    if args.source:command+=['--source',str(args.source.resolve())]
    subprocess.run(command,check=True,env=environment)
    source=work/'source';aar=root/'android/app/libs/brainflow-android.aar'
    # BrainFlow's fat JAR includes JNA 5.10.0 classes, but not Android binaries.
    dependencies=root/'.android-build/dependencies';dependencies.mkdir(parents=True,exist_ok=True)
    jna=dependencies/'jna-5.10.0.aar'
    if not jna.exists():
        urllib.request.urlretrieve('https://repo.maven.apache.org/maven2/net/java/dev/jna/jna/5.10.0/jna-5.10.0.aar',jna)
    if hashlib.sha256(jna.read_bytes()).hexdigest()!=JNA_SHA256:raise RuntimeError('Unexpected JNA Android dependency')
    shutil.rmtree(source/'tools/jniLibs',ignore_errors=True)
    command=[sys.executable,str(source/'tools/build_android_aar.py'),
        '--android-sdk-root',str(args.sdk_root.resolve()),'--android-api-level','android-31',
        '--output',str(aar),'--build-native','--allow-missing-abis','--abis',*args.abis,
        '--native-build-root',str(work/'build'),'--jobs',str(args.jobs)]
    command+=['--ndk-root',str(ndk)]
    for key in ('BUILD_OYMOTION_SDK','BUILD_SYNCHRONI_SDK','BUILD_ONNX','BUILD_TESTS','BUILD_BLUETOOTH','BUILD_PERIPHERY'):
        command+=['--cmake-define',f'{key}=OFF']
    command+=['--cmake-define','CMAKE_SHARED_LINKER_FLAGS=-Wl,-z,max-page-size=16384',
        '--cmake-define','ANDROID_STL=c++_static']
    subprocess.run(command,check=True,env=environment)
    # Upstream packages unstripped NDK output. Keep debug symbols outside the
    # distributable; they account for most of a debug APK's size.
    strip=next(ndk.glob('toolchains/llvm/prebuilt/*/bin/llvm-strip'))
    symbols=root/'.android-build/unstripped';symbols.mkdir(exist_ok=True,parents=True)
    with tempfile.TemporaryDirectory(dir=work) as temporary:
        package=Path(temporary)
        with zipfile.ZipFile(aar) as archive:archive.extractall(package)
        with zipfile.ZipFile(jna) as archive:
            for abi in args.abis:
                target=package/'jni'/abi/'libjnidispatch.so'
                target.write_bytes(archive.read(f'jni/{abi}/libjnidispatch.so'))
        actual={folder.name for folder in (package/'jni').iterdir() if folder.is_dir()}
        if actual!=set(args.abis):raise RuntimeError(f'Android ABI mismatch: expected {args.abis}, got {sorted(actual)}')
        for library in (package/'jni').glob('*/*.so'):
            saved=symbols/library.relative_to(package/'jni');saved.parent.mkdir(exist_ok=True,parents=True)
            shutil.copy2(library,saved)
            subprocess.run([str(strip),'--strip-unneeded',str(library)],check=True)
        staged=aar.with_suffix('.aar.partial')
        with zipfile.ZipFile(staged,'w',zipfile.ZIP_DEFLATED) as archive:
            for file in sorted(package.rglob('*')):
                if file.is_file():archive.write(file,file.relative_to(package))
        staged.replace(aar)
    check_package(aar,args.abis)
    assets=root/'.android-build/assets';assets.mkdir(exist_ok=True,parents=True)
    headers=root/'brainflow_driver'
    manifest={'upstream_commit':'915009afb0a0ea41095dc9cf90e28a99bef8c38f','brainflow':'5.24.0',
        'board_id':1003,'abis':args.abis,'aar_sha256':hashlib.sha256(aar.read_bytes()).hexdigest(),
        'jna':{'version':'5.10.0','aar_sha256':JNA_SHA256},
        'driver_files':{str(f.relative_to(headers)):hashlib.sha256(f.read_bytes()).hexdigest()
            for f in [*headers.glob('*.h'),*headers.joinpath('third_party').iterdir()]},
        'build_scripts':{name:hashlib.sha256((headers/name).read_bytes()).hexdigest()
            for name in ('build.py','build_android.py','android_ble_patches.py')},
        'android_files':{str(f.relative_to(root/'android')):hashlib.sha256(f.read_bytes()).hexdigest()
            for f in [*(root/'android/app/src').rglob('*'),root/'android/app/build.gradle.kts',
                root/'android/build.gradle.kts',root/'android/settings.gradle.kts',root/'android/gradle.properties',
                root/'android/gradle/wrapper/gradle-wrapper.properties',root/'android/gradle/wrapper/gradle-wrapper.jar'] if f.is_file()},
        'installed_tests':{name:re.findall(r'@Test(?:\([^)]*\))?\s+public\s+void\s+(\w+)\s*\(',
            (root/f'android/app/src/androidTest/java/org/ecghome/recorder/{name}.java').read_text())
            for name in ('StorageTest','NativeBoardTest','AppFlowTest','AndroidFaultTest')},
        'qualification':'Android build; physical phone qualification separate'}
    (assets/'driver-build.json').write_text(json.dumps(manifest,indent=2)+'\n')
    print(f'Built {aar}')

if __name__=='__main__':main()
