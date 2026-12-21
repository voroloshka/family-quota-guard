# Graph Report - family-quota-guard  (2026-12-21)

## Corpus Check
- Corpus is ~45,535 words - fits in a single context window. You may not need a graph.

## Summary
- 449 nodes · 1276 edges · 20 communities (13 shown, 7 thin omitted)
- Extraction: 100% EXTRACTED · 0% INFERRED · 0% AMBIGUOUS · INFERRED: 4 edges (avg confidence: 0.79)
- Token cost: 0 input · 0 output

## Community Hubs (Navigation)
- E2E Tests & Plugin MCP Server
- Cloudflare Worker Core (index.js)
- Python Server DB & VM Jump
- Hooks & Silent LS Discovery
- Build, Release & CF Scripts
- v4.0 Architecture Docs & Concepts
- Shared Direct-Google Quota Core
- Unit Tests & Mock LS Server
- Python HTTP Server Handler
- MCP App UI (app.js)
- D1 SQLite Schema & Ledger
- Cloudflare Package Config
- Docker Compose Deployment
- Linux VM Systemd Installer

## God Nodes (most connected - your core abstractions)
1. `QuotaDatabase` - 51 edges
2. `fetch()` - 42 edges
3. `utc_iso()` - 34 edges
4. `sync_with_server()` - 30 edges
5. `probe_antigravity_ls()` - 22 edges
6. `load_client_config()` - 17 edges
7. `clean_reset_iso()` - 17 edges
8. `handle_message()` - 15 edges
9. `load_json()` - 15 edges
10. `atomic_write_json()` - 15 edges

## Surprising Connections (you probably didn't know these)
- `quota_ledger 4-Row Table + 60s Isolate Cache` --implemented_by--> `loadState()`  [EXTRACTED]
  README.md → cloudflare/src/index.js
- `PBKDF2-HMAC-SHA256 Login/Password Auth (100k)` --implemented_by--> `deriveSessionToken()`  [EXTRACTED]
  README.md → cloudflare/src/index.js
- `Dedicated VM state-bundle & redirectServerUrl` --implemented_by--> `exportStateBundle()`  [EXTRACTED]
  README.md → cloudflare/src/index.js
- `Dedicated VM state-bundle & redirectServerUrl` --implemented_by--> `importStateBundle()`  [EXTRACTED]
  README.md → cloudflare/src/index.js
- `Primary + 1 Backup Async Mirroring` --implemented_by--> `scheduleMirror()`  [EXTRACTED]
  README.md → cloudflare/src/index.js

## Import Cycles
- None detected.

## Communities (20 total, 7 thin omitted)

### Community 0 - "E2E Tests & Plugin MCP Server"
Cohesion: 0.06
Nodes (24): _free_port(), _http(), TestCloudflareWorkerV4E2E, compute_ls_deltas(), _discover_process_candidates(), http_req(), _linux_listening_ports_for_pid(), overlay_local_ls_on_account() (+16 more)

### Community 1 - "Cloudflare Worker Core (index.js)"
Cohesion: 0.08
Nodes (68): applyGoogleSyncD1(), authenticateAccountFromState(), buildAccountView(), buildAdminOverview(), buildBucketsView(), computeWindowView(), CORS_HEADERS, defaultCluster() (+60 more)

### Community 2 - "Python Server DB & VM Jump"
Cohesion: 0.10
Nodes (16): Dedicated VM state-bundle & redirectServerUrl, default_cluster(), default_defaults(), default_subscription(), _derive_session_token(), _hash_secret(), _normalize_login(), _parse_json_safe() (+8 more)

### Community 3 - "Hooks & Silent LS Discovery"
Cohesion: 0.10
Nodes (41): Zero-HTTP PreInvocation & PostInvocation/Stop 5s Dedup, handle_post_invocation(), handle_pre_invocation(), handle_pre_tool_use(), handle_stop(), main(), _save_pre_turn_snapshot(), _should_emit_warning() (+33 more)

### Community 4 - "Build, Release & CF Scripts"
Cohesion: 0.09
Nodes (20): deploy-cloudflare.sh script, WRANGLER_HIDE_BANNER, cfRoot, __dirname, html, outPath, srcHtmlPath, cssCode (+12 more)

### Community 5 - "v4.0 Architecture Docs & Concepts"
Cohesion: 0.14
Nodes (14): Primary + 1 Backup Async Mirroring, RetrieveUserQuotaSummary + GetUserStatus Direct Google Quota, GitHub Releases + Google Drive Mirror, PBKDF2-HMAC-SHA256 Login/Password Auth (100k), quota_ledger 4-Row Table + 60s Isolate Cache, plugin/README.md (v4.0), SKILL.md (family-quota-guard v4.0), plugin/QUICKSTART_RU.md (GitHub Release Install) (+6 more)

### Community 6 - "Shared Direct-Google Quota Core"
Cohesion: 0.17
Nodes (12): classify_bucket(), clean_reset_iso(), compute_google_sync_deltas(), evaluate_policy(), extract_ls_windows(), format_duration_ru(), is_cycle_expired(), is_heavy_model() (+4 more)

### Community 7 - "Unit Tests & Mock LS Server"
Cohesion: 0.16
Nodes (7): _http(), _make_mock_ls(), do_POST(), TestServerHooksMcpAndClusterV4, do_GET(), do_POST(), _fwd()

### Community 8 - "Python HTTP Server Handler"
Cohesion: 0.31
Nodes (4): _extract_bearer(), _http_json(), QuotaRequestHandler, _read_json_body()

### Community 9 - "MCP App UI (app.js)"
Cohesion: 0.31
Nodes (15): app, barCls(), boot(), callTool(), esc(), fmtDur(), modeText(), refreshMember() (+7 more)

### Community 10 - "D1 SQLite Schema & Ledger"
Cohesion: 0.23
Nodes (12): account_devices, idx_devices_account, idx_usage_acc_dev_bucket_ts, account_devices, accounts, audit_log, idx_audit_ts, idx_devices_account (+4 more)

### Community 11 - "Cloudflare Package Config"
Cohesion: 0.18
Nodes (11): devDependencies, wrangler@^4.14.0, name, private, scripts, build, deploy, dev (+3 more)

### Community 12 - "Docker Compose Deployment"
Cohesion: 0.18
Nodes (10): context, dockerfile, build, container_name, environment, ports, restart, volumes (+2 more)

## Knowledge Gaps
- **1 isolated node(s):** `WRANGLER_HIDE_BANNER`
  These have ≤1 connection - possible missing edges or undocumented components. (Counts symbols only; 101 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)
- **7 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `Dedicated VM state-bundle & redirectServerUrl` connect `Python Server DB & VM Jump` to `Cloudflare Worker Core (index.js)`, `Hooks & Silent LS Discovery`, `v4.0 Architecture Docs & Concepts`?**
  _High betweenness centrality (0.110) - this node is a cross-community bridge._
- **What connects `WRANGLER_HIDE_BANNER` to the rest of the system?**
  _1 weakly-connected nodes found - possible documentation gaps or missing edges._
- **Should `E2E Tests & Plugin MCP Server` be split into smaller, more focused modules?**
  _Cohesion score 0.06460206460206461 - nodes in this community are weakly interconnected._
- **Why does `QuotaDatabase` connect `Python Server DB & VM Jump` to `E2E Tests & Plugin MCP Server`, `Python HTTP Server Handler`?**
  _High betweenness centrality (0.093) - this node is a cross-community bridge._
- **Should `Cloudflare Worker Core (index.js)` be split into smaller, more focused modules?**
  _Cohesion score 0.07629107981220658 - nodes in this community are weakly interconnected._
- **Why does `sync_with_server()` connect `Hooks & Silent LS Discovery` to `E2E Tests & Plugin MCP Server`, `Python Server DB & VM Jump`, `Unit Tests & Mock LS Server`?**
  _High betweenness centrality (0.090) - this node is a cross-community bridge._
- **Should `Python Server DB & VM Jump` be split into smaller, more focused modules?**
  _Cohesion score 0.1013302034428795 - nodes in this community are weakly interconnected._