import os

import pytest

from toolframe_core._platform import files


def test_private_replace_and_exclusive_lock(tmp_path):
    path = tmp_path / "secret"
    with os.fdopen(files.create_private(path), "w+b") as first:
        first.write(b"owner")
        first.flush()
        assert files.private(first.fileno(), owned=True)
        files.lock(first, blocking=False)
        with path.open("r+b") as other, pytest.raises(BlockingIOError):
            files.lock(other, blocking=False)
    with path.open("r+b") as other:
        files.lock(other, blocking=False)
    fresh = tmp_path / "new"
    with os.fdopen(files.create_private(fresh), "wb") as stream:
        stream.write(b"replacement")
    files.replace(fresh, path)
    assert files.private(path, owned=True)
    assert path.read_bytes() == b"replacement"


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL")
def test_private_file_rejects_access_granted_to_other_users(tmp_path):
    import win32security as sec

    user_file = tmp_path / "key"
    os.close(files.create_private(user_file))
    dacl = sec.ConvertStringSecurityDescriptorToSecurityDescriptor("D:P(A;;FR;;;WD)", 1)
    sec.SetNamedSecurityInfo(
        str(user_file),
        sec.SE_FILE_OBJECT,
        sec.DACL_SECURITY_INFORMATION | sec.PROTECTED_DACL_SECURITY_INFORMATION,
        None,
        None,
        dacl.GetSecurityDescriptorDacl(),
        None,
    )
    assert not files.private(user_file)
