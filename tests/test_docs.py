"""Docs must exist in all four languages, carry the disclaimer, and keep the same structure."""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import check_docs_sync  # noqa: E402

SUFFIXES = ["", ".zh-TW", ".ja", ".th"]
READMES = [ROOT / f"README{s}.md" for s in SUFFIXES]
GUIDES = [ROOT / "docs" / f"GUIDE{s}.md" for s in SUFFIXES]
ALL = READMES + GUIDES


def h2_count(path: Path) -> int:
    text = re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.S)
    return len(re.findall(r"^## ", text, flags=re.M))


@pytest.mark.parametrize("path", ALL, ids=lambda p: p.name)
def test_exists_with_disclaimer_anchor(path):
    assert path.is_file(), f"missing {path}"
    assert '<a id="disclaimer"></a>' in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", ALL, ids=lambda p: p.name)
def test_language_switcher(path):
    head = "\n".join(path.read_text(encoding="utf-8").splitlines()[:5])
    for suf in SUFFIXES:
        stem = "README" if path in READMES else "GUIDE"
        if (stem == "README") == (path in READMES) and path.name == f"{stem}{suf}.md":
            continue  # current language is plain text, not a link
        assert f"({stem}{suf}.md)" in head


@pytest.mark.parametrize("group", [READMES, GUIDES], ids=["README", "GUIDE"])
def test_structure_parity(group):
    counts = {p.name: h2_count(p) for p in group}
    assert len(set(counts.values())) == 1, f"## heading counts differ: {counts}"


@pytest.mark.parametrize("name", ["CLAUDE.md", "AGENTS.md", "CONTRIBUTING.md"])
def test_contributor_docs_exist(name):
    assert (ROOT / name).is_file()


def test_readme_disclaimer_text_mentions_key_points():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for needle in ["Unofficial", "suspension", "LINE Corporation", "never commit"]:
        assert needle.lower() in text.lower()


# ---- tools/check_docs_sync.py ----
def test_sync_no_code_changes_ok():
    assert check_docs_sync.check(["tests/test_x.py"])[0]


def test_sync_code_without_docs_fails():
    ok, msg = check_docs_sync.check(["plugins/line-cli/skills/line-cli/SKILL.md"])
    assert not ok and "no-docs" in msg


def test_sync_code_with_docs_ok():
    assert check_docs_sync.check(["plugins/x/a.py", "CHANGELOG.md"])[0]
    assert check_docs_sync.check([".claude-plugin/marketplace.json", "docs/GUIDE.ja.md"])[0]


def test_sync_label_bypass():
    assert check_docs_sync.check(["plugins/x/a.py"], ["no-docs"])[0]
    assert not check_docs_sync.check(["plugins/x/a.py"], ["bug"])[0]


def test_sync_windows_paths():
    assert not check_docs_sync.check(["plugins\\x\\a.py"])[0]


# ---- the pinned line-cli version ----
def test_documented_line_version_matches_pin():
    skill = ROOT / "plugins" / "line-cli" / "skills" / "line-cli"
    config = (skill / "scripts" / "linecore" / "config.py").read_text(encoding="utf-8")
    pin = re.search(r'^LINE_CLI_VERSION = "(v[0-9.]+)"', config, flags=re.M).group(1)
    front = (skill / "SKILL.md").read_text(encoding="utf-8")
    assert re.findall(r"line-cli-version: (\S+)", front) == [pin]
    references = sorted((skill / "references").glob("*.md"))
    assert references
    for path in references:
        text = path.read_text(encoding="utf-8")
        assert re.findall(r"^Matches line-cli (v[0-9.]+)", text, flags=re.M) == [pin], path.name


@pytest.mark.parametrize(
    ("name", "stale"),
    [
        # the pinned release has not been run live, so the install step must not call it tested
        ("docs/GUIDE.md", "tested release"),
        ("docs/GUIDE.zh-TW.md", "已測試的發行版本"),
        ("docs/GUIDE.ja.md", "テスト済みの特定のリリース"),
        ("docs/GUIDE.th.md", "รีลีสเฉพาะที่ทดสอบแล้ว"),
        # 20 MiB is the archive's limit; `download --max-size` fetches more
        ("docs/GUIDE.md", "files over 20 MiB, and media"),
        ("docs/GUIDE.zh-TW.md", "超過 20 MiB 的檔案，以及"),
        ("docs/GUIDE.ja.md", "20 MiB を超えるファイル、外部リンク"),
        ("docs/GUIDE.th.md", "ไฟล์ที่เกิน 20 MiB และสื่อ"),
        ("docs/GUIDE.md", "the most this client can fetch"),
        ("docs/GUIDE.zh-TW.md", "此用戶端能抓取的上限"),
        ("docs/GUIDE.ja.md", "本クライアントが取得できる上限"),
        ("docs/GUIDE.th.md", "ค่าสูงสุดที่ไคลเอนต์นี้ดึงได้"),
        # "then nothing is delivered" is about old-key peers, not about the pinned release
        ("README.md", "run live. Then nothing"),
        ("README.ja.md", "実機確認をしていません。その場合"),
    ],
)
def test_no_stale_claims_about_the_pinned_line(name, stale):
    assert stale not in (ROOT / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("suffix", ["", ".zh-TW", ".ja", ".th"])
def test_guide_says_the_skipped_vip_notice_is_windows_only(suffix):
    text = (ROOT / "docs" / f"GUIDE{suffix}.md").read_text(encoding="utf-8")
    (row,) = [r for r in text.splitlines() if r.startswith("|") and "VIP" in r and "ID" in r]
    assert "Windows" in row and "macOS" in row and "Linux" in row


def test_skill_tells_the_agent_to_check_skipped_entries():
    skill = ROOT / "plugins" / "line-cli" / "skills" / "line-cli" / "SKILL.md"
    assert skill.read_text(encoding="utf-8").count("`skipped_entries`") >= 2
