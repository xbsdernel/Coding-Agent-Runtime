from lists import unique_sorted


def test_sorted_unique():
    assert unique_sorted([3, 1, 3, 2, 1]) == [1, 2, 3]


def test_empty():
    assert unique_sorted([]) == []


def test_single():
    assert unique_sorted([5]) == [5]
