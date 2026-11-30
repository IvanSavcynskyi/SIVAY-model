"""Run the suite in a disposable Compose container, including isolated PostgreSQL integration."""
import os

import pytest


def main():
    database = os.environ.pop("SIVAY_DATABASE_URL", "")
    if not database.startswith("postgresql"):
        raise SystemExit("Run in a disposable Compose container with the tests directory mounted.")
    os.environ["SIVAY_TEST_POSTGRES_URL"] = database
    os.environ.pop("SIVAY_API_KEY", None)
    return pytest.main(["-o", "addopts=", "-q"])


if __name__ == "__main__":
    raise SystemExit(main())
