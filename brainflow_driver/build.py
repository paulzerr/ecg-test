"""Build the Movesense board into a local BrainFlow 5.24.0 installation.

    python brainflow_driver/build.py --source references/brainflow-evaluation/source

Only board registration/description is added; BrainFlow's writer is unchanged.
"""

import argparse
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

VERSION = "5.24.0"
COMMIT = "915009afb0a0ea41095dc9cf90e28a99bef8c38f"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Existing upstream git checkout; working changes are ignored")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    if sys.platform != "linux" or sys.byteorder != "little":
        raise RuntimeError("This installer currently supports little-endian Linux only")
    if sys.prefix == sys.base_prefix:
        raise RuntimeError("Activate a project virtual environment before installing the driver")
    from importlib.metadata import version
    if version("brainflow") != VERSION:
        raise RuntimeError(f"Install brainflow=={VERSION} in this interpreter first")
    root = Path(__file__).resolve().parents[1]
    work = root / ".brainflow-build"
    work.mkdir(exist_ok=True)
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
    headers = [header, header.with_name("checked_board.h"), header.with_name("polar_board.h")]
    for file in headers:
        shutil.copy2(file, source / "src/board_controller/inc" / file.name)
    controller = source / "src/board_controller/board_controller.cpp"
    original = subprocess.check_output(["git", "-C", str(upstream), "show",
                                       f"{COMMIT}:src/board_controller/board_controller.cpp"]).decode()
    controller.write_text(original.replace('#include "board.h"', '#include "board.h"\n#include "movesense_board.h"\n#include "polar_board.h"')
                          .replace("case BoardIds::PLAYBACK_FILE_BOARD:",
                                   "case static_cast<BoardIds> (1001):\n"
                                   "            board = std::make_shared<MovesenseBoard> (params);\n"
                                   "            break;\n        case static_cast<BoardIds> (1002):\n"
                                   "            board = std::make_shared<PolarBoard> (params);\n"
                                   "            break;\n        case BoardIds::PLAYBACK_FILE_BOARD:"))
    description = source / "src/board_controller/brainflow_boards.cpp"
    original = subprocess.check_output(["git", "-C", str(upstream), "show",
                                       f"{COMMIT}:src/board_controller/brainflow_boards.cpp"]).decode()
    additions = ""
    for board_id, name, rates, rows in [(1001, "MovesenseHost", (512, 104), 19),
                                        (1002, "PolarH10Host", (130, 25), 23)]:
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
    description.write_text(original.replace(anchor, additions + anchor))
    build = work / "build"
    subprocess.run(["cmake", "-S", str(source), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
                    f"-DBRAINFLOW_VERSION={VERSION}", "-DBRAINFLOW_COPY_TO_PACKAGE_DIRS=OFF",
                    *[f"-D{name}=OFF" for name in ("BUILD_BLE", "BUILD_BLUETOOTH", "BUILD_ONNX",
                      "BUILD_OYMOTION_SDK", "BUILD_SYNCHRONI_SDK", "BUILD_PERIPHERY", "BUILD_TESTS")]], check=True)
    subprocess.run(["cmake", "--build", str(build), "--target", "BoardController",
                    "--parallel", str(args.jobs)], check=True)
    import brainflow
    destination = Path(brainflow.__file__).parent / "lib/libBoardController.so"
    library = source / "compiled/libBoardController.so"
    temporary = destination.with_suffix(".so.partial")
    shutil.copy2(library, temporary)
    temporary.replace(destination)
    (destination.parent / "movesense-build.json").write_text(json.dumps({
        "upstream_commit": COMMIT, "brainflow": VERSION, "board_id": 1001,
        "driver_sha256": hashlib.sha256(header.read_bytes()).hexdigest(),
        "driver_files": {file.name: hashlib.sha256(file.read_bytes()).hexdigest() for file in headers},
        "board_ids": {"movesense": 1001, "polar": 1002},
        "library_sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
    }, indent=2) + "\n")
    print(f"Installed Movesense BrainFlow driver into {destination}")


if __name__ == "__main__":
    main()
