"""File paths as teammates and agents write them. They name drafts in the database, never real files."""


def repo_path(value: str) -> str:
    """A relative path inside the project, such as `frontend/login.tsx` or the glob `frontend/**`."""
    value = value.strip().removeprefix("./")
    if (
        not value
        or value.startswith("/")
        or "\\" in value
        or any(part in ("", ".", "..") for part in value.split("/"))
        or not value.isprintable()
    ):
        raise ValueError("Use a relative path such as frontend/login.tsx")
    return value
