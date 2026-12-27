"""Placeholder test for the Phase 1 project skeleton."""


def test_package_importable():
    import myhand
    from myhand import runtime

    assert myhand.__version__ == "0.1.0"
    assert runtime.__name__ == "myhand.runtime"
