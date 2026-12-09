"""`adapters.fs.link_path`: the hard link a claimed file is put back with (Becad3858b1).

The project-plugin update claims the file by a rename and gives it its name back by a link. The
rename follows a symlinked parent directory, so the link must too; `link_file_exclusive` opens
every parent without following symlinks and refused the put-back, leaving the file under its
claim name."""

from __future__ import annotations

import pytest

from ddflow.adapters import fs as FS


def test_link_path_links_through_a_symlinked_parent(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "via").symlink_to(real, target_is_directory=True)
    src = real / "claimed"
    src.write_text("ours\n")
    FS.link_path(src, tmp_path / "via" / "plugin.js")
    assert (real / "plugin.js").read_text() == "ours\n"


def test_link_path_never_replaces_a_newcomer(tmp_path):
    src = tmp_path / "claimed"
    src.write_text("ours\n")
    (tmp_path / "plugin.js").write_text("theirs\n")
    with pytest.raises(FileExistsError):
        FS.link_path(src, tmp_path / "plugin.js")
    assert (tmp_path / "plugin.js").read_text() == "theirs\n"


def test_link_path_links_a_symlink_itself_not_its_target(tmp_path):
    target = tmp_path / "target"
    target.write_text("t\n")
    src = tmp_path / "claimed"
    src.symlink_to(target)
    FS.link_path(src, tmp_path / "plugin.js")
    assert (tmp_path / "plugin.js").is_symlink()


def test_a_projectplugin_put_back_works_through_a_symlinked_parent(tmp_path):
    from ddflow.services.swarm import projectplugin as PP

    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "via").symlink_to(real, target_is_directory=True)
    path = tmp_path / "via" / "plugin.js"
    path.write_text("foreign\n")
    side = PP._claim(path)
    assert side is not None and not path.exists()
    PP._put_back(side, path)
    assert path.read_text() == "foreign\n"
    assert not side.exists()
