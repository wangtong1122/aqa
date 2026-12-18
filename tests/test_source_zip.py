from io import BytesIO
from zipfile import ZipFile, ZipInfo

import pytest

from aqa.ingest import source_zip


def make_zip(files):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return stream


def test_compare_versions(tmp_path):
    old = {"src/订单.py": "old", "a.js": "a", "b.sql": "b", ".env": "skip"}
    new = {"src/订单.py": "new", "a.js": "a", "c.vue": "c", "node_modules/a.js": "skip"}
    before = source_zip.unpack_sources(make_zip(old), tmp_path / "old")
    after = source_zip.unpack_sources(make_zip(new), tmp_path / "new")
    assert source_zip.compare_sources(before, after) == {
        "added": ["c.vue"],
        "deleted": ["b.sql"],
        "modified": ["src/订单.py"],
    }
    assert not (tmp_path / "new/node_modules").exists()


@pytest.mark.parametrize("name", ["../bad.py", "/bad.py", "C:\\bad.py", "src/../a.py", "a.jpg", ".git/a.py"])
def test_reject_bad_names_or_empty_snapshot(tmp_path, name):
    with pytest.raises(ValueError):
        source_zip.unpack_sources(make_zip({name: "x"}), tmp_path)


def test_refuse_links_collisions_and_oversized_files(tmp_path, monkeypatch):
    link = ZipInfo("linked.py")
    link.external_attr = 0o120777 << 16
    for files in ({link: "x"}, {"same.py": "x", "SAME.py": "y"}):
        with pytest.raises(ValueError):
            source_zip.unpack_sources(make_zip(files), tmp_path)
    monkeypatch.setattr(source_zip, "MAX_CONTENT", 2)
    with pytest.raises(ValueError, match="解压"):
        source_zip.unpack_sources(make_zip({"big.py": "abc"}), tmp_path)


def test_git_directory_takes_priority_over_renamed_copy(tmp_path):
    from io import BytesIO
    from zipfile import ZipFile

    from aqa.ingest.history import stage

    with ZipFile(BytesIO(), "w") as archive:
        archive.writestr(".gjt/HEAD", "old")
        archive.writestr(".gjt/refs/heads/old", "obsolete")
        archive.writestr(".git/HEAD", "new")
        assert stage(archive, tmp_path)
    staged = tmp_path / "objects" / "0"
    assert (staged / "HEAD").read_text() == "new"
    assert not (staged / "refs/heads/old").exists()
