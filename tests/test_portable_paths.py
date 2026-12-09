import hashlib

from toolframe_core.config import ConfigFile


def test_configuration_revision_tracks_the_exact_crlf_bytes(tmp_path):
    config = ConfigFile(tmp_path)
    config.initialize(name="測試")
    content = config.path.read_bytes().replace(b"\n", b"\r\n")
    config.path.write_bytes(content)
    _, revision = config.read()
    assert revision == config.revision == hashlib.sha256(content).hexdigest()
    _, new_revision = config.edit(
        revision, lambda doc: doc["application"].update(name="新")
    )
    assert config.read()[1] == new_revision
