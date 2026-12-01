#!/usr/bin/env python3
"""Assemble a release only when every required architecture is present."""
import hashlib
import json
import os
import re
from datetime import datetime, timezone
import subprocess
import sys
import tarfile
import zipfile

from build import ROOT, SOURCE_COMMIT, SOURCE_TAG, TARGETS, MODERN_SOURCE, package_name, LINUX_GLIBC_BASELINE
from wasm import WASM_IMAGE, WASM_CAPABILITIES
from release_metadata import release_channel, with_release_header
from upstream_versions import release_by_tag
from windows_unicode_probe import PACKAGE as WINDOWS_PACKAGE, verify_acceptance

# The Preview Exporter is a seventh *asset type*, only for the audited RC0
# release; it must never alter the published asset lists of other source tags.
PREVIEW_EXPORTER_SOURCE_TAG = "openscad-2026.11-RC0"
PREVIEW_EXPORTER_ASSET = "openscad-preview-exporter-macos-arm64.tar.gz"


def verify_assets(dist):
    for target in TARGETS:
        name = package_name(target)
        extension = ".zip" if target.startswith("windows") else ".tar.gz"
        archive = dist / (name + extension)
        checksum = archive.with_name(archive.name + ".sha256")
        expected = hashlib.sha256(archive.read_bytes()).hexdigest() + "  " + archive.name + "\n"
        if checksum.read_text() != expected:
            raise RuntimeError(f"Invalid checksum: {archive}")
        if extension == ".zip":
            with zipfile.ZipFile(archive) as stream:
                metadata = json.loads(stream.read(name + "/build-info.json"))
        else:
            with tarfile.open(archive) as stream:
                metadata = json.load(stream.extractfile(name + "/build-info.json"))
                if target == "wasm":
                    for file in ("bin/openscad.mjs", "bin/openscad-core.mjs", "bin/openscad.wasm"):
                        member = stream.getmember(name + "/" + file)
                        if not member.isfile() or member.size == 0:
                            raise RuntimeError(f"Invalid WASM runtime file: {file}")
                    if stream.extractfile(name + "/bin/openscad.wasm").read(8) != b"\0asm\x01\0\0\0":
                        raise RuntimeError("Invalid WebAssembly binary")
        wasm = target == "wasm"
        if target.startswith("linux"):
            required = metadata.get("required_glibc", "")
            if (metadata.get("libc") != "glibc" or metadata.get("minimum_glibc") != LINUX_GLIBC_BASELINE
                    or metadata.get("linux_baseline") != "ubuntu-22.04"
                    or not required or not all(part.isdigit() for part in required.split("."))
                    or tuple(map(int, required.split("."))) > tuple(map(int, LINUX_GLIBC_BASELINE.split(".")))):
                raise RuntimeError(f"Unexpected Linux ABI metadata: {archive}")
        if (metadata["commit"] != SOURCE_COMMIT or metadata["target"] != target
                or metadata.get("tag") != SOURCE_TAG
                or (MODERN_SOURCE and not metadata.get("manifold"))
                or metadata.get("asan", False)
                or not metadata["headless"]
                or metadata["opengl"] != (not wasm) or metadata["nullgl"] != wasm
                or (wasm and (metadata.get("runtime") != "node"
                              or metadata.get("node_min_version") != 22
                              or metadata.get("wasm_image") != WASM_IMAGE
                              or any(metadata.get(key) != value for key, value in WASM_CAPABILITIES.items())))):
            raise RuntimeError(f"Unexpected build metadata: {archive}")
    if SOURCE_TAG == PREVIEW_EXPORTER_SOURCE_TAG:
        # A failed or absent exporter must block the *entire* RC0 release.
        from preview_exporter.verify_release import verify
        verify(dist)


VERSION = SOURCE_TAG.removeprefix("openscad-")
RELEASE_TAG = SOURCE_TAG


def release_title_from_commit(tag, commit_date):
    """Generate a display title using the source commit UTC date and source tag suffix."""
    match = re.fullmatch(r"openscad-\d{4}\.\d{1,2}(?:\.\d{1,2})?(?:-([A-Za-z][A-Za-z0-9.-]*))?", tag)
    if match is None:
        raise ValueError(f"Unsupported OpenSCAD source tag format: {tag!r}")
    if os.environ.get("OPENSCAD_SNAPSHOT") == "true":
        if not re.fullmatch(r"openscad-\d{4}\.\d{2}\.\d{2}", tag):
            raise ValueError("Snapshot release must have a YYYY.MM.DD version")
        return tag.removeprefix("openscad-")
    if not commit_date:
        raise ValueError("Missing OPENSCAD_SOURCE_COMMIT_DATE; refusing to publish")
    moment = datetime.fromisoformat(commit_date.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("OpenSCAD source commit date must include timezone")
    date_text = moment.astimezone(timezone.utc).strftime("%Y.%m.%d")
    suffix = match.group(1)
    return f"{date_text}-{suffix}" if suffix else date_text
DOWNLOADS = (
    ("macOS", "Apple Silicon", "macos-arm64"),
    ("macOS", "Intel x64", "macos-x64"),
    ("Windows", "x64", "windows-x64"),
    ("Linux", "x64", "linux-x64"),
    ("Linux", "ARM64", "linux-arm64"),
    ("Node.js / WASM", "Portable wasm32", "wasm"),
)


def release_assets():
    names = []
    for _, _, target in DOWNLOADS:
        archive = package_name(target) + (".zip" if target.startswith("windows") else ".tar.gz")
        names.extend((archive, archive + ".sha256"))
    if SOURCE_TAG == PREVIEW_EXPORTER_SOURCE_TAG:
        names.extend((PREVIEW_EXPORTER_ASSET, PREVIEW_EXPORTER_ASSET + ".sha256"))
    return names


def release_notes(repository):
    base = f"https://github.com/{repository}/releases/download/{RELEASE_TAG}/"
    lines = [
        "| OS | Architectures | Download URL | SHA256 |",
        "| :---: | :---: | :---: | :---: |",
    ]
    for (system, architecture, _), archive in zip(DOWNLOADS, release_assets()[:len(DOWNLOADS) * 2:2]):
        lines.append(f"| {system} | {architecture} | [{archive}]({base}{archive}) | "
                     f"[{archive}.sha256]({base}{archive}.sha256) |")
    if SOURCE_TAG == PREVIEW_EXPORTER_SOURCE_TAG:
        archive = PREVIEW_EXPORTER_ASSET
        # Keep OS/Architectures identical to the existing macOS ARM64 CLI
        # row. The archive name identifies this additional optional package.
        lines.append(f"| macOS | Apple Silicon | "
                     f"[{archive}]({base}{archive}) | "
                     f"[{archive}.sha256]({base}{archive}.sha256) |")
    if os.environ.get("OPENSCAD_SNAPSHOT") == "true":
        lines.append(f"\nUpstream Development Snapshot: `{VERSION}`; source commit: `{SOURCE_COMMIT}`.")
        if os.environ.get("OPENSCAD_SNAPSHOT_URL"):
            lines.append(f"Official snapshot: {os.environ['OPENSCAD_SNAPSHOT_URL']}")
    body = "\n".join(lines) + (
        f"\n\nNative OpenSCAD `{VERSION}` · `HEADLESS=ON` · `NULLGL=OFF`. "
        f"OpenGL, OpenCSG, CGAL{', Manifold' if MODERN_SOURCE else ''} enabled; "
        "Qt GUI disabled. "
        + ("3MF I/O is enabled on all native targets. " if MODERN_SOURCE else
           "3MF I/O is enabled on Linux and disabled on macOS/Windows. ") +
        "macOS uses native offscreen OpenGL; Windows bundles Mesa softpipe. "
        "Linux targets glibc 2.35+ and uses the host GL/GLX stack; "
        "headless PNG rendering also requires Xvfb and xauth.\n\n"
        "WASM is a portable Node.js 22+ geometry fallback (`HEADLESS=ON`, `NULLGL=ON`), "
        f"with CGAL{' and Manifold' if MODERN_SOURCE else ''}. "
        "OpenGL/OpenCSG PNG preview, Cairo/PDF and 3MF I/O are unavailable in WASM. "
        "Run `node bin/openscad.mjs` after extracting the complete WASM archive. "
        "\n\n"
        "Extract the complete archive and run `bin/openscad` (macOS/Linux) "
        "or `bin/openscad.exe` (Windows). Linux bundles non-system dependencies "
        "including libstdc++; glibc, the loader and graphics drivers come from the host.\n"
    )
    if SOURCE_TAG == PREVIEW_EXPORTER_SOURCE_TAG:
        body += (
            "\n\nPreview Exporter (macOS Apple Silicon only): this release includes "
            "an additional OpenSCAD Preview Exporter archive alongside the six "
            "standard CLI packages. It reuses OpenSCAD's C++ geometry evaluation, "
            "CSG normalization, and Boolean Products to generate a Prepared CSG "
            "Scene (`.csgp`, JSON schema v1). "
            "It does not perform final OpenCSG rendering or produce a final "
            "Boolean mesh.\n\n"
            "After extracting the Preview Exporter archive, run "
            "`bin/openscad-preview-exporter -o model.csgp model.scad`. "
            "The standard macOS CLI and Preview Exporter are separate "
            "downloadable archives within this same Release."
        )
    channel = release_channel(SOURCE_TAG, snapshot=os.environ.get("OPENSCAD_SNAPSHOT") == "true")
    return with_release_header(body, VERSION, channel, SOURCE_COMMIT,
                               snapshot_url=os.environ.get("OPENSCAD_SNAPSHOT_URL") or None)


def publish(dist, notes, repository):
    # Never upload an unchecked dist glob or remove old assets before upload succeeds.
    verify_assets(dist)
    assets = release_assets()
    for name in assets:
        if not (dist / name).is_file():
            raise FileNotFoundError(dist / name)
    releases = json.loads(subprocess.check_output(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100"], text=True))
    existing = next((r for page in releases for r in page if r["tag_name"] == RELEASE_TAG), None)
    direct = release_by_tag(repository, RELEASE_TAG)
    if existing is None and direct is not None:
        raise RuntimeError(f"Orphaned or concurrently created release {RELEASE_TAG} (ID {direct['id']}); review before publishing")
    if existing is not None and direct is not None and existing.get("id") != direct.get("id"):
        raise RuntimeError(f"Release identity changed during lookup: {RELEASE_TAG}")
    files = [str(dist / name) for name in assets]
    title = release_title_from_commit(SOURCE_TAG, os.environ.get("OPENSCAD_SOURCE_COMMIT_DATE"))
    common = ["--repo", repository]
    # The newer supported CLI version is Latest, even when historical releases
    # are rebuilt and published after it.
    channel = release_channel(SOURCE_TAG, snapshot=os.environ.get("OPENSCAD_SNAPSHOT") == "true")
    prerelease = channel != "stable"
    latest_arg = "--latest" if not prerelease else "--latest=false"
    if existing and os.environ.get("OPENSCAD_SKIP_EXISTING") == "true":
        raise RuntimeError(f"Automatic build refuses to overwrite existing release {RELEASE_TAG}")
    if existing:
        subprocess.check_call(["gh", "release", "upload", RELEASE_TAG, *files, "--clobber", *common])
        subprocess.check_call(["gh", "release", "edit", RELEASE_TAG, "--title", title,
                               "--notes-file", str(notes), latest_arg,
                               "--prerelease" if prerelease else "--prerelease=false", *common])
    else:
        # A moving branch ref remains publishable if main advances during the build.
        # The package build-info.json records the actual immutable builder commit.
        subprocess.check_call(["gh", "release", "create", RELEASE_TAG, *files,
                               "--target", os.environ["GITHUB_REF_NAME"], "--title", title,
                               "--notes-file", str(notes), latest_arg,
                               *(["--prerelease"] if prerelease else []), *common])
    current = json.loads(subprocess.check_output(
        ["gh", "api", f"repos/{repository}/releases/tags/{RELEASE_TAG}"], text=True))
    uploaded = {a["name"] for a in current["assets"]}
    if not set(assets).issubset(uploaded):
        raise RuntimeError("Release upload incomplete; retaining existing assets")
    for asset in current["assets"]:
        if asset["name"] not in assets:
            subprocess.check_call(["gh", "api", "--method", "DELETE",
                                   f"repos/{repository}/releases/assets/{asset['id']}"])


def main():
    dist = ROOT / "dist"
    verify_assets(dist)
    if os.environ.get("VERIFY_WINDOWS_ACCEPTANCE") == "true":
        verify_acceptance(dist / f"{WINDOWS_PACKAGE}.zip", ROOT / ".build/windows-unicode",
                          SOURCE_TAG, SOURCE_COMMIT, os.environ["GITHUB_SHA"], os.environ["GITHUB_RUN_ID"])
    (ROOT / ".build").mkdir(exist_ok=True)
    (ROOT / ".build/release-notes.md").write_text(
        release_notes(os.environ["GITHUB_REPOSITORY"]))


if __name__ == "__main__":
    if sys.argv[1:] == ["--publish"]:
        publish(ROOT / "dist", ROOT / ".build/release-notes.md", os.environ["GITHUB_REPOSITORY"])
    elif not sys.argv[1:]:
        main()
    else:
        raise SystemExit("Usage: release.py [--publish]")
