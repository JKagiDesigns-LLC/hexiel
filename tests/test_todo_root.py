from hexiel import todo as todo_mod


def test_creates_root_todo_md(tmp_path):
    todo_mod.action_create({"title": "t", "steps": ["a", "b"]}, str(tmp_path))
    assert (tmp_path / "todo.md").is_file()
    assert not (tmp_path / ".hexiel").exists()


def test_uses_existing_case_insensitive_and_preserves_content(tmp_path):
    f = tmp_path / "TODO.md"
    f.write_text("# Roadmap\n\nSome prose.\n\n## Now\n- [ ] one\n- [x] two\n\n## Notes\nkeep me\n")
    todo_mod.action_update({"step": "one", "state": "~"}, str(tmp_path))
    todo_mod.action_add({"step": "three", "after": "one"}, str(tmp_path))
    todo_mod.action_left_off({"note": "mid"}, str(tmp_path))
    assert not (tmp_path / "todo.md").exists() or (tmp_path / "todo.md").samefile(f)
    text = f.read_text()
    assert "Some prose." in text and "## Notes\nkeep me" in text
    assert "- [~] one\n- [ ] three\n- [x] two" in text
    assert "where we left off: mid" in text


def test_create_on_existing_file_appends_section(tmp_path):
    f = tmp_path / "todo.md"
    f.write_text("# mine\n- [ ] old\n")
    todo_mod.action_create({"title": "New work", "steps": ["x"]}, str(tmp_path))
    text = f.read_text()
    assert text.startswith("# mine\n- [ ] old\n") and "## New work" in text and "- [ ] x" in text


def test_list_shows_open_steps_and_counts_done_ones(tmp_path):
    from hexiel import todo
    todo.action_create({"title": "t", "steps": [f"step {i}" for i in range(6)]}, str(tmp_path))
    for i in range(4):
        todo.action_update({"step": f"step {i}", "state": "x"}, str(tmp_path))
    out = todo.action_list({}, str(tmp_path))
    assert "step 4" in out and "step 0" not in out and "4/6 done" in out
    assert "step 0" in todo.action_list({"all": True}, str(tmp_path))
    miss = todo.action_update({"step": "nope"}, str(tmp_path))
    assert "step 5" in miss and "step 1" not in miss and "4 done not shown" in miss


def test_update_takes_a_step_number_as_well_as_its_text(tmp_path):
    """Regression (ticket fea65c6fbd11, hexiel 0.8.0, still reproducible on 1.9.5): a model that read the
    numbered list and sent `{"step": 1}` reached `.strip()` on an int and raised
    `AttributeError: 'int' object has no attribute 'strip'`, aborting the turn. A number is now the 1-based
    step from the list; text still matches as before; anything else is explained, never raised."""
    (tmp_path / "todo.md").write_text("# todo — numbered\n\n- [ ] one\n- [ ] two\n- [ ] three\n")
    assert "two" in todo_mod.action_update({"step": 2}, str(tmp_path))          # 1-based, as listed
    assert "one" in todo_mod.action_update({"step": 1}, str(tmp_path))
    assert "three" in todo_mod.action_update({"step": "three"}, str(tmp_path))  # text still works
    for bad, want in [(99, "out of range"), (None, "give the step")]:
        out = todo_mod.action_update({"step": bad}, str(tmp_path))
        assert out.startswith("error:") and want.split()[0] in out, (bad, out)
    # a bool is not a step number (True would otherwise mean step 1) — it falls through to the text search
    assert todo_mod.action_update({"step": True}, str(tmp_path)).startswith("error: no step matches")
