import hashlib

import tomlkit

from toolframe_core._paths import relocate_lock
from toolframe_core.config import ConfigFile


def test_configuration_revision_tracks_the_exact_crlf_bytes(tmp_path):
    config = ConfigFile(tmp_path)
    config.initialize(name="測試")
    plugin = b'[plugins.sample]\nsource = "./sample"\n[plugins.sample.config]\nbody = """first\nsecond"""\n'
    content = (config.path.read_bytes() + plugin).replace(b"\n", b"\r\n")
    config.path.write_bytes(content)
    original, revision = config.read()
    assert original.plugins["sample"].config["body"] == "first\r\nsecond"
    assert revision == config.revision == hashlib.sha256(content).hexdigest()
    _, new_revision = config.edit(
        revision, lambda doc: doc["application"].update(name="新")
    )
    updated, revision = config.read()
    assert updated.plugins["sample"].config == original.plugins["sample"].config
    assert config.path.read_bytes() == content.replace("測試".encode(), "新".encode())
    assert revision == new_revision


def test_lock_path_and_file_uri_survive_a_move(tmp_path):
    home = tmp_path / "來源 %"
    moved = tmp_path / "目的 #"
    wheel = home / "local wheels" / "a.whl"
    original = {
        "packages": [
            {"archive": {"path": str(wheel)}},
            {"wheels": [{"url": wheel.as_uri()}]},
        ]
    }
    lock = tomlkit.dumps(relocate_lock(original, home, expand=False))
    parsed = relocate_lock(tomlkit.parse(lock), moved, expand=True)
    expected = moved / "local wheels" / "a.whl"
    assert parsed["packages"][0]["archive"]["path"] == str(expected)
    assert parsed["packages"][1]["wheels"][0]["url"] == expected.as_uri()
