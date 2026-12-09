"""Environment for existing document processing subprocesses."""

import os


def processing_environment() -> dict[str, str]:
    return {
        name: value for name, value in os.environ.items()
        if not name.upper().startswith(("REFERENCE_", "C1_TEST_DATABASE_URL", "C1_RUNTIME_TEST_DATABASE_URL"))
    }
