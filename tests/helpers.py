"""Small helpers shared by the tests."""
import itertools

_counter = itertools.count(1)


def fake_receipt(kind: str = "photo") -> dict:
    """A receipt like the one the bot builds from an uploaded screenshot. Each call is a new image."""
    n = next(_counter)
    return {"file_id": f"FILE-{n}", "unique_id": f"UNIQUE-{n}", "kind": kind}
