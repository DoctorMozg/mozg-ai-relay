import pytest
from assert_runner import check_runner


@pytest.mark.parametrize(
    ("target", "system", "machine", "release", "product_type"),
    [
        ("linux-x64", "Linux", "x86_64", "6.11", None),
        ("macos15-arm64", "Darwin", "arm64", "15.7", None),
        ("macos15-x64", "Darwin", "x86_64", "15.7", None),
        ("windows-server-x64", "Windows", "AMD64", "10.0.26100", 3),
        ("windows11-x64", "Windows", "AMD64", "10.0.26100", 1),
    ],
)
def test_runner_matches_target(
    target: str, system: str, machine: str, release: str, product_type: int | None
) -> None:
    check_runner(target, (system, machine, release, product_type))


@pytest.mark.parametrize(
    ("target", "host"),
    [
        ("windows-server-x64", ("Windows", "AMD64", "10.0.20348", 3)),
        ("windows-server-x64", ("Windows", "AMD64", "10.0.26100", 1)),
        ("windows11-x64", ("Windows", "AMD64", "10.0.26100", 3)),
        ("windows11-x64", ("Windows", "ARM64", "10.0.26100", 1)),
        ("windows11-x64", ("Windows", "AMD64", "10.0.19045", 1)),
        ("macos15-arm64", ("Darwin", "x86_64", "15.7", None)),
        ("macos15-x64", ("Darwin", "x86_64", "26.0", None)),
    ],
)
def test_runner_rejects_wrong_target(target: str, host: tuple[str, str, str, int | None]) -> None:
    with pytest.raises(ValueError, match=target):
        check_runner(target, host)
