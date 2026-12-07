import json
import sys
from pathlib import Path

import pytest

from collider_kvm.evaluation.cli import main


@pytest.mark.parametrize(
    "raw",
    [
        '{"experiment_id":"a","experiment_id":"b"}',
        '{"budgets": NaN}',
        '{"unknown_secret":"synthetic-value-not-to-log"}',
        "[]",
    ],
)
def test_bad_manifest_is_retained_as_explicit_admission_error_without_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    source = tmp_path / "bad.json"
    source.write_text(raw)
    output = tmp_path / "evidence"
    monkeypatch.setattr(sys, "argv", ["evaluate", str(source), "--output", str(output)])
    assert main() == 2
    record = (output / "admission-error.json").read_text()
    data = json.loads(record)
    assert data["status"] == "error" and data["error_kind"] == "manifest_schema_or_read"
    assert "synthetic-value-not-to-log" not in record
    assert not list(output.glob("row-*"))


def test_missing_manifest_and_existing_output_are_not_silent_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "evidence"
    monkeypatch.setattr(
        sys, "argv", ["evaluate", str(tmp_path / "absent"), "--output", str(output)]
    )
    assert main() == 2
    with pytest.raises(SystemExit):
        main()
