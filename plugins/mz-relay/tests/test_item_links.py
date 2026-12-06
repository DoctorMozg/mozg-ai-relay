"""Validation shared by Board and Notes links."""

import pytest
from mz_relay.ext import item_links
from mz_relay.extensions import ExtensionError


@pytest.mark.parametrize(
    "value",
    [
        None,
        {"kind": "note", "id": 1},
        [{"kind": "note", "id": True}],
        [{"kind": "file", "path": "/etc/hosts"}],
        [{"kind": "file", "path": "docs/../README.md"}],
        [{"kind": "file", "path": r"docs\README.md"}],
        [{"kind": "file", "path": "README.md", "line": 0}],
        [{"kind": "file", "path": "README.md", "revision": "main"}],
        [{"kind": "ticket", "id": "bad path"}],
        [{"kind": "url", "url": "file:///README.md"}],
        [{"kind": "url", "url": "https://user@example.com/"}],
        [{"kind": "url", "url": "https://example.com:99999/"}],
        [{"kind": "url", "url": "https://example.com/path\nnext"}],
        [{"kind": "note", "id": 1, "url": "https://example.com/"}],
        [{"kind": "url", "url": f"https://example.com/{'a' * 2000}{i}"} for i in range(5)],
    ],
)
def test_rejects_invalid_links(value: object) -> None:
    with pytest.raises(ExtensionError) as err:
        item_links.parse_links(value)
    assert err.value.code == "invalid_args"


def test_appending_exact_links_is_idempotent() -> None:
    first = item_links.parse_links(
        [{"kind": "file", "path": "src/example.py", "line": 12, "revision": "A" * 40}]
    )
    assert first == [{"kind": "file", "path": "src/example.py", "line": 12, "revision": "a" * 40}]
    incoming = item_links.parse_links(
        [*first, {"kind": "ticket", "id": "my-project-2"}, {"kind": "note", "id": 1}]
    )
    stored = item_links.dump_links(first)
    assert item_links.merge_links(stored, incoming) == incoming
    with pytest.raises(ExtensionError, match="at most"):
        item_links.merge_links(
            stored,
            item_links.parse_links(
                [{"kind": "note", "id": index} for index in range(1, item_links.MAX_LINKS + 1)]
            ),
        )
