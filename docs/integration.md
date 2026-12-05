# Integration into Open WebUI

Target: `ghcr.io/fd-itbs/open-webui` v0.12.4 (fork of Open WebUI v0.12.4; verified on v0.12.3 and v0.11.4 before), Kubernetes, GitOps. The integration uses
only extension points: two functions (the pipe and the Word download action), model entries, one API key, and one delivery route that the image adds (section 3).

```mermaid
flowchart LR
    owui["Open WebUI"] -- "pipe, valves" --> svc["bebbi-deep-research service"]
    svc --> deps["Postgres · vLLM · Serper · Firecrawl · MCP"]
    svc -- "POST /api/v1/dcc/deep-research/deliver<br/>shared secret: report and sources delivery" --> owui
```

## 1. Deploy the service

Helm chart `deploy/helm/bebbi-deep-research` (see [operations.md](operations.md) for every setting). Create the Secret
`bebbi-deep-research` first (SealedSecret / External Secrets), keys:

| Key | Content |
|---|---|
| `RA_TOKEN` | random string, shared with the pipe valve `SERVICE_TOKEN` |
| `HMAC_SECRET` | random string (`openssl rand 32 \| base64`), pseudonymises user ids in usage events |
| `RA_DATABASE_URL` | `postgresql://user:password@host:5432/db` (tables are created on start, `create table if not exists`) |
| `RA_SEARCH_KEY` | Serper API key |
| `RA_FIRECRAWL_KEY`, `RA_LLM_API_KEY`, `RA_LLM_EMBED_API_KEY` | only if the endpoints need keys |
| `OWUI_API_KEY` | API key of the Open WebUI service account (step 3) |

Check: `kubectl port-forward svc/bebbi-deep-research 8088` then `curl localhost:8088/health/readiness` returns
`{"status":"ready",...}` (database reachable) and `curl localhost:8088/health/dependencies` names an unreachable LLM
endpoint or Open WebUI. Missing or invalid configuration stops
the pod at start with the variable named in the log (varlock and the service's own check).

## 2. Install the pipe and set the valves

Open WebUI imports a function as Python source. The source is `pipe/deep_research.py` (needs only `httpx` and
`pydantic`, both in the Open WebUI image). The function id is `bebbi_deep_research`; the models appear as
`bebbi_deep_research.<preset>` (the pipe takes the preset from the part after the last dot).

**Seeder (GitOps).** `deploy/openwebui/function.json` holds two entries in the format of `POST /api/v1/functions/sync`
(id, name, type `pipe` and `action`, content, valves, `is_active`, `is_global`): `bebbi_deep_research` and
`bebbi_deep_research_download` (section 5a). Both have the valves `SERVICE_URL` and `SERVICE_TOKEN`. The pipe is global,
the action is not: the Deep Research model lists it in `meta.actionIds` (`models.json`), so the button shows only there. Let the seeder post it with an admin key, with
`SERVICE_TOKEN` filled in from the seeder's secret store (the file contains an empty token on purpose).
Regenerate after changing the pipe or presets: `uv run python scripts/build_openwebui_assets.py`
(`--check` fails if the files are stale; a unit test does the same).

**By hand / local.** `scripts/install_pipe.py` calls `functions/create` (or `update` if it exists) for both functions,
activates them, makes the pipe global (the action stays off: the model lists it) and sets the valves:

```bash
OWUI_URL=http://localhost:3000 OWUI_API_KEY=sk-... RA_TOKEN=... uv run python scripts/install_pipe.py --models \
  --service-url http://service:8088
```

Pass `--service-url` explicitly: the default `http://service:8088` is the compose service name and is right only for the local compose
stack. In a cluster use the Kubernetes service URL (the default of the `SERVICE_URL` valve, `http://bebbi-deep-research:8088`, add the
namespace if Open WebUI runs in another one: `http://bebbi-deep-research.<ns>.svc:8088`). The URL is what Open WebUI (the pipe) reaches, not what your shell reaches.

Or in the UI: Admin Panel, Functions, "+", paste `pipe/deep_research.py` (and `pipe/deep_research_download.py`), save, enable, set "global" on the pipe only. Add the action to the Deep Research model (Workspace, Models, Actions). The gear icon opens the valves.

### Valves

| Valve | Default | Meaning |
|---|---|---|
| `SERVICE_URL` | `http://bebbi-deep-research:8088` | base URL of the service (cluster-internal service name, include the namespace if needed) |
| `SERVICE_TOKEN` | empty | must equal `RA_TOKEN` |
| `DEFAULT_DEPTH` | `standard` | `quick`, `standard`, `deep`; the user can say "schnell" or "gründlich" in the question |
| `DECISION_MINUTES` | `4` | how long a card waits for the user; Open WebUI ends a card after 240 s at most; no answer starts nothing |
| `POLL_SECONDS` | `10` | wait between checks whether the service has delivered a finished report (max 2 s per check) |
| `PRESETS` | `rechtsrecherche:Recht,grossrat:Grosser Rat,statistik:Statistik,verwaltung_web:Verwaltung,web_survey:Web,dokumente:Eigene Dokumente` | `preset:label` pairs offered in the preset card, in this order; preset names must exist in `presets.yaml` |
| `PRESET_MODELS` | `false` | also list one model per preset ("Deep Research · Recht", ...), which skip the preset card |
| `DEFAULT_PRESET` | `verwaltung_web` | preset when the service suggests none and no card can be shown (no browser session) |
| `OWN_SOURCES` | `true` | use the chat's uploaded files and knowledge bases as sources (section 5b); `false` ignores them |
| `PUBLIC_URL` | empty | public base URL of Open WebUI for the links to uploaded files; empty = Open WebUI's `WEBUI_URL` setting, else the request URL. Set `WEBUI_URL` in production |
| `OWN_MAX_FILES`, `OWN_MAX_FILE_CHARS` | `10`, `2000000` | files per research and extracted characters per file the pipe sends (the service applies its own limits too, [operations.md](operations.md)) |
| `ANONYMATE_URL` | empty | link to Anony-Mate in the card's personal-data question ([privacy.md](privacy.md)); empty: no link |
| `GOVERNANCE_OFF` | `only` | knowledge bases when the governance tables are missing: `only` (usable, documents only), `allow` (usable, web too), `refuse` (not usable) |

## 3. Report delivery (night run) and the admin service account

The night run finishes without any user session, so the service must write the report into the user's chat by itself. Since Open
WebUI v0.12.0 that is no longer possible with an admin API key: with `ENABLE_ADMIN_CHAT_ACCESS=False` (our setting)
`POST /api/v1/chats/{id}/messages/{message_id}` and `.../event` answer 401 for the chat of another user (`routers/chats.py`),
and so does `GET /api/v1/chats/{id}`. The service therefore uses one narrow route that the **Open WebUI image** adds
(post-import hook `dr_delivery` in the kdkp-open-web-ui repository):

```
POST {OWUI_URL}/api/v1/dcc/deep-research/deliver
Authorization: Bearer <OWUI_DELIVERY_SECRET>
{"chat_id", "message_id", "job_id", "user_id", "content", "sources": [<data of one `source` event>, ...]}
```

What the route does and refuses (the checks are on the Open WebUI side, not trusted from the service):

* No route at all (a POST answers 405) unless `DCC_DEEP_RESEARCH_DELIVERY_SECRET` is set in Open WebUI, at least 32 characters, no
  surrounding whitespace. Exactly `Authorization: Bearer <secret>`, checked before the body is read, constant-time compare, body capped
  at 4 MB. It is its own secret (not an API key), so the service's admin key has no write access to chats. Block `/api/v1/dcc/` for
  external clients at the gateway: only the job service needs it.
* The chat must belong to `user_id`; the target must be an assistant message of a `bebbi_deep_research.*` model (prefix
  configurable with `DCC_DEEP_RESEARCH_MODEL_PREFIX`) whose text still carries the pipe's state marker `{"state": "job",
  "job": <job_id>}`. The pipe writes that marker when it queues the job; it proves intent, not origin (a user can fake it in their own chat), so at most a
  message that looks queued for exactly this job can be written, once: after the delivery the marker is gone and a different text is refused (403); the same text
  again is accepted without writing (a retry after a lost answer).
* It stores one `source` event per source (not if the message has sources already: pipe was faster, or a retry after a
  failed text write), then the text, and emits `chat:message`, through Open WebUI's own `Chats` model and event emitter
  (so an open chat updates live). It cannot send other event types or change other fields of a message.

Setup:

1. Open WebUI (image): set `DCC_DEEP_RESEARCH_DELIVERY_SECRET` (random string).
2. Service Secret: the same value as `OWUI_DELIVERY_SECRET`. `OWUI_URL` points to the in-cluster Open WebUI service; the route is
   `OWUI_URL` + `/api/v1/dcc/deep-research/deliver` unless `OWUI_DELIVERY_URL` says otherwise.
3. Without the secret in the service the job ends with `delivery: skipped`; without the route in Open WebUI with
   `failed: HTTP 404`. Either way the user gets the report by writing again in that chat.

The **admin API key** (`OWUI_API_KEY`) is still used, read-only, for own sources: `POST /api/v1/retrieval/query/collection`
(knowledge bases of the user, only ids the pipe approved for the job) and `GET /api/v1/files/{id}` (date of a document).
Both still accept an admin key at v0.13.5 (`BYPASS_ADMIN_ACCESS_CONTROL` default true, section 7). Create a user
"deep-research-service" with role admin, enable API keys (`ENABLE_API_KEYS=true`; with `ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS` allow
`/api/v1/retrieval` and `/api/v1/files`), create the key in Settings, Account, API keys, store it as `OWUI_API_KEY`. The key no longer
needs `/api/v1/chats`.

Pipe, action and service share an API version (`X-DR-API-Version`, now `1`; [operations.md](operations.md#api)). Deploy
the pipe from the same release as the service: a pipe of another version gets a German message in the chat ("Pipe und
Dienst müssen gemeinsam aktualisiert werden") instead of a silently degraded answer.
Every call also carries `X-Request-ID: <chat_id>:<message_id>`; the service logs it and keeps it with the job, so the
logs of a night run lead back to the chat message ([operations.md](operations.md#logs-and-metrics)).

The pipe sends the chat user's id (`user_id`) on `POST /plans`, `POST /plans/{id}/edit`, `POST /jobs` and as `?user_id=` on `GET /jobs/{id}`
(and the other job reads). When both the stored draft/job and the request carry a user id and they differ, the service answers 404. Calls
without `user_id` (n8n, scripts) are not checked.

`RA_TOKEN` is full trust: whoever holds it can read every job and report and submit for any user id; the admin key paths run through the
service. There are no separate tokens per caller yet; keep the token in the Secret and restrict ingress with the NetworkPolicy.

The route's size limits (message text 2,000,000 characters, 200 sources, 100,000 bytes per source, 4 MB body) are
mirrored in `services/report.py` and applied before sending, so a delivery is never refused for its size: with more than
200 sources the chat gets the 200 most cited, numbered again, with a note that the Word file has the full list (the
Word file and `GET /jobs/{id}` keep every source); a source preview or a text over the limit is shortened with a note.
Change both sides together.

Delivery is retried 3 times (not for 400, 401, 403, 404, which do not change by waiting); the result is stored per job
(`delivery` in `GET /jobs/{id}`: `ok`, `skipped` when the job has no chat or no secret, or `failed: ...`). The admin key can read every
knowledge base and file; keep it in the Secret only, and restrict ingress to the service with the NetworkPolicy
(`networkPolicy.enabled`).

## 4. Models (optional entries)

The manifold creates the model "Deep Research" (`bebbi_deep_research.auto`) automatically.
`deploy/openwebui/models.json` adds its description and one suggestion prompt per preset in the format of
`POST /api/v1/models/import`; set
`access_grants` there. The entries set `capabilities.file_upload: true` (the chat offers file upload and knowledge bases, section 5b) and
`file_context: false` (Open WebUI must not run its own retrieval on the message that the pipe interprets). In v0.11.4 a model without grants is visible to admins only (the old `access_control: null` no longer means public); the file grants read to everyone (`principal_type: user, principal_id: "*"`). Replace it with `principal_type: group` entries for Entra groups (G1 is optional).

## 5. Chat flow and the fallback

1. First message: with the model "Deep Research", `POST /clarify` with `suggest_preset: true` returns the clarifying
   questions and the preset that fits the task. The pipe then shows Open WebUI's ask-user card above the input field
   (`request:user_input`, the same card as the plan decision; one question at a time, "Previous" goes back and keeps the
   earlier answers, the answer to the last question submits). `GET /options?preset=<suggested>` gives what it asks,
   recommendation first (the card marks the first option "Recommended"):
   - one Ja/Nein question per data source: every enabled server of `mcp_servers` (label and description from its
     entry, so a new server shows up without changing the pipe), then web search;
   - the chat's uploaded files and its knowledge bases (attached to the question or the model), each Ja/Nein, with the
     names found. Without attachments "Nein" comes first and "Ja" says how to attach them (files: "+" or drag and drop;
     knowledge base: "#"); picking "Ja" without attachments ends the turn with that instruction. What is switched off is
     not sent to the service (also not on submit). Documents on and every other source off: own sources only;
   - with uploaded files: whether they hold personal data ("Nein", "Mit Anony-Mate pseudonymisiert und geprüft",
     "Ja / möchte nicht pseudonymisieren"). "Ja" means documents only; otherwise the files are checked with GLiNER
     (`POST /privacy/check`) and findings are shown on a second card. Knowledge bases without a governance declaration
     are not used. Rules and flow: [privacy.md](privacy.md);
   - report style (`choices.styles`, with what the plan and the report look like) and depth (rounds, tool calls, length).

   No source at all: the card is shown again with a hint (at most three times). `POST /options/resolve` turns the
   answers into a preset name: the preset of the file that uses exactly these sources and style, else a mixed preset
   `mix:<style>:<web>:<own>:<servers>` ([presets.md](presets.md#choices)). The plan names the selection ("Quellen: … ·
   Bericht: …") and the status trail shows it with the depth. Cancel or no answer: no research. Preset, line, depth and
   the files/knowledge switches are kept in the state marker through the questions. Then the pipe asks up to two
   clarifying questions (answer, or "weiter"), then shows the plan. A service without `choices` (404 on `/options`) gets
   the earlier one-question card "Wo soll recherchiert werden?". A preset model (`PRESET_MODELS`) skips the card.
2. Plan shown, then Open WebUI's ask-user card above the input field (`__event_call__` with `request:user_input`, the
   dialog Open WebUI v0.11 uses for its `ask_user` tool), in the same turn: **Freigeben** queues the job for the night
   window, **Ändern** opens an input dialog for the change, the plan is edited and the card shown again (max 3 changes,
   then only Freigeben/Verwerfen), **Verwerfen** ends without a job. The card has no free-text option, so nothing is
   interpreted. No answer (card cancelled, closed after `DECISION_MINUTES`, browser gone) starts no job; the plan
   stays in the state marker, so the next message approves ("freigeben"), discards ("abbrechen") or changes it.
   Clients without a browser session (n8n, plain API calls through Open WebUI) are out of scope: they get no card and therefore never start a job.
3. For now every job runs in the night window; starting right away is not offered (the service still accepts
   `when=now` for its own API). The message says the job is queued. When the job finishes, the service replaces the
   assistant message content with the report.
4. **Cancel:** while the job waits or runs, a message that is only **abbrechen** (or "Recherche abbrechen", "stopp")
   cancels it (`POST /jobs/{id}/cancel`); the status answer says so. The queued message then gets "Die Recherche wurde
   abgebrochen" from the service.
5. **Fallback:** the queued message carries a hidden state marker (`[//]: # (research-agent:...)`). If the user writes
   again in that chat before the delivery, the pipe asks the service for the job and returns the report (or status) in the
   new reply. If the delivery failed, the report is retrievable this way and via `GET /jobs/{id}`.

After a delivery the marker is gone (the report replaces the message), so the next message starts a new research. This
is acceptable: the report is the end of a research, and a follow-up question becomes a new task (the pipe asks
clarifying questions or shows a plan). A follow-up that asks about the report content is not answered from the report;
users should use a normal model for that. Making the delivered message carry a "finished" marker would only make the
pipe answer the next message with a pointer to the report instead of a new research, so we left it out. The same holds
for a report that the pipe returns itself (later message, fallback above): it carries no marker either.

### How the pipe and the delivery fit Open WebUI v0.11.4, v0.12.3, v0.12.4, v0.12.5, v0.13.3, v0.13.4 and v0.13.5 (found in the end-to-end test)

* **Plan and clarifying questions are plain text**: the planner sees web snippets, so the pipe escapes the Markdown
  characters of every LLM-written line (plan title, task, parts, goals, sub-questions, must-name items, questions,
  assumptions; `_plain` in the pipe). An injected image, link or HTML tag shows as text and loads nothing. The report
  itself goes through the service's `sanitize_markdown`.
* **State marker**: a markdown link reference definition `[//]: # (research-agent:<base64>)`. It is valid markdown and
  never rendered. The first version used an HTML comment, which Open WebUI shows as text.
* **`output` wins over `content`**: v0.11 stores the pipe answer as `output` items and the UI renders `output` in
  preference to `content`. the delivery route (like the `POST /chats/{id}/messages/{mid}` it replaced, and the `chat:message` event) changes only `content`, so
  a delivery into a normal pipe answer is stored but never shown. The pipe therefore sends the text of every message
  that the service will replace later ("queued for the night", "runs in the background") as a `replace` event and
  returns an empty string; the stored message then has `content` and an empty `output`, and the delivery is
  displayed, live in an open chat and after reload.
* **Background tasks** (title, tags, follow-ups) are sent by Open WebUI to the chat model, i.e. to the pipe. The pipe
  answers them locally (`__task__`) and never calls the service for them; the chat title comes from the question/plan.
* **Citations**: see section 5a. The zero-width-space workaround of the first version is gone.
* **Models** need `access_grants` (read for everyone, or groups); `access_control: null` of older versions means
  "admin only" in v0.11.4. `deploy/openwebui/models.json` has the grant. The models must not set
  `capabilities.citations: false`: Open WebUI then removes every `[n]` from the text (models.json sets it to `true`).
* **Model list cache**: after installing a function or model, open Open WebUI once (`GET /api/models`) before sending
  completions with the new model id; the first completion otherwise answers "Model not found".

## 5a. Citations and Word download (how Open WebUI v0.11.4, v0.12.3, v0.12.4, v0.12.5, v0.13.3, v0.13.4 and v0.13.5 do it)

**What Open WebUI expects** (read in the image: backend `/app/backend/open_webui`, frontend from the source maps of
`/app/build/_app/immutable`):

* A message has a list `sources`. The pipe adds to it with `__event_emitter__({"type": "source", "data": {...}})`
  (`socket/main.py`, `get_event_emitter`: for `source`/`citation` it appends `data` to the message's `sources`, stored
  in the chat). Item format: `{"source": {"name", "url"}, "document": [text], "metadata": [{"source": id, "name": title}]}`.
* `[n]` in the text becomes a badge (`utils/marked/citation-extension.ts`, `Markdown/SourceToken.svelte`). The badge
  label is the n-th entry of the list of `metadata.name` (`ContentRenderer.svelte`, duplicates removed!), the list under the
  message and the click target are the n-th entry grouped by `metadata.source` (`Messages/Citations.svelte`; a
  `source` starting with `http` is shown as URL). So `metadata.source` and `metadata.name` must be unique per source or
  the numbering shifts. Without `sources` the badge is dropped; a `[2024]` in the text with fewer sources is an empty badge.
* Sources can be written after the fact: `POST /api/v1/chats/{chat}/messages/{message}/event` with `{"type": "source",
  "data": {...}}` (owner or admin; `routers/chats.py`) stores it like the emitter and pushes it to an open chat. The plain
  `POST .../messages/{message}` accepts only `content`.
* Message files: list `files` of the message (event `files`), item `{"type": "file", "id", "url": id, "name", "size"}`
  (`ResponseMessage.svelte`, `common/FileItem.svelte`); a click opens the file preview, which has a Word preview and a
  download. The file must be readable by the user: `/api/v1/files/{id}/content` allows the owner, admins, or users who
  reach the file through a knowledge base, channel, shared chat or shared model (`utils/access_control/files.py`).
  **A file uploaded with the service's admin key belongs to the admin, the chat user gets 404.**

**What we do**

* The service returns the structured sources with the job (`GET /jobs/{id}`): `sources` (`n`, `title`, `url`, `stand`,
  `fetched`, `kind` = `web` or `mcp:<server>`, `excerpt`, `excerpt_kind` = `quote` for the verbatim card quote of the
  pipeline engine, `claim` for the sentence of the report that cites the source in the focus engine), `ui_report`,
  `owui_events` (ready-made source events) and `docx`/`docx_name`. They are derived from the report text and the evidence
  ledger (`services/report.py`); the engines are unchanged and the stored report text is unchanged. Old clients ignore the new fields.
* `ui_report` is the report for the chat: the source list becomes a numbered list (a line starting with `[1]` would turn into a
  badge), stray `[n]` without a source are escaped. The list stays in the text because Open WebUI's own list shows only the
  URL (collapsed under "n Sources") and neither Stand nor the retrieval date; the preview of a source (click on a badge) shows
  title, Stand, retrieval date, kind and the excerpt.
* **Pipe path** (report returned in the chat): the pipe emits the `source` events in the order of the numbers, returns
  `ui_report`, and stores the Word file as a file of the user *inside Open WebUI* (`store_user_file`, the upload handler
  of Open WebUI called in-process with the chat user) and emits a `files` event.
* **Delivery path** (night run): the service posts text and sources to the delivery route (section 3), which stores the `source` events, then the text; after a reload the
  message carries `sources`, badges and list work. The Word file cannot be attached by the service (ownership, see above).
  The action function `bebbi_deep_research_download` adds a button ("Word-Datei") under every Deep Research answer (the
  model lists it in `meta.actionIds`; it is not global). The file sets no `icon_url`: Open WebUI's frontend sends the
  model's actions with their icons in the body of every chat request, and an inline `data:image/svg+xml` icon there is
  blocked by WAFs as an XSS pattern. A deployment that wants an icon adds `icon_url` with a URL it serves (an image path,
  not a data URI); without one Open WebUI draws its default icon. The action runs as
  the user inside Open WebUI, looks up the job by chat and message id (`GET /jobs/lookup`, checks the user), fetches the
  `.docx` and attaches it. A second click does not attach it again.
* The pipe (fallback reply) and the service may both write a report. The service skips the source events if the message
  already has sources; the pipe waits for the delivery and skips its source events if the delivery succeeded.
* `GET /jobs/{id}/report.docx` (bearer token) returns the Word file for n8n and other apps (409 while the job runs).
  python-docx renders title, header block (question, date, preset, depth), headings, lists, Markdown tables as Word tables,
  citations as links to the source list, the source list with hyperlinks, Stand and retrieval date, and a footer.
  The layout is the Kanton Basel-Stadt template of Bebbi Bot's document tools (`kdkp_office.word` in
  FD-ITBS/kdkp-open-web-ui): `assets/word/template.docx` is a copy of its `template.docx` (provenance in
  `src/bebbi_deep_research/assets/README.md`), and each element uses the same style (`Title`, numbered `Heading 1` to
  `Heading 4`, `ListWithBullets`, `ListWithNumbers`, `Table Grid`, `Block Text`, `Plain Text`, `Hyperlink`), so a report
  looks like a Word file written in the chat. Only the template is shared, not the renderer: see the module docstring.
  As in the chat (`sanitize_markdown`), only links to registered source URLs become hyperlinks; any other link or bare
  URL in the report stays plain text. Rendering is on demand from the stored report; old jobs work too.


## 5b. Own sources: uploaded files and knowledge bases (requirement A4)

The user can attach files in the chat (paperclip) and knowledge bases (`#` or the attach menu) to a Deep Research model, or the
admin attaches a knowledge base to the model itself (Workspace, Models, Knowledge). The report then cites them like any other source.
Verified against Open WebUI v0.11.4, see section 7, scenarios 9 to 13.

**What Open WebUI v0.11.4 provides** (read in the image, `/app/backend/open_webui`):

* The browser sends the attachments as `files` of the completion request: `{"type": "file", "id", "name", "file": {record}, ...}`
  for an upload, `{"type": "collection", "id" (= knowledge id), "name"}` for a knowledge base (other types: `url`, `note`, `chat`,
  `folder`, `image`). `utils/middleware.py` pops `files` from the body, so **a pipe does not find them in `body["files"]`**: they are in
  `metadata["files"]`, which functions receive as `__files__` (`functions.py`, `extra_params`) and inside `__metadata__`.
* The files of the chat accumulate: the browser sends the same items with every later turn.
* An upload is processed in the background (`POST /api/v1/files/?process=true`, `data.status` `pending` then `completed`; the browser
  polls `/files/{id}/process/status`). The extracted text is `file.data["content"]` in the file record (`models/files.py`).
* Model-attached knowledge is `model.meta.knowledge` (`Models.get_model_by_id`). Open WebUI adds it to `files` only for
  `function_calling: legacy`; in the default native mode a pipe has to read it itself.
* **Message rewriting**: unless the model sets `capabilities.file_context: false`, `chat_completion_files_handler` runs its own retrieval
  (it even asks the task model for search queries) and wraps the user's message in the RAG template; native mode additionally prepends an
  `<attached_files>` block. Both would change what the pipe takes for the user's words ("ok" becomes a template). `models.json` therefore sets
  `file_context: false` and `file_upload: true` (it was `false`, which hid the upload button); the pipe in addition reads the original text
  from `__metadata__["user_message"]` and strips an `<attached_files>` block.
* Access rules (what Open WebUI applies itself): a file is readable for its owner, admins, and users who reach it through a knowledge base
  grant, a channel, a shared chat or a shared model (`utils/access_control/files.py: has_access_to_file`). A knowledge base is readable for
  its owner, admins and holders of a read grant (`retrieval/utils.py: filter_accessible_collections`, the rule behind
  `/api/v1/retrieval/query/collection` too).
* `POST /api/v1/retrieval/query/collection` `{collection_names, query, k}` answers `{documents: [[...]], metadatas: [[{file_id, name, source,
  ...}]], distances: [[...]]}` (distances are similarities, higher is better). With an admin key it can read any collection.
* `GET /api/v1/files/{id}/content` serves a file to anyone who may read it (cookie or token); `GET /api/v1/files/{id}` returns the record
  (`created_at`). Users need the permission `workspace.knowledge` to create knowledge bases (default: off).

**What we do**

1. **Pipe, as the chat user, inside Open WebUI** (`collect_own_sources` in `pipe/deep_research.py`). At every turn that creates a plan or a
   job (clarify, plan, approval; the approval collects again, so the latest attachments count) it gathers the file items and collection items
   of `__files__` plus the model's knowledge, and checks each id with Open WebUI's own functions in-process: files with `Files.get_file_by_id`
   + `has_access_to_file`, knowledge bases with `filter_accessible_collections` (plus: the knowledge base must exist). What is not readable is
   dropped and named in a remark ("Wissensspeicher ... ist für Sie nicht lesbar"), never with content. If the check itself fails, nothing is used
   (fail closed). The extracted text always comes from the file record, never from the browser's payload. The plan step sends only the first
   1,500 characters of each file; the approval sends the whole text (cut at 2,000,000 characters). Links: `<public base>/api/v1/files/<id>/content`,
   public base = valve `PUBLIC_URL`, else the `webui.url` setting (`WEBUI_URL`), else the request URL.
2. **Service** (`services/own_sources.py`). Applies the limits (`RA_OWN_MAX_FILES` 10, `RA_OWN_MAX_FILE_CHARS` 2,000,000, `RA_OWN_MAX_COLLECTIONS` 5) and
   reports what it cut, in German, back to the pipe (shown in the plan and in the "queued" message). The plan step stores previews with the
   draft; the job stores the full texts and the knowledge base ids (`jobs.own_sources`), so a night run does not depend on the user's session.
   The texts are removed when the job ends (`done`, `error` or `cancelled`); the job is deleted after `RA_JOB_RETENTION_DAYS` (365).
   Old databases get the column added on start. `GET /jobs/{id}` returns names and sizes (`own_sources`), never texts.
3. **Knowledge bases at run time**: the engine tool `knowledge_search(query)` asks `OwuiRetriever`, which POSTs to
   `/api/v1/retrieval/query/collection` with the service's admin key for **one stored id at a time**. The tool has no collection argument, the
   retriever refuses ids that were not stored with the job, and every query is logged (`knowledge query`, collection id). The file date (Stand)
   comes from `GET /api/v1/files/{file_id}` (`created_at`).
4. **Engine** (`engine/own.py`, additive). Source kinds `upload` (title = file name, Stand = upload date) and `knowledge:<name of the
   knowledge base>` (title = document name). Focus engine: uploads up to 6,000 characters (18,000 together) are put into the first message with
   their source IDs (no tool call); larger ones are read with `read_upload(file, query)` (the passages most similar to the query, embeddings,
   computed once per file and run); knowledge bases with `knowledge_search`. Pipeline engine (web_survey): in every sub-question the best three
   uploads (by best passage) and the knowledge hits go through the normal extraction into evidence cards (kind `upload` / `knowledge:...`),
   before the web and MCP routes; the quote check applies as for web pages. Citation checking (`verify`) is untouched and applies to the
   texts of own sources like to any other source.
5. **Presets**: `own_sources: prefer | only | off` (default `prefer`: own documents first, web and data tools for the rest). `only` removes the
   web and MCP tools and the web discovery of the planner (preset `dokumente`, "Deep Research · Eigene Dokumente"); without any readable
   own source the service answers HTTP 422 with a message for the user. `off` ignores attachments (and says so in the plan).
6. **Labels and links**: the source list says "Hochgeladene Datei" or "Wissensspeicher <name>" (previews, Word file); never "MCP". The link is the
   file route above (the user can open it exactly when Open WebUI lets them read the file); without a base URL the source is listed with
   "keine öffentliche URL".

**Limits and behaviour to know**

* The pipe uses the text Open WebUI extracted from the file (`file.data.content`). In the Bebbi Bot deployment every
  upload goes through Docling (with OCR), so scans and Office files arrive as text. Only if extraction fails or is still
  running does the pipe say so ("enthält keinen lesbaren Text" / "wird noch verarbeitet") and leave the file out.
* Attachments of the type `url`, `note`, `chat`, `folder` are reported and not used. Images are ignored.
* A knowledge base is approved when the plan is approved. If the user loses access before a night run starts, the run still reads it with
  the service key (the content was approved by the system at approval time). Delete or re-share in Open WebUI and cancel the job (`POST /jobs/{id}/cancel`, or "abbrechen" in the chat) if that matters.
* The service trusts the pipe (shared bearer token). Anyone who can call the service with that token can name any knowledge base id; keep
  the NetworkPolicy and the token as described in section 3.
* Retrieval quality for knowledge bases is Open WebUI's (its embedding model, hybrid search and `k` settings, here `k` = 6 chunks per query).

## 6. Network

* Pipe to service: cluster-internal HTTP (valve `SERVICE_URL`).
* Service to Open WebUI: `OWUI_URL`, cluster-internal, must be in `NO_PROXY`.
* Service to GLiNER (`RA_PII_GLINER_URL`, KIS on `*.intranet.bs.ch`, port 443): every search, fetch and MCP call waits
  for it; unreachable blocks them all ([privacy.md](privacy.md)).
* Service to vLLM, Firecrawl, Postgres: cluster-internal, in `NO_PROXY`. Serper and the MCP servers go through the
  proxy unless they are reachable directly. See [operations.md](operations.md#proxy).

## 7. End-to-end test with a real Open WebUI (verified 2026-10-09)

Setup (2026-10-09, then `compose.yaml` + `compose.eval-net.yaml`; today `docker-compose.dev.yml` +
`docker/eval-net.compose.yml`): Open WebUI v0.11.4, service, Postgres; LLM
gateway, search and Firecrawl of the evaluation stack), admin from `WEBUI_ADMIN_EMAIL/PASSWORD`, API key and the
pipe/models via `scripts/install_pipe.py --create-api-key --models`, a normal user "tester" for the chats. Keys only in
the git-ignored `.env`. `scripts/e2e_owui.py` drives Open WebUI like the browser (`POST /api/v1/chats/new`, then
`POST /api/chat/completions` with `chat_id`, `id` = assistant message, `parent_id`, `user_message`; v0.11 runs this
as a background task and stores both messages itself, the script polls the stored chat). One run through the real UI
was done in the browser pane (typing into the chat). Screenshots: [plan](img/plan-turn.jpg),
[report](img/report-top.jpg), [sources](img/report-sources.jpg).

| # | Scenario | Result |
|---|---|---|
| 1 | Daytime quick run (preset grossrat, 16:2x local, outside the window): question, clarifying question, answer, plan, plan edit, "ok jetzt" | passed. Job `928532b4e965`, 182 s, 23k prompt tokens, `when=now`. Report with 14 numbered sources with URLs, state marker invisible (see screenshots). Delivery was `skipped` there (the key was not yet in the service); the pipe returned the report itself |
| 2 | Night run with delivery by admin key | passed. Superseded by the delivery endpoint (re-run on v0.12.3 below). "heute Nacht" queued the job (`research_in_night_window 0`, stayed `queued`); restart with `RA_NIGHT_WINDOW=00:00-23:59` ran it: job `472eb33c7e5a`, 157 s, `delivery ok`; the stored assistant message of the tester's chat is the 6186-character report. Live update in an open chat verified with the delivery endpoint on a message of an open page (content replaced without reload), after the `output` fix above. Job `8382516f4090` (247 s, `delivery ok`) delivered into the chat as well |
| 3 | Fallback (service without `OWUI_API_KEY`) | passed. Job `02ae007b9453` (282 s) finished, `delivery skipped`; the chat still showed the queued text. Typing "Ist der Bericht schon fertig?" in the real UI returned the report in the new reply, sources visible, no marker |
| 4 | Error path (wrong model name `RA_LLM_MODEL_*`) | passed for the chat-turn endpoints: the user sees "Deep Research ist nicht verfügbar: Die Anfrage konnte nicht verarbeitet werden. Das Sprachmodell lehnt die Anfrage ab (Modellname oder Zugang falsch konfiguriert) ..." (was a bare "Internal Server Error"). A failing *job* was not run live (job budget); unit test `test_llm_errors_are_reported_in_german` covers the job error and its delivery text |
| 5 | Service restart while a job runs | passed. `docker compose restart service` 41 s into job `8382516f4090`: log "job re-queued on shutdown", restarted 2 s after the start, finished (247 s total). The crash path (no heartbeat, `RA_STALE_SECONDS`) is covered by the unit tests only |

Citations and Word download (verified 2026-10-09 against the same stack, API level, see limitations for the UI):

| # | Scenario | Result |
|---|---|---|
| 6 | Daytime run, pipe path (chat `b0cee6d1…`, job `6f3219d8b44e`, grossrat, quick, 107 s) | passed with one finding: the stored message had 26 sources, the 13 sources twice, because the pipe and the service delivery (key now set) both wrote them. Fixed (see section 5a); re-run below. The file was attached (41 kB), `GET /api/v1/files/{id}/content` as the chat user returned 200 with `attachment` |
| 7 | Night run, delivery by admin key (chat `ed9fc2f9…`, job `c9cb672c08ce`, rechtsrecherche, 101 s) | passed. Superseded by the delivery endpoint (re-run on v0.12.3 below). Queued with "heute Nacht", window opened by restart, `delivery ok`. Re-read through the chat API like after a reload: content 5046 characters, `sources` 5 in the order of the list, unique ids, no file. The button action (`POST /api/chat/actions/bebbi_deep_research_download` as the chat user, as the UI does) attached one 40 kB file; the second call attached nothing; download as the user 200. The file opens with python-docx (3 pages, 2 tables, hyperlinks) and renders in LibreOffice ([page 1](img/word-report-p1.png), [sources](img/word-report-sources.png)) |
| 8 | Daytime run again after the fix (chat `c987918b…`, grossrat, quick) | passed: 19 sources, 19 unique, one Word file, download as the user 200 |

Own sources (verified 2026-10-09 on the same stack, API level exactly as the browser sends the chat: file upload with background
processing, `files` in the completion request, test user "tester" without admin rights; section 5b). Quick runs, 4 research jobs in total:

| # | Scenario | Result |
|---|---|---|
| 9 | File in the chat, preset Recht (job `24888517d1ec`, 78 s, 13k prompt tokens): a self-made 1-page PDF (734 characters, no personal data) with a deadline and fee for stalls on public ground, question needs the file plus the public law | passed. The clarifying step no longer asks for the file; the plan lists "Eigene Quellen: Datei merkblatt.pdf (734 Zeichen)"; the file (small: read directly) is source [1] in the report with the right figures (28/42 days, CHF 135/67.50), the law sources come from opencaselaw. Stored message: 4 `sources` events (kind `upload` first), badge/list as for any source, link `http://localhost:3000/api/v1/files/<id>/content` returns 200 `application/pdf` for the tester; the Word file lists "Art der Quelle: Hochgeladene Datei" |
| 10 | Knowledge base of the tester (3 text files) attached to the chat, preset Verwaltung, "heute Nacht" (job `79b3b69ee797`) | passed. Queued with the sources named in the message (window 03:00-04:00, job stayed `queued`); restart with `RA_NIGHT_WINDOW=00:00-23:59` ran it without any user session: 16 s, two `knowledge_search` calls, no web call, `delivery ok`; the stored message cites the two relevant documents (kind `knowledge:Beschaffung und Personal (Test)`) with file links and Stand. Knowledge base attached to the *model* (admin, Workspace): the plan step lists it as well (checked on `bebbi_deep_research.verwaltung_web`, no job) |
| 11 | Access control: a knowledge base of the admin, not shared, attached by id by the tester next to the tester's own (job `a76b17a12fd0`) | passed. The plan says "Wissensbasis 8eb67fe4-... ist für Sie nicht lesbar und wird nicht verwendet"; the job stores one collection; the service log shows `knowledge query` only for the tester's base (2 queries); the report says that "Projekt Zeta" (only in the admin's document) was not found. The same for a foreign file id is a unit test (the real Open WebUI check ran for the knowledge base) |
| 12 | `own_sources: only` (preset Eigene Dokumente), file + knowledge base (job `3fddd112aef9`, 15 s) | passed. Tool trail: one `knowledge_search`, nothing else (no `web_search`, no MCP tool; `tools_used` and the trail of `GET /jobs/{id}/evidence`); sources `upload` + `knowledge`. Without attachments the model answers "Dieses Modell arbeitet nur mit eigenen Quellen. Bitte laden Sie eine Datei hoch ..." |
| 13 | Large file, many files, scans, pipeline engine | not run live (job budget of the test round). Covered by unit tests with fakes: limits and cut notes, `read_upload` on a long text (passage selection, embeddings once), the pipeline's evidence cards and the `only` mode of the pipeline engine. A first live run of web_survey with attachments is still due |

**Re-run on Open WebUI v0.12.3** (2026-10-16, `ENABLE_ADMIN_CHAT_ACCESS=false`, image `open-webui:v0.12.3-kdkp-local` plus the `dr_delivery` hook, compose project `owui-dr`, Gemma 4 31B through the evaluation gateway; the UI part in the browser pane as the test user):

| # | Scenario | Result |
|---|---|---|
| 14 | The old delivery with the admin key | fails as announced: `POST /chats/{id}/messages/{mid}`, `.../event` and `GET /chats/{id}` of the tester's chat answer 401 |
| 15 | Night run through the delivery route (grossrat, chat `be82c220…`, job `4d31e9d5eb6e`): plan card answered by a websocket client (`e2e_owui.py say --approve`), job queued, window opened by restart, chat page open in the browser | passed. `delivery ok`; the open page showed the report and badges **without reload**; stored message 6624 characters, 14 `sources` (14 unique), `output` empty, no marker in the text, 14 "Sources" and clickable badges after reload (popup with title, Stand, excerpt) |
| 16 | Word file (action `bebbi_deep_research_download` as the tester, twice) | passed. One file attached, the second call attached nothing; `GET /files/{id}/content` as the tester 200 (42 kB, python-docx: 51 paragraphs, 1 table) |
| 17 | Scope of the route | passed. Wrong secret 401; delivered message with other text 403; other `user_id` 403; user message or non-Deep-Research message 403; same text again 200 `already`. Nothing was written in the refused cases |
| 18 | Own sources: file `.txt` and a knowledge base of the tester, preset dokumente (job `4aa5e24ccb6b`) | passed. Both sources cited with the right figures (28 days, CHF 135; CHF 15 000), kinds `upload` and `knowledge:Test KB 5`, links 200 for the tester. The admin key still reads the foreign knowledge base (`/retrieval/query/collection`, same response shape) and `GET /files/{id}` (`created_at`) |
| 19 | Job queued, user writes again before it ran; then the job runs and the user writes again (chat `b260441c…`, job `b40ade3da0a1`) | passed. The state marker came back in the status answer (so the second message is a new message, marker intact); the delivery went into the **first** message (19 sources, no marker) and left the status message alone; the next user message returned the report with the Word file attached by the pipe. (That message carries no `source` events, because the service delivered them already: its `[n]` are plain text; unchanged from v0.11.4) |

**Re-run on Open WebUI v0.12.4** (2026-10-25, image `open-webui:v0.12.4-kdkp-local` with the `dr_delivery` hook, `ENABLE_ADMIN_CHAT_ACCESS=false`, context compaction on, pgvector; the job service is a mock that records the calls, because the GPUs were busy: **no real model, no research run**; the real-model daytime and night runs are still open). Setup: a compose project outside this repository (open-webui, pgvector, the mock), the pipe and models installed with `scripts/install_pipe.py --models`, a normal user "tester"; `scripts/e2e_owui.py` as the browser:

| # | Scenario | Result |
|---|---|---|
| 20 | Pipe on Python 3.12 (the image moved from 3.11): both functions load and every import resolves (`check_dr_functions.py` of the image repository with its Python check set to 3.12), `scripts/check_owui_internals.py` | passed |
| 21 | Preset card, plan card ("Freigeben"), job queued (`say --approve`, model `bebbi_deep_research.auto`) | passed. Marker in the stored text, `output` empty |
| 22 | Delivery as the service sends it (`e2e_owui.py deliver`, body built with the service's report functions), browser session open | passed. Wrong secret and no header 401; other `user_id`, other job 403; unknown message or chat 404; admin `POST /chats/{id}/messages/{mid}` and `GET /chats/{id}` 401; then 200: events `source` x3 and `chat:message` reached the open session, stored message has text, 3 `sources`, `output` `[]`, marker gone; same text again 200, other text 403. Rendered in a browser (Chromium, as the user): badges, "3 Sources", Word chip, download icon, marker invisible, state intact after reload |
| 23 | Word action as the user, twice | passed. One file, the second call attached nothing; download as the user 200, other user 404, admin 200; opens with python-docx |
| 24 | Pipe path (job done, no delivery): next message returns the report | passed. 3 sources, one Word file, download 200 |
| 25 | Admin key: `POST /retrieval/query/collection` on a knowledge base of the tester, `GET /files/{id}` (embeddings from the mock) | passed. Admin key 200 with `documents`, `metadatas` (`file_id`, `name`), `distances`; other user 403; the service's `OwuiRetriever` parses it; `created_at` present |
| 26 | Own sources through the pipe: file and knowledge base of the tester; a foreign knowledge base | passed. File text and the knowledge base id reach `/plans` and `/jobs`; the foreign one is refused with the note "für Sie nicht lesbar" |
| 27 | Context compaction on a short chat (user, assistant with marker, user), `compact_token_threshold` set per chat | **failed, fixed.** 0.12.4 summarizes the assistant message away; the pipe then started a new research. The pipe now reads the parent message from the chat (section 9). Re-run: the queued job is reported |

**Re-run on Open WebUI v0.12.5** (2026-10-29, image `open-webui:v0.12.5-kdkp-local` with the `dr_delivery` hook, rebuilt build `sha256:4787305...`, `ENABLE_ADMIN_CHAT_ACCESS=false`, pgvector, real Gemma 4 31B through the evaluation gateway; compose project `owui-dr`; the UI part in the browser pane as the test user):

| # | Scenario | Result |
|---|---|---|
| 28 | Night run (preset rechtsrecherche, chat open in the browser during the run) | passed. `delivery ok`, the open page showed the report, 2 badges and "2 Sources" without reload; stored message `done: true`, `meta.response_ended_at` set (0.12.5 field, set at the end of the pipe's queue turn; the delivery writes only the content), `output` empty, marker gone; after reload the same, no loading dots, docx chip present |
| 29 | Word action as the user, twice | passed. One file (52 kB, `PK`), the second call attached nothing, `GET /files/{id}/content` as the user 200 with the docx content type |
| 30 | Daytime/pipe path: job done with delivery `skipped`, the user writes again in the browser | passed. The report comes back in the new reply: 2 sources, one Word file, no marker, `done: true`; after reload badges, sources and file chip are intact |
| 31 | 0.12.5 chat model save (`Chat.svelte` `saveControls`: `POST /chats/{id}` with `{files, models}`) after a delivery | passed. The delivered message keeps text, sources and `output`; the body has no `history`, so the history merge does not run. A full-history save from a page that never received the live event still replaces the message with its stale copy (`merge_history`: the incoming message wins, unchanged since 0.12.4); an open page gets `chat:message` and is current |
| 32 | Own sources: file and knowledge base of the user, admin key reads the knowledge base | passed. Plan lists both, job calls `knowledge_search`, delivered report cites the right figures (28 Tage, Fr. 135, Fr. 15 000), source links under `/api/v1/files/<id>/content`; admin key `POST /retrieval/query/collection` returns `documents`, `metadatas` (`file_id`, `name`), `distances`; `GET /files/{id}` has `created_at` |
| 33 | Context compaction, `compact_token_threshold: 20`, second turn of a queued chat | passed. The status answer with the marker comes back |
| 34 | Internals: `scripts/check_owui_internals.py`, `check_dr_functions.py` of the image repository on both functions | passed |

**Re-run on Open WebUI v0.13.3** (2026-11-13, image `open-webui:v0.13.3-kdkp-local` with the `dr_delivery` hook, `ENABLE_ADMIN_CHAT_ACCESS=false`, pgvector, real Gemma 4 31B through the evaluation gateway, compose project outside the repository with the dev stack files plus an override; the UI part in headless Chromium as the test user):

| # | Scenario | Result |
|---|---|---|
| 35 | First delivery attempt: `DCC_DEEP_RESEARCH_DELIVERY_SECRET` of 28 characters | the hook did not install the route (ERROR "at least 32 characters"), the service's delivery got `405` three times and gave up. Not a 0.13 change (the rule is in the image since the hook exists): a local stack needs a 32+ character secret |
| 36 | Night run (model "Deep Research", preset Grosser Rat, plan card answered by `e2e_owui.py say --approve`, window opened by restart, chat open in the browser during the run) | passed. `delivery ok` after 150 s, the open page showed the report **without reload**; stored message `done: true`, text 7103 characters, 13 `sources`, `output` empty, marker not visible; badges (4 shown in the first section, popup with title) and "13 Sources" intact after reload |
| 37 | Word action as the user, twice | passed. One file (54 kB, `PK`), the second call attached nothing, `GET /files/{id}/content` as the user 200 with the docx content type, python-docx: 39 paragraphs, 3 tables |
| 38 | Pipe path (service without delivery secret): job done, the user writes "Ist der Bericht schon fertig?" | passed. The report comes back in the new reply: 19 sources, one Word file, no marker, `done: true` |
| 39 | **Hidden tool results (0.13.1), first pass (superseded by 44-46)**: a knowledge base attached to the model (after a restart: Open WebUI caches the model list), clarify turn, then "weiter" | the pipe receives `[user, assistant(tool_calls, no text), tool(<attached_knowledge>)]` (logged in the pipe). **The old pipe failed**: it read no state (the assistant message it found first was the synthetic one) and asked the preset question again. The fixed pipe reads the user message and the answer before it and queues the job. Unit tests `test_hidden_tool_results_*` and `test_state_marker_is_found_past_hidden_tool_results_of_earlier_turns`; `scripts/e2e_checks.py hidden-context` |
| 40 | Own sources: file `.txt` attached to the chat (the model has `file_context: false`) | passed. The file text (165 characters) reaches the pipe, the plan note lists "Datei merkblatt.txt", the job is queued with it. Open WebUI adds no retrieval context to the message |
| 41 | Admin key: `POST /retrieval/query/collection` on a knowledge base of the user, `GET /files/{id}`, a user on the admin's private knowledge base | passed (`scripts/e2e_checks.py admin-key`): 200 with `documents`, `metadatas` (`file_id`, `name`), `distances`; file record with `created_at`; the other user gets 403 |
| 42 | Queued chat, second turn with `compact_token_threshold: 20` | passed: status answer with the marker |
| 43 | Chat save after a delivery: `POST /chats/{id}` with `{models, files}` and with an empty history patch | passed. Text, sources, `output` and files of the delivered message unchanged. `saveChatHandler` (`Chat.svelte`) POSTs the full history at 0.13.3, 0.13.4 and 0.13.5 (only the voice path sends changed messages); at 0.13.5 the server then writes only the rows that changed; `merge_history` is unchanged from 0.12.5 |

| 44 | Review of 39: a queued message is stored with hidden tool results only; the next turns lost the marker | confirmed and fixed: 'abbrechen' after "weiter" was read as the answer to the clarifying questions. `_previous` reports "hidden" and `_state_of_chat` reads the stored parent. `scripts/e2e_checks.py hidden-context` (clarify, weiter, status, abbrechen) passes live with a knowledge base attached to the model |
| 45 | Browser (headless Chromium, test user): queued message of a model with hidden tool results | **empty bubble confirmed** with the `replace`-only hold (0 characters); with the text returned it renders. Delivered report (22 sources) stayed hidden behind the queued text / the bubble stayed empty with the unpatched `dr_delivery` (chat after delivery: only the sources chip). With the proposed `dr_delivery` patch (replaces the text item of `output`, `chat:completion` event with `output` to an open page) the open page showed the report without reload, badges and "13 Sources" |
| 46 | Same with `capabilities.builtin_tools: false` on the model | no hidden tool results, queued message `output` stays empty, everything as at 0.12.5 (all e2e turns pass except the precondition "hidden tool results present", as it must) |

**Re-run on Open WebUI v0.13.4** (2026-11-20, image `open-webui:v0.13.4-kdkp-local` rebuilt as `4425a8c`, the `dr_delivery` hook, pipe `e5320f1`, `ENABLE_ADMIN_CHAT_ACCESS=false`, pgvector, real Gemma 4 31B and `qwen-embed` through the evaluation gateway on `dr-eval`, search through the gateway's serper route; the job service as a container with `RA_LLM_CONCURRENCY=2`; compose project outside the repository; the UI part in the browser pane as the test user). The Firecrawl profile was not running, so the preset `verwaltung_web` worked from search results; the MCP servers were unreachable (TLS, "web search instead"). A first attempt without `RA_SEARCH_KEY` got 401 on every search and delivered a report without sources ("keine verwertbaren Ergebnisse"): a stack mistake, the delivery path itself worked. The first pass (rows 47-56) ran while the GPUs were busy, with a scripted agent instead of the LLM (13 sources, 20 s run); rows 47-50 and 53 were then repeated with Gemma and say so.

| # | Scenario | Result |
|---|---|---|
| 47 | Night run (model "Deep Research", plan card answered by `e2e_owui.py say --approve`, window opened by restarting the service, chat page open), **Gemma** | passed. Job 2 min, `delivery ok`; the open page showed the report, badges and "18 Sources" **without reload**; after reload report, sources and the Word chip intact; a badge opens its popup. `e2e_checks.py night CHAT`: 10/10 (message done, report text, marker gone, `output` empty, 18 unique sources, highest `[n]` 18, Word action attaches one file, second click none, owner download 200 with `PK`). With a scripted agent (13 sources) also: other user 404, admin 200 on the file |
| 48 | Same with a knowledge base on the model (hidden tool results), Gemma | passed. `night CHAT` 10/10 (`output` has 3 items: the hidden call, its result and the report as text item; 20 unique sources). Mock run: open page without reload and after reload fine. `hidden-context` 6/6 live |
| 49 | Daytime path (service without delivery secret, window open): job done (4 min, `delivery skipped`), the user asks "Ist der Bericht schon fertig?", Gemma | passed (`night CHAT --pipe` 7/7). Report in the new reply with 8 unique sources, one Word file attached by the pipe, owner download 200 |
| 50 | **Queued messages steer replies** (new in 0.13.4): messages typed while the pipe's reply is open | Open WebUI holds them (`{"queued": true}`, stored with `meta.status: "pending"`, `main.py`, `utils/subagents.py` `queue_user_message`) until the reply is done; only the tool-call loop of the middleware ends early for a held message (`has_queued_message`, `middleware.py:6101`), a pipe has none. The pipe's reply is open while a card is: a card has no free text, so a message typed meanwhile used to wait until the card timed out (`DECISION_MINUTES`, default 4, capped at 240 s), then the pipe answered "Keine Freigabe" and the held text ("Teil 3 weglassen") was a new research without context. **Fixed:** the pipe polls `ChatMessages.has_queued_message(chat_id, reply_id)` every 2 s while a card or the change dialog is open (`_card`), ends its turn at once and keeps the plan in the state marker (`state: plan`, draft id, depth, edits); the held message is then answered as a change request on that plan (edit, plan shown again with the card), "freigeben" starts the job, a cancel word discards it. A held message during the preset card ends the turn with a note and is answered as a new question. Several held messages arrive as one text joined by a blank line (`subagents.py` `combined_content`): a cancel or approve word counts only as the whole text or its last paragraph (blank-line separated), a change request keeps all of it. Live with Gemma and with a scripted agent (`scripts/e2e_checks.py queued-message`, 17/17 each; with a real model the plan edit is judged by a second, different plan text; the e2e task text must not trigger clarifying questions, or the plan card never opens): two messages typed while the plan card is open are held, the first reply ends 1 s later (card timeout 40 s), the plan is edited with "Teil 3 weglassen\n\nNur Basel-Stadt" and the job is queued; "Wie ist der Stand?" + "abbrechen" discards the plan. An approved research is queued for the night and the pipe returns at once, so a queued or running job never holds a message. If the click wins the race (it arrives while the poll runs), the card answer is taken and the held text is answered afterwards against the job (a status answer), not applied as a change request. Limits: a message queued during a card is lost if the pod restarts before the reply ends (upstream: the pending message lives with the open reply; nothing answers it afterwards), the user must type it again |
| 51 | Compaction on a short queued chat, `compact_token_threshold: 20` | passed (also live with Gemma): status answer with the marker |
| 52 | Chat saves after a delivery: `POST /chats/{id}` with `{models, files}` and with an empty history patch | passed, message unchanged. A full-history save with the stale queued copy still replaces the delivered message (`update_chat_by_id`, `merge_history`: identical to 0.13.3 apart from `_repair_chat_current_id`) |
| 53 | Admin key: `scripts/e2e_checks.py admin-key` (needs `workspace.knowledge` for the user), real `qwen-embed` embeddings | passed 5/5: 200 with `documents`, `metadatas` (`file_id`, `name`), `distances`, `GET /files/{id}` with `created_at`, other user 403 |
| 54 | Internals: `check_owui_internals.py` in the container, `check_dr_functions.py` for both functions, `scripts/e2e_checks.py hidden-context` | passed (hidden-context: 6 checks, hidden results present, state survives; re-run after the card change of row 50: `check_owui_internals.py` signature of `has_queued_message` and `check_dr_functions.py` ok) |
| 55 | `share_mode` / `write_access` | `GET /chats/{id}` carries `write_access` (true for the owner); `share_mode` lives in the shared-chat copy. Neither the service nor `dr_delivery` reads either (the service makes only the two admin-key calls above; the route uses `Chats.get_chat_by_id`, `get_message_by_id_and_message_id`, `upsert_message_to_chat_by_id_and_message_id`, `get_event_emitter`, signatures unchanged) |
| 56 | Live events renamed onto the `events` channel | nothing we own listens to them: the e2e client's `events` handler answers `request:user_input` (the pipe's cards; `get_event_call` still calls `sio.call('events', {chat_id, message_id, data})`), the route emits through `get_event_emitter`. The removed `{user_id}:{x}:{y}` stream events and `generate_direct_chat_completion` are not used |

**Re-run on Open WebUI v0.13.5** (2026-12-04, image `open-webui:v0.13.5-kdkp-local`, the `dr_delivery` hook, `ENABLE_ADMIN_CHAT_ACCESS=false`, pgvector, real Gemma 4 31B and `qwen-embed` through the evaluation gateway on `dr-eval`, search through the gateway; the job service built from this repository as a container with `RA_LLM_CONCURRENCY=3`; compose project `owui-dr` outside the repository; first on SQLite, then on Postgres 16 as Open WebUI's database; `ENABLE_SUBAGENTS=true` and `SUBAGENTS_MAX_ASYNC=20` set through `POST /api/v1/configs/subagents` (persistent config, the env alone is not read after the first start); the model with its builtin tools left on). Firecrawl was not running and the MCP servers were unreachable (TLS), so reports rest on search results. Migration `5e7a2c9d4b13` ran on an empty database only; the test chats were created at 0.13.5.

| # | Scenario | Result |
|---|---|---|
| 57 | Night run, chat page open (model "Deep Research", sources card and plan card answered by `e2e_owui.py say --approve`, window opened by recreating the service), Gemma | passed. Job about 100 s, `delivery ok`; the open page showed the report and "14 Sources" **without reload** after 135 s, 18 numbered badges (`button[data-link-preview-trigger]`), a badge opens its popup; after reload the same, no marker visible. `e2e_checks.py night CHAT` 10/10 on SQLite and on Postgres (done, report text, marker gone, `output` empty, unique sources, highest `[n]` covered, Word action attaches one file, second click none, owner download 200 with `PK`) |
| 58 | Same with a knowledge base on the model (hidden tool results) and `ENABLE_SUBAGENTS=true` | passed. `night CHAT` 10/10 (`output` 3 items: hidden call, result, the report as text item; 24 unique sources). `hidden-context` 6/6 with subagents off and on. Neither `delegate_task` nor `send_message` interferes: the pipe takes no tools and emits no `tool_calls` |
| 59 | Daytime path (service without delivery secret), Gemma | passed (`night CHAT --pipe` 7/7, 24 sources, one Word file attached by the pipe, owner download 200) |
| 60 | Queued messages: `queued-message` | passed 17/17 live on SQLite and on Postgres. **0.13.5 queues a message only when the request carries `queue: true`** (`main.py` `form_data.pop('queue')`; the browser sets it for a message it shows as pending). `_post_turn` of the script did not send it: the first run failed (messages answered as new turns while the plan card was open); with `"queue": true` all pass. A client without the flag, like the old script, gets no held message |
| 61 | Chat saves after a delivery, `e2e_checks.py chat-saves CHAT [--stale]` (new) | passed (the UI's ordinary save is the full history of an up-to-date copy, which changes no message; the server writes only changed rows): `GET /chats/{id}` carries `history.messages` and `currentId`; `{models, files}` save, empty history patch and a patch with one changed user message leave text, sources, `output`, files, `done` and `parentId` of the delivered message unchanged, `currentId` stays, the response of the save carries the history. A full-history save with the stale queued copy replaces the delivered message (`update_chat_by_id` keeps only a stored message with `done: false`) |
| 62 | Admin key: `e2e_checks.py admin-key` (Postgres run) | passed 5/5: 200 with `documents`, `metadatas` (`file_id`, `name`), `distances`; `GET /files/{id}` now returns a dict (`FileModel` fields plus `full_text`), `created_at` still there; other user 403 |
| 63 | **A second turn without `queue: true`** (stale second tab, API client) while the plan card is open | 0.13.4 held it; 0.13.5 starts a concurrent turn instead, which could decide the plan twice. **Fixed in the pipe (1.4.1):** at the start of a turn it looks at the chat's other assistant messages; one with `done: false`, started within the last 40 min (`OPEN_REPLY_MAX_AGE`) and not a sibling of this reply, makes the pipe answer "läuft bereits eine Antwort" and start nothing (`_other_reply_running`). `e2e_checks.py second-turn`: the busy note, the first reply goes on, exactly one job. With `enableMessageQueue=false` (a user setting) the UI does not queue but stops the open reply when the user sends a message: a reply stopped by the user ends without the plan, the new message starts over (a card that only gets no answer keeps the plan) |
| 64 | Internals: `check_owui_internals.py` in the container | passed: signatures of `get_message_by_id_and_message_id`, `get_message_metadata`, `has_queued_message`, `upload_file_handler`, `filter_accessible_collections` as at 0.13.4, `_stored_parent` reads the parent (assistant) from the rows, `has_queued_message` on a made-up reply is false |

Observation: the queued message carries `usage: {"incomplete": true}` (the pipe returns no usage; same code at 0.13.3), which only matters for analytics.

Local-stack pitfalls found on the way: the `open-webui` and `service` names are not unique on the shared `dr-eval` network when another stack runs next to it (a delivery got `405` from another Open WebUI without the hook): use the container names (`OWUI_URL`, the pipe's `SERVICE_URL`). The image defaults to pgvector: a stack without `PGVECTOR_DB_URL` answers knowledge-base file adds with 503. With rootless Docker the host is not reachable from containers (`host.docker.internal` refuses): run the service and any fake LLM as containers on the stack's network. Embedding settings are persistent config after the first start (change them with `POST /api/v1/retrieval/embedding/update`, not the env). The gateway's serper route needs `RA_SEARCH_KEY` (the gateway key) or every search answers 401 and the report says nothing was found. A secret under 32 characters in the Open WebUI container leaves the delivery route out (log ERROR, POST answers 405). The service retries a failed delivery 3 times in a sweep (`delivery_tries`), then gives up; the pipe path still returns the report.

Known limitations:

* The rendered chat (badges, source popup, file chip, action button) was **not** looked at in the browser pane in this
  round: the pane had no logged-in session and the credentials could not be passed to it. The behaviour above is verified by
  the stored chat data and the Open WebUI source (section 5a), not by screenshots of the new elements. Check once in the UI:
  badges clickable, "n Sources" under the message, file chip, the download icon under the message.
* No Playwright/Chrome was available earlier; the browser run used the desktop app's browser pane. The status events
  ("Erstelle Rechercheplan", ...) are stored with the message (`Plan erstellt` shows in the UI); live status of a
  running "jetzt" job was not observed because the UI session of that run was a script.
* After a delivery the next message starts a new research (see above).
* In the delivery path the Word file is attached when the user clicks the action button (the service has no way to create a
  file owned by the user); the pipe path attaches it automatically. If Open WebUI restarts or the action function is not
  installed, the file is still available from the service (`/jobs/{id}/report.docx`).
* The native source list shows URLs only; the Markdown list under the report keeps title, Stand and retrieval date, so the
  list is visible twice (one collapsed).
* The in-process upload imports `open_webui.routers.files` and `open_webui.models.users` (checked on v0.13.5); re-test it on upgrades (checklist in section 9).
* Own sources were exercised through the API the way the browser sends them; the attach menu and the `#` picker were not clicked in the browser pane.
* The delivery secret can write the text of any message that the pipe queued and that is still waiting (and nothing else); keep it in the Secret and restrict ingress with the NetworkPolicy. The admin key can read every knowledge base and file.
* A message that carries a status text (job still running when the user writes again) is a new assistant message; the
  report is delivered into the original one.

## 8. Local end-to-end test (compose)

```bash
mise run docker:up       # varlock loads the variables (.env.schema; secrets from Proton Pass), builds and starts
OWUI_ADMIN_EMAIL=... OWUI_ADMIN_PASSWORD=... RA_TOKEN=... \
  uv run python scripts/install_pipe.py --service-url http://service:8088 --create-api-key --models
# store the printed OWUI_API_KEY in Proton Pass (or export it), then recreate the service: mise run docker:up
# (without OWUI_API_KEY a knowledge base cannot be used)
```

Every approved research is queued for the night window: set `RA_NIGHT_WINDOW=00:00-23:59` to let jobs run at once
while testing. The plan card needs a browser session: `scripts/e2e_owui.py say CHAT "..." --approve` holds a websocket session and
clicks "Freigeben".

Delivery needs the route of the kdkp image (the upstream `ghcr.io/open-webui/open-webui` image has none; the jobs then end with
`delivery: failed: HTTP 404`, the pipe still returns the report on the next message). With the image: set the same random
`OWUI_DELIVERY_SECRET` in `.env` (the compose files pass it to the service and to Open WebUI as `DCC_DEEP_RESEARCH_DELIVERY_SECRET`) and
point `open-webui` at the image, e.g. with an override file that sets `image:` and the `HTTP(S)_PROXY` variables that the image bakes in (empty
for a local stack). `scripts/check_owui_internals.py` checks the Open WebUI internals the pipe imports. With the evaluation stack on the same host add `-f docker/eval-net.compose.yml` (see the comment in that
file).

## 9. Upgrade checklist: Open WebUI internals we depend on

Re-test these when the Open WebUI version changes (checked: v0.13.5). Unit tests fake them (`tests/unit/test_pipe_own.py:
test_real_helpers_use_open_webui_functions` fails if our wiring changes, but not if Open WebUI changes); the end-to-end check is
`scripts/e2e_owui.py` (section 7); `scripts/check_owui_internals.py` runs the helpers of the pipe against the real modules inside the container.

| Dependency | Used for | Look at |
|---|---|---|
| `ENABLE_ADMIN_CHAT_ACCESS` and the checks of `POST /api/v1/chats/{id}/messages/{mid}`, `.../event`, `GET /api/v1/chats/{id}` (401 for an admin since 0.12.0) | why the service cannot write with an admin key | section 3, `routers/chats.py` |
| `open_webui.models.chats.Chats`: `get_chat_by_id`, `get_message_by_id_and_message_id`, `upsert_message_to_chat_by_id_and_message_id`, `get_message_metadata`; `open_webui.socket.main.get_event_emitter(info, update_db)` and what it stores for `source`, `files`, `replace` | the delivery route of the image (`dr_delivery` hook), the Word action | section 3; kdkp-open-web-ui README |
| Chat history in `chat_message` rows (0.13.5, migration `5e7a2c9d4b13`: `chat.chat` has no `history` or `messages` any more; `Chats._with_history` rebuilds `chat.history` from the rows, so `ChatModel.chat["history"]` and `GET /api/v1/chats/{id}` still carry `history.messages` and `currentId`; the pin, archive, move and share routes return no history; `get_message_by_id_and_message_id` reads one row through `ChatMessages.get_messages_map_by_message_ids` and returns the same dict shape; `upsert_message_to_chat_by_id_and_message_id` merges the given keys into the stored message, writes only that row and swallows every exception into `None`; `update_chat_by_id` merges a saved history and writes only the messages that changed, a stored message with `done: false` wins over an incoming copy) | the delivery route reads the chat and one message and writes `content`, `output` and the sources; the pipe reads the parent message (`_stored_parent`, `_previous`); every UI save (`{models, files}`, empty history patch, changed messages only) leaves a delivered message alone; a full-history save from a page that missed the delivery still replaces it | `scripts/e2e_checks.py chat-saves CHAT [--stale]`, `night CHAT`; `scripts/check_owui_internals.py`; section 7 rows 57-64. Note for the image: the route does not look at the return value of the upsert (`None` after a swallowed database error), so such a failure would still answer `ok` |
| `output` vs `content` of a message (UI renders `output` first), `replace` event stores `content` | queued-message `replace` event, delivery shown live | sections 3 and 5 |
| Hidden tool results (0.13.1: with native function calling, memory recall, the skills list and the attached knowledge list are appended after the user's message as an assistant message with `tool_calls` plus `tool` messages, and stored in the message's `output`; `utils/middleware.py` `hidden_tool_result`, `initial_output`; with `capabilities.builtin_tools: false` on the model they do not occur) | (1) the last message the pipe sees can be a `tool` message: the pipe takes the last `user` message as the turn (`_last_user`). (2) A queued message (`replace` event, text only in `content`) is stored with `output` = hidden tool results only, and the history is rebuilt from `output`: the marker is not in the request. So `_state_of_chat` reads the state from the stored chat first (`_stored_parent`: the answer before the user's message, past user messages without an answer); the request (`_previous`) is only the fallback for temporary chats or a failed lookup. (3) `ContentRenderer.svelte` renders `output` in preference to `content`: with hidden items a `replace`-only message is an empty bubble (browser, 0.13.3), so `hold()` returns the text then, and the delivery route must replace the text item of `output` as well (proposed patch for `dr_delivery.py`, kdkp image; without it the delivered report stays hidden behind the queued text unless the model sets `builtin_tools: false`). (4) Guided regeneration appends the reply and an instruction as a user message (`regeneration_message_id`): `_drop_regeneration` | `tests/unit/test_pipe.py: test_hidden_tool_results_*`, `test_a_queued_message_stored_with_hidden_tool_results_only_*`, `test_hold_returns_the_text_*`, `test_guided_regeneration_*`; `scripts/e2e_checks.py hidden-context` (model with a knowledge base attached) |
| `__task__` values of background requests (`title_generation`, `tags_generation`, `follow_up_generation`, and since 0.12 `memory_review`, `context_compaction`) | the pipe answers every task locally | `functions.py`, `utils/memory.py`, `utils/context_compaction.py` |
| Context compaction (`utils/context_compaction.py`: `_find_compaction_boundary`; `utils/middleware.py`, `compact_messages_for_request`) | since 0.12.4 it also compacts a chat of three messages (user, assistant, user) over the threshold and drops the assistant message with our state marker from `body["messages"]`; `_state_of_chat` then reads it from the stored chat through `__metadata__["user_message"]["parentId"]` and `Chats.get_message_by_id_and_message_id`. `CONTEXT_COMPACTION_MODEL` empty sends the summary task to the pipe, which answers it with an empty text (Open WebUI falls back to excerpts) | `tests/unit/test_pipe.py: test_state_survives_context_compaction...`; `scripts/e2e_owui.py say --params '{"compact_token_threshold": 20}'` |
| Queued messages (0.13.4, 0.13.5 only for a request with `queue: true`, which the browser sets for a message it shows as pending, `Chat.svelte`; with `enableMessageQueue=false` the UI stops the open reply instead, which cancels the card; an API client without the flag gets a normal turn next to the open reply, which the pipe refuses at its start, `_other_reply_running`: `main.py` `queue_user_message` in `utils/subagents.py` holds a user message sent while the reply is still `done: false` and answers it after the reply, several held messages as one text joined by `\n\n` (`combined_content`); `middleware.py` `has_queued_message` ends only the tool-call loop; `models/chat_messages.py` `has_queued_message(chat_id, message_id)`: a child of the reply with `meta.status == "pending"` and not `internal`) | the pipe's reply is never cut short (no tool-call loop), but it is open while a card is. `_card` polls `has_queued_message` and ends the turn with the plan in the marker (`state: plan`); the held message is read as a change request (`_stored_parent` finds the reply as its parent). A cancel or approve word counts as the whole text or its last paragraph (`_is_word`). A message held when the pod restarts is lost | `tests/unit/test_pipe.py: test_a_message_typed_while_*`, `test_the_held_message_is_read_as_a_change_request_on_the_plan`, `test_card_race_*`, `test_has_queued_message_*`; `scripts/e2e_checks.py queued-message`; `check_owui_internals.py` (signature) |
| Background delegation, `send_message` (0.13.5: `SUBAGENTS_BACKGROUND_ENABLED` is gone, `delegate_task` runs in the background in every saved chat; `send_message` is a new builtin in the `subagents` category; `utils/tools.py` adds both only if `ENABLE_SUBAGENTS`, the model's `builtinTools.subagents` (default on) and the user's permission allow it) | a pipe gets the builtin tools in `__metadata__["tools"]` and ignores them: it never emits `tool_calls`, so nothing is delegated or sent, and the middleware's tool-call loop has nothing to run. The seeded model sets `builtinTools.subagents: false` anyway. `has_queued_message` now ignores a pending *internal* message unless it is a `message` (another chat's `send_message`); a user's held message counts as before | `hidden-context` and `queued-message` with `ENABLE_SUBAGENTS=true`, `SUBAGENTS_MAX_ASYNC=20` and the model's builtin tools on |
| Fewer repeated context lists (0.13.4, #34257: the skills list and attached knowledge are added before a reply only when they changed or after compaction; recalled memories already in the chat are not sent again) | a request can hold the hidden tool results before an earlier turn and none after the current user message. `_hidden_results` then says no, `hold` keeps using `replace`, the state marker is read from the answer before the turn (and from the stored chat) | `test_hidden_results_before_the_turn_and_none_after_it_are_no_hidden_results` |
| Failed context compaction (`middleware.py` `compact_history`: the item `open_webui:context_compaction` with status `failed` stays in the reply's `output`; while it runs the item is removed again on success) | same risk class as hidden tool results: a non-empty `output` is rendered in preference to `content`, so a `replace`-only queued message would show an empty bubble until the delivery arrives (the route's `_output_with_text` adds the report as text item to any non-empty `output`, so the delivered report shows). The pipe's `hold` only returns the text when it sees hidden tool results, not for this item. Not reproduced (needs a failing compaction model: `CONTEXT_COMPACTION_MODEL` is empty, the pipe answers the summary request with an empty text, which is a fallback, not a failure); open | not tested live |
| Pipe Valves button (`has_user_valves` from `UserValves` in `functions.py`; `MessageInput.svelte` since 0.12.4 also needs the permission `chat.valves`) | the pipe has no `UserValves`: users never edit valves, the valves are admin valves (Admin, Functions) | `functions.py` |
| Ask-user card `request:user_input` (0.13.4: frontend shows `questions` one at a time with Previous / Next / "Submit answers", the first option labelled "Recommended", an option click on the last question submits; no limit on the number of questions or options for events sent by a function, unlike the `ask_user` tool's 1-3 / 2-3) | the source card of model "Deep Research" and the plan decision | section 5 |
| `source` events, `metadata.source` / `metadata.name` unique per source | citation badges | section 5a |
| `open_webui.routers.files.upload_file_handler`, `open_webui.models.users.Users` | Word file as the user's file | section 5a |
| `__files__` / `__metadata__["files"]` and `["user_message"]` of a pipe; item types `file`, `collection` | which attachments the chat has (own sources) | `functions.py`, `utils/middleware.py` |
| `capabilities.file_context` and `file_upload` of the model | no RAG rewrite of the user's message; upload button | `utils/middleware.py: chat_completion_files_handler` |
| `open_webui.models.files.Files.get_file_by_id`, `file.data["content"]`, `.created_at`, `.meta["name"]` | text, name and date of uploads | `models/files.py` |
| `open_webui.utils.access_control.files.has_access_to_file(file_id, "read", user)` | may the user read this file | `utils/access_control/files.py` |
| `open_webui.retrieval.utils.filter_accessible_collections({id}, user)`, `open_webui.models.knowledge.Knowledges.get_knowledge_by_id` | may the user read this knowledge base | `retrieval/utils.py`, `models/knowledge.py` |
| `open_webui.models.models.Models.get_model_by_id(...).meta.knowledge` | knowledge attached to the model | `models/models.py` |
| `open_webui.config.Config.get("webui.url")` | public base URL for file links | `config.py` |
| `POST /api/v1/retrieval/query/collection` (admin key): response `documents`, `metadatas` (`file_id`, `name`), `distances` | `knowledge_search` | `routers/retrieval.py` |
| `GET /api/v1/files/{id}` (`created_at`), `GET /api/v1/files/{id}/content` | Stand of knowledge documents, links in the source list | `routers/files.py` |
| permission `workspace.knowledge` | users can create knowledge bases | Admin Panel, Users, Groups |
