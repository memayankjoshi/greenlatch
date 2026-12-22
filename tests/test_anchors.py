import os
import stat

import pytest

from greenlatch.anchors import BadEdit, StaleAnchor, apply, edit_file, render


def a(text, n):
    """Anchor of line n (1-based) as render() shows it."""
    return render(text, n, 1).split("|")[0]


T = "alpha\n    beta\ngamma\n"


def test_render_and_trailing_whitespace_ignored():
    out = render(T).split("\n")
    assert [x.split("|", 1)[1] for x in out] == ["alpha", "    beta", "gamma"]
    assert out[0].startswith("1:") and len(out[0].split("|")[0]) == 5
    assert render("x  \n").split("|")[0] == render("x\n").split("|")[0]
    assert a("  x\n", 1) != a("x\n", 1)  # indentation matters
    assert render(T, 2, 1).startswith("2:")


def test_ops():
    assert (
        apply(T, [{"op": "replace", "at": a(T, 2), "text": "B\nB2\n"}]) == "alpha\nB\nB2\ngamma\n"
    )
    assert apply(T, [{"op": "delete", "at": a(T, 1), "to": a(T, 2)}]) == "gamma\n"
    assert apply(T, [{"op": "insert_after", "at": a(T, 3), "text": "z"}]) == T + "z\n"
    assert apply(T, [{"op": "insert_after", "at": "0", "text": "top"}]) == "top\n" + T
    assert apply(T, [{"op": "replace", "at": a(T, 1), "to": a(T, 3), "text": "x"}]) == "x\n"


def test_insert_order_and_multiple_edits():
    e = [
        {"op": "insert_after", "at": a(T, 1), "text": "1"},
        {"op": "insert_after", "at": a(T, 1), "text": "2"},
        {"op": "replace", "at": a(T, 3), "text": "G"},
    ]
    assert apply(T, e) == "alpha\n1\n2\n    beta\nG\n"


def test_crlf_bom_no_trailing_newline_empty(tmp_path):
    assert (
        apply("a\r\nb\r\n", [{"op": "insert_after", "at": a("a\r\nb\r\n", 1), "text": "x\ny"}])
        == "a\r\nx\r\ny\r\nb\r\n"
    )
    assert apply("a\nb", [{"op": "replace", "at": a("a\nb", 2), "text": "c"}]) == "a\nc"
    assert apply("", [{"op": "insert_after", "at": "0", "text": "hi"}]) == "hi\n"
    with pytest.raises(BadEdit):
        apply("", [{"op": "delete", "at": "1:000"}])
    p = tmp_path / "f.txt"
    p.write_bytes(b"\xef\xbb\xbfone\r\ntwo\r\n")
    edit_file(p, [{"op": "replace", "at": a("one\ntwo\n", 2), "text": "2"}])
    assert p.read_bytes() == b"\xef\xbb\xbfone\r\n2\r\n"


def test_form_feed_is_not_a_line_break():
    t = "a\x0cb\nc\n"
    assert len(render(t).split("\n")) == 2
    assert apply(t, [{"op": "replace", "at": a(t, 2), "text": "C"}]) == "a\x0cb\nC\n"


def test_stale_rejected_file_untouched(tmp_path):
    p = tmp_path / "f.py"
    p.write_text("a\nb\nc\nd\n", encoding="utf-8", newline="")
    old = a("b\n", 1)
    p.write_text("a\nB\nc\nd\n", encoding="utf-8", newline="")
    with pytest.raises(StaleAnchor) as err:
        edit_file(
            p,
            [
                {"op": "replace", "at": "1:" + a("a\n", 1)[2:], "text": "ok"},
                {"op": "replace", "at": "2:" + old[2:], "text": "x"},
            ],
        )
    assert "2:" + render("B\n").split("|")[0][2:] + "|B" in str(err.value)
    assert p.read_text() == "a\nB\nc\nd\n"


def test_bad_edits():
    for e in [
        {"op": "nope", "at": "1:000"},
        {"op": "replace", "at": "zz"},
        {"op": "replace", "at": a(T, 1)},
        {"op": "delete", "at": "99:abc"},
        {"op": "delete", "at": a(T, 2), "to": a(T, 1)},
    ]:
        with pytest.raises(BadEdit):
            apply(T, [e])


def test_overlap():
    with pytest.raises(BadEdit):
        apply(
            T,
            [
                {"op": "delete", "at": a(T, 1), "to": a(T, 2)},
                {"op": "replace", "at": a(T, 2), "text": "x"},
            ],
        )
    with pytest.raises(BadEdit):
        apply(
            T,
            [
                {"op": "delete", "at": a(T, 1), "to": a(T, 2)},
                {"op": "insert_after", "at": a(T, 1), "text": "x"},
            ],
        )


def test_non_utf8(tmp_path):
    p = tmp_path / "b.txt"
    p.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(BadEdit, match="host's own editor"):
        edit_file(p, [{"op": "insert_after", "at": "0", "text": "x"}])


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_mode_preserved(tmp_path):
    p = tmp_path / "s.sh"
    p.write_text("a\n")
    p.chmod(0o755)
    edit_file(p, [{"op": "insert_after", "at": "0", "text": "#!"}])
    assert stat.S_IMODE(p.stat().st_mode) == 0o755


def test_round_trip_returns_fresh_anchors(tmp_path):
    p = tmp_path / "f.txt"
    p.write_text("a\nb\nc\n", encoding="utf-8", newline="")
    shown = edit_file(p, [{"op": "replace", "at": a("a\nb\nc\n", 2), "text": "B1\nB2"}])
    assert "|B1" in shown and "|B2" in shown
    anchor = [x for x in shown.split("\n") if x.endswith("|B2")][0].split("|")[0]
    edit_file(p, [{"op": "delete", "at": anchor}])  # anchors from the result are usable at once
    assert p.read_text() == "a\nB1\nc\n"
    assert sorted(x.name for x in tmp_path.iterdir()) == ["f.txt"]  # no temp litter


def test_mixed_endings_untouched_lines_keep_theirs():
    t = "a\r\nb\nc\r\nd\n"
    out = apply(t, [{"op": "replace", "at": a(t, 2), "text": "B1\nB2"}])
    assert out == "a\r\nB1\nB2\nc\r\nd\n"
    out = apply(t, [{"op": "insert_after", "at": a(t, 3), "text": "x"}])
    assert out == "a\r\nb\nc\r\nx\r\nd\n"
    assert apply("a\nb", [{"op": "insert_after", "at": a("a\nb", 2), "text": "c"}]) == "a\nb\nc"


def test_stale_message_lists_every_stale_anchor():
    t = "a\nb\nc\nd\ne\nf\ng\nh\ni\nj\n"
    cur = "a\nb\nC\nd\ne\nf\ng\nh\nI\nj\n"
    with pytest.raises(StaleAnchor) as err:
        apply(
            cur,
            [{"op": "delete", "at": a(t, 3)}, {"op": "delete", "at": a(t, 9)}],
        )
    assert str(err.value).count("is stale") == 2
