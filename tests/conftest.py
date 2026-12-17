import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_tmp = tempfile.mkdtemp(prefix="omniview-test-")
os.environ["OMNIVIEW_DB_PATH"] = str(Path(_tmp) / "test.db")
os.environ["OMNIVIEW_DATA_DIR"] = _tmp
os.environ["OMNIVIEW_AUTOMATION_INTERVAL"] = "3600"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c
