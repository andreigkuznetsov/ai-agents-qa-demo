import unittest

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


class TestFirstVDSEnvironment(unittest.TestCase):
    def test_firstvds_requires_compose_path_instead_of_inherited_path(self) -> None:
        self.assertFalse(valid_environment([*IMAGE_ENV, f"PATH={FIRSTVDS_IMAGE_PATH}"]))
        self.assertTrue(valid_environment([*IMAGE_ENV, f"PATH={OPERATOR_PATH}"]))

    def test_firstvds_rejects_noncanonical_path(self) -> None:
        for path in (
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
        ):
            with self.subTest(path=path):
                self.assertFalse(valid_environment([*IMAGE_ENV, f"PATH={path}"]))

    def test_firstvds_rejects_missing_duplicate_or_extra_environment(self) -> None:
        self.assertFalse(valid_environment(IMAGE_ENV))
        self.assertFalse(valid_environment(None))
        expected = [*IMAGE_ENV, f"PATH={OPERATOR_PATH}"]
        self.assertFalse(valid_environment([*expected, f"PATH={OPERATOR_PATH}"]))
        self.assertFalse(valid_environment([*expected, "PATH=/tmp"]))
        self.assertFalse(valid_environment([*expected, "LANG=C.UTF-8"]))
        self.assertFalse(valid_environment([*expected, "PYTHONPATH=/tmp"]))
        self.assertFalse(valid_environment([*expected, "LD_PRELOAD=/tmp/fixture.so"]))
