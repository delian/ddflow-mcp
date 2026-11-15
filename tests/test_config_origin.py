"""Per-key origin (CE-layer-stack): where each knob's value came from.

`Config.sources` already says which LAYER set a knob ("default", "file", "local", "env");
the per-key half this adds is `Config.origins`, which names the file and line of the
`[section]` a file layer read, so `config show --origin` can print `file:line` per key
instead of only the layer name. It is a separate, read-only map: the load path stays on
the stdlib `tomllib` reader, and the origin text is scanned without importing `tomlkit`
(the hook-path budget).
"""

from __future__ import annotations

from ddflow.config import Config
from ddflow.config_sections._layers import read_toml_lines


def test_origins_names_the_file_and_line_a_key_was_read_from(tmp_path):
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text(
        "# this project\n[lease]\nttl_s = 90\n[approvals]\npolicy = []\n"
    )
    cfg = Config.load(tmp_path, with_origin=True)
    assert cfg.sources["lease.ttl_s"] == "file"
    assert cfg.origins["lease"] == f"{tmp_path / '.ddflow' / 'config.toml'}:2"
    assert cfg.origins["approvals"] == f"{tmp_path / '.ddflow' / 'config.toml'}:4"


def test_origin_is_not_parsed_on_a_plain_load(tmp_path):
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text("[lease]\nttl_s = 9\n")
    cfg = Config.load(tmp_path)
    assert cfg.origins == {}  # origin is only line-scanned when requested


def test_origin_lines_record_section_headers_and_per_key_lines(tmp_path):
    # `lease.ttl_s = 5` after `[none]` belongs to table `none` (TOML reads it there), so the
    # per-key origin is `none.ttl_s` at line 2 -- never a phantom top-level `lease`.
    f = tmp_path / "config.toml"
    f.write_text("[none]\nlease.ttl_s = 5\n")
    assert read_toml_lines(f) == {"none": 1, "none.ttl_s": 2}


def test_origin_lines_do_not_trip_on_quoted_or_commented_lines(tmp_path):
    f = tmp_path / "config.toml"
    f.write_text('# key = "x"\n[lease]\nttl_s = 9\n')
    assert read_toml_lines(f) == {"lease": 2}


def test_origin_lines_handle_replace_and_array_headers_and_multiline_strings(tmp_path):
    f = tmp_path / "config.toml"
    f.write_text(
        'blob = """\n[decoy]\n"""\n[gate!]\nx = 1\n[[reviewer]]\nname = "r"\n'
    )
    assert read_toml_lines(f) == {"gate": 4, "reviewer": 6}
