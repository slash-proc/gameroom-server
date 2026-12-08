"""Use the upstream patched C library while PyPI still ships the 51.0.0 bindings."""
import hashlib
from importlib.metadata import version
from importlib.util import find_spec
import io
from pathlib import Path
import platform
import shutil
import tarfile
from urllib.request import urlopen


PATCH = "51.0.1"
CHECKSUMS = {
    "x86_64": "a568e7d5e9beb8cd46960dd704409c7ca25d66933549601d3a4351daf4c64ede",
    "aarch64": "5473bceff8baa3e8dea1ee9f2ff293caf46d0e6eaef2ded999bd3479d9c90bef",
}


def main():
    if version("wasmtime") != "51.0.0":
        return
    arch = platform.machine()
    if platform.system() != "Linux" or arch not in CHECKSUMS:
        raise RuntimeError("The Wasmtime runtime patch supports Linux x86_64 and aarch64")
    release = f"wasmtime-v{PATCH}-{arch}-linux-c-api"
    url = f"https://github.com/bytecodealliance/wasmtime/releases/download/v{PATCH}/{release}.tar.xz"
    with urlopen(url, timeout=60) as response:
        archive = response.read(32 * 1024 * 1024)
    if hashlib.sha256(archive).hexdigest() != CHECKSUMS[arch]:
        raise RuntimeError("Wasmtime runtime archive checksum mismatch")

    package = Path(find_spec("wasmtime").origin).parent
    target = package / f"linux-{arch}" / "_libwasmtime.so"
    if not target.is_file():
        raise RuntimeError(f"Could not locate the Wasmtime library at {target}")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:xz") as bundle:
        with bundle.extractfile(f"{release}/lib/libwasmtime.so") as source, target.open("wb") as library:
            shutil.copyfileobj(source, library)
    print(f"Installed the verified Wasmtime {PATCH} runtime for {arch}", flush=True)


if __name__ == "__main__":
    main()
