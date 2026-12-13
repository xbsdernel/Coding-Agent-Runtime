from sums import sum_first_n


def test_zero():
    assert sum_first_n([1, 2, 3], 0) == 0


def test_two():
    assert sum_first_n([1, 2, 3], 2) == 3


def test_three_of_four():
    assert sum_first_n([5, 5, 5, 5], 3) == 15


def test_empty():
    assert sum_first_n([], 3) == 0
