"""Stdlib-only structural check for fenced Mermaid flowcharts used in coordination docs.

It is not a renderer. It enforces the rules the docs depend on:
- every ```mermaid block starts with a flowchart header and is closed;
- every line is a node definition, an edge, a subgraph/end, a comment, or a style line;
- solid edges (-->) carry no label and are the contains relation; dashed edges (-.->) must carry a label;
- a single block never mixes solid and dashed edges (one panel is one relation);
- every node ID that appears in an edge is defined somewhere, and each ID always has the same label across all blocks in a file (stable identities across panels);
- quotes and brackets balance per line.
Usage: python3 scripts/check-mermaid-diagrams.py FILE.md [FILE.md ...]   (exit 0 when clean)
"""
import argparse
from pathlib import Path
import re
import sys

HEADER = re.compile(r"^flowchart (TB|TD|LR|BT|RL)$")
OPEN_CLOSE = [("([", "])"), ("[[", "]]"), ("((", "))"), ("[", "]"), ("{", "}"), ("(", ")")]
NODE = re.compile(r'^([A-Za-z][A-Za-z0-9_]*)\s*(\(\[|\[\[|\(\(|\[|\{|\()\s*"([^"]*)"\s*(\]\)|\]\]|\)\)|\]|\}|\))$')
BARE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
EDGE = re.compile(r'^(.*?)\s*(-->|-\.->)(?:\|"([^"]*)"\|)?\s*(.*)$')
EXPECTED_IDS = {
    "P", "A", "B", "A1", "A2", "PF", "PC", "WA1", "WA2", "RA1", "RA2", "EA", "WB", "RB",
    "S", "S1", "S1a", "S2", "S3", "A3", "ES", "WS1", "WS2", "WS3", "WA3",
}


def check_legend(text, path):
    match = re.search(r"^## Legend\s*\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    if match is None:
        return [f"{path}: missing '## Legend' section"]
    legend = match.group(1)
    required = {
        "solid arrow meaning": ("Solid arrow `-->`", "contains", "tracker ancestry", "unlabelled"),
        "dashed arrow meaning": (
            "Dashed arrow `-.->` with a label", "manages or dispatches", "runtime ownership"
        ),
        "shape meanings": ("Square box", "Double-square box", "Stadium box"),
        "stable identity meaning": ("same ID", "same unit in every panel"),
    }
    errors = []
    for name, phrases in required.items():
        if not all(phrase in legend for phrase in phrases):
            errors.append(f"{path}: legend is missing {name}")
    return errors


def stable_ids_in_blocks(blocks):
    ids_by_line = []
    for line_no, body in blocks:
        ids = set()
        for raw in body:
            line = raw.strip()
            node = NODE.match(line)
            if node:
                ids.add(node.group(1))
                continue
            edge = EDGE.match(line)
            if edge is None:
                continue
            for segment in (edge.group(1), edge.group(4)):
                segment = segment.strip()
                node = NODE.match(segment)
                if node:
                    ids.add(node.group(1))
                elif BARE.match(segment):
                    ids.add(segment)
        ids_by_line.append((line_no, ids))
    return ids_by_line


def identifiers_in(text):
    return set(re.findall(r"(?<![A-Za-z0-9_])([A-Z]{1,3}(?:[0-9]+[a-z]?)?)(?![A-Za-z0-9_])", text))


def check_counts_table(text, path, blocks):
    nested = re.search(r"^## Nested example:[^\n]*$", text, re.MULTILINE)
    counts = re.search(r"^## Coordinator counts\s*$", text, re.MULTILINE)
    if nested is None and counts is None:
        return []
    errors = []
    if nested is None:
        return [f"{path}: missing '## Nested example' section for coordinator counts"]
    if counts is None:
        return [f"{path}: missing '## Coordinator counts' table"]
    nested_line = text[:nested.start()].count("\n") + 1
    counts_line = text[:counts.start()].count("\n") + 1
    flat_ids = set()
    nested_ids = set()
    for line_no, block_ids in stable_ids_in_blocks(blocks):
        if line_no < nested_line:
            flat_ids.update(block_ids)
        elif nested_line < line_no < counts_line:
            nested_ids.update(block_ids)
    if not nested_ids:
        errors.append(f"{path}: nested example has no Mermaid stable IDs")

    table_end = re.search(r"^## ", text[counts.end():], re.MULTILINE)
    table_text = text[counts.end():counts.end() + table_end.start()] if table_end else text[counts.end():]
    rows = 0
    for line_no, raw in enumerate(table_text.splitlines(), start=counts_line + 1):
        if not raw.startswith("|"):
            continue
        cells = [cell.strip() for cell in raw.strip().strip("|").split("|")]
        if not cells or cells[0] in {"Step", "---", ""}:
            continue
        rows += 1
        step = cells[0]
        available = nested_ids if step.startswith("N") else flat_ids
        mentioned = identifiers_in(" ".join(cells[1:]))
        missing = sorted(mentioned - available)
        if missing:
            errors.append(f"{path}:{line_no}: {step} table references IDs absent from its diagram: {missing}")
    if not rows:
        errors.append(f"{path}: coordinator counts table has no data rows")
    return errors


def parse_segment(seg, defs, errors, where):
    seg = seg.strip()
    m = NODE.match(seg)
    if m:
        ident, label = m.group(1), m.group(3)
        opener, closer = m.group(2), m.group(4)
        if (opener, closer) not in [(o, c) for o, c in OPEN_CLOSE]:
            errors.append(f"{where}: unmatched shape {opener} {closer} in {seg!r}")
        defs.setdefault(ident, set()).add(label)
        return ident
    if BARE.match(seg):
        return seg
    errors.append(f"{where}: cannot parse node segment {seg!r}")
    return None


def check_file(path):
    text = open(path, encoding="utf-8").read()
    errors, blocks = check_legend(text, path), []
    defs = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].strip() == "```mermaid":
            start = i + 1
            j = start
            while j < len(lines) and lines[j].strip() != "```":
                j += 1
            if j >= len(lines):
                errors.append(f"{path}:{i + 1}: mermaid fence never closed")
                break
            blocks.append((start + 1, lines[start:j]))
            i = j + 1
        else:
            i += 1
    if not blocks:
        errors.append(f"{path}: no ```mermaid blocks found")
    for line_no, body in blocks:
        where0 = f"{path}:{line_no}"
        content = [l.strip() for l in body if l.strip() and not l.strip().startswith("%%")]
        if not content or not HEADER.match(content[0]):
            errors.append(f"{where0}: block must start with 'flowchart TB' (or TD/LR/BT/RL)")
            continue
        depth, solid, dashed = 0, 0, 0
        for k, raw in enumerate(content[1:], start=1):
            where = f"{where0}+{k}"
            if raw.count('"') % 2:
                errors.append(f"{where}: unbalanced quotes in {raw!r}")
            if raw == "end":
                depth -= 1
                if depth < 0:
                    errors.append(f"{where}: 'end' without subgraph")
                continue
            if raw.startswith("subgraph "):
                depth += 1
                continue
            if raw.startswith(("classDef ", "class ", "style ")):
                continue
            m = EDGE.match(raw)
            if m and (("-->" in raw) or ("-.->" in raw)):
                left, op, label, right = m.group(1), m.group(2), m.group(3), m.group(4)
                if op == "-->":
                    solid += 1
                    if label is not None:
                        errors.append(f"{where}: solid contains edge must not carry a label")
                else:
                    dashed += 1
                    if not label:
                        errors.append(f"{where}: dashed manages edge must carry a label")
                # right side may carry a trailing label-less segment only
                src = parse_segment(left, defs, errors, where)
                dst = parse_segment(right, defs, errors, where)
                for ident in (src, dst):
                    if ident is None:
                        continue
                    if ident not in defs:
                        errors.append(f"{where}: node {ident} used before it is defined")
                continue
            if NODE.match(raw):
                parse_segment(raw, defs, errors, where)
                continue
            errors.append(f"{where}: unrecognised line {raw!r}")
        if depth != 0:
            errors.append(f"{where0}: subgraph not closed")
        if solid and dashed:
            errors.append(f"{where0}: one panel mixes solid contains and dashed manages edges")
        if not solid and not dashed:
            errors.append(f"{where0}: panel has no edges")
    errors.extend(check_counts_table(text, path, blocks))
    for ident, labels in sorted(defs.items()):
        if len(labels) > 1:
            errors.append(f"{path}: stable ID {ident} has conflicting labels: {sorted(labels)}")
    missing = sorted(EXPECTED_IDS - set(defs))
    extra = sorted(set(defs) - EXPECTED_IDS)
    if missing:
        errors.append(f"{path}: missing stable IDs from the diagram spec: {missing}")
    if extra:
        errors.append(f"{path}: unexpected stable IDs outside the diagram spec: {extra}")
    return len(blocks), errors, defs


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", metavar="REPORT")
    parser.add_argument("--step", help="Verify a coordinator-count row using both JSON exports.")
    parser.add_argument("--tracker", type=Path)
    parser.add_argument("--events", type=Path)
    args = parser.parse_args(argv)
    inputs = (args.step, args.tracker, args.events)
    if any(inputs) and not (all(inputs) and len(args.paths) == 1):
        parser.error("--step, --tracker and --events require each other and one report")
    paths = args.paths
    total_blocks, all_errors, all_defs = 0, [], {}
    for path in paths:
        n, errors, defs = check_file(path)
        total_blocks += n
        all_errors += errors
        for ident, labels in defs.items():
            all_defs.setdefault(ident, set()).update(labels)
    for ident, labels in sorted(all_defs.items()):
        if len(labels) > 1:
            all_errors.append(f"stable ID {ident} conflicts across files: {sorted(labels)}")
    if args.step:
        # Run the checker from this report's source distribution or checkout.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
        from portula.validation import PortulaError
        from portula.work_tree import check_ownership

        try:
            result = check_ownership(args.tracker, args.events)
        except PortulaError as exc:
            all_errors.append(str(exc))
        else:
            count = len(result["epics"])
            report = Path(paths[0]).read_text(encoding="utf-8")
            table = re.search(r"^## Coordinator counts\s*$(.*?)(?=^## |\Z)", report, re.M | re.S)
            pattern = rf"^\|\s*{re.escape(args.step)}\s*\|[^|]*\|\s*(\d+)\b"
            counts = re.findall(pattern, table[1], re.M) if table else []
            if counts != [str(count)]:
                all_errors.append(f"{args.step}: report counts {counts}, ownership check found {count}")
            else:
                print(f"{args.step}: {count} epic coordinators verified")
    print(f"blocks checked: {total_blocks}; stable IDs: {len(all_defs)}; errors: {len(all_errors)}")
    for e in all_errors:
        print("ERROR", e)
    return 1 if all_errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
