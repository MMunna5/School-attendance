"""Settings used only by the automated test suite.

Production keeps its manifest-based compressed static storage. Tests use the
non-manifest backend because the repository intentionally does not commit
built Tailwind output, and most request tests do not exercise asset building.
"""
from .settings import *  # noqa: F401,F403

STORAGES = dict(STORAGES)
STORAGES["staticfiles"] = {
    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
}
