"""Find statements and Redis commands that the SQLite version refuses, in the log of the Coolify container."""
import re

# The name of the service fills at least eight characters.
LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d  (?:\S{8,}|.{8})  (.*)$")
ERROR = re.compile(r"SQLite cannot run|SQL logic error|no such (?:column|table|function)|runtimestore: |"
                   r"sql: |database is locked|constraint failed", re.IGNORECASE)
# The report is public, so values of the run are removed.
VALUES = [(re.compile(r"\S+@\S+\.\w+"), "<email>"), (re.compile(r"\b(?=\w*\d)[a-z0-9]{20,}\b", re.IGNORECASE), "<id>"),
          (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<ip>"), (re.compile(r"\s+"), " ")]


def find(log):
    """Return {error: times}. The lines of one statement follow each other and start with white space."""
    found, current = {}, None
    for raw in [*log.splitlines(), ""]:
        match = LINE.match(raw)
        text = match[1] if match else ""
        if current and text[:1].isspace():
            current += " " + text.strip()
            continue
        if current:
            for pattern, value in VALUES:
                current = pattern.sub(value, current)
            found[current[:700]] = found.get(current[:700], 0) + 1
        current = text if ERROR.search(text) else None
    return found


def merge(jobs):
    """Combine [(name of the job, {error: times})] to one line for each error, the most frequent first."""
    total = {}
    for name, errors in jobs:
        for error, times in errors.items():
            row = total.setdefault(error, [0, set()])
            row[0] += times
            row[1].add(name)
    return [f"SQLITE {times}x in {', '.join(sorted(names)[:4])}{' and more' if len(names) > 4 else ''}: {error}"
            for error, (times, names) in sorted(total.items(), key=lambda item: -item[1][0])]
