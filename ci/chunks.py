"""Split a unified diff into bounded parts, and prove that nothing was left out.

The review engine reads the change itself and gives the model one part at a time, with the text in
the prompt, so finishing a review never depends on the model choosing to read. Standard library only.

    parts = plan(diff_text, budget, tag)  # the parts, in diff order
    problems = check(diff_text, parts)    # [] = every character of the diff is in exactly one part

A part is a dict: id (1..n), text (what the model is shown), spans ([start, end) offsets into the
diff, in order), files ([{path, whole, ranges, facts, added, removed}]), lines, chars (diff
characters: the rows this module adds are not counted) and sha256 (of text).

How the diff is cut, in diff order, with a budget in characters:
- whole files while they fit in the part;
- a file over the budget starts a new part and is cut between hunks;
- a hunk that does not fit is cut between lines: the first piece keeps the hunk's own header, each
  later piece gets a recomputed "@@ -a,b +c,d @@" header, so line numbers stay right;
- one line over the budget is cut into numbered segments.
There is no size and no number of files at which it stops.

Rows this module adds (a repeated file header, a recomputed hunk header, a note) never start with a
character a hunk line can start with, and a note starts with NOTE. Rows are split on "\\n" only:
git ends a row there and nowhere else, while str.splitlines also breaks on a form feed, a lone
carriage return and U+2028, which may all sit inside a changed line. A model may read such a
character as a new row, so the text after it could pass for one of ours: every note, segment label
and recomputed header carries `tag`, which the caller draws at random for each run.
"""
import hashlib
import re

DEFAULT_BUDGET = 60000
FILE_START = ("diff --git ", "diff --cc ", "diff --combined ")
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
NOTE = "[[part note"
RECOMPUTED = "the hunk is split: the header below is recomputed for the lines in this part"
UNNUMBERED = "this part continues a split hunk whose line numbers are not known"
ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def unquote_path(p):
    """A path as git prints it: in double quotes with C escapes when it has special characters."""
    if not (len(p) >= 2 and p[0] == p[-1] == '"'):
        return p
    out, i, end = bytearray(), 1, len(p) - 1
    while i < end:
        c = p[i]
        if c == "\\" and i + 1 < end:
            d = p[i + 1]
            if d in ESCAPES:
                out.append(ESCAPES[d])
                i += 2
                continue
            if d in "01234567":
                j = i + 1
                while j < end and j < i + 4 and p[j] in "01234567":
                    j += 1
                out.append(int(p[i + 1:j], 8) & 0xFF)
                i = j
                continue
        out.extend(c.encode("utf-8", "surrogatepass"))
        i += 1
    return out.decode("utf-8", "replace")


def clean(text, limit=300):
    """A path or other text from the diff, made safe to sit on one row of a note."""
    text = "".join(c if c.isprintable() else "?" for c in str(text)).replace("]]", "] ]")
    return text if len(text) <= limit else text[:limit] + "..."


def _rows(text, start, end):
    """(start, end) of every row of text[start:end]; the end is past the "\\n" when there is one."""
    pos = start
    while pos < end:
        nl = text.find("\n", pos, end)
        stop = end if nl < 0 else nl + 1
        yield pos, stop
        pos = stop


def _git_line_path(row):
    """The new path from a "diff --git a/X b/Y" row, for a file whose header has no +++ row."""
    for start in FILE_START:
        if row.startswith(start):
            rest = row[len(start):]
            break
    else:
        return ""
    if not row.startswith("diff --git "):
        return unquote_path(rest)
    if rest.endswith('"'):                      # inside the quotes a quote is always written \"
        at = rest.rfind(' "')
        name = unquote_path(rest[at + 1:])
        return name[2:] if name.startswith("b/") else name
    half = (len(rest) - 5) // 2                 # "a/X b/X": the same name twice
    if len(rest) >= 5 and rest == f"a/{rest[2:2 + half]} b/{rest[2:2 + half]}":
        return rest[2:2 + half]
    at = rest.rfind(" b/")
    return rest[at + 3:] if at >= 0 else rest


def _read_header(diff, block):
    """Fill in the path, the facts and the rows to repeat, from a file block's header."""
    minus = plus = rename_to = first = None
    facts, repeat = [], []
    for s, e in _rows(diff, block["start"], block["head_end"]):
        row = diff[s:e].rstrip("\n")
        if first is None:
            first = row
        if row.startswith(("diff ", "--- ", "+++ ")):
            repeat.append(row + "\n")
        if row.startswith("--- "):
            minus = unquote_path(row[4:].split("\t")[0])
        elif row.startswith("+++ "):
            plus = unquote_path(row[4:].split("\t")[0])
        elif row.startswith("new file mode"):
            facts.append("new file")
        elif row.startswith("deleted file mode"):
            facts.append("deleted")
        elif row.startswith("rename from "):
            facts.append("renamed from " + clean(unquote_path(row[12:])))
        elif row.startswith("rename to "):
            rename_to = unquote_path(row[10:])
        elif row.startswith("copy from "):
            facts.append("copied from " + clean(unquote_path(row[10:])))
        elif row.startswith(("Binary files ", "GIT binary patch")):
            facts.append("binary")
        elif row.startswith("new mode "):
            facts.append("mode change")
    if plus and plus != "/dev/null":
        path = plus[2:] if plus.startswith("b/") else plus
    elif minus and minus != "/dev/null":
        path = minus[2:] if minus.startswith("a/") else minus
    else:
        path = rename_to or _git_line_path(first or "")
    if not block["hunks"] and "binary" not in facts:
        facts.append("no content change")
    block.update(path=path, facts=facts, repeat="".join(repeat))


def parse(diff):
    """The file blocks of a diff, in order.

    Each is {index, start, end, head_end, hunks: [(start, end)], preamble, path, facts, repeat,
    added, removed}. Text before the first file, if any, is one block with preamble true.
    """
    blocks, cur = [], None
    for s, _ in _rows(diff, 0, len(diff)):
        if diff.startswith(FILE_START, s):
            cur = {"start": s, "starts": [], "preamble": False, "added": 0, "removed": 0}
            blocks.append(cur)
        elif cur is None:
            cur = {"start": s, "starts": [], "preamble": True, "added": 0, "removed": 0}
            blocks.append(cur)
        elif cur["preamble"]:
            continue
        elif diff.startswith("@@", s):          # a hunk line always starts with ' ', '+', '-' or '\'
            cur["starts"].append(s)
        elif cur["starts"]:
            tag = diff[s:s + 1]
            if tag == "+":
                cur["added"] += 1
            elif tag == "-":
                cur["removed"] += 1
    for i, block in enumerate(blocks):
        starts = block.pop("starts")
        block["index"] = i
        block["end"] = blocks[i + 1]["start"] if i + 1 < len(blocks) else len(diff)
        block["head_end"] = starts[0] if starts else block["end"]
        block["hunks"] = [(h, starts[k + 1] if k + 1 < len(starts) else block["end"])
                          for k, h in enumerate(starts)]
        if block["preamble"]:
            block.update(path="", facts=[], repeat="")
        else:
            _read_header(diff, block)
    return blocks


def _sides(diff, start):
    """(old lines, new lines) one hunk row stands for, or None for a row that is no hunk line."""
    tag = diff[start:start + 1]
    if tag == "-":
        return 1, 0
    if tag == "+":
        return 0, 1
    if tag in (" ", "\n"):                      # "\n": an empty context line with its space stripped
        return 1, 1
    if tag == "\\":
        return 0, 0
    return None


def _hunk_header(old, old_n, new, new_n, mark=""):
    """A hunk header for a piece of a split hunk; with no lines on a side git names the line before."""
    a = old if old_n else max(old - 1, 0)
    c = new if new_n else max(new - 1, 0)
    return f"@@ -{a},{old_n} +{c},{new_n} @@ (hunk continued, header recomputed{mark})\n"


class _Planner:
    def __init__(self, diff, budget, tag=""):
        self.diff, self.budget, self.parts = diff, max(1, int(budget)), []
        self.mark = f" {tag}" if tag else ""       # in every row of our own
        self._open()

    def _open(self):
        self.out, self.spans, self.size, self.touched = [], [], 0, {}
        self.joined = False       # the last piece written is a span: an adjacent span extends it
        self.row_start = True     # the text so far ends at the start of a row
        self.bare = False         # the part holds nothing but the real header of a long file

    def room(self):
        return self.budget - self.size

    def span(self, start, end, block, new_range=None):
        """Diff text, word for word."""
        if start >= end:
            return
        text = self.diff[start:end]
        if self.joined and self.spans[-1][1] == start:
            self.spans[-1][1] = end
        else:
            self.spans.append([start, end])
        self.out.append(text)
        self.size += end - start
        self.joined, self.row_start = True, text.endswith("\n")
        ranges = self.touched.setdefault(block["index"], [])
        if new_range:
            ranges.append(new_range)

    def synth(self, text):
        """A row of our own, never counted as diff text."""
        if not self.row_start:
            self.out.append("\n")
        self.out.append(text)
        self.joined, self.row_start = False, text.endswith("\n")

    def note(self, text):
        self.synth(f"{NOTE}{self.mark}: {text}]]\n")

    def flush(self):
        if self.spans:
            self.parts.append({"text": "".join(self.out), "spans": self.spans, "chars": self.size,
                               "touched": self.touched})
        self._open()

    def next_part(self, block, why=None):
        """Close the part and open the next one as a continuation of the same file."""
        if why:
            self.note(why)
        self.flush()
        if block["preamble"]:
            self.note("the text before the first file continues here")
        else:
            self.note(f"this part continues the file {clean(block['path'])}; "
                      "the file header below is repeated from an earlier part")
            self.synth(block["repeat"])

    def run(self, blocks):
        for block in blocks:
            size = block["end"] - block["start"]
            if size <= self.budget:             # a whole file: never cut
                if size > self.room():
                    self.flush()
                self.span(block["start"], block["end"], block)
                continue
            self.flush()                        # a long file starts its own part
            self.raw(block, block["start"], block["head_end"])
            self.bare = True
            for start, end in block["hunks"]:
                self.hunk(block, start, end)
        self.flush()
        return self.parts

    def raw(self, block, start, end, what="header"):
        """Rows cut with no hunk header of their own: a file header, text before the first file,
        a "\\ No newline at end of file" row."""
        if end - start <= self.room():
            self.span(start, end, block)
            return
        for s, e in _rows(self.diff, start, end):
            if e - s > self.budget:
                self.long_row(block, s, e, e, f"one long {what} row")
            else:
                if e - s > self.room():
                    self.next_part(block, f"the {what} continues in the next part")
                self.span(s, e, block)

    def long_row(self, block, start, line_end, end, label, new_range=None, head=None, lost=False):
        """One row longer than a part: cut into numbered segments. [line_end, end) is its
        "\\ No newline at end of file" row, when it has one."""
        if self.size and self.room() < max(self.budget // 4, 1):
            self.next_part(block, "the next row is long and starts in the next part")
        if head:
            self.note(RECOMPUTED)
            self.synth(head)
        elif lost:
            self.note(UNNUMBERED)
        first = max(self.room(), 1)
        total = 1 + -(-max(0, line_end - start - first) // self.budget)
        pos, k = start, 1
        while pos < line_end:
            stop = min(line_end, pos + (first if k == 1 else self.budget))
            if k > 1:
                self.next_part(block)
                self.synth(f"[[segment{self.mark} {k} of {total} of {label}]] ")
            self.span(pos, stop, block, new_range)
            if stop < line_end:
                self.note(f"the row above is segment {k} of {total} of {label}; "
                          "it continues in the next part")
            pos, k = stop, k + 1
        if end > line_end:
            self.raw(block, line_end, end, "end-of-file marker")

    def hunk(self, block, start, end):
        diff, size = self.diff, end - start
        bare, self.bare = self.bare, False
        m = HUNK.match(diff, start)
        numbered = m is not None
        old = old_n = new = new_n = 0
        if m:
            old, new = int(m.group(1)), int(m.group(3))
            old_n = 1 if m.group(2) is None else int(m.group(2))
            new_n = 1 if m.group(4) is None else int(m.group(4))
        whole = (new, new + new_n - 1) if m and new_n else None
        if size <= self.room():
            self.span(start, end, block, whole)
            return
        if size <= self.budget and not bare:    # it fits a part of its own
            self.next_part(block)
            self.span(start, end, block, whole)
            return
        # Cut between rows. A row is [start, end of the line, end with its "\ No newline" row].
        rows = []
        for s, e in _rows(diff, start, end):
            if len(rows) > 1 and diff.startswith("\\", s):
                rows[-1][2] = e
            else:
                rows.append([s, e, e])
        old_next = old if old_n else old + 1    # with no lines on a side the header names the line before
        new_next = new if new_n else new + 1
        i, n = 0, len(rows)

        def counts(a, b):
            o = w = 0
            for k in range(max(a, 1), b):
                sides = _sides(diff, rows[k][0])
                if sides is None:
                    return None
                o, w = o + sides[0], w + sides[1]
            return o, w

        while i < n:
            if rows[i][2] - rows[i][0] > self.budget:
                if i == 0:                      # the hunk header itself: not a real diff, but covered
                    self.raw(block, rows[0][0], rows[0][2])
                    i = 1
                    continue
                c = counts(i, i + 1) if numbered else None
                numbered = c is not None
                where = ""
                if numbered and c[1]:
                    where = f" (new-file line {new_next})"
                elif numbered and c[0]:
                    where = f" (old-file line {old_next})"
                self.long_row(block, rows[i][0], rows[i][1], rows[i][2],
                              f"one long line of {clean(block['path'])}{where}",
                              (new_next, new_next) if numbered and c[1] else None,
                              _hunk_header(old_next, c[0], new_next, c[1], self.mark) if numbered else None,
                              lost=not numbered)
                if numbered:
                    old_next, new_next = old_next + c[0], new_next + c[1]
                i += 1
                continue
            j, used, room = i, 0, self.room()
            while j < n and rows[j][2] - rows[j][0] <= min(self.budget, room - used):
                used += rows[j][2] - rows[j][0]
                j += 1
            if j == i:                          # not one more row fits in this part
                self.next_part(block, "this hunk continues in the next part" if i else None)
                continue
            c = counts(i, j) if numbered else None
            numbered = c is not None
            if i and numbered:
                self.note(RECOMPUTED)
                self.synth(_hunk_header(old_next, c[0], new_next, c[1], self.mark))
            elif i:
                self.note(UNNUMBERED)
            self.span(rows[i][0], rows[j - 1][2], block,
                      (new_next, new_next + c[1] - 1) if numbered and c[1] else None)
            if numbered:
                old_next, new_next = old_next + c[0], new_next + c[1]
            i = j


def _merge(ranges):
    out = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _sha(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def plan(diff, budget=DEFAULT_BUDGET, tag=""):
    """Cut the diff into parts of at most `budget` diff characters each. See the module text."""
    blocks = parse(diff)
    raw_parts = _Planner(diff, budget, tag).run(blocks)
    held = {}
    for part in raw_parts:
        for index in part["touched"]:
            held[index] = held.get(index, 0) + 1
    parts = []
    for number, part in enumerate(raw_parts, 1):
        files = []
        for index, ranges in part["touched"].items():
            block = blocks[index]
            if block["preamble"]:
                continue
            files.append({"path": block["path"], "whole": held[index] == 1,
                          "ranges": [] if held[index] == 1 else _merge(ranges),
                          "facts": block["facts"], "added": block["added"], "removed": block["removed"]})
        parts.append({"id": number, "text": part["text"], "spans": part["spans"], "files": files,
                      "lines": sum(diff.count("\n", s, e) for s, e in part["spans"]),
                      "chars": part["chars"], "sha256": _sha(part["text"])})
    return parts


def check(diff, parts):
    """The coverage proof: [] when every character of the diff is in exactly one part and each
    part's text holds its spans word for word, in order. Otherwise what is wrong, one line each."""
    problems = []
    if [p.get("id") for p in parts] != list(range(1, len(parts) + 1)):
        problems.append("the parts are not numbered 1 to n")
    pos = 0
    for s, e, number in sorted((s, e, n) for n, p in enumerate(parts, 1) for s, e in p["spans"]):
        if s >= e:
            problems.append(f"part {number}: an empty span at character {s}")
        if s > pos:
            problems.append(f"characters {pos} to {s} of the diff are in no part")
        elif s < pos:
            problems.append(f"characters {s} to {min(pos, e)} of the diff are in more than one part (part {number})")
        pos = max(pos, e)
    if pos < len(diff):
        problems.append(f"characters {pos} to {len(diff)} of the diff are in no part")
    elif pos > len(diff):
        problems.append(f"a part reaches character {pos}, past the end of the diff ({len(diff)})")
    for p in parts:
        at = 0
        for s, e in p["spans"]:
            found = p["text"].find(diff[s:e], at)
            if found < 0:
                problems.append(f"part {p.get('id')}: the diff text of characters {s} to {e} is missing or out of order")
                break
            at = found + e - s
        if p.get("chars") != sum(e - s for s, e in p["spans"]):
            problems.append(f"part {p.get('id')}: the character count does not match its spans")
        if p.get("sha256") != _sha(p["text"]):
            problems.append(f"part {p.get('id')}: the text does not match its checksum")
    return problems


def owner(parts, path, line=None):
    """The id of the part that holds this file (and this new-file line, when the file is split);
    the file's first part when no part has the line; None when the file is not in the diff."""
    first = None
    for p in parts:
        for f in p["files"]:
            if f["path"] != path:
                continue
            if f["whole"] or not isinstance(line, int) or any(a <= line <= b for a, b in f["ranges"]):
                return p["id"]
            if first is None:
                first = p["id"]
    return first


def _file_label(f):
    label = clean(f["path"])
    if not f["whole"]:
        if f["ranges"]:
            shown = ", ".join(f"{a}-{b}" for a, b in f["ranges"][:3])
            label += f" (new-file lines {shown}{', ...' if len(f['ranges']) > 3 else ''})"
        else:
            label += " (a piece of the file)"
    return label + (f" [{', '.join(f['facts'])}]" if f["facts"] else "")


def outline(parts, limit=8000):
    """What each part holds, one row per part, shortened to fit `limit` characters."""
    def full(p):
        return f"Part {p['id']}: " + ("; ".join(_file_label(f) for f in p["files"]) or "text before the first file")

    def short(p):
        names = [clean(f["path"], 80) for f in p["files"]]
        more = f" and {len(names) - 2} more files" if len(names) > 2 else ""
        return f"Part {p['id']}: " + (", ".join(names[:2]) + more or "text before the first file")

    for style in (full, short):
        text = "\n".join(style(p) for p in parts)
        if len(text) <= limit:
            return text
    rows, used = [], 0
    for p in parts:
        row = short(p)
        if used + len(row) + 1 > limit - 40:
            rows.append(f"... and {len(parts) - len(rows)} more parts")
            break
        rows.append(row)
        used += len(row) + 1
    return "\n".join(rows)


def files_of(parts):
    """Every changed file once, in diff order: [{path, facts, added, removed, parts: [ids]}]."""
    seen = {}
    for p in parts:
        for f in p["files"]:
            entry = seen.setdefault(f["path"], {"path": f["path"], "facts": f["facts"], "added": f["added"],
                                                "removed": f["removed"], "parts": []})
            entry["parts"].append(p["id"])
    return list(seen.values())
