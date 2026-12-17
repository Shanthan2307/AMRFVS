import os

import pytest


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setenv("AMRFVS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("AMRFVS_NO_KEYRING", "1")
    for var in ("GITHUB_TOKEN", "GH_TOKEN", "AMRFVS_GITHUB_TOKEN", "AMRFVS_AI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    yield
