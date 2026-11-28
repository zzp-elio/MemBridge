"""检查 STATE 与任务卡基础一致性；仅依赖标准库。"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
VALID = {"todo", "doing", "done", "blocked"}


def main() -> int:
    cards = {}
    errors = []
    for path in sorted((ROOT / "docs/tasks").glob("task-*.md")):
        parts = path.read_text(encoding="utf-8").split("---", 2)
        if len(parts) != 3 or parts[0].strip():
            errors.append(f"{path.name}: missing frontmatter")
            continue
        fields = dict(line.split(":", 1) for line in parts[1].splitlines() if ":" in line)
        fields = {k.strip(): v.strip() for k, v in fields.items()}
        ident, status = fields.get("id"), fields.get("status")
        if ident != path.stem or status not in VALID or not all(fields.get(k) for k in ("title", "created", "depends_on")):
            errors.append(f"{path.name}: invalid frontmatter")
            continue
        deps = fields["depends_on"]
        if not re.fullmatch(r"\[\s*(?:task-\d+(?:\s*,\s*task-\d+)*)?\s*\]", deps):
            errors.append(f"{path.name}: use inline depends_on list")
            continue
        cards[ident] = (status, re.findall(r"task-\d+", deps), fields["title"])
    state = (ROOT / "STATE.md").read_text(encoding="utf-8")
    entries = re.findall(r"^- \[(task-\d+)\]\(docs/tasks/(task-\d+)\.md\) \| (\w+) \| (.+)$", state, re.M)
    seen = set()
    for ident, link, status, title in entries:
        if ident in seen or ident != link or ident not in cards or (status, title) != (cards[ident][0], cards[ident][2]):
            errors.append(f"STATE: inconsistent entry {ident}")
        seen.add(ident)
    for ident, (status, deps, _) in cards.items():
        if ident not in seen:
            errors.append(f"STATE: missing {ident}")
        for dep in deps:
            if dep == ident or dep not in cards or (status in {"doing", "done"} and cards[dep][0] != "done"):
                errors.append(f"{ident}: invalid or unfinished dependency {dep}")
    if sum(status == "doing" for status, _, _ in cards.values()) > 1:
        errors.append("more than one active task")
    if errors:
        print("\n".join(errors))
        return 1
    print(f"Task consistency OK: {len(cards)} cards")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
