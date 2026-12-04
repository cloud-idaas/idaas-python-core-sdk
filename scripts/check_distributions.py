"""Check the layout and public contents of the release archives without extracting them."""

import re
import sys
from pathlib import Path, PurePosixPath
from tarfile import open as open_tar
from zipfile import ZipFile

SOURCE_FILES = {
    "CHANGELOG.md", "CONTRIBUTING.md", "LICENSE", "PKG-INFO", "README.md", "README_zh.md",
    "SECURITY.md", "pyproject.toml", "setup.cfg", "docs/RELEASING.md",
    "docs/human-federation.md", "docs/migration-0.0.7b0.md",
    "samples/human-federation.example.json", "samples/human_federation.py",
    "samples/client_secret_authentication.py", "samples/token_exchange_with_client_secret_authentication.py",
}
MARKER = "cloud_idaas/core/py.typed"
WHEEL_METADATA = {"METADATA", "WHEEL", "RECORD", "top_level.txt", "licenses/LICENSE"}
SOURCE_METADATA = {"PKG-INFO", "SOURCES.txt", "dependency_links.txt", "requires.txt", "top_level.txt"}
SENSITIVE = {
    "private key material": re.compile(rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----\s+[A-Za-z0-9+/=]{32,}"),
    "package registry token": re.compile(rb"pypi-AgEI[A-Za-z0-9_-]{32,}"),
    "GitHub token": re.compile(rb"(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})"),
    "internal URL": re.compile(rb"https?://(?:[\w-]+\.)*alibaba-inc\.com\b", re.I),
}


def check_file(name: str, body: bytes, metadata: str, *, source: bool) -> None:
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or ".." in path.parts or any(p.startswith(".") for p in path.parts):
        raise ValueError(f"Unexpected archive path: {name}")
    is_module = path.parts[:2] == ("cloud_idaas", "core") and path.suffix == ".py"
    metadata_files = SOURCE_METADATA if source else WHEEL_METADATA
    is_metadata = path.parts[0] == metadata and "/".join(path.parts[1:]) in metadata_files
    if not (is_module or name == MARKER or is_metadata or (source and name in SOURCE_FILES)):
        raise ValueError(f"Unexpected distribution file: {name}")
    for label, pattern in SENSITIVE.items():
        if pattern.search(body):
            raise ValueError(f"Found {label} in {name}")


def check(directory: Path) -> None:
    wheels = list(directory.glob("*.whl"))
    sources = list(directory.glob("*.tar.gz"))
    artifacts = {path for path in directory.iterdir() if path.name != ".gitignore"}
    if len(wheels) != 1 or len(sources) != 1 or artifacts != set(wheels + sources):
        raise ValueError("Expected one wheel and one source distribution")
    wheel, source = wheels[0], sources[0]
    root = source.name.removesuffix(".tar.gz")
    if not re.fullmatch(r"cloud_idaas_core-[^-]+", root) or not wheel.name.startswith(root + "-"):
        raise ValueError("Distribution names or versions differ")
    with ZipFile(wheel) as archive:
        required_metadata = ("METADATA", "WHEEL", "RECORD", "licenses/LICENSE")
        required = {root + ".dist-info/" + name for name in required_metadata} | {MARKER}
        if not required.issubset(archive.namelist()):
            raise ValueError("Missing wheel metadata, license or py.typed")
        for member in archive.infolist():
            if not member.is_dir():
                check_file(member.filename, archive.read(member), root + ".dist-info", source=False)
    check_source(source, root)


def check_source(source: Path, root: str) -> None:
    seen = set()
    with open_tar(source) as archive:
        for item in archive:
            if item.isdir():
                continue
            if not item.isfile() or not item.name.startswith(root + "/"):
                raise ValueError(f"Unexpected source archive member: {item.name}")
            name = item.name[len(root) + 1:]
            stream = archive.extractfile(item)
            if stream is None:
                raise ValueError(f"Unreadable source archive member: {name}")
            with stream:
                check_file(name, stream.read(), root.rsplit("-", 1)[0] + ".egg-info", source=True)
            seen.add(name)
    missing = (SOURCE_FILES | {MARKER}) - seen
    if missing:
        raise ValueError(f"Missing source distribution files: {sorted(missing)}")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
