from unittest.mock import AsyncMock, MagicMock

import pytest
from pymongo.errors import InvalidOperation

from saltbox_sdk.db.mongo.config import get_mongo_session_with_transaction
from saltbox_sdk.db.mongo.transaction import get_managed_transaction


@pytest.mark.asyncio
@pytest.mark.parametrize('rollback', [True, False])
async def test_hook_on_outer_commit(rollback):
    hook = AsyncMock()
    session = MagicMock(in_transaction=False)
    session.__aenter__.return_value = session
    session.start_transaction = AsyncMock(return_value=MagicMock())
    try:
        async with get_mongo_session_with_transaction(session) as current:
            current.in_transaction = True
            async with get_mongo_session_with_transaction(current) as inner:
                get_managed_transaction(inner).on_commit(hook)
            hook.assert_not_called()
            if rollback:
                raise ValueError('abort')
    except ValueError:
        assert rollback
    assert hook.await_count == int(not rollback)
    with pytest.raises(InvalidOperation):
        get_managed_transaction(session)
