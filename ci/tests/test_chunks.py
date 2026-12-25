"""Tests for ci/chunks.py: the diff is cut into bounded parts and nothing is left out."""
import random, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import api_review as ar  # noqa: E402
import chunks  # noqa: E402

SMALL = """diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1,4 +1,5 @@
 import os
-x = 1
+x = 2
+++y = 3
 def f():
     return x
diff --git a/old.txt b/old.txt
deleted file mode 100644
--- a/old.txt
+++ /dev/null
@@ -1 +0,0 @@
-gone
diff --git a/new.md b/new.md
new file mode 100644
--- /dev/null
+++ b/new.md
@@ -0,0 +1,2 @@
+# Title
+text
"""


def new_file(path, rows, start=1):
    body = "".join(f"+{r}\n" for r in rows)
    return (f"diff --git a/{path} b/{path}\nnew file mode 100644\nindex 0000000..1111111\n"
            f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +{start},{len(rows)} @@\n{body}")


def right(text):
    return {p: s for p, s in ar.diff_right_lines(text).items() if s}


def right_of_parts(parts):
    out = {}
    for p in parts:
        for path, lines in ar.diff_right_lines(p["text"]).items():
            if lines:
                out.setdefault(path, set()).update(lines)
    return out


class Proof(unittest.TestCase):
    def holds(self, diff, budget):
        """Every promise of the splitter, for one diff and one budget."""
        parts = chunks.plan(diff, budget)
        self.assertEqual(chunks.check(diff, parts), [], f"budget {budget}")
        spans = sorted(tuple(s) for p in parts for s in p["spans"])
        self.assertEqual("".join(diff[s:e] for s, e in spans), diff)
        for p in parts:
            self.assertLessEqual(p["chars"], budget, f"part {p['id']} is over the budget {budget}")
            self.assertGreater(p["chars"], 0)
        # The line numbers a reader works out from each part are the line numbers of the whole diff.
        full = right(diff)
        self.assertEqual(right_of_parts(parts), full, f"budget {budget}")
        # A thread on any commentable line goes to a part that shows that line.
        shown = {p["id"]: ar.diff_right_lines(p["text"]) for p in parts}
        for path, lines in full.items():
            for line in list(sorted(lines))[::max(1, len(lines) // 25)]:
                part = chunks.owner(parts, path, line)
                self.assertIsNotNone(part, f"{path}:{line}")
                self.assertIn(line, shown[part].get(path, ()), f"{path}:{line} budget {budget}")
        return parts


class Shapes(Proof):
    def test_a_small_diff_is_one_part_word_for_word(self):
        parts = self.holds(SMALL, chunks.DEFAULT_BUDGET)
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]["text"], SMALL)
        self.assertEqual([f["path"] for f in parts[0]["files"]], ["src/app.py", "old.txt", "new.md"])
        self.assertTrue(all(f["whole"] for f in parts[0]["files"]))
        self.assertEqual(parts[0]["files"][1]["facts"], ["deleted"])
        self.assertEqual(parts[0]["files"][2]["facts"], ["new file"])
        self.assertEqual((parts[0]["files"][0]["added"], parts[0]["files"][0]["removed"]), (2, 1))

    def test_an_empty_diff_has_no_parts(self):
        self.assertEqual(chunks.plan("", 100), [])
        self.assertEqual(chunks.check("", []), [])

    def test_whole_files_are_packed_and_never_cut(self):
        diff = "".join(new_file(f"f{i}.txt", [f"row {i} {k}" for k in range(20)]) for i in range(30))
        one = len(new_file("f0.txt", [f"row 0 {k}" for k in range(20)]))
        parts = self.holds(diff, one * 3 + 10)
        self.assertGreater(len(parts), 5)
        for p in parts:
            self.assertIn(p["text"], diff)                       # no row of ours in it
            self.assertTrue(all(f["whole"] for f in p["files"]))
            self.assertLessEqual(len(p["files"]), 3)

    def test_a_long_file_is_cut_between_hunks(self):
        hunks = "".join(f"@@ -{i * 100},3 +{i * 100},4 @@ def f{i}\n ctx\n-old {i}\n+new {i}\n+more {i}\n ctx\n" for i in range(1, 40))
        diff = "diff --git a/big.py b/big.py\nindex 1..2 100644\n--- a/big.py\n+++ b/big.py\n" + hunks
        parts = self.holds(diff, 400)
        self.assertGreater(len(parts), 3)
        for p in parts:
            self.assertNotIn(chunks.RECOMPUTED, p["text"])       # hunks moved whole, none cut
            self.assertIn("+++ b/big.py\n", p["text"])           # every part says which file it is
            self.assertFalse(p["files"][0]["whole"])
        self.assertIn("repeated from an earlier part", parts[1]["text"])
        self.assertNotIn("repeated from an earlier part", parts[0]["text"])

    def test_a_long_hunk_is_cut_between_lines_with_right_line_numbers(self):
        diff = new_file("gen/data.json", [f'"key{n}": {n},' for n in range(1, 5701)])
        parts = self.holds(diff, 5000)
        self.assertGreater(len(parts), 15)
        ranges = [r for p in parts for f in p["files"] for r in f["ranges"]]
        self.assertEqual(ranges[0][0], 1)
        self.assertEqual(ranges[-1][1], 5700)
        for (_, b), (a, _) in zip(ranges, ranges[1:]):
            self.assertEqual(a, b + 1)                           # the pieces follow each other, no gap
        part = chunks.owner(parts, "gen/data.json", 4321)
        self.assertIn('+"key4321": 4321,\n', parts[part - 1]["text"])
        self.assertIn(chunks.RECOMPUTED, parts[1]["text"])
        self.assertRegex(parts[1]["text"], r"\n@@ -0,0 \+\d+,\d+ @@ \(hunk continued")

    def test_the_live_shape_34_files_one_of_5700_lines(self):
        diff = "".join(new_file(f"src/m{i}.php", [f"$x{k} = call_{i}({k});" for k in range(20)]) for i in range(33))
        diff += new_file("contracts/generated.json", [f'  "field_{n}": {{"type": "string", "max": {n}}},' for n in range(5700)])
        self.assertGreater(diff.count("\n"), 6355)
        started = time.time()
        parts = self.holds(diff, chunks.DEFAULT_BUDGET)
        self.assertLess(time.time() - started, 20)
        self.assertLess(len(parts), 12)
        self.assertEqual(len(chunks.files_of(parts)), 34)
        self.assertGreater(len(chunks.files_of(parts)[-1]["parts"]), 2)

    def test_one_line_longer_than_a_part_is_cut_into_segments(self):
        long_line = "+" + "".join(f"k{n}," for n in range(60000)) + "\n"
        self.assertGreater(len(long_line), 250000)
        diff = ("diff --git a/app.min.js b/app.min.js\nindex 1..2 100644\n--- a/app.min.js\n+++ b/app.min.js\n"
                "@@ -1,3 +1,3 @@\n first\n-old\n" + long_line + " last\n")
        parts = self.holds(diff, 60000)
        self.assertGreaterEqual(len(parts), 5)
        self.assertIn("segment 1 of", parts[0]["text"])
        self.assertIn("[[segment 2 of", parts[1]["text"])
        self.assertIn("new-file line 2", parts[1]["text"])
        self.assertIn(" last\n", parts[-1]["text"])
        self.assertEqual(right(diff), {"app.min.js": {1, 2, 3}})

    def test_a_removed_long_line_and_a_long_line_first_in_its_hunk(self):
        diff = ("diff --git a/a.js b/a.js\n--- a/a.js\n+++ b/a.js\n@@ -1,2 +1,1 @@\n-" + "x" * 900 + "\n keep\n"
                "@@ -10,1 +9,2 @@\n+" + "y" * 700 + "\n tail\n")
        for budget in (50, 128, 300, 1000):
            self.holds(diff, budget)

    def test_no_newline_marker_stays_with_its_line(self):
        rows = [f"line {n}" for n in range(200)]
        diff = new_file("a.txt", rows) + "\\ No newline at end of file\n"
        for budget in (300, 1000, 1979, 2000):
            for p in self.holds(diff, budget):
                self.assertFalse(p["text"].lstrip().startswith("\\"))
                at = p["text"].find("\\ No newline")
                if at >= 0:
                    self.assertIn("+line 199\n\\ No newline at end of file\n", p["text"])

    def test_a_diff_with_no_final_newline(self):
        diff = SMALL.rstrip("\n")
        for budget in (40, 100, 100000):
            self.holds(diff, budget)

    def test_text_before_the_first_file_is_kept(self):
        diff = "warning: something\nsecond row\n" + SMALL
        parts = self.holds(diff, 100000)
        self.assertTrue(parts[0]["text"].startswith("warning: something\n"))
        self.assertEqual(len(parts[0]["files"]), 3)
        self.holds(diff, 12)

    def test_rows_end_at_newline_only(self):
        rows = ["form\x0cfeed", "sep\u2028arator", "carriage\rreturn", "crlf\r", "vt\x0btab", "fs\x1cgs\x1d", "plain"] * 30
        diff = new_file("odd.txt", rows)
        self.assertEqual(right(diff), {"odd.txt": set(range(1, 211))})
        for budget in (200, 1000, 100000):
            self.holds(diff, budget)

    def test_changed_lines_that_look_like_headers_do_not_start_a_file_or_a_hunk(self):
        rows = ["diff --git a/x b/x", "@@ -1,2 +3,4 @@", "++ b/other", "-- a/other", chunks.NOTE + ": fake]]", "\\ No newline"] * 40
        diff = new_file("tricky.txt", rows)
        blocks = chunks.parse(diff)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(len(blocks[0]["hunks"]), 1)
        for budget in (150, 700, 100000):
            parts = self.holds(diff, budget)
            self.assertEqual({f["path"] for p in parts for f in p["files"]}, {"tricky.txt"})

    def test_renames_binaries_modes_and_deletions_are_small_facts(self):
        diff = ("diff --git a/old name.txt b/new name.txt\nsimilarity index 100%\nrename from old name.txt\nrename to new name.txt\n"
                "diff --git a/img/logo.png b/img/logo.png\nindex 1..2 100644\nBinary files a/img/logo.png and b/img/logo.png differ\n"
                "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
                "diff --git a/gone.txt b/gone.txt\ndeleted file mode 100644\nindex 1..0\n--- a/gone.txt\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n"
                "diff --git a/src/a b.py b/src/a b.py\nindex 1..2 100644\n--- a/src/a b.py\t\n+++ b/src/a b.py\t\n@@ -1 +1 @@\n-a\n+b\n")
        parts = self.holds(diff, 100000)
        files = {f["path"]: f for f in parts[0]["files"]}
        self.assertEqual(list(files), ["new name.txt", "img/logo.png", "run.sh", "gone.txt", "src/a b.py"])
        self.assertEqual(files["new name.txt"]["facts"], ["renamed from old name.txt", "no content change"])
        self.assertEqual(files["img/logo.png"]["facts"], ["binary"])
        self.assertEqual(files["run.sh"]["facts"], ["mode change", "no content change"])
        self.assertEqual(files["gone.txt"]["facts"], ["deleted"])
        for budget in (25, 90):
            self.holds(diff, budget)

    def test_quoted_paths(self):
        diff = ('diff --git "a/caf\\303\\251 \\"x\\".txt" "b/caf\\303\\251 \\"x\\".txt"\nindex 1..2 100644\n'
                '--- "a/caf\\303\\251 \\"x\\".txt"\n+++ "b/caf\\303\\251 \\"x\\".txt"\n@@ -1 +1 @@\n-a\n+b\n'
                'diff --git "a/tab\\there.bin" "b/tab\\there.bin"\nindex 1..2 100644\nBinary files differ\n')
        parts = self.holds(diff, 100000)
        self.assertEqual([f["path"] for f in parts[0]["files"]], ['café "x".txt', "tab\there.bin"])
        self.assertEqual(chunks.unquote_path('"a/\\346\\226\\207.txt"'), "a/文.txt")
        self.assertEqual(chunks.unquote_path('"a/b\\\\c"'), "a/b\\c")
        self.assertEqual(chunks.unquote_path("plain.txt"), "plain.txt")
        self.assertEqual(chunks.unquote_path('"caf\u00e9 \u6587"'), "café 文")    # quoted, not escaped: no crash
        self.assertNotIn("\n", chunks.outline(chunks.plan('diff --git "a/x\\ny" "b/x\\ny"\nnew file mode 100644\n', 100)))

    def test_a_hunk_header_that_is_not_standard_is_still_covered(self):
        body = "".join(f"++ merged {n}\n" for n in range(200))
        diff = "diff --cc both.txt\nindex 1,2..3\n--- a/both.txt\n+++ b/both.txt\n@@@ -1,2 -1,2 +1,200 @@@\n" + body
        parts = chunks.plan(diff, 500)
        self.assertEqual(chunks.check(diff, parts), [])
        self.assertGreater(len(parts), 3)
        self.assertIn(chunks.UNNUMBERED, parts[1]["text"])
        self.assertEqual({f["path"] for p in parts for f in p["files"]}, {"both.txt"})

    def test_many_files_and_a_bounded_outline(self):
        diff = "".join(new_file(f"pkg/dir{i % 50}/file_{i}.txt", ["x"]) for i in range(3000))
        parts = self.holds(diff, 20000)
        self.assertEqual(sum(len(p["files"]) for p in parts), 3000)
        self.assertLessEqual(len(chunks.outline(parts, 4000)), 4000)
        text = chunks.outline(parts, 600)
        self.assertLessEqual(len(text), 600)
        self.assertIn("more parts", text)
        self.assertIn("Part 1: pkg/dir0/file_0.txt", chunks.outline(parts[:2], 100000))

    def test_owner_of_a_thread(self):
        diff = new_file("small.txt", ["a", "b"]) + new_file("big.txt", [f"row {n}" for n in range(1, 1001)])
        parts = self.holds(diff, 2000)
        self.assertEqual(chunks.owner(parts, "small.txt", 2), 1)
        self.assertEqual(chunks.owner(parts, "small.txt"), 1)
        self.assertIsNone(chunks.owner(parts, "not/in/the/diff.txt", 3))
        late = chunks.owner(parts, "big.txt", 990)
        self.assertEqual(late, parts[-1]["id"])
        first = next(p["id"] for p in parts if any(f["path"] == "big.txt" for f in p["files"]))
        self.assertEqual(chunks.owner(parts, "big.txt", 5000), first)       # a line no part has
        self.assertEqual(chunks.owner(parts, "big.txt", None), first)


class TheCheck(unittest.TestCase):
    def setUp(self):
        self.diff = "".join(new_file(f"f{i}.txt", [f"row {k}" for k in range(30)]) for i in range(12))
        self.parts = chunks.plan(self.diff, 700)
        self.assertGreater(len(self.parts), 3)
        self.assertEqual(chunks.check(self.diff, self.parts), [])

    def test_a_missing_part_is_a_gap(self):
        left = self.parts[:1] + self.parts[2:]
        problems = chunks.check(self.diff, left)
        self.assertTrue(any("in no part" in p for p in problems), problems)
        self.assertTrue(any("not numbered" in p for p in problems), problems)
        self.assertTrue(any("in no part" in p for p in chunks.check(self.diff, self.parts[:-1])))

    def test_a_part_twice_is_an_overlap(self):
        twice = self.parts + [dict(self.parts[1], id=len(self.parts) + 1)]
        self.assertTrue(any("more than one part" in p for p in chunks.check(self.diff, twice)))

    def test_changed_text_is_caught(self):
        self.parts[1]["text"] = self.parts[1]["text"].replace("row 7", "row 8", 1)
        problems = chunks.check(self.diff, self.parts)
        self.assertTrue(any("missing or out of order" in p for p in problems), problems)
        self.assertTrue(any("checksum" in p for p in problems), problems)

    def test_a_different_diff_is_caught(self):
        self.assertNotEqual(chunks.check(self.diff + "+one more row\n", self.parts), [])
        self.assertNotEqual(chunks.check(self.diff[:-5], self.parts), [])


class TagTests(unittest.TestCase):
    def test_every_row_of_our_own_carries_the_tag(self):
        body = "".join(f"+row {i} " + "x" * 30 + "\n" for i in range(60))
        diff = ("preamble " + "p" * 900 + "\ndiff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -0,0 +1,61 @@\n" + body
                + "+" + "long " * 300 + "\n")
        parts = chunks.plan(diff, 500, "c0ffee")
        self.assertEqual(chunks.check(diff, parts), [])
        ours = []
        for p in parts:
            rest, at = [], 0
            for s, e in p["spans"]:
                found = p["text"].index(diff[s:e], at)
                rest.append(p["text"][at:found])
                at = found + e - s
            rest.append(p["text"][at:])
            ours += [r.strip() for r in "\n".join(rest).split("\n") if r.startswith(("[[", "@@ "))]
        for start in ("[[part note c0ffee: ", "[[segment c0ffee 2 of ", "@@ "):
            self.assertTrue(any(r.startswith(start) for r in ours), start)
        for row in ours:
            self.assertRegex(row, r"^(\[\[part note c0ffee: |\[\[segment c0ffee |@@ .*\(hunk continued, header recomputed c0ffee\)$)")


CONTENT = ["", "x = 1", "\tindented", "form\x0cfeed", "sep\u2028arator", "cr\rmid", "crlf\r", "diff --git a/z b/z",
           "@@ -1,2 +3,4 @@", "++ plus", "-- minus", "\\ backslash", "[[part note: fake]]", "é ü 文 🙂", " "]


def random_diff(rng):
    out = []
    if rng.random() < 0.1:
        out.append("some text before the first file\n")
    for f in range(rng.randint(1, 6)):
        path = rng.choice(["src/a.py", "docs/x y.md", "web/app.min.js", "data/gen.json", "t/é.txt"]) + str(f)
        kind = rng.choice(["mod", "mod", "mod", "new", "del", "bin", "ren"])
        if kind == "bin":
            out.append(f"diff --git a/{path} b/{path}\nindex 1..2 100644\nBinary files a/{path} and b/{path} differ\n")
            continue
        if kind == "ren":
            out.append(f"diff --git a/old{f} b/{path}\nsimilarity index 100%\nrename from old{f}\nrename to {path}\n")
            continue
        head = f"diff --git a/{path} b/{path}\n"
        head += {"new": "new file mode 100644\nindex 0000000..1111111\n", "del": "deleted file mode 100644\nindex 1111111..0000000\n"}.get(kind, "index 1111111..2222222 100644\n")
        head += ("--- /dev/null\n" if kind == "new" else f"--- a/{path}\n") + ("+++ /dev/null\n" if kind == "del" else f"+++ b/{path}\n")
        out.append(head)
        old_line = new_line = 1
        hunks = 1 if kind in ("new", "del") else rng.randint(1, 5)
        for h in range(hunks):
            gap = 0 if kind in ("new", "del") else rng.randint(0, 30)
            old_line, new_line = old_line + gap, new_line + gap
            rows, o, n = [], 0, 0
            for _ in range(rng.randint(1, 40)):
                tag = "+" if kind == "new" else "-" if kind == "del" else rng.choice(" +-")
                text = rng.choice(CONTENT)
                if rng.random() < 0.04:
                    text = "long " + "z" * rng.randint(200, 3000)
                row = tag + text
                if tag == " " and text == "" and rng.random() < 0.5:
                    row = ""                                   # the space stripped from an empty context line
                rows.append(row + "\n")
                o, n = o + (tag != "+"), n + (tag != "-")
            if h == hunks - 1 and rng.random() < 0.3:
                rows.append("\\ No newline at end of file\n")
            a = f"{old_line if o else old_line - 1}" + ("" if o == 1 and rng.random() < 0.5 else f",{o}")
            c = f"{new_line if n else new_line - 1}" + ("" if n == 1 and rng.random() < 0.5 else f",{n}")
            out.append(f"@@ -{a} +{c} @@{rng.choice(['', ' def f():', ' class A'])}\n" + "".join(rows))
            old_line, new_line = old_line + o, new_line + n
    diff = "".join(out)
    return diff[:-1] if rng.random() < 0.1 and diff.endswith("\n") else diff


class AnyDiff(Proof):
    def test_random_diffs_at_random_budgets(self):
        rng = random.Random(193)
        for _ in range(400):
            diff = random_diff(rng)
            for budget in rng.sample([1, 7, 30, 64, 100, 257, 1000, 5000, 60000], 3):
                with self.subTest(budget=budget, size=len(diff)):
                    self.holds(diff, budget)

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_a_diff_made_by_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.quotePath=true",
                                       *args], cwd=tmp, check=True, capture_output=True).stdout
            git("init", "-q", "-b", "main")
            root = Path(tmp)
            (root / "keep.py").write_text("".join(f"line {n}\n" for n in range(400)))
            (root / "moved.txt").write_text("same\n" * 30)
            (root / "gone.txt").write_text("bye\n")
            (root / "bin.dat").write_bytes(bytes(range(256)) * 4)
            (root / "no-eol.txt").write_text("a\nb")
            (root / "run.sh").write_text("#!/bin/sh\n")
            git("add", "-A")
            git("commit", "-q", "-m", "one")
            rows = [f"line {n}\n" for n in range(400)]
            rows[3] = "changed 3\n"
            rows[200:210] = ["new block\n"] * 25
            rows.append("x" * 5000 + "\n")
            (root / "keep.py").write_text("".join(rows))
            (root / "moved.txt").rename(root / "moved to.txt")
            (root / "gone.txt").unlink()
            (root / "bin.dat").write_bytes(bytes(range(255, -1, -1)) * 4)
            (root / "no-eol.txt").write_text("a\nc")
            (root / "run.sh").chmod(0o755)
            (root / "caf\u00e9 \u6587.md").write_text("# new\n" + "text\f\u2028more\r\n" * 50)
            git("add", "-A")
            diff = git("diff", "--cached", "-M", "HEAD").decode("utf-8", "replace")
        self.assertIn("rename to", diff)
        self.assertIn("Binary files", diff)
        self.assertIn("\\ No newline at end of file", diff)
        for budget in (80, 400, 2000, 60000):
            parts = self.holds(diff, budget)
        self.assertEqual({f["path"] for f in parts[0]["files"]},
                         {"keep.py", "moved to.txt", "gone.txt", "bin.dat", "no-eol.txt", "run.sh", "café 文.md"})


if __name__ == "__main__":
    unittest.main()
