"""History config, tags and projection (hollow.policy.history)."""

from __future__ import annotations

import pydantic
import pytest

from hollow.core.config import HistoryConfig, HollowConfig
from hollow.policy.history import HistoryRecorder, action_id, coerce, glob_to_regex
from hollow.store.history import MemoryHistoryStore

from .dogwood_rig import HISTORY, call


def recorder(**cfg):
    return HistoryRecorder(
        MemoryHistoryStore(), HistoryConfig.model_validate(cfg or HISTORY), harness="h"
    )


@pytest.mark.parametrize(
    "pattern, path, ok",
    [
        ("**/.env", ".env", True),
        ("**/.env", "/home/me/proj/.env", True),
        ("**/.env", "/home/me/proj/.env.local", False),
        ("**/.env.*", "/p/.env.local", True),
        ("**/secrets/**", "/p/secrets/a/b.txt", True),
        ("**/secrets/**", "/p/not-secrets/a", False),
        ("*.pem", "a.pem", True),
        ("*.pem", "dir/a.pem", False),
    ],
)
def test_path_globs(pattern, path, ok):
    assert bool(glob_to_regex(pattern).fullmatch(path)) is ok


def test_tags_follow_the_real_arguments_and_normalise_paths():
    tagger = recorder().tagger
    assert tagger.tags_for("Read", {"file_path": "/w/x/../.env"}) == ("secret",)
    assert tagger.tags_for("Read", {"file_path": "/w/readme.md"}) == ()
    assert tagger.tags_for("Read", {"file_path": 5}) == ()
    assert tagger.tags_for("WebFetch", {}) == ("egress",)
    assert tagger.tags_for("mcp__web__search", {}) == ("egress",)
    assert tagger.tags_for("Grep", {"file_path": "/w/.env"}) == ()  # the tag is for Read


def test_projection_keeps_only_declared_typed_fields():
    rec = recorder(record_fields={"mcp__t__*": ["days:long", "flag:bool", "name_"]})
    c = call("mcp__t__x", "t", "x", days="30", flag="yes", name_="n", other="no", nested={"a": 1})
    fields, _, key = rec.project(c)
    assert fields == {"days": 30, "name_": "n"}  # "yes" is not a bool: left out, never guessed
    assert len(key) == 64


def test_coerce():
    assert coerce(True, "long") is None and coerce(3.0, "long") == 3 and coerce("x", "long") is None
    assert coerce(5, "string") == "5" and coerce([1], "string") is None
    assert len(coerce("a" * 9999, "string")) == 512


def test_action_ids_are_identifiers():
    assert action_id("mcp__web-search__go") == "mcp__web_search__go"
    assert action_id("9lives") == "_9lives" and action_id("Bash") == "Bash"


def test_config_rejects_bad_shapes():
    for bad in (
        {"record_fields": {"T": ["a:float"]}},
        {"record_fields": {"T": ["bad name"]}},
        {"tags": {"Bad-Name": {"tool": "x"}}},
        {"tags": {"t": {"tool": "x", "field": "f"}}},
        {"tags": {"t": {}}},
        {"max_window": "forever"},
        {"max_window": "0h"},
    ):
        with pytest.raises(pydantic.ValidationError):
            HistoryConfig.model_validate(bad)
    assert HistoryConfig.model_validate({"max_window": "7d"}).horizon_s == 7 * 86400


def test_authzen_and_dogwood_gate_names_may_not_clash():
    with pytest.raises(pydantic.ValidationError, match="both"):
        HollowConfig.model_validate(
            {
                "policy": {"pdps": {"p": {"url": "http://x"}}},
                "authzen_gates": {"g": {"pdp": "p"}},
                "dogwood_gates": {"g": {"policy": "x.dw"}},
            }
        )
