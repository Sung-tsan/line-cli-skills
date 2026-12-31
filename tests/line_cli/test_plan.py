"""plan_digest: the hashes a user approved must not change when the code is reorganised."""

from __future__ import annotations

from pathlib import Path

from linecore import attach
from linecore.plan import plan_digest

from .helpers import load_script

broadcast = load_script("broadcast")

IDS = ["U" + "A" * 43, "C" + "E" * 43]


def test_broadcast_plan_hashes_are_those_of_the_code_before_the_refactor(tmp_path, monkeypatch):
    # The three values were computed by broadcast.plan_hash before plan.py and attach.py existed.
    monkeypatch.chdir(tmp_path)  # the path is part of the hash, so it has to be relative
    Path("menu.pdf").write_bytes(b"%PDF-1.7\n")
    facts = attach.inspect("menu.pdf", broadcast.load_config_safe()[0], config_error=None)
    relative = Path("menu.pdf")

    def message(text, with_file, allow=False):
        if not with_file:
            return broadcast.Message(text, None, allow)
        return broadcast.Message(text, relative, allow, facts)

    assert broadcast.plan_hash(IDS, message("héllo 晚安\nx", False)) == "1570ce05e8e6"
    assert broadcast.plan_hash(IDS, message("menu", True)) == "829ca001221c"
    assert broadcast.plan_hash(IDS, message(None, True, allow=True)) == "06ef992e6649"


def test_plan_digest_ignores_key_order():
    assert plan_digest({"a": 1, "b": "é"}) == plan_digest({"b": "é", "a": 1})
    assert len(plan_digest({})) == 12
