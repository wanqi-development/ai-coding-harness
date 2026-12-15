from contextlib import ExitStack

import pytest

from tests.postgres_database import schema_stack


@pytest.fixture(autouse=True)
def database_schemas():
    # Helpers may allocate multiple independent databases in a single test.
    with ExitStack() as stack:
        stack.database_url = None
        token = schema_stack.set(stack)
        try:
            yield
        finally:
            schema_stack.reset(token)
