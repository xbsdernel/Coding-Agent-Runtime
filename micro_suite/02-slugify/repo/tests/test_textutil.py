from textutil import slugify


def test_punctuation():
    assert slugify("Hello, World!") == "hello-world"


def test_multiple_spaces():
    assert slugify("  Multiple   Spaces ") == "multiple-spaces"


def test_simple():
    assert slugify("Already-Fine 123") == "already-fine-123"
