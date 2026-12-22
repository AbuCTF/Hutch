import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "check_commits.py"
ME = "Someone <someone@example.com>"


@pytest.mark.parametrize(
    "author, committer, message, fault",
    [
        (ME, ME, "v1.0.0\n\n- clients: connect claude code", None),
        (ME, ME, "v1.0.0\n\n- a: fix\n\nCo-Authored-By: Someone Else <else@example.com>", None),
        ("Claude <noreply@anthropic.com>", ME, "v1.0.0\n\n- a: fix", "the author is Claude"),
        (ME, "Claude <noreply@anthropic.com>", "v1.0.0\n\n- a: fix", "the committer is Claude"),
        (ME, ME, "v1.0.0\n\n- a: fix\n\nCo-Authored-By: Claude Opus <noreply@anthropic.com>", "take out"),
        (ME, ME, "v1.0.0\n\n- a: fix\n\nClaude-Session: https://example.com/x", "take out"),
        (ME, ME, "v1.0.0\n\n- a: fix\n\n🤖 Generated with [Claude Code](https://example.com)", "take out"),
    ],
)
def test_commits_that_name_claude_are_refused(tmp_path, author, committer, message, fault):
    def split(who):
        name, _, mail = who.partition(" <")
        return name, mail.rstrip(">")

    (an, ae), (cn, ce) = split(author), split(committer)
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    subprocess.run(
        ["git", "-c", f"user.name={cn}", "-c", f"user.email={ce}", "-c", "commit.gpgsign=false",
         "commit", "-q", "--allow-empty", f"--author={an} <{ae}>", "-F", "-"],
        cwd=tmp_path, input=message.encode(), check=True,
    )
    run = subprocess.run([sys.executable, SCRIPT], cwd=tmp_path, capture_output=True, text=True)
    assert run.returncode == bool(fault), run.stdout + run.stderr
    assert (fault or "ok") in run.stdout
