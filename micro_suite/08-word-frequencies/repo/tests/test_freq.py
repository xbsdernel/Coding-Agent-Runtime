from text.freq import word_frequencies


def test_punctuation_ignored():
    assert word_frequencies("hello, world! hello") == {"hello": 2, "world": 1}


def test_simple():
    assert word_frequencies("one two one") == {"one": 2, "two": 1}
