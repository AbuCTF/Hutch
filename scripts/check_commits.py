"""Stops commits that name an AI as author, committer or coauthor. Run it before you push; CI runs it too.

    python scripts/check_commits.py                      every commit up to HEAD
    python scripts/check_commits.py origin/master..HEAD  only your own
"""

import re
import subprocess
import sys

NAMES = re.compile(r"^claude\b|@anthropic\.com>$", re.I)
LINES = re.compile(r"^\W*(co-authored-by:.*(claude|anthropic)|claude-session:|generated (with|by) \[?claude)", re.I | re.M)


def faults(commits: str) -> list[str]:
    out = subprocess.run(
        ["git", "log", "--format=%h%x01%an <%ae>%x01%cn <%ce>%x01%B%x02", commits],
        capture_output=True, encoding="utf-8", errors="replace", check=True,
    ).stdout
    found = []
    for entry in out.split("\x02")[:-1]:
        commit, author, committer, message = entry.strip().split("\x01")
        title = message.partition("\n")[0]
        for role, name in (("author", author), ("committer", committer)):
            if NAMES.search(name):
                found.append(f"{commit} {title}: the {role} is {name}")
        if line := LINES.search(message):
            found.append(f"{commit} {title}: take out \"{line[0].strip()}\"")
    return found


if __name__ == "__main__":
    found = faults(sys.argv[1] if len(sys.argv) > 1 else "HEAD")
    print("\n".join(found) or "ok")
    sys.exit(bool(found))
