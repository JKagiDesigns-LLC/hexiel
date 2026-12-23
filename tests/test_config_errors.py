"""Hand-edited config.toml mistakes give a readable message, not a Python traceback."""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hexiel.config as config

GOOD = '[models.x]\nprovider = "openai"\nmodel = "m"\nbase_url = "http://h/v1"\n'


def load(tmp_path, monkeypatch, text, **kw):
    path = tmp_path / "config.toml"
    path.write_text(text)
    monkeypatch.setattr(config, "CONFIG_FILE", path)
    return config.load_config(**kw)


@pytest.mark.parametrize("text, fragment", [
    ('[models.x]\nprovider = "openai"\nmodel = "m"\nbogus = 1\n', "unknown setting(s): bogus"),
    ('[models.x]\nmodel = "m"\n', "needs provider"),
    ('[models.x]\nprovider = "openai"\n', "needs model"),
    ('[models]\nx = 3\n', "must be a table"),
    (GOOD + '[settings]\ncompact_threshold = "high"\n', "wrong type or format"),
])
def test_bad_values_are_explained(tmp_path, monkeypatch, text, fragment):
    with pytest.raises(SystemExit) as exc:
        load(tmp_path, monkeypatch, text)
    assert "bad config" in str(exc.value) and fragment in str(exc.value)


def test_default_must_name_a_real_profile(tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match=r"default = 'nope' is not one of your \[models\.\*\] profiles \(you have: x\)"):
        load(tmp_path, monkeypatch, 'default = "nope"\n' + GOOD)
    with pytest.raises(ValueError, match=r"--model 'ghost' is not one of your"):        # callers fall back on this
        load(tmp_path, monkeypatch, GOOD, model_override="ghost")


def test_valid_config_still_loads_and_delegate_settings_are_normalised(tmp_path, monkeypatch):
    cfg = load(tmp_path, monkeypatch, 'default = "x"\n' + GOOD + '[settings]\nauto_delegate = "ASK"\ndelegate_retries = -3\n')
    assert cfg.default_model == "x" and cfg.settings.auto_delegate == "ask" and cfg.settings.delegate_retries == 0
    odd = load(tmp_path, monkeypatch, GOOD + '[settings]\nauto_delegate = "sometimes"\n')
    assert odd.settings.auto_delegate == "off"                              # unknown value = the safe default


def test_load_config_never_replaces_an_existing_file(tmp_path, monkeypatch):
    """The starter config is created only when the file is absent; an existing file is never overwritten."""
    from hexiel import config as config_mod
    path = tmp_path / "config.toml"
    original = 'default = "mine"\n[models.mine]\nprovider = "openai"\nmodel = "m"\n'
    path.write_text(original)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", path)
    cfg = config_mod.load_config()
    assert cfg.default_model == "mine"
    assert path.read_text() == original


def test_starter_config_is_created_when_missing_and_logged(tmp_path, monkeypatch):
    from hexiel import config as config_mod
    path = tmp_path / "new" / "config.toml"
    monkeypatch.setattr(config_mod, "CONFIG_FILE", path)
    cfg = config_mod.load_config()
    assert path.exists() and cfg.models
    assert path.read_text() == config_mod.DEFAULT_CONFIG
    log = config_mod.home_data_dir() / "config-creations.log"
    assert log.exists() and "pid=" in log.read_text()


def test_starter_creation_does_not_clobber_a_concurrent_winner(tmp_path, monkeypatch):
    from hexiel import config as config_mod
    path = tmp_path / "config.toml"
    monkeypatch.setattr(config_mod, "CONFIG_FILE", path)
    real_link = os.link

    def racing_link(src, dst):
        Path(dst).write_text('default = "w"\n[models.w]\nprovider = "openai"\nmodel = "w"\n')
        return real_link(src, dst)                # raises FileExistsError: the winner stays
    monkeypatch.setattr(os, "link", racing_link)
    assert config_mod.load_config().default_model == "w"
    assert "default = \"w\"" in path.read_text()
