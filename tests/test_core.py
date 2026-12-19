from meridian import _core


def test_native_module_adds_two_integers() -> None:
    assert _core.add(2, 3) == 5
