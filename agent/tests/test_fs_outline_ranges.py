"""Issue 011: several ranges of one file in one read, outlines, and every miss of a multi-edit in
one answer (ideas from INK-Q/agy-fast, written for winhand's own file tools)."""

from __future__ import annotations

import pytest

from winhand import fs

# ------------------------------------------------------------------ fs_edit: every miss at once


def test_edit_misses_are_all_reported_and_nothing_is_written(tmp_path):
    path = tmp_path / "cfg.ini"
    original = "a=1\nb=2\nc=3\nd=4\n"
    path.write_text(original, encoding="utf-8")
    edits = [
        {"old": "a=1", "new": "a=10"},
        {"old": "b=9", "new": "b=20"},  # miss
        {"old": "c=3", "new": "c=30"},
        {"old": "zzz", "new": "q"},  # miss, checked although edit 2 failed
    ]

    with pytest.raises(fs.FsError) as caught:
        fs.fs_edit(str(path), edits=edits)

    message = str(caught.value)
    assert message.startswith("2 of 4 edits failed and nothing was written")
    assert "edit 2: old text not found" in message
    assert "edit 4: old text not found" in message
    assert "(checked without edit 2, which failed)" in message
    assert "edit 1" not in message and "edit 3" not in message
    assert path.read_text(encoding="utf-8") == original


def test_a_single_miss_reads_as_before(tmp_path):
    path = tmp_path / "one.txt"
    path.write_text("alpha\nbeta\n", encoding="utf-8")

    with pytest.raises(fs.FsError) as caught:
        fs.fs_edit(str(path), edits=[{"old": "alpha", "new": "A"}, {"old": "gamma", "new": "G"}])

    assert str(caught.value).startswith("edit 2: old text not found in ")


def test_only_the_first_misses_carry_the_closest_text(tmp_path):
    path = tmp_path / "many.txt"
    lines = [f"setting_{i} = value_{i}" for i in range(1, 9)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    edits = [{"old": f"setting_{i} = valu_{i}", "new": "x"} for i in range(1, 6)]  # five near misses

    with pytest.raises(fs.FsError) as caught:
        fs.fs_edit(str(path), edits=edits)

    parts = str(caught.value).split("\nedit ")
    assert str(caught.value).startswith("5 of 5 edits failed")
    assert sum("Closest text" in part for part in parts) == fs.EDIT_MISSES_IN_FULL
    assert "(checked without edits 1, 2, 3, 4, which failed)" in str(caught.value)


def test_ambiguous_old_text_lists_the_lines(tmp_path):
    path = tmp_path / "dup.py"
    path.write_text("x = 1\nprint(x)\ny = 2\nprint(x)\nz = 3\nprint(x)\n", encoding="utf-8")

    with pytest.raises(fs.FsError, match=r"old text occurs 3 times in .* \(lines 2, 4, 6\)"):
        fs.fs_edit(str(path), "print(x)", "print(y)")


def test_ambiguous_lines_in_a_crlf_file_and_past_the_limit(tmp_path):
    path = tmp_path / "dup.txt"
    path.write_bytes(b"k\r\n" * 12)

    with pytest.raises(fs.FsError) as caught:
        fs.fs_edit(str(path), "k\n", "v\n")  # LF old text against a CRLF file

    assert "occurs 12 times" in str(caught.value)
    assert "(lines 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, …)" in str(caught.value)


def test_several_files_list_each_files_misses(tmp_path):
    good, bad = tmp_path / "good.md", tmp_path / "bad.md"
    good.write_text("status: open\n", encoding="utf-8")
    bad.write_text("one\ntwo\n", encoding="utf-8")

    with pytest.raises(fs.FsError) as caught:
        fs.fs_edit_files(
            [
                {"path": str(good), "old": "status: open", "new": "status: done"},
                {"path": str(bad), "edits": [{"old": "uno", "new": "1"}, {"old": "dos", "new": "2"}]},
            ]
        )

    message = str(caught.value)
    assert message.startswith("nothing was written (1 of 2 file(s) failed)")
    assert "edit 1: old text not found" in message and "edit 2: old text not found" in message
    assert good.read_text(encoding="utf-8") == "status: open\n"


# ------------------------------------------------------------------ fs_read: several ranges


def _numbered_file(tmp_path, n=30, name="long.txt", newline="\n", encoding="utf-8"):
    path = tmp_path / name
    path.write_bytes(newline.join(f"line {i}" for i in range(1, n + 1)).encode(encoding) + newline.encode())
    return path


def test_ranges_give_each_part_with_its_own_line_numbers(tmp_path):
    path = _numbered_file(tmp_path, 120)

    out = fs.fs_read_ranges(str(path), [[100, 102], [3, 4]])

    assert out["content"] == "  3\tline 3\n  4\tline 4\n--\n100\tline 100\n101\tline 101\n102\tline 102"
    assert out["ranges"] == [[3, 4], [100, 102]]
    assert out["total_lines"] == 120 and out["sha256"] == fs.fs_read(str(path))["sha256"]
    assert "more" not in out and "note" not in out


def test_ranges_join_overlaps_cut_the_end_and_name_the_ones_past_it(tmp_path):
    path = _numbered_file(tmp_path, 10)

    out = fs.fs_read_ranges(str(path), [[2, 4], [4, 6], [7, 7], [9, 12], [40, 45]])

    assert out["ranges"] == [[2, 7], [9, 10]]
    assert out["content"].split("\n")[0] == " 2\tline 2" and out["content"].endswith("10\tline 10")
    assert out["note"] == "range [[40, 45]] start past the end (10 lines)"


def test_ranges_read_the_file_once(tmp_path, monkeypatch):
    path = _numbered_file(tmp_path, 50)
    reads = []
    real = fs._read_bytes
    monkeypatch.setattr(fs, "_read_bytes", lambda p: reads.append(p) or real(p))

    fs.fs_read_ranges(str(path), [[1, 2], [10, 12], [20, 21], [40, 41]])

    assert len(reads) == 1


def test_ranges_follow_gbk_crlf_and_bom_files(tmp_path):
    gbk = tmp_path / "gbk.c"
    gbk.write_bytes("// 第一行\r\nint a;\r\n// 第三行\r\nint b;\r\n".encode("gbk"))
    bom = tmp_path / "bom.md"
    bom.write_bytes("\ufeff# 标题\n正文\n## 二\n".encode())

    out = fs.fs_read_ranges(str(gbk), [[3, 3], [1, 1]])
    assert out["content"] == "1\t// 第一行\n--\n3\t// 第三行" and out["newline"] == "crlf"
    assert fs.fs_read_ranges(str(bom), [[3, 3]])["content"] == "3\t## 二"


def test_ranges_stop_at_max_chars_and_say_what_is_left(tmp_path):
    path = _numbered_file(tmp_path, 400)

    out = fs.fs_read_ranges(str(path), [[1, 150], [200, 300], [350, 360]], max_chars=1200)

    shown_end = out["ranges"][-1][1]
    assert out["ranges"] == [[1, shown_end]] and shown_end < 150
    assert out["more"] == (
        f"stopped at max_chars=1200; not shown yet: fs_read(path, ranges="
        f"[[{shown_end + 1}, 150], [200, 300], [350, 360]])"
    )


@pytest.mark.parametrize(
    ("ranges", "message"),
    [
        ([], "ranges is empty"),
        ([[0, 3]], "lines count from 1"),
        ([[5, 2]], "end must not be before start"),
        ([[1, 2, 3]], "range 1 must be [start, end]"),
        ([[i, i] for i in range(1, 22)], "at most 20 ranges"),
    ],
)
def test_bad_ranges_are_refused(tmp_path, ranges, message):
    path = _numbered_file(tmp_path, 5)

    with pytest.raises(fs.FsError, match=message.replace("[", r"\[").replace("]", r"\]")):
        fs.fs_read_ranges(str(path), ranges)


async def test_the_tool_takes_ranges_in_several_spellings_and_refuses_clashes(tmp_path):
    from fastmcp.client import Client

    from winhand.config import Config
    from winhand.server import build_server

    path = _numbered_file(tmp_path, 40)
    async with Client(build_server(Config())) as client:

        async def read(**args):
            result = await client.call_tool("fs_read", {"path": str(path), **args}, raise_on_error=False)
            return result.structured_content

        assert (await read(ranges=[[5, 6], [30, 30]]))["ranges"] == [[5, 6], [30, 30]]
        assert (await read(ranges="5-6, 30-30"))["ranges"] == [[5, 6], [30, 30]]
        assert (await read(ranges=[5, 6]))["ranges"] == [[5, 6]]
        assert (await read(line_ranges=["5-6", "30-30"]))["ranges"] == [[5, 6], [30, 30]]
        assert (await read(ranges="[[5, 6]]"))["ranges"] == [[5, 6]]
        assert "one way of choosing lines" in (await read(ranges=[[1, 2]], offset=5))["error"]
        assert "one way of choosing lines" in (await read(ranges=[[1, 2]], tail=3))["error"]
        assert "give path, not paths" in (await read(ranges=[[1, 2]], paths=[str(path)]))["error"]
        plain = await read(offset=5, limit=2)
        assert set(plain) == {"path", "encoding", "total_lines", "newline", "sha256", "content", "more"}


# ------------------------------------------------------------------ fs_read: outlines

MARKDOWN = """\
---
title: 设计记录
# a YAML comment, not a heading
---
# 设计记录

开头一段。

## 安装 ##

```bash
# 这是注释，不是标题
pip install x
```

### 依赖
~~~~
## 还在代码块里
~~~~
#hashtag 不是标题
    # 缩进四格是代码，不是标题
## C# 与 F#

# 附录
"""


def test_markdown_outline_skips_fences_and_front_matter(tmp_path):
    path = tmp_path / "design.md"
    path.write_text(MARKDOWN, encoding="utf-8")

    out = fs.fs_outline(str(path))

    assert out["outline"] == [
        "5-23 # 设计记录",
        "9-21 ## 安装",
        "16-21 ### 依赖",
        "22-23 ## C# 与 F#",
        "24-24 # 附录",
    ]
    lines = MARKDOWN.splitlines()
    assert lines[8] == "## 安装 ##" and lines[21] == "## C# 与 F#" and lines[23] == "# 附录"
    assert out["total_lines"] == 24 and "note" not in out


@pytest.mark.parametrize(
    ("encoding", "newline", "prefix"),
    [("gbk", "\r\n", b""), ("utf-8", "\r\n", b"\xef\xbb\xbf"), ("utf-8", "\n", b"")],
)
def test_markdown_outline_lines_hold_in_any_encoding_and_newline(tmp_path, encoding, newline, prefix):
    path = tmp_path / "doc.md"
    body = newline.join(["# 总览", "正文", "", "## 第二节", "内容", "## 第三节", "完"]) + newline
    path.write_bytes(prefix + body.encode(encoding))

    out = fs.fs_outline(str(path))

    assert out["outline"] == ["1-7 # 总览", "4-5 ## 第二节", "6-7 ## 第三节"]
    section = fs.fs_read_ranges(str(path), [[4, 5]])["content"]
    assert section == "4\t## 第二节\n5\t内容"


PYTHON = '''\
"""Module."""

import os


@decorator
@other(1)
def first(a, b):
    return a


class Box:
    """A box."""

    size = 1

    @property
    def area(self):
        return self.size

    async def fill(self):
        def inner():
            pass
        return inner

    class Lid:
        pass


async def last():
    pass
'''


def test_python_outline_uses_ast_ranges_from_the_first_decorator(tmp_path):
    path = tmp_path / "box.py"
    path.write_text(PYTHON, encoding="utf-8")

    out = fs.fs_outline(str(path))

    assert out["outline"] == [
        "6-9 def first",
        "12-27 class Box",
        "17-19   def area",
        "21-24   async def fill",
        "26-27   class Lid",
        "30-31 async def last",
    ]
    lines = PYTHON.splitlines()
    assert lines[5] == "@decorator" and lines[16] == "    @property" and lines[29] == "async def last():"


def test_python_outline_falls_back_on_a_syntax_error(tmp_path):
    path = tmp_path / "broken.py"
    path.write_bytes(
        b"def ok():\r\n    pass\r\n\r\nclass Half(:\r\n    def method(self):\r\n        pass\r\n"
    )

    out = fs.fs_outline(str(path))

    assert out["outline"] == ["1 def ok", "4 class Half", "5   def method"]
    assert out["note"].startswith("Python could not parse the file at line 4")


def test_outline_of_other_files_is_empty_with_a_pointer(tmp_path):
    path = tmp_path / "main.c"
    path.write_text("int main(void) { return 0; }\n", encoding="utf-8")

    out = fs.fs_outline(str(path))

    assert out["outline"] == [] and "outline knows Markdown (.md) and Python (.py)" in out["note"]
    assert out["sha256"] == fs.fs_read(str(path))["sha256"]


def test_outline_leaves_out_the_deepest_levels_first(tmp_path):
    path = tmp_path / "big.md"
    parts = []
    for i in range(1, 41):
        parts.append(f"# 章 {i}")
        parts += [f"### 小节 {i}.{j}" for j in range(1, 11)]
    path.write_text("\n".join(parts) + "\n", encoding="utf-8")

    out = fs.fs_outline(str(path), max_chars=1500)

    assert all(entry.split(" ", 1)[1].startswith("# ") for entry in out["outline"])
    assert (
        out["note"]
        == "400 deeper entries left out to fit max_chars; read a section with ranges to see what is in it"
    )
    assert out["outline"][0] == "1-11 # 章 1"


async def test_the_tool_outlines_one_file_or_several_and_refuses_clashes(tmp_path):
    from fastmcp.client import Client

    from winhand.config import Config
    from winhand.server import build_server

    md, py = tmp_path / "a.md", tmp_path / "b.py"
    md.write_text("# A\n\n## B\n", encoding="utf-8")
    py.write_text("def f():\n    pass\n", encoding="utf-8")
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    async with Client(build_server(Config())) as client:

        async def read(**args):
            return (await client.call_tool("fs_read", args, raise_on_error=False)).structured_content

        assert (await read(path=str(md), outline=True))["outline"] == ["1-3 # A", "3-3 ## B"]
        several = await read(paths=[str(md), str(py), str(tmp_path / "pic.png")], outline=True)
        assert [f.get("outline") for f in several["files"][:2]] == [["1-3 # A", "3-3 ## B"], ["1-2 def f"]]
        assert "outline is for text files" in several["files"][2]["error"]
        assert "leave out offset/limit/tail" in (await read(path=str(md), outline=True, offset=3))["error"]
        assert (
            "one way of choosing lines" in (await read(path=str(md), outline=True, ranges=[[1, 2]]))["error"]
        )
        assert "is for text files" in (await read(path=str(tmp_path / "pic.png"), outline=True))["error"]


async def test_outline_and_ranges_obey_the_read_rules(winhand_home, tmp_path):
    from fastmcp.client import Client
    from mcp.types import TextContent

    from winhand.config import Config
    from winhand.server import build_server

    (winhand_home).mkdir(parents=True, exist_ok=True)
    (winhand_home / "guards.toml").write_text(
        '[[guard]]\non = "read"\npath = ["**/secret-notes/**"]\ndecision = "deny"\n', encoding="utf-8"
    )
    folder = tmp_path / "secret-notes"
    folder.mkdir()
    (folder / "plan.md").write_text("# 计划\n\n## 密码在这里\n", encoding="utf-8")
    plan = str(folder / "plan.md")
    async with Client(build_server(Config())) as client:
        for args in (
            {"path": plan, "outline": True},
            {"paths": [plan], "outline": True},
            {"path": plan, "ranges": [[1, 3]]},
        ):
            result = await client.call_tool("fs_read", args, raise_on_error=False)
            text = "\n".join(b.text for b in result.content if isinstance(b, TextContent))
            assert result.is_error and "guards.toml rule 1" in text and "密码" not in text, args
