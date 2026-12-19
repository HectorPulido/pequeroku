import pytest

import settings


@pytest.mark.parametrize(
    "metadata,override,expected",
    [
        (None, None, True),
        ("[]", None, True),
        ("{", None, True),
        ('{"golden":true}', None, False),
        ('{"golden":false}', None, True),
        ('{"golden":true}', "true", True),
        ('{"golden":false}', "false", False),
        ('{"golden":false}', "", True),
    ],
)
def test_cloud_init_image_defaults_and_existing_overrides(
    tmp_path, monkeypatch, metadata, override, expected
):
    image = tmp_path / "base.qcow2"
    if metadata is not None:
        (tmp_path / "base.qcow2.meta.json").write_text(metadata)
    if override is None:
        monkeypatch.delenv("VM_USE_CLOUD_INIT", raising=False)
    else:
        monkeypatch.setenv("VM_USE_CLOUD_INIT", override)
    assert settings._resolve_use_cloud_init(str(image))[0] is expected
