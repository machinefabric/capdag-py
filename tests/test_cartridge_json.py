"""Tests for capdag.bifaci.cartridge_json — mirroring the reference capdag tests.

Tests use TEST###: comments matching the Rust implementation for cross-tracking.
"""

import hashlib
import json
import sys
import tracemalloc

import pytest

from capdag.bifaci.cartridge_json import (
    CartridgeJsonEntryPathEscape,
    format_rfc3339_utc,
    hash_cartridge_directory,
    install_timestamp_now,
    read_cartridge_json_from_dir,
)
from capdag.bifaci.charter import RegistryFolder


# TEST7153: `installed_at` is a real RFC3339 UTC timestamp, at known epoch
# instants and at the instants that break naive date arithmetic — a leap day,
# the day after one, and a century year that is NOT a leap year. Emitting a bare
# epoch count with a `Z` appended would satisfy "some string ending in Z" and
# satisfy nothing else; every reader and every fixture in the tree treats this
# field as a parseable timestamp.
def test_7153_install_timestamp_is_rfc3339_utc():
    cases = [
        (0, "1970-01-01T00:00:00Z"),
        (1_000_000_000, "2001-09-09T01:46:40Z"),
        # 2024-02-29 — a leap day in a leap year divisible by 4.
        (1_709_164_800, "2024-02-29T00:00:00Z"),
        # The instant after it: the rollover a naive +1 gets wrong.
        (1_709_251_199, "2024-02-29T23:59:59Z"),
        # 2100-03-01 — 2100 is divisible by 100 but not 400, so it has NO
        # Feb 29. A leap rule of "divisible by 4" lands a day early.
        (4_107_542_400, "2100-03-01T00:00:00Z"),
    ]
    for secs, want in cases:
        assert format_rfc3339_utc(secs) == want, f"epoch {secs}"

    # The live producer emits the same shape, and a plausible present instant —
    # a broken epoch-to-civil conversion typically lands in 1970 or the far
    # future rather than producing a malformed string.
    now = install_timestamp_now()
    assert len(now) == 20, f"not RFC3339-shaped: {now}"
    assert now.endswith("Z"), f"not UTC-marked: {now}"
    year = int(now[:4])
    assert 2020 <= year < 2200, f"the current year came out as {year}: {now}"


# TEST1514: the provenance vocabulary grows with installers. A workspace
# build install parses to its named variant; a spelling this build does not
# know parses, is preserved VERBATIM, round-trips, and is not BUNDLE (the one
# semantic value) — an unknown telemetry hint can never fail the
# cartridge.json parse and take the cartridge down with it.
def test_1514_install_source_vocabulary_tolerance():
    from capdag.bifaci.cartridge_json import CartridgeInstallSource, CartridgeJson

    base = {
        "name": "candlecartridge",
        "version": "1.227.800",
        "channel": "nightly",
        "registry_url": "https://cartridges-staging.machinefabric.com/v1/manifest",
        "entry": "candlecartridge",
        "installed_at": "2026-08-14T22:26:59Z",
        "fabric_manifest_version": 4,
    }

    # A drifted installer's spelling is tolerated but NOT blessed: the
    # protocol's vocabulary is registry/dev/bundle/app_installer, and a
    # writer's mistake never becomes an enum member.
    built = CartridgeJson.from_dict({**base, "installed_from": "build"})
    assert built.installed_from == "build"
    assert "build" not in [m.value for m in CartridgeInstallSource]

    unknown = CartridgeJson.from_dict({**base, "installed_from": "quantum_courier"})
    assert unknown.installed_from == "quantum_courier"
    assert unknown.installed_from != CartridgeInstallSource.BUNDLE
    assert unknown.to_dict()["installed_from"] == "quantum_courier"


# TEST7452: the interpreter a dev install records is held to what it is: an
# absolute path to an interpreter that is there, in a dev install. One that is
# gone says to install again; a relative one, or one in a registry's install
# (whose entry is the program its registry signed), is refused, naming the
# field.
def test_7452_a_recorded_interpreter_is_held_to_a_dev_install_and_an_absolute_path_that_is_there(tmp_path):
    from capdag.bifaci.cartridge_json import (
        CartridgeInstallSource,
        CartridgeJson,
        CartridgeJsonInterpreterMissing,
        CartridgeJsonInterpreterNotAbsolute,
        CartridgeJsonInterpreterNotDev,
        read_cartridge_json_from_dir,
    )
    from capdag.bifaci.charter import Charter, RegistryFolder, RegistryKind

    entry = tmp_path / "cartridge.py"
    entry.write_text("print('manifest')\n", encoding="utf-8")
    entry.chmod(0o755)
    interpreter = tmp_path / "python"
    interpreter.write_text("#!/bin/sh\n", encoding="utf-8")
    anchor = "https://cartridges.machinefabric.com"
    registry = RegistryFolder(charter=Charter(
        format="charter-1", anchor=anchor, kind=RegistryKind.CARTRIDGES, slug="machinefabric",
        environment="prod", locations={}, issued_at=0, not_after=None,
    ))

    def write(recorded, registry_url=None):
        CartridgeJson(
            name="tagger", version="0.1.0", channel="nightly", registry_url=registry_url,
            entry="cartridge.py", installed_at="2026-12-15T00:00:00Z",
            installed_from=CartridgeInstallSource.DEV, interpreter=recorded,
        ).write_to_dir(tmp_path)

    write(str(interpreter))
    assert read_cartridge_json_from_dir(tmp_path, RegistryFolder()).interpreter_path() == interpreter

    write("python3")
    with pytest.raises(CartridgeJsonInterpreterNotAbsolute):
        read_cartridge_json_from_dir(tmp_path, RegistryFolder())

    write(str(tmp_path / "gone" / "python"))
    with pytest.raises(CartridgeJsonInterpreterMissing, match="capdag dev install"):
        read_cartridge_json_from_dir(tmp_path, RegistryFolder())

    write(str(interpreter), registry_url=anchor)
    with pytest.raises(CartridgeJsonInterpreterNotDev):
        read_cartridge_json_from_dir(tmp_path, registry)


# TEST1246: an entry outside the cartridge's folder is refused, named outright or
# reached by a link: the folder's hash would not cover the program.
@pytest.mark.skipif(sys.platform == "win32", reason="links need a privilege on Windows")
def test_1246_read_from_dir_rejects_path_escape(tmp_path):
    directory, outside = tmp_path / "1.0.0", tmp_path / "outside"
    directory.mkdir()
    outside.write_text("#!/bin/sh\n")
    outside.chmod(0o755)
    (directory / "linked").symlink_to(outside)
    for entry in ("../outside", str(outside), "linked"):
        (directory / "cartridge.json").write_text(json.dumps({
            "name": "cart", "version": "1.0.0", "channel": "nightly", "registry_url": None, "entry": entry,
            "installed_at": "2024-01-01T00:00:00Z", "fabric_manifest_version": 1,
        }))
        with pytest.raises(CartridgeJsonEntryPathEscape):
            read_cartridge_json_from_dir(directory, RegistryFolder())


# TEST25327: hashing a cartridge's folder never holds a file of it in memory,
# however large it is: a file of 64 MiB is read for less than a quarter of it,
# and the hash covers all of it.
def test_25327_hashing_a_cartridge_never_holds_a_file_in_memory(tmp_path):
    size = 64 * 1024 * 1024
    piece = bytes(i % 251 for i in range(1024 * 1024))
    expected = hashlib.sha256(b"binary")
    with open(tmp_path / "binary", "wb") as file:
        for _ in range(size // len(piece)):
            file.write(piece)
            expected.update(piece)

    tracemalloc.start()
    try:
        found = hash_cartridge_directory(tmp_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert found == expected.hexdigest()
    assert peak < size // 4, f"{peak} bytes held to hash a file of {size}"
