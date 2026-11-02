from ingenialink.tsn import add


def test_native_add() -> None:
    assert add(2, 3) == 5
