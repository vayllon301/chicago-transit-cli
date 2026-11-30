import re
from pathlib import Path


def test_actions_are_pinned_to_commits():
    workflows = Path(__file__).parent.parent / ".github" / "workflows"
    uses = [u for f in workflows.glob("*.yml") for u in re.findall(r"uses:\s*(\S+)", f.read_text(encoding="utf-8"))]
    assert uses and all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in uses), uses
