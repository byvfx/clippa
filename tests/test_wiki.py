"""docs/wiki/ is pushed to the GitHub wiki (.github/workflows/wiki.yml): every page link must
resolve, and the sidebar must list every page."""
import re

from conftest import ROOT

WIKI = ROOT / "docs" / "wiki"
LINK = re.compile(r"\]\(([^)\s]+)\)")
HREF = re.compile(r'href="([^"]+)"')


def _pages():
    return {p.stem: p.read_text(encoding="utf-8") for p in WIKI.glob("*.md")}


def _no_blocks(text):
    return re.sub(r"^```.*?^```", "", text, flags=re.DOTALL | re.MULTILINE)


def _prose(text):
    """The text without code blocks and inline code, where `](` is not a link."""
    return re.sub(r"`[^`\n]*`", "", _no_blocks(text))


def _anchors(text):
    """GitHub's heading ids: lowercase, punctuation dropped, spaces to hyphens."""
    heads = re.findall(r"^#+ (.+)$", _no_blocks(text), flags=re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", h.strip().lower()).replace(" ", "-") for h in heads}


def test_page_links_resolve():
    pages = _pages()
    assert "Home" in pages
    bad = []
    for name, text in pages.items():
        for target in LINK.findall(_prose(text)) + HREF.findall(text):
            if re.match(r"(https?|mailto):", target):
                continue
            page, _, anchor = target.partition("#")
            page = page or name
            if page not in pages:
                bad.append(f"{name}: {target} (no page {page})")
            elif anchor and anchor not in _anchors(pages[page]):
                bad.append(f"{name}: {target} (no heading #{anchor} in {page})")
    assert not bad, "\n".join(bad)


def test_sidebar_lists_every_page():
    pages = _pages()
    listed = {t.partition("#")[0] for t in LINK.findall(pages["_Sidebar"])}
    missing = sorted(p for p in pages if not p.startswith("_") and p not in listed)
    assert not missing, "not in docs/wiki/_Sidebar.md: " + ", ".join(missing)


def test_anchor_slugs():
    text = "## Cut on the NAS (#51)\n## The walkthrough: `clippa setup`\n```bash\n# a comment\n```\n"
    assert _anchors(text) == {"cut-on-the-nas-51", "the-walkthrough-clippa-setup"}


def test_code_links_resolve():
    """Every `wiki.page("Name", "heading")` in clippa/ names a page and heading that exist."""
    pages = _pages()
    call = re.compile(r"""wiki\.page\(\s*["']([^"']+)["'](?:\s*,\s*["']([^"']*)["'])?\s*\)""")
    bad, seen = [], 0
    for path in (ROOT / "clippa").rglob("*.py"):
        for name, section in call.findall(path.read_text(encoding="utf-8")):
            seen += 1
            if name not in pages:
                bad.append(f"{path.name}: no page {name}")
            elif section and section not in _anchors(pages[name]):
                bad.append(f"{path.name}: no heading #{section} in {name}")
    assert seen and not bad, "\n".join(bad)


def test_wiki_points_readers_at_the_docs_site():
    """Home's note, under the banner, and the sidebar and footer send readers to the docs site."""
    pages = _pages()
    home = pages["Home"]
    banner = home.index("</picture>")
    note = home.index("<!-- wiki-only -->")
    close = home.index("<!-- /wiki-only -->")
    intro = home.index("**Clippa**")
    assert banner < note < close < intro
    block = home[note:close]
    assert "> [!NOTE]" in block
    assert "https://byvfx.github.io/clippa-docs/" in block
    assert "This wiki mirrors the" in block
    for name in ("_Sidebar", "_Footer"):
        assert "https://byvfx.github.io/clippa-docs/" in pages[name]


def test_page_addresses_name_the_wiki():
    from clippa import wiki

    assert wiki.page("Speakers") == "https://github.com/byvfx/clippa/wiki/Speakers"
    assert wiki.page("War-room", "faces") == "https://github.com/byvfx/clippa/wiki/War-room#faces"


def _commands():
    """Each command path in `clippa`'s parser -> (its --flags, the flags that take a value, its
    subcommands); the path () is `clippa` itself."""
    import argparse

    from clippa.cli import build_parser

    out = {}

    def walk(parser, path):
        flags, valued, subs = set(), set(), {}
        for a in parser._actions:
            if isinstance(a, argparse._SubParsersAction):
                subs.update(a.choices)
            for o in a.option_strings:
                if o.startswith("--"):
                    flags.add(o)
                    if a.nargs is None or a.nargs == "+" or (isinstance(a.nargs, int) and a.nargs > 0):
                        valued.add(o)   # always takes a value ('?' and '*' may not)
        out[path] = (flags, valued, set(subs))
        for name, sub in subs.items():
            walk(sub, path + (name,))

    walk(build_parser(), ())
    return out


CODE_SPAN = re.compile(r"`([^`\n]+)`")
FENCE = re.compile(r"^```[^\n]*\n(.*?)^```", re.DOTALL | re.MULTILINE)
INVOCATION = re.compile(r"(?:^|[\s(`'\"])clipp(?:a|er) ([^\n]*)")
STOP = re.compile(r"\s(?:\||&&|;|>|#)\s|[;)]$")


def _invocations(text):
    """Every `clippa ...` (or the old `clipper ...`) in the page's code spans and blocks, as the
    words after it, up to a pipe, `&&`, a redirect or a comment."""
    for code in CODE_SPAN.findall(_no_blocks(text)) + [b for blk in FENCE.findall(text) for b in blk.splitlines()]:
        for m in INVOCATION.finditer(code):
            yield STOP.split(m.group(1))[0].split()


def _bad_flags(words, cmds):
    """The --flags in one invocation that neither its command nor a parent has, and a word after
    a command group that isn't one of its commands. An invocation whose first word names no
    command (prose like "clipper checkout") isn't checked."""
    path, bad, skip, args = (), [], False, False
    for w in words:
        if skip:
            skip = False
            continue
        w = w.strip("[](){},.;:'\"")
        flags, valued, subs = cmds[path]
        if args:
            subs = set()   # past the command's first argument: no more commands
        if w.startswith("--"):
            flag = w.split("=", 1)[0]
            if "<" in flag or flag in ("--", "--help"):
                continue
            mine = [cmds[path[:n]] for n in range(len(path), -1, -1)]
            if not any(flag in f for f, _, _ in mine):
                bad.append(flag)
            skip = "=" not in w and any(flag in v for _, v, _ in mine)
        elif w in subs:
            path += (w,)
        elif not path:
            return []
        elif subs and re.fullmatch(r"[a-z][a-z_-]*", w):
            return bad + [f"no command {' '.join(path + (w,))}"]
        else:
            args = True
    return bad


def test_wiki_flags_exist():
    """#502: every `clippa <command> ... --flag` the wiki shows is a flag that command (or a
    parent of it) has, so a renamed or dropped flag can't stay on a page."""
    cmds = _commands()
    bad = sorted({f"{name}: clippa {' '.join(words)} ({flag})"
                  for name, text in _pages().items() for words in _invocations(text)
                  for flag in _bad_flags(words, cmds)})
    assert bad == []


def test_bad_flags_reads_an_invocation():
    cmds = _commands()
    assert _bad_flags("review hold --off c03".split(), cmds) == []
    assert _bad_flags("--show kino run latest --from cut".split(), cmds) == []
    assert _bad_flags("--show kino run latest --bogus".split(), cmds) == ["--bogus"]   # past a global option
    assert _bad_flags("--config c.toml review auto --dry-rn".split(), cmds) == ["--dry-rn"]
    assert _bad_flags("run latest --no-such-flag".split(), cmds) == ["--no-such-flag"]
    assert _bad_flags("checkout the branch --wat".split(), cmds) == []   # prose, not a command
    assert _bad_flags("review load s1 --arm a".split(), cmds) == ["no command review load"]
    assert _bad_flags("models gold-propse".split(), cmds) == ["no command models gold-propse"]
    assert _bad_flags("review approve c03 looks good".split(), cmds) == []
