import shutil
import tempfile

import pytest
from django.conf import settings
from django.test.signals import setting_changed


@pytest.fixture(autouse=True)
def patch_password_hashers(settings):
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


@pytest.fixture(scope="session", autouse=True)
def isolated_media_root():
    """Keep pytest uploads out of the workspace media/ directory."""
    old_media_root = settings.MEDIA_ROOT
    temp_media_root = tempfile.mkdtemp(prefix="iqralms-test-media-")
    settings.MEDIA_ROOT = temp_media_root
    setting_changed.send(
        sender=isolated_media_root,
        setting="MEDIA_ROOT",
        value=temp_media_root,
        enter=True,
    )
    try:
        yield temp_media_root
    finally:
        settings.MEDIA_ROOT = old_media_root
        setting_changed.send(
            sender=isolated_media_root,
            setting="MEDIA_ROOT",
            value=old_media_root,
            enter=False,
        )
        shutil.rmtree(temp_media_root, ignore_errors=True)
