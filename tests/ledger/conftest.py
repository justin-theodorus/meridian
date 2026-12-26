from uuid import UUID, uuid4

import pytest


@pytest.fixture
def account_id() -> UUID:
    return uuid4()
