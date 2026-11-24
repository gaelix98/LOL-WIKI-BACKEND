from lolwiki.retrieval import patch_history


def test_timeline_preserves_subsections_modes_and_numeric_order(tmp_path):
    notes = tmp_path / "knowledge" / "patches"
    notes.mkdir(parents=True)
    (notes / "26.10.md").write_text("## Arena\n- Echo now has a shorter cooldown.")
    (notes / "26.9.md").write_text(
        "## Champions\n### Echo\n#### Q\n- Damage: 3 to 4\n### Other\n- Not relevant")
    (notes / "26.8.md").write_text("## Champions\n### Echoes\n- Unrelated.")
    (notes / "26.10-example.md").write_text("## Echo\n- Duplicate example.")

    covered, evidence = patch_history(tmp_path, "Echo")
    assert covered == ["26.8", "26.9", "26.10"]
    assert [(r["game_patch"], r["mode"]) for r in evidence] == [
        ("26.9", "Summoner's Rift / Main Game"),
        ("26.10", "Arena"),
    ]
    assert evidence[0]["source_type"] == "game_patch_notes"
    assert evidence[0]["text"] == "Champions / Echo / Q: Damage: 3 to 4"
    assert evidence[1]["text"].startswith("Arena:")


def test_timeline_separates_modes_and_captures_flat_classic_blocks(tmp_path):
    notes = tmp_path / "knowledge" / "patches"
    notes.mkdir(parents=True)
    (notes / "26.19.md").write_text(
        "## Classic\n### Champions\n"
        "- Shyvana is the subject of balance adjustments.\n"
        "- Maximum Duration Extension : 4 ⇒ 6\n"
        "- Twisted Fate is the subject of the current balance update.\n"
        "- Cooldown : 120 ⇒ 135\n",
        encoding="utf-8",
    )
    (notes / "26.20.md").write_text(
        "## Classic\n### Bugfixes\n"
        "- Shyvana's Burnout (W) can no longer be cast while active.\n"
        "## Bugfixes & QoL Changes\n"
        "- Shyvana's Dragon's Descent now cancels enemy teleports.\n",
        encoding="utf-8",
    )

    _, evidence = patch_history(tmp_path, "Shyvana")
    assert [(r["game_patch"], r["mode"]) for r in evidence] == [
        ("26.19", "League Classic"),
        ("26.20", "League Classic"),
        ("26.20", "Bugfixes & QoL"),
    ]
    assert "Maximum Duration Extension : 4 ⇒ 6" in evidence[0]["text"]
    assert "Twisted Fate" not in evidence[0]["text"]
    assert "135" not in evidence[0]["text"]
