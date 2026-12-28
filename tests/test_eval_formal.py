"""The formal entry validates the entire frozen matrix before opening a run."""

import pytest

from evals import benchmark, bfcl, formal, reliable


def test_explicit_modes():
    for group, live in (("e5", True), ("e1", False), ("dev_e1", True), ("e2_50", True)):
        with pytest.raises(ValueError):
            benchmark.locked(group, live)


@pytest.mark.skipif(not bfcl.checkout().exists(), reason="BFCL checkout")
def test_formal_rejects_modified_order(tmp_path, monkeypatch):
    data = reliable.read(formal.TARGET)
    data["experiments"]["e1"]["order"].reverse()
    path = tmp_path / "order.json"
    reliable.write_json(path, data)
    monkeypatch.setattr(formal, "TARGET", path)
    with pytest.raises(ValueError, match="lock mismatch"):
        benchmark.locked("e1", True)
