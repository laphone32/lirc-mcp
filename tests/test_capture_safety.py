"""write_capture must never follow symlinks planted in the shared directory."""

import os

import pytest

from lirc_mcp import server


@pytest.fixture(name="cap")
def fixture_cap(tmp_path):
    """A capture dir path whose parent exists."""
    (tmp_path / "work").mkdir()
    return str(tmp_path / "work" / "captures")


@pytest.fixture(name="victim")
def fixture_victim(tmp_path):
    """A file outside it that the agent would like to overwrite."""
    path = tmp_path / "victim"
    path.write_text("ORIGINAL")
    return path


def test_creates_directory_and_file(cap):
    path = server.write_capture(cap, "ir-1", "txt", b"DATA")
    assert path == os.path.join(cap, "ir-1.txt")
    with open(path, "rb") as f:
        assert f.read() == b"DATA"


def test_never_overwrites_existing_files(cap):
    first = server.write_capture(cap, "x", "bin", b"1")
    second = server.write_capture(cap, "x", "bin", b"2")
    assert first != second and second.endswith("x-1.bin")
    with open(first, "rb") as f:
        assert f.read() == b"1"


def test_symlink_at_file_name_is_not_followed(cap, victim, tmp_path):
    os.makedirs(cap)
    os.symlink(victim, os.path.join(cap, "x.txt"))
    os.symlink(tmp_path / "missing", os.path.join(cap, "x-1.txt"))
    path = server.write_capture(cap, "x", "txt", b"DATA")
    assert path.endswith("x-2.txt")
    assert victim.read_text() == "ORIGINAL"
    assert not (tmp_path / "missing").exists()


def test_symlinked_directory_is_refused(cap, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, cap)
    with pytest.raises(server.DeviceError, match="not a plain directory"):
        server.write_capture(cap, "x", "txt", b"DATA")
    assert not os.listdir(elsewhere)


def test_capture_stem():
    assert server.capture_stem("ir", "").startswith("ir-")
    assert server.capture_stem("ir", "nec").endswith("-nec")
