"""clippa codereview: a second reviewer for a branch, in one model call ([codereview]).

The branch's code diff against the base (origin/main) and the changed files in full go to
[codereview] reviewer (Grok 4.7 through OpenRouter by default) with the codereview prompt;
the answer is a Markdown list of correctness bugs. One call, no tool loop: the model reads
what it is sent and nothing else.

Run by hand, or by the `review` workflow on each PR push Copilot doesn't review (removed
2026-11-13 as too slow, back 2026-11-20 while Copilot is out of credits; wiki Developing).
With --pr the review goes on the PR as one comment,
edited in place on each push, and on every issue the PR links (GitHub's closing references
in this repo, or #N in its title or body): one comment per issue and PR, edited the same way.
A push that leaves the PR's own code changes as they were (a docs-only push, or a merge of
main into the branch) is not reviewed again: the comment carries their digest. A failed call says so and keeps the last good review
below; the review is printed to the log before it is posted, so a failed post loses nothing.
Copilot goes first when it was asked: a commit it reviewed gets no paid review here, and its
out-of-credits notice, its silence or a GitHub error all fall through to the model.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from pathlib import Path

from . import llm
from .errors import ClipperError
from .prompts import Prompts

API = "https://api.github.com"
MARKER = "<!-- clipper-codereview -->"  # the PR's own comment
ISSUE_MARKER = "<!-- clipper-codereview pr={pr} -->"  # a linked issue's, one per PR
DIGEST = "<!-- diff={} -->"  # the code diff a review covered (a failed one has none)
LAST = "<details><summary>The last review, still standing</summary>"
BODY_MAX = 65000  # GitHub refuses a comment over 65536 characters
BOT = "github-actions[bot]"  # who GITHUB_TOKEN posts as (it can't read /user)
COPILOT = "copilot-pull-request-reviewer[bot]"
# Its "Copilot was unable to review ... insufficient remaining quota" notice arrives as a review.
# Only its first sentence counts: a real review opens with its overview (<!-- ccr-overview... or
# "Copilot reviewed N files"), and may well be about some other quota.
COPILOT_OUT = re.compile(r"\s*Copilot (?:was |is )?(?:unable|not able|could not|couldn't|can't|cannot|ran out)\b",
                         re.IGNORECASE)
COPILOT_NOTE = "Copilot reviewed this commit, so there is no second review here."
COPILOT_GRACE_S = 60  # how long an automatic request has to show up on a new PR
COPILOT_POLL_S = 20
# #12, owner/name#12 (kept only when it is this repo), or a link to an issue or PR here.
REF = re.compile(r"(?<![\w/])(?:([\w.-]+/[\w.-]+))?#(\d+)\b")
URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)")
MDLINK = re.compile(r"\[([^\]\n]*)\]\(([^)\s]+)(?:\s+(?:\"([^\"\n]*)\"|'([^'\n]*)'))?\)")  # [label](target "title")
RENAMED = {"byvfx/clippa": "byvfx/clipper"}  # #286 pass 4: GitHub redirects the old name, so its refs are this repo's
ROOTED = re.compile(r"^/(?=[\w.-]+/[\w.-]+/(?:issues|pull)/\d)")  # /owner/name/issues/N, within GitHub
NOTHING = "No correctness bugs found."
FINDING = re.compile(r"^### \d+\.\s+\S.*\n+\s*\S", re.MULTILINE)  # a numbered finding with text under it


# ---------- what goes to the model ----------

def git(root: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                              text=True, encoding="utf-8", errors="replace").stdout
    except subprocess.CalledProcessError as e:
        last = (e.stderr or "").strip().splitlines()
        raise ClipperError(f"git {args[0]}: {last[-1] if last else e}") from None


def fence(text: str) -> str:
    """A code fence longer than any run of backticks in text, so the text can't close it."""
    runs = [len(m) for m in re.findall(r"`+", text)]
    return "`" * max(3, max(runs, default=0) + 1)


def message(diff: str, files: dict[str, str], max_chars: int,
            unreadable: tuple[str, ...] | list[str] = ()) -> tuple[str, list[str]]:
    """The user message: the diff, then each changed file in full while the whole stays under
    max_chars. Returns (message, the files left out: unreadable ones, then those past the
    size). A diff alone over max_chars is cut."""
    if len(diff) > max_chars:
        diff = diff[:max_chars] + "\n[... the diff is cut here: it is longer than [codereview] max_chars]\n"
    f = fence(diff)
    parts, size, big = [f"## The diff\n\n{f}diff\n{diff}{f}\n"], len(diff), []
    for path, text in files.items():
        if size + len(text) > max_chars:
            big.append(path)
            continue
        f = fence(text)
        parts.append(f"## {path} (whole file, after the change)\n\n{f}\n{text}{f}\n")
        size += len(text)
    if unreadable:
        parts.append("Not text, so the diff only: " + ", ".join(unreadable) + "\n")
    if big:
        parts.append("Left out for size (see the diff only): " + ", ".join(big) + "\n")
    return "\n".join(parts), [*unreadable, *big]


def read_files(root: Path, head: str, names: list[str]) -> tuple[dict[str, str], list[str]]:
    """The text of each changed file at head (not the working tree), and the names that
    aren't text there (binary, or not readable)."""
    out, unreadable = {}, []
    for name in names:
        r = subprocess.run(["git", "show", f"{head}:{name}"], cwd=root, capture_output=True)
        try:
            text = r.stdout.decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        if r.returncode == 0 and text and "\0" not in text:
            out[name] = text
        else:
            unreadable.append(name)
    return out, unreadable


def gather(cfg: dict, base: str, head: str, root: Path) -> dict:
    """{user (the message), names, left_out, sha (head's commit), digest (of the code diff)};
    {} when no code changed."""
    rc = cfg["codereview"]
    span = f"{base}...{head}"
    diff = git(root, "diff", "--no-color", span, "--", *rc["paths"])
    if not diff.strip():
        return {}
    # -z: names as they are, not quoted with octal escapes (core.quotepath)
    names = [n for n in git(root, "diff", "--name-only", "-z", "--diff-filter=d", span, "--",
                            *rc["paths"]).split("\0") if n]
    files, unreadable = read_files(root, head, names)
    user, left_out = message(diff, files, rc["max_chars"], unreadable)
    return {"user": user, "names": names, "left_out": left_out,
            "sha": git(root, "rev-parse", "--verify", f"{head}^{{commit}}").strip(),
            "digest": digest(git(root, "diff", "--no-color", "--unified=0", "--full-index", span, "--",
                                 *rc["paths"]))}


def digest(diff: str) -> str:
    """The fingerprint of a PR's own changes: its added and removed lines, the files and their
    modes, with no context, hunk positions or a text file's blob ids. Merging main into the
    branch moves those but not these, so a catch-up merge isn't reviewed (and paid for) again.
    A binary file has no lines, so its new blob id (--full-index) stands in for them. A hunk's
    function context (the text after its second @@) is kept: a line moved to another function
    is a change of its own, not the one already reviewed."""
    own, blob = [], ""
    for line in diff.splitlines():
        if line.startswith("@@"):
            own.append("@@ " + line.split("@@", 2)[-1].strip())
        elif line.startswith("index "):

            blob = line.split()[1].split("..")[-1]
        elif line.startswith("Binary files "):
            own.append(f"{line} {blob}")
        elif line[:1] in "+-" or line.startswith(("diff --git ", "old mode ", "new mode ",
                                                   "new file mode ", "deleted file mode ")):
            own.append(line)
    return hashlib.sha256("\n".join(own).encode("utf-8")).hexdigest()[:16]


def call(cfg: dict, g: dict, dry_run: bool = False) -> tuple[str, dict]:
    """The model's review of what gather sent, and {model, files, left_out, sha, digest, cost}."""
    rc = cfg["codereview"]
    model = rc["reviewer"]
    system = Prompts(cfg).get("codereview")
    tin = llm.tokens(system + g["user"])
    est = llm.estimate(cfg, model, tin, rc["max_tokens"])
    print(f"codereview: {len(g['names'])} files, about {tin:,} tokens in, about ${est:.3f} on {model} "
          f"plus its thinking (up to {rc['thinking_tokens']:,} tokens out)"
          + (f" ({len(g['left_out'])} files as diff only)" if g["left_out"] else ""), flush=True)
    info = {"model": model, "files": len(g["names"]), "left_out": g["left_out"], "sha": g["sha"],
            "digest": g["digest"], "cost": 0.0}
    if dry_run:
        return "", info
    client = llm.LLM(cfg)
    try:
        text, _ = client.text_call(model, system, g["user"], rc["effort"], rc["max_tokens"],
                                   thinking_tokens=rc["thinking_tokens"], timeout_s=rc["timeout_s"])
    except RuntimeError as e:  # HTTP errors, a timeout, running out of room: one line
        raise ClipperError(f"codereview: {e}") from None
    if not text:
        raise ClipperError(f"{model} gave no review (an empty answer or a refusal)")
    if not is_review(text):  # a plan ("I'll trace…") with nothing after it, as Grok once did
        raise ClipperError(f"{model} gave no review, only: {' '.join(text.split())[:150]}")
    return text, {**info, "cost": client.cost}


def is_review(text: str) -> bool:
    """The prompt's answer: NOTHING on a line of its own, or numbered findings under "### "
    headings with text under them. A plan that only quotes either is not a review."""
    lines = {line.strip().strip("*_").strip().rstrip(".") for line in text.splitlines()}
    return NOTHING.rstrip(".") in lines or bool(FINDING.search(text))


def _same(ref: str, repo: str) -> bool:
    """ref (owner/name) is repo, or the name repo had before a rename (RENAMED)."""
    ref, repo = ref.lower(), repo.lower()
    return ref == repo or ref == RENAMED.get(repo, "")


def _unlink(m: re.Match, repo: str) -> str:
    """[label](target) as plain text for linked. The label goes when the target says which
    issue it is (an issue or PR link) or is in another repo; a link elsewhere in this repo, or
    off GitHub, keeps it (a #N there means this repo). A title is kept either way."""
    target = ROOTED.sub("github.com/", m[2])
    title = m[3] or m[4] or ""
    on = re.search(r"github\.com/([\w.-]+/[\w.-]+)(/(?:issues|pull)/\d)?", target)
    drop = on and (on[2] or not _same(on[1], repo))
    return f" {target} {title} " if drop else f" {m[1]} {target} {title} "


def review(cfg: dict, base: str = "origin/main", head: str = "HEAD", root: Path = Path("."),
           dry_run: bool = False) -> tuple[str, dict]:
    """The review as Markdown, and its info; ("", {}) when no code changed."""
    g = gather(cfg, base, head, root)
    return call(cfg, g, dry_run) if g else ("", {})


# ---------- where it goes ----------

def linked(text: str, repo: str) -> list[int]:
    """Issue or PR numbers text names in this repo (#12, owner/name#12, an issue link), in order."""
    text = MDLINK.sub(lambda m: _unlink(m, repo), text)
    nums = [int(n) for r, n in REF.findall(text) if not r or _same(r, repo)]
    nums += [int(n) for r, n in URL.findall(text) if _same(r, repo)]
    return list(dict.fromkeys(nums))


def last_good(body: str) -> str:
    """The review a comment shows, for keeping under a failed one: a good comment's own text,
    or the review a failed one kept; "" when there is none. A good comment is the one with a
    digest line (whatever its review says, "Review failed:" included)."""
    if not good(body):
        m = re.search(re.escape(LAST) + r"\n\n(.*)\n</details>", body, re.DOTALL)
        return m[1] if m else ""
    return "\n".join(line for line in body.splitlines() if not line.startswith("<!-- ")).strip()


def good(body: str) -> bool:
    """A comment holding a review (its second line is the digest), not a failure or a note."""
    lines = body.split("\n", 2)
    return len(lines) > 1 and lines[1].startswith("<!-- diff=")


def comment(text: str, info: dict, pr: int | None = None, failed: str = "", previous: str = "") -> str:
    """A comment's body: its marker (the PR's, or a linked issue's for pr), the digest of the
    diff it reviewed, then the review. failed: why the call failed, with `previous` (the last
    good review) kept below it. Never over GitHub's size limit."""
    marker = ISSUE_MARKER.format(pr=pr) if pr else MARKER
    what = f"Code review of #{pr}" if pr else "Code review"
    head = f"**{what}** by `{info.get('model', '?')}` at {info.get('sha', '?')[:7]}"
    if failed:
        body = f"{marker}\n{head}\n\nReview failed: {failed}\n"
        if previous:
            body += f"\n{LAST}\n\n{previous}\n</details>\n"
        return body[:BODY_MAX]
    foot = [f"{info.get('files', 0)} files", f"${info.get('cost', 0.0):.3f}"]
    if info.get("left_out"):
        foot.append("diff only for " + ", ".join(f"`{p}`" for p in info["left_out"]))
    top = f"{marker}\n{DIGEST.format(info.get('digest', ''))}\n{head}\n\n"
    tail = f"\n\n<sub>{' · '.join(foot)} · a second opinion: check each finding against the code</sub>\n"
    review = text.strip()
    room = BODY_MAX - len(top) - len(tail)
    if len(review) > room:
        cut = "\n\n[... cut: longer than a GitHub comment; the whole review is in the workflow's log]"
        review = review[:room - len(cut)] + cut
    return top + review + tail


class GitHub:
    """The few REST and GraphQL calls a review needs, as GITHUB_TOKEN (or GH_TOKEN)."""

    def __init__(self, repo: str, token: str):
        import requests

        if not repo or "/" not in repo:
            raise ClipperError("codereview --pr: say which repo with --repo owner/name (or $GITHUB_REPOSITORY)")
        if not token:
            raise ClipperError("codereview --pr: set GITHUB_TOKEN (or GH_TOKEN) to post on GitHub")
        self.repo, self.s, self._me = repo, requests.Session(), None
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28"})

    def call(self, method: str, path: str, ok404: bool = False, **kw):
        r = self.s.request(method, API + path, timeout=30, **kw)
        if ok404 and r.status_code == 404:
            return None
        if not r.ok:
            raise ClipperError(f"GitHub {method} {path}: HTTP {r.status_code} {r.text[:200]}")
        return r.json()

    @property
    def me(self) -> str:
        """The login comments are posted as: the token's user, or the Actions bot (whose
        token can't read /user)."""
        if self._me is None:
            try:
                self._me = self.call("GET", "/user")["login"]
            except ClipperError:
                self._me = BOT
        return self._me

    def pr(self, n: int) -> dict:
        return self.call("GET", f"/repos/{self.repo}/pulls/{n}")

    def reviews(self, n: int) -> list[dict]:
        """PR n's reviews, oldest first."""
        out, page = [], 1
        while True:
            got = self.call("GET", f"/repos/{self.repo}/pulls/{n}/reviews",
                            params={"per_page": 100, "page": page})
            out += got
            if len(got) < 100:
                return out
            page += 1

    def closing(self, n: int) -> list[int]:
        """The issues in this repo GitHub links to PR n as closed by it (Closes #N, or linked
        by hand); one in another repo is left out, its number means another issue here."""
        owner, name = self.repo.split("/", 1)
        q = ("query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n)"
             "{closingIssuesReferences(first:25){nodes{number repository{nameWithOwner}}}}}}")
        data = self.call("POST", "/graphql", json={"query": q, "variables": {"o": owner, "r": name, "n": n}})
        refs = ((((data.get("data") or {}).get("repository") or {}).get("pullRequest") or {})
                .get("closingIssuesReferences") or {})
        return [x["number"] for x in refs.get("nodes") or []
                if x and ((x.get("repository") or {}).get("nameWithOwner") or "").lower() == self.repo.lower()]

    def is_issue(self, n: int) -> bool:
        got = self.call("GET", f"/repos/{self.repo}/issues/{n}", ok404=True)
        return bool(got) and "pull_request" not in got

    def find(self, n: int, marker: str) -> dict | None:
        """Our comment on issue/PR n that starts with marker (another author's never counts)."""
        page = 1
        while True:
            got = self.call("GET", f"/repos/{self.repo}/issues/{n}/comments",
                            params={"per_page": 100, "page": page})
            for c in got:
                if ((c.get("body") or "").startswith(marker + "\n")
                        and (c.get("user") or {}).get("login") == self.me):
                    return c
            if len(got) < 100:
                return None
            page += 1

    def upsert(self, n: int, body: str, old: dict | None) -> str:
        """Edit old (find's answer) to body, or add a comment. Returns its url."""
        if old:
            return self.call("PATCH", f"/repos/{self.repo}/issues/comments/{old['id']}", json={"body": body})["html_url"]
        return self.call("POST", f"/repos/{self.repo}/issues/{n}/comments", json={"body": body})["html_url"]


def issues_for(gh: GitHub, pr: int, info: dict) -> list[int]:
    """The issues PR pr links: GitHub's closing references, then #N in its title and body."""
    named = linked(f"{info.get('title') or ''}\n{info.get('body') or ''}", gh.repo)
    out = list(dict.fromkeys(gh.closing(pr) + [n for n in named if n != pr]))
    return [n for n in out if gh.is_issue(n)]


def post(gh: GitHub, n: int, marker: str, text: str, info: dict, pr: int | None, failed: str) -> str:
    """Put the review (or the failure, the last good review kept) in our comment on n."""
    old = gh.find(n, marker)
    previous = last_good(old["body"]) if failed and old else ""
    return gh.upsert(n, comment(text, info, pr, failed, previous), old)


def for_issue(body: str, pr: int) -> str:
    """The PR's own comment as a linked issue's: the issue marker and "Code review of #pr"."""
    return (body.replace(MARKER, ISSUE_MARKER.format(pr=pr), 1)
            .replace("**Code review** by", f"**Code review of #{pr}** by", 1))


def cleared(marker: str, sha: str, pr: int | None = None) -> str:
    """The note that replaces a review once the PR changes no code at all (it was reverted)."""
    what = f"Code review of #{pr}" if pr else "Code review"
    return (f"{marker}\n**{what}** at {sha[:7]}: this PR no longer changes any code, so the "
            "findings that were here are gone with it.\n")


def each_issue(gh: GitHub, pr: int, pinfo: dict, act) -> None:
    """act(issue number) on every issue the PR links; act returns the comment's url, or None
    when there was nothing to do. One failure doesn't stop the rest; all are raised after."""
    errors = []
    try:
        nums = issues_for(gh, pr, pinfo)
    except ClipperError as e:
        raise ClipperError(f"codereview: the linked issues weren't read: {e}") from None
    for n in nums:
        try:
            url = act(n)
            if url:
                print(f"issue #{n}: {url}")
        except ClipperError as e:
            errors.append(f"#{n}: {e}")
    if errors:
        raise ClipperError("codereview: not posted on " + "; ".join(errors))


def copilot_note(marker: str, digest_: str, sha: str, pr: int | None = None) -> str:
    """Stands for a commit Copilot reviewed: findings here were about older code, and with the
    digest a merge of main into the branch isn't reviewed (and paid for) after all."""
    what = f"Code review of #{pr}" if pr else "Code review"
    return f"{marker}\n{DIGEST.format(digest_)}\n**{what}** at {sha[:7]}: {COPILOT_NOTE}\n"


def is_copilot_note(body: str) -> bool:
    """Its third line, where a real review has its "by `model`" and can't quote this."""
    lines = body.split("\n", 3)
    return len(lines) > 2 and COPILOT_NOTE in lines[2]


def copilot_state(reviews: list[dict], sha: str) -> str:
    """Copilot's latest word on commit sha: "reviewed", "out" (it couldn't: no credits), or ""."""
    theirs = [r for r in _copilots(reviews) if r.get("commit_id") == sha]
    if not theirs:
        return ""
    return "out" if _copilot_out(theirs[-1]) else "reviewed"


def _copilots(reviews: list[dict]) -> list[dict]:
    """Copilot's reviews that still count: GitHub keeps listing a dismissed one."""
    return [r for r in reviews if (r.get("user") or {}).get("login") == COPILOT and r.get("state") != "DISMISSED"]


def _copilot_out(review: dict) -> bool:
    return bool(COPILOT_OUT.match(review.get("body") or ""))


def copilot_stands(gh: GitHub, pr: int) -> bool:
    """Whether a review of Copilot's still stands on the PR (behind a note, a later commit may
    be a merge of main it never saw). A GitHub error says no, so the model runs."""
    try:
        return any(not _copilot_out(r) for r in _copilots(gh.reviews(pr)))
    except Exception as e:  # noqa: BLE001  # GitHub's trouble must not cost the PR its review
        print(f"codereview: Copilot's reviews weren't read, reviewing anyway: {type(e).__name__}: {e}", flush=True)
        return False


def copilot_reviewed(gh: GitHub, pr: int, sha: str, wait_s: int) -> bool:
    """Whether Copilot reviewed commit sha. Waits up to wait_s while it is a requested reviewer,
    and only COPILOT_GRACE_S when it isn't. Anything but a review it finished is False, so a PR
    is never left with no review."""
    waited = 0
    try:
        while True:
            state = copilot_state(gh.reviews(pr), sha)
            if state:
                print(f"codereview: Copilot on {sha[:7]}: {state}", flush=True)
                return state == "reviewed"
            asked = any("copilot" in (u.get("login") or "").lower()
                        for u in gh.pr(pr).get("requested_reviewers") or [])
            if waited >= (wait_s if asked else min(wait_s, COPILOT_GRACE_S)):
                print(f"codereview: no Copilot review of {sha[:7]} ({'timed out' if asked else 'not requested'})",
                      flush=True)
                return False
            time.sleep(COPILOT_POLL_S)
            waited += COPILOT_POLL_S
    except Exception as e:  # noqa: BLE001  # GitHub's trouble must not cost the PR its review
        print(f"codereview: Copilot's review wasn't read, reviewing anyway: {type(e).__name__}: {e}", flush=True)
        return False


def run(cfg: dict, base: str, head: str, pr: int | None = None, repo: str = "",
        dry_run: bool = False, root: Path = Path(".")) -> None:
    """Review the branch; print it, or with pr post it on the PR and the issues it links."""
    if pr is None or dry_run:
        text, info = review(cfg, base, head, root, dry_run)
        if not info:
            print("codereview: no code changed: nothing to review")
        elif text:
            print(text)
            print(f"\ncodereview: ${info['cost']:.3f}")
        return
    gh = GitHub(repo or os.environ.get("GITHUB_REPOSITORY", ""),
                os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN", ""))
    pinfo = gh.pr(pr)
    im = ISSUE_MARKER.format(pr=pr)
    text, failed, g = "", "", {}
    info = {"model": cfg["codereview"]["reviewer"], "sha": pinfo["head"]["sha"]}
    old = gh.find(pr, MARKER)
    try:
        g = gather(cfg, base, head, root)
    except ClipperError as e:  # git failed: said on the PR below like a failed call
        failed = str(e)[:400]
    if not g and not failed:  # no code changed, or the changes were all reverted: no findings stand
        print("codereview: no code changed: nothing to review")
        if old:
            gh.upsert(pr, cleared(MARKER, info["sha"]), old)

            def clear(n):
                mine = gh.find(n, im)
                return gh.upsert(n, cleared(im, info["sha"], pr), mine) if mine else None
            each_issue(gh, pr, pinfo, clear)
        return

    def note(n):  # only a copy that is there already: it may hold findings about older code
        mine = gh.find(n, im)
        done = not mine or DIGEST.format(g["digest"]) in mine["body"]
        return None if done else gh.upsert(n, copilot_note(im, g["digest"], g["sha"], pr), mine)

    wait_s = cfg["codereview"]["copilot_wait_s"]
    noted = bool(old) and is_copilot_note(old["body"])
    # A note stops counting at wait 0 (always the model) or once Copilot's review was dismissed.
    if g and old and good(old["body"]) and DIGEST.format(g["digest"]) in old["body"] \
            and (not noted or (wait_s > 0 and copilot_stands(gh, pr))):
        # Reviewed already (a docs push, a merge of main): only issues still missing it.
        print(f"codereview: the PR's code changes are the ones already reviewed ({g['digest']})")
        if noted:
            each_issue(gh, pr, pinfo, note)
            return
        want = for_issue(old["body"], pr)

        def fill(n):
            mine = gh.find(n, im)
            done = mine and good(mine["body"]) and DIGEST.format(g["digest"]) in mine["body"]
            return None if done else gh.upsert(n, want, mine)
        each_issue(gh, pr, pinfo, fill)
        return
    if g and wait_s > 0 and copilot_reviewed(gh, pr, g["sha"], wait_s):
        print("codereview: Copilot reviewed this commit: no second review")
        gh.upsert(pr, copilot_note(MARKER, g["digest"], g["sha"]), old)
        each_issue(gh, pr, pinfo, note)
        return
    try:
        if g:
            text, info = call(cfg, g)
    except Exception as e:  # noqa: BLE001  # say so on the PR; a review never fails its checks
        failed = f"{type(e).__name__}: {e}"[:400]
        info = {**info, "sha": g.get("sha", info["sha"])}
    print(text or f"codereview: review failed: {failed}", flush=True)  # in the log before any post
    print(f"PR #{pr}: {post(gh, pr, MARKER, text, info, None, failed)}")
    each_issue(gh, pr, pinfo, lambda n: post(gh, n, im, text, info, pr, failed))
