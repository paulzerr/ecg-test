"""Test the exact APK on an emulator in every packaged ABI before publishing it.

Run only when emulator installation, permission changes and app tests are authorized.
App-flow connection tests target a nonexistent address. Fault tests inject
synthetic transport events inside the app; no Bluetooth peripheral is emulated.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
import xml.etree.ElementTree as ET
import zipfile

from check_android_package import check_package
from android_folder_picker import select_folder
from qa import instrumentation_result

PACKAGE = "org.ecghome.recorder.test"
TEST_PACKAGE = PACKAGE + ".test"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def publish(apk: Path, report: dict, destination: Path, backup: bool) -> None:
    abis=report["native_package"]["abis"]
    if not report["passed"] or sha(apk)!=report["apk_sha256"] or set(report["results"])!=set(abis):
        raise RuntimeError("APK does not match a complete passing qualification")
    for abi in abis:
        result=report["results"][abi]
        log=apk.parent/abi/"instrumentation.txt"
        if not result["passed"] or sha(log)!=result["instrumentation_sha256"]:
            raise RuntimeError(f"Missing or changed qualification evidence for {abi}")
        if report.get("fault_checks_required"):
            faults=apk.parent/abi/"fault-checks.json"
            if not faults.is_file() or sha(faults)!=result.get("fault_checks_sha256"):
                raise RuntimeError(f"Missing or changed Android fault evidence for {abi}")
            archive=apk.parent/abi/"fault-evidence.tar"
            if not archive.is_file() or sha(archive)!=result.get("fault_archive_sha256"):
                raise RuntimeError(f"Missing or changed Android fault archive for {abi}")
    destination=destination.absolute()
    if destination.is_symlink():
        raise RuntimeError("Download must be a regular APK file, not a symlink")
    destination.parent.mkdir(parents=True,exist_ok=True)
    if destination.exists() and backup:shutil.copy2(destination,apk.parent/"previous-download.apk")
    staged=destination.with_suffix(".apk.partial")
    shutil.copy2(apk,staged)
    if sha(staged)!=report["apk_sha256"]:raise RuntimeError("APK changed while staging download")
    staged.replace(destination)
    report["published"]=str(destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--emulator")
    parser.add_argument("--apk", type=Path, help="Exact candidate to qualify; defaults to the current build output")
    parser.add_argument("--test-apk", type=Path, help="Matching instrumentation APK")
    parser.add_argument("--sdk-root", type=Path, help="Android SDK; defaults to the project SDK")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--publish-qualified", type=Path, help="Publish an unchanged completed qualification without rerunning tests")
    parser.add_argument("--publish", type=Path)
    parser.add_argument("--no-backup", action="store_true", help="User-authorized testing without backing up existing packages or data")
    args = parser.parse_args()
    if args.publish_qualified:
        if not args.publish:parser.error("--publish-qualified requires --publish")
        output=args.publish_qualified.resolve()
        report=json.loads((output/"qualification.json").read_text())
        publish(output/"candidate.apk",report,args.publish,not args.no_backup)
        (output/"qualification.json").write_text(json.dumps(report,indent=2)+"\n")
        print(f"Published previously qualified APK: {report['apk_sha256']}")
        return
    if not args.emulator or not args.output:parser.error("--emulator and --output are required for testing")
    root = Path(__file__).resolve().parents[1]
    output = args.output.resolve(); output.mkdir(parents=True, exist_ok=False)
    adb = [str((args.sdk_root or root / ".android-build/sdk") / "platform-tools/adb"), "-s", args.emulator]

    def command(*arguments, check=True, timeout=30, evidence=None):
        result = subprocess.run([*adb, *arguments], capture_output=True, timeout=timeout)
        if evidence is not None:evidence.write_bytes(result.stdout+result.stderr)
        if check and result.returncode:
            raise RuntimeError(result.stdout.decode(errors="replace") + result.stderr.decode(errors="replace"))
        return result.stdout

    if not args.emulator.startswith("emulator-") or command("shell", "getprop", "ro.kernel.qemu").strip() != b"1":
        raise RuntimeError("An Android emulator is required; refusing a physical phone")
    for _ in range(120):
        if command("shell", "getprop", "sys.boot_completed").strip() == b"1":
            break
        time.sleep(1)
    else:
        raise RuntimeError("Test emulator did not finish booting")
    apk = output / "candidate.apk"; test_apk = output / "instrumentation.apk"
    shutil.copy2(args.apk or root / "android/app/build/outputs/apk/debug/app-debug.apk", apk)
    shutil.copy2(args.test_apk or root / "android/app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk", test_apk)
    contents = check_package(apk)
    supported = command("shell", "getprop", "ro.product.cpu.abilist").decode().strip().split(",")
    if not set(contents["abis"]).issubset(supported):
        raise RuntimeError(f"Emulator supports {supported}; package requires {contents['abis']}")
    report = {"apk_sha256": sha(apk), "test_apk_sha256": sha(test_apk), "native_package": contents,
              "emulator": args.emulator, "results": {}, "passed": False,
              "contract_version":2,"fault_checks_required":True,"physical_sensor_commands": False}
    required_classes=("StorageTest", "NativeBoardTest", "AppFlowTest", "AndroidFaultTest")
    with zipfile.ZipFile(apk) as archive:
        manifest=json.loads(archive.read("assets/driver-build.json"))
    with zipfile.ZipFile(test_apk) as archive:
        if json.loads(archive.read("assets/driver-build.json"))!=manifest:
            raise RuntimeError("App and instrumentation came from different source builds")
    inventory=manifest.get('installed_tests',{})
    if set(inventory)!=set(required_classes):
        raise RuntimeError("APK lacks the complete installed-test inventory; rebuild it")
    expected_tests=[]
    for name in required_classes:
        tests=inventory[name]
        if not tests:raise RuntimeError(f"No declared installed tests for {name}")
        expected_tests.extend(tests)
    if len(set(expected_tests))!=len(expected_tests):
        raise RuntimeError("Installed test method names must be distinct across classes")
    report['expected_tests']=expected_tests

    def snapshot(folder):
        folder.mkdir(parents=True)
        for package in (PACKAGE, TEST_PACKAGE):
            target = folder / package; target.mkdir()
            (target / "package.txt").write_bytes(command("shell", "dumpsys", "package", package))
            paths = command("shell", "pm", "path", package, check=False).decode().splitlines()
            for index, path in enumerate(paths):
                command("pull", path.removeprefix("package:"), str(target / f"installed-{index}.apk"))
            if paths:
                (target / "internal.tar").write_bytes(command("exec-out", "run-as", package, "tar", "-cf", "-", "."))
                external = f"/sdcard/Android/data/{package}/files"
                listing = subprocess.run([*adb, "shell", "ls", "-d", external], capture_output=True, timeout=30)
                (target / "external-state.txt").write_bytes(listing.stdout + listing.stderr)
                if listing.returncode == 0:
                    # The ADB shell can read app external files; run-as may be
                    # denied by scoped storage even when those files exist.
                    (target / "external.tar").write_bytes(command("exec-out", "tar", "-cf", "-", "-C", external, "."))
                elif b"No such file or directory" not in listing.stderr:
                    raise RuntimeError(f"Could not capture original external files for {package}")
        (folder / "activity.txt").write_bytes(command("shell", "dumpsys", "activity", "activities"))
        (folder / "bluetooth.txt").write_bytes(command("shell", "dumpsys", "bluetooth_manager"))
        (folder / "screen.png").write_bytes(command("exec-out", "screencap", "-p"))
        (folder / "plan.json").write_text(json.dumps({"changes": ["Install candidate APK and test APK in selected ABI",
            "Stop only the test recorder before installation", "Exercise denied then granted Bluetooth permissions",
            "Run native and real activity/service tests against a nonexistent address"]}, indent=2))

    def hierarchy(file):
        remote = f"/data/local/tmp/ecg-qualification-{time.monotonic_ns()}.xml"
        exists = command("shell", "sh", "-c", f"test -e {remote} && echo exists", check=False)
        if exists.strip():
            raise RuntimeError("UI snapshot path already exists")
        file.with_suffix(".plan.json").write_text(json.dumps({"temporary_path": remote, "original": "absent"}))
        command("shell", "uiautomator", "dump", remote)
        xml = command("exec-out", "cat", remote).decode()
        file.write_text(xml)
        command("shell", "rm", remote)
        return ET.fromstring(xml)

    def tap(node):
        x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.get("bounds")))
        command("shell", "input", "tap", str((x1+x2)//2), str((y1+y2)//2))

    try:
        for abi in contents["abis"]:
            case = output / abi; case.mkdir()
            if not args.no_backup:snapshot(case / "before-install")
            print(f"Installing and qualifying {abi}", flush=True)
            command("shell", "am", "force-stop", PACKAGE)
            command("install", "-r", "--abi", abi, str(apk))
            command("install", "-r", str(test_apk))
            package = command("shell", "dumpsys", "package", PACKAGE).decode()
            (case / "installed-package.txt").write_text(package)
            if f"primaryCpuAbi={abi}" not in package:
                raise RuntimeError(f"Installed process architecture is not {abi}")
            select_folder(adb,case/"recording-folder")
            if not args.no_backup:snapshot(case / "before-permissions")
            for permission in ("BLUETOOTH_SCAN", "BLUETOOTH_CONNECT"):
                command("shell", "pm", "revoke", PACKAGE, "android.permission." + permission)
            command("shell", "am", "start", "-W", "-f", "0x10008000", "-n", PACKAGE + "/org.ecghome.recorder.MainActivity")
            ui = hierarchy(case / "permission-before.xml")
            tap(next(n for n in ui.iter("node") if n.get("resource-id") == PACKAGE + ":id/connect"))
            ui = hierarchy(case / "permission-dialog.xml")
            deny = next((n for n in ui.iter("node") if n.get("resource-id", "").rsplit("/", 1)[-1]
                         in ("permission_deny_button", "permission_deny_and_dont_ask_again_button")), None)
            if deny is not None:
                tap(deny)
            # A prior permanent denial returns directly to the same app message.
            ui = hierarchy(case / "permission-denied.xml")
            if not any(n.get("text", "").startswith("Bluetooth permission required") for n in ui.iter("node")):
                raise RuntimeError("Permission denial did not produce the expected app message")
            (case / "permission-denied.png").write_bytes(command("exec-out", "screencap", "-p"))
            for permission in ("BLUETOOTH_SCAN", "BLUETOOTH_CONNECT"):
                command("shell", "pm", "grant", PACKAGE, "android.permission." + permission)
            if int(command("shell", "getprop", "ro.build.version.sdk")) >= 33:
                command("shell", "pm", "grant", PACKAGE, "android.permission.POST_NOTIFICATIONS")
            # Each ABI must generate its own fresh synthetic evidence. Files from
            # an earlier instrumentation process cannot satisfy this run.
            command("shell", "run-as", PACKAGE, "rm", "-rf", "files/qa-faults")
            try:
                log = command("shell", "am", "instrument", "-w", "-r", "-e", "expected_abi", abi,
                              "-e", "class", "org.ecghome.recorder.StorageTest,org.ecghome.recorder.NativeBoardTest,org.ecghome.recorder.AppFlowTest,org.ecghome.recorder.AndroidFaultTest",
                              TEST_PACKAGE + "/androidx.test.runner.AndroidJUnitRunner", timeout=900,
                              evidence=case / "instrumentation.txt")
            except subprocess.TimeoutExpired as failure:
                (case / "instrumentation.txt").write_bytes(failure.stdout or b"")
                command("shell", "am", "force-stop", PACKAGE, check=False)
                raise
            finally:
                archive_path=case / "fault-evidence.tar"
                original_failure=sys.exc_info()[0] is not None
                try:
                    collected=subprocess.run([*adb,"exec-out","run-as",PACKAGE,"tar","-cf","-","files/qa-faults"],
                                             capture_output=True,timeout=60)
                    archive_path.write_bytes(collected.stdout)
                    (case / "fault-collection.stderr").write_bytes(collected.stderr)
                    if collected.returncode:raise RuntimeError(f"Fault collection failed: {collected.stderr.decode(errors='replace')}")
                except Exception as failure:
                    (case / "fault-collection-error.txt").write_text(str(failure))
                    if not original_failure:raise
            (case / "instrumentation.txt").write_bytes(log)
            text = log.decode(errors="replace")
            completed=instrumentation_result(text,expected_tests)
            summary=re.search(r"OK \((\d+) tests?\)",text)
            if summary is None or completed['tests']<18 or "FAILURES!!!" in text:
                raise RuntimeError(f"Device tests failed for {abi}:\n{text}")
            for name in required_classes:
                if f"INSTRUMENTATION_STATUS: class=org.ecghome.recorder.{name}" not in text:
                    raise RuntimeError(f"Missing installed-app test class: {name}")
            evidence=case / "fault-evidence";evidence.mkdir()
            with tarfile.open(archive_path) as archive:
                for member in archive:
                    parts=Path(member.name).parts
                    if parts[:2]!=("files", "qa-faults") or any(p in ("..", "") for p in parts):
                        raise RuntimeError("Unexpected fault evidence archive path")
                    if member.isdir():continue
                    if not member.isfile():raise RuntimeError("Fault evidence archive contains a non-file")
                    target=evidence.joinpath(*parts[2:])
                    target.parent.mkdir(parents=True,exist_ok=True)
                    source=archive.extractfile(member)
                    if source is None:raise RuntimeError("Unreadable fault evidence file")
                    with source,target.open("wb") as destination:shutil.copyfileobj(source,destination)
            fault_log=case / "fault-checks.log"
            with fault_log.open("wb") as handle:
                subprocess.run([sys.executable,str(root / "brainflow_driver/qa_android_faults.py"),str(evidence),
                                "--output",str(case / "fault-checks.json")],stdout=handle,stderr=subprocess.STDOUT,
                               check=True,timeout=120)
            faults=json.loads((case / "fault-checks.json").read_text())
            if not faults.get('passed'):raise RuntimeError(f"Independent Android fault checks failed for {abi}")
            report["results"][abi] = {"permission_denial": "PASS", "device_tests": int(summary[1]),
                "instrumentation_sha256": sha(case / "instrumentation.txt"),
                "fault_checks_sha256":sha(case / "fault-checks.json"),
                "fault_archive_sha256":sha(case / "fault-evidence.tar"),"passed": True}
            print(f"{abi}: permission-denial flow and all {summary[1]} installed-app tests passed", flush=True)
        if sha(apk) != report["apk_sha256"]:
            raise RuntimeError("Candidate changed during qualification")
        report["passed"] = True
        if args.publish:
            publish(apk,report,args.publish,not args.no_backup)
    except Exception as failure:
        report["error"] = str(failure)
        raise
    finally:
        (output / "qualification.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
