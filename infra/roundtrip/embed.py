"""Copy service.py and loadgen/handler.py into the round-trip templates.

Every YAML block scalar whose header line ends in ``# embed: <file>`` gets that file's text, so
EC2, Lambda and Fargate run byte-for-byte the same service code. Run after editing either file:
``python infra/roundtrip/embed.py`` (tests/test_roundtrip_templates.py checks it was run).
"""

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEMPLATES = ["asg-alb.yaml", "lambda-alb.yaml", "fargate-alb.yaml", "loadgen/loadgen.yaml"]
MARKER = re.compile(r"\|\s+# embed: (\S+)\s*$")


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip())


def embed(text: str) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        match = MARKER.search(line)
        if not match:
            continue
        marker = indent_of(line)
        old: list[str] = []
        while i < len(lines) and (not lines[i].strip() or indent_of(lines[i]) > marker):
            old.append(lines[i])  # the previous copy, dropped
            i += 1
        blanks = len(old) - len("".join(old).rstrip().splitlines(keepends=True)) if old else 0
        pad = " " * (marker + 2)
        code = (HERE / match.group(1)).read_text("utf-8")
        out += [f"{pad}{c}" if c.strip() else "\n" for c in code.splitlines(keepends=True)]
        out += ["\n"] * blanks  # keep the blank lines that separated the block from the next key
    return "".join(out)


def main() -> None:
    for name in TEMPLATES:
        path = HERE / name
        path.write_text(embed(path.read_text("utf-8")), "utf-8", newline="\n")


if __name__ == "__main__":
    main()
