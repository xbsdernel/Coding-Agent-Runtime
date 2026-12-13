from grades import letter_grade


def test_boundaries():
    assert letter_grade(90) == "A"
    assert letter_grade(80) == "B"
    assert letter_grade(70) == "C"
    assert letter_grade(60) == "D"


def test_mid_scores():
    assert letter_grade(95) == "A"
    assert letter_grade(59) == "F"
