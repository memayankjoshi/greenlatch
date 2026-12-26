"""Cited research in which code, not a model, checks the quotes.

Phases: a lead scopes the question; workers with web access gather claims with verbatim quotes;
greenlatch downloads every cited page itself and keeps only claims whose quote is really in it; one
writer sees only that evidence; a fresh verifier judges each cited sentence.
"""

from __future__ import annotations

import codecs
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

from . import hosts

TIERS = {1: (1, 1), 2: (4, 2), 3: (8, 3)}  # tier: (workers, rounds)
MAX_PROCS, MAX_BYTES, FETCH_SECONDS, MIN_QUOTE, MIN_PART, MIN_TEXT = 5, 5_000_000, 20, 20, 12, 200
URL_SAFE = "/%:@!$&'()*+,;=~-._"
AGENT = "greenlatch-research"
VERDICT_NOTE = {"unsupported": " (not supported by the cited source)",
                "partial": " (partly supported)"}
CITE = re.compile(r"\[(\d+(?:\s*[,;]\s*\d+)*)\]")
LEAD = re.compile(r"(?:\[\d+(?:\s*[,;]\s*\d+)*\]\s*)+")


class ResearchError(Exception):
    pass


class FetchError(Exception):
    pass


@dataclass
class Report:
    path: Path
    evidence_path: Path
    text: str
    counts: dict


# ---------------------------------------------------------------- fetching

def check_address(host: str) -> list[str]:
    """Resolve host and return its addresses, refusing any that are not public internet."""
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except OSError as error:
        raise FetchError(f"cannot resolve {host}: {error}") from None
    for text in found:
        ip = ipaddress.ip_address(text.split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global:  # private, loopback, link-local, CGNAT, ULA, metadata, reserved
            raise FetchError(f"refused: {host} is a non-public address ({ip})")
    return sorted(found)


def _guarded_connect(address, timeout=None, source_address=None):
    """Connect only to addresses checked at connect time, so DNS cannot change in between."""
    host, port = address
    error: OSError | None = None
    for ip in check_address(host):
        try:
            return socket.create_connection((ip, port), timeout)
        except OSError as caught:
            error = caught
    raise FetchError(f"cannot connect to {host}: {error}")


def _charset(content_type: str, head: bytes) -> str:
    found = re.search(r"charset=[\"']?([\w-]+)", f"{content_type} {head.decode('latin-1')}", re.I)
    try:
        name = codecs.lookup(found[1] if found else "utf-8").name
        b"x".decode(name)  # base64, rot13 and the like are not text encodings
    except LookupError:
        return "utf-8"
    return "utf-8" if name == "utf-7" else name


class _Text(HTMLParser):
    # annotation: the LaTeX copy that MathML pages carry next to every formula and number
    SKIP = {"script", "style", "noscript", "nav", "svg", "template", "head", "annotation"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section",
             "article", "table", "ul", "ol", "pre", "blockquote"}  # fmt: skip

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.title, self.skip, self.in_title = [], "", 0, False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        self.skip += tag in self.SKIP
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        self.skip = max(0, self.skip - (tag in self.SKIP))
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.skip:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    parser = _Text()
    parser.feed(html)
    parser.close()
    return " ".join(parser.title.split()), "".join(parser.parts)


def fetch(url: str) -> tuple[str, str]:
    """Download one page: (title, text). Raises FetchError with the reason."""
    deadline = time.monotonic() + FETCH_SECONDS
    for _ in range(6):
        try:
            parts = urlsplit(url)
            port, name = parts.port, (parts.hostname or "").encode("idna").decode("ascii")
        except (ValueError, UnicodeError) as error:
            raise FetchError(f"bad URL: {error}") from None
        if parts.scheme not in ("http", "https") or not name:
            raise FetchError("only http and https URLs are fetched")
        cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        conn = cls(f"[{name}]" if ":" in name else name, port, timeout=FETCH_SECONDS)
        conn._create_connection = _guarded_connect
        try:
            target = quote(parts.path or "/", safe=URL_SAFE)
            target += f"?{quote(parts.query, safe=URL_SAFE + '?')}" if parts.query else ""
            conn.request("GET", target, headers={"User-Agent": AGENT})
            resp = conn.getresponse()
            sock = getattr(getattr(resp.fp, "raw", None), "_sock", None)
            if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
                url = urljoin(url, resp.getheader("Location"))  # re-checked on the next turn
                continue
            if resp.status != 200:
                raise FetchError(f"HTTP {resp.status}")
            kind = (resp.getheader("Content-Type") or "").lower()
            body = b""
            while len(body) < MAX_BYTES:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise FetchError("download too slow")
                try:
                    sock.settimeout(left)  # a trickling server cannot outlast the deadline
                except (AttributeError, OSError):
                    pass  # no socket, or already closed because the body is complete
                if not (chunk := resp.read1(65536)):
                    break
                body += chunk
        except (OSError, http.client.HTTPException) as error:
            raise FetchError(str(error) or type(error).__name__) from None
        finally:
            conn.close()
        if "pdf" in kind or body.startswith(b"%PDF") or parts.path.lower().endswith(".pdf"):
            raise FetchError("PDF cannot be checked")
        if not any(word in kind for word in ("text", "xml", "json")):
            raise FetchError(f"not a text page ({kind or 'no content type'})")
        text = body[:MAX_BYTES].decode(_charset(kind, body[:2048]), "replace")
        return html_to_text(text) if "html" in kind else ("", text)
    raise FetchError("too many redirects")


def fetch_source(url: str) -> tuple[str, str]:
    """arXiv PDFs are read through their abstract and HTML versions; the rest as they are."""
    match = re.match(r"https?://(?:www\.)?arxiv\.org/pdf/(.+?)(?:\.pdf)?$", url)
    if not match:
        return fetch(url)
    pages = []
    for kind in ("abs", "html"):
        try:
            pages.append(fetch(f"https://arxiv.org/{kind}/{match[1]}"))
        except FetchError:
            pass
    if not pages:
        raise FetchError("arXiv abstract and HTML pages are not available")
    return pages[0][0], "\n\n".join(text for _, text in pages)


# ---------------------------------------------------------------- quotes

MAX_GAP = 200  # normalised characters an elision may skip; farther apart is not one quote


def normalize(text: str) -> str:
    """Drop what copying a passage changes: case, spacing, dash and quote styles, Markdown marks."""
    text = unicodedata.normalize("NFKC", text).replace("\u00ad", "")
    text = re.sub(r"[\u2018\u2019\u201a\u201b\u00b4]", "'", text)
    text = re.sub(r"[\u201c\u201d\u201e\u201f]", '"', text)
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)
    return re.sub(r"[\s`*]", "", text.casefold())


def quote_in(quote: str, text: str) -> bool:
    """True when every "..."-separated part occurs in the text, in order and close together."""
    parts = [p.strip(" .,;:") for p in quote.replace("\u2026", "...").split("...")]
    parts = [p for p in parts if p]
    if sum(map(len, parts)) < MIN_QUOTE or any(len(p) < MIN_PART for p in parts):
        return False
    text, pos = normalize(text), None
    for part in filter(None, map(normalize, parts)):
        # A number must match whole: "to 5" is no quote of "to 54%" or "to 5.7".
        before = r"(?<!\d)(?<!\d[.,])" if part[0].isdigit() else ""
        after = r"(?!\d)(?![.,]\d)" if part[-1].isdigit() else ""
        found = re.compile(before + re.escape(part) + after).search(text, pos or 0)
        if not found or (pos is not None and found.start() - pos > MAX_GAP):
            return False
        pos = found.end()
    return True


def _load(url: str, out: Path) -> dict:
    """Fetch and save one source. Anything that goes wrong becomes "unchecked", never a crash."""
    page = {"text": None, "reason": "", "title": "", "file": ""}
    try:
        page["title"], text = fetch_source(url)
        name = hashlib.sha256(url.encode("utf-8", "replace")).hexdigest()[:12]
        target = out / "sources" / f"{name}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"url: {url}\nfetched: {date.today().isoformat()}\n\n{text}",
                          encoding="utf-8", errors="replace")
        page["file"] = target.name
        if len(text.strip()) < MIN_TEXT:
            page["reason"] = "page has almost no text; it may need JavaScript"
        else:
            page["text"] = text
    except FetchError as error:
        page["reason"] = str(error)
    except Exception as error:  # one bad page must not stop the run
        page["reason"] = f"{type(error).__name__}: {error}"[:120]
    return page


def check_sources(items: list, out: Path) -> list[dict]:
    """Give every proposed claim a status: verified, rejected, unchecked or malformed."""
    fields = ("claim", "quote", "url")
    good = [i for i in items if isinstance(i, dict)
            and all(isinstance(i.get(k), str) and i[k].strip() for k in fields)]
    urls = sorted({i["url"] for i in good})
    with ThreadPoolExecutor(MAX_PROCS) as pool:
        pages = dict(zip(urls, pool.map(lambda u: _load(u, out), urls), strict=True))
    records = [{"claim": str(i)[:200], "quote": "", "url": "", "status": "malformed",
                "reason": "malformed evidence item"} for i in items if i not in good]
    for item in good:
        page = pages[item["url"]]
        authority = item.get("authority") if item.get("authority") in (1, 2, 3, 4) else 4
        record = {**item, "authority": authority, "title": page["title"], "source": page["file"]}
        if page["text"] is None:
            record |= {"status": "unchecked", "reason": page["reason"]}
        elif quote_in(item["quote"], page["text"]):
            record |= {"status": "verified", "reason": ""}
        else:
            record |= {"status": "rejected", "reason": "quote not found in the source"}
        records.append(record)
    return records


# ---------------------------------------------------------------- hosts

def extract_json(text: str, key: str) -> dict:
    """The first JSON object in text that has `key`, ignoring prose and code fences around it."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text or ""):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) and key in value:
            # lone surrogates ("\\ud800") would crash every later write and prompt
            clean = json.dumps(value, ensure_ascii=False).encode("utf-8", "replace")
            return json.loads(clean.decode())
    raise ValueError(f"no JSON object with {key!r} found")


def _list(value) -> list:
    return value if isinstance(value, list) else []


class Session:
    """Runs hosts under the overall limits and records each run in the ledger."""

    def __init__(self, config, ledger, out: Path):
        self.config, self.ledger, self.out = config, ledger, out
        self.started, self.spent, self.unknown = time.monotonic(), 0.0, False
        self.used: set[str] = set()
        self.lock = threading.Lock()

    def run(self, role: str, spec: str, prompt: str, mode: str) -> hosts.Result:
        limits = self.config.limits
        with self.lock:
            left = limits.minutes * 60 - (time.monotonic() - self.started)
            money = None if limits.usd is None else limits.usd - self.spent
        if left <= 0 or (money is not None and money <= 0):
            return hosts.Result(error="research limit (minutes or usd) reached")
        host = hosts.get(spec, self.config)
        result = host.run(prompt, self.out, mode=mode, seconds=left,
                          silence=limits.silence * 60, usd=money)
        with self.lock:
            self.used.add(str(host))
            if result.usd is None:
                self.unknown = True
            else:
                self.spent += result.usd
        hosts.record(self.ledger, host, mode, prompt, result, role=role)
        return result

    def ask(self, role: str, spec: str, prompt: str, mode: str, key: str):
        """One JSON reply that has `key`; on bad JSON one retry. Returns (object, error)."""
        for _ in range(2):
            result = self.run(role, spec, prompt, mode)
            if result.error:
                return None, result.error
            try:
                return extract_json(result.text, key), ""
            except ValueError:
                prompt += "\n\nYour last reply was not valid JSON. Reply with only the JSON object."
        return None, "reply was not valid JSON"

    def cost(self) -> str:
        if self.spent == 0 and self.unknown:
            return "not reported"
        return f"${self.spent:.2f}" + (" (some runs did not report cost)" if self.unknown else "")


def _prompt(role: str, body: str) -> str:
    return f"ROLE: {role}\nToday is {date.today().isoformat()}.\n\n{body}"


SCOPE = """You lead a research team. Plan how to answer this question:
{question}

Reply with only this JSON: {{"brief": "what a good answer covers, in 3-6 sentences",
"subtopics": [{{"title": "...", "task": "one self-contained research task"}}],
"exclusions": ["what is out of scope"]}}
Use at most {workers} non-overlapping subtopics."""

WORKER = """You are a research worker with web access. Overall question: {question}
Team brief: {brief}
Your subtopic: {title}
Task: {task}
Out of scope (other workers cover these): {others}

Find sources and collect claims. Allowed sources, best first (authority 1-4): 1 primary docs,
papers, filings; 2 technical press; 3 blogs and forums; 4 undated or SEO pages. Prefer 1-2.
Each claim needs a VERBATIM quote of at least 20 characters copied from the page, with its URL.
A program downloads each URL and discards any claim whose quote is not on the page.
Reply with only this JSON: {{"evidence": [{{"claim": "...", "quote": "...", "url": "...",
"authority": 1}}], "gaps": ["what you could not find"]}}"""

FOLLOW = """ROLE: lead. Question: {question}
Verified claims so far: {known}
Gaps the workers reported: {gaps}
Which gaps are worth another research round? Reply with only this JSON:
{{"continue": true, "gaps": ["confirmed gap"]}} or {{"continue": false, "gaps": []}}"""

WRITE = """Write a complete research report answering: {question}
Brief: {brief}

Use only the numbered evidence below. After every claim put its number like [1]. Do not add facts
from memory. The unchecked list could not be verified: mention it only as unverified, no number.
Reply with the Markdown report only.

EVIDENCE
{evidence}

UNCHECKED (unverified, no numbers)
{unchecked}"""

JUDGE = """For each item, judge whether the quotes support the sentence: "supported", "partial" or
"unsupported". Reply with only this JSON: {{"verdicts": [{{"id": 0, "verdict": "supported"}}]}}

{pairs}"""


# ---------------------------------------------------------------- phases

def _scope(session, question, workers, lead) -> tuple[dict, list]:
    prompt = _prompt("lead", SCOPE.format(question=question, workers=workers))
    reply, error = session.ask("lead", lead, prompt, "read", "subtopics")
    topics = [t for t in _list((reply or {}).get("subtopics")) if isinstance(t, dict)
              and isinstance(t.get("title"), str) and isinstance(t.get("task"), str)]
    if not reply or not topics or not isinstance(reply.get("brief"), str):
        raise ResearchError(f"the lead produced no usable plan. {error}".strip())
    return reply, topics


def _gather(session, question, brief, topics, cap, base) -> tuple[list, list, list]:
    """One round: one worker per topic. Returns (items, gaps, errors)."""
    if len(topics) > cap:  # the last worker takes what does not fit
        rest = topics[cap - 1 :]
        merged = {"title": rest[0]["title"], "task": " Also: ".join(t["task"] for t in rest)}
        topics = [*topics[: cap - 1], merged]

    def work(index):
        topic = topics[index]
        others = "; ".join(t["title"] for t in topics if t is not topic) or "none"
        body = WORKER.format(question=question, brief=brief, title=topic["title"],
                             task=topic["task"], others=others)
        spec = session.config.build[(base + index) % len(session.config.build)]
        role = f"worker:{topic['title'][:40]}"
        return session.ask(role, spec, _prompt("worker", body), "web", "evidence")

    with ThreadPoolExecutor(min(MAX_PROCS, len(topics))) as pool:
        replies = list(pool.map(work, range(len(topics))))
    items, gaps, errors = [], [], [error for _, error in replies if error]
    for reply, _ in replies:
        if reply:
            items += _list(reply.get("evidence"))
            gaps += [g for g in _list(reply.get("gaps")) if isinstance(g, str)]
    return items, gaps, errors


def _cited(text: str) -> list[int]:
    return [int(n) for group in CITE.findall(text) for n in re.split(r"\s*[,;]\s*", group)]


def _strip(text: str, count: int) -> str:
    def drop(match):
        keep = [n for n in re.split(r"\s*[,;]\s*", match[1]) if 1 <= int(n) <= count]
        return f"[{', '.join(keep)}]" if keep else ""
    return CITE.sub(drop, text)


def _write(session, question, brief, verified, unchecked, lead) -> str:
    evidence = "\n".join(f"[{n}] claim: {e['claim']} | quote: {e['quote']} | {e['url']}"
                         for n, e in enumerate(verified, 1))
    loose = "\n".join(f"- {e['claim']} ({e['url']})" for e in unchecked) or "none"
    prompt = _prompt("writer", WRITE.format(question=question, brief=brief, evidence=evidence,
                                            unchecked=loose))
    for _ in range(2):  # the second pass is the one rewrite round
        result = session.run("writer", lead, prompt, "read")
        if result.error or not result.text.strip():
            raise ResearchError(f"the writer failed: {result.error or 'empty answer'}")
        bad = sorted({n for n in _cited(result.text) if not 1 <= n <= len(verified)})
        if not bad:
            return result.text.strip()
        prompt += (f"\n\nYour draft cited {bad}, which are not in the list (1..{len(verified)}). "
                   f"Rewrite the whole report citing only listed numbers.\n\nDRAFT\n{result.text}")
    return _strip(result.text, len(verified)).strip()


def _sentences(text: str) -> list[str]:
    """Sentences and separators, alternating. A citation that opens a sentence is the last one's."""
    pieces = re.split(r"((?<=[.!?])\s+|\n+)", text)
    for i in range(2, len(pieces), 2):
        lead = LEAD.match(pieces[i])
        if lead and "\n" not in pieces[i - 1]:
            pieces[i - 2] += " " + lead[0].strip()
            pieces[i] = pieces[i][lead.end() :]
    return pieces


def _judge(session, text, verified, spec) -> tuple[str, str, dict, int]:
    """Annotate sentences the verifier doubts. Returns (text, failure, verdict counts, uncited)."""
    pieces, pairs, uncited = _sentences(text), {}, 0
    for i in range(0, len(pieces), 2):
        numbers = sorted({n for n in _cited(pieces[i]) if 1 <= n <= len(verified)})
        if numbers:
            quotes = [verified[n - 1]["quote"] for n in numbers]
            pairs[i] = {"id": i, "sentence": pieces[i], "quotes": quotes}
        elif re.search(r"[^\W\d_]{3}", pieces[i]) and not pieces[i].lstrip().startswith("#"):
            uncited += 1
    if not pairs:
        return text, "", {}, uncited
    listed = json.dumps(list(pairs.values()), ensure_ascii=False)
    reply, error = session.ask("verifier", spec, _prompt("verifier", JUDGE.format(pairs=listed)),
                               "read", "verdicts")
    if not reply:
        failure = f"The verifier failed ({error}); cited sentences were not judged."
        return text, failure, {}, uncited
    verdicts = {v["id"]: v["verdict"] for v in _list(reply.get("verdicts")) if isinstance(v, dict)
                and isinstance(v.get("id"), int) and isinstance(v.get("verdict"), str)}
    for i in pairs:
        text, row_end = re.fullmatch(r"(.*?)(\s*\|\s*)?", pieces[i], re.S).groups("")
        pieces[i] = text + VERDICT_NOTE.get(verdicts.get(i), "") + row_end  # inside a table row
    kinds = ("supported", *VERDICT_NOTE)
    counts = {k: sum(1 for i in pairs if verdicts.get(i) == k) for k in kinds}
    counts["not judged"] = len(pairs) - sum(counts.values())
    return "".join(pieces), "", counts, uncited


def _md(text: str) -> str:
    """One line of plain text: whitespace collapsed, Markdown and HTML marks escaped."""
    return re.sub(r"([<>\[\]!`])", r"\\\1", " ".join(text.split()))


def _source_line(e: dict, label: str) -> str:
    return f"{_md(e.get('title') or '')} {''.join(e['url'].split())}".strip() + f" ({label})"


def _source_list(verified: list[dict]) -> str:
    """One heading per page, then the quote behind each citation number."""
    pages: dict[str, list] = {}
    for n, e in enumerate(verified, 1):
        pages.setdefault("".join(e["url"].split()), []).append((n, e))
    blocks = []
    for entries in pages.values():
        first = entries[0][1]
        head = _source_line(first, f"authority {first['authority']} as rated by the worker")
        blocks.append("\n".join([head, ""] + [f'- [{n}] "{_md(e["quote"])}"' for n, e in entries]))
    return "\n\n".join(blocks)


def run(question: str, config, ledger, out: Path, tier: int = 2, say=print) -> Report:
    if tier not in TIERS:
        raise ResearchError("tier must be 1, 2 or 3")
    out = Path(out)
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError as error:  # for example: --out names an existing file
        raise ResearchError(f"cannot use {out} as the output folder: {error}") from None
    workers, rounds = TIERS[tier]
    session, lead = Session(config, ledger, out), config.build[0]
    say("scoping the question")
    plan, topics = _scope(session, question, workers, lead)
    records, trouble, index = [], [], 0
    for number in range(1, rounds + 1):
        say(f"round {number}: {min(len(topics), workers)} worker(s)")
        items, gaps, errors = _gather(session, question, plan["brief"], topics, workers, index)
        index += workers
        trouble += [f"worker failed: {error}" for error in errors]
        records += check_sources(items, out)
        say(f"  {sum(r['status'] == 'verified' for r in records)} claims verified so far")
        if number == rounds or not gaps:
            trouble += [f"not found: {gap}" for gap in gaps]
            break
        known = "; ".join(r["claim"] for r in records if r["status"] == "verified")[:3000]
        prompt = FOLLOW.format(question=question, known=known, gaps=json.dumps(gaps))
        reply, _ = session.ask("lead", lead, prompt, "read", "continue")
        topics = [{"title": g, "task": g} for g in _list((reply or {}).get("gaps"))
                  if isinstance(g, str) and g]
        if not (reply or {}).get("continue") or not topics:
            break
    verified = [r for r in records if r["status"] == "verified"]
    unchecked = [r for r in records if r["status"] == "unchecked"]
    counts = {k: sum(r["status"] == k for r in records)
              for k in ("verified", "rejected", "unchecked", "malformed")}
    counts["proposed"] = len(records)
    (out / "evidence.json").write_text(json.dumps(
        {"question": question, "date": date.today().isoformat(), "evidence": records},
        indent=2, ensure_ascii=False), encoding="utf-8", errors="replace")
    if not verified:
        reasons = "".join(f"\n  {line}" for line in trouble[:8])
        raise ResearchError(
            f"no claim could be verified ({counts}){reasons}\n  see `greenlatch log --last`"
        )
    say("writing")
    body = _write(session, question, plan["brief"], verified, unchecked, lead)
    say("verifying sentences")
    body, failure, judged, uncited = _judge(session, body, verified, config.review or lead)
    sources = "Each quote below was found on its page by greenlatch.\n\n" + _source_list(verified)
    if unchecked:
        sources += "\n\nNot checked, so not cited:\n\n" + "\n".join(
            "- " + _source_line(e, _md(e["reason"])) for e in unchecked)
    how = [f"- Claims proposed: {counts['proposed']}; verified: {counts['verified']}; "
           f"rejected (quote not in source): {counts['rejected']}; "
           f"unchecked: {counts['unchecked']}; malformed: {counts['malformed']}",
           f"- Sentence check (a model's judgement): {judged or 'not done'}",
           f"- Sentences of prose with no citation: {uncited}",
           f"- Hosts: {', '.join(sorted(session.used))}", f"- Cost: {session.cost()}"]
    how += [f"- {line}" for line in [*trouble, failure] if line]
    checked = "\n".join(how)
    text = f"{body}\n\n## Sources\n\n{sources}\n\n## How this was checked\n\n{checked}\n"
    (out / "report.md").write_text(text, encoding="utf-8", errors="replace")
    return Report(out / "report.md", out / "evidence.json", text, {**counts, **judged})
