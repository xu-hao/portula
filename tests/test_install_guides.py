"""Keep the standalone platform install guides structurally aligned."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def structure(text):
    return [line for line in text.splitlines()
            if re.match(r'^#{2,} ', line)]


def test_install_guides_have_matching_structure():
    linux = (ROOT / 'docs/install-linux.md').read_text()
    windows = (ROOT / 'docs/install-windows.md').read_text()
    sections = structure(linux)
    assert sections == structure(windows)
    assert len(sections) == 13 * 4
    for number in range(1, 14):
        heading, *parts = sections[(number - 1) * 4:number * 4]
        assert heading.startswith(f'## {number}. ')
        assert parts == ['### Purpose', '### Commands', '### Expected result']


def test_install_guide_commands_are_platform_specific():
    linux = (ROOT / 'docs/install-linux.md').read_text()
    windows = (ROOT / 'docs/install-windows.md').read_text()
    assert not re.search(r'(?im)^\s*PS\s+[^\n]*>|\b[\w-]+\.exe\b', linux)
    for block in re.findall(r'```[^\n]*\n(.*?)```', windows, re.S):
        assert not re.search(
            r'(?m)^\s*(?:\$\s+|(?:sudo|apt(?:-get)?|command|export|chmod|source|python3|cat|rm|touch|which|bash|sh)\b|mkdir\s+-p\b|\./)',
            block,
        )
