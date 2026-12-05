"""The Containerfile's image labels must carry the package version."""

import re
import tomllib
from pathlib import Path

import nunzio

ROOT = Path(__file__).resolve().parent.parent


def test_versions_agree():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    labels = re.findall(r'version="([^"]+)"', (ROOT / "Containerfile").read_text())
    assert labels, "no version labels found in Containerfile"
    assert nunzio.__version__ == pyproject
    assert set(labels) == {pyproject}
