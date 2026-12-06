"""B-project-plugin-update-uninstall-race: update and uninstall never touch a foreign file that
replaces ours after the ownership check (the file is claimed by an atomic rename, then judged)."""

from __future__ import annotations

import stat

import pytest

from ddflow.services.swarm import projectplugin as PP


@pytest.fixture
def plugin(tmp_path):
    f = tmp_path / ".kilo" / "plugin" / PP.FILE_NAME
    f.parent.mkdir(parents=True)
    f.write_text(PP.TEMPLATE)
    return f


def _swap_after_check(monkeypatch, target, content="// theirs\n"):
    """The check says ours; then a foreign file takes the name, before the act."""
    real = PP.installed
    done = []

    def installed(path):
        got = real(path)
        if not done:
            done.append(1)
            target.write_text(content)
        return got

    monkeypatch.setattr(PP, "installed", installed)


def test_uninstall_never_removes_a_foreign_file_swapped_in_after_the_check(plugin, monkeypatch):
    _swap_after_check(monkeypatch, plugin)
    with pytest.raises(FileExistsError):
        PP.uninstall(plugin)
    assert plugin.read_text() == "// theirs\n"


def test_update_never_overwrites_a_foreign_file_swapped_in_after_the_check(plugin, monkeypatch):
    _swap_after_check(monkeypatch, plugin)
    with pytest.raises(FileExistsError):
        PP.install(plugin, PP.TEMPLATE + "// newer\n")
    assert plugin.read_text() == "// theirs\n"


def test_a_normal_update_and_uninstall_leave_no_claim_file_behind(plugin):
    assert "updated" in PP.install(plugin, PP.TEMPLATE + "// newer\n")
    assert plugin.read_text().endswith("// newer\n")
    assert "removed" in PP.uninstall(plugin)
    assert list(plugin.parent.iterdir()) == []


def test_a_file_created_in_the_claim_window_is_left_alone(plugin, monkeypatch):
    real = PP._claim

    def claim(path):
        side = real(path)
        path.write_text("// theirs\n")  # a foreign file takes the free name
        return side

    monkeypatch.setattr(PP, "_claim", claim)
    with pytest.raises(FileExistsError):
        PP.install(plugin, PP.TEMPLATE + "// newer\n")
    assert plugin.read_text() == "// theirs\n"
    assert [p.name for p in plugin.parent.iterdir()] == [PP.FILE_NAME]


def test_a_foreign_file_that_cannot_be_put_back_is_named_not_lost(plugin, monkeypatch):
    real = PP._claim

    def claim(path):
        side = real(path)
        path.write_text("// newcomer\n")  # the name is taken again before the restore
        side.write_text("// theirs\n")  # what we claimed turns out foreign
        return side

    monkeypatch.setattr(PP, "_claim", claim)
    with pytest.raises(FileExistsError, match="kept at"):
        PP.uninstall(plugin)
    assert plugin.read_text() == "// newcomer\n"
    assert any(p.read_text() == "// theirs\n" for p in plugin.parent.iterdir() if p != plugin)


def test_a_failed_write_after_the_claim_puts_the_old_plugin_back(plugin, monkeypatch):
    def boom(*a, **k):
        raise OSError(28, "no space left")

    monkeypatch.setattr(PP, "atomic_write", boom)
    with pytest.raises(OSError):
        PP.install(plugin, PP.TEMPLATE + "// newer\n")
    assert plugin.read_text() == PP.TEMPLATE
    assert [p.name for p in plugin.parent.iterdir()] == [PP.FILE_NAME]


def test_an_update_keeps_the_mode_of_the_file_it_replaces(plugin):
    plugin.chmod(0o600)
    PP.install(plugin, PP.TEMPLATE + "// newer\n")
    assert stat.S_IMODE(plugin.stat().st_mode) == 0o600


def test_a_foreign_symlink_is_put_back_as_a_symlink(plugin, tmp_path, monkeypatch):
    target = tmp_path / "elsewhere.js"
    target.write_text("// theirs\n")
    real = PP.installed

    def installed(path):
        got = real(path)
        path.unlink()
        path.symlink_to(target)
        return got

    monkeypatch.setattr(PP, "installed", installed)
    with pytest.raises(FileExistsError):
        PP.uninstall(plugin)
    assert plugin.is_symlink() and plugin.resolve() == target.resolve()


def test_a_metadata_failure_after_the_claim_also_puts_the_old_plugin_back(plugin, monkeypatch):
    real = PP.Path.stat

    def stat_(self, *a, **k):
        if self.name.startswith("." + PP.FILE_NAME + ".claim-"):
            raise OSError(5, "io error")
        return real(self, *a, **k)

    monkeypatch.setattr(PP.Path, "stat", stat_)
    with pytest.raises(OSError, match="io error") as ei:
        PP.install(plugin, PP.TEMPLATE + "// newer\n")
    monkeypatch.undo()
    assert "kept at" not in str(ei.value), ei.value
    assert [q.name for q in plugin.parent.iterdir()] == [PP.FILE_NAME], list(
        plugin.parent.iterdir()
    )
    assert plugin.read_text() == PP.TEMPLATE


def test_a_put_back_that_fails_keeps_the_write_error_and_names_the_kept_file(plugin, monkeypatch):
    monkeypatch.setattr(
        PP, "atomic_write", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "full"))
    )
    monkeypatch.setattr(PP, "_put_back", lambda s, p: (_ for _ in ()).throw(OSError(13, "denied")))
    with pytest.raises(OSError, match=r"full.*kept at .*claim-"):
        PP.install(plugin, PP.TEMPLATE + "// newer\n")


def test_a_failed_removal_after_the_claim_puts_the_plugin_back(plugin, monkeypatch):
    real = PP.Path.unlink

    def unlink(self, *a, **k):
        if ".claim-" in self.name:
            raise OSError(5, "io error")
        return real(self, *a, **k)

    monkeypatch.setattr(PP.Path, "unlink", unlink)
    with pytest.raises(OSError, match="io error"):
        PP.uninstall(plugin)
    monkeypatch.undo()
    assert plugin.read_text() == PP.TEMPLATE
