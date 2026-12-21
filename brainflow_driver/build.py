"""Build the Movesense board into a local BrainFlow 5.24.0 installation.

    python brainflow_driver/build.py --source references/brainflow-evaluation/source

Board registration and BLE helper extensions are added; BrainFlow's writer is unchanged.
"""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile

from android_ble_patches import patch_android_ble

VERSION = "5.24.0"
COMMIT = "915009afb0a0ea41095dc9cf90e28a99bef8c38f"


def write_source(path: Path, text: str) -> None:
    if not path.exists() or path.read_text() != text:
        path.write_text(text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Existing upstream git checkout; working changes are ignored")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--work-dir", type=Path, help="Separate staging/build directory")
    parser.add_argument("--stage-only", action="store_true", help="Prepare patched source without building/installing")
    args = parser.parse_args()
    if sys.platform != "linux" or sys.byteorder != "little":
        raise RuntimeError("This installer currently supports little-endian Linux only")
    if sys.prefix == sys.base_prefix:
        raise RuntimeError("Activate a project virtual environment before installing the driver")
    from importlib.metadata import version
    if version("brainflow") != VERSION:
        raise RuntimeError(f"Install brainflow=={VERSION} in this interpreter first")
    root = Path(__file__).resolve().parents[1]
    work = args.work_dir.resolve() if args.work_dir else root / ".brainflow-build"
    work.mkdir(exist_ok=True, parents=True)
    upstream = args.source.resolve() if args.source else work / "upstream"
    if not upstream.exists():
        subprocess.run(["git", "clone", "--depth", "1", "--branch", VERSION,
                        "https://github.com/brainflow-dev/brainflow.git", str(upstream)], check=True)
    commit = subprocess.check_output(["git", "-C", str(upstream), "rev-parse", VERSION]).decode().strip()
    if commit != COMMIT:
        raise RuntimeError(f"Unexpected upstream {commit}; expected {COMMIT}")
    source = work / "source"
    if not source.exists():
        archive = subprocess.check_output(["git", "-C", str(upstream), "archive", COMMIT])
        source.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive)) as files:
            files.extractall(source, filter="data")
    header = Path(__file__).with_name("movesense_board.h")
    headers = [header, *[header.with_name(name) for name in
        ("checked_board.h", "polar_board.h", "gsp_protocol.h", "gsp_diagnostics.h", "movesense_native.h")]]
    for file in headers:
        shutil.copy2(file, source / "src/board_controller/inc" / file.name)
    third_party = header.parent / "third_party"
    shutil.copytree(third_party, source / "src/board_controller/inc/third_party", dirs_exist_ok=True)
    # Extend upstream's existing dynamic/static BLE bridge with the C APIs
    # needed for discovery results and capturing notification state before writes.
    extensions = [
        ("const char *", "gsp_simpleble_last_error", "void", "", '"SimpleBLE error detail unavailable"'),
        ("size_t", "simpleble_adapter_scan_get_results_count", "simpleble_adapter_t handle", "handle", "0"),
        ("simpleble_peripheral_t", "simpleble_adapter_scan_get_results_handle",
         "simpleble_adapter_t handle, size_t index", "handle, index", "nullptr"),
        ("simpleble_err_t", "simpleble_peripheral_read_descriptor",
         "simpleble_peripheral_t handle, simpleble_uuid_t service, simpleble_uuid_t characteristic, "
         "simpleble_uuid_t descriptor, uint8_t **data, size_t *data_length",
         "handle, service, characteristic, descriptor, data, data_length", "SIMPLEBLE_FAILURE"),
    ]
    ble_header_path = "src/board_controller/inc/ble_lib_board.h"
    ble_cpp_path = "src/board_controller/ble_lib_board.cpp"
    def upstream_text(path: str) -> str:
        return subprocess.check_output(["git", "-C", str(upstream), "show", f"{COMMIT}:{path}"]).decode()
    # Android folder grants provide handles; reopening them with fopen(O_CREAT)
    # is blocked by SELinux. Keep BrainFlow's writer, duplicate the granted FD.
    path = "src/board_controller/file_streamer.cpp"
    original = upstream_text(path)
    anchor = "    fp = fopen (file, file_mode);"
    if original.count(anchor) != 1:raise RuntimeError("Unexpected BrainFlow file writer")
    replacement = r'''#ifdef __ANDROID__
    if (strncmp (file, "/proc/self/fd/", 14) == 0)
    {
        char *end = nullptr;
        errno = 0;
        long number = strtol (file + 14, &end, 10);
        if (errno || end == file + 14 || *end || number < 0 || number > INT_MAX)
            return (int)BrainFlowExitCodes::INVALID_ARGUMENTS_ERROR;
        int descriptor = dup ((int)number);
        if (descriptor < 0) return (int)BrainFlowExitCodes::GENERAL_ERROR;
        if (file_mode[0] == 'w' &&
            (ftruncate (descriptor, 0) || lseek (descriptor, 0, SEEK_SET) < 0))
        {
            close (descriptor);
            return (int)BrainFlowExitCodes::GENERAL_ERROR;
        }
        fp = fdopen (descriptor, file_mode);
        if (!fp) close (descriptor);
    }
    else
#endif
    fp = fopen (file, file_mode);'''
    write_source(source / path, '#ifdef __ANDROID__\n#include <unistd.h>\n#include <stdlib.h>\n#include <errno.h>\n#include <limits.h>\n#endif\n' + original.replace(anchor, replacement))
    # Keep the actual OS exception across the C API's success/failure boundary.
    capi = source / "third_party/SimpleBLE/simplecble/src"
    write_source(capi / "gsp_error.h", '''#pragma once
#include <exception>
#include <string>
#include <simplecble/export.h>
extern thread_local std::string gsp_error;
extern "C" SIMPLECBLE_EXPORT const char *gsp_simpleble_last_error(void);
''')
    original = upstream_text("third_party/SimpleBLE/simplecble/src/simplecble.cpp")
    write_source(capi / "simplecble.cpp", '#include "gsp_error.h"\n' + original + '''
thread_local std::string gsp_error;
extern "C" const char *gsp_simpleble_last_error(void) { return gsp_error.c_str(); }
''')
    # Resolve app bridge classes while called from Java, before native workers
    # attach with only Android's boot class loader available to FindClass.
    advanced = "third_party/SimpleBLE/simpleble/src/frontends/base/Advanced.cpp"
    original = upstream_text(advanced).replace('#include "simplejni/VM.hpp"',
        '#include "simplejni/VM.hpp"\n#include "simplejni/Registry.hpp"')
    original = original.replace('void set_jvm(JavaVM* jvm) { SimpleJNI::VM::jvm(jvm); }',
        'void set_jvm(JavaVM* jvm) { SimpleJNI::VM::jvm(jvm); SimpleJNI::Registrar::get().preload(SimpleJNI::VM::env()); }')
    write_source(source / advanced, original)
    patch_android_ble(source, upstream_text, write_source)
    for file, names in (("adapter.cpp", ("scan_start", "scan_stop")),
                        ("peripheral.cpp", ("connect", "disconnect", "read_descriptor", "notify", "unsubscribe", "write_request"))):
        original = upstream_text(f"third_party/SimpleBLE/simplecble/src/{file}")
        for name in names:
            prefix = "adapter" if file == "adapter.cpp" else "peripheral"
            pattern = rf"simpleble_err_t simpleble_{prefix}_{name}\(.*?\n\}}"
            match = re.search(pattern, original, re.DOTALL)
            if not match or match[0].count("catch (...)") != 1:
                raise RuntimeError(f"Unexpected SimpleBLE C API: {prefix}_{name}")
            function = match[0].replace("{\n", '{\n    gsp_error.clear();\n', 1)
            function = function.replace("catch (...) {", '''catch (const std::exception& failure) {
        gsp_error = failure.what();
        return SIMPLEBLE_FAILURE;
    } catch (...) {
        gsp_error = "Unknown SimpleBLE exception";''')
            original = original[:match.start()] + function + original[match.end():]
        write_source(capi / file, '#include "gsp_error.h"\n' + original)
    for backend, namespace, filename in (("linux", "SimpleBluez", "AdapterLinux.cpp"),
                                          ("linux_legacy", "SimpleBluezLegacy", "AdapterLinuxLegacy.cpp")):
        path = f"third_party/SimpleBLE/simpleble/src/backends/{backend}/{filename}"
        original = upstream_text(path)
        original = original.replace("    adapter_->discovery_start();", f'''    {namespace}::Adapter1::DiscoveryFilter filter;
    filter.Transport = {namespace}::Adapter1::DiscoveryFilter::TransportType::LE;
    filter.DuplicateData = false;
    adapter_->discovery_filter(filter);
    is_scanning_ = true;
    try {{ adapter_->discovery_start(); }}
    catch (...) {{ is_scanning_ = false; throw; }}''')
        original = original.replace("    // TODO: Does a discovery filter need to be set?\n", "")
        original = original.replace("    SAFE_CALLBACK_CALL(this->_callback_on_scan_start);\n    is_scanning_ = true;",
                                    "    SAFE_CALLBACK_CALL(this->_callback_on_scan_start);")
        write_source(source / path, original)
    # Use the system D-Bus library, including when Python runs inside Conda.
    write_source(source / "third_party/SimpleBLE/cmake/find/FindDBus1.cmake", '''find_package(PkgConfig REQUIRED)
pkg_search_module(PC_DBUS REQUIRED dbus-1)
set(DBus1_LIBRARIES dbus-1)
set(DBus1_INCLUDE_DIRS ${PC_DBUS_INCLUDE_DIRS})
if(NOT TARGET dbus-1)
add_library(dbus-1 SHARED IMPORTED GLOBAL)
set_target_properties(dbus-1 PROPERTIES IMPORTED_LOCATION "${PC_DBUS_LINK_LIBRARIES}"
    INTERFACE_INCLUDE_DIRECTORIES "${PC_DBUS_INCLUDE_DIRS}")
endif()
set(DBus1_FOUND ${PC_DBUS_FOUND})
''')
    ble_header, ble_cpp = upstream_text(ble_header_path), upstream_text(ble_cpp_path)
    declarations = ""
    for result, name, arguments, values, failure in extensions:
        declarations += f"    {result} {name} ({arguments});\n"
        # decltype uses upstream's exact C signature, including pointer levels.
        ble_cpp += f'''\n{result} BLELibBoard::{name} ({arguments})
{{
#ifndef STATIC_SIMPLEBLE
    std::lock_guard<std::mutex> lock (BLELibBoard::mutex);
    if (!dll_loader) return {failure};
    auto function = reinterpret_cast<decltype (&::{name})> (dll_loader->get_address ("{name}"));
    return function ? function ({values}) : {failure};
#else
    return ::{name} ({values});
#endif
}}
'''
    write_source(source / ble_header_path, ble_header.replace("protected:\n", "protected:\n" + declarations))
    # Dynamic builds do not generate SimpleBLE's export header. Declare only the
    # existing C signatures here; static builds include upstream's full headers.
    c_signatures = '\n'.join(f'{result} {name} ({arguments});' for result, name, arguments, _, _ in extensions)
    write_source(source / ble_cpp_path, '#include "simplecble/types.h"\nextern "C" {\n' + c_signatures + '\n}\n' + ble_cpp)
    controller = source / "src/board_controller/board_controller.cpp"
    original = subprocess.check_output(["git", "-C", str(upstream), "show",
                                       f"{COMMIT}:src/board_controller/board_controller.cpp"]).decode()
    write_source(controller, original.replace('#include "board.h"', '#include "board.h"\n#include "movesense_board.h"\n#include "polar_board.h"\n#include "movesense_native.h"')
                          .replace("case BoardIds::PLAYBACK_FILE_BOARD:",
                                   "case static_cast<BoardIds> (1001):\n"
                                   "            board = std::make_shared<MovesenseBoard> (params);\n"
                                   "            break;\n        case static_cast<BoardIds> (1002):\n"
                                   "            board = std::make_shared<PolarBoard> (params);\n"
                                   "            break;\n        case static_cast<BoardIds> (1003):\n"
                                   "            board = std::make_shared<MovesenseNativeBoard> (params);\n"
                                   "            break;\n        case BoardIds::PLAYBACK_FILE_BOARD:"))
    description = source / "src/board_controller/brainflow_boards.cpp"
    original = subprocess.check_output(["git", "-C", str(upstream), "show",
                                       f"{COMMIT}:src/board_controller/brainflow_boards.cpp"]).decode()
    additions = ""
    for board_id, name, rates, rows in [(1001, "MovesenseHost", (512, 104), 19),
                                        (1002, "PolarH10Host", (130, 25), 23),
                                        (1003, "MovesenseGSP", (512, 104), 19)]:
      for preset, rate, channels in [("default", rates[0], '"ecg_channels", {1}'),
                                      ("auxiliary", rates[1], '"accel_channels", {1, 2, 3}')]:
        others = ",".join(str(i) for i in [*range(4,17), *range(19,rows)])
        additions += f'''    brainflow_boards_json["boards"]["{board_id}"]["{preset}"] = {{
        {{"name", "{name}"}}, {{"sampling_rate", {rate}}},
        {{"package_num_channel", 0}}, {{{channels}}},
        {{"other_channels", {{{others}}}}},
        {{"timestamp_channel", 17}}, {{"marker_channel", 18}}, {{"num_rows", {rows}}}}};
'''
    anchor = "}\n\nBrainFlowBoards boards_struct;"
    if original.count(anchor) != 1:
        raise RuntimeError("Unexpected upstream board registry")
    write_source(description, original.replace(anchor, additions + anchor))
    # Bindings share the C++ driver; only enum registration is language-specific.
    registrations = [
        ("src/utils/inc/brainflow_constants.h", "    NO_BOARD = -100,", "    {} = {},"),
        ("python_package/brainflow/board_shim.py", "    NO_BOARD = -100", "    {} = {}"),
        ("java_package/brainflow/src/main/java/brainflow/BoardIds.java", "    NO_BOARD (-100),", "    {} ({}),"),
        ("csharp_package/brainflow/brainflow/board_controller_library.cs", "        NO_BOARD = -100,", "        {} = {},"),
        ("nodejs_package/brainflow/brainflow.types.ts", "    NO_BOARD = -100,", "    {} = {},"),
        ("matlab_package/brainflow/BoardIds.m", "        NO_BOARD(-100)", "        {}({})"),
        ("julia_package/brainflow/src/board_shim.jl", "    NO_BOARD = -100", "    {} = {}"),
        ("swift_package/Sources/BrainFlow/BrainFlowEnums.swift", "    case NO_BOARD = -100", "    case {} = {}"),
        ("rust_package/brainflow/src/ffi/constants.rs", "    NoBoard = -100,", "    {} = {},"),
    ]
    for path, anchor, template in registrations:
        original = upstream_text(path)
        if original.count(anchor) != 1:
            raise RuntimeError(f"Unexpected binding enum in {path}")
        names = ("MovesenseHostBoard", "PolarH10HostBoard", "MovesenseGspBoard") if path.startswith("rust") else (
            "MOVESENSE_HOST_BOARD", "POLAR_H10_HOST_BOARD", "MOVESENSE_GSP_BOARD")
        addition = "\n".join(template.format(name, number) for name, number in zip(names, (1001, 1002, 1003)))
        write_source(source / path, original.replace(anchor, anchor + "\n" + addition))
    if args.stage_only:
        print(f"Staged Movesense BrainFlow source at {source}")
        return
    build = work / "build"
    environment = dict(os.environ, PKG_CONFIG_PATH="")
    environment["PKG_CONFIG_LIBDIR"] = subprocess.check_output(
        ["/usr/bin/pkg-config", "--variable=pc_path", "pkg-config"], env=environment, text=True).strip()
    subprocess.run(["cmake", "-S", str(source), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
                    f"-DBRAINFLOW_VERSION={VERSION}", "-DBRAINFLOW_COPY_TO_PACKAGE_DIRS=OFF",
                    "-DBUILD_BLE=ON", "-DPKG_CONFIG_EXECUTABLE=/usr/bin/pkg-config",
                    *[f"-D{name}=OFF" for name in ("BUILD_BLUETOOTH", "BUILD_ONNX",
                      "BUILD_OYMOTION_SDK", "BUILD_SYNCHRONI_SDK", "BUILD_PERIPHERY", "BUILD_TESTS")]], check=True, env=environment)
    subprocess.run(["cmake", "--build", str(build), "--target", "BoardController",
                    "simplecble", "--parallel", str(args.jobs)], check=True, env=environment)
    import brainflow
    destination = Path(brainflow.__file__).parent / "lib/libBoardController.so"
    library = source / "compiled/libBoardController.so"
    temporary = destination.with_suffix(".so.partial")
    shutil.copy2(library, temporary)
    temporary.replace(destination)
    ble_destination = destination.with_name("libsimpleble-c.so")
    temporary = ble_destination.with_suffix(".so.partial")
    shutil.copy2(source / "compiled/libsimpleble-c.so", temporary)
    temporary.replace(ble_destination)
    # Install enum names into the pinned Python wheel without changing its API.
    shim = destination.parent.parent / "board_shim.py"
    text = shim.read_text()
    names = ("MOVESENSE_HOST_BOARD", "POLAR_H10_HOST_BOARD", "MOVESENSE_GSP_BOARD")
    for name in names:
        text = "\n".join(line for line in text.split("\n") if not line.strip().startswith(name + " ="))
    anchor = "    NO_BOARD = -100"
    if text.count(anchor) != 1:
        raise RuntimeError("Unexpected installed Python board enum")
    additions = "\n".join(f"    {name} = {number}" for name, number in zip(names, (1001, 1002, 1003)))
    write_source(shim, text.replace(anchor, anchor + "\n" + additions))
    (destination.parent / "movesense-build.json").write_text(json.dumps({
        "upstream_commit": COMMIT, "brainflow": VERSION, "board_id": 1001,
        "driver_sha256": hashlib.sha256(header.read_bytes()).hexdigest(),
        "driver_files": {str(file.relative_to(header.parent)): hashlib.sha256(file.read_bytes()).hexdigest()
                         for file in [*headers, *third_party.iterdir()]},
        "build_scripts": {name: hashlib.sha256((header.parent / name).read_bytes()).hexdigest()
                          for name in ("build.py", "android_ble_patches.py")},
        "board_ids": {"movesense": 1001, "polar": 1002, "movesense_native": 1003},
        "library_sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
        "simpleble_sha256": hashlib.sha256(ble_destination.read_bytes()).hexdigest(),
        "simpleble_le_discovery": True,
        "simpleble_error_details": True,
    }, indent=2) + "\n")
    print(f"Installed Movesense BrainFlow driver into {destination}")


if __name__ == "__main__":
    main()
