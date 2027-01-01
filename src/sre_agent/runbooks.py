import math
import re
from dataclasses import dataclass
from pathlib import Path

MIN_MATCHING_WORDS = 2
_WORD = re.compile(r"[a-z0-9]+")
_CAMEL_CASE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


@dataclass(frozen=True)
class Runbook:
    source: str
    title: str
    alerts: frozenset[str]
    keywords: frozenset[str]
    steps: tuple[str, ...]


def load_runbooks(directory: str) -> list[Runbook]:
    return [_parse(path) for path in sorted(Path(directory).glob("*.md"))]


def find_runbook(
    runbooks: list[Runbook], alertname: str, context: str
) -> Runbook | None:
    """Prefer a runbook that names the alert; otherwise match on distinctive words."""
    for runbook in runbooks:
        if alertname.lower() in runbook.alerts:
            return runbook

    words = _words(f"{alertname} {context}")
    best = max(runbooks, key=lambda item: _score(item, words, runbooks), default=None)
    if best is None or len(best.keywords & words) < MIN_MATCHING_WORDS:
        return None
    return best


def _score(runbook: Runbook, words: set[str], runbooks: list[Runbook]) -> float:
    return sum(
        math.log(1 + len(runbooks) / sum(word in other.keywords for other in runbooks))
        for word in runbook.keywords & words
    )


def _words(text: str) -> set[str]:
    return set(_WORD.findall(_CAMEL_CASE.sub(" ", text).lower()))


def _parse(path: Path) -> Runbook:
    title = ""
    fields = {"alerts": "", "keywords": ""}
    steps = []
    for line in path.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.partition(":")
        if line.startswith("# "):
            title = line[2:].strip()
        elif separator and name.lower() in fields:
            fields[name.lower()] = value
        elif re.match(r"\d+\. ", line):
            steps.append(line.split(". ", 1)[1].strip())
    if not title or not steps:
        raise ValueError(f"Runbook {path.name} needs a '# Title' and numbered steps")
    return Runbook(
        source=path.name,
        title=title,
        alerts=frozenset(
            name.strip().lower() for name in fields["alerts"].split(",") if name.strip()
        ),
        keywords=frozenset(_words(fields["keywords"])),
        steps=tuple(steps),
    )
