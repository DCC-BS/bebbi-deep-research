# Personal data in Deep Research

A Deep Research job sends things out of the canton's network: search queries to Serper (`RA_SEARCH_URL`), page URLs
to Firecrawl (the pages come from the internet) and tool arguments to MCP servers (opencaselaw, data-bs, grossrat). The
user's uploaded files and knowledge bases reach the model's prompts, and the model writes those queries. Jobs run at
night with no one watching, so no tool call can be approved by hand (the Open WebUI hook in kdkp-open-web-ui asks the
user in a dialog; Deep Research cannot). Every check is therefore either automatic or happens on the daytime card
before the job is queued.

There is no pseudonymisation inside the pipeline. Users pseudonymise files themselves with Anony-Mate and say so on the
card. The GLiNER gate at the egress points is the backstop for every job.

```mermaid
flowchart TD
    U[Deep Research card] --> F{Uploaded files?}
    F -->|yes| Q{Personendaten?}
    Q -->|Nein / pseudonymisiert| P[GLiNER pre-check of files]
    P -->|nothing found| W[Web + MCP allowed]
    P -->|found| C{Show findings: continue with web?}
    C -->|yes| W
    C -->|no| O[Documents only]
    Q -->|Ja / nicht pseudonymisieren| O
    F -->|no| K
    W --> K{Knowledge bases attached?}
    K -->|not declared| X[Not usable in Deep Research]
    K -->|declared with PII| O
    K -->|declared without PII / none| R[Queue night job]
    O --> R
    R --> G[GLiNER gate on every search, fetch URL, MCP call]
    G -->|no PII| S[Send]
    G -->|PII or GLiNER down| B[Block, tell model, count in report]
```

"Documents only" is the existing own-sources mode `only`: the engines drop the web and MCP tools
(`engine/focus.py` `_tool_specs`), the pipeline engine researches only the own sources (`engine/pipeline.py`), and the
plan skips its discovery search (`engine/chat.py` `plan`). The service applies it whatever the preset says when the
decision has `own_only` (`ResearchService._preset`, `ResearchAgent.run(own_only=True)`).

## 1. Uploaded files: the card question (pipe)

When the chat has uploaded files, the card of the model "Deep Research" (`Pipe._choose`) asks after the files
question:

> **Enthalten die hochgeladenen Dateien Personendaten?**
> - Ja / möchte nicht pseudonymisieren: documents only (`POST /options/resolve` with `own: only`)
> - Nein, keine Personendaten: web and MCP allowed (pre-check below)
> - Mit Anony-Mate pseudonymisiert und geprüft: web and MCP allowed (pre-check below); the link comes from the valve
>   `ANONYMATE_URL` (empty: no link)

Open WebUI's card marks the first option of every question "Empfohlen" (no way to turn it off), so the protective
answer comes first: the card never suggests that the files hold no personal data.

The answer covers uploaded files only. Knowledge bases follow their governance declaration (section 2).

## 2. Knowledge bases: the governance declaration (pipe)

The governance manager of kdkp-open-web-ui keeps one declaration per knowledge base in Open WebUI's database (table
`bebbi_bot_gov_declaration`, kdkp-open-web-ui `docs/governance.md`), among others whether it holds personal data. The
pipe runs inside Open WebUI and reads it (`_owui_declaration`): with the governance package's `store.knowledge` when
it is importable, else with SQL on Open WebUI's database session. The rule (`govern_knowledge`) applies to knowledge
bases attached to the chat and to the model:

| Declaration | Deep Research |
|---|---|
| none | not usable: dropped, the plan says "Wissensspeicher «X» ist nicht deklariert und kann in Deep Research nicht verwendet werden. Wer den Wissensspeicher verwaltet, muss ihn zuerst im Bebbi Bot Governance Manager (<Open WebUI>/bebbi-bot/governance) deklarieren." |
| personal data: yes | usable, the job runs documents only |
| personal data: no | normal |
| table missing (governance off) or unreadable | valve `GOVERNANCE_OFF`: `only` (default: usable, documents only), `allow` (normal), `refuse` (not usable) |

Under `only` the plan's reason says the declaration cannot be checked and points to the Governance Manager (the base
URL from the valve `PUBLIC_URL` or Open WebUI's `WEBUI_URL`, plus `/bebbi-bot/governance`). The default `only` is the
safe side: without governance nobody has said the knowledge base is free of personal data,
so nothing derived from it should leave the network. The rule is checked again at the plan and at the submit, so an
edited state marker cannot switch it off.

## 3. Pre-check of uploaded files (pipe and service)

After "Nein" or "pseudonymisiert" (and for preset models, which have no card question) the pipe sends the uploaded
file texts to `POST /privacy/check`; the service runs GLiNER once per file for `person`, `ahv-nummer`, `iban` and
`e-mail-adresse` (`services/privacy.py` `precheck`):

- The text is `file.data["content"]` as it is: for PDF and Word the Markdown Docling produced at upload, for plain
  text files the raw text. It is the text the model sees, tables included.
- The whole text goes to GLiNER, which chunks it. Up to 20,000 characters in one `POST /extract_entities`; longer files
  go through dcc-gliner-api's task API (`/extract_entities/async/upload` with the request as a gzipped file part,
  `/task/{id}`, `/resource/{id}`), as anony-mate's `RedactService` does, so no proxy cuts off a long scan.
- Anony-Mate placeholders (`[person:1]`, `[e-mail-adresse:2]`) are not findings, nor is anything GLiNER tags inside
  one (it tags the "1" of `[ahv-nummer:1]` now and then).
- Findings are shown on the card before anything is queued: "In Datei «a.pdf» erkannt: Person «Hans Muster». Trotzdem
  mit Websuche und Fachdatenbanken recherchieren?" with **Nur in den Dokumenten recherchieren** (first) and **Mit
  Websuche weiter**. A failed check ("konnten nicht auf Personendaten geprüft werden") asks the same. No answer: no
  research. Without a card (preset model without a browser session) findings or a failed check mean documents only.
- Not run when nothing would leave the service anyway (documents-only selection or preset).

## 4. The egress gate (service, every job)

`engine/pii.py` `PiiGate` checks every outgoing value at the three points all egress passes:

| Choke point | Checked value |
|---|---|
| `Tools.search` (also the plan's discovery search in `ChatTurns.plan`) | the query |
| `Tools.fetch_meta` (and `Tools.fetch`) | the URL, percent-decoded with separators as spaces (`/team/hans-muster` reads "hans muster") |
| `MCPClient.call` | every string value in the arguments, nested ones included |

The request is the Open WebUI hook's (kdkp-open-web-ui `pii_tool_approval.py`, `DEFAULT_TYPES` and `findings_from`):
all seven labels in one request, anony-mate's long description for `person` only and short ones for the rest
(measured 13 of 13 against 8 of 13 with all-long descriptions), threshold 0.5.

On a finding nothing is sent. The caller gets `PiiBlocked`, whose text the model sees in place of the tool result
("blocked: not sent - contains personal data (Person). Rephrase without names or other personal data."); the pipeline
engine logs `pii_blocked` in the evidence trail and goes on with the other queries. GLiNER unreachable, erroneous or
not configured: blocked as well (`RA_PII_FAIL_CLOSED=true`). A value checked once is not sent to GLiNER again within the
job. `RA_PII_TRUSTED_MCP` lists MCP servers whose arguments go unchecked (the canton's own servers, e.g.
`grossrat,data-bs`); default: all are checked. Found texts are never logged.

## 5. Visibility and audit

- The report ends with what was not sent: "*Datenschutz: 3 Suchanfragen wurden wegen Personendaten nicht gesendet.*" and a list of the declined queries, URLs and database calls (each once, at most 30, with the labels found; they come from the user's own documents and the report reaches only that user),
  and separately what was not sent because the check was down. `GET /jobs/{id}` has the counts in
  `stats.pii_blocked` and `stats.pii_unchecked`; Prometheus has `research_pii_blocked_total{kind,reason}` and
  `research_pii_check_errors_total{kind}`; the `research.done` usage event has `pii_blocked` and `own_only`.
- The plan says, when documents are attached, that outgoing searches, page fetches and database queries are checked
  for personal data, or that the research uses the documents only and why ("Grund: ..."; a knowledge base without a
  readable declaration is named as such, not as holding personal data). Documents only also replaces the selection
  line of the plan and the Word file with "Quellen: nur eigene Dokumente".
- The decision is stored with the draft and the job (column `privacy`, JSON: answer, files, pre-check status and
  findings, the user's choice after findings, each knowledge base's declaration, `own_only`, reason, time of the
  answer; who: the row's `user_id`) and logged as `privacy decision (plan)` / `privacy decision (job)` with the labels
  found but not the found texts. A submit can add `own_only` but never remove it from the draft's decision.

## Configuration

Service: `RA_PII_*` in [operations.md](operations.md#personal-data). Pipe valves: `ANONYMATE_URL`, `GOVERNANCE_OFF`
([integration.md](integration.md#valves)). For a local stack without GLiNER set `RA_PII_ENABLED=false`, or run
dcc-gliner-api (`ghcr.io/dcc-bs/dcc-gliner-api`, port 8000, needs a GPU) and point `RA_PII_GLINER_URL` at it.
