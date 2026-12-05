from bebbi_deep_research.services.report import (
    build_sources,
    owui_source_events,
    sanitize_markdown,
    split_report,
    ui_markdown,
)

FOCUS = """# Stadtklima

Der Grosse Rat hat ein Konzept verlangt [1]. Die Regierung antwortete im Mai [2][3].

## Quellen

[1] Motion Meier betreffend Stadtklima. https://grosserrat.bs.ch/geschaefte/23.5001 (Stand 2023-05-01; abgerufen am 2026-10-09)
[2] Klimabericht 2024. keine öffentliche URL (abgerufen am 2026-10-09)
[3] Statistik: Wohnen. https://www.statistik.bs.ch/wohnen (abgerufen am 2026-10-09)
"""
FOCUS_LEDGER = {
    "sources": [
        {"id": "S1", "url": "https://grosserrat.bs.ch/geschaefte/23.5001", "title": "x", "kind": "mcp:grossrat"},
        {"id": "S2", "url": "", "title": "Klimabericht 2024", "kind": "mcp:statistik"},
    ],
    "trail": [],
}


def test_split_report():
    body, heading, lines = split_report(FOCUS)
    assert body.endswith("im Mai [2][3].") and heading == "Quellen" and len(lines) == 3
    assert split_report("kein Verzeichnis") == ("kein Verzeichnis", "", [])


def test_sources_from_focus_report_and_ledger():
    s1, s2, s3 = build_sources(FOCUS, FOCUS_LEDGER)
    assert (s1["n"], s1["title"], s1["stand"], s1["fetched"], s1["kind"]) == (
        1,
        "Motion Meier betreffend Stadtklima",
        "2023-05-01",
        "2026-10-09",
        "mcp:grossrat",
    )
    assert s1["excerpt"] == "Der Grosse Rat hat ein Konzept verlangt." and s1["excerpt_kind"] == "claim"
    assert s2["url"] == "" and s2["kind"] == "mcp:statistik" and s2["excerpt"] == "Die Regierung antwortete im Mai."
    assert s3["kind"] == "web" and s3["stand"] == ""


def test_sources_from_pipeline_report_prefer_the_verbatim_quote():
    report = "# T\n\nText [1].\n\n## Quellen\n\n[1] Titel mit Punkt. Abs. 2: https://a.ch/x (Stand 2020; abgerufen am 2026-10-09)\n"
    ledger = {
        "cards": [
            {
                "url": "https://a.ch/x",
                "title": "t",
                "quote": "  Wörtliche   Stelle aus der Quelle. " * 3,
                "finding": "f",
                "source_kind": "mcp:opencaselaw",
            }
        ]
    }
    (s,) = build_sources(report, ledger)
    assert s["title"] == "Titel mit Punkt. Abs. 2" and s["excerpt_kind"] == "quote" and s["kind"] == "mcp:opencaselaw"
    assert "  " not in s["excerpt"] and len(s["excerpt"]) <= 400


def test_english_report():
    report = "# T\n\nText [1].\n\n## Sources\n\n[1] Title. https://a.org (dated 2021-01-01; accessed 2026-10-09)\n"
    (s,) = build_sources(report)
    assert (s["stand"], s["fetched"]) == ("2021-01-01", "2026-10-09")
    assert "1. Title. https://a.org (dated 2021-01-01; accessed 2026-10-09)" in ui_markdown(report, [s])


def test_unparsable_or_gapped_list_gives_no_sources():
    assert build_sources("Text\n\n## Quellen\n\n[1] kaputt") == []
    assert build_sources("Text\n\n## Quellen\n\n[2] Nur. https://a.ch (abgerufen am 2026-10-09)") == []
    assert build_sources("") == []


def test_ui_markdown_list_and_stray_brackets():
    report = FOCUS.replace("im Mai", "im Mai (siehe [2024] und [7])")
    out = ui_markdown(report, build_sources(report))
    body, _, tail = out.partition("## Quellen")
    assert "[1]" in body and "[2][3]" in body and "\\[2024\\]" in body and "\\[7\\]" in body
    assert "​" not in out
    assert (
        tail.strip()
        .splitlines()[0]
        .startswith(
            "1. Motion Meier betreffend Stadtklima. https://grosserrat.bs.ch/geschaefte/23.5001 (Stand 2023-05-01; abgerufen am"
        )
    )
    assert "2. Klimabericht 2024. keine öffentliche URL (abgerufen am 2026-10-09)" in tail
    assert not any(
        ln.startswith("[") for ln in tail.splitlines()
    )  # no line may start with [n]: it would become a badge
    assert ui_markdown(report, []) == report


def test_source_events_are_ordered_and_unique():
    sources = build_sources(FOCUS, FOCUS_LEDGER)
    sources.append({**sources[0], "n": 4})  # same URL and title again
    events = owui_source_events(sources)
    assert [e["type"] for e in events] == ["source"] * 4
    ids = [e["data"]["metadata"][0]["source"] for e in events]
    names = [e["data"]["metadata"][0]["name"] for e in events]
    assert ids[:3] == ["https://grosserrat.bs.ch/geschaefte/23.5001", "quelle-2", "https://www.statistik.bs.ch/wohnen"]
    assert len(set(ids)) == len(set(names)) == 4  # Open WebUI groups by these: duplicates would shift [n]
    d = events[0]["data"]
    assert d["source"] == {
        "name": "Motion Meier betreffend Stadtklima",
        "url": "https://grosserrat.bs.ch/geschaefte/23.5001",
    }
    assert (
        "Stand: 2023-05-01" in d["document"][0]
        and "abgerufen am 2026-10-09" in d["document"][0]
        and "> Der Grosse Rat" in d["document"][0]
    )
    assert "url" not in events[1]["data"]["source"]


def test_ui_markdown_strips_images_html_and_foreign_links():
    report = FOCUS.replace(
        "verlangt [1].",
        "verlangt [1] ![x](https://evil.example/p?q=1) <img src=x onerror=y> <b>fett</b> "
        "[Quelle](https://grosserrat.bs.ch/geschaefte/23.5001) [Phish](https://evil.example/login) "
        "[JS](javascript:alert(1)) <https://evil.example/a>.",
    )
    out = ui_markdown(report, build_sources(report, FOCUS_LEDGER))
    assert (
        "![" not in out
        and "evil.example" not in out
        and "<img" not in out
        and "<b>" not in out
        and "javascript" not in out
    )
    assert "[Quelle](https://grosserrat.bs.ch/geschaefte/23.5001)" in out  # registered source URL stays a link
    assert "Phish" in out and "fett" in out and "[1]" in out
    assert "evil.example" not in ui_markdown("Text ![](https://evil.example/x.png) [a](https://evil.example)", [])


def test_source_titles_are_sanitised():
    report = "# T\n\nText [1].\n\n## Quellen\n\n[1] Titel ![](https://evil.example/i.png) <script>x</script>\x1b[link](https://evil.example). https://a.ch/x (abgerufen am 2026-10-09)\n"
    (s,) = build_sources(report)
    assert (
        "evil" not in s["title"]
        and "<" not in s["title"]
        and "\x1b" not in s["title"]
        and s["title"].startswith("Titel")
    )


def test_nested_or_escaped_brackets_do_not_render_as_image_or_foreign_link():
    """Review D2: `![a[b]c](url)` passed the regexes and rendered as an image that loads when the chat opens."""
    import markdown_it

    def tokens(toks):
        for t in toks:
            yield t
            yield from tokens(t.children or [])

    ok = "https://grosserrat.bs.ch/geschaefte/23.5001"
    for text in (
        "![a[b]c](https://evil.example/x?d=SECRET)",
        r"![a\]b](https://evil.example/x?d=SECRET)",
        "[a[b]c](https://evil.example/p)",
        r"\\![x](https://evil.example/y)",
        f"[a[b]c]({ok}.evil.example)",
    ):
        out = sanitize_markdown(text, {ok})
        for t in tokens(markdown_it.MarkdownIt("commonmark").parse(out)):
            assert t.type != "image", (text, out)
            assert t.type != "link_open" or t.attrs.get("href") == ok, (text, out)
    assert sanitize_markdown(f"Siehe [1] und [Quelle]({ok}).", {ok}) == f"Siehe [1] und [Quelle]({ok})."


def test_source_dates_that_are_no_dates_are_dropped():
    """A page's meta date reaches the chat as "Stand"; markup in it must not render (e.g. a remote image)."""
    report = (
        "# T\n\nA [1]. B [2].\n\n## Quellen\n\n"
        "[1] A. https://a.ch/x (Stand ![](https://evil.example/p.png); abgerufen am [x](https://evil.example))\n"
        "[2] B. https://b.ch/y (Stand 1. Juni 2024; abgerufen am 2026-10-09)\n"
    )
    a, b = build_sources(report)
    assert (a["stand"], a["fetched"]) == ("", "") and "evil" not in ui_markdown(report, [a, b])
    assert (b["stand"], b["fetched"]) == ("1. Juni 2024", "2026-10-09")
