import pytest

from scripts.kt4_firstvds.check_environment import OPERATOR_PATH, valid_environment

IMAGE_ENV = [
    "LANG=C.UTF-8",
    "PYTHON_VERSION=3.13.18",
    "PYTHON_SHA256=" + "a" * 64,
    "GPG_KEY=" + "b" * 40,
    "PYTHONDONTWRITEBYTECODE=1",
    "PYTHONUNBUFFERED=1",
    "UV_PYTHON_DOWNLOADS=never",
]
FIRSTVDS_IMAGE_PATH = (
    "/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)


def test_firstvds_requires_compose_path_instead_of_inherited_path() -> None:
    assert not valid_environment([*IMAGE_ENV, f"PATH={FIRSTVDS_IMAGE_PATH}"])
    assert valid_environment([*IMAGE_ENV, f"PATH={OPERATOR_PATH}"])


@pytest.mark.parametrize(
    "path",
    [
        "",
        f":{OPERATOR_PATH}",
        f"{OPERATOR_PATH}:",
        OPERATOR_PATH.replace(":/usr/sbin", "::/usr/sbin"),
        f".:{OPERATOR_PATH}",
        f"bin:{OPERATOR_PATH}",
        f"/tmp:{OPERATOR_PATH}",
        f"{OPERATOR_PATH}:/app/.venv/bin",
        OPERATOR_PATH.replace("/usr/local/bin", "/usr/local/../local/bin"),
        "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    ],
)
def test_firstvds_rejects_noncanonical_path(path: str) -> None:
    assert not valid_environment([*IMAGE_ENV, f"PATH={path}"])


def test_firstvds_rejects_missing_duplicate_or_extra_environment() -> None:
    assert not valid_environment(IMAGE_ENV)
    assert not valid_environment(None)
    expected = [*IMAGE_ENV, f"PATH={OPERATOR_PATH}"]
    assert not valid_environment([*expected, f"PATH={OPERATOR_PATH}"])
    assert not valid_environment([*expected, "PATH=/tmp"])
    assert not valid_environment([*expected, "LANG=C.UTF-8"])
    assert not valid_environment([*expected, "PYTHONPATH=/tmp"])
    assert not valid_environment([*expected, "LD_PRELOAD=/tmp/fixture.so"])
