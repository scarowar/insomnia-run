import os
import shutil
import tempfile

from hypothesis import settings

_worker_storage_dir: str | None = None


def pytest_configure(config):
    global _worker_storage_dir
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if worker:
        _worker_storage_dir = tempfile.mkdtemp(prefix=f"insomnia-run-hyp-{worker}-")
        os.environ["HYPOTHESIS_STORAGE_DIRECTORY"] = _worker_storage_dir
        if not os.environ.get("HYPOTHESIS_PROFILE"):
            settings.register_profile("xdist", database=None, deadline=None)
            settings.load_profile("xdist")
    elif not os.environ.get("HYPOTHESIS_PROFILE"):
        settings.register_profile("default-no-deadline", deadline=None)
        settings.load_profile("default-no-deadline")


def pytest_unconfigure(config):
    if _worker_storage_dir:
        shutil.rmtree(_worker_storage_dir, ignore_errors=True)
