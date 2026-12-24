"""Tests for ownership."""


from coban import ownership


def test_overlap_detection():
    files = ["web/a.ts", "api/x.py"]
    assert ownership.overlaps(["web/**"], ["web/a.ts"], files) == ["web/a.ts"]
    assert ownership.overlaps(["web/**"], ["api/**"], files) == []
    assert ownership.overlaps(["web/**"], ["web/new/**"], files)  # no files yet, still overlaps


def test_check_path_modes():
    others = {7: ["api/**"]}
    assert ownership.check_path("web/a.ts", ["web/**"], others, "strict").action == "allow"
    assert ownership.check_path("api/x.py", ["web/**"], others, "auto").action == "deny"
    assert ownership.check_path("lib/y.py", [], others, "auto").action == "claim"
    assert ownership.check_path("lib/y.py", [], others, "strict").action == "deny"
    assert ownership.check_path("api/x.py", [], others, "off").action == "allow"
