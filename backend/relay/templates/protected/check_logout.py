import os

import pytest
from shop.contract import Client
from shop.logout import logout
from shop.store import Store


@pytest.fixture
def shop():
    store = Store()
    if os.environ["RELAY_SUITE"] == "server":
        store.sessions.update({"alpha": "one", "tablet": "one", "bravo": "two"})
    return Client("alpha"), store


def test_repeat_and_empty(shop):
    client, store = shop
    logout(client, store)
    logout(client, store)
    logout(Client(None), store)
    assert client.token is None


@pytest.mark.skipif(os.environ["RELAY_SUITE"] != "server", reason="client-only contract")
@pytest.mark.parametrize("token,expected", [("alpha", None), ("tablet", "one"), ("bravo", "two")],
                         ids=["original-invalidated", "second-device-preserved", "other-user-preserved"])
def test_session(shop, token, expected):
    client, store = shop
    logout(client, store)
    assert store.sessions.get(token) == expected
