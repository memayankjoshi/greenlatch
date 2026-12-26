import http.server
import json
import re
import sys
import threading
import time

import pytest

from greenlatch import research
from greenlatch.gate import Config
from greenlatch.ledger import Ledger
from greenlatch.research import FetchError, ResearchError

FAKE_HOST = r"""
import json, pathlib, re, sys
here = pathlib.Path(__file__).parent
prompt = sys.stdin.buffer.read().decode("utf-8")
data = json.loads((here / "replies.json").read_text(encoding="utf-8"))
role = re.match(r"ROLE: (\w+)", prompt)[1]
if role == "worker":
    key = "worker:" + re.search(r"Your subtopic: (.*)", prompt)[1].strip()
elif role == "lead" and "Which gaps" in prompt:
    key = "follow"
else:
    key = role
safe = re.sub(r"\W", "_", key)
with open(here / f"prompt_{safe}.txt", "a", encoding="utf-8") as log:
    log.write(prompt + "\n=====\n")
reply = data.get(key, "")
if isinstance(reply, list):
    counter = here / f"n_{safe}.txt"
    n = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(n + 1))
    reply = reply[min(n, len(reply) - 1)]
if role == "verifier":
    pairs = json.loads(prompt.split("\n\n")[-1])
    def verdict(s):
        return "unsupported" if "BADWORD" in s else "partial" if "PARTIALWORD" in s else "supported"
    reply = {"verdicts": [{"id": p["id"], "verdict": verdict(p["sentence"])} for p in pairs]}
sys.stdout.buffer.write((reply if isinstance(reply, str) else json.dumps(reply)).encode("utf-8"))
"""

QUOTE1 = "The quick brown fox jumps over the lazy dog"
QUOTE2 = "Section two begins here and ends there."
QUOTE3 = "Gap three is covered by this long sentence."
FILLER = "Padding text so the page looks like a real page. " * 6  # under 200 chars: unchecked
PAGES = {
    "https://x.test/1": ("Page One", f"<html><body><p>{QUOTE1}.</p><p>{FILLER}</p></body></html>"),
    "https://x.test/2": (
        "Page Two", "Section two  begins here, and more\n\ntext, and ends there. " + FILLER,
    ),
    "https://x.test/3": ("Page Three", f"<p>{QUOTE3}</p><p>{FILLER}</p>"),
}


def item(claim, quote, url, authority=1):
    return {"claim": claim, "quote": quote, "url": url, "authority": authority}


def setup(tmp_path, monkeypatch, replies, **config):
    (tmp_path / "fake.py").write_text(FAKE_HOST, encoding="utf-8")
    (tmp_path / "replies.json").write_text(json.dumps(replies), encoding="utf-8")
    cmd = [sys.executable, str(tmp_path / "fake.py")]
    cfg = Config(build=("a", "b"), hosts={"a": cmd, "b": cmd}, **config)

    def fake_fetch(url):
        if url not in PAGES:
            raise FetchError("PDF cannot be checked" if url.endswith(".pdf") else "HTTP 404")
        return PAGES[url][0], research.html_to_text(PAGES[url][1])[1]

    monkeypatch.setattr(research, "fetch", fake_fetch)
    return cfg, Ledger(tmp_path), tmp_path / "out"


PLAN = {"brief": "Cover the fox.", "subtopics": [{"title": "Alpha", "task": "t1"},
                                                  {"title": "Beta", "task": "t2"}],
        "exclusions": []}  # fmt: skip


def test_full_run(tmp_path, monkeypatch):
    replies = {
        "lead": f"Here you go:\n```json\n{json.dumps(PLAN)}\n```\nGood luck.",
        "worker:Alpha": {"evidence": [
            item("Fox jumps", QUOTE1.upper(), "https://x.test/1"),
            item("Invented", "A sentence that does not appear on the page at all", "https://x.test/1"),
            item("Short", "too short", "https://x.test/1"),
            item("Paper", "A quote from a paper that is long enough", "https://x.test/p.pdf"),
            5,
        ], "gaps": ["gap1"]},
        "worker:Beta": {"evidence": [
            item("Two", "Section two begins here ... and ends there.", "https://x.test/2", 2)],
            "gaps": []},
        "follow": {"continue": True, "gaps": ["gap1"]},
        "worker:gap1": {"evidence": [item("Three", QUOTE3, "https://x.test/3", 3)], "gaps": []},
        "writer": ["Draft cites a ghost [9]. Fox [1].",
                   "Fox jumps [1]. Two is BADWORD [2]. Three PARTIALWORD [3]. Plain line."],
        "verifier": "",
    }
    cfg, ledger, out = setup(tmp_path, monkeypatch, replies)
    messages = []
    report = research.run("What does the fox do?", cfg, ledger, out, tier=2, say=messages.append)
    text = (out / "report.md").read_text(encoding="utf-8")
    assert "Fox jumps [1]." in text and "[9]" not in text
    assert "Two is BADWORD [2]. (not supported by the cited source)" in text
    assert "PARTIALWORD [3]. (partly supported)" in text
    assert "Plain line." in text and "Plain line. (" not in text
    assert "## Sources" in text and "Page One https://x.test/1 (authority 1 as rated" in text
    assert "Not checked, so not cited:" in text and "(PDF cannot be checked)" in text
    assert "verified: 3; rejected (quote not in source): 2; unchecked: 1; malformed: 1" in text
    assert re.search(r'^- \[1\] ".*brown fox', text, re.M | re.I)
    assert "Sentence check (a model's judgement)" in text
    assert "Sentences of prose with no citation: 1" in text
    assert "Cost: not reported" in text and "Hosts: a, b" in text
    assert report.counts["verified"] == 3 and report.path == out / "report.md"
    records = json.loads((out / "evidence.json").read_text(encoding="utf-8"))["evidence"]
    statuses = sorted(r["status"] for r in records)
    assert statuses == ["malformed", "rejected", "rejected", "unchecked"] + ["verified"] * 3
    assert len(list((out / "sources").glob("*.md"))) == 3
    heads = [p.read_text(encoding="utf-8") for p in (out / "sources").glob("*.md")]
    assert any(h.startswith("url: https://x.test/1\nfetched: 20") for h in heads)
    writer_prompt = (tmp_path / "prompt_writer.txt").read_text(encoding="utf-8")
    assert "Invented" not in writer_prompt and "does not appear" not in writer_prompt
    assert "[3] claim: Three" in writer_prompt and "Today is " in writer_prompt
    assert {e["data"]["role"] for e in ledger.events("host_run")} >= {"lead", "writer", "verifier"}
    assert ledger.verify() is None and messages


def test_bad_citation_is_stripped_after_one_rewrite(tmp_path, monkeypatch):
    replies = {"lead": PLAN, "worker:Alpha": {"evidence": [item("F", QUOTE1, "https://x.test/1")]},
               "writer": "Ghost [7]. Real [1, 8].", "verifier": ""}
    cfg, ledger, out = setup(tmp_path, monkeypatch, replies)
    research.run("q", cfg, ledger, out, tier=1, say=lambda m: None)
    text = (out / "report.md").read_text(encoding="utf-8")
    assert "Ghost . Real [1]." in text
    assert (tmp_path / "n_writer.txt").exists() is False  # a plain string reply, no counter
    assert (tmp_path / "prompt_writer.txt").read_text(encoding="utf-8").count("=====") == 2


def test_nothing_verified_is_an_error(tmp_path, monkeypatch):
    replies = {"lead": PLAN, "worker:Alpha": {"evidence": [
        item("Fake", "This sentence is nowhere on the page.", "https://x.test/1")]}}
    cfg, ledger, out = setup(tmp_path, monkeypatch, replies)
    with pytest.raises(ResearchError, match="no claim could be verified"):
        research.run("q", cfg, ledger, out, tier=1, say=lambda m: None)
    assert not (out / "report.md").exists()


def test_verifier_failure_is_stated(tmp_path, monkeypatch):
    replies = {"lead": PLAN, "worker:Alpha": {"evidence": [item("F", QUOTE1, "https://x.test/1")]},
               "writer": "Fox [1].", "verifier": "I refuse to produce JSON"}
    cfg, ledger, out = setup(tmp_path, monkeypatch, replies)
    # the fake verifier branch always answers JSON, so break it via an unusable reply key
    (tmp_path / "fake.py").write_text(FAKE_HOST.replace('if role == "verifier":', "if False:"),
                                      encoding="utf-8")
    research.run("q", cfg, ledger, out, tier=1, say=lambda m: None)
    assert "The verifier failed" in (out / "report.md").read_text(encoding="utf-8")


def test_unusable_plan(tmp_path, monkeypatch):
    cfg, ledger, out = setup(tmp_path, monkeypatch, {"lead": "no json at all"})
    with pytest.raises(ResearchError, match="no usable plan"):
        research.run("q", cfg, ledger, out, tier=1, say=lambda m: None)


# ---------------------------------------------------------------- pieces

@pytest.mark.parametrize("quote, found", [
    ("the QUICK   brown fox jumps", True),
    ("it\u2019s a \u201csmart\u201d quote \u2013 really", True),
    ("softhyphenated wording here", True),
    ("The quick brown fox ... over the lazy dog", True),
    ("The quick brown fox \u2026 over the lazy dog", True),
    ("over the lazy dog ... The quick brown fox", False),
    ("The quick brown fox jumps over the lazy cat", False),
    ("quick brown", False),
    ("a ... b ... c", False),
])  # fmt: skip
def test_quote_matching(quote, found):
    text = ("The quick brown fox jumps over the lazy dog. It's a \"smart\" quote - really. "
            "Soft\u00adhyphenated wording\nhere.")
    assert research.quote_in(quote, text) is found


def test_numbers_in_mathml_pages_can_be_quoted():
    page = ("<p>lowering the cheating rate from <math><semantics><mn>54%</mn>"
            "<annotation encoding='application/x-tex'>54\\%</annotation></semantics></math> to "
            "<math><mn>9%</mn><annotation>9\\%</annotation></math> by submitting "
            "<code>flag_<wbr>for_human</code>.</p>")
    text = research.html_to_text(page)[1]
    assert research.quote_in("lowering the cheating rate from 54% to 9% by submitting", text)
    assert research.quote_in("to 9% by submitting `flag_for_human`,", text)
    assert not research.quote_in("lowering the cheating rate from 5", text)
    assert not research.quote_in("lowering the cheating rate from 45% to 9%", text)


def test_extract_json():
    assert research.extract_json('prose {"a": {"b": 1}} more {"c": 2}', "c") == {"c": 2}
    assert research.extract_json('```json\n{"a": [1, 2]}\n```', "a") == {"a": [1, 2]}
    assert research.extract_json('{broken} {"ok": true}', "ok") == {"ok": True}
    with pytest.raises(ValueError):
        research.extract_json("[1, 2] nothing", "ok")


def test_html_to_text():
    title, text = research.html_to_text(
        "<html><head><title>T &amp; U</title></head><body><nav>menu</nav><script>var x=1;</script>"
        "<style>p{}</style><p>Caf&eacute; &lt;ok&gt;</p><p>two</p></body></html>")
    assert title == "T & U" and "menu" not in text and "var x" not in text
    assert "Caf\u00e9 <ok>" in text and "\ntwo" in text


def test_arxiv_pdf_is_read_through_abs_and_html(monkeypatch):
    seen = []

    def fake(url):
        seen.append(url)
        if url.endswith("/html/2301.00001v2"):
            raise FetchError("HTTP 404")
        return "Abstract", "abstract text"

    monkeypatch.setattr(research, "fetch", fake)
    assert research.fetch_source("https://arxiv.org/pdf/2301.00001v2.pdf")[1] == "abstract text"
    assert seen == ["https://arxiv.org/abs/2301.00001v2", "https://arxiv.org/html/2301.00001v2"]


# ---------------------------------------------------------------- fetch and address check

@pytest.mark.parametrize("host", ["127.0.0.1", "10.1.2.3", "192.168.0.9", "169.254.169.254",
                                  "::1", "100.64.0.1", "fd00::1", "0.0.0.0", "::ffff:127.0.0.1"])
def test_private_addresses_refused(host):
    with pytest.raises(FetchError, match="non-public"):
        research.check_address(host)


def test_public_address_allowed():
    assert research.check_address("93.184.216.34") == ["93.184.216.34"]


class Handler(http.server.BaseHTTPRequestHandler):
    agents: list = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        Handler.agents.append(self.headers.get("User-Agent"))
        body, kind, status, extra = b"", "text/html", 200, {}
        if self.path == "/page":
            kind = "text/html; charset=iso-8859-1"
            html = "<title>Caf\u00e9</title><nav>skip</nav><p>Caf\u00e9 au lait</p>"
            body = html.encode("latin-1")
        elif self.path == "/caf%C3%A9":
            body = ("<p>" + "caf\u00e9 " * 40 + "</p>").encode()
        elif self.path == "/slow":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "1000")
            self.end_headers()
            try:
                for _ in range(30):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.3)
            except OSError:
                pass
            return
        elif self.path == "/big":
            body = b"x" * (research.MAX_BYTES + 1000)
        elif self.path == "/pdf":
            kind, body = "application/pdf", b"%PDF-1.4"
        elif self.path == "/private":
            status, extra = 302, {"Location": "http://10.0.0.1/secret"}
        elif self.path == "/hop":
            status, extra = 302, {"Location": "/page"}
        else:
            status = 404
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def server(monkeypatch):
    real = research.check_address
    monkeypatch.setattr(research, "check_address",
                        lambda host: [host] if host == "127.0.0.1" else real(host))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()


def test_fetch_page_and_redirect(server):
    title, text = research.fetch(server + "/hop")
    assert title == "Caf\u00e9" and "Caf\u00e9 au lait" in text and "skip" not in text
    assert Handler.agents[-1] == "greenlatch-research"


def test_fetch_refusals(server):
    for path, reason in (("/private", "non-public"), ("/pdf", "PDF"), ("/missing", "HTTP 404")):
        with pytest.raises(FetchError, match=reason):
            research.fetch(server + path)
    with pytest.raises(FetchError, match="only http"):
        research.fetch("file:///etc/passwd")
    with pytest.raises(FetchError, match="non-public"):
        research.fetch("http://[::1]/")


def test_fetch_caps_size(server):
    assert len(research.fetch(server + "/big")[1]) == research.MAX_BYTES


# ---------------------------------------------------------------- regressions

def page_of(text, title="T"):
    return lambda url: (title, text)


@pytest.mark.parametrize("quote, text, found", [
    ("4% of all answers were wrong", "In 54% of all answers were wrong", False),
    ("4% of all answers were wrong", "In 4.4% of all answers were wrong", False),
    ("4% of all answers were wrong", "In 4% of all answers were wrong", True),
    ("sales rose to 5 in total", "sales rose to 5.7 in total", False),
    ("the whole share rose to 5", "the whole share rose to 5.7 percent", False),
    ("the whole share rose to 5", "the whole share rose to 54", False),
    ("the whole share rose to 5", "the whole share rose to 5. In 2024 it fell", True),
    ("the whole share rose to 5. In 2024", "the whole share rose to 5. In 2024 it fell", True),
    ("The quick brown fox ... lazy dog", "The quick brown fox jumps over the lazy dog", False),
    ("The quick brown fox ... over the lazy dog", "The quick brown fox jumps over the lazy dog",
     True),
])  # fmt: skip
def test_numbers_and_fragments(quote, text, found):
    assert research.quote_in(quote, text) is found


def test_bad_urls_and_pages_become_unchecked(tmp_path, monkeypatch):
    def broken(url):
        raise RuntimeError("boom")

    urls = ["http://[bad", "http://x.test:99999/", "ftp://x.test/f", "http://x.test/ok"]
    items = [item("c", "A quote that is long enough here", u) for u in urls]
    monkeypatch.setattr(research, "fetch", broken)
    records = research.check_sources(items, tmp_path)
    assert [r["status"] for r in records] == ["unchecked"] * 4
    assert "RuntimeError" in records[3]["reason"]
    monkeypatch.undo()
    records = research.check_sources(items[:3], tmp_path)  # the real fetch rejects them itself
    assert [r["status"] for r in records] == ["unchecked"] * 3
    assert "bad URL" in records[0]["reason"] and "bad URL" in records[1]["reason"]


def test_non_ascii_path(server):
    assert "caf\u00e9" in research.fetch(server + "/caf\u00e9")[1]


@pytest.mark.parametrize("label", ["base64", "rot13", "utf-7", "nonsense"])
def test_bogus_charsets_fall_back_to_utf8(label):
    assert research._charset(f"text/html; charset={label}", b"") == "utf-8"
    assert research._charset("text/html; charset=latin-1", b"") == "iso8859-1"
    assert research._charset("text/html", b"<meta charset=base64>") == "utf-8"


def test_surrogates_do_not_crash(tmp_path, monkeypatch):
    text = "x " * 200 + "The very quote we want to check " + "\ud800"
    monkeypatch.setattr(research, "fetch", page_of(text))
    monkeypatch.setattr(research, "fetch_source", page_of(text))
    records = research.check_sources([item("c\ud800", "The very quote we want to check", "http://a/b")],
                                     tmp_path)
    assert records[0]["status"] == "verified"
    assert research.extract_json('{"a": "\\ud800x"}', "a") == {"a": "?x"}


class Stub:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def ask(self, role, spec, prompt, mode, key):
        self.prompts.append(prompt)
        return self.reply, ""


VERIFIED = [{"quote": "a quote that is long enough"}]


@pytest.mark.parametrize("reply", [
    {"verdicts": None}, {"verdicts": 5}, {"verdicts": [5, None, {"id": [1], "verdict": [1]}]},
    {"verdicts": [{"id": 0, "verdict": {"a": 1}}]},
])
def test_odd_verdicts(reply):
    text, failure, counts, _ = research._judge(Stub(reply), "Cats bark [1].", VERIFIED, "x")
    assert text == "Cats bark [1]." and not failure and counts["not judged"] == 1


def test_odd_plans_and_evidence(tmp_path, monkeypatch):
    cfg, ledger, out = setup(tmp_path, monkeypatch, {"lead": {"brief": "b", "subtopics": 5}})
    with pytest.raises(ResearchError, match="no usable plan"):
        research.run("q", cfg, ledger, out, tier=1, say=lambda m: None)
    replies = {"lead": PLAN, "worker:Alpha": {"evidence": [item("F", QUOTE1, "https://x.test/1")],
                                              "gaps": None},
               "writer": "Fox [1].", "verifier": ""}
    cfg, ledger, out = setup(tmp_path, monkeypatch, replies)
    assert research.run("q", cfg, ledger, out, tier=1, say=lambda m: None).counts["verified"] == 1
    assert research.check_sources([None, 5, {"claim": ["x"]}], tmp_path)[0]["status"] == "malformed"


def test_leading_citation_belongs_to_previous_sentence():
    stub = Stub({"verdicts": [{"id": 0, "verdict": "unsupported"}]})
    text, _, counts, uncited = research._judge(stub, "Cats bark. [1] Dogs meow.", VERIFIED, "x")
    assert text == "Cats bark. [1] (not supported by the cited source) Dogs meow."
    assert '"sentence": "Cats bark. [1]"' in stub.prompts[0] and uncited == 1
    assert counts["unsupported"] == 1


def test_markdown_is_escaped_in_sources():
    line = research._source_line({"title": "Hi [x](y)!\n# H <b>`c`", "url": "http://a b\nc"}, "ok")
    assert line == r"Hi \[x\](y)\! # H \<b\>\`c\` http://abc (ok)"


def test_trickling_server_hits_the_deadline(server, monkeypatch):
    monkeypatch.setattr(research, "FETCH_SECONDS", 1)
    started = time.monotonic()
    with pytest.raises(FetchError, match="too slow|timed out"):
        research.fetch(server + "/slow")
    assert time.monotonic() - started < 4


def test_output_path_is_a_file(tmp_path, monkeypatch):
    cfg, ledger, _ = setup(tmp_path, monkeypatch, {})
    (tmp_path / "taken").write_text("x", encoding="utf-8")
    with pytest.raises(ResearchError, match="cannot use"):
        research.run("q", cfg, ledger, tmp_path / "taken", say=lambda m: None)


def test_page_without_text_is_unchecked_not_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(research, "fetch", page_of("<app-root></app-root>"))
    records = research.check_sources([item("c", "A quote that is long enough here", "http://a/b")],
                                     tmp_path)
    assert records[0]["status"] == "unchecked" and "JavaScript" in records[0]["reason"]


def test_sources_are_grouped_by_page_with_their_quotes():
    page = {"title": "P", "url": "https://x.test/1", "authority": 1}
    other = {"title": "Q", "url": "https://x.test/2", "authority": 2, "quote": "other"}
    listed = research._source_list(
        [{**page, "quote": "first"}, other, {**page, "quote": "a <b> second"}]
    )
    assert listed.count("https://x.test/1") == 1
    assert '- [1] "first"\n- [3] "a \\<b\\> second"' in listed


def test_verdict_stays_inside_a_table_row():
    text = "| model | 54% | [1] |\n| other | 1 | none |"
    reply = {"verdicts": [{"id": 0, "verdict": "unsupported"}]}
    judged = research._judge(Stub(reply), text, VERIFIED, "x")[0]
    assert judged.splitlines()[0] == "| model | 54% | [1] (not supported by the cited source) |"


def test_elided_quote_parts_must_be_close_together():
    near = "The new drug did not lower blood pressure. " + "Filler words go here. " * 3
    far = "Filler words go here. " * 60
    page = near + far + "Regular exercise was shown to lower blood pressure in adults."
    assert research.quote_in("the new drug did not ... lower blood pressure.", page)
    assert not research.quote_in("the new drug did not ... lower blood pressure in adults", page)
    close = "The new drug did not help, " + "x " * 20 + "but exercise did lower blood pressure."
    assert research.quote_in("the new drug did not ... exercise did lower blood pressure.", close)
