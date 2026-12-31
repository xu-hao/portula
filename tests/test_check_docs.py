"""Exercise the check script's real Sphinx stage, including repeat builds."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_check_docs_rejects_unresolved_link_on_every_run(tmp_path: Path) -> None:
    pytest.importorskip("sphinx")
    if shutil.which("bash") is None:
        pytest.skip("scripts/check requires bash")
    with tempfile.TemporaryDirectory(dir=tmp_path) as temporary:
        repo = Path(temporary) / "repo"
        # Copy the inputs consumed by the docs stage, never existing build caches.
        shutil.copytree(ROOT / "docs", repo / "docs", ignore=shutil.ignore_patterns("_build"))
        shutil.copytree(ROOT / "scripts", repo / "scripts")
        shutil.copy2(ROOT / "README.md", repo / "README.md")
        shutil.copy2(ROOT / "CHANGELOG.md", repo / "CHANGELOG.md")
        page = repo / "docs" / "index.md"
        original = page.read_text()
        page.write_text(original + "\n[Broken reference](issue-91-missing-page.md)\n")

        def build() -> subprocess.CompletedProcess[str]:
            # Run the public script with real Sphinx. Other Python stages are
            # bypassed to avoid recursively invoking pytest or building wheels.
            result = subprocess.run(
                ["bash", "-c", '''
python() {
    if [[ "$1" == "-m" && "$2" == "sphinx" ]]; then
        "$DOCS_TEST_PYTHON" "$@"
    fi
}
DOCS_TEST_PYTHON="$1"
source scripts/check
''', "docs-test", sys.executable],
                cwd=repo, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=120,
            )
            print(f"docs build exit={result.returncode}\n{result.stdout}")
            return result

        for attempt in (1, 2):
            result = build()
            assert result.returncode != 0, f"build {attempt} accepted an unresolved link\n{result.stdout}"
            assert "issue-91-missing-page" in result.stdout
            assert (repo / "docs/_build/html/index.html").is_file()

        page.write_text(original)
        result = build()
        assert result.returncode == 0, result.stdout
        assert (repo / "docs/_build/html/index.html").is_file()
