import os

import pytest

from config import mask, set_env_var


def test_set_replace_remove_env_var(tmp_path):
    p = tmp_path / ".env"
    p.write_text("# comment\nFOO_KEY=old\nOTHER=1\n# FOO_KEY=commented\n", encoding="utf-8")
    set_env_var("FOO_KEY", "new", p)
    assert p.read_text(encoding="utf-8") == "# comment\nFOO_KEY=new\nOTHER=1\n# FOO_KEY=commented\n"
    assert os.environ["FOO_KEY"] == "new"
    set_env_var("BAR_KEY", "x y", p)
    assert p.read_text(encoding="utf-8").endswith("BAR_KEY=x y\n")
    set_env_var("FOO_KEY", None, p)
    assert "FOO_KEY=new" not in p.read_text(encoding="utf-8") and "FOO_KEY" not in os.environ
    set_env_var("BAR_KEY", None, p)


def test_set_env_var_creates_file_and_rejects_bad_input(tmp_path):
    p = tmp_path / ".env"
    set_env_var("NEW_KEY", "v", p)
    assert p.read_text(encoding="utf-8") == "NEW_KEY=v\n"
    with pytest.raises(ValueError):
        set_env_var("BAD KEY", "v", p)
    with pytest.raises(ValueError):
        set_env_var("NEW_KEY", "a\nINJECTED=1", p)
    set_env_var("NEW_KEY", None, p)


def test_mask():
    assert mask(None) == "not set"
    assert mask("sk-ant-abcdefgh1234") == "set (…1234)"
