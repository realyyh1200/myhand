"""Placeholder test for the Phase 1 project skeleton."""


def test_package_importable():
    import json
    from pathlib import Path

    import myhand
    from myhand import runtime

    package = json.loads(
        (Path(__file__).resolve().parents[1] / "desktop" / "package.json").read_text(encoding="utf-8")
    )
    assert myhand.__version__ == package["version"]
    assert runtime.__name__ == "myhand.runtime"
