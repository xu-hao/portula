"""Keep the standalone platform install guides structurally aligned."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FENCED_BLOCK = re.compile(
    r"^[ \t]*(?P<fence>(?P<marker>`|~)(?P=marker){2,})[^\n]*\n"
    r"(?P<commands>.*?)^[ \t]*(?P=fence)(?P=marker)*[ \t]*$",
    re.MULTILINE | re.DOTALL,
)

POWERSHELL_FORMS = re.compile(
    r"^[ \t]*(?:PS[ \t]+.*>|&[ \t]+|(?:pwsh|powershell)\b)"
    r"|\$HOME\\|\$\{?env:|\b[\w-]+\.(?:exe|ps1)\b"
    r"|(?<!\w)(?:[a-z]:\\|\.\.?\\)"
    r"|\b(?:add|clear|copy|enter|expand|export|foreach|get|import|invoke|join|move|new|"
    r"out|pop|push|read|remove|rename|resolve|select|set|split|start|stop|test|where|write)"
    r"-[a-z]\w*(?=\s|$|[|;)])",
    re.IGNORECASE,
)

POSIX_FORMS = re.compile(
    r"(?:^|[;&|()])[ \t]*(?:\$[ \t]+|(?:sudo|apt(?:-get)?|command|export|chmod|source|"
    r"python3|cat|rm|touch|which|bash|sh|tmux)\b|mkdir[ \t]+-p\b|[a-z_]\w*=)"
    # Match path prefixes at a token boundary without matching slashes in URLs.
    r"|(?<![\w:/-])(?:/[\w.-]|\.\.?/|~/|\$(?:HOME|\{HOME\})/)",
    re.IGNORECASE,
)


def structure(text):
    return [line for line in text.splitlines()
            if re.match(r'^#{2,} ', line)]


STEP_HEADING = re.compile(r'^## (?P<number>\d+)\. ')


def test_install_guides_have_matching_structure():
    linux = (ROOT / 'docs/install-linux.md').read_text(encoding='utf-8')
    windows = (ROOT / 'docs/install-windows.md').read_text(encoding='utf-8')
    sections = structure(linux)
    assert sections == structure(windows)
    steps = [(index, int(match['number']))
             for index, line in enumerate(sections)
             if (match := STEP_HEADING.match(line))]
    assert [number for _, number in steps] == list(range(1, 14))
    for position, (start, number) in enumerate(steps):
        end = steps[position + 1][0] if position + 1 < len(steps) else len(sections)
        headings = sections[start + 1:end]
        required = ['### Purpose', '### Commands', '### Expected result']
        assert [heading for heading in headings if heading in required] == required, number


def test_install_guide_commands_are_platform_specific():
    linux = (ROOT / 'docs/install-linux.md').read_text(encoding='utf-8')
    windows = (ROOT / 'docs/install-windows.md').read_text(encoding='utf-8')
    for platform, guide, foreign_forms in (
        ('Linux', linux, POWERSHELL_FORMS),
        ('Windows', windows, POSIX_FORMS),
    ):
        blocks = list(FENCED_BLOCK.finditer(guide))
        assert blocks, f'{platform} guide has no fenced command blocks'
        for block in blocks:
            shell = "sh" if platform == "Linux" else "powershell"
            language = block[0].splitlines()[0][len(block["fence"]):].strip()
            if language == "json":
                json.loads(block['commands'])
                continue
            if language == "text":
                continue
            assert language == shell
            for line in block['commands'].splitlines():
                assert not foreign_forms.search(line), f'{platform} guide has foreign shell syntax: {line}'
