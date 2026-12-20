"""Reject Android packages with missing or incorrectly targeted native libraries."""
import argparse
import json
from pathlib import Path
import struct
import zipfile

REQUIRED = ("libBoardController.so", "libDataHandler.so", "libMLModule.so",
            "libsimpleble-c.so", "libjnidispatch.so")
MACHINES = {"arm64-v8a": 183, "armeabi-v7a": 40, "x86_64": 62, "x86": 3}


def check_package(path: Path, abis: list[str] | None = None) -> dict:
    prefix = "jni" if path.suffix == ".aar" else "lib"
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        actual = {name.split("/")[1] for name in names if name.startswith(prefix + "/") and name.endswith(".so")}
        if abis is None:
            abis = json.loads(archive.read("assets/driver-build.json"))["abis"]
        if actual != set(abis):
            raise ValueError(f"Native architectures: expected {abis}, found {sorted(actual)}")
        for abi in abis:
            for library in REQUIRED:
                name = f"{prefix}/{abi}/{library}"
                if name not in names:
                    raise ValueError(f"Missing required native library: {name}")
                with archive.open(name) as file:
                    header = file.read(20)
                if (header[:4] != b"\x7fELF" or header[5:6] != b"\x01" or len(header) != 20
                        or struct.unpack_from("<H", header, 18)[0] != MACHINES[abi]):
                    raise ValueError(f"Incorrect native architecture: {name}")
    return {"abis": sorted(actual), "required_libraries_per_abi": list(REQUIRED)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("--abis", nargs="+")
    args = parser.parse_args()
    print(json.dumps(check_package(args.package, args.abis), indent=2))
