from shop.contract import Client
from shop.logout import logout
from shop.store import Store


def test_client_logged_out():
    client = Client("alpha")
    logout(client, Store())
    assert client.token is None
