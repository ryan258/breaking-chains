"""Offline source import must refuse a FIFO without waiting for a writer."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are not supported")
def test_named_pipe_is_rejected_without_waiting_for_a_writer(tmp_path: Path) -> None:
    source = tmp_path / "source.md"
    os.mkfifo(source)
    # The child bounds a regression that would otherwise hang the whole suite.
    # Use this checkout's source even if the interpreter has an editable install.
    code = """
import sys
sys.path.insert(0, sys.argv[1])
from forge.application.source_ingestion import SourceImportError, import_local_source
try:
    import_local_source(__import__("pathlib").Path(sys.argv[2]))
except SourceImportError as error:
    assert "regular file" in str(error)
else:
    raise AssertionError("A named pipe must not be accepted as a source")
"""
    subprocess.run(
        [sys.executable, "-B", "-c", code, str(Path(__file__).parents[2] / "src"), str(source)],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
