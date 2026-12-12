"""Validate the environment returned by Docker inspect for the operator."""

OPERATOR_PATH = "/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"
_FIXED_ENTRIES = frozenset(
    {
        f"PATH={OPERATOR_PATH}",
        "LANG=C.UTF-8",
        "PYTHON_VERSION=3.13.18",
        "PYTHONDONTWRITEBYTECODE=1",
        "PYTHONUNBUFFERED=1",
        "UV_PYTHON_DOWNLOADS=never",
    }
)
_IMAGE_METADATA = ("PYTHON_SHA256=", "GPG_KEY=")


def valid_environment(entries: object) -> bool:
    if not isinstance(entries, list):
        return False
    keys: set[str] = set()
    for entry in entries:
        if not isinstance(entry, str):
            return False
        key = entry.partition("=")[0]
        if key in keys or (
            entry not in _FIXED_ENTRIES and not entry.startswith(_IMAGE_METADATA)
        ):
            return False
        keys.add(key)
    return "PATH" in keys
