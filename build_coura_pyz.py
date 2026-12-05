"""Build a reproducible coura.pyz with the standard library.

The archive is stored, not deflated, and every entry uses the same timestamp.
Running this twice on the same sources produces the same bytes.
"""
import argparse
import hashlib
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent
# Meta-Coura fc1b2f522a27856abcceb6550c7b86f1701be42a.
META_SOURCE_SHA256 = "8e4247313a68b98b45826a817f96f114567de7721f63fc6eb981c39c4d739a88"
MODULES = (
    "coura_mcp.py",
    "coura_pair.py",
    "coura_remote.py",
    "coura_ux.py",
    "courier.py",
    "observer.py",
)
MAIN = b"import coura_ux\nraise SystemExit(coura_ux.main())\n"
STAMP = (1980, 1, 1, 0, 0, 0)
SHEBANG = b"#!/usr/bin/env python3\n"


def build(target, *, meta_source=None):
    target = Path(target)
    entries = [("__main__.py", MAIN)]
    for name in MODULES:
        entries.append((name, (ROOT / name).read_bytes()))
    if meta_source is not None:
        meta_bytes = Path(meta_source).read_bytes()
        if hashlib.sha256(meta_bytes).hexdigest() != META_SOURCE_SHA256:
            raise ValueError("Meta-Coura source SHA-256 mismatch")
        entries.append(("meta_coura.py", meta_bytes))
    entries.sort()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as stream:
        stream.write(SHEBANG)
        with zipfile.ZipFile(stream, "w") as archive:
            for name, data in entries:
                info = zipfile.ZipInfo(name, STAMP)
                info.compress_type = zipfile.ZIP_STORED
                info.external_attr = (0o644 & 0xFFFF) << 16
                info.create_system = 0
                info.flag_bits = 0
                info.extra = b""
                archive.writestr(info, data)
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", nargs="?", default="coura.pyz")
    parser.add_argument("--meta-source", type=Path, help="include the pinned local Meta-Coura source")
    args = parser.parse_args(argv)
    try:
        path = build(args.target, meta_source=args.meta_source)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
