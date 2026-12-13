from shop.cart import total


def test_empty():
    assert total([]) == 0.0


def test_one_item():
    assert total([100.0]) == 110.0


def test_two_items():
    assert total([10.0, 20.0]) == 33.0
